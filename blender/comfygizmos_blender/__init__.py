"""Comfy Gizmos Addon (ComfyGizmos for Blender) - ComfyUI workflows driven from the camera view.

3D Viewport > Sidebar > ComfyGizmos. The plate is a render of the active camera at the current frame (Cycles,
or a Solid viewport grab; saved as sRGB through the Standard view). The result comes back as an sRGB PNG and is
shown as that camera's background image. Settings are kept per camera.

Nano Banana Pro works like the Nuke gizmos: a source version and an output version, each with Version up.
The source (<output folder>/<blend>/<camera>/<workflow>/sources/<camera>_<Gizmo>_Source_v###.####.png) is
reused while that frame is on disk, so trying again doesn't render Blender again; the output goes to
outputs/v###/ with take.json (the settings it was made with), and rendering over an output asks first.
The other still-image workflows work the same way.

Clip workflows (LTX Layout to Render) send a frame range instead: a Solid playblast (or a Cycles render) of the
camera, and get back a PNG sequence shown as an image-sequence background. They have the same source and output
versions; only the range's missing source frames are made. Their stills (first / mid / last) can be takes of the
other workflows on the same camera. (Before 2026-12-30 each clip render was a take folder of its own,
<workflow>/v###/ with the layout, result and take.json: those still show, and output numbers go on after them.)

Shares the workflow files and the ComfyUI client with the Nuke gizmos; install.py --blender copies them in."""

bl_info = {
    "name": "Comfy Gizmos Addon",
    "author": "ardaevin",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > ComfyGizmos",
    "description": "ComfyUI workflows driven from the camera view (Nano Banana, Ideogram, H3 Image, LTX Layout), "
                   "and Comfy Tatami PBR materials",
    "category": "3D View",
}

import json
import os
import re
import textwrap
import threading
import time

import bpy
import bpy.utils.previews
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, \
    PointerProperty, StringProperty

from . import graph
from .shared import client, colorspace, models

WORKFLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shared", "workflows")
# Workflows offered in Blender, the manifest knobs that mean nothing here (everything is sRGB in and out), and
# Blender's own knob defaults (the manifests are the Nuke gizmos').
BLENDER_WORKFLOWS = {
    # versions: the Nuke gizmos' source / output versions (sources/ and outputs/ folders, Version up buttons,
    # the source reused while it is on disk) and a collapsed References section
    # aspect_ratio: a plate is always sent here, and the plate sets the shape
    "nano_banana_pro": {"hide": ["highlights", "gcp_project", "aspect_ratio"],   # GCP project: add-on preferences
                        "versions": True,
                        "advanced": ["image_size", "temperature"],        # shown under advanced here
                        "auto_size": "image_size",       # + 'auto': picked from the render resolution
                        # buttons under the output: (workflow, its still, label) - the output becomes that still
                        "send_to": [("ltx_layout", "first", "Send to LTX Layout to Render")],
                        # 'Style ref' next to each reference: adds this line ({} = its image number) to the prompt
                        "style_refs": "Use image {} as style reference.",
                        "defaults":{"prompt": "Turn this 3D render into a real photograph. Keep the exact layout, "
                                               "camera angle and every object\u2019s shape and position."}},
    # Nano Banana 3: as Nano Banana Pro (no temperature: NB3 refuses it); thinking stays in the main knobs.
    # Modes: layers (several images per take) and mask edit (a mask input) are Nuke-only for now
    "nano_banana3": {"hide": ["highlights", "gcp_project", "aspect_ratio", "layers"], "versions": True,
                     "choices": {"mode": ["edit", "transparent", "upscale"]},
                     "advanced": ["image_size", "timeout"], "auto_size": "image_size",
                     "send_to": [("ltx_layout", "first", "Send to LTX Layout to Render")],
                     "style_refs": "Use image {} as style reference.",
                     "defaults": {"prompt": "Turn this 3D render into a real photograph. Keep the exact layout, "
                                            "camera angle and every object’s shape and position."}},
    # Ideogram 4.6 (local, non-commercial): megapixels as H3's; snapback off by default here - a render-to-photo
    # restyle changes the whole frame, and snapback would put the untouched-looking parts of the render back
    "ideogram46": {"hide": ["highlights"], "versions": True,
                   "advanced": ["megapixels", "steps"], "extra_knobs": ["megapixels"],
                   "send_to": [("ltx_layout", "first", "Send to LTX Layout to Render")],
                   "style_refs": "Use image {} as style reference.",
                   "defaults": {"snapback": 0.0,
                                "prompt": "Turn this 3D render into a real photograph. Keep the exact layout, "
                                          "camera angle and every object’s shape and position."}},
    # megapixels has no node of its own (the manifest's 'size' turns it into the work size): extra_knobs shows it
    "minimax_h3_image": {"hide": ["highlights"], "versions": True,
                         "advanced": ["megapixels"], "extra_knobs": ["megapixels"],
                         "send_to": [("ltx_layout", "first", "Send to LTX Layout to Render")],
                         "style_refs": "Use <Picture {}> as style reference.",
                         "defaults": {"prompt": "Turn this 3D render into a real photograph. Keep the exact layout, "
                                               "camera angle and every object\u2019s shape and position."}},
    # clip: sends the frame range. highlights: the layout is display-referred sRGB, there is nothing above 1
    "ltx_layout": {"hide": ["highlights"], "clip": True, "versions": True},
}
NUKE_PREFS = models.PREFS_FILE    # the settings shared with the Nuke gizmos (GCP project, tier, picked gizmos)
POLL_SECONDS = 2.0
LISTING_SECONDS = 2.0             # panels redraw often and the project drive can be slow: folder listings are reused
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


def _versioned(wf_id):
    return bool(BLENDER_WORKFLOWS[wf_id].get("versions"))


AUTO = "auto"


def _add_auto_size(wf_id, wf):
    """The size knob (this add-on's copy of the manifest) gets 'auto', as its default. Added last: the menu
    stores the item number, so a size picked in an older scene keeps meaning the same size."""
    name = BLENDER_WORKFLOWS[wf_id].get("auto_size")
    spec = next((k for k in wf.get("knobs", []) if k.get("name") == name), None)
    if spec is None or AUTO in spec["values"]:
        return
    spec["labels"] = list(spec.get("labels") or spec["values"]) + ["auto (from the render size)"]
    spec["values"] = list(spec["values"]) + [AUTO]
    spec["default"] = AUTO
    spec["tooltip"] = ("auto: the render's long side up to 1024 px = 1K, up to 2048 px = 2K, above = 4K. "
                       + spec.get("tooltip", ""))


def _auto_size(scene, choices=()):
    """1K / 2K / 4K: the smallest that covers the render's long side (resolution % counted). Above 4096 px: 8K
    where the model has it (Nano Banana 3), else 4K."""
    pct = scene.render.resolution_percentage / 100.0
    long_side = max(scene.render.resolution_x, scene.render.resolution_y) * pct
    if long_side > 4096 and "8K" in choices:
        return "8K"
    return "1K" if long_side <= 1024 else "2K" if long_side <= 2048 else "4K"


