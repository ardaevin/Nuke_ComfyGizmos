"""fal.ai's queue API, straight from Nuke (stdlib only, no ComfyUI): the FalGizmos backend.

upload(path) -> URL, submit(endpoint, arguments) -> request handles, status / result / cancel on those handles,
download(url, path). The key comes from the FAL_KEY environment variable of the Nuke process, never from a
knob or the script. Every submit is a paid call on that fal account.
"""
import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request

QUEUE_URL = "https://queue.fal.run/"
REST_URL = "https://rest.fal.ai"
CDN_URL = "https://v3.fal.media"
CDN_MAX = 90 * 1024 * 1024              # bigger uploads go through fal's storage path (fal's own client: 100 MiB)
USER_AGENT = "nuke-falgizmos/1.0"


class FalError(RuntimeError):
    """code: the HTTP status fal answered with (None = no answer: network trouble)."""
    def __init__(self, message, code=None):
        RuntimeError.__init__(self, message)
        self.code = code


class FalJobError(FalError):
    """The request itself failed at fal (bad input, model error): retrying won't help."""


def key():
    """The FAL_KEY of this Nuke process, or FalError saying how to set it."""
    k = os.environ.get("FAL_KEY", "").strip()
    if not k:
        raise FalError("FAL_KEY is not set for Nuke. Set it once for your user (Windows: setx FAL_KEY \"<key>\"; "
                       "key from fal.ai/dashboard/keys), then restart Nuke.")
    return k


def _error_text(body):
    """fal's error body -> one readable line."""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return body.decode("utf-8", "replace").strip()[:500]
    detail = data.get("detail", data) if isinstance(data, dict) else data
    if isinstance(detail, list):                         # validation errors: [{"loc": [...], "msg": ...}, ...]
        parts = []
        for d in detail:
            if isinstance(d, dict):
                loc = ".".join(str(x) for x in d.get("loc", []) if x != "body")
                parts.append((loc + ": " if loc else "") + str(d.get("msg", d)))
            else:
                parts.append(str(d))
        return "; ".join(parts)
    return str(detail)[:500]


def _http(method, url, data=None, headers=None, timeout=120, tries=4):
    """-> (status, body). Retries 408/409/429/5xx and connection errors like fal's own client."""
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code in (408, 409, 429, 502, 503, 504) and attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise FalError("fal {} {} -> HTTP {}: {}".format(method, url.split("?")[0], e.code, _error_text(body)),
                           e.code)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise FalError("fal {} {}: {}".format(method, url.split("?")[0], getattr(e, "reason", e)))


def _json(method, url, payload=None, timeout=120, tries=4):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Authorization": "Key " + key(), "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    _status, body = _http(method, url, data, headers, timeout, tries)
    return json.loads(body.decode("utf-8")) if body else {}


# ---- upload ------------------------------------------------------------------------------------------------

_cdn_token = {}


def _cdn_auth():
    tok = _cdn_token.get("tok")
    if not tok or time.time() > tok["refresh_at"]:
        data = _json("POST", REST_URL + "/storage/auth/token?storage_type=fal-cdn-v3", {})
        tok = {"header": "{} {}".format(data["token_type"], data["token"]), "refresh_at": time.time() + 300}
        _cdn_token["tok"] = tok                            # 5 min, well inside its expiry
    return tok["header"]


def upload(path):
    """A local file -> a URL fal models accept: fal's CDN, as its own client does, with the storage path as
    the fallback (and for files over 90 MB)."""
    with open(path, "rb") as f:
        data = f.read()
    name = os.path.basename(path)
    content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    errors = []
    if len(data) <= CDN_MAX:
        try:
            headers = {"Authorization": _cdn_auth(), "Content-Type": content_type, "X-Fal-File-Name": name}
            _s, body = _http("POST", CDN_URL + "/files/upload", data, headers, timeout=600)
            return json.loads(body.decode("utf-8"))["access_url"]
        except (FalError, KeyError, ValueError) as e:
            errors.append(str(e))
    try:
        init = _json("POST", REST_URL + "/storage/upload/initiate?storage_type=gcs",
                     {"file_name": name, "content_type": content_type})
        _http("PUT", init["upload_url"], data, {"Content-Type": content_type}, timeout=1800)
        return init["file_url"]
    except (FalError, KeyError, ValueError) as e:
        errors.append(str(e))
    raise FalError("upload of {} failed: {}".format(name, " / ".join(errors)))


# ---- queue -------------------------------------------------------------------------------------------------

def submit(endpoint, arguments):
    """Queue one request -> {request_id, status_url, response_url, cancel_url}. This is the paid step."""
    sub = _json("POST", QUEUE_URL + endpoint.strip("/"), arguments, tries=1)   # never sent twice by a retry
    handles = {k: sub.get(k, "") for k in ("request_id", "status_url", "response_url", "cancel_url")}
    if not (handles["status_url"] and handles["response_url"]):
        raise FalError("fal accepted the request but sent no status / response URL: {}".format(
            json.dumps(sub)[:300]))
    return handles


def status(status_url):
    """-> (state, text): state IN_QUEUE / IN_PROGRESS / COMPLETED; text = queue position or the last log line.
    A COMPLETED request that failed raises FalError with fal's error."""
    st = _json("GET", status_url + ("&" if "?" in status_url else "?") + "logs=1", timeout=60, tries=1)
    state = st.get("status", "")
    if st.get("error"):
        raise FalJobError("{} ({})".format(st["error"], st.get("error_type") or "error"))
    if state == "IN_QUEUE":
        return state, "position {}".format(st.get("queue_position", "?"))
    logs = st.get("logs") or []
    last = logs[-1].get("message", "") if logs and isinstance(logs[-1], dict) else ""
    return state, str(last)[:120]


def result(response_url):
    return _json("GET", response_url, timeout=120)


def cancel(cancel_url):
    if cancel_url:
        _json("PUT", cancel_url, timeout=30, tries=1)


def image_urls(obj, out=None):
    """Every image URL in a result, in order ({"url": ...} objects or bare URL strings)."""
    out = [] if out is None else out
    if isinstance(obj, dict):
        url = obj.get("url")
        if isinstance(url, str) and url.startswith(("http", "data:")):
            out.append(url)
            return out
        for v in obj.values():
            image_urls(v, out)
    elif isinstance(obj, list):
        for v in obj:
            image_urls(v, out)
    return out


def download(url, path):
    """Save a result file (http(s) or data URI) to path."""
    if url.startswith("data:"):
        import base64
        data = base64.b64decode(url.split(",", 1)[1])
    else:
        data = _http("GET", url, timeout=600)[1]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return len(data)


def png_size(path):
    """(width, height) from a PNG's header."""
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise FalError("{} is not a PNG".format(os.path.basename(path)))
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
