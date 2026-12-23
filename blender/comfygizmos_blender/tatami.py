"""Comfy Tatami in Blender: a texture image, or a text prompt, -> five PBR maps -> a material.

3D Viewport > Sidebar > ComfyGizmos > Comfy Tatami Material. Unlike the camera workflows it doesn't render the
scene: the source is an image file, the Base Color image of the active object's material, or (text mode) a
seamless texture MiniMax H3 Image makes from the prompt. Each render is a new take folder
<output folder>/<blend>/Materials/<Name>_Tatami/v###/ with the maps (<Name>_Tatami_<map>_v###.####.png) and
take.json; the material <Name>_Tatami is built (or rebuilt) from them and put on the selected objects.
Settings live on the scene."""
import json
import os
import sys
import threading
import time

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, \
    PointerProperty, StringProperty

from . import graph
from .shared import client, models

WF_ID = "tatami"
MAPS = ("basecolor", "normal", "height", "roughness", "ao")
DATA_MAPS = ("normal", "height", "roughness", "ao")          # Non-Color in the material
POLL_SECONDS = 2.0
NO_CONTACT_SECONDS = 300

_JOB = {}                                                    # the render in flight (one at a time)
_CLASSES = []
WF = {}


def _main():
    return sys.modules[__package__]                          # the add-on module: prefs, names, take folders


# --------------------------------------------------------------------------- settings

class CG_TatamiTake(bpy.types.PropertyGroup):
    version: IntProperty()
    folder: StringProperty()
    files: StringProperty()                                  # json {map: path}
    label: StringProperty()


def _take_items(self, context):
    items = [(str(t.version), "v{:03d}  {}".format(t.version, t.label), "") for t in reversed(self.takes)]
    _ENUM_KEEP[:] = items or [("0", "no takes yet", "")]
    return _ENUM_KEEP


_ENUM_KEEP = []


def _settings_class(wf):
    knobs = {k["name"]: k for k in wf.get("knobs", [])}
    ann = {
        "mode": EnumProperty(name="Source", items=[("image", "Image", "A texture image becomes the maps"),
                                                   ("text", "Text", "MiniMax H3 Image makes a seamless "
                                                                    "texture from the prompt first")]),
        "source_kind": EnumProperty(name="Image", items=[
            ("file", "File", "An image file"),
            ("active", "Active material", "The Base Color image of the active object's material")]),
        "source_file": StringProperty(name="Image file", subtype="FILE_PATH"),
        "mat_name": StringProperty(name="Name", description="The material is <Name>_Tatami, and the take folder "
                                                            "Materials/<Name>_Tatami. Empty: the image file's "
                                                            "name, or 'Texture' in text mode"),
        "seed_increment": BoolProperty(name="increment", default=True,
                                       description="Raise the seed by 1 after each render"),
        "tiling": FloatProperty(name="Tiling", default=1.0, min=0.01, soft_max=50.0,
                                description="How often the maps repeat across the UVs (Mapping node scale)"),
        "bump": FloatProperty(name="Bump strength", default=0.05, min=0.0, soft_max=1.0,
                              description="Height -> Displacement node scale (the material bumps only)"),
        "ao_in_base": BoolProperty(name="AO into base colour", default=False,
                                   description="Multiply the AO map into the base colour (not physically "
                                               "correct, but grounds crevices in Eevee)"),
        "flip_green": BoolProperty(name="Flip normal green (DirectX)", default=False,
                                   description="Invert the normal map's green channel. Off = the map is used "
                                               "as written (Blender expects OpenGL)"),
        "assign": BoolProperty(name="Assign to selected", default=True,
                               description="Put the material on the selected mesh objects when it's done"),
        "state": StringProperty(), "status": StringProperty(),
        "takes": CollectionProperty(type=CG_TatamiTake),
        "shown": EnumProperty(name="Take", items=_take_items),
    }
    for name, spec in knobs.items():
        if spec["type"] == "multiline" or spec["type"] == "string":
            ann["k_" + name] = StringProperty(name=spec["label"], default=spec.get("default", ""),
                                              description=spec.get("tooltip", ""))
        elif spec["type"] == "int":
            kw = {k: spec[k] for k in ("min", "max") if k in spec}
            ann["k_" + name] = IntProperty(name=spec["label"], default=spec.get("default", 0),
                                           description=spec.get("tooltip", ""), **kw)
        elif spec["type"] == "bool":
            ann["k_" + name] = BoolProperty(name=spec["label"], default=bool(spec.get("default")),
                                            description=spec.get("tooltip", ""))
        elif spec["type"] == "choice":
            ann["k_" + name] = EnumProperty(name=spec["label"], items=[(v, v, "") for v in spec["values"]],
                                            default=spec.get("default", spec["values"][0]),
                                            description=spec.get("tooltip", ""))
    return type("CG_TatamiSettings", (bpy.types.PropertyGroup,), {"__annotations__": ann})


