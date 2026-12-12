"""fal API Call (local): one ComfyUI node for any fal.ai model endpoint.

The node sends `arguments` (JSON, the endpoint's own input fields) to https://queue.fal.run/<endpoint>, waits for
the result and downloads the files it returns. Plain strings in `arguments` that are exactly one of these tokens
are replaced before sending:

    $prompt              the prompt widget (the key is dropped when the prompt is empty)
    $seed                the seed widget
    $image_1..$image_4   that input's first frame, uploaded as PNG -> its URL
    $video_1             that input's frames, uploaded as H.264 MP4 at video_fps -> its URL
    $mask                the mask's first frame, uploaded as PNG (white = 1) -> its URL

A token whose input isn't connected is dropped: from a dict its key goes, from a list its item goes, so optional
references work (e.g. "image_urls": ["$image_1", "$image_2", "$image_3"]); a list left empty that way is
dropped too.

Output: the result's video frames (when it returns a video) or images, their alpha as a MASK (1 when opaque),
the video's fps, the whole JSON response and an info line. 8-bit sRGB in and out: put OCIO Read / Write around it.

The key comes from the FAL_KEY environment variable of the ComfyUI process, never from the graph. Every run is a
paid call on that fal account; ComfyUI's cache skips the call when nothing in the inputs changed.
"""
import base64
import io
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from fractions import Fraction

import numpy as np
import torch

QUEUE_URL = "https://queue.fal.run/"
REST_URL = "https://rest.fal.ai"
CDN_URL = "https://v3.fal.media"
CDN_MAX = 90 * 1024 * 1024              # bigger uploads go through fal's storage path (fal's own client: 100 MiB)
USER_AGENT = "comfyui-fal-call/1.0"
TOKEN_RE = re.compile(r"^\$(prompt|seed|image_[1-4]|video_1|mask)$")
_MISSING = object()


class FalError(RuntimeError):
    pass


class _Interrupted(Exception):
    pass


def _key():
    key = os.environ.get("FAL_KEY", "").strip()
    if not key:
        raise FalError("FAL_KEY is not set. Set it for your user (Windows: setx FAL_KEY \"<key>\"; key from "
                       "fal.ai/dashboard/keys) and restart ComfyUI.")
    return key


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
    """-> (status, response headers, body). Retries 408/409/429/5xx and connection errors like fal's client."""
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code in (408, 409, 429, 502, 503, 504) and attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise FalError("fal {} {} -> HTTP {}: {}".format(method, url.split("?")[0], e.code, _error_text(body)))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise FalError("fal {} {}: {}".format(method, url.split("?")[0], getattr(e, "reason", e)))


def _json(method, url, key, payload=None, timeout=120):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Authorization": "Key " + key, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    _status, _h, body = _http(method, url, data, headers, timeout)
    return json.loads(body.decode("utf-8")) if body else {}


# ---- upload --------------------------------------------------------------------------------------------------

_cdn_token = {}


def _cdn_auth(key):
    tok = _cdn_token.get(key)
    if not tok or time.time() > tok["refresh_at"]:
        data = _json("POST", REST_URL + "/storage/auth/token?storage_type=fal-cdn-v3", key, {})
        tok = {"header": "{} {}".format(data["token_type"], data["token"]), "refresh_at": time.time() + 300}
        _cdn_token[key] = tok                              # 5 min, well inside its expiry
    return tok["header"]


def _upload(key, data, content_type, file_name, mode):
    """Bytes -> a URL fal models accept: fal's CDN (as its own client does, storage path as fallback) or a
    base64 data URI."""
    if mode == "data URI":
        return "data:{};base64,{}".format(content_type, base64.b64encode(data).decode("ascii"))
    errors = []
    if len(data) <= CDN_MAX:
        try:
            headers = {"Authorization": _cdn_auth(key), "Content-Type": content_type, "X-Fal-File-Name": file_name}
            _s, _h, body = _http("POST", CDN_URL + "/files/upload", data, headers, timeout=600)
            return json.loads(body.decode("utf-8"))["access_url"]
        except (FalError, KeyError, ValueError) as e:
            errors.append(str(e))
    try:
        init = _json("POST", REST_URL + "/storage/upload/initiate?storage_type=gcs", key,
                     {"file_name": file_name, "content_type": content_type})
        _http("PUT", init["upload_url"], data, {"Content-Type": content_type}, timeout=1800)
        return init["file_url"]
    except (FalError, KeyError, ValueError) as e:
        errors.append(str(e))
    raise FalError("upload of {} failed: {}".format(file_name, " / ".join(errors)))


