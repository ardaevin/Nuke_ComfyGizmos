"""Local helpers (not a published pack) for running LTX IC-LoRAs on VFX plates.

Plate Prep    : fit a plate inside the model's max size (aspect kept, never upscaled), edge-pad
                (not stretch) to multiples of 32, and pad the frame count to 8n+1 by holding
                the last frame, as the LTX-2.5 Alpha Gen model card asks.
Plate Restore : undo all of that on the result - drop pad frames and pad pixels, then scale
                back to the plate's original resolution - so the output lines up 1:1 with
                the source frames in comp.
Plate Aspect Pad : for models with a fixed aspect-ratio list (Gemini / Nano Banana 2): pad the
                plate (right / bottom, edge-replicate) up to the nearest listed ratio and hand that
                ratio to the model, so Plate Restore crops the pad off instead of stretching.
                The "- Gemini Pro" variant uses Gemini 3 Pro Image's (Nano Banana Pro) shorter list.
Veo Video Frames : every frame of a Veo clip (VEO_VIDEO paths) as an IMAGE batch, for OCIO Write.
Outpaint Canvas / Restore : plate + extensions (plate pixels) -> a /64 working canvas and its mask, and back to
                the extended frame at plate scale with the plate area exactly at (extend_left, extend_top).
fal API Call  : any fal.ai model endpoint, arguments as JSON with $image_1 / $video_1 / ... tokens (fal_call.py).
Nano Banana 3 - Vertex AI : gemini-nano-banana-3 on your own Google Cloud project (nano_banana3.py), plus a
                Plate Aspect Pad variant with its 14 ratios.

web/plate_path_tokens.js : {plate_dir} / {plate_name} placeholders for OCIO Write's
                output_folder / filename, filled from the upstream OCIO Read at queue time.
"""
import torch
import torch.nn.functional as F


def _resize(images, w, h, hdr=False):
    if images.shape[1] == h and images.shape[2] == w:
        return images
    x = images.movedim(-1, 1)  # B,H,W,C -> B,C,H,W
    x = F.interpolate(x, size=(h, w), mode="bicubic", align_corners=False, antialias=True)
    x = x.movedim(1, -1)
    # bicubic overshoots; HDR keeps highlights above 1.0 and only drops negative light
    return x.clamp(min=0.0) if hdr else x.clamp(0.0, 1.0)


class LTXPlatePrep:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "max_width": ("INT", {"default": 1920, "min": 64, "max": 8192, "step": 32,
                                      "tooltip": "Largest working width. Alpha Gen: up to 1920."}),
                "max_height": ("INT", {"default": 1088, "min": 64, "max": 8192, "step": 32,
                                       "tooltip": "Largest working height. Alpha Gen: up to 1088."}),
                "scale": ("FLOAT", {"default": 1.0, "min": 0.1, "max": 1.0, "step": 0.05,
                                    "tooltip": "Extra downscale for speed / VRAM (1.0 = largest size that fits)."}),
                "max_frames": ("INT", {"default": 145, "min": 1, "max": 100000,
                                       "tooltip": "Refuse longer ranges. Alpha Gen leaks RGB into the matte above 145 frames: split the shot."}),
            },
            "optional": {
                "spatial_pad": ("BOOLEAN", {"default": True,
                                            "tooltip": "Pad width/height to multiples of 32. Turn OFF for Tiled Fusion "
                                                       "workflows: they fit the plate to their own canvas, and a padded "
                                                       "aspect makes them pick a different (larger) canvas."}),
            },
        }

    RETURN_TYPES = ("IMAGE", "INT", "INT", "INT", "INT", "INT", "INT", "INT", "INT", "STRING")
    RETURN_NAMES = ("images", "width", "height", "length",
                    "orig_frames", "orig_width", "orig_height", "work_width", "work_height", "info")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    def run(self, images, max_width, max_height, scale, max_frames, spatial_pad=True):
        n, h0, w0 = images.shape[0], images.shape[1], images.shape[2]
        if n > max_frames:
            raise ValueError(f"Plate Prep: {n} frames is over the {max_frames}-frame limit. "
                             f"Set a shorter start/end range and run the shot in parts.")
        s = min(1.0, max_width / w0, max_height / h0) * scale
        ww, wh = max(32, int(round(w0 * s / 2) * 2)), max(32, int(round(h0 * s / 2) * 2))
        x = _resize(images, ww, wh)
        pw, ph = ((-ww) % 32, (-wh) % 32) if spatial_pad else (0, 0)
        if pw or ph:  # replicate edges: no hard black border for the model to matte
            x = F.pad(x.movedim(-1, 1), (0, pw, 0, ph), mode="replicate").movedim(1, -1)
        pf = (1 - n) % 8
        if pf:
            x = torch.cat([x, x[-1:].repeat(pf, 1, 1, 1)], 0)
        info = (f"source {w0}x{h0} {n}f -> work {ww}x{wh}, padded {ww + pw}x{wh + ph} "
                f"{n + pf}f (8n+1)")
        print(f"[LTX Plate Prep] {info}")
        return (x, ww + pw, wh + ph, n + pf, n, w0, h0, ww, wh, info)