def _s(context):
    return getattr(context.scene, "cg_tatami", None)


# --------------------------------------------------------------------------- source

def _active_base_image(context):
    obj = context.active_object
    mat = obj.active_material if obj else None
    if mat is None or not mat.use_nodes:
        return None
    for node in mat.node_tree.nodes:
        if node.type == "BSDF_PRINCIPLED":
            sock = node.inputs.get("Base Color")
            if sock and sock.is_linked and sock.links[0].from_node.type == "TEX_IMAGE":
                return sock.links[0].from_node.image
    return next((n.image for n in mat.node_tree.nodes if n.type == "TEX_IMAGE" and n.image), None)


def _source(context, s, take_dir, stem):
    """(image file to send, its long edge, a name for the material)."""
    m = _main()
    if s.source_kind == "file":
        path = bpy.path.abspath(s.source_file) if s.source_file else ""
        if not path or not os.path.isfile(path):
            raise m._Abort("pick an image file")
        img = bpy.data.images.load(path, check_existing=True)
        return path, max(img.size), os.path.splitext(os.path.basename(path))[0]
    img = _active_base_image(context)
    if img is None:
        raise m._Abort("the active object's material has no Base Color image")
    path = bpy.path.abspath(img.filepath) if img.filepath else ""
    if not (path and os.path.isfile(path)) or img.packed_file is not None or img.is_dirty:
        os.makedirs(take_dir, exist_ok=True)                 # packed / generated / edited: send a copy
        path = "{}/{}_source.png".format(take_dir, stem)
        img.save_render(path)
    return path, max(img.size), os.path.splitext(img.name)[0]


# --------------------------------------------------------------------------- render