def _png(image, mask=False):
    from PIL import Image
    a = (image.detach().float().clamp(0, 1).cpu().numpy() * 255.0 + 0.5).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(a, "L" if mask else "RGB").save(buf, "PNG", compress_level=4)
    return buf.getvalue()


def _mp4(images, fps):
    """IMAGE batch -> H.264 MP4 bytes (yuv420p, crf 16). Odd sizes get one edge-repeated pixel row / column."""
    import av
    a = (images.detach().float().clamp(0, 1).cpu().numpy() * 255.0 + 0.5).astype(np.uint8)
    h, w = a.shape[1:3]
    if h % 2 or w % 2:
        a = np.pad(a, ((0, 0), (0, h % 2), (0, w % 2), (0, 0)), mode="edge")
    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp4") as out:
        stream = out.add_stream("libx264", rate=Fraction(float(fps)).limit_denominator(1001))
        stream.width, stream.height = a.shape[2], a.shape[1]
        stream.pix_fmt = "yuv420p"
        stream.options = {"crf": "16", "preset": "medium"}
        for f in a:
            frame = av.VideoFrame.from_ndarray(f, format="rgb24")
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    return buf.getvalue()


# ---- arguments -----------------------------------------------------------------------------------------------

def _tokens(obj, found):
    if isinstance(obj, str):
        if TOKEN_RE.match(obj):
            found.add(obj[1:])
    elif isinstance(obj, dict):
        for v in obj.values():
            _tokens(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _tokens(v, found)
    return found


def _fill(obj, values):
    """Replace tokens; a token whose value is _MISSING is dropped from its dict or list."""
    if isinstance(obj, str):
        return values.get(obj[1:], _MISSING) if TOKEN_RE.match(obj) else obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            r = _fill(v, values)
            if r is not _MISSING:
                out[k] = r
        return out
    if isinstance(obj, list):
        out = [r for r in (_fill(v, values) for v in obj) if r is not _MISSING]
        return _MISSING if obj and not out else out      # every item was an unconnected input: drop the key too
    return obj


def _redact(obj):
    """Arguments for the console / info: data URIs shortened."""
    if isinstance(obj, str) and obj.startswith("data:"):
        return obj[:30] + "...({} chars)".format(len(obj))
    if isinstance(obj, dict):
        return {k: _redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


# ---- result --------------------------------------------------------------------------------------------------

VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")


def _kind(url, content_type):
    ct = (content_type or "").lower()
    if url.startswith("data:"):
        ct = ct or url[5:url.find(";")]
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    if ct.startswith("video/") or ext in VIDEO_EXT:
        return "video"
    if ct.startswith("image/") or ext in IMAGE_EXT:
        return "image"
    return None


def _files(obj, out):
    """Every file object ({"url": ..., "content_type": ...}) in the result, in order."""
    if isinstance(obj, dict):
        url = obj.get("url")
        if isinstance(url, str) and (url.startswith("http") or url.startswith("data:")):
            kind = _kind(url, obj.get("content_type"))
            if kind:
                out.append((kind, url))
                return out
        for v in obj.values():
            _files(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _files(v, out)
    elif isinstance(obj, str) and obj.startswith("http"):       # some endpoints return bare URL strings
        kind = _kind(obj, None)
        if kind:
            out.append((kind, obj))
    return out


def _pick(result, path):
    obj = result
    for part in [p for p in path.split(".") if p]:
        if isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        elif isinstance(obj, dict) and part in obj:
            obj = obj[part]
        else:
            raise FalError("result_key '{}': '{}' isn't in the result (keys: {})".format(
                path, part, ", ".join(obj.keys()) if isinstance(obj, dict) else type(obj).__name__))
    return obj


def _download(url):
    if url.startswith("data:"):
        return base64.b64decode(url.split(",", 1)[1])
    return _http("GET", url, timeout=600)[2]


def _decode_image(data):
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.load()
    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    im = im.convert("RGBA") if has_alpha else im.convert("RGB")
    a = np.asarray(im).astype(np.float32) / 255.0
    rgb = torch.from_numpy(a[..., :3].copy())
    alpha = torch.from_numpy(a[..., 3].copy()) if has_alpha else torch.ones(rgb.shape[:2])
    return rgb, alpha


def _decode_video(data):
    import av
    with av.open(io.BytesIO(data)) as c:
        stream = c.streams.video[0]
        fps = float(stream.average_rate) if stream.average_rate else 24.0
        frames = [f.to_ndarray(format="rgb24") for f in c.decode(stream)]
    if not frames:
        raise FalError("the returned video has no frames")
    return torch.from_numpy(np.stack(frames)).float() / 255.0, fps


# ---- node ----------------------------------------------------------------------------------------------------

def _interrupted():
    try:
        import comfy.model_management as mm
        return mm.processing_interrupted()
    except Exception:
        return False


def _progress_text(text, node_id):
    print("[fal]", text)
    try:
        from server import PromptServer
        send = getattr(PromptServer.instance, "send_progress_text", None)
        if send and node_id is not None:
            send(text, node_id)
    except Exception:
        pass


class FalCall:
    """Calls a fal.ai model endpoint through fal's queue (see the module docstring)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "endpoint": ("STRING", {"default": "", "placeholder": "fal-ai/flux-pro/kontext",
                                        "tooltip": "The model's endpoint id, as on its fal.ai page."}),
                "arguments": ("STRING", {"multiline": True, "default": '{\n  "prompt": "$prompt"\n}',
                                         "tooltip": "The endpoint's input as JSON (its API tab on fal.ai). Tokens: "
                                                    "$prompt $seed $image_1-$image_4 $video_1 $mask; a token whose "
                                                    "input isn't connected is dropped."}),
                "prompt": ("STRING", {"multiline": True, "default": "", "tooltip": "Replaces $prompt."}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF, "control_after_generate": True,
                                 "tooltip": "Replaces $seed. Changing it also makes ComfyUI call again when "
                                            "arguments has no $seed."}),
            },
            "optional": {
                "image_1": ("IMAGE",), "image_2": ("IMAGE",), "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "video_1": ("IMAGE", {"tooltip": "Frames sent as an H.264 MP4 at video_fps."}),
                "mask": ("MASK",),
                "video_fps": ("FLOAT", {"default": 24.0, "min": 1.0, "max": 240.0, "step": 0.001}),
                "upload": (["fal storage", "data URI"], {"default": "fal storage",
                                                          "tooltip": "data URI puts the file inside the request: "
                                                                     "no upload, but only for small files."}),
                "result_key": ("STRING", {"default": "", "tooltip": "Dotted path of the result field to output, "
                                                                    "e.g. 'video' or 'images.1'. Empty: the first "
                                                                    "video, else every image."}),
                "timeout_minutes": ("INT", {"default": 30, "min": 1, "max": 600}),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("IMAGE", "MASK", "FLOAT", "STRING", "STRING")
    RETURN_NAMES = ("images", "alpha", "fps", "response", "info")
    FUNCTION = "run"
    CATEGORY = "api node/fal"

    def run(self, endpoint, arguments, prompt, seed, image_1=None, image_2=None, image_3=None, image_4=None,
            video_1=None, mask=None, video_fps=24.0, upload="fal storage", result_key="", timeout_minutes=30,
            unique_id=None):
        endpoint = endpoint.strip().strip("/")
        if endpoint.startswith("http"):
            endpoint = urllib.parse.urlparse(endpoint).path.strip("/")
        if not endpoint:
            raise FalError("endpoint is empty: give the model's id, e.g. fal-ai/flux-pro/kontext")
        try:
            args = json.loads(arguments or "{}")
        except ValueError as e:
            raise FalError("arguments isn't valid JSON: {}".format(e))
        if not isinstance(args, dict):
            raise FalError("arguments must be a JSON object {...}")
        key = _key()

        inputs = {"image_1": image_1, "image_2": image_2, "image_3": image_3, "image_4": image_4,
                  "video_1": video_1, "mask": mask}
        used = _tokens(args, set())
        notes = ["{} connected but not in arguments".format(n) for n, v in inputs.items()
                 if v is not None and n not in used]
        values = {"seed": int(seed)}
        if prompt.strip():
            values["prompt"] = prompt
        for name in sorted(used):
            src = inputs.get(name)
            if src is None:
                continue
            _progress_text("uploading " + name, unique_id)
            if name == "video_1":
                url = _upload(key, _mp4(src, video_fps), "video/mp4", "video_1.mp4", upload)
            elif name == "mask":
                m = src if src.dim() == 3 else src.unsqueeze(0)
                url = _upload(key, _png(m[0], mask=True), "image/png", "mask.png", upload)
            else:
                url = _upload(key, _png(src[0, ..., :3]), "image/png", name + ".png", upload)
            values[name] = url
        payload = _fill(args, values)
        print("[fal] {} {}".format(endpoint, json.dumps(_redact(payload))[:2000]))

        sub = _json("POST", QUEUE_URL + endpoint, key, payload)
        status_url, response_url = sub.get("status_url"), sub.get("response_url")
        cancel_url, request_id = sub.get("cancel_url"), sub.get("request_id", "")
        if not (status_url and response_url):
            raise FalError("unexpected submit response: {}".format(json.dumps(sub)[:500]))
        deadline = time.time() + timeout_minutes * 60
        last, delay, st = None, 1.0, {}
        try:
            while True:
                if _interrupted():
                    raise _Interrupted
                if time.time() > deadline:
                    raise FalError("no result after {} minutes (request {})".format(timeout_minutes, request_id))
                st = _json("GET", status_url + ("&" if "?" in status_url else "?") + "logs=1", key, timeout=60)
                state = st.get("status")
                if state == "COMPLETED":
                    break
                text = ("queued at fal (position {})".format(st.get("queue_position", "?"))
                        if state == "IN_QUEUE" else "running at fal")
                logs = st.get("logs") or []
                if state == "IN_PROGRESS" and logs and isinstance(logs[-1], dict) and logs[-1].get("message"):
                    text += ": " + str(logs[-1]["message"])[:120]
                if text != last:
                    _progress_text(text, unique_id)
                    last = text
                time.sleep(delay)
                delay = min(delay * 1.3, 5.0)
        except _Interrupted:
            self._cancel(cancel_url, key)
            import comfy.model_management as mm
            mm.throw_exception_if_processing_interrupted()
            raise
        except BaseException:
            self._cancel(cancel_url, key)
            raise
        if st.get("error"):
            raise FalError("{} failed ({}): {}".format(endpoint, st.get("error_type") or "error", st["error"]))

        result = _json("GET", response_url, key, timeout=120)
        _progress_text("downloading the result", unique_id)
        picked = _pick(result, result_key) if result_key.strip() else result
        files = _files(picked, [])
        fps = 0.0
        videos = [u for k, u in files if k == "video"]
        images = [u for k, u in files if k == "image"]
        if videos:
            frames, fps = _decode_video(_download(videos[0]))
            alpha = torch.ones(frames.shape[:3])
            got = "video, {} frames at {:g} fps, {}x{}".format(frames.shape[0], fps, frames.shape[2],
                                                               frames.shape[1])
        elif images:
            rgbs, alphas = [], []
            for url in images:
                rgb, a = _decode_image(_download(url))
                if rgbs and rgb.shape != rgbs[0].shape:
                    notes.append("skipped a {}x{} image (first is {}x{})".format(
                        rgb.shape[1], rgb.shape[0], rgbs[0].shape[1], rgbs[0].shape[0]))
                    continue
                rgbs.append(rgb)
                alphas.append(a)
            frames, alpha = torch.stack(rgbs), torch.stack(alphas)
            got = "{} image(s), {}x{}".format(frames.shape[0], frames.shape[2], frames.shape[1])
        else:
            frames, alpha = torch.zeros(1, 64, 64, 3), torch.ones(1, 64, 64)
            got = "no image or video in the result (see response)"
        took = (st.get("metrics") or {}).get("inference_time")
        info = "fal {} request {}: {}{}".format(endpoint, request_id, got,
                                                 ", {:.1f} s inference".format(took) if took else "")
        if notes:
            info += " (" + "; ".join(notes) + ")"
        print("[fal]", info)
        return (frames, alpha, fps, json.dumps(result, indent=2), info)

    @staticmethod
    def _cancel(cancel_url, key):
        if not cancel_url:
            return
        try:
            _json("PUT", cancel_url, key, timeout=30)
            print("[fal] cancel sent")
        except Exception as e:                           # already finished, or fal unreachable
            print("[fal] cancel:", e)


NODE_CLASS_MAPPINGS = {"FalCall": FalCall}
NODE_DISPLAY_NAME_MAPPINGS = {"FalCall": "fal API Call (local)"}
