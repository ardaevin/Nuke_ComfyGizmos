"""ComfyGizmos for Blender: workflow manifest + API graph -> the prompt ComfyUI runs.

No bpy in here. The manifests and graphs are the Nuke gizmos' own (comfygizmos/workflows); Blender works in
plain sRGB, so the OCIO Read and Write are both set to sRGB Texture and pass the pixels through untouched."""
import copy
import json
import os
import uuid

TEX = "Utility - sRGB - Texture"


def _swap_models(prompt):
    """Model loaders -> the files of the tier the installer set (the settings file the Nuke gizmos use)."""
    try:
        from .shared import models
    except ImportError:                                  # running from the repo, not an installed copy
        return prompt
    return models.swap(prompt, *models.settings(models.read_prefs()))


def load_workflows(folder, ids):
    """{id: manifest} for the given workflow ids whose API graph is next to the manifest."""
    found = {}
    for wf_id in ids:
        path = os.path.join(folder, wf_id + ".json")
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            wf = json.load(f)
        if os.path.isfile(os.path.join(folder, wf["api"])):
            found[wf_id] = wf
    return found


def knob_specs(wf, hide=()):
    """[(knob spec, in the advanced section)] for the knobs that drive the graph, minus the hidden ones."""
    out, advanced = [], False
    for spec in wf.get("knobs", []):
        if spec["type"] == "group":
            advanced = True
            continue
        if spec["type"] == "divider" or spec["name"] in hide:
            continue
        if not (spec.get("node") or spec.get("targets")):   # node-less Nuke knobs (read elsewhere there)
            continue
        out.append((spec, advanced))
    return out


def build_prompt(folder, wf, values, plate, frame, fps, out_dir, out_name, refs, hide=(), last=None):
    """values: {knob name: value as the node wants it}. refs: [{"spec": manifest ref, "path": file,
    "cs": ComfyUI colorspace name, or None = raw, "position": frame index in the clip or None}].
    last=None: a still (plate = one PNG, result one 8-bit PNG). last = a frame number: a clip, plate = a
    %04d PNG sequence frame..last, result a 16-bit PNG sequence with the same numbers. All sRGB."""
    with open(os.path.join(folder, wf["api"]), encoding="utf-8") as f:
        prompt = _swap_models(json.load(f))

    for spec, _ in knob_specs(wf, hide):
        val = values[spec["name"]]
        if spec["type"] == "bool":
            val = bool(val) != bool(spec.get("invert"))       # invert: the node's switch means the opposite
        for t in spec.get("targets") or [{"node": spec["node"], "input": spec["input"]}]:
            prompt[t["node"]]["inputs"][t["input"]] = t["map"].get(str(val), val) if "map" in t else val

    read_id, write_id = wf["read"]["node"], wf["write"]["node"]
    end = frame if last is None else last
    prompt[read_id]["inputs"].update({
        "source": plate, "frame_mode": "single" if last is None else "sequence", "raw_data": False,
        "start_frame": frame, "end_frame": end, "frame_shift": frame, "fps": float(fps),
        "missing_frames": "black", "edge_mode": "hold",
        "input_colorspace": TEX, "output_colorspace": TEX,
    })
    prompt[write_id]["inputs"].update({
        "output_folder": out_dir, "filename": out_name, "container": "sequence", "still_format": "png",
        "bit_depth": "8" if last is None else "16", "first_frame": frame, "last_frame": end, "start_number": frame,
        "source_start": frame, "colorspace_in_name": False, "render_nonce": uuid.uuid4().hex,
        "profile": "none", "auto_colorspace": False, "raw_data": False,
        "from_colorspace": TEX, "output_colorspace": TEX, "fps": float(fps),
    })

    for t in (wf.get("mask_input") or {}).get("unlink_when_off", []):   # Blender never sends the Nuke mask arrow
        prompt[t["node"]]["inputs"].pop(t["input"], None)
    _bypass_refs(prompt, wf, refs)
    base = copy.deepcopy(prompt[read_id])                    # each reference = a copy of the plate's Read
    for ref in refs:
        spec = ref["spec"]
        nid = "cg_" + spec["name"]
        node = copy.deepcopy(base)
        node["inputs"].update({"source": ref["path"], "raw_data": ref["cs"] is None, "frame_mode": "single",
                               "start_frame": frame, "end_frame": frame, "frame_shift": frame})
        if ref.get("position") is not None:                  # a keyframe still: its frame index in the clip
            for t in spec["position"]["targets"]:
                prompt[t["node"]]["inputs"][t["input"]] = ref["position"]
        if ref["cs"]:
            node["inputs"]["input_colorspace"] = ref["cs"]
        prompt[nid] = node
        for t in spec.get("targets", []):
            src = [nid, 0]
            via = t.get("via")                               # a copy of this graph node in between (a downscale)
            if via and via in prompt:
                vid = "{}_{}".format(nid, via)
                prompt[vid] = copy.deepcopy(prompt[via])
                prompt[vid]["inputs"]["image"] = src
                src = [vid, 0]
            prompt[t["node"]]["inputs"][t["input"]] = src
        for t in spec.get("flags", []):                      # switches that turn the ref's branch on
            prompt[t["node"]]["inputs"][t["input"]] = t.get("value", True)
    return prompt