class LTXPlateRestore:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "orig_frames": ("INT", {"default": 1, "min": 1, "max": 100000, "forceInput": True}),
                "orig_width": ("INT", {"default": 64, "min": 1, "max": 16384, "forceInput": True}),
                "orig_height": ("INT", {"default": 64, "min": 1, "max": 16384, "forceInput": True}),
                "work_width": ("INT", {"default": 64, "min": 1, "max": 16384, "forceInput": True}),
                "work_height": ("INT", {"default": 64, "min": 1, "max": 16384, "forceInput": True}),
            },
            "optional": {
                "range": (["0-1 (matte / SDR)", "HDR (no upper clip)"],
                          {"default": "0-1 (matte / SDR)",
                           "tooltip": "HDR keeps scene-linear values above 1.0 when scaling back to plate size."}),
                "padded_width": ("INT", {"default": 0, "min": 0, "max": 16384, "forceInput": True,
                                         "tooltip": "Plate Prep's width output. Unconnected = assume pad to /32."}),
                "padded_height": ("INT", {"default": 0, "min": 0, "max": 16384, "forceInput": True,
                                          "tooltip": "Plate Prep's height output. Unconnected = assume pad to /32."}),
                "output_size": (["plate size", "keep upscale"],
                                {"default": "plate size",
                                 "tooltip": "keep upscale: when the model returns a larger image than Plate Prep "
                                            "sent (e.g. Tiled Fusion's 2x/4x), output the plate aspect at that "
                                            "larger size instead of scaling back down."}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("images", "matte")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    def run(self, images, orig_frames, orig_width, orig_height, work_width, work_height,
            range="0-1 (matte / SDR)", output_size="plate size", padded_width=0, padded_height=0):
        # Plate Prep padded work_* up to the next multiple of 32. The model may hand back that
        # canvas at another size (Tiled Fusion upscales, and may stretch to its own canvas), so
        # crop the pad off proportionally per axis rather than by pixel count.
        pad_w = padded_width or work_width + (-work_width) % 32
        pad_h = padded_height or work_height + (-work_height) % 32
        crop_w = max(1, round(work_width * images.shape[2] / pad_w))
        crop_h = max(1, round(work_height * images.shape[1] / pad_h))
        x = images[:orig_frames, :crop_h, :crop_w, :3]
        w, h = orig_width, orig_height
        if output_size == "keep upscale":
            k = crop_w / work_width  # model scale factor relative to the plate-sized work area
            w, h = max(2, int(round(orig_width * k / 2) * 2)), max(2, int(round(orig_height * k / 2) * 2))
        x = _resize(x, w, h, hdr=range.startswith("HDR"))
        return (x, x[..., 0].clone())


# Same list (same order) as the Google GenMedia pack's GEMINI_31_FLASH_IMAGE_ASPECT_RATIO, so the
# aspect_ratio output validates against Gemini31FlashImage's aspect_ratio combo.
GEMINI_31_ASPECT_RATIOS = ["1:1", "1:4", "4:1", "1:8", "8:1", "2:3", "3:2", "3:4", "4:3",
                           "4:5", "5:4", "9:16", "16:9", "21:9"]
# ... and GEMINI_3_PRO_IMAGE_ASPECT_RATIO, for Gemini3ProImage (Nano Banana Pro).
GEMINI_3_PRO_ASPECT_RATIOS = ["1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"]


class PlateAspectPad:
    RATIOS = GEMINI_31_ASPECT_RATIOS

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"images": ("IMAGE",)}}

    RETURN_TYPES = ("IMAGE", GEMINI_31_ASPECT_RATIOS, "INT", "INT", "STRING")
    RETURN_NAMES = ("images", "aspect_ratio", "padded_width", "padded_height", "info")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    def run(self, images):
        h, w = images.shape[1], images.shape[2]
        best = None
        for name in self.RATIOS:
            a, b = (int(v) for v in name.split(":"))
            # only ever pad (grow one axis), never crop the plate
            if a * h >= b * w:
                pw, ph = -(-h * a // b), h
            else:
                pw, ph = w, -(-w * b // a)
            if best is None or pw * ph < best[1] * best[2]:
                best = (name, pw, ph)
        name, pw, ph = best
        x = images
        if pw > w or ph > h:
            x = F.pad(x.movedim(-1, 1), (0, pw - w, 0, ph - h), mode="replicate").movedim(1, -1)
        info = f"plate {w}x{h} ({w / h:.3f}) -> {name}, padded {pw}x{ph}"
        print(f"[Plate Aspect Pad] {info}")
        return (x, name, pw, ph, info)


class PlateAspectPadGeminiPro(PlateAspectPad):
    RATIOS = GEMINI_3_PRO_ASPECT_RATIOS
    RETURN_TYPES = ("IMAGE", GEMINI_3_PRO_ASPECT_RATIOS, "INT", "INT", "STRING")


class VeoVideoFrames:
    """Google GenMedia's Veo nodes return file paths (VEO_VIDEO); its own converter samples at most 120 frames.
    This reads every frame of one clip (0-1 sRGB, as decoded) plus its fps."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video_paths": ("VEO_VIDEO",)},
                "optional": {"index": ("INT", {"default": 0, "min": 0, "max": 3,
                                               "tooltip": "Which clip, when Veo returned several."})}}

    RETURN_TYPES = ("IMAGE", "FLOAT")
    RETURN_NAMES = ("frames", "fps")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    def run(self, video_paths, index=0):
        import os
        import cv2
        import numpy as np
        paths = [p for p in (video_paths or []) if p and os.path.isfile(p)]
        if not paths:
            raise RuntimeError("Veo returned no video file (blocked by a safety filter, or the call failed) - "
                               "see the ComfyUI console")
        cap = cv2.VideoCapture(paths[min(index, len(paths) - 1)])
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        frames = []
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        cap.release()
        if not frames:
            raise RuntimeError("could not read any frame from " + paths[0])
        return (torch.from_numpy(np.stack(frames)).float() / 255.0, fps)


class LTXOutpaintCanvas:
    """Plate -> outpaint canvas for the LTX in/outpainting IC-LoRA. The plate keeps its aspect and is scaled (up or
    down) so plate + extensions fit max_width x max_height; the canvas is rounded up to multiples of 64 (the extra
    goes to the extended sides and is cropped off again by Outpaint Restore). mask = 1 where the model generates."""

    @classmethod
    def INPUT_TYPES(cls):
        ext = {"default": 0, "min": 0, "max": 16384, "step": 1}
        return {
            "required": {
                "images": ("IMAGE",),
                "extend_left": ("INT", dict(ext, default=240, tooltip="Plate pixels to add on the left.")),
                "extend_right": ("INT", dict(ext, default=240, tooltip="Plate pixels to add on the right.")),
                "extend_top": ("INT", dict(ext, tooltip="Plate pixels to add at the top.")),
                "extend_bottom": ("INT", dict(ext, tooltip="Plate pixels to add at the bottom.")),
                "max_width": ("INT", {"default": 1920, "min": 128, "max": 8192, "step": 64,
                                      "tooltip": "Largest working canvas (stage 2). The upstream workflow uses 1920x1088."}),
                "max_height": ("INT", {"default": 1088, "min": 128, "max": 8192, "step": 64}),
                "max_frames": ("INT", {"default": 241, "min": 1, "max": 100000,
                                       "tooltip": "Refuse longer ranges: split the shot."}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "LTX_OUTPAINT_GEOM", "INT", "INT", "STRING")
    RETURN_NAMES = ("images", "mask", "geometry", "width", "height", "info")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    @staticmethod
    def _split(extra, a, b):
        """Where the rounding extra goes: to the extended side(s), centred if both or neither."""
        if a and not b:
            return extra, 0
        if b and not a:
            return 0, extra
        return extra // 2, extra - extra // 2

    def run(self, images, extend_left, extend_right, extend_top, extend_bottom, max_width, max_height, max_frames):
        n, h0, w0 = images.shape[0], images.shape[1], images.shape[2]
        if n > max_frames:
            raise ValueError(f"Outpaint Canvas: {n} frames is over the {max_frames}-frame limit. "
                             f"Set a shorter start/end range and run the shot in parts.")
        l, r, t, b = extend_left, extend_right, extend_top, extend_bottom
        if not (l or r or t or b):
            raise ValueError("Outpaint Canvas: set at least one extend_* value (plate pixels to add).")
        mw, mh = max_width // 64 * 64, max_height // 64 * 64
        tw, th = w0 + l + r, h0 + t + b
        s = min(mw / tw, mh / th)
        while True:
            pw, ph = max(2, int(round(w0 * s))), max(2, int(round(h0 * s)))
            L, R, T, B = (int(round(v * s)) for v in (l, r, t, b))
            need_w, need_h = L + pw + R, T + ph + B
            cw, ch = -(-need_w // 64) * 64, -(-need_h // 64) * 64
            if cw <= mw and ch <= mh:
                break
            s *= 0.995
        ex_l, _ = self._split(cw - need_w, l, r)
        ex_t, _ = self._split(ch - need_h, t, b)
        x0, y0 = ex_l + L, ex_t + T
        canvas = torch.full((n, ch, cw, 3), 0.5, dtype=images.dtype)
        canvas[:, y0:y0 + ph, x0:x0 + pw] = _resize(images[..., :3], pw, ph)
        mask = torch.ones((n, ch, cw), dtype=torch.float32)
        mask[:, y0:y0 + ph, x0:x0 + pw] = 0.0
        pf = (1 - n) % 8                       # LTX wants 8n+1 frames: hold the last one
        if pf:
            canvas = torch.cat([canvas, canvas[-1:].repeat(pf, 1, 1, 1)], 0)
            mask = torch.cat([mask, mask[-1:].repeat(pf, 1, 1)], 0)
        geom = {"orig_frames": n, "plate_w": w0, "plate_h": h0, "l": l, "t": t, "out_w": tw, "out_h": th,
                "x0": x0, "y0": y0, "sx": pw / w0, "sy": ph / h0, "cw": cw, "ch": ch}
        info = (f"plate {w0}x{h0} {n}f + L{l} R{r} T{t} B{b} -> {tw}x{th}; canvas {cw}x{ch} "
                f"(plate {pw}x{ph} at {x0},{y0}, scale {s:.3f}), {n + pf}f (8n+1)")
        print(f"[LTX Outpaint Canvas] {info}")
        return (canvas, mask, geom, cw, ch, info)


class LTXOutpaintRestore:
    """Outpaint canvas -> the extended frame in plate pixels: (plate + extensions) in size, the plate area exactly
    where the plate is (left/top offset = extend_left/extend_top), pad frames dropped."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"images": ("IMAGE",), "geometry": ("LTX_OUTPAINT_GEOM",)}}

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("images", "plate_area", "info")
    FUNCTION = "run"
    CATEGORY = "image/LTX plate"

    def run(self, images, geometry):
        import comfy.model_management
        g = geometry
        x = images[:g["orig_frames"], ..., :3]
        ow, oh = g["out_w"], g["out_h"]
        # output pixel centre (X+0.5) -> canvas position, pixel-edge convention, normalised for grid_sample
        u = g["x0"] + (torch.arange(ow, dtype=torch.float32) + 0.5 - g["l"]) * g["sx"]
        v = g["y0"] + (torch.arange(oh, dtype=torch.float32) + 0.5 - g["t"]) * g["sy"]
        gx, gy = 2.0 * u / g["cw"] - 1.0, 2.0 * v / g["ch"] - 1.0
        grid = torch.stack(torch.meshgrid(gy, gx, indexing="ij")[::-1], -1).unsqueeze(0)  # 1,H,W,(x,y)
        shrink = g["sx"] > 1.01 or g["sy"] > 1.01  # plate was enlarged into the canvas: prefilter going back down
        dev = comfy.model_management.get_torch_device()
        out = []
        for i in range(0, x.shape[0], 8):
            c = x[i:i + 8].to(dev).movedim(-1, 1).float()
            if shrink:  # normalised coordinates don't depend on the canvas resolution
                c = F.interpolate(c, size=(max(2, round(g["ch"] / g["sy"])), max(2, round(g["cw"] / g["sx"]))),
                                  mode="bicubic", align_corners=False, antialias=True)
            o = F.grid_sample(c, grid.to(dev).expand(c.shape[0], -1, -1, -1), mode="bicubic",
                              padding_mode="border", align_corners=False)
            out.append(o.clamp(0.0, 1.0).movedim(1, -1).cpu())
        out = torch.cat(out, 0).to(images.dtype)
        area = torch.zeros((out.shape[0], oh, ow), dtype=torch.float32)
        area[:, g["t"]:g["t"] + g["plate_h"], g["l"]:g["l"] + g["plate_w"]] = 1.0
        info = f"{out.shape[0]}f {ow}x{oh}, plate {g['plate_w']}x{g['plate_h']} at x={g['l']} y={g['t']} (from top-left)"
        return (out, area, info)


NODE_CLASS_MAPPINGS = {"LTXPlatePrep": LTXPlatePrep, "LTXPlateRestore": LTXPlateRestore,
                       "PlateAspectPad": PlateAspectPad, "PlateAspectPadGeminiPro": PlateAspectPadGeminiPro,
                       "VeoVideoFrames": VeoVideoFrames,
                       "LTXOutpaintCanvas": LTXOutpaintCanvas, "LTXOutpaintRestore": LTXOutpaintRestore}
NODE_DISPLAY_NAME_MAPPINGS = {"LTXPlatePrep": "LTX Plate Prep (local)",
                              "LTXPlateRestore": "LTX Plate Restore (local)",
                              "PlateAspectPad": "Plate Aspect Pad (local)",
                              "PlateAspectPadGeminiPro": "Plate Aspect Pad - Gemini Pro (local)",
                              "VeoVideoFrames": "Veo Video Frames (local)",
                              "LTXOutpaintCanvas": "LTX Outpaint Canvas (local)",
                              "LTXOutpaintRestore": "LTX Outpaint Restore (local)"}

from .fal_call import NODE_CLASS_MAPPINGS as _FAL_NODES, NODE_DISPLAY_NAME_MAPPINGS as _FAL_NAMES  # noqa: E402
NODE_CLASS_MAPPINGS.update(_FAL_NODES)
NODE_DISPLAY_NAME_MAPPINGS.update(_FAL_NAMES)

from .nano_banana3 import NB3_ASPECT_RATIOS, NODE_CLASS_MAPPINGS as _NB3_NODES, \
    NODE_DISPLAY_NAME_MAPPINGS as _NB3_NAMES  # noqa: E402


class PlateAspectPadNanoBanana3(PlateAspectPad):
    """Pads to the nearest of Nano Banana 3's 14 ratios; its ratio output type is the NB3 node's own list."""
    RATIOS = [r for r in NB3_ASPECT_RATIOS if r != "auto"]
    RETURN_TYPES = ("IMAGE", NB3_ASPECT_RATIOS, "INT", "INT", "STRING")


NODE_CLASS_MAPPINGS.update(_NB3_NODES, PlateAspectPadNanoBanana3=PlateAspectPadNanoBanana3)
NODE_DISPLAY_NAME_MAPPINGS.update(_NB3_NAMES, PlateAspectPadNanoBanana3="Plate Aspect Pad - Nano Banana 3 (local)")

from .depth_pro2 import NODE_CLASS_MAPPINGS as _DP2_NODES, NODE_DISPLAY_NAME_MAPPINGS as _DP2_NAMES  # noqa: E402
NODE_CLASS_MAPPINGS.update(_DP2_NODES)
NODE_DISPLAY_NAME_MAPPINGS.update(_DP2_NAMES)

WEB_DIRECTORY = "./web"


def _install_placeholder():
    """LTX Alpha Gen's optional start-image input names this image (it isn't used for the matte): put it in
    ComfyUI's input folder, so nobody has to copy it there by hand."""
    import os
    import shutil
    try:
        import folder_paths
        name = "_ltx_no_image_placeholder.png"
        dst = os.path.join(folder_paths.get_input_directory(), name)
        if not os.path.isfile(dst):
            shutil.copy2(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), dst)
    except Exception as e:                               # never stop the pack loading over it
        print("[ltx_plate_tools] could not copy the placeholder image to ComfyUI's input folder:", e)


_install_placeholder()
