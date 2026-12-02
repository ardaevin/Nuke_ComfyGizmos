"""Comfy Gizmos Addon (ComfyGizmos for Blender) - ComfyUI workflows driven from the camera view.

3D Viewport > Sidebar > ComfyGizmos. The plate is a viewport render of the active camera at the current
frame (what you see in the viewport, overlays off, saved as sRGB through the Standard view). The result
comes back as an sRGB PNG and is shown as that camera's background image. Every render is a new take
(v001, v002 ...) in its own folder: <output folder>/<blend>/<camera>/<workflow>/v###/ with the plate, the
result and take.json (the settings it was made with). Settings are kept per camera.

Clip workflows (LTX Layout to Render) send a frame range instead: a Solid playblast (or a Cycles render) of the
camera, and get back a PNG sequence shown as an image-sequence background. Their stills (first / mid / last)
can be takes of the other workflows on the same camera.

Shares the workflow files and the ComfyUI client with the Nuke gizmos; install.py --blender copies them in."""

bl_info = {
    "name": "Comfy Gizmos Addon",
    "author": "ardaevin",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > ComfyGizmos",
    "description": "ComfyUI workflows driven from the camera view (Nano Banana Pro, LTX Layout)",
    "category": "3D View",
}

import json
import os
import re
import textwrap
import threading
import time

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, \
    PointerProperty, StringProperty

from . import graph
from .shared import client, colorspace, models

WORKFLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shared", "workflows")
# Workflows offered in Blender, the manifest knobs that mean nothing here (everything is sRGB in and out), and
# Blender's own knob defaults (the manifests are the Nuke gizmos').
BLENDER_WORKFLOWS = {
    "nano_banana_pro": {"hide": ["highlights", "gcp_project"],      # GCP project: the add-on preferences
                        "defaults": {"prompt": "Turn this 3D render into a real photograph. Keep the exact layout, "
                                               "camera angle and every object\u2019s shape and position."}},
    # clip: sends the frame range. highlights: the layout is display-referred sRGB, there is nothing above 1
    "ltx_layout": {"hide": ["highlights"], "clip": True},
}
NUKE_PREFS = models.PREFS_FILE    # the settings shared with the Nuke gizmos (GCP project, tier, picked gizmos)
POLL_SECONDS = 2.0
NO_CONTACT_SECONDS = 300          # keep trying this long when ComfyUI doesn't answer (it can be too busy to reply)
RESULT_TAG = "comfygizmos"        # custom property on the result images = which background images are ours

WF = {}                           # wf id -> manifest
_JOBS = {}                        # (camera object name, wf id) -> job dict, while a render is in flight
_ENUM_CACHE = {}                  # dynamic enum items must stay referenced while Blender shows them
_CLASSES = []


class _Abort(Exception):
    pass


def _prefs():
    return bpy.context.preferences.addons[__package__].preferences


def _clean(text):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text or "").strip("_") or "untitled"


def _redraw():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _camera(context):
    """The camera the viewport looks through: its local camera, else the scene camera."""
    space = context.space_data
    if space is not None and space.type == "VIEW_3D" and space.use_local_camera and space.camera:
        return space.camera
    return context.scene.camera


def _settings(cam, wf_id):
    return getattr(cam, "cg_" + wf_id, None) if cam is not None else None


def _is_clip(wf_id):
    return bool(BLENDER_WORKFLOWS[wf_id].get("clip"))


def _position_specs(wf):
    """The node-less knobs that place a keyframe still in the clip (LTX 'mid frame')."""
    names = {r["position"]["knob"] for r in wf.get("refs", []) if r.get("position", {}).get("knob")}
    return [k for k in wf.get("knobs", []) if k.get("name") in names]


# --------------------------------------------------------------------------- preferences / takes

class CG_Prefs(bpy.types.AddonPreferences):
    bl_idname = __package__

    host: StringProperty(name="ComfyUI address", default=client.DEFAULT_HOST)
    output_root: StringProperty(
        name="Output folder", default="//comfy", subtype="DIR_PATH",
        description="Where plates and results go (// = next to the .blend). Under it: <blend>/<camera>/<workflow>/v###")
    gcp_project: StringProperty(
        name="GCP project",
        description="Google Cloud project billed for the Nano Banana (Vertex AI) calls. Empty = the Nuke gizmos' "
                    "setting in ~/.nuke/comfygizmos_prefs.json, then the GOOGLE_CLOUD_PROJECT environment variable")

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "host")
        col.prop(self, "output_root")
        col.prop(self, "gcp_project")


class CG_Take(bpy.types.PropertyGroup):
    version: IntProperty()
    frame: IntProperty()          # a still's frame; a clip's first frame
    last: IntProperty()           # a clip's last frame (0 = a still)
    path: StringProperty()        # the result image
    folder: StringProperty()      # the take's folder (plate, result, take.json)


def _take(s, version):
    return next((t for t in s.takes if t.version == version), None)


def _is_seq(take):
    return take.last > take.frame


def _take_label(take):
    if _is_seq(take):
        return "v{:03d}  (frames {}-{})".format(take.version, take.frame, take.last)
    return "v{:03d}  (frame {})".format(take.version, take.frame)


def _take_items(self, context):
    items = [(str(t.version), _take_label(t), t.path, t.version)
             for t in sorted(self.takes, key=lambda t: -t.version)] or [("0", "no takes yet", "", 0)]
    _ENUM_CACHE[self.as_pointer()] = items
    return items


def _shown_changed(self, context):
    take = _take(self, int(self.shown or 0))
    if take is not None:
        try:
            _show_on_camera(self.id_data, _load_result(take, self.id_data), take)
        except _Abort as e:
            self.status = str(e)