def _specs(wf_id):
    """[(knob spec, under advanced)]: graph.knob_specs, plus the node-less knobs this add-on uses itself
    ('extra_knobs', e.g. H3's megapixels), with the knobs it moves under advanced."""
    cfg = BLENDER_WORKFLOWS[wf_id]
    moved, extra, hide = cfg.get("advanced", []), cfg.get("extra_knobs", []), _hide(wf_id)
    out, advanced = [], False
    for spec in WF[wf_id].get("knobs", []):
        if spec["type"] == "group":
            advanced = True
            continue
        if spec["type"] == "divider" or spec["name"] in hide:
            continue
        if not (spec.get("node") or spec.get("targets")) and spec["name"] not in extra:
            continue
        keep = cfg.get("choices", {}).get(spec["name"])
        if keep:                                     # only some of a choice knob's values make sense here
            idx = [i for i, v in enumerate(spec["values"]) if v in keep]
            spec = dict(spec, values=[spec["values"][i] for i in idx],
                        labels=[(spec.get("labels") or spec["values"])[i] for i in idx])
        out.append((spec, advanced or spec["name"] in moved))
    return out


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
        description="Where plates and results go (// = next to the .blend). Under it: <blend>/<camera>/<workflow>/")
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


def _output_root():
    """The folder everything is written under (<blend>/<camera>/<workflow>/ inside it)."""
    root = _prefs().output_root.strip() or "//comfy"
    if root.startswith("//") and not bpy.data.filepath:
        raise _Abort("save the .blend first (the output folder is next to it), or set an absolute "
                     "output folder in the add-on preferences")
    return os.path.normpath(bpy.path.abspath(root))


def _is_own(path):
    """Is it in this file's output folder? A .blend saved as another shot brings the first shot's takes along:
    those aren't. Drive letters don't count (one share can be mapped twice)."""
    try:
        root = _output_root()
    except _Abort:                                  # not saved yet: nothing to compare with
        return True
    path, root = (os.path.normcase(os.path.splitdrive(os.path.normpath(p))[1])
                  for p in (bpy.path.abspath(path), root))
    return path.startswith(root.rstrip(os.sep) + os.sep)


def _own_takes(s):
    """This shot's takes. The others stay in s.takes, only not shown or counted."""
    return [t for t in s.takes if _is_own(t.folder or t.path)]


def _take(s, version):
    return next((t for t in _own_takes(s) if t.version == version), None)


def _is_seq(take):
    return take.last > take.frame


def _take_label(take):
    if _is_seq(take):
        return "v{:03d}  (frames {}-{})".format(take.version, take.frame, take.last)
    return "v{:03d}  (frame {})".format(take.version, take.frame)


def _take_items(self, context):
    items = [(str(t.version), _take_label(t), t.path, t.version)
             for t in sorted(_own_takes(self), key=lambda t: -t.version)] or [("0", "no takes yet", "", 0)]
    _ENUM_CACHE[self.as_pointer()] = items
    return items


def _shown_changed(self, context):
    take = _take(self, int(self.shown or 0))
    if take is not None:
        try:
            _show_on_camera(self.id_data, _load_result(take, self.id_data), take)
        except _Abort as e:
            self.status = str(e)


def _output_version_changed(self, context):
    """Versioned workflows: going to an output version that was rendered shows it on the camera."""
    if _take(self, self.output_version) is not None and self.shown != str(self.output_version):
        self.shown = str(self.output_version)


