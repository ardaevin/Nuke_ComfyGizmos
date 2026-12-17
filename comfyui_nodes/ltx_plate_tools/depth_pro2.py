"""Apple Depth Pro 2: metric depth (metres, along the optical axis) for a frame or a whole shot.

Needs Apple's depth_pro_2 package (pip install git+https://github.com/apple-aiml-research/ml-depth-pro-2) and
its weights in models/depthpro2: depthpro2-<s|b|l|h>.safetensors plus depthpro2-focal.safetensors (the focal
length estimator), from the Hugging Face repos apple/DepthPro2-S/-B/-L/-H and apple/DepthPro2-focal. The
weights are licensed for non-commercial research only (Apple Machine Learning Research Model license).
"""
import os

import torch
import torch.nn.functional as F

import comfy.model_management as mm
import comfy.utils
import folder_paths

FOLDER = "depthpro2"
FOCAL_FILE = "depthpro2-focal.safetensors"
PRESET_OF = {"depthpro2-s": "depthpro2-s", "depthpro2-b": "depthpro2-b", "depthpro2-l": "depthpro2-l",
             "depthpro2-h": "depthpro2-h"}
DTYPES = {"bf16": torch.bfloat16, "fp16": torch.float16, "fp32": torch.float32}
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)

folder_paths.add_model_folder_path(FOLDER, os.path.join(folder_paths.models_dir, FOLDER))
if FOLDER in folder_paths.folder_names_and_paths:
    folder_paths.folder_names_and_paths[FOLDER][1].add(".safetensors")

_cache = {}


def _models():
    try:
        names = folder_paths.get_filename_list(FOLDER)
    except KeyError:
        names = []
    return [n for n in names if os.path.basename(n) != FOCAL_FILE] or ["depthpro2-h.safetensors"]


def _load(name, precision):
    key = (name, precision)
    if key in _cache:
        return _cache[key]
    try:
        from depth_pro_2 import DepthPro2
        from depth_pro_2.model import PRESETS
    except ImportError as e:
        raise RuntimeError("Depth Pro 2: Apple's depth_pro_2 package is missing. Install it with ComfyUI's Python: "
                           "pip install git+https://github.com/apple-aiml-research/ml-depth-pro-2") from e
    stem = os.path.splitext(os.path.basename(name))[0].lower()
    preset = next((p for k, p in PRESET_OF.items() if stem.startswith(k)), None)
    if preset is None:
        raise ValueError("Depth Pro 2: can't tell the model size from {!r} - name it depthpro2-s/-b/-l/-h"
                         ".safetensors.".format(name))
    path = folder_paths.get_full_path(FOLDER, name)
    focal = folder_paths.get_full_path(FOLDER, FOCAL_FILE)
    if path is None:
        raise FileNotFoundError("Depth Pro 2: {} is not in models/{}.".format(name, FOLDER))
    c = PRESETS[preset]
    model = DepthPro2(backbone_preset=c.backbone_preset, reassembled_blocks=c.reassembled_blocks,
                      cross_frame_blocks=c.cross_frame_blocks, dims_reassemble=c.dims_reassemble,
                      dim_decoder=c.dim_decoder, fov=focal is not None, precision=DTYPES[precision])
    state = comfy.utils.load_torch_file(path, safe_load=True)
    state = {k: v for k, v in state.items() if not k.startswith("fov.")}
    if focal is not None:
        state.update({"fov." + k: v for k, v in comfy.utils.load_torch_file(focal, safe_load=True).items()})
    model.load_state_dict(state, strict=True)
    model.eval()
    _cache.clear()                                       # one model at a time
    _cache[key] = model
    return model