def _load_result(take, cam):
    if not os.path.isfile(take.path):
        raise _Abort("v{:03d}: the result file is gone ({})".format(take.version, take.path))
    path = os.path.normpath(take.path)
    img = next((i for i in bpy.data.images if not i.get(BG_TAG) and i.filepath
                and os.path.normpath(bpy.path.abspath(i.filepath)) == path), None)
    if img is None:                                 # not load(check_existing): it could hand back the bg copy
        img = bpy.data.images.load(take.path, check_existing=False)
    img[RESULT_TAG] = 1
    if _is_seq(take) and img.source != "SEQUENCE":
        img.source = "SEQUENCE"
    try:
        img.colorspace_settings.name = "sRGB"
    except TypeError:
        pass
    return img


def _our_background(cam):
    """The camera background image entry that shows our results (None if there is none yet)."""
    if cam is None or cam.type != "CAMERA":
        return None
    for bg in cam.data.background_images:
        if bg.image is not None and bg.image.get(RESULT_TAG):
            return bg
    return None


BG_TAG = "comfygizmos_bg"                       # a result's camera-background copy: the file it shows
BG_WORKAROUND = {"ACEScg": "sRGB Encoded AP1"}  # working space -> colour space the background copy gets


def _background_image(img):
    """The image the camera background should show. Blender 5 bug: with an ACEScg working space the viewport
    draws background images' working-space values as if they were Rec.709 (muted, darker). A copy tagged
    sRGB Encoded AP1 lands in ACEScg unconverted, which cancels it. The compositor keeps the plain sRGB one."""
    working = getattr(getattr(bpy.data, "colorspace", None), "working_space", "")
    cs = BG_WORKAROUND.get(working)
    if cs is None:
        return img
    path = os.path.normpath(bpy.path.abspath(img.filepath))
    copy = next((i for i in bpy.data.images if i.get(BG_TAG) == path), None)
    if copy is None:
        copy = bpy.data.images.load(path, check_existing=False)
        copy.source = img.source
        copy.name = img.name + " (camera bg)"
        copy[BG_TAG] = path
        copy[RESULT_TAG] = 1
    try:
        if copy.colorspace_settings.name != cs:
            copy.colorspace_settings.name = cs
    except TypeError:                               # not in this OCIO config: show the plain one
        return img
    return copy


def _sequence_frames(user, take):
    """An image user (background, Image node) plays a take's sequence on its own frame numbers."""
    if take is None or not _is_seq(take):
        return
    for attr, val in (("frame_start", take.frame), ("frame_offset", take.frame - 1),
                      ("frame_duration", take.last - take.frame + 1), ("use_cyclic", False),
                      ("use_auto_refresh", True)):
        try:
            setattr(user, attr, val)
        except (AttributeError, TypeError, ValueError):
            pass


def _show_on_camera(cam, img, take=None):
    img = _background_image(img)
    bg = _our_background(cam)
    if bg is None:
        bg = cam.data.background_images.new()
        bg.alpha = 1.0
        bg.display_depth = "FRONT"
        bg.frame_method = "STRETCH"                 # the result is the camera frame at render size
        bg.show_expanded = False
    bg.image = img
    _sequence_frames(bg.image_user, take)
    bg.show_background_image = True
    cam.data.show_background_images = True


# --------------------------------------------------------------------------- per-workflow settings (per camera)

def _prop(spec):
    label, tip = spec.get("label", spec["name"]), spec.get("tooltip", "")
    kind = spec["type"]
    if kind in ("multiline", "string"):
        return StringProperty(name=label, description=tip, default=spec.get("default", ""))
    if kind == "bool":
        return BoolProperty(name=label, description=tip, default=bool(spec.get("default", False)))
    if kind == "int":
        kw = {k: int(spec[k]) for k in ("min", "max") if k in spec}
        return IntProperty(name=label, description=tip, default=int(spec.get("default", 0)), **kw)
    if kind == "float":
        kw = {k: float(spec[k]) for k in ("min", "max") if k in spec}
        return FloatProperty(name=label, description=tip, default=float(spec.get("default", 0.0)), **kw)
    if kind == "choice":
        values, labels = spec["values"], spec.get("labels") or spec["values"]
        default = spec.get("default", values[0])
        idx = values.index(default) if default in values else (labels.index(default) if default in labels else 0)
        return EnumProperty(name=label, description=tip, default=str(idx),
                            items=[(str(i), labels[i], "") for i in range(len(values))])
    raise ValueError("knob type '{}' is not supported in Blender".format(kind))


def _value(s, spec):
    """A knob's value as the graph wants it."""
    raw = getattr(s, "k_" + spec["name"])
    if spec["type"] == "choice":
        return spec["values"][int(raw)]
    if spec["type"] == "int":
        return int(raw)
    if spec["type"] == "float":
        return float(raw)
    return raw


def _hide(wf_id):
    return BLENDER_WORKFLOWS[wf_id].get("hide", [])