def _load_result(take, cam):
    if not os.path.isfile(take.path):
        raise _Abort("v{:03d}: the result file is gone ({})".format(take.version, take.path))
    path = os.path.normpath(take.path)
    img = next((i for i in bpy.data.images if not i.get(BG_TAG) and not i.get(COMP_TAG) and i.filepath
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
    for spec, _ in _specs(wf_id):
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
        "show_refs": BoolProperty(name="References", default=False),
        "show_refined": BoolProperty(name="Refined prompt", default=True),
        "source_version": IntProperty(
            name="source", default=1, min=1, soft_max=999,
            description="The source (playblast) version Render sends. Frames that are on disk are used as they are, "
                        "missing ones are made first: after changing the scene, press Version up source. Type an "
                        "older number to go back to that playblast" if clip else
                        "The source (plate) version Render in ComfyUI sends. Used as it is when it is on disk for "
                        "this frame, rendered first when not. Type an older number to go back to that render"),
        "output_version": IntProperty(
            name="output", default=1, min=1, soft_max=999, update=_output_version_changed,
            description="The output version Render in ComfyUI writes, and the one the camera shows. Rendering "
                        "over one that exists asks first"),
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
    root = _output_root()
    blend = os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "untitled"
    return os.path.join(root, _clean(blend), _clean(cam.name), wf["suffix"]).replace("\\", "/")


def _next_version(folder):
    found = [int(m.group(1)) for m in (re.match(r"^v(\d+)$", n) for n in
                                       (os.listdir(folder) if os.path.isdir(folder) else [])) if m]
    return max(found, default=0) + 1


VERSION_RE = re.compile(r"_v(\d+)\.")


def _source_pattern(folder, cam, wf, version):
    """A source version's frames: <folder>/sources/<camera>_<Gizmo>_Source_v###.%04d.png"""
    return "{}/sources/{}_{}_Source_v{:03d}.%04d.png".format(folder, _clean(cam.name), wf["suffix"], version)


def _source_sidecar(pattern):
    """How each frame of a source version was made (Cycles / Solid, size): <...>_Source_v###.json"""
    return pattern[:-len(".%04d.png")] + ".json"


def _output_dir(folder, version):
    return "{}/outputs/v{:03d}".format(folder, version)


RESULT_CS_TAG = "srgb"          # OCIO Write's short name for the results' colorspace (graph.TEX, sRGB - Texture)


def _output_name(cam, wf, version, tag=RESULT_CS_TAG):
    """<camera>_<Gizmo>_<colorspace>_v### - as the Nuke gizmos, the version last. tag='' = the name before
    the colorspace was added (older takes)."""
    return "_".join(x for x in (_clean(cam.name), wf["suffix"], tag, "v{:03d}".format(version)) if x)


def _output_names(cam, wf, version):
    return [_output_name(cam, wf, version), _output_name(cam, wf, version, tag="")]


def _highest_source(folder):
    d = folder + "/sources"
    names = os.listdir(d) if os.path.isdir(d) else []
    return max([int(m.group(1)) for m in (VERSION_RE.search(n) for n in names if "_Source_v" in n) if m], default=0)


def _highest_output(folder):
    return _next_version(folder + "/outputs") - 1


def _output_exists(folder, cam, wf, version):
    d, names = _output_dir(folder, version), _output_names(cam, wf, version)
    return os.path.isdir(d) and any(n.startswith(name + ".") for n in os.listdir(d) for name in names)


_LISTINGS = {}                    # folder -> (when, its file names)


def _listing(folder, fresh=False):
    """The names in a folder. While drawing they may be LISTING_SECONDS old; fresh=True reads them again."""
    now, hit = time.monotonic(), _LISTINGS.get(folder)
    if not fresh and hit is not None and now - hit[0] < LISTING_SECONDS:
        return hit[1]
    try:
        names = frozenset(os.listdir(folder))
    except OSError:
        names = frozenset()
    _LISTINGS[folder] = (now, names)
    return names


def _highest_clip_output(s, folder):
    """The highest number a clip workflow used: output versions, and the take folders from before it had them."""
    numbers = [t.version for t in _own_takes(s)]
    if folder:
        numbers += [_highest_output(folder), _next_version(folder) - 1]
    return max(numbers, default=0)


def _clip_output_exists(folder, cam, wf, version, fresh=False):
    if "v{:03d}".format(version) in _listing(folder, fresh):               # a take folder from before
        return True
    names = tuple(name + "." for name in _output_names(cam, wf, version))
    return any(n.startswith(names) for n in _listing(_output_dir(folder, version), fresh))


def _clip_range(s, scene):
    return (s.frame_first, s.frame_last) if s.use_range else (scene.frame_start, scene.frame_end)


def _checked_clip_range(s, scene):
    first, last = _clip_range(s, scene)
    count = last - first + 1
    if count < 1:
        raise _Abort("empty frame range {}-{}".format(first, last))
    if count > s.max_frames:
        raise _Abort("{} frames ({}-{}) - 'max frames' is {}. Raise it (advanced) or send a shorter range"
                     .format(count, first, last, s.max_frames))
    return first, last


def _missing_frames(pattern, first, last, fresh=False):
    names, name = _listing(os.path.dirname(pattern), fresh), os.path.basename(pattern)
    return [f for f in range(first, last + 1) if name % f not in names]


def _runs(frames):
    """[1, 2, 3, 7, 8] -> [(1, 3), (7, 8)]"""
    out = []
    for f in frames:
        if out and f == out[-1][1] + 1:
            out[-1] = (out[-1][0], f)
        else:
            out.append((f, f))
    return out


def _render_size(scene):
    r = scene.render
    return r.resolution_x * r.resolution_percentage // 100, r.resolution_y * r.resolution_percentage // 100


def _png_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


_SOURCE_NOTES = {}                # sidecar path -> (when, {frame: how it was made})


def _source_notes(pattern, fresh=False):
    """How each frame of a source version was made ({} when that isn't known); reused as _listing's names are."""
    path = _source_sidecar(pattern)
    now, hit = time.monotonic(), _SOURCE_NOTES.get(path)
    if not fresh and hit is not None and now - hit[0] < LISTING_SECONDS:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            notes = json.load(f).get("frames") or {}
    except (OSError, ValueError, AttributeError):
        notes = {}
    _SOURCE_NOTES[path] = (now, notes)
    return notes


def _make_clip_source(context, s, cam, wf, folder, first, last):
    """A clip's source version: the frames of the range that aren't on disk yet are made, the others stay. New
    frames that wouldn't match the ones there (size, Solid / Cycles) are refused. Returns the status text."""
    scene, mode = context.scene, s.plate_mode
    version = "source v{:03d}".format(s.source_version)
    pattern = _source_pattern(folder, cam, wf, s.source_version)
    missing = _missing_frames(pattern, first, last, fresh=True)
    if not missing:
        return version + " reused"
    todo = set(missing)
    have = next((f for f in range(first, last + 1) if f not in todo), None)
    if have is not None:
        hint = " Press 'Version up source' to make the whole range new, or set it back"
        size, now = _png_size(pattern % have), _render_size(scene)
        cropped = mode == "CYCLES" and scene.render.use_border and scene.render.use_crop_to_border
        if size and size != now and not cropped:
            raise _Abort("{} is {}x{}, its {} missing frames would be {}x{}.{}".format(
                version, size[0], size[1], len(missing), now[0], now[1], hint))
        was = _source_notes(pattern, fresh=True).get(str(have), {}).get("mode")
        if was and was != mode:
            raise _Abort("{} was made with {}, its {} missing frames would be {}.{}".format(
                version, was.title(), len(missing), mode.title(), hint))
    how = "Solid playblast" if mode == "SOLID" else "Cycles render"
    for a, b in _runs(missing):
        try:
            how = _capture(context, pattern, mode, (a, b)).split(", frames ")[0]
        finally:                                              # stopped half way: what was written still counts
            left = set(_missing_frames(pattern, a, b, fresh=True))
            _note_source(pattern, [f for f in range(a, b + 1) if f not in left], how, scene, mode)
    if have is None:
        return "{} made ({}, frames {}-{})".format(version, how, first, last)
    return "{}: {} missing frames added ({})".format(version, len(missing), how)


def _clip_source_info(pattern, first, last):
    """(text, icon) for the panel: what of the range is on disk in this source version."""
    count = last - first + 1
    if count < 1:
        return "empty frame range {}-{}".format(first, last), "ERROR"
    missing = _missing_frames(pattern, first, last)
    if len(missing) == count:
        return "frames {}-{} not made yet - Render makes them first".format(first, last), "BLANK1"
    if missing:
        return "{} of {} frames missing - Render adds them".format(len(missing), count), "INFO"
    made = _source_notes(pattern).get(str(first), {})
    how = ", ".join(x for x in (made.get("from", ""), made.get("size", "")) if x)
    return "frames {}-{} on disk{}".format(first, last, " ({})".format(how) if how else ""), "CHECKMARK"


def _play_frames(scene, pattern, first, last):
    """Play a PNG sequence in the animation player set in Blender's preferences (the player Blender starts for
    View Animation, which reads the render output settings: they are set for that moment and put back)."""
    rd, fmt = scene.render, scene.render.image_settings
    media, file_format, old_range = getattr(fmt, "media_type", None), fmt.file_format, (scene.frame_start, scene.frame_end)
    keep = [(rd, "filepath", rd.filepath), (rd, "use_file_extension", rd.use_file_extension),
            (scene, "use_preview_range", scene.use_preview_range), (scene, "frame_step", scene.frame_step)]
    try:
        if media is not None:                                 # Blender 5: before file_format
            fmt.media_type = "IMAGE"
        fmt.file_format = "PNG"
        rd.filepath = pattern.replace("%04d", "####")[:-len(".png")]
        rd.use_file_extension = True
        scene.use_preview_range = False
        scene.frame_step = 1
        _set_range(scene, first, last)
        try:
            bpy.ops.render.play_rendered_anim()
        except RuntimeError as e:
            raise _Abort("couldn't start the animation player: {}".format(e))
    finally:
        _set_range(scene, *old_range)
        for obj, attr, old in keep:
            setattr(obj, attr, old)
        try:
            if media is not None:
                fmt.media_type = media
            fmt.file_format = file_format
        except (AttributeError, TypeError, ValueError):
            pass


def _remove_leftovers(job):
    """An output version rendered again with a shorter range: the earlier render's frames outside it go."""
    ours = re.compile(r"^{}\.(\d+)\.png$".format(re.escape(job["out_name"])), re.I)
    for name in _listing(job["folder"], fresh=True):
        m = ours.match(name)
        if m and not job["frame"] <= int(m.group(1)) <= job["last"]:
            try:
                os.remove(os.path.join(job["folder"], name))
            except OSError as e:
                print("[ComfyGizmos] old frame not removed:", e)


_LOOK_FOR_OLD_TAKES = True        # set when a file was opened or saved; _tick does the work


@bpy.app.handlers.persistent
def _file_opened(*args):
    global _LOOK_FOR_OLD_TAKES
    _LOOK_FOR_OLD_TAKES = True


def _number_after_old_takes():
    """Clip workflows with takes from before output versions: the first output version comes after those."""
    for cam in bpy.data.objects:
        if cam.type != "CAMERA" or cam.library is not None:
            continue
        for wf_id in WF:
            s = _settings(cam, wf_id) if _is_clip(wf_id) and _versioned(wf_id) else None
            if s is None or s.is_property_set("output_version"):
                continue
            takes = _own_takes(s)
            old = [t.version for t in takes if os.path.basename(os.path.dirname(os.path.normpath(t.folder))) != "outputs"]
            if old:
                try:
                    s.output_version = max(t.version for t in takes) + 1
                except AttributeError:                        # a library override that can't be edited
                    pass


def _leave_other_shots_takes():
    """After saving a .blend as another shot: cameras stop showing the first shot's results. Done once per
    workflow: an image of another shot that is put on the camera by hand later stays."""
    for cam in bpy.data.objects:
        if cam.type != "CAMERA" or cam.library is not None:
            continue
        moved = False
        try:
            for wf_id in WF:
                s = _settings(cam, wf_id)
                if s is None or not s.is_property_set("shown"):
                    continue
                own = _own_takes(s)
                if len(own) == len(s.takes) or _take(s, int(s.shown or 0)) is not None:
                    continue
                moved = True
                if own:
                    s.shown = str(max(t.version for t in own))      # -> on the camera background too
                else:
                    s.property_unset("shown")
            bg = _our_background(cam)
            if moved and bg is not None and cam.data.library is None and not _is_own(bg.image.filepath):
                cam.data.background_images.remove(bg)
        except (AttributeError, TypeError, RuntimeError) as e:      # a library override that can't be edited
            print("[ComfyGizmos] {}: other shot's takes: {}".format(cam.name, e))


def _source_info(pattern, frame):
    """'frame 101 on disk (Cycles render, 1920x1080)', or '' when that frame isn't rendered yet."""
    if not os.path.isfile(pattern % frame):
        return ""
    try:
        with open(_source_sidecar(pattern), encoding="utf-8") as f:
            made = (json.load(f).get("frames") or {}).get(str(frame)) or {}
    except (OSError, ValueError):
        made = {}
    how = ", ".join(x for x in (made.get("from", ""), made.get("size", "")) if x)
    return "frame {} on disk{}".format(frame, " ({})".format(how) if how else "")


def _note_source(pattern, frames, plate_from, scene, mode):
    if not frames:
        return
    path = _source_sidecar(pattern)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    note = {"from": plate_from, "mode": mode, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "size": "{}x{}".format(*_render_size(scene))}
    data.setdefault("frames", {}).update({str(f): note for f in frames})
    _SOURCE_NOTES.pop(path, None)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        print("[ComfyGizmos] source notes not saved:", e)


def _image_file(img, what):
    # Blender's Open dialog takes frame 1001 for UDIM tile 1001 ('Detect UDIMs'): one tile is just a still
    one_tile = img.source == "TILED" and len(img.tiles) == 1 and "<UDIM>" in img.filepath
    if img.source != "FILE" and not one_tile:
        kind = {"SEQUENCE": "an image sequence", "MOVIE": "a movie", "TILED": "a UDIM tiled image",
                "GENERATED": "a generated image", "VIEWER": "a render / viewer image"}.get(img.source, img.source)
        raise _Abort("{}: '{}' is loaded as {}, not a still - pick an image file whose Source is "
                     "Single Image (Image Editor > sidebar)".format(what, img.name, kind))
    if img.is_dirty:
        raise _Abort("{}: '{}' has unsaved changes - save it first".format(what, img.name))
    path = os.path.normpath(bpy.path.abspath(img.filepath, library=img.library)).replace("\\", "/")
    if one_tile:
        path = path.replace("<UDIM>", str(img.tiles[0].number))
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
        frame, last = _checked_clip_range(s, scene)
        count = last - frame + 1
    else:
        frame = last = scene.frame_current
        count = 1
    folder = _take_root(scene, cam, wf)
    versioned = _versioned(wf_id)
    source_version = s.source_version if versioned else 0
    if versioned:                                   # the Nuke gizmos' logic: outputs/v###, sources/..._Source_v###
        version = s.output_version
        take_dir, name = _output_dir(folder, version), _output_name(cam, wf, version)
        out_name = name
    else:                                           # every render a new take folder with its own plate
        version = _next_version(folder)
        take_dir = "{}/v{:03d}".format(folder, version)
        name = "{}_{}_v{:03d}".format(_clean(cam.name), wf["suffix"], version)    # the plate / layout frames
        out_name = _output_name(cam, wf, version)                                # the result
    available = client.colorspaces(host)
    refs = _refs(s, wf, available, frame, count)

    if versioned and clip:                          # the range: only its missing frames are made
        plate = _source_pattern(folder, cam, wf, source_version)
        plate_from = _make_clip_source(context, s, cam, wf, folder, frame, last)
        os.makedirs(take_dir, exist_ok=True)
    elif versioned:                                 # a still: the source is reused while that frame is on disk
        pattern = _source_pattern(folder, cam, wf, source_version)
        plate = pattern % frame
        if os.path.isfile(plate):
            plate_from = "source v{:03d} reused".format(source_version)
        else:
            plate_from = _capture(context, plate, s.plate_mode)
            _note_source(pattern, [frame], plate_from, scene, s.plate_mode)
            plate_from = "source v{:03d} rendered ({})".format(source_version, plate_from)
        os.makedirs(take_dir, exist_ok=True)
    elif clip:
        plate = "{}/{}_layout.%04d.png".format(take_dir, name)
        plate_from = _capture(context, plate, s.plate_mode, (frame, last))
    else:
        plate = "{}/{}_plate.png".format(take_dir, name)
        plate_from = _capture(context, plate, s.plate_mode)

    specs = _specs(wf_id)
    values = {spec["name"]: _value(s, spec) for spec, _ in specs}
    size_knob = BLENDER_WORKFLOWS[wf_id].get("auto_size")
    if size_knob and values.get(size_knob) == AUTO:
        values[size_knob] = _auto_size(scene, next((spec.get("values", []) for spec, _ in specs
                                                    if spec["name"] == size_knob), []))
        auto_note = "{} {} (auto)".format(size_knob.replace("_", " "), values[size_knob])
    else:
        auto_note = ""
    values.update({spec["name"]: _value(s, spec) for spec in _position_specs(wf)})
    fps = scene.render.fps / (scene.render.fps_base or 1.0)
    prompt = graph.build_prompt(WORKFLOW_DIR, wf, values, plate, frame, fps, take_dir, out_name, refs, _hide(wf_id),
                                last if clip else None)
    if wf.get("size"):                              # H3: the work size from megapixels at the render's aspect
        pct = scene.render.resolution_percentage / 100.0
        work = graph.apply_size(prompt, wf, values, int(scene.render.resolution_x * pct),
                                int(scene.render.resolution_y * pct))
        if work:
            auto_note = (auto_note + "; " if auto_note else "") + "works at " + work
    mfi = wf.get("max_frames_input")
    if clip and mfi:
        prompt[mfi["node"]]["inputs"][mfi["input"]] = s.max_frames
    if gcp:
        prompt[gcp["node"]]["inputs"][gcp["input"]] = project
    result = client.write_first_path(host, prompt[wf["write"]["node"]]["inputs"])
    prompt_id = client.submit(host, prompt)

    notes = [plate_from if versioned else ("layout: " if clip else "plate: ") + plate_from]
    if auto_note:
        notes.append(auto_note)
    notes += ["{} at frame {}".format(r["spec"]["name"], frame + r["position"]) for r in refs
              if r.get("position") is not None]
    if "seed" in values:
        notes.append("seed {}".format(values["seed"]))
        if s.seed_increment:
            s.k_seed = values["seed"] + 1
    try:
        with open("{}/take.json".format(take_dir), "w", encoding="utf-8") as f:
            json.dump({"workflow": wf_id, "camera": cam.name, "frame": frame, "last": last, "version": version,
                       "source_version": source_version or None, "values": values, "refs": {r["spec"]["name"]: {"path": r["path"], "image": r["image"]}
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
           "out_name": out_name,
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
    global _LOOK_FOR_OLD_TAKES
    if _LOOK_FOR_OLD_TAKES:
        _LOOK_FOR_OLD_TAKES = False
        try:
            _leave_other_shots_takes()
            _number_after_old_takes()
        except Exception as e:                              # never stop this timer: it follows every render
            print("[ComfyGizmos] older takes not looked up:", e)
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


def _reload_images(path):
    """Images already loaded from this file (the result and its camera-background copy) show the new pixels."""
    path = os.path.normpath(path)
    for img in bpy.data.images:
        src = img.get(BG_TAG) or (bpy.path.abspath(img.filepath) if img.filepath else "")
        if src and os.path.normpath(src) == path:
            try:
                img.reload()
            except RuntimeError:
                pass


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
    for i in reversed(range(len(s.takes))):           # rendered over an output version: replace its take
        if s.takes[i].version == job["version"]:
            s.takes.remove(i)
    if job["last"]:
        _remove_leftovers(job)
    _reload_images(job["result"])
    take = s.takes.add()
    take.version, take.frame, take.path, take.folder = job["version"], job["frame"], job["result"], job["folder"]
    take.last = job.get("last", 0)
    if _take(s, job["version"]) is not None:              # not when the file became another shot meanwhile
        s.shown = str(job["version"])                     # -> shown on the camera background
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

    def invoke(self, context, event):
        cam = _camera(context)
        s = _settings(cam, self.wf_id)
        if s is not None and _versioned(self.wf_id) and (cam.name, self.wf_id) not in _JOBS:
            try:
                folder, wf = _take_root(context.scene, cam, WF[self.wf_id]), WF[self.wf_id]
                exists = (_clip_output_exists(folder, cam, wf, s.output_version, fresh=True) if _is_clip(self.wf_id)
                          else _output_exists(folder, cam, wf, s.output_version))
            except _Abort:
                exists = False
            if exists:                              # as the Nuke gizmos: ask before rendering over an output
                msg = "Output v{:03d} already exists. Render over it?".format(s.output_version)
                try:
                    return context.window_manager.invoke_confirm(self, event, title="Overwrite output", message=msg,
                                                                 confirm_text="Overwrite", icon="WARNING")
                except TypeError:                   # older Blender: no title / message
                    return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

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


class CG_OT_version_up(_WFOperator, bpy.types.Operator):
    """Version up: the next render uses a new version (one above the highest on disk)"""
    bl_idname = "comfygizmos.version_up"
    bl_label = "Version up"
    wf_id: StringProperty(options={"HIDDEN"})
    which: EnumProperty(items=(("SOURCE", "source", ""), ("OUTPUT", "output", "")), options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        if props.which == "SOURCE":
            return ("Version up source: the next render renders the plate fresh into a new source version "
                    "(after you changed the scene). Earlier sources are kept")
        return ("Version up output: the next render writes a new output version, from the same source. "
                "Earlier outputs are kept")

    def execute(self, context):
        cam = _camera(context)
        s = _settings(cam, self.wf_id)
        if s is None:
            return {"CANCELLED"}
        try:
            folder = _take_root(context.scene, cam, WF[self.wf_id])
        except _Abort:
            folder = None
        if self.which == "SOURCE":
            s.source_version = max(s.source_version, _highest_source(folder) if folder else 0) + 1
        else:
            highest = (_highest_clip_output(s, folder) if _is_clip(self.wf_id) else
                       _highest_output(folder) if folder else 0)
            s.output_version = max(s.output_version, highest) + 1
        return {"FINISHED"}


class CG_OT_make_source(_WFOperator, bpy.types.Operator):
    """Make this source version's missing frames now, without sending anything to ComfyUI. Frames that are on disk stay: press Version up source for a fresh playblast"""
    bl_idname = "comfygizmos.make_source"
    bl_label = "Make playblast"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        cam, wf = _camera(context), WF[self.wf_id]
        s = _settings(cam, self.wf_id)
        if s is None:
            return {"CANCELLED"}
        try:
            first, last = _checked_clip_range(s, context.scene)
            text = _make_clip_source(context, s, cam, wf, _take_root(context.scene, cam, wf), first, last)
        except _Abort as e:
            s.state, s.status = "failed", str(e)
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        s.state, s.status = "done", text
        return {"FINISHED"}


class CG_OT_play_source(_WFOperator, bpy.types.Operator):
    """Play this source version's frames in the animation player set in Blender's preferences"""
    bl_idname = "comfygizmos.play_source"
    bl_label = "Play"
    wf_id: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        cam, wf = _camera(context), WF[self.wf_id]
        s = _settings(cam, self.wf_id)
        if s is None:
            return {"CANCELLED"}
        try:
            first, last = _clip_range(s, context.scene)
            pattern = _source_pattern(_take_root(context.scene, cam, wf), cam, wf, s.source_version)
            if first > last or _missing_frames(pattern, first, last, fresh=True):
                raise _Abort("source v{:03d} doesn't have all frames of {}-{} yet".format(s.source_version, first, last))
            _play_frames(context.scene, pattern, first, last)
        except _Abort as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        return {"FINISHED"}


def _output_take(s):
    """Versioned workflows: the take of the output version, else the newest take."""
    return _take(s, s.output_version) or max(_own_takes(s), key=lambda t: t.version, default=None)


def _ref_number(ref_name):
    """'ref3' -> 3 (the image number the model's prompt uses); None for a still with no number."""
    m = re.search(r"(\d+)$", ref_name)
    return int(m.group(1)) if m else None


class CG_OT_style_ref(_WFOperator, bpy.types.Operator):
    """Add 'Use image N as style reference.' to the prompt for this reference (the model's own name for it)"""
    bl_idname = "comfygizmos.style_ref"
    bl_label = "Style ref"
    wf_id: StringProperty(options={"HIDDEN"})
    ref: StringProperty(options={"HIDDEN"})

    def execute(self, context):
        s = self.settings(context)
        n = _ref_number(self.ref)
        if s is None or n is None or not hasattr(s, "k_prompt"):
            return {"CANCELLED"}
        line = BLENDER_WORKFLOWS[self.wf_id]["style_refs"].format(n)
        if line in s.k_prompt:
            self.report({"INFO"}, "the prompt already says: " + line)
            return {"CANCELLED"}
        s.k_prompt = (s.k_prompt.rstrip() + "\n" + line) if s.k_prompt.strip() else line
        if getattr(s, "ref_" + self.ref) is None:
            self.report({"WARNING"}, "added to the prompt, but {} has no image yet".format(self.ref))
        return {"FINISHED"}


class CG_OT_send_to(_WFOperator, bpy.types.Operator):
    """Use the output shown on the camera as another workflow's still on this camera"""
    bl_idname = "comfygizmos.send_to"
    bl_label = "Send to"
    wf_id: StringProperty(options={"HIDDEN"})
    target: StringProperty(options={"HIDDEN"})
    ref: StringProperty(options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        label = WF[props.target]["label"] if props.target in WF else props.target
        return "Use this output (the output version, else the newest) as {}'s '{}' still on this camera".format(
            label, props.ref)

    def execute(self, context):
        cam = _camera(context)
        s, t = _settings(cam, self.wf_id), _settings(cam, self.target)
        take = _output_take(s) if s is not None else None
        if take is None or t is None or not hasattr(t, "ref_" + self.ref):
            self.report({"ERROR"}, "nothing to send (no output yet, or {} isn't installed)".format(self.target))
            return {"CANCELLED"}
        try:
            img = _load_result(take, cam)
        except _Abort as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        setattr(t, "ref_" + self.ref, img)
        self.report({"INFO"}, "{}: '{}' = output v{:03d}".format(WF[self.target]["label"], self.ref, take.version))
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
    """Add the output shown on the camera to the compositor as an Image node"""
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
        comp_img, inverse = _compositor_image(img, scene)
        node.image = comp_img
        _sequence_frames(node, take)
        node.label = img.name
        node.location = (min(xs) - 500 if xs else -500, 0)
        scale = _render_size_scale(tree, node)
        notes = ["scaled to the render size"] if scale else []
        if inverse:
            notes.append("read through the inverse of the {} view".format(scene.view_settings.view_transform))
            if scene.view_settings.look not in ("None", ""):
                notes.append("the look '{}' still adds its contrast".format(scene.view_settings.look))
        self.report({"INFO"}, "added '{}' to the compositor{}".format(
            img.name, " - " + ", ".join(notes) if notes else ""))
        return {"FINISHED"}


COMP_TAG = "comfygizmos_comp"                   # a result's compositor copy: the file it reads
# the scene's view -> the colour space that undoes it ({} = the display): the result is a display-referred sRGB
# image, so read this way it comes out of the view transform looking as it does in the file
VIEW_INVERSE = {"AgX": "AgX Base {}", "Filmic": "Filmic {}", "Khronos PBR Neutral": "Khronos PBR Neutral {}"}


def _compositor_image(img, scene):
    """(image for the compositor's Image node, whether it is read through the view's inverse). The compositor's
    output goes through the scene's view transform (AgX by default), which would put a second tone curve on the
    result: dull, low contrast, flat whites. A copy tagged with that view's inverse colour space cancels it
    (Standard: the plain sRGB image is already right). The plain image stays sRGB for references and Send to."""
    pattern = VIEW_INVERSE.get(scene.view_settings.view_transform)
    if pattern is None:
        return img, False
    cs = pattern.format(scene.display_settings.display_device)
    path = os.path.normpath(bpy.path.abspath(img.filepath))
    copy = next((i for i in bpy.data.images if i.get(COMP_TAG) == path
                 and i.colorspace_settings.name == cs), None)
    if copy is None:
        copy = bpy.data.images.load(path, check_existing=False)
        copy.source = img.source
        copy.name = "{} ({})".format(img.name, scene.view_settings.view_transform)
        copy[COMP_TAG] = path
        copy[RESULT_TAG] = 1
        try:
            copy.colorspace_settings.name = cs
        except TypeError:                           # not in this OCIO config: the plain one
            bpy.data.images.remove(copy)
            return img, False
    return copy, True


def _render_size_scale(tree, image_node):
    """A Scale node set to Render Size after the Image node: without it the compositor (and the viewport
    compositor) places the image at its own pixel size, so it is cropped or shifts with the zoom. Blender 5
    has these as menu sockets, Blender 4 as node properties. Returns the node, or None if it couldn't be set."""
    scale = tree.nodes.new("CompositorNodeScale")
    scale.location = (image_node.location.x + 260, image_node.location.y)
    scale.label = "Render Size"
    done = False
    for name, value in (("Type", "Render Size"), ("Frame Type", "Stretch"), ("Interpolation", "Bicubic")):
        sock = scale.inputs.get(name)
        if sock is not None and hasattr(sock, "default_value"):
            try:
                sock.default_value = value
                done = done or name == "Type"
            except (TypeError, ValueError):
                pass
    if not done:                                          # Blender 4.x
        try:
            scale.space = "RENDER_SIZE"
            scale.frame_method = "STRETCH"
            done = True
        except (AttributeError, TypeError, ValueError):
            pass
    if not done:
        tree.nodes.remove(scale)
        return None
    tree.links.new(image_node.outputs[0], scale.inputs[0])
    return scale


class CG_OT_take_settings(_WFOperator, bpy.types.Operator):
    """Load the settings the shown take was made with (prompt, seed, references, source version ...)"""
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
        for spec in [k for k, _ in _specs(self.wf_id)] + _position_specs(wf):
            if spec["name"] not in data.get("values", {}):
                continue
            val = data["values"][spec["name"]]
            if spec["type"] == "choice":
                val = str(spec["values"].index(val)) if val in spec["values"] else None
            if val is not None:
                setattr(s, "k_" + spec["name"], val)
        if _versioned(self.wf_id) and data.get("source_version"):
            s.source_version = int(data["source_version"])      # the plate it was made from
        if _is_clip(self.wf_id) and data.get("last"):           # and its range, or the source would be extended
            frames, scene = (int(data["frame"]), int(data["last"])), context.scene
            s.use_range = frames != (scene.frame_start, scene.frame_end)
            if s.use_range:
                s.frame_first, s.frame_last = frames
        missing = []
        for ref in wf.get("refs", []):
            info = data.get("refs", {}).get(ref["name"])
            if info is None:
                setattr(s, "ref_" + ref["name"], None)
                continue
            img = bpy.data.images.get(info.get("image", "")) or next(
                (i for i in bpy.data.images if i.filepath and not i.get(BG_TAG) and not i.get(COMP_TAG)
                 and os.path.normpath(bpy.path.abspath(i.filepath)) == os.path.normpath(info["path"])), None)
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
        for t in sorted(_own_takes(s), key=lambda t: -t.version):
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
    specs = _specs(wf_id)

    col = layout.column()
    for spec, advanced in specs:
        if not advanced:
            _draw_knob(col, context, s, spec, wf_id)
            if spec["name"] == "seed":
                col.prop(s, "seed_increment")
    clip = _is_clip(wf_id)
    versioned = _versioned(wf_id)
    if wf.get("refs"):
        box = layout.box()
        show = True
        if versioned and not clip:                  # collapsed by default; the header says how many are set
            n = sum(1 for r in wf["refs"] if getattr(s, "ref_" + r["name"]) is not None)
            box.prop(s, "show_refs", icon="TRIA_DOWN" if s.show_refs else "TRIA_RIGHT", emboss=False,
                     text="References ({} set)".format(n) if n else "References")
            show = s.show_refs
        else:
            box.label(text="Stills" if clip else "References")
        for ref in wf["refs"] if show else []:
            row = box.row(align=True)
            row.template_ID(s, "ref_" + ref["name"], open="image.open",
                            text=ref["name"] + (" (required)" if ref.get("required") else ""))
            op = row.operator("comfygizmos.ref_from_take", text="", icon="RENDERLAYERS")
            op.wf_id, op.ref = wf_id, ref["name"]
            if BLENDER_WORKFLOWS[wf_id].get("style_refs") and _ref_number(ref["name"]) is not None:
                op = row.operator("comfygizmos.style_ref", text="Style ref")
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

    if versioned:                                   # source / output, Render, then how the output is shown
        _draw_refined(layout, context, s, wf_id)
        (_draw_clip_versions if clip else _draw_versions)(layout, context, cam, s, wf_id)
        _draw_status(layout, context, s)
        _draw_render_button(layout, cam, s, wf_id, clip)
        _draw_shown_output(layout, cam, s, wf_id)
        if clip:
            if _own_takes(s):
                row = layout.row(align=True)
                row.operator("comfygizmos.take_settings", icon="LOOP_BACK",
                             text="Use output v{:03d}'s settings".format(int(s.shown or 0))).wf_id = wf_id
                row.operator("comfygizmos.open_folder", text="", icon="FILE_FOLDER").wf_id = wf_id
            _draw_license(layout, context, wf)
        return

    row = layout.row()
    row.label(text="layout" if clip else "plate")
    row.prop(s, "plate_mode", expand=True)
    _draw_render_button(layout, cam, s, wf_id, clip)
    _draw_status(layout, context, s)
    _draw_refined(layout, context, s, wf_id)
    _draw_takes(layout, cam, s, wf_id)
    _draw_license(layout, context, wf)


def _draw_versions(layout, context, cam, s, wf_id):
    """The Nuke gizmos' source and output versions, each with its Version up button."""
    wf = WF[wf_id]
    try:
        folder = _take_root(context.scene, cam, wf)
    except _Abort:
        folder = None
    box = layout.box()
    row = box.row()
    row.label(text="input")
    row.prop(s, "plate_mode", expand=True)

    row = box.row(align=True)
    row.prop(s, "source_version")
    op = row.operator("comfygizmos.version_up", text="Version up source", icon="ADD")
    op.wf_id, op.which = wf_id, "SOURCE"
    frame = context.scene.frame_current
    info = _source_info(_source_pattern(folder, cam, wf, s.source_version), frame) if folder else ""
    sub = box.row()
    sub.enabled = False
    sub.label(text=info or "frame {} not rendered yet - Render renders it first".format(frame),
              icon="CHECKMARK" if info else "BLANK1")
    if folder:
        _thumbnail(box, *_source_thumb(folder, cam, wf, s.source_version, frame))

    row = box.row(align=True)
    row.prop(s, "output_version")
    op = row.operator("comfygizmos.version_up", text="Version up output", icon="ADD")
    op.wf_id, op.which = wf_id, "OUTPUT"
    if folder and _output_exists(folder, cam, wf, s.output_version):
        sub = box.row()
        sub.enabled = False
        sub.label(text="v{:03d} exists - Render asks before overwriting".format(s.output_version), icon="INFO")
    if folder:
        _thumbnail(box, *_output_thumb(folder, cam, wf, s.output_version))


def _draw_clip_versions(layout, context, cam, s, wf_id):
    """_draw_versions for a frame range: the source is a playblast that can be made and played on its own."""
    wf = WF[wf_id]
    first, last = _clip_range(s, context.scene)
    try:
        folder = _take_root(context.scene, cam, wf)
    except _Abort:
        folder = None
    box = layout.box()
    row = box.row()
    row.label(text="layout")
    row.prop(s, "plate_mode", expand=True)

    row = box.row(align=True)
    row.prop(s, "source_version")
    op = row.operator("comfygizmos.version_up", text="Version up source", icon="ADD")
    op.wf_id, op.which = wf_id, "SOURCE"
    if folder:
        pattern = _source_pattern(folder, cam, wf, s.source_version)
        text, icon = _clip_source_info(pattern, first, last)
        missing = _missing_frames(pattern, first, last)
        sub = box.row()
        sub.enabled = False
        sub.label(text=text, icon=icon)
        row = box.row(align=True)
        sub = row.row(align=True)
        sub.enabled = bool(missing)
        sub.operator("comfygizmos.make_source", icon="RENDER_ANIMATION",
                     text="Make playblast" if s.plate_mode == "SOLID" else "Render the frames").wf_id = wf_id
        sub = row.row(align=True)
        sub.enabled = first <= last and not missing
        sub.operator("comfygizmos.play_source", icon="PLAY").wf_id = wf_id
        gone = set(missing)                               # one fixed frame: the thumbnail doesn't follow the playhead
        shown = next((f for f in range(first, last + 1) if f not in gone), None)
        if shown is not None:
            _thumbnail(box, pattern % shown, "source v{:03d}, frame {}".format(s.source_version, shown))

    row = box.row(align=True)
    row.prop(s, "output_version")
    op = row.operator("comfygizmos.version_up", text="Version up output", icon="ADD")
    op.wf_id, op.which = wf_id, "OUTPUT"
    if folder and _clip_output_exists(folder, cam, wf, s.output_version):
        sub = box.row()
        sub.enabled = False
        sub.label(text="v{:03d} exists - Render asks before overwriting".format(s.output_version), icon="INFO")
    take = _output_take(s)
    if take is not None:
        _thumbnail(box, take.path, "{}output {}".format("" if take.version == s.output_version else "latest: ",
                                                       _take_label(take)))


_PREVIEWS = None                                  # bpy.utils.previews collection for the thumbnails
THUMB_SCALE = 10.5                                # x 20 px = 210 px wide
SOURCE_FILE_RE = re.compile(r"_v(\d+)\.(\d+)\.png$", re.I)


def _thumbnail(layout, path, caption):
    """A thumbnail of the file (reloaded when the file changes), with a caption under it."""
    if not path or _PREVIEWS is None:
        return
    try:
        key = "{}|{}".format(path, os.path.getmtime(path))
    except OSError:
        return
    if key not in _PREVIEWS:
        _PREVIEWS.load(key, path, "IMAGE")
    col = layout.column(align=True)
    col.template_icon(icon_value=_PREVIEWS[key].icon_id, scale=THUMB_SCALE)
    sub = col.row()
    sub.alignment = "CENTER"
    sub.enabled = False
    sub.label(text=caption)


def _source_thumb(folder, cam, wf, version, frame):
    """(file, caption): this source version's frame, else the newest source on disk."""
    cur = _source_pattern(folder, cam, wf, version) % frame
    if os.path.isfile(cur):
        return cur, "source v{:03d}, frame {}".format(version, frame)
    d = folder + "/sources"
    files = [d + "/" + n for n in (os.listdir(d) if os.path.isdir(d) else []) if SOURCE_FILE_RE.search(n)]
    if not files:
        return None, ""
    newest = max(files, key=os.path.getmtime)
    m = SOURCE_FILE_RE.search(newest)
    return newest, "latest: source v{:03d}, frame {}".format(int(m.group(1)), int(m.group(2)))


def _output_file(folder, cam, wf, version):
    d = _output_dir(folder, version)
    listing = os.listdir(d) if os.path.isdir(d) else []
    for name in _output_names(cam, wf, version):          # the current name first, then an older take's
        files = sorted(n for n in listing if n.startswith(name + ".") and n.lower().endswith(".png"))
        if files:
            return d + "/" + files[0]
    return None


def _output_thumb(folder, cam, wf, version):
    """(file, caption): this output version's result, else the highest output version that has one."""
    path = _output_file(folder, cam, wf, version)
    if path:
        return path, "output v{:03d}".format(version)
    for v in range(_highest_output(folder), 0, -1):
        path = _output_file(folder, cam, wf, v)
        if path:
            return path, "latest: output v{:03d}".format(v)
    return None, ""


def _draw_render_button(layout, cam, s, wf_id, clip):
    row = layout.row(align=True)
    row.scale_y = 1.4
    if (cam.name, wf_id) in _JOBS:
        row.operator("comfygizmos.cancel", icon="CANCEL").wf_id = wf_id
    else:
        row.operator("comfygizmos.render", icon="RENDER_ANIMATION" if clip else "RENDER_STILL",
                     text="Render clip in ComfyUI" if clip else "Render in ComfyUI").wf_id = wf_id


def _draw_status(layout, context, s):
    if s.status:
        _wrapped(layout, context, s.status, icon={"done": "CHECKMARK", "failed": "ERROR", "cancelled": "CANCEL"}
                 .get(s.state, "TIME"))


def _draw_refined(layout, context, s, wf_id):
    if s.refined:
        box = layout.box()
        box.prop(s, "show_refined", icon="TRIA_DOWN" if s.show_refined else "TRIA_RIGHT", emboss=False,
                 text="Refined prompt")
        if s.show_refined:
            _wrapped(box, context, s.refined)
        box.operator("comfygizmos.use_refined").wf_id = wf_id


def _draw_takes(layout, cam, s, wf_id):
    if not _own_takes(s):
        return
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


def _draw_shown_output(layout, cam, s, wf_id):
    """Versioned workflows: the output version is the take, so only how it is shown on the camera."""
    bg = _our_background(cam)
    if bg is None or not _own_takes(s):
        return
    box = layout.box()
    row = box.row(align=True)
    row.prop(bg, "show_background_image", text="Camera Foreground")
    row.prop(bg, "alpha", text="opacity", slider=True)
    if not cam.data.show_background_images:
        box.prop(cam.data, "show_background_images", text="camera backgrounds are off")
    box.operator("comfygizmos.to_compositor", icon="NODE_COMPOSITING").wf_id = wf_id
    for target, ref, label in BLENDER_WORKFLOWS[wf_id].get("send_to", []):
        if target in WF and models.is_picked(models.read_prefs(), target):
            op = box.operator("comfygizmos.send_to", text=label, icon="FORWARD")
            op.wf_id, op.target, op.ref = wf_id, target, ref


def _draw_license(layout, context, wf):
    lic = next((u for u in wf.get("usage", []) if u.startswith("License")), "")
    if lic:
        col = layout.column()
        col.enabled = False
        _wrapped(col, context, lic)


def _panel_class(wf_id, wf):
    return type("VIEW3D_PT_comfygizmos_" + wf_id, (bpy.types.Panel,), {
        "bl_space_type": "VIEW_3D", "bl_region_type": "UI", "bl_category": "ComfyGizmos",
        "bl_label": wf["label"], "bl_parent_id": "VIEW3D_PT_comfygizmos", "wf_id": wf_id, "draw": _draw_workflow,
        "bl_options": {"DEFAULT_CLOSED"},
    })


# --------------------------------------------------------------------------- registration

_STATIC = (CG_Prefs, CG_Take, CG_OT_render, CG_OT_version_up, CG_OT_make_source, CG_OT_play_source,
           CG_OT_style_ref, CG_OT_send_to, CG_OT_cancel, CG_OT_use_refined, CG_OT_to_compositor,
           CG_OT_take_settings, CG_OT_ref_from_take, CG_OT_edit_text, CG_OT_open_folder,
           VIEW3D_PT_comfygizmos)


def register():
    for cls in _STATIC:
        bpy.utils.register_class(cls)
        _CLASSES.append(cls)
    WF.clear()
    WF.update(graph.load_workflows(WORKFLOW_DIR, BLENDER_WORKFLOWS))
    for wf_id, wf in WF.items():
        _add_auto_size(wf_id, wf)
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
    global _PREVIEWS
    _PREVIEWS = bpy.utils.previews.new()
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=1.0, persistent=True)
    if _file_opened not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_file_opened)
    if _file_opened not in bpy.app.handlers.save_post:      # Save As can make it another shot's file
        bpy.app.handlers.save_post.append(_file_opened)
    from . import tatami                           # Comfy Tatami: image / text -> PBR material (its own panel)
    tatami.register()


def unregister():
    from . import tatami
    tatami.unregister()
    for job in _JOBS.values():
        job["stop"] = True
    _JOBS.clear()
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _file_opened in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_file_opened)
    if _file_opened in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(_file_opened)
    for wf_id in WF:
        if hasattr(bpy.types.Object, "cg_" + wf_id):
            delattr(bpy.types.Object, "cg_" + wf_id)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    _CLASSES.clear()
    global _PREVIEWS
    if _PREVIEWS is not None:
        bpy.utils.previews.remove(_PREVIEWS)
        _PREVIEWS = None
