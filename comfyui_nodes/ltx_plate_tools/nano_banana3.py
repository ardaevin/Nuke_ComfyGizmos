"""Nano Banana 3 (gemini-nano-banana-3) on Google Vertex AI, billed to your own Google Cloud project.

Calls Vertex AI's REST API directly (google-auth + requests), not through google-genai: the features below need
google-genai >= 3.8, and upgrading it can break Google's GenMedia pack and google-cloud-aiplatform.
Auth: Application Default Credentials (gcloud auth application-default login).

Modes (Google's guide, 2026-12):
  edit        edit image 1 by the prompt (refs = images 2..14), or text to image with no image
  transparent RGBA PNG: an isolated subject on a transparent background
  layers      image 1 split back to front into an opaque background plate (gaps filled in) + transparent
              foreground layers; one output image per layer
  mask edit   only where 'mask' is white is changed (binary mask, at most ~2K, output = the sent size)
  upscale     image 1 upscaled to 2K / 4K / 8K, no prompt
Always: 'global' region only; no temperature / top_p / top_k / seed (Nano Banana 3 answers 400)."""
import base64
import io
import json
import math
import os
import time

import numpy as np
import torch
from PIL import Image

MODEL = "gemini-nano-banana-3"
# the aspect ratios Nano Banana 3 takes; Plate Aspect Pad - Nano Banana 3 returns this exact list as its type
NB3_ASPECT_RATIOS = ["auto", "1:1", "3:2", "2:3", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9",
                     "1:4", "4:1", "1:8", "8:1"]
MODES = ["edit", "transparent", "layers", "mask edit", "upscale"]
IMAGE_SIZES = ["1K", "2K", "4K", "8K"]
THINKING = ["MINIMAL", "MEDIUM", "HIGH"]
THRESHOLDS = ["BLOCK_NONE", "BLOCK_ONLY_HIGH", "BLOCK_MEDIUM_AND_ABOVE", "BLOCK_LOW_AND_ABOVE"]
MAX_IMAGES = 14
MASK_MAX_PX, MASK_MIN_PX = 2048 * 2048, 512 * 512      # binary mask edits: ~0.26 - 4.2 MP
UPSCALE_8K_MIN_PX = 2100000                             # direct 8K needs a bigger input; else 2K first
CATEGORIES = (("HARM_CATEGORY_HATE_SPEECH", "hate"), ("HARM_CATEGORY_DANGEROUS_CONTENT", "dangerous"),
              ("HARM_CATEGORY_SEXUALLY_EXPLICIT", "sexual"), ("HARM_CATEGORY_HARASSMENT", "harassment"),
              ("HARM_CATEGORY_IMAGE_HATE", "hate"), ("HARM_CATEGORY_IMAGE_DANGEROUS_CONTENT", "dangerous"),
              ("HARM_CATEGORY_IMAGE_SEXUALLY_EXPLICIT", "sexual"), ("HARM_CATEGORY_IMAGE_HARASSMENT", "harassment"))


def _png_b64(arr):
    """HxWxC (C = 1, 3 or 4) 0-1 float array -> base64 PNG."""
    a = (np.clip(arr, 0, 1) * 255.0 + 0.5).astype(np.uint8)
    if a.shape[-1] == 1:
        a = a[..., 0]
    buf = io.BytesIO()
    Image.fromarray(a).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _image_part(arr, role=None):
    part = {"inlineData": {"mimeType": "image/png", "data": _png_b64(arr)}}
    if role:
        part["imageMetadata"] = {"referenceType": role}
    return part


def _resize(arr, w, h, nearest=False):
    img = Image.fromarray((np.clip(arr, 0, 1) * 255.0 + 0.5).astype(np.uint8).squeeze())
    img = img.resize((w, h), Image.NEAREST if nearest else Image.LANCZOS)
    out = np.asarray(img).astype(np.float32) / 255.0
    return out[..., None] if out.ndim == 2 else out