class DepthPro2Depth:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "images": ("IMAGE",),
            "model": (_models(), {"tooltip": "depthpro2-h (H+) is the best and slowest; s / b / l are lighter."}),
            "precision": (list(DTYPES), {"default": "bf16", "tooltip": "bf16 = as trained. fp16 is closer to fp32."}),
            "focal_mm": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 10000.0, "step": 0.1,
                                   "tooltip": "Lens focal length in mm. 0 = estimate it (one value for the whole "
                                              "shot, from its first window). A known focal makes the scale right."}),
            "sensor_width_mm": ("FLOAT", {"default": 36.0, "min": 0.1, "max": 1000.0, "step": 0.01,
                                          "tooltip": "Width of the sensor area the plate covers (film back), in "
                                                     "mm. Only used with focal_mm."}),
            "window": ("INT", {"default": 16, "min": 2, "max": 64,
                               "tooltip": "Frames looked at together. Fewer = less VRAM, less temporal context."}),
            "overlap": ("INT", {"default": 4, "min": 0, "max": 32, "tooltip": "Frames shared by neighbouring windows."}),
            "scale": ("FLOAT", {"default": 1.0, "min": 0.1, "max": 1.0, "step": 0.05,
                                "tooltip": "Run at a smaller size for speed / VRAM; the depth is scaled back up."}),
            "max_depth": ("FLOAT", {"default": 1000.0, "min": 0.01, "max": 1e7, "step": 1.0,
                                    "tooltip": "Depth is clamped to this (metres). Sky comes back infinite."}),
        }}

    RETURN_TYPES = ("IMAGE", "FLOAT")
    RETURN_NAMES = ("depth", "focal_px")
    FUNCTION = "run"
    CATEGORY = "image/depth"
    DESCRIPTION = ("Apple Depth Pro 2: metric depth in metres (z, along the optical axis), temporally consistent "
                   "over a shot. Output: depth in all three channels. Weights: research use only.")

    def run(self, images, model, precision, focal_mm, sensor_width_mm, window, overlap, scale, max_depth):
        if overlap >= window:
            raise ValueError("Depth Pro 2: overlap must be smaller than window.")
        device = mm.get_torch_device()
        net = _load(model, precision)
        n, h, w, _ = images.shape
        sw, sh = max(32, int(round(w * scale))), max(32, int(round(h * scale)))
        mm.free_memory(8 << 30, device)
        net.to(device)
        mean = torch.tensor(MEAN, device=device).view(3, 1, 1)
        std = torch.tensor(STD, device=device).view(3, 1, 1)

        def frames():
            for i in range(n):
                x = images[i, :, :, :3].to(device).movedim(-1, 0).float()
                if (sw, sh) != (w, h):
                    x = F.interpolate(x[None], size=(sh, sw), mode="bilinear", align_corners=False,
                                      antialias=True)[0]
                yield (x.clamp(0, 1) - mean) / std

        f = focal_mm / sensor_width_mm * sw if focal_mm > 0 else None      # in pixels of the size it runs at
        out = torch.empty((n, h, w), dtype=torch.float32)
        found = 0.0
        bar = comfy.utils.ProgressBar(n)
        try:
            with torch.no_grad():
                for i, p in enumerate(net.infer_video(frames(), window=window, overlap=overlap, f_px=f)):
                    mm.throw_exception_if_processing_interrupted()
                    d = p["depth"]
                    if d is None:
                        raise RuntimeError("Depth Pro 2: no focal length - set focal_mm or add "
                                           "{} to models/{}.".format(FOCAL_FILE, FOLDER))
                    d = torch.nan_to_num(d.float(), nan=max_depth, posinf=max_depth).clamp(0, max_depth)
                    if (sw, sh) != (w, h):
                        d = F.interpolate(d[None, None], size=(h, w), mode="bilinear", align_corners=False)[0, 0]
                    out[i] = d.cpu()
                    found = float(p["focallength_px"]) * w / sw
                    bar.update(1)
        finally:
            net.to("cpu")
            mm.soft_empty_cache()
        return (out[..., None].expand(-1, -1, -1, 3).contiguous(), found)


NODE_CLASS_MAPPINGS = {"DepthPro2Depth": DepthPro2Depth}
NODE_DISPLAY_NAME_MAPPINGS = {"DepthPro2Depth": "Depth Pro 2 - metric depth (local)"}