def apply_size(prompt, wf, values, plate_w, plate_h):
    """Manifest 'size' (as the Nuke gizmos' _apply_size): the model's work size from a megapixels knob (or a long
    edge) at the plate's aspect, rounded to a multiple; plate_* targets get the plate size to scale back to.
    Returns 'WxH' or ''."""
    spec = wf.get("size")
    if not spec:
        return ""
    pw, ph = float(plate_w), float(plate_h)
    m = int(spec.get("multiple", 32))
    scale = int(spec.get("output_scale", 1))
    if spec.get("long_edge_knob"):
        edge = float(values[spec["long_edge_knob"]]) / scale
        w = max(m, int(round(edge * min(1.0, pw / ph) / m)) * m)
        h = max(m, int(round(edge * min(1.0, ph / pw) / m)) * m)
    else:
        area = float(values[spec.get("megapixels_knob", "megapixels")]) * 1000000.0
        w = max(m, int(round((area * pw / ph) ** 0.5 / m)) * m)
        h = max(m, int(round((area * ph / pw) ** 0.5 / m)) * m)
    for key, value in (("width", w), ("height", h), ("plate_width", int(pw)), ("plate_height", int(ph)),
                       ("aspect_text", "{}x{}".format(w, h))):
        for t in spec.get(key, []):
            if t["node"] in prompt:
                prompt[t["node"]]["inputs"][t["input"]] = value
    return "{}x{}".format(w * scale, h * scale)


def _bypass_refs(prompt, wf, refs):
    """Manifest ref 'bypass' [{node, outputs: [input name per output]}]: with the ref unset, each node is taken
    out of the graph and whatever used its output k is fed from its input outputs[k] instead."""
    used = {r["spec"]["name"] for r in refs}
    for ref in wf.get("refs", []):
        if ref["name"] in used:
            continue
        for spec in ref.get("bypass", []):
            nid = spec["node"]
            node = prompt.pop(nid)
            for other in prompt.values():
                for key, val in other["inputs"].items():
                    if isinstance(val, list) and len(val) == 2 and val[0] == nid:
                        other["inputs"][key] = node["inputs"][spec["outputs"][val[1]]]


def output_text(outputs, node_id):
    """Text a PreviewAny-style output node showed (the prompt enhancer's rewrite), or ''."""
    if not outputs or not node_id:
        return ""
    texts = (outputs.get(node_id) or {}).get("text") or []
    return "\n".join(str(t) for t in texts).strip()


def build_tatami_prompt(folder, wf, values, mode, source, scale, out_dir, stem):
    """Comfy Tatami (one graph, two sources). mode 'image': source = an image file, scale = whether to scale it
    down to 'max size' first; mode 'text': MiniMax H3 Image makes the texture from the prompt. Every map gets its
    own OCIO Write: <out_dir>/<stem>_<map>. Returns (prompt, {map: Write node id})."""
    with open(os.path.join(folder, wf["api"]), encoding="utf-8") as f:
        prompt = _swap_models(json.load(f))
    for spec, _ in knob_specs(wf):
        val = values[spec["name"]]
        if spec["type"] == "bool":
            val = bool(val)
        for t in spec.get("targets") or [{"node": spec["node"], "input": spec["input"]}]:
            if t["node"] in prompt:
                prompt[t["node"]]["inputs"][t["input"]] = t["map"].get(str(val), val) if "map" in t else val
    text = mode == "text"
    for nid in wf["image_nodes"] if text else wf["text_nodes"]:
        prompt.pop(nid, None)
    if text:
        src = list(wf["text_source"])
    else:
        prompt[wf["read"]["node"]]["inputs"].update({
            "source": source, "frame_mode": "single", "raw_data": False, "start_frame": 1, "end_frame": 1,
            "frame_shift": 1, "fps": 24.0, "missing_frames": "black", "edge_mode": "hold",
            "input_colorspace": TEX, "output_colorspace": TEX,
        })
        src = list(wf["image_source"])
        if not scale:                                    # already small enough: straight from the Read
            prompt.pop(wf["scale_node"], None)
            src = [wf["read"]["node"], 0]
    for nid, inp in wf["source_inputs"]:
        prompt[nid]["inputs"][inp] = src
    writes = {}
    for name, nid in wf["maps"].items():
        if nid not in prompt:
            continue
        prompt[nid]["inputs"].update({
            "output_folder": out_dir, "filename": "{}_{}".format(stem, name), "container": "sequence",
            "still_format": "png", "first_frame": 1, "last_frame": 1, "start_number": 1, "source_start": 1,
            "colorspace_in_name": False, "render_nonce": uuid.uuid4().hex, "profile": "none",
            "auto_colorspace": False, "from_colorspace": TEX, "output_colorspace": TEX, "fps": 24.0,
        })
        writes[name] = nid
    return prompt, writes