def _fit_pixels(w, h, lo, hi):
    """(w, h) scaled (aspect kept, even sizes) into [lo, hi] pixels."""
    k = 1.0
    if w * h > hi:
        k = math.sqrt(hi / float(w * h))
    elif w * h < lo:
        k = math.sqrt(lo / float(w * h))
    return max(2, int(w * k) // 2 * 2), max(2, int(h * k) // 2 * 2)


def _layers_prompt(layers, extra):
    names = [n.strip() for n in (layers or "").replace("\n", ",").split(",") if n.strip()]
    if names:
        order = "; ".join("{}) {}".format(i + 2, n) for i, n in enumerate(names))
        text = ("Decompose this image into separate raster layers, in back-to-front order: 1) the background "
                "plate: everything except the layers below removed and the gaps filled in naturally, fully opaque; "
                "{}. Each of those is its own transparent layer holding only that element, at the full image "
                "size and in its exact original position, with clean edges.".format(order))
    else:
        text = ("Decompose this image into separate raster layers, in back-to-front order: first an opaque "
                "background plate with the foreground elements removed and the gaps filled in naturally, then one "
                "transparent layer per main foreground element, each at the full image size and in its exact "
                "original position, with clean edges.")
    return text + (" " + extra.strip() if extra and extra.strip() else "")


def _retryable(status, text):
    return status in (429, 500, 502, 503, 504) or "RESOURCE_EXHAUSTED" in text or "UNAVAILABLE" in text


class NanoBanana3Vertex:
    @classmethod
    def INPUT_TYPES(cls):
        safety = (THRESHOLDS, {"default": "BLOCK_NONE"})
        optional = {"image{}".format(i): ("IMAGE",) for i in range(1, MAX_IMAGES + 1)}
        optional.update({
            "mask": ("MASK", {"tooltip": "mask edit: white = change, black = keep (image 1's size, or its top-left "
                                         "part when image 1 was padded)."}),
            "layers": ("STRING", {"default": "", "tooltip": "layers: the foreground layers, back to front, comma "
                                                            "separated (e.g. 'car, person'). Empty = the model "
                                                            "picks. The background plate is always layer 1."}),
            "system_instruction": ("STRING", {"multiline": True, "default": ""}),
            "gcp_project_id": ("STRING", {"default": "", "tooltip": "Google Cloud project billed for the call. "
                                                                    "Empty = GOOGLE_CLOUD_PROJECT."}),
            "gcp_region": ("STRING", {"default": "global",
                                      "tooltip": "Nano Banana 3 only answers in 'global' (regional endpoints: 404)."}),
            "timeout_minutes": ("INT", {"default": 15, "min": 1, "max": 120}),
            "hate_speech_threshold": safety, "dangerous_content_threshold": safety,
            "sexually_explicit_threshold": safety, "harassment_threshold": safety,
        })
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "mode": (MODES, {"default": "edit"}),
                "aspect_ratio": (NB3_ASPECT_RATIOS, {"default": "16:9", "tooltip": "auto: the model picks from the "
                                                                                   "prompt (falls back to 16:9)."}),
                "image_size": (IMAGE_SIZES, {"default": "4K", "tooltip": "8K is about 67 MP and slow (minutes)."}),
                "thinking_level": (THINKING, {"default": "MEDIUM", "tooltip": "How much the model plans before it "
                                                                             "draws. MEDIUM = Google's default."}),
            },
            "optional": optional,
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING", "INT")
    RETURN_NAMES = ("images", "alpha", "text", "count")
    FUNCTION = "run"
    CATEGORY = "api node/google"

    # ------------------------------------------------------------------ request
    def _call(self, project, region, body, timeout):
        import google.auth
        import requests
        from google.auth.transport.requests import Request
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        host = "aiplatform.googleapis.com" if region == "global" else "{}-aiplatform.googleapis.com".format(region)
        url = "https://{}/v1/projects/{}/locations/{}/publishers/google/models/{}:generateContent".format(
            host, project, region, MODEL)
        for attempt in range(4):
            if not creds.valid:
                creds.refresh(Request())
            try:
                r = requests.post(url, json=body, timeout=timeout,
                                  headers={"Authorization": "Bearer " + creds.token,
                                           "x-goog-user-project": project})
            except requests.RequestException as e:
                if attempt == 3:
                    raise RuntimeError("Nano Banana 3: {}".format(e)) from e
                status, text = 503, str(e)
            else:
                if r.ok:
                    return r.json()
                status, text = r.status_code, r.text
                if not _retryable(status, text) or attempt == 3:
                    try:
                        msg = r.json()["error"]["message"]
                    except Exception:
                        msg = text[:800]
                    raise RuntimeError("Nano Banana 3: HTTP {}: {}".format(status, msg))
            wait = 5 * 2 ** attempt
            print("[Nano Banana 3] HTTP {} - retrying in {} s".format(status, wait))
            time.sleep(wait)

    @staticmethod
    def _images(response):
        """[(HxWx4 float array)] and the text of a generateContent response."""
        feedback = response.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise RuntimeError("Nano Banana 3 blocked the prompt: {}".format(feedback["blockReason"]))
        cands = response.get("candidates") or []
        if not cands or not (cands[0].get("content") or {}).get("parts"):
            reason = cands[0].get("finishReason") if cands else "no candidates"
            raise RuntimeError("Nano Banana 3 returned nothing ({}).".format(reason))
        out, texts = [], []
        for part in cands[0]["content"]["parts"]:
            if part.get("thought"):
                continue
            data = part.get("inlineData") or {}
            if data.get("data") and data.get("mimeType", "").startswith("image/") and "svg" not in data["mimeType"]:
                img = Image.open(io.BytesIO(base64.b64decode(data["data"]))).convert("RGBA")
                out.append(np.asarray(img).astype(np.float32) / 255.0)
            elif part.get("text"):
                texts.append(part["text"])
        if not out:
            raise RuntimeError("Nano Banana 3 returned no image" + (": " + " ".join(texts)[:500] if texts else "."))
        return out, "\n".join(texts)

    # ------------------------------------------------------------------ run
    def run(self, prompt, mode, aspect_ratio, image_size, thinking_level, mask=None, layers="",
            system_instruction="", gcp_project_id="", gcp_region="global", timeout_minutes=15,
            hate_speech_threshold="BLOCK_NONE", dangerous_content_threshold="BLOCK_NONE",
            sexually_explicit_threshold="BLOCK_NONE", harassment_threshold="BLOCK_NONE", **images):
        project = (gcp_project_id or "").strip() or os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        if not project:
            raise RuntimeError("Nano Banana 3: no Google Cloud project - set gcp_project_id or GOOGLE_CLOUD_PROJECT.")
        region = (gcp_region or "global").strip()
        timeout = 60 * int(timeout_minutes)

        frames = []                                         # every input image, in order (batches flattened)
        for i in range(1, MAX_IMAGES + 1):
            batch = images.get("image{}".format(i))
            if batch is not None:
                frames.extend(f.cpu().numpy() for f in batch)
        if len(frames) > MAX_IMAGES:
            raise RuntimeError("Nano Banana 3 takes at most {} input images.".format(MAX_IMAGES))

        levels = {"hate": hate_speech_threshold, "dangerous": dangerous_content_threshold,
                  "sexual": sexually_explicit_threshold, "harassment": harassment_threshold}
        gen = {"responseModalities": ["TEXT", "IMAGE"],
               "thinkingConfig": {"thinkingLevel": thinking_level, "includeThoughts": False}}
        img_cfg = {"imageOutputOptions": {"mimeType": "image/png"}}
        body = {"safetySettings": [{"category": c, "threshold": levels[k]} for c, k in CATEGORIES]}
        if system_instruction.strip() and mode not in ("mask edit", "upscale"):
            body["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
        note = ""

        if mode == "upscale":
            if not frames:
                raise RuntimeError("Nano Banana 3 upscale needs an image.")
            size = "2K" if image_size == "1K" else image_size
            src = frames[0][..., :3]
            if size == "8K" and src.shape[0] * src.shape[1] < UPSCALE_8K_MIN_PX:
                # direct 8K needs ~2.1 MP in: go to 2K first (as Google's guide says)
                first = self._call(project, region, dict(body, contents=[{"role": "user", "parts": [_image_part(src)]}],
                                                         generationConfig={"responseModalities": ["IMAGE"],
                                                                           "imageConfig": dict(img_cfg, task="UPSCALE",
                                                                                               imageSize="2K")}),
                                   timeout)
                src = self._images(first)[0][0][..., :3]
                note = "upscaled to 2K first (8K needs a bigger input)"
            body.update(contents=[{"role": "user", "parts": [_image_part(src)]}],
                        generationConfig={"responseModalities": ["IMAGE"],
                                          "imageConfig": dict(img_cfg, task="UPSCALE", imageSize=size)})
        elif mode == "mask edit":
            if not frames:
                raise RuntimeError("Nano Banana 3 mask edit needs an image (image 1).")
            if mask is None:
                raise RuntimeError("Nano Banana 3 mask edit needs a mask (white = change).")
            base = frames[0][..., :3]
            h, w = base.shape[:2]
            m = mask[0].cpu().numpy() if mask.dim() == 3 else mask.cpu().numpy()
            canvas = np.zeros((h, w), np.float32)           # image 1 may be padded (right / bottom): pad = keep
            mh, mw = min(h, m.shape[0]), min(w, m.shape[1])
            if m.shape[0] > h or m.shape[1] > w:
                canvas = _resize(m[..., None], w, h, nearest=True)[..., 0]
            else:
                canvas[:mh, :mw] = m[:mh, :mw]
            canvas = (canvas > 0.5).astype(np.float32)
            if not canvas.any():
                raise RuntimeError("Nano Banana 3 mask edit: the mask is empty (it needs some white).")
            sw, sh = _fit_pixels(w, h, MASK_MIN_PX, MASK_MAX_PX)
            if (sw, sh) != (w, h):
                base = _resize(base, sw, sh)
                canvas = (_resize(canvas[..., None], sw, sh, nearest=True)[..., 0] > 0.5).astype(np.float32)
                note = "sent at {}x{} (mask edits take 0.26-4.2 MP)".format(sw, sh)
            parts = [_image_part(base, "BASE_IMAGE"), _image_part(canvas[..., None], "MASK")]
            parts += [_image_part(f[..., :3]) for f in frames[1:]]
            parts.append({"text": prompt})
            body.update(contents=[{"role": "user", "parts": parts}],
                        generationConfig=dict(gen, imageConfig=img_cfg))
        else:
            text = prompt
            if mode == "layers" and frames:
                text = _layers_prompt(layers, prompt)
            elif mode == "layers":                          # text to image, delivered in layers
                text = (prompt.strip() + " Deliver it as separate raster layers, back to front: an opaque background "
                        "plate, then one transparent layer per foreground element ({}), each at the full image size "
                        "and in its position.".format(layers.strip() or "the model's choice"))
            cfg = dict(img_cfg, imageSize=image_size)
            if aspect_ratio != "auto":
                cfg["aspectRatio"] = aspect_ratio
            if mode == "transparent":
                cfg["background"] = "TRANSPARENT"
            parts = [{"text": text}] + [_image_part(f[..., :3]) for f in frames]
            body.update(contents=[{"role": "user", "parts": parts}], generationConfig=dict(gen, imageConfig=cfg))

        out, reply = self._images(self._call(project, region, body, timeout))
        if mode != "layers":
            out = out[:1]
        h, w = out[0].shape[:2]
        resized = [o if o.shape[:2] == (h, w) else _resize(o, w, h) for o in out]   # one batch: one size
        if any(o.shape[:2] != (h, w) for o in out):
            note = (note + "; " if note else "") + "layers of other sizes were scaled to the first"
        arr = np.stack(resized)
        rgb = torch.from_numpy(np.ascontiguousarray(arr[..., :3]))
        alpha = torch.from_numpy(np.ascontiguousarray(arr[..., 3]))
        if mode not in ("transparent", "layers"):
            alpha = torch.ones_like(alpha)
        info = "\n".join(t for t in (note, reply) if t)
        if note:
            print("[Nano Banana 3] " + note)
        return (rgb, alpha, info, int(rgb.shape[0]))


NODE_CLASS_MAPPINGS = {"NanoBanana3Vertex": NanoBanana3Vertex}
NODE_DISPLAY_NAME_MAPPINGS = {"NanoBanana3Vertex": "Nano Banana 3 - Vertex AI (local)"}