def _gcp_project(wf_id):
    """The add-on preference, else the Nuke gizmos' knob default, else GOOGLE_CLOUD_PROJECT; '' if none."""
    project = _prefs().gcp_project.strip()
    if not project:
        try:
            project = ((models.read_prefs().get("knob_defaults") or {}).get(wf_id) or {}).get("gcp_project", "")
        except AttributeError:
            project = ""
    return (project or os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip()


def _settings_class(wf_id, wf):
    ann = {}
    defaults = BLENDER_WORKFLOWS[wf_id].get("defaults", {})
    for spec, _ in graph.knob_specs(wf, _hide(wf_id)):
        if spec["name"] in defaults:
            spec = dict(spec, default=defaults[spec["name"]])
        ann["k_" + spec["name"]] = _prop(spec)
    for spec in _position_specs(wf):
        ann["k_" + spec["name"]] = _prop(spec)
    for ref in wf.get("refs", []):
        ann["ref_" + ref["name"]] = PointerProperty(
            type=bpy.types.Image, name=ref["name"],
            description="A still image file, or a take of this camera (the button next to it). Its colour "
                        "space setting is used (sRGB, Linear Rec.709, ACEScg ...)")
    clip = _is_clip(wf_id)
    if clip:
        ann.update({
            "use_range": BoolProperty(name="custom range", default=False,
                                      description="Send only these frames. Off = the scene's frame range"),
            "frame_first": IntProperty(name="first", default=1, min=0),
            "frame_last": IntProperty(name="last", default=100, min=0),
            "max_frames": IntProperty(
                name="max frames", default=int(wf.get("max_frames") or 241), min=1,
                description=(wf.get("max_frames_input") or {}).get("tooltip", "") + " More frames than this "
                            "are not sent"),
        })
    ann.update({
        "takes": CollectionProperty(type=CG_Take),
        "shown": EnumProperty(name="take", items=_take_items, update=_shown_changed,
                              description="Which take the camera background shows"),
        "status": StringProperty(),
        "state": StringProperty(),
        "refined": StringProperty(),
        "seed_increment": BoolProperty(name="new seed each render", default=False,
                                       description="Add 1 to the seed after every render"),
        "show_advanced": BoolProperty(name="advanced", default=False),
        "plate_mode": EnumProperty(name="plate", default="SOLID" if clip else "CYCLES", items=(
            ("CYCLES", "Cycles", "Render with Cycles (render settings: samples, denoise, size) and send that, "
                                 "whatever the viewport shows. Blender waits for the render" +
                                 (" - of every frame" if clip else ""), "SHADING_RENDERED", 0),
            ("SOLID", "Solid", "A Solid-shaded viewport grab through the camera, whatever the viewport shows. "
                               "Fast" + (" (a playblast)" if clip else ""), "SHADING_SOLID", 1))),
    })
    return type("CG_PG_" + wf_id, (bpy.types.PropertyGroup,), {"__annotations__": ann})


# --------------------------------------------------------------------------- the plate: a viewport render

def _view3d(context):
    area = context.area if context.area is not None and context.area.type == "VIEW_3D" else None
    if area is None:
        area = next((a for a in context.window.screen.areas if a.type == "VIEW_3D"), None)
    if area is None:
        raise _Abort("no 3D viewport is open")
    region = next((r for r in area.regions if r.type == "WINDOW"), None)
    return area, region


def _engine_name(engine):
    return engine.replace("BLENDER_", "").replace("_", " ").title()


def _set_range(scene, first, last):
    """Scene frame range; in an order Blender doesn't clamp (start > end pushes the end, and back)."""
    if first > scene.frame_end:
        scene.frame_end = last
        scene.frame_start = first
    else:
        scene.frame_start = first
        scene.frame_end = last


def _capture(context, path, mode="CYCLES", frames=None):
    """The plate, whatever the viewport shows: mode CYCLES = a Cycles render (render settings, compositor and
    sequencer off; the scene's engine is switched to Cycles for it if needed); mode SOLID = a Solid viewport
    grab through the camera, overlays and outline off. Saved as 8-bit sRGB PNG through the Standard view (so
    the round trip is plain sRGB). frames=(first, last): the whole range, path = a .%04d.png pattern.
    Everything changed is put back. Returns the status text."""
    scene = context.scene
    undo = []

    def tmp(obj, attr, value):
        try:
            old = getattr(obj, attr)
            setattr(obj, attr, value)
            undo.append((obj, attr, old))
        except (AttributeError, TypeError, ValueError):
            pass

    fmt = scene.render.image_settings
    media, file_format = getattr(fmt, "media_type", None), fmt.file_format
    frame, old_range = scene.frame_current, (scene.frame_start, scene.frame_end)
    try:
        tmp(fmt, "media_type", "IMAGE")                       # Blender 5: before file_format
        tmp(fmt, "file_format", "PNG")
        tmp(fmt, "color_mode", "RGB")
        tmp(fmt, "color_depth", "8")
        tmp(fmt, "color_management", "OVERRIDE")
        tmp(fmt.display_settings, "display_device", "sRGB")
        vs = fmt.view_settings
        tmp(vs, "view_transform", "Standard")
        tmp(vs, "look", "None")
        tmp(vs, "exposure", 0.0)
        tmp(vs, "gamma", 1.0)
        tmp(vs, "use_curve_mapping", False)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if frames:
            _set_range(scene, *frames)
            tmp(scene, "frame_step", 1)
            tmp(scene.render, "filepath", path.replace("%04d", "####")[:-len(".png")])
            tmp(scene.render, "use_file_extension", True)
            tmp(scene.render, "use_overwrite", True)
            tmp(scene.render, "use_placeholder", False)

        if mode == "SOLID":
            area, region = _view3d(context)
            space = area.spaces.active
            tmp(space.region_3d, "view_perspective", "CAMERA")
            tmp(space.overlay, "show_overlays", False)        # also hides our result on the camera background
            tmp(space.shading, "type", "SOLID")
            tmp(space.shading, "show_object_outline", False)  # Solid's outline is shading, not an overlay
            with context.temp_override(window=context.window, area=area, region=region):
                bpy.ops.render.opengl(write_still=False, view_context=True, animation=bool(frames))
            used = "Solid playblast" if frames else "Solid viewport grab"
        else:
            engine = scene.render.engine
            tmp(scene.render, "engine", "CYCLES")
            if scene.render.engine != "CYCLES":
                raise _Abort("couldn't switch the render engine to Cycles (is the Cycles add-on on?)")
            tmp(scene.render, "use_compositing", False)
            tmp(scene.render, "use_sequencer", False)
            space = context.space_data
            if space is not None and space.type == "VIEW_3D" and space.use_local_camera and space.camera:
                tmp(scene, "camera", space.camera)            # the camera the viewport looks through
            if bpy.ops.render.render(write_still=False, animation=bool(frames)) != {"FINISHED"}:
                raise _Abort("the Cycles render was cancelled")
            used = "Cycles render"
            if engine != "CYCLES":
                used += " (scene engine is {})".format(_engine_name(engine))

        if frames:
            missing = [f for f in range(frames[0], frames[1] + 1) if not os.path.isfile(path % f)]
            if missing:
                raise _Abort("{} of {} layout frames were not written (first missing: {})".format(
                    len(missing), frames[1] - frames[0] + 1, path % missing[0]))
            return used + ", frames {}-{}".format(*frames)
        img = bpy.data.images.get("Render Result")
        if img is None:
            raise _Abort("the render made no image")
        img.save_render(path, scene=scene)
        if not os.path.isfile(path):
            raise _Abort("the plate could not be saved to " + path)
        return used
    finally:
        for obj, attr, old in reversed(undo):
            try:
                setattr(obj, attr, old)
            except (AttributeError, TypeError, ValueError):
                pass
        try:                                                  # media type first, then its file format
            if media is not None:
                fmt.media_type = media
            fmt.file_format = file_format
        except (AttributeError, TypeError, ValueError):
            pass
        if frames:
            _set_range(scene, *old_range)
            scene.frame_set(frame)


# --------------------------------------------------------------------------- rendering

def _take_root(scene, cam, wf):
    root = _prefs().output_root.strip() or "//comfy"
    if root.startswith("//") and not bpy.data.filepath:
        raise _Abort("save the .blend first (the output folder is next to it), or set an absolute "
                     "output folder in the add-on preferences")
    root = os.path.normpath(bpy.path.abspath(root))
    blend = os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "untitled"
    return os.path.join(root, _clean(blend), _clean(cam.name), wf["suffix"]).replace("\\", "/")


def _next_version(folder):
    found = [int(m.group(1)) for m in (re.match(r"^v(\d+)$", n) for n in
                                       (os.listdir(folder) if os.path.isdir(folder) else [])) if m]
    return max(found, default=0) + 1


def _image_file(img, what):
    if img.source != "FILE":
        raise _Abort("{}: '{}' is not a still image file".format(what, img.name))
    if img.is_dirty:
        raise _Abort("{}: '{}' has unsaved changes - save it first".format(what, img.name))
    path = os.path.normpath(bpy.path.abspath(img.filepath, library=img.library)).replace("\\", "/")
    if not os.path.isfile(path):
        raise _Abort("{}: '{}' has no file on disk ({})".format(what, img.name, path))
    return path


def _ref_position(s, ref, first, count):
    """A keyframe still's place in the clip sent, as a frame index (0 .. count-1). 'at': 'last' = the last
    frame; {'knob': name} = that knob's frame number, 0 = the middle."""
    pos = ref["position"]
    if pos.get("at") == "last":
        return count - 1
    value = int(getattr(s, "k_" + pos["knob"], 0))
    if value == 0:
        return (count - 1) // 2
    if not first <= value < first + count:
        raise _Abort("'{}' frame {} is outside the frames sent ({}-{})".format(
            ref["name"], value, first, first + count - 1))
    return value - first


def _refs(s, wf, available, first=0, count=1):
    out = []
    for ref in wf.get("refs", []):
        img = getattr(s, "ref_" + ref["name"])
        if img is None:
            if ref.get("required"):
                what = ref["required"] if isinstance(ref["required"], str) else "it is required"
                raise _Abort("set '{}' - {}".format(ref["name"], what))
            continue
        path = _image_file(img, ref["name"])
        name = img.colorspace_settings.name
        if name == "Non-Color" or getattr(img.colorspace_settings, "is_data", False):
            cs = None
        else:
            cs = colorspace.to_comfy(name, available)
            if not cs:
                raise _Abort("{}: colour space '{}' has no match in ComfyUI's OCIO config".format(ref["name"], name))
        position = _ref_position(s, ref, first, count) if ref.get("position") else None
        out.append({"spec": ref, "path": path, "cs": cs, "image": img.name, "position": position})
    return out


def render(context, wf_id):
    wf, scene = WF[wf_id], context.scene
    cam = _camera(context)
    if cam is None or cam.type != "CAMERA":
        raise _Abort("no active camera")
    s = _settings(cam, wf_id)
    key = (cam.name, wf_id)
    if key in _JOBS:
        raise _Abort("a render is already running for this camera - Cancel it first")
    host = _prefs().host.strip() or client.DEFAULT_HOST
    if not client.is_up(host):
        raise _Abort("ComfyUI is not running at " + host)

    gcp = next((k for k in wf.get("knobs", []) if k.get("name") == "gcp_project"), None)
    project = _gcp_project(wf_id) if gcp else ""
    if gcp and not project:
        raise _Abort("set the GCP project in Preferences > Add-ons > ComfyGizmos (billed for {})".format(wf["label"]))

    clip = _is_clip(wf_id)
    if clip:
        frame, last = (s.frame_first, s.frame_last) if s.use_range else (scene.frame_start, scene.frame_end)
        count = last - frame + 1
        if count < 1:
            raise _Abort("empty frame range {}-{}".format(frame, last))
        if count > s.max_frames:
            raise _Abort("{} frames ({}-{}) - 'max frames' is {}. Raise it (advanced) or send a shorter range"
                         .format(count, frame, last, s.max_frames))
    else:
        frame = last = scene.frame_current
        count = 1
    folder = _take_root(scene, cam, wf)
    version = _next_version(folder)
    take_dir = "{}/v{:03d}".format(folder, version)
    name = "{}_{}_v{:03d}".format(_clean(cam.name), wf["suffix"], version)
    available = client.colorspaces(host)
    refs = _refs(s, wf, available, frame, count)

    if clip:
        plate = "{}/{}_layout.%04d.png".format(take_dir, name)
        plate_from = _capture(context, plate, s.plate_mode, (frame, last))
    else:
        plate = "{}/{}_plate.png".format(take_dir, name)
        plate_from = _capture(context, plate, s.plate_mode)

    specs = graph.knob_specs(wf, _hide(wf_id))
    values = {spec["name"]: _value(s, spec) for spec, _ in specs}
    values.update({spec["name"]: _value(s, spec) for spec in _position_specs(wf)})
    fps = scene.render.fps / (scene.render.fps_base or 1.0)
    prompt = graph.build_prompt(WORKFLOW_DIR, wf, values, plate, frame, fps, take_dir, name, refs, _hide(wf_id),
                                last if clip else None)
    mfi = wf.get("max_frames_input")
    if clip and mfi:
        prompt[mfi["node"]]["inputs"][mfi["input"]] = s.max_frames
    if gcp:
        prompt[gcp["node"]]["inputs"][gcp["input"]] = project
    result = client.write_first_path(host, prompt[wf["write"]["node"]]["inputs"])
    prompt_id = client.submit(host, prompt)

    notes = [("layout: " if clip else "plate: ") + plate_from]
    notes += ["{} at frame {}".format(r["spec"]["name"], frame + r["position"]) for r in refs
              if r.get("position") is not None]
    if "seed" in values:
        notes.append("seed {}".format(values["seed"]))
        if s.seed_increment:
            s.k_seed = values["seed"] + 1
    try:
        with open("{}/take.json".format(take_dir), "w", encoding="utf-8") as f:
            json.dump({"workflow": wf_id, "camera": cam.name, "frame": frame, "last": last, "version": version,
                       "values": values, "refs": {r["spec"]["name"]: {"path": r["path"], "image": r["image"]}
                                                  for r in refs},
                       "plate": plate, "plate_from": plate_from, "result": result, "prompt_id": prompt_id,
                       "blend": bpy.data.filepath, "time": time.strftime("%Y-%m-%d %H:%M:%S")},
                      f, indent=2, ensure_ascii=False)
    except OSError as e:
        print("[ComfyGizmos] take.json not saved:", e)

    enh = wf.get("enhancer")
    refining = enh and values.get(enh["after"])
    job = {"key": key, "wf_id": wf_id, "camera": cam.name, "host": host, "prompt_id": prompt_id,
           "result": result, "version": version, "frame": frame, "last": last if clip else 0, "folder": take_dir,
           "enhancer_node": enh["output_node"] if refining else None,
           "started": time.time(), "notes": "; ".join(notes), "poll": ("queued", None)}
    _JOBS[key] = job
    threading.Thread(target=_poll, args=(job,), daemon=True).start()
    s.state, s.status = "queued", "queued - v{:03d}, {}".format(
        version, "frames {}-{}".format(frame, last) if clip else "frame {}".format(frame))
    return job


def _poll(job):
    """Background thread: asks ComfyUI how the job is doing. Only writes into the job dict - Blender data is
    touched by _tick on the main thread."""
    last_ok = time.time()
    while not job.get("stop"):
        try:
            job["poll"] = client.status(job["host"], job["prompt_id"])
            job["no_contact"] = False
            last_ok = time.time()
        except client.ComfyError as e:
            job["no_contact"] = True
            if time.time() - last_ok > NO_CONTACT_SECONDS:
                job["poll"] = ("error", "no answer from ComfyUI for {} min ({})".format(NO_CONTACT_SECONDS // 60, e))
        if job["poll"][0] in ("done", "error", "missing"):
            return
        time.sleep(POLL_SECONDS)


def _tick():
    changed = False
    for key, job in list(_JOBS.items()):
        cam = bpy.data.objects.get(job["camera"])
        s = _settings(cam, job["wf_id"])
        if s is None:                                       # camera deleted or renamed
            job["stop"] = True
            del _JOBS[key]
            continue
        state, info = job["poll"]
        if state in ("done", "error", "missing"):
            del _JOBS[key]
            _finish(job, s, state, info)
            changed = True
            continue
        secs = int(time.time() - job["started"])
        if job.get("no_contact"):
            text = "no answer from ComfyUI yet ({}s) - still trying".format(secs)
        elif state == "queued":
            text = "queued ({} ahead) - v{:03d}".format(info, job["version"]) if info else "queued"
        else:
            text = "rendering v{:03d} - {}s".format(job["version"], secs)
        if s.status != text:
            s.status, s.state = text, state
            changed = True
    if _sync_texts() or changed:
        _redraw()
    return 0.5


# --------------------------------------------------------------------------- text knobs edited in the Text Editor

TEXT_TAG = "comfygizmos_knob"                                 # text block custom property: camera / wf / knob
_SYNCED = {}                                                  # text name -> the value both sides last agreed on


def _text_target(text):
    """(settings, knob) a text block edits, or (None, None)."""
    link = text.get(TEXT_TAG)
    if not link:
        return None, None
    s = _settings(bpy.data.objects.get(link.get("camera", "")), link.get("wf", ""))
    knob = "k_" + link.get("knob", "")
    return (s, knob) if s is not None and hasattr(s, knob) else (None, None)


def _sync_texts():
    """Text Editor -> knob while typing; knob -> text when it changed elsewhere (use refined, take settings)."""
    changed = False
    for text in bpy.data.texts:
        s, knob = _text_target(text)
        if s is None:
            continue
        t, p = text.as_string().strip(), getattr(s, knob)
        last = _SYNCED.get(text.name)
        if t != p:
            if last is None or p == last:                     # edited in the Text Editor
                setattr(s, knob, t)
                changed = True
            else:                                             # the knob changed: show it in the text
                text.from_string(p)
        _SYNCED[text.name] = getattr(s, knob)
    return changed


def _text_for(s, cam, wf_id, knob):
    for text in bpy.data.texts:
        link = text.get(TEXT_TAG)
        if link and (link.get("camera"), link.get("wf"), link.get("knob")) == (cam.name, wf_id, knob):
            break
    else:
        spec = next((k for k in WF[wf_id].get("knobs", []) if k.get("name") == knob), {})
        text = bpy.data.texts.new("{} {} {}".format(cam.name, WF[wf_id]["label"], spec.get("label", knob)))
        text[TEXT_TAG] = {"camera": cam.name, "wf": wf_id, "knob": knob}
    value = getattr(s, "k_" + knob)
    if text.as_string().strip() != value:
        text.from_string(value)
    _SYNCED[text.name] = value
    return text


def _show_text(context, text):
    """Show the text in a Text Editor: one already showing it, else any Text Editor, else a new window."""
    editors = [(w, a) for w in context.window_manager.windows for a in w.screen.areas if a.type == "TEXT_EDITOR"]
    pick = next(((w, a) for w, a in editors if a.spaces.active.text == text), None) or (editors[0] if editors else None)
    if pick is None:
        before = set(context.window_manager.windows[:])
        bpy.ops.wm.window_new()
        win = next((w for w in context.window_manager.windows if w not in before), None)
        if win is None:
            raise _Abort("couldn't open a window for the Text Editor")
        area = max(win.screen.areas, key=lambda a: a.width * a.height)
        area.type = "TEXT_EDITOR"
        pick = (win, area)
    area = pick[1]
    space = area.spaces.active
    space.text = text
    space.show_word_wrap = True
    space.show_line_numbers = False
    space.show_syntax_highlight = False
    area.tag_redraw()


def _finish(job, s, state, info):
    secs = int(time.time() - job["started"])
    if state != "done":
        if job.get("cancelled"):
            s.state, s.status = "cancelled", "cancelled"
        else:
            s.state = "failed"
            s.status = "failed: " + (info if state == "error" else "ComfyUI lost the job (restarted?)")
        return
    text = graph.output_text(info, job.get("enhancer_node"))
    if text:
        s.refined = text
    if not os.path.isfile(job["result"]):
        s.state, s.status = "failed", "finished, but the result is missing: " + job["result"]
        return
    take = s.takes.add()
    take.version, take.frame, take.path, take.folder = job["version"], job["frame"], job["result"], job["folder"]
    take.last = job.get("last", 0)
    s.shown = str(job["version"])                         # -> shown on the camera background
    s.state = "done"
    s.status = "done in {}s - v{:03d}{}".format(secs, job["version"], " - " + job["notes"] if job["notes"] else "")


# --------------------------------------------------------------------------- operators

class _WFOperator:
    def settings(self, context):
        return _settings(_camera(context), self.wf_id)


class CG_OT_render(_WFOperator, bpy.types.Operator):
    """Render the camera view at the current frame and send it to ComfyUI"""
    bl_idname = "comfygizmos.render"
    bl_label = "Render in ComfyUI"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        try:
            render(context, self.wf_id)
        except (_Abort, client.ComfyError) as e:
            s = self.settings(context)
            if s is not None and str(e):
                s.state, s.status = "failed", str(e)
            self.report({"ERROR"}, str(e) or "not sent")
            return {"CANCELLED"}
        return {"FINISHED"}


class CG_OT_cancel(_WFOperator, bpy.types.Operator):
    """Cancel this camera's render"""
    bl_idname = "comfygizmos.cancel"
    bl_label = "Cancel"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        cam = _camera(context)
        job = _JOBS.get((cam.name, self.wf_id)) if cam else None
        if job is None:
            return {"CANCELLED"}
        job["cancelled"] = True
        try:
            client.cancel(job["host"], job["prompt_id"])
        except client.ComfyError as e:
            self.report({"WARNING"}, str(e))
        return {"FINISHED"}


class CG_OT_use_refined(_WFOperator, bpy.types.Operator):
    """Put the enhancer's rewrite into the prompt and turn 'refine prompt' off"""
    bl_idname = "comfygizmos.use_refined"
    bl_label = "Use refined prompt"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        s, wf = self.settings(context), WF[self.wf_id]
        enh = wf.get("enhancer")
        if s is None or not s.refined:
            return {"CANCELLED"}
        s.k_prompt = s.refined
        if enh and hasattr(s, "k_" + enh["after"]):
            setattr(s, "k_" + enh["after"], False)
        return {"FINISHED"}


class CG_OT_to_compositor(_WFOperator, bpy.types.Operator):
    """Add the shown take to the compositor as an Image node"""
    bl_idname = "comfygizmos.to_compositor"
    bl_label = "Add to compositor"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        cam = _camera(context)
        s = _settings(cam, self.wf_id)
        take = _take(s, int(s.shown or 0)) if s else None
        if take is None:
            return {"CANCELLED"}
        try:
            img = _load_result(take, cam)
        except _Abort as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        scene = context.scene
        if hasattr(scene, "compositing_node_group"):          # Blender 5: the compositor is a node group
            tree = scene.compositing_node_group
            if tree is None:
                tree = bpy.data.node_groups.new(scene.name + " Compositor", "CompositorNodeTree")
                scene.compositing_node_group = tree
        else:
            scene.use_nodes = True
            tree = scene.node_tree
        xs = [n.location.x for n in tree.nodes]
        node = tree.nodes.new("CompositorNodeImage")
        node.image = img
        _sequence_frames(node, take)
        node.label = img.name
        node.location = (min(xs) - 300 if xs else -300, 0)
        self.report({"INFO"}, "added '{}' to the compositor".format(img.name))
        return {"FINISHED"}


class CG_OT_take_settings(_WFOperator, bpy.types.Operator):
    """Load the settings the shown take was made with (prompt, seed, references ...)"""
    bl_idname = "comfygizmos.take_settings"
    bl_label = "Use this take's settings"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        s, wf = self.settings(context), WF[self.wf_id]
        take = _take(s, int(s.shown or 0)) if s else None
        try:
            with open(os.path.join(take.folder, "take.json"), encoding="utf-8") as f:
                data = json.load(f)
        except (AttributeError, OSError, ValueError) as e:
            self.report({"ERROR"}, "no take.json for this take ({})".format(e))
            return {"CANCELLED"}
        for spec in [k for k, _ in graph.knob_specs(wf, _hide(self.wf_id))] + _position_specs(wf):
            if spec["name"] not in data.get("values", {}):
                continue
            val = data["values"][spec["name"]]
            if spec["type"] == "choice":
                val = str(spec["values"].index(val)) if val in spec["values"] else None
            if val is not None:
                setattr(s, "k_" + spec["name"], val)
        missing = []
        for ref in wf.get("refs", []):
            info = data.get("refs", {}).get(ref["name"])
            if info is None:
                setattr(s, "ref_" + ref["name"], None)
                continue
            img = bpy.data.images.get(info.get("image", "")) or next(
                (i for i in bpy.data.images if i.filepath and os.path.normpath(bpy.path.abspath(i.filepath)) ==
                 os.path.normpath(info["path"])), None)
            if img is None and os.path.isfile(info["path"]):
                img = bpy.data.images.load(info["path"], check_existing=True)
            if img is None:
                missing.append(ref["name"])
            setattr(s, "ref_" + ref["name"], img)
        if missing:
            self.report({"WARNING"}, "not found: " + ", ".join(missing))
        return {"FINISHED"}


def _from_take_items(self, context):
    cam = _camera(context)
    items = []
    for wf_id in WF:
        s = _settings(cam, wf_id)
        if s is None or _is_clip(wf_id):
            continue
        for t in sorted(s.takes, key=lambda t: -t.version):
            items.append(("{}:{}".format(wf_id, t.version), "{}  {}".format(WF[wf_id]["label"], _take_label(t)),
                          t.path))
    items = items or [("NONE", "no still takes on this camera yet", "")]
    _ENUM_CACHE["from_take"] = items
    return items


class CG_OT_ref_from_take(_WFOperator, bpy.types.Operator):
    """Use a take of this camera (Nano Banana Pro ...) as this reference"""
    bl_idname = "comfygizmos.ref_from_take"
    bl_label = "Reference from a take"
    bl_property = "take"
    wf_id: StringProperty(options={"HIDDEN"})
    ref: StringProperty(options={"HIDDEN"})
    take: EnumProperty(name="take", items=_from_take_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if not self.take or self.take == "NONE":
            return {"CANCELLED"}
        wf_id, version = self.take.rsplit(":", 1)
        cam = _camera(context)
        take = _take(_settings(cam, wf_id), int(version)) if wf_id in WF else None
        s = self.settings(context)
        if take is None or s is None:
            return {"CANCELLED"}
        try:
            img = _load_result(take, cam)
        except _Abort as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        setattr(s, "ref_" + self.ref, img)
        return {"FINISHED"}


class CG_OT_edit_text(_WFOperator, bpy.types.Operator):
    """Edit this text in the Text Editor (a new window if none is open); the panel follows as you type"""
    bl_idname = "comfygizmos.edit_text"
    bl_label = "Edit"
    wf_id: StringProperty(options={"HIDDEN"})
    knob: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        cam = _camera(context)
        s = _settings(cam, self.wf_id)
        if s is None:
            return {"CANCELLED"}
        try:
            _show_text(context, _text_for(s, cam, self.wf_id, self.knob))
        except _Abort as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        return {"FINISHED"}


class CG_OT_open_folder(_WFOperator, bpy.types.Operator):
    """Open the shown take's folder"""
    bl_idname = "comfygizmos.open_folder"
    bl_label = "Open folder"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        s = self.settings(context)
        take = _take(s, int(s.shown or 0)) if s else None
        if take is None or not os.path.isdir(take.folder):
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=take.folder)
        return {"FINISHED"}


# --------------------------------------------------------------------------- panels

class VIEW3D_PT_comfygizmos(bpy.types.Panel):
    bl_space_type, bl_region_type, bl_category = "VIEW_3D", "UI", "ComfyGizmos"
    bl_label = "ComfyGizmos"

    def draw(self, context):
        cam = _camera(context)
        if cam is None or cam.type != "CAMERA":
            self.layout.label(text="Set an active camera", icon="ERROR")
        else:
            self.layout.label(text=cam.name, icon="CAMERA_DATA")


def _wrapped(layout, context, text, icon="NONE", width=None):
    """text as label lines wrapped to the panel (or to 'width' characters); kept line breaks."""
    if width is None:
        width = max(20, int(context.region.width / (7 * context.preferences.system.ui_scale)))
    col = layout.column(align=True)
    lines = [w for para in text.splitlines() for w in (textwrap.wrap(para, width) or [""])]
    for i, line in enumerate(lines or [""]):
        col.label(text=line, icon=icon if i == 0 else "BLANK1" if icon != "NONE" else "NONE")
    return col


def _draw_knob(layout, context, s, spec, wf_id):
    """A knob; multiline text = its name with an Edit button (a wide box), then the text wrapped."""
    if spec["type"] != "multiline":
        layout.prop(s, "k_" + spec["name"])
        return
    box = layout.box()
    row = box.row()
    row.label(text=spec.get("label", spec["name"]))
    op = row.operator("comfygizmos.edit_text", text="Edit", icon="GREASEPENCIL")
    op.wf_id, op.knob = wf_id, spec["name"]
    text = getattr(s, "k_" + spec["name"])
    col = box.column()
    if not text:
        col.enabled = False
        col.label(text="(empty)")
    else:
        _wrapped(col, context, text)


def _draw_workflow(self, context):
    wf_id = self.wf_id
    wf, layout = WF[wf_id], self.layout
    cam = _camera(context)
    s = _settings(cam, wf_id)
    if s is None or cam.type != "CAMERA":
        layout.label(text="Set an active camera")
        return
    specs = graph.knob_specs(wf, _hide(wf_id))

    col = layout.column()
    for spec, advanced in specs:
        if not advanced:
            _draw_knob(col, context, s, spec, wf_id)
            if spec["name"] == "seed":
                col.prop(s, "seed_increment")
    clip = _is_clip(wf_id)
    if wf.get("refs"):
        box = layout.box()
        box.label(text="Stills" if clip else "References")
        for ref in wf["refs"]:
            row = box.row(align=True)
            row.template_ID(s, "ref_" + ref["name"], open="image.open",
                            text=ref["name"] + (" (required)" if ref.get("required") else ""))
            op = row.operator("comfygizmos.ref_from_take", text="", icon="RENDERLAYERS")
            op.wf_id, op.ref = wf_id, ref["name"]
            knob = ref.get("position", {}).get("knob")
            if knob and hasattr(s, "k_" + knob):
                sub = box.row()
                sub.active = getattr(s, "ref_" + ref["name"]) is not None
                sub.prop(s, "k_" + knob)
    if clip:
        box = layout.box()
        row = box.row()
        row.prop(s, "use_range")
        if s.use_range:
            row = box.row(align=True)
            row.prop(s, "frame_first")
            row.prop(s, "frame_last")
        else:
            row.label(text="scene {}-{}".format(context.scene.frame_start, context.scene.frame_end))
    if any(adv for _, adv in specs):
        box = layout.box()
        box.prop(s, "show_advanced", icon="TRIA_DOWN" if s.show_advanced else "TRIA_RIGHT", emboss=False)
        if s.show_advanced:
            for spec, advanced in specs:
                if advanced:
                    _draw_knob(box, context, s, spec, wf_id)
            if clip:
                box.prop(s, "max_frames")

    row = layout.row()
    row.label(text="layout" if clip else "plate")
    row.prop(s, "plate_mode", expand=True)
    row = layout.row(align=True)
    row.scale_y = 1.4
    if (cam.name, wf_id) in _JOBS:
        row.operator("comfygizmos.cancel", icon="CANCEL").wf_id = wf_id
    else:
        row.operator("comfygizmos.render", icon="RENDER_ANIMATION" if clip else "RENDER_STILL",
                     text="Render clip in ComfyUI" if clip else "Render in ComfyUI").wf_id = wf_id
    if s.status:
        _wrapped(layout, context, s.status, icon={"done": "CHECKMARK", "failed": "ERROR", "cancelled": "CANCEL"}
                 .get(s.state, "TIME"))

    if s.refined:
        box = layout.box()
        box.label(text="Refined prompt")
        _wrapped(box, context, s.refined)
        box.operator("comfygizmos.use_refined").wf_id = wf_id

    if len(s.takes):
        box = layout.box()
        box.prop(s, "shown")
        bg = _our_background(cam)
        if bg is not None:
            row = box.row(align=True)
            row.prop(bg, "show_background_image", text="show")
            row.prop(bg, "alpha", text="opacity", slider=True)
            if not cam.data.show_background_images:
                box.prop(cam.data, "show_background_images", text="camera backgrounds are off")
        row = box.row(align=True)
        row.operator("comfygizmos.to_compositor", icon="NODE_COMPOSITING").wf_id = wf_id
        row.operator("comfygizmos.open_folder", text="", icon="FILE_FOLDER").wf_id = wf_id
        box.operator("comfygizmos.take_settings", icon="LOOP_BACK").wf_id = wf_id

    lic = next((u for u in wf.get("usage", []) if u.startswith("License")), "")
    if lic:
        col = layout.column()
        col.enabled = False
        _wrapped(col, context, lic)


def _panel_class(wf_id, wf):
    return type("VIEW3D_PT_comfygizmos_" + wf_id, (bpy.types.Panel,), {
        "bl_space_type": "VIEW_3D", "bl_region_type": "UI", "bl_category": "ComfyGizmos",
        "bl_label": wf["label"], "bl_parent_id": "VIEW3D_PT_comfygizmos", "wf_id": wf_id, "draw": _draw_workflow,
    })


# --------------------------------------------------------------------------- registration

_STATIC = (CG_Prefs, CG_Take, CG_OT_render, CG_OT_cancel, CG_OT_use_refined, CG_OT_to_compositor,
           CG_OT_take_settings, CG_OT_ref_from_take, CG_OT_edit_text, CG_OT_open_folder,
           VIEW3D_PT_comfygizmos)


def register():
    for cls in _STATIC:
        bpy.utils.register_class(cls)
        _CLASSES.append(cls)
    WF.clear()
    WF.update(graph.load_workflows(WORKFLOW_DIR, BLENDER_WORKFLOWS))
    settings = models.read_prefs()
    for wf_id, wf in WF.items():
        pg = _settings_class(wf_id, wf)
        bpy.utils.register_class(pg)
        _CLASSES.append(pg)
        setattr(bpy.types.Object, "cg_" + wf_id, PointerProperty(type=pg))   # kept even when unticked: no data lost
        if not models.is_picked(settings, wf_id):                             # unticked in the installer: no panel
            continue
        panel = _panel_class(wf_id, wf)
        bpy.utils.register_class(panel)
        _CLASSES.append(panel)
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=1.0, persistent=True)


def unregister():
    for job in _JOBS.values():
        job["stop"] = True
    _JOBS.clear()
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    for wf_id in WF:
        if hasattr(bpy.types.Object, "cg_" + wf_id):
            delattr(bpy.types.Object, "cg_" + wf_id)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    _CLASSES.clear()