def render(context):
    m = _main()
    s, scene = _s(context), context.scene
    wf = WF[WF_ID]
    if _JOB:
        raise m._Abort("a Tatami render is already running - Cancel it first")
    host = m._prefs().host.strip() or client.DEFAULT_HOST
    if not client.is_up(host):
        raise m._Abort("ComfyUI is not running at " + host)
    root = m._prefs().output_root.strip() or "//comfy"
    if root.startswith("//") and not bpy.data.filepath:
        raise m._Abort("save the .blend first (the output folder is next to it), or set an absolute "
                       "output folder in the add-on preferences")
    root = os.path.normpath(bpy.path.abspath(root))
    blend = os.path.splitext(os.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else "untitled"

    name = s.mat_name.strip()
    if not name and s.mode == "image" and s.source_kind == "file" and s.source_file:
        name = os.path.splitext(os.path.basename(bpy.path.abspath(s.source_file)))[0]
    if not name and s.mode == "image" and s.source_kind == "active":
        img = _active_base_image(context)
        name = os.path.splitext(img.name)[0] if img else ""
    name = m._clean(name or "Texture")
    folder = os.path.join(root, m._clean(blend), "Materials", "{}_{}".format(name, wf["suffix"])).replace("\\", "/")
    version = m._next_version(folder)
    take_dir = "{}/v{:03d}".format(folder, version)
    stem = "{}_{}".format(name, wf["suffix"])
    out_stem = "{}_v{:03d}".format(stem, version)

    values = {k["name"]: getattr(s, "k_" + k["name"]) for k in wf["knobs"]}
    note = ""
    if s.mode == "image":
        source, size, _ = _source(context, s, take_dir, out_stem)
        scale = size > values["max_size"]
        note = "{}{}".format(os.path.basename(source), " scaled to {}".format(values["max_size"]) if scale else "")
    else:
        if not values["prompt"].strip():
            raise m._Abort("write a prompt")
        source, scale = "", False
        note = "seed {}".format(values["seed"])
    os.makedirs(take_dir, exist_ok=True)

    # the stem goes in each map's name before the version: <Name>_Tatami_<map>_v###
    prompt, writes = graph.build_tatami_prompt(m.WORKFLOW_DIR, wf, values, s.mode, source, scale, take_dir, stem)
    files = {}
    for mp, nid in writes.items():
        prompt[nid]["inputs"]["filename"] = "{}_{}_v{:03d}".format(stem, mp, version)
        files[mp] = client.write_first_path(host, prompt[nid]["inputs"])
    prompt_id = client.submit(host, prompt)
    if s.mode == "text" and s.seed_increment:
        s.k_seed = values["seed"] + 1
    try:
        with open("{}/take.json".format(take_dir), "w", encoding="utf-8") as f:
            json.dump({"workflow": WF_ID, "mode": s.mode, "source": source, "version": version, "name": name,
                       "values": values, "files": files, "prompt_id": prompt_id, "blend": bpy.data.filepath,
                       "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2, ensure_ascii=False)
    except OSError as e:
        print("[ComfyGizmos] take.json not saved:", e)
    _JOB.update({"host": host, "prompt_id": prompt_id, "files": files, "version": version, "folder": take_dir,
                 "material": stem, "note": note, "started": time.time(), "poll": ("queued", None),
                 "scene": scene.name})
    threading.Thread(target=_poll, args=(_JOB,), daemon=True).start()
    s.state, s.status = "queued", "queued - v{:03d}".format(version)


def _poll(job):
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
    if not _JOB:
        return 0.5
    scene = bpy.data.scenes.get(_JOB.get("scene", ""))
    s = getattr(scene, "cg_tatami", None) if scene else None
    if s is None:
        _JOB["stop"] = True
        _JOB.clear()
        return 0.5
    state, info = _JOB["poll"]
    if state in ("done", "error", "missing"):
        job = dict(_JOB)
        _JOB.clear()
        _finish(job, s, state, info)
    else:
        secs = int(time.time() - _JOB["started"])
        text = ("no answer from ComfyUI yet ({}s) - still trying".format(secs) if _JOB.get("no_contact") else
                "queued ({} ahead)".format(info) if state == "queued" and info else
                "rendering v{:03d} - {}s".format(_JOB["version"], secs))
        if s.status == text:
            return 0.5
        s.status, s.state = text, state
    _main()._redraw()
    return 0.5


def _finish(job, s, state, info):
    secs = int(time.time() - job["started"])
    if state != "done":
        s.state = "cancelled" if job.get("cancelled") else "failed"
        s.status = "cancelled" if job.get("cancelled") else "failed: " + (
            info if state == "error" else "ComfyUI lost the job (restarted?)")
        return
    missing = [mp for mp in MAPS if not os.path.isfile(job["files"].get(mp, ""))]
    if missing:
        s.state, s.status = "failed", "finished, but maps are missing: " + ", ".join(missing)
        return
    take = s.takes.add()
    take.version, take.folder, take.files = job["version"], job["folder"], json.dumps(job["files"])
    take.label = job["note"]
    s.shown = str(job["version"])
    try:
        mat = build_material(job["material"], job["files"], s)
        n = _assign(mat, s, bpy.data.scenes.get(job["scene"]))
    except Exception as e:                                   # a material problem: the maps are still on disk
        s.state, s.status = "failed", "maps written, material not built: {}".format(e)
        return
    s.state = "done"
    s.status = "done in {}s - v{:03d} - {}{}".format(secs, job["version"], mat.name,
                                                    ", on {} object(s)".format(n) if n else "")


# --------------------------------------------------------------------------- material

def _image(path, data):
    path = os.path.normpath(path)
    img = next((i for i in bpy.data.images if i.filepath and os.path.normpath(bpy.path.abspath(i.filepath)) == path),
               None)
    if img is None:
        img = bpy.data.images.load(path)
    else:
        img.reload()
    img.colorspace_settings.name = "Non-Color" if data else "sRGB"
    return img


def build_material(name, files, s):
    """<Name>_Tatami: Principled BSDF fed by the maps, a Mapping node for tiling, height as bump. Rebuilt each
    time (the node tree is cleared), so hand edits to it are replaced."""
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (900, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (550, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    coord = nt.nodes.new("ShaderNodeTexCoord")
    coord.location = (-900, 0)
    mapping = nt.nodes.new("ShaderNodeMapping")
    mapping.location = (-700, 0)
    mapping.inputs["Scale"].default_value = (s.tiling, s.tiling, s.tiling)
    nt.links.new(coord.outputs["UV"], mapping.inputs["Vector"])
    tex = {}
    for i, mp in enumerate(MAPS):
        node = nt.nodes.new("ShaderNodeTexImage")
        node.name = node.label = mp
        node.image = _image(files[mp], mp in DATA_MAPS)
        node.extension = "REPEAT"
        node.location = (-400, 400 - i * 280)
        nt.links.new(mapping.outputs["Vector"], node.inputs["Vector"])
        tex[mp] = node
    base = tex["basecolor"].outputs["Color"]
    if s.ao_in_base:
        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type, mix.blend_type = "RGBA", "MULTIPLY"
        mix.inputs["Factor"].default_value = 1.0
        mix.location = (150, 400)
        nt.links.new(base, mix.inputs[6])
        nt.links.new(tex["ao"].outputs["Color"], mix.inputs[7])
        base = mix.outputs[2]
    nt.links.new(base, bsdf.inputs["Base Color"])
    nt.links.new(tex["roughness"].outputs["Color"], bsdf.inputs["Roughness"])
    nmap = nt.nodes.new("ShaderNodeNormalMap")
    nmap.location = (250, -250)
    ncol = tex["normal"].outputs["Color"]
    if s.flip_green:
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        sep.location = (-100, -250)
        inv = nt.nodes.new("ShaderNodeMath")
        inv.operation = "SUBTRACT"
        inv.inputs[0].default_value = 1.0
        inv.location = (50, -300)
        comb = nt.nodes.new("ShaderNodeCombineColor")
        comb.location = (100, -250)
        nt.links.new(ncol, sep.inputs["Color"])
        nt.links.new(sep.outputs[0], comb.inputs[0])
        nt.links.new(sep.outputs[1], inv.inputs[1])
        nt.links.new(inv.outputs[0], comb.inputs[1])
        nt.links.new(sep.outputs[2], comb.inputs[2])
        ncol = comb.outputs["Color"]
    nt.links.new(ncol, nmap.inputs["Color"])
    nt.links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])
    disp = nt.nodes.new("ShaderNodeDisplacement")
    disp.location = (550, -450)
    disp.inputs["Midlevel"].default_value = 0.5
    disp.inputs["Scale"].default_value = s.bump
    nt.links.new(tex["height"].outputs["Color"], disp.inputs["Height"])
    nt.links.new(disp.outputs["Displacement"], out.inputs["Displacement"])
    if hasattr(mat, "displacement_method"):                  # 4.1+; earlier it was on mat.cycles
        mat.displacement_method = "BUMP"
    elif hasattr(mat, "cycles"):
        mat.cycles.displacement_method = "BUMP"
    return mat


def _assign(mat, s, scene=None):
    if not s.assign:
        return 0
    scene = scene or bpy.context.scene
    layer = getattr(bpy.context, "view_layer", None)
    if layer is None or layer not in scene.view_layers[:]:
        layer = scene.view_layers[0]
    n = 0
    for obj in [o for o in scene.objects if o.select_get(view_layer=layer)]:
        if obj.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"}:
            obj.active_material = mat
            n += 1
    return n


# --------------------------------------------------------------------------- operators

class CG_OT_tatami_render(bpy.types.Operator):
    """Make the PBR maps in ComfyUI and build the material"""
    bl_idname = "comfygizmos.tatami_render"
    bl_label = "Make material"

    def execute(self, context):
        m = _main()
        s = _s(context)
        try:
            render(context)
        except (m._Abort, client.ComfyError) as e:
            s.state, s.status = "failed", str(e)
            self.report({"ERROR"}, str(e) or "not sent")
            return {"CANCELLED"}
        return {"FINISHED"}


class CG_OT_tatami_cancel(bpy.types.Operator):
    """Cancel the Tatami render"""
    bl_idname = "comfygizmos.tatami_cancel"
    bl_label = "Cancel"

    def execute(self, context):
        if _JOB:
            _JOB["cancelled"] = True
            try:
                client.cancel(_JOB["host"], _JOB["prompt_id"])
            except client.ComfyError:
                pass
        return {"FINISHED"}


def _shown_take(s):
    return next((t for t in s.takes if str(t.version) == s.shown), None)


class CG_OT_tatami_apply(bpy.types.Operator):
    """Rebuild the material from the chosen take (with the current tiling / bump / AO / normal settings) and
    assign it to the selected objects"""
    bl_idname = "comfygizmos.tatami_apply"
    bl_label = "Apply take"

    def execute(self, context):
        s = _s(context)
        take = _shown_take(s)
        if take is None:
            return {"CANCELLED"}
        files = json.loads(take.files or "{}")
        if any(not os.path.isfile(files.get(mp, "")) for mp in MAPS):
            self.report({"ERROR"}, "maps of v{:03d} are missing on disk".format(take.version))
            return {"CANCELLED"}
        name = os.path.basename(os.path.dirname(take.folder))
        mat = build_material(name, files, s)
        n = _assign(mat, s, context.scene)
        s.status = "v{:03d} applied - {}{}".format(take.version, mat.name, ", on {} object(s)".format(n) if n else "")
        return {"FINISHED"}


class CG_OT_tatami_folder(bpy.types.Operator):
    """Open the chosen take's folder"""
    bl_idname = "comfygizmos.tatami_folder"
    bl_label = "Open folder"

    def execute(self, context):
        take = _shown_take(_s(context))
        if take is None or not os.path.isdir(take.folder):
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=take.folder)
        return {"FINISHED"}


# --------------------------------------------------------------------------- panel

class VIEW3D_PT_comfygizmos_tatami(bpy.types.Panel):
    bl_space_type, bl_region_type, bl_category = "VIEW_3D", "UI", "ComfyGizmos"
    bl_label = "Comfy Tatami Material"
    bl_parent_id = "VIEW3D_PT_comfygizmos"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        m = _main()
        s, layout = _s(context), self.layout
        layout.row().prop(s, "mode", expand=True)
        col = layout.column()
        if s.mode == "image":
            col.prop(s, "source_kind", text="")
            if s.source_kind == "file":
                col.prop(s, "source_file", text="")
            else:
                img = _active_base_image(context)
                col.label(text=img.name if img else "no Base Color image on the active material",
                          icon="IMAGE_DATA" if img else "ERROR")
            col.prop(s, "k_max_size")
        else:
            row = col.row(align=True)
            row.label(text="prompt")
            col.prop(s, "k_prompt", text="")
            row = col.row(align=True)
            row.prop(s, "k_seed")
            row.prop(s, "seed_increment", toggle=True)
            col.prop(s, "k_texture_size")
        col.prop(s, "k_seamless")
        col.prop(s, "mat_name")
        box = layout.box()
        box.label(text="Material")
        box.prop(s, "tiling")
        box.prop(s, "bump")
        box.prop(s, "ao_in_base")
        box.prop(s, "flip_green")
        box.prop(s, "assign")
        row = layout.row(align=True)
        row.scale_y = 1.4
        if _JOB:
            row.operator(CG_OT_tatami_cancel.bl_idname, icon="CANCEL")
        else:
            row.operator(CG_OT_tatami_render.bl_idname, icon="MATERIAL")
        if s.status:
            m._wrapped(layout, context, s.status, icon="ERROR" if s.state == "failed" else "INFO")
        if len(s.takes):
            row = layout.row(align=True)
            row.prop(s, "shown", text="")
            row.operator(CG_OT_tatami_apply.bl_idname, text="", icon="CHECKMARK")
            row.operator(CG_OT_tatami_folder.bl_idname, text="", icon="FILE_FOLDER")
        m._draw_license(layout, context, WF[WF_ID])


# --------------------------------------------------------------------------- registration

def register():
    WF.clear()
    WF.update(graph.load_workflows(_main().WORKFLOW_DIR, [WF_ID]))
    if WF_ID not in WF:
        return
    pg = _settings_class(WF[WF_ID])
    for cls in (CG_TatamiTake, pg, CG_OT_tatami_render, CG_OT_tatami_cancel, CG_OT_tatami_apply,
                CG_OT_tatami_folder):
        bpy.utils.register_class(cls)
        _CLASSES.append(cls)
    bpy.types.Scene.cg_tatami = PointerProperty(type=pg)
    if models.is_picked(models.read_prefs(), WF_ID):
        bpy.utils.register_class(VIEW3D_PT_comfygizmos_tatami)
        _CLASSES.append(VIEW3D_PT_comfygizmos_tatami)
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=1.0, persistent=True)


def unregister():
    if _JOB:
        _JOB["stop"] = True
        _JOB.clear()
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if hasattr(bpy.types.Scene, "cg_tatami"):
        del bpy.types.Scene.cg_tatami
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    _CLASSES.clear()
