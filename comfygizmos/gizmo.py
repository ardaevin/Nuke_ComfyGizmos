"""ComfyUI workflows as Nuke nodes.

Each workflow in ./workflows (a manifest + an API-format graph) becomes a Group
node. "Render in ComfyUI" sends the upstream plate to ComfyUI, waits in a
background thread, then loads the result into the node's own Read - so the
node's output is the ComfyUI result and ComfyUI only has to be running."""
import copy
import glob
import json
import math
import os
import re
import threading
import time
import uuid

import nuke

from . import client, colorspace, fal, models

WORKFLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workflows")
# FalGizmos: manifests with "backend": "fal" - they call fal.ai straight from Nuke, no ComfyUI and no API graph.
# Kept apart from workflows/ so the ComfyUI installer and catalog tools never see them.
FAL_WORKFLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fal_workflows")
FAL_OUTPUT_SUBPATH = "Comp/Inputs/fal"
PREFS_FILE = models.PREFS_FILE
DEFAULT_PREFS = {
    "host": client.DEFAULT_HOST,
    "output_subpath": "Comp/Inputs/ComfyUI",   # under the shot root (project dir, else one up from the .nk)
}
MOVIE_EXT = {"mov", "mp4", "m4v", "avi", "mkv", "webm", "mxf"}
FRAME_TOKEN = re.compile(r"%0?\d*d|#+|@+")
POLL_SECONDS = 2.0
WRITE_CHECK_SECONDS = 4.0      # how often the frames written so far are counted
MAX_PATH = 259             # longest file path Nuke can open on Windows (no long-path support)
NO_CONTACT_SECONDS = 300   # keep trying this long when ComfyUI doesn't answer (it can be too busy to reply)
# Output root knob text that stands for the evaluated project directory.
PROJECT_TOKEN = "[value root.project_directory]"
# What a Read set to "default" (or to an OCIO role) means in our scripts.
DEFAULT_COLORSPACE = "ACES - ACES2065-1"

TILE_DEFAULT = 0x3F5F8AFF   # the gizmos' blue
# Node colour by render state. Green and red also differ a lot in brightness (bright vs dark), so they stay
# apart for red-green colour blindness too; the state word on the label says the same thing.
STATE_TILE = {
    "rendering": 0xD2B43CFF, "queued": 0xD2B43CFF, "refining": 0xD2B43CFF,   # yellow
    "done": 0x52C468FF,                                                        # bright green
    "failed": 0x7A1F1FFF, "cancelled": 0x7A1F1FFF,                              # dark red
    "no contact": 0xD2803CFF,                                                  # orange: not known to have failed
}
# Retired workflow id -> the one that replaced it (nodes in old scripts keep working).
WORKFLOW_ALIASES = {"ltx_alpha_crop": "ltx_alpha",     # the crop test became LTX Alpha Gen (2026-10-22)
                    "ltx_upscale": "ltx_refine"}      # LTX Upscale was renamed LTX Refine (2026-11-07)
_jobs = {}   # node full name -> job dict, while a render is in flight


# --------------------------------------------------------------------------- workflows / prefs

def workflows():
    """{id: manifest} for every workflows/*.json that has its API graph next to it."""
    found = {}
    for path in sorted(glob.glob(os.path.join(WORKFLOW_DIR, "*.json"))):
        if path.endswith(".api.json"):
            continue
        with open(path, encoding="utf-8") as f:
            wf = json.load(f)
        if wf.get("blender_only"):                       # a Blender add-on workflow (Comfy Tatami): no Nuke node
            continue
        if os.path.isfile(os.path.join(WORKFLOW_DIR, wf["api"])):
            found[wf["id"]] = wf
    for path in sorted(glob.glob(os.path.join(FAL_WORKFLOW_DIR, "*.json"))):
        with open(path, encoding="utf-8") as f:
            wf = json.load(f)
        wf["backend"] = "fal"
        found[wf["id"]] = wf
    for old, new in WORKFLOW_ALIASES.items():           # retired workflows: their nodes keep working
        if new in found and old not in found:
            found[old] = found[new]
    return found


def _api_graph(wf):
    """The workflow's API graph, its model loaders pointed at the files of the tier set in the prefs."""
    with open(os.path.join(WORKFLOW_DIR, wf["api"]), encoding="utf-8") as f:
        return models.swap(json.load(f), *models.settings(prefs()))


def prefs():
    data = dict(DEFAULT_PREFS)
    data.update(models.read_prefs())
    return data


def register_menu():
    """Nodes > ComfyUI > <one entry per workflow picked in the installer (all if none were)>, Check setup."""
    menu = nuke.menu("Nodes").addMenu("ComfyUI")
    fal_menu = None
    settings = prefs()
    for wf_id, wf in sorted(workflows().items(), key=lambda kv: kv[1]["label"]):
        if wf_id != wf["id"]:                            # an alias of a retired workflow: no menu entry
            continue
        if _is_fal(wf):                                  # Nodes > FalGizmos: fal.ai straight from Nuke
            fal_menu = fal_menu or nuke.menu("Nodes").addMenu("FalGizmos")
            fal_menu.addCommand(wf["label"], "comfygizmos.create({!r})".format(wf_id))
            continue
        if not models.is_picked(settings, wf_id):
            continue
        menu.addCommand(wf["label"], "comfygizmos.create({!r})".format(wf_id))
    menu.addSeparator()
    menu.addCommand("Check setup...", "comfygizmos.check_setup()")
    try:
        nuke.removeOnScriptLoad(resume_jobs)              # once, even if the menu is built again
    except Exception:
        pass
    nuke.addOnScriptLoad(resume_jobs)


def _enabled_workflows():
    settings = prefs()
    return {i: wf for i, wf in workflows().items()
            if i == wf["id"] and not _is_fal(wf) and models.is_picked(settings, i)}


def _is_fal(wf):
    return (wf or {}).get("backend") == "fal"


def check_setup():
    """Asks the running ComfyUI what it has and lists, per gizmo, the node packs and model files missing."""
    host = prefs()["host"]
    try:
        info = client._request(host, "/object_info", timeout=60)
        stats = client._request(host, "/system_stats", timeout=10)
    except client.ComfyError as e:
        nuke.message("Check setup:\n\n{}\n\nStart ComfyUI and try again.".format(e))
        return
    try:
        aces_ok = colorspace.to_comfy(DEFAULT_COLORSPACE, client.colorspaces(host)) is not None
    except client.ComfyError:
        aces_ok = None                                    # no OCIO Read: reported as a missing pack
    tier, fp4 = models.settings(prefs())
    wfs = _enabled_workflows()
    raw = {}
    for wf_id, wf in wfs.items():
        with open(os.path.join(WORKFLOW_DIR, wf["api"]), encoding="utf-8") as f:
            raw[wf_id] = json.load(f)
    report = models.check(info, stats, raw, tier, fp4, aces_ok)
    _show_html("ComfyGizmos - Check setup", _setup_html(report, wfs, tier, fp4))


def _setup_html(report, wfs, tier, fp4):
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    ok, bad = "<b>ready</b>", "<b>missing</b>"
    lines = ["<h3>ComfyUI</h3><ul>"]
    lines.append("<li>Version {} - {}</li>".format(
        esc(report["version"] or "unknown"),
        "ok" if report["version_ok"] else "<b>too old: update to {} or newer</b>".format(models.catalog()["min_comfyui"])))
    if report["gpu"]:
        adv_tier, adv_fp4 = report["advice"]
        lines.append("<li>{} ({:.0f} GB). Model size set to <b>{}</b>{}.</li>".format(
            esc(report["gpu"]), report["vram"] / 1024 ** 3, tier,
            "" if adv_tier == tier else " - <b>{}</b> suggested for this card".format(adv_tier)))
        if fp4 and not adv_fp4:
            lines.append("<li><b>This card isn't RTX 50 series:</b> NVFP4 models will be slow or fail. "
                         "Run the installer and untick NVFP4.</li>")
    if report["aces_ok"] is False:
        lines.append("<li><b>ComfyUI's OCIO config has no ACES2065-1</b>: start ComfyUI with an ACES config "
                     "in the OCIO environment variable.</li>")
    lines.append("</ul><h3>Gizmos</h3><table cellspacing='0' cellpadding='3'>")
    for wf_id, wf in sorted(wfs.items(), key=lambda kv: kv[1]["label"]):
        r = report["workflows"][wf_id]
        lines.append("<tr><td valign='top'>{}</td><td valign='top'>{}</td><td>".format(
            esc(wf["label"]), ok if r["ready"] else bad))
        for pack in r["packs"]:
            url = models.catalog()["packs"].get(pack, {}).get("url")
            lines.append("node pack: {}<br>".format(
                "<a href='{0}'>{1}</a>".format(url, esc(pack)) if url else esc(pack)))
        for name in r["models"]:
            url, page, gated, folder = models.source(name)
            where = ("<a href='{}'>download</a>{}".format(url, " (gated: accept the licence on the "
                                                          "<a href='{}'>model page</a> first)".format(page) if gated else "")
                     if url else "no public link known - get it by hand")
            lines.append("models/{}/{} {:.1f} GB - {}<br>".format(
                esc(folder), esc(name), models.file_size(name) / 1e9, where))
        lines.append("</td></tr>")
    lines.append("</table>")
    return "".join(lines)


def _show_html(title, html):
    try:
        from PySide6 import QtWidgets                     # Nuke 16+
    except ImportError:
        from PySide2 import QtWidgets
    dlg = QtWidgets.QDialog()
    dlg.setWindowTitle(title)
    dlg.resize(820, 640)
    lay = QtWidgets.QVBoxLayout(dlg)
    text = QtWidgets.QTextBrowser()
    text.setOpenExternalLinks(True)
    text.setHtml(html)
    lay.addWidget(text)
    close = QtWidgets.QPushButton("Close")
    close.clicked.connect(dlg.accept)
    lay.addWidget(close)
    dlg.exec_() if hasattr(dlg, "exec_") else dlg.exec()


# --------------------------------------------------------------------------- building the node

def create(wf_id):
    wf = workflows()[wf_id]
    # Like any Nuke node: connect to the selected node and take its place in the pipe. createNode can't do it
    # here - the Group has no inputs yet when it is made - so remember the selection and wire up afterwards.
    upstream = None if wf.get("no_input") else _single_selected()
    up_name = upstream.fullName() if upstream is not None else None
    downstream = [(n, i) for n in (upstream.dependent(nuke.INPUTS, forceEvaluate=False) if upstream else [])
                  for i in range(n.inputs()) if n.input(i) is not None and n.input(i).fullName() == up_name]
    group = nuke.createNode("Group", inpanel=False)
    # Nuke uncollides a name by counting up its trailing digits, so 'NanoBanana3' would become 'NanoBanana4':
    # give names that end in a version number a '_1' to count instead (Comfy_NanoBanana3_1, _2, ...)
    base = ("Fal_" if _is_fal(wf) else "Comfy_") + wf["suffix"]
    group.setName(base + "_1" if base[-1].isdigit() else base)
    group["tile_color"].setValue(TILE_DEFAULT)
    try:
        _build_internals(group, wf)
        _add_knobs(group, wf)
        _ensure_usage(group, wf)                     # last: its tab must only hold the notes
    except Exception:
        if not _non_commercial():
            raise
        # Nuke NC gives Python at most 10 nodes, then None: a half-built, empty group and a 'NoneType' error
        try:
            nuke.delete(group)
        except Exception:
            pass
        raise RuntimeError("{} needs more nodes than Nuke Non-commercial lets Python create (10), so it needs a "
                           "commercial Nuke licence. Smaller gizmos such as DSINE Normals work in "
                           "Non-commercial.".format(wf["label"]))
    if upstream is not None:
        group.setInput(0, upstream)
        _place_below(group, upstream)
        for node, i in downstream:                     # what read from the selected node now reads from the gizmo
            src = node.input(i)
            if node.fullName() != group.fullName() and src is not None and src.fullName() == up_name:
                node.setInput(i, group)
    group["knobChanged"].setValue(
        "try:\n    import comfygizmos\n    comfygizmos.knob_changed(nuke.thisNode(), nuke.thisKnob())\n"
        "except ImportError:\n    pass\n")
    _fit_crop_to_plate(group)
    _fit_extend_to_plate(group)
    _crop_handles(group)
    _update_source_knobs(group)
    _update_send_knobs(group)
    _update_range_knobs(group)
    _update_plate_knobs(group)
    _update_label(group)
    _cm_default(group, wf)
    if _is_fal(wf):
        _update_fal_knobs(group, wf)
    group.showControlPanel()
    return group


def _non_commercial():
    try:
        return bool(nuke.env["nc"])
    except Exception:
        return False


def _place_below(node, upstream):
    """Put a new gizmo under the node it reads from, as Nuke places nodes made with Tab."""
    try:
        nuke.autoplace(node)                           # Nuke's own placement, now that the input is connected
        if node.ypos() > upstream.ypos():
            return
    except Exception:
        pass
    w = node.screenWidth() or 80
    node.setXYpos(int(upstream.xpos() + (upstream.screenWidth() - w) / 2),
                  int(upstream.ypos() + (upstream.screenHeight() or 18) + 30))


def _single_selected():
    """The one selected node to connect a new gizmo to, or None (nothing or several selected)."""
    try:
        sel = nuke.selectedNodes()
    except Exception:
        return None
    if len(sel) != 1 or sel[0].maxOutputs() == 0:     # e.g. a Viewer or a Write has no output to feed us
        return None
    return sel[0]


def knob_changed(group, knob):
    """Group callback: grey out the source version when a plain Read is connected; refresh the result view."""
    if knob.name() in ("inputChange", "showPanel", "cg_crop_on"):
        _restore_text_knobs(group)
        _crops_without_black_edge(group)
        _fit_crop_to_plate(group)
        _fit_extend_to_plate(group)
        _crop_handles(group)
        _update_source_knobs(group)
        _update_label(group)
        _update_send_knobs(group)
        _update_range_knobs(group)
        _update_plate_knobs(group)
        if knob.name() == "showPanel":
            _ensure_usage(group)
    elif knob.name() in ("cg_range_on", "cg_input_range"):
        _update_range_knobs(group)
    elif knob.name() in ("cg_name", "cg_version"):
        _update_label(group)
    elif knob.name() == "cg_crop_preview":
        _crop_handles(group)
    elif knob.name() == "cg_crop_box" and not _fitting_crop:
        group["cg_crop_auto"].setValue(False)          # moved by the user: stop following the plate
    elif knob.name() == "wf_extend_area" and not _fitting_crop and "cg_extend_auto" in group.knobs():
        group["cg_extend_auto"].setValue(False)        # moved by the user: stop following the plate
        _extend_aspect_check(group)
    elif knob.name() == "wf_extend_aspect" and not _fitting_crop and "cg_extend_auto" in group.knobs():
        group["cg_extend_auto"].setValue(True)         # a preset picked: snap to it (and follow the plate again)
        _fit_extend_to_plate(group)
    elif knob.name() == "cg_send":
        _update_send_knobs(group)
    elif knob.name().startswith("cg_use_"):
        _sync_ref_inputs(group)
        _update_source_knobs(group)
    elif knob.name() in ("cg_hold", "cg_output") and group["cg_result"].value():
        load_result(group)
    if knob.name() in ("showPanel", "cg_colour_management", "wf_colour_management"):
        _update_cm_knobs(group)
    if knob.name() in ("showPanel", "cg_colour_management") or knob.name().startswith("wf_"):
        wf = workflows().get(group["cg_workflow"].value()) if "cg_workflow" in group.knobs() else None
        if _is_fal(wf):
            _update_fal_knobs(group, wf)


def _build_internals(group, wf):
    group.begin()
    try:
        inp = None
        if not wf.get("no_input"):
            inp = nuke.nodes.Input(name=wf.get("input_name", "Input"))
            inp["number"].setValue(0)
        src = inp
        channels = "rgb"
        if inp is not None and wf.get("mask_input"):
            # a 'mask' arrow right after the plate: its alpha becomes the plate's alpha in the rendered source
            mask_in = nuke.nodes.Input(name=wf["mask_input"].get("name", "mask"))
            mask_in["number"].setValue(1)
            src = nuke.nodes.Copy(name="MaskToAlpha", inputs=[inp, mask_in], disable=True)
            src["from0"].setValue("rgba.alpha")
            src["to0"].setValue("rgba.alpha")
            channels = "rgba"
        if inp is None:
            pass
        elif wf.get("crop"):                               # the source can be cropped before it is rendered
            src_crop = nuke.nodes.Crop(name="SourceCrop", inputs=[src], disable=True)
            src_crop["reformat"].setValue(True)          # the cropped area becomes the whole (smaller) frame
            src_crop["crop"].setValue(False)             # no 'black outside': bbox = the box, no 1 px black edge
            _source_write("SourceWrite", src_crop, channels, png=_is_fal(wf))
        else:
            _source_write("SourceWrite", src, channels, png=_is_fal(wf))
        number = _ref_offset(wf)
        for ref in wf.get("refs", []):                   # extra arrows: references ('toggle' off = no arrow yet)
            ref_in = None
            if ref.get("toggle", True):
                number += 1
                ref_in = nuke.nodes.Input(name=ref["name"])
                ref_in["number"].setValue(number)
            _source_write("SourceWrite_" + ref["name"], ref_in)
        res = nuke.nodes.Read(name="Result")
        _set_enum(res, "localizationPolicy", "off")   # fresh renders, often re-rendered: never a stale local copy
        raw = res
        if _straight(wf):                                # straight alpha on disk -> premultiplied, as Nuke expects
            res = nuke.nodes.Premult(name="StraightPremult", inputs=[res])
        if _uncrop(wf):                                  # a crop-size result, put back into the full plate frame
            res = _uncrop_nodes(res, "Uncrop")

        if wf["output"]["kind"] == "matte":
            # matte -> rgba (alpha = red), or the input with the matte as its alpha
            matte = nuke.nodes.Copy(name="MatteToAlpha", inputs=[res, res])
            input_matte = nuke.nodes.Copy(name="InputWithMatte", inputs=[inp, res])
            for c in (matte, input_matte):
                c["from0"].setValue("rgba.red")
                c["to0"].setValue("rgba.alpha")
            choices = [inp, matte, input_matte]           # 0 = no result yet (pass through)
        elif wf["output"]["kind"] == "normals":
            # 0-1 encoded normals -> -1..1 vectors, or the file as written
            # (cropped: decoded before the uncrop, so the black outside the crop stays 0, not -1)
            decoded = _decode_normals(raw if _uncrop(wf) else res)
            decoded.setName("DecodeNormals")
            if _uncrop(wf):
                decoded = _uncrop_nodes(decoded, "UncropDecoded")
            choices = [inp, decoded, res]
        elif wf["output"]["kind"] == "text":
            choices = [inp]                               # a text reply: the plate just passes through
        else:
            choices = [inp, res]
        switch = nuke.nodes.Switch(name="OutputSwitch")
        for i, node in enumerate(choices):
            if node is not None:                         # no input: nothing to pass through before the first result
                switch.setInput(i, node)
        switch["which"].setValue(0)
        if wf.get("crop"):
            # 'reformat' on: show the plate cropped (live crop area) exactly as it would be sent
            preview = nuke.nodes.Crop(name="CropPreview", inputs=[inp])
            preview["reformat"].setValue(True)
            preview["crop"].setValue(False)              # same as SourceCrop: bbox exactly the crop area
            for i, ch in enumerate("xyrt"):
                preview["box"].setExpression("parent.cg_crop_box.{}".format(ch), i)
            show = nuke.nodes.Switch(name="CropPreviewSwitch", inputs=[switch, preview])
            show["which"].setExpression("parent.cg_crop_preview && parent.cg_crop_on")
            nuke.nodes.Output(inputs=[show])
        else:
            nuke.nodes.Output(inputs=[switch])
    finally:
        group.end()


def _uncrop(wf):
    """Crop-size results go back into the plate frame - not for upscalers ("crop": {"uncrop": false}): their result
    is bigger than the crop, so it stays as rendered (the cropped area, upscaled)."""
    return bool(wf.get("crop")) and wf["crop"].get("uncrop", True)


def _uncrop_nodes(src, prefix):
    """Reformat (to the plate size, no resize, anchored bottom-left, black outside) + Transform (to the crop's
    corner). Disabled = pass-through; set_uncrop() fills them in."""
    ref = nuke.nodes.Reformat(name=prefix + "_Reformat", inputs=[src], disable=True)
    ref["type"].setValue("to box")
    ref["box_fixed"].setValue(True)
    ref["resize"].setValue("none")
    ref["center"].setValue(False)
    ref["black_outside"].setValue(True)
    move = nuke.nodes.Transform(name=prefix + "_Move", inputs=[ref], disable=True)
    return move


def set_uncrop(ref, move, crop):
    """crop = 'x y r t W H' (Nuke pixels, y-up, of the plate) or '' for none."""
    vals = [float(v) for v in (crop or "").split()]
    on = len(vals) == 6
    ref["disable"].setValue(not on)
    move["disable"].setValue(not on)
    if on:
        x, y, _r, _t, w, h = vals
        ref["box_width"].setValue(int(w))
        ref["box_height"].setValue(int(h))
        move["translate"].setValue([x, y])


def _decode_normals(inp):
    """Expression n*2-1 on rgb: normal maps store -1..1 vectors as 0..1."""
    expr = nuke.nodes.Expression(inputs=[inp], expr0="r*2-1", expr1="g*2-1", expr2="b*2-1")
    expr["label"].setValue("normals 0-1 -> -1..1")
    return expr


def _ref_offset(wf):
    """Ref arrows start after the plate - and after the 'mask' arrow when the manifest has one."""
    return 1 if wf.get("mask_input") and not wf.get("no_input") else 0


def _mask_on(group, wf):
    """The manifest 'mask_input' arrow is connected."""
    if not wf.get("mask_input"):
        return False
    node = group.node(wf["mask_input"].get("name", "mask"))
    return node is not None and group.input(int(node["number"].value())) is not None


def _open_count(group, wf):
    """Manifest 'open_count' {knob, values}: with that knob on one of these values the number of result frames is
    only known afterwards (Nano Banana 3 layers)."""
    spec = wf.get("open_count")
    if not spec or "wf_" + spec["knob"] not in group.knobs():
        return False
    val = _knob_value(group["wf_" + spec["knob"]])
    knob = next((k for k in wf.get("knobs", []) if k["name"] == spec["knob"]), {})
    if knob.get("labels") and val in knob["labels"]:
        val = knob["values"][knob["labels"].index(val)]
    return val in spec["values"]


def _source_write(name, inp, channels="rgb", png=False):
    """Disabled EXR Write used to render an input that can't be sent as-is. png: an 8-bit PNG instead (what fal
    models take)."""
    src = nuke.nodes.Write(name=name, inputs=[inp] if inp is not None else [], file_type="png" if png else "exr",
                           disable=True)
    src["channels"].setValue(channels)
    if png:
        _set_enum(src, "datatype", "8 bit")
    else:
        src["datatype"].setValue("16 bit half")
        _set_enum(src, "compression", "Zip (1 scanline)")
    return src


def _set_enum(node, knob, value):
    try:
        node[knob].setValue(value)
    except Exception:
        pass


def _add_knobs(group, wf):
    k = group.addKnob
    k(nuke.Tab_Knob("comfy", "fal" if _is_fal(wf) else "ComfyUI"))
    t = nuke.Text_Knob("cg_title", "", "<b>{}</b><br>{}".format(wf["label"], wf.get("description", "")))
    k(t)
    wid = nuke.String_Knob("cg_workflow", "workflow", wf["id"])
    wid.setFlag(nuke.INVISIBLE)
    k(wid)
    name = nuke.String_Knob("cg_name", "Name", wf.get("default_name", ""))     # e.g. 'Chat' for a text gizmo
    if wf.get("no_input"):
        name.setTooltip("Names the output: <Name>_{0}_v###. Empty = Prompt.".format(wf["suffix"]))
    elif wf.get("no_plate"):
        name.setTooltip("Names the source and output: <Name>_{0}_v###. Required unless the input is a plain Read "
                        "(then empty = the plate's file name) or nothing is connected (then empty = "
                        "Prompt).".format(wf["suffix"]))
    else:
        name.setTooltip("Names the source and output: <Name>_{0}_v###. Required unless the input is a plain Read "
                        "(then empty = the plate's file name).".format(wf["suffix"]))
    k(name)

    if not wf.get("no_input"):
        k(nuke.Text_Knob("cg_div_in", "input"))
        sv = nuke.Int_Knob("cg_src_version", "source")
        sv.setValue(1)
        sv.setTooltip("Source version. Render in ComfyUI uses sources/<Name>_{0}/<Name>_{0}_Source_v###; it is "
                      "rendered only if it isn't on disk yet. Changed something upstream? 'Version up source'. "
                      "Greyed out for a plain Read, which is sent as it is.".format(wf["suffix"]))
        k(sv)
        sv_up = nuke.PyScript_Knob("cg_src_version_up", "Version up source",
                                   "comfygizmos.version_up_source(nuke.thisNode())")
        sv_up.setTooltip("Next source version - the input is rendered again at the next 'Render in ComfyUI'.")
        sv_up.clearFlag(nuke.STARTLINE)
        k(sv_up)
    if wf.get("crop"):
        c_on = nuke.Boolean_Knob("cg_crop_on", "crop", bool(wf["crop"].get("default", True)))
        c_on.setFlag(nuke.STARTLINE)
        if _uncrop(wf):
            c_on.setTooltip("Send only 'crop area' (more model resolution on the subject). The result is written at "
                            "crop size and put back into the full plate frame here. The area is saved with the "
                            "source version: after moving it, press 'Version up source'.")
        else:
            c_on.setTooltip("Send only 'crop area'. The result is that area upscaled - it is not put back into the "
                            "plate frame. The area is saved with the source version: after moving it, press "
                            "'Version up source'.")
        k(c_on)
        c_show = nuke.Boolean_Knob("cg_crop_preview", "reformat", False)
        c_show.clearFlag(nuke.STARTLINE)
        c_show.setTooltip("Show the plate cropped to 'crop area' and reformatted - exactly what is sent. "
                          "Untick to see the result again.")
        k(c_show)
        fmt = nuke.root().format()
        c_box = nuke.BBox_Knob("cg_crop_box", "crop area")
        c_box.setValue([0, 0, fmt.width(), fmt.height()])
        c_box.setTooltip("Starts as the whole plate and follows the plate's resolution until you change it. Drag "
                         "it in the viewer (panel open), in the plate's pixels.")
        k(c_box)
        c_auto = nuke.Boolean_Knob("cg_crop_auto", "cg_crop_auto", True)   # True until the user edits the box
        c_auto.setFlag(nuke.INVISIBLE)
        k(c_auto)
    if _has_send(wf):
        send = nuke.Enumeration_Knob("cg_send", "send", list(SEND_MODES))
        send.setFlag(nuke.STARTLINE)
        send.setTooltip("frame: one frame (as a PNG). frame range as video: the range as an H.264 MP4. "
                        "text only: just the prompt, nothing from the input.")
        k(send)
    if wf.get("no_input"):                               # no frame to pick: one image, held on every frame
        hold = nuke.Boolean_Knob("cg_hold", "hold on all frames", True)
        hold.setFlag(nuke.INVISIBLE)
        k(hold)
    elif _single(wf) or _has_send(wf):
        fr = nuke.Int_Knob("cg_frame", "frame")
        fr.setFlag(nuke.STARTLINE)
        fr.setValue(int(nuke.frame()))
        fr.setTooltip("The frame to edit. Stays put when the playhead moves; change it here or with "
                      "'Set to current frame'.")
        k(fr)
        cur = nuke.PyScript_Knob("cg_frame_set", "Set to current frame", "comfygizmos.set_frame(nuke.thisNode())")
        cur.clearFlag(nuke.STARTLINE)
        k(cur)
        if not _is_text(wf):
            hold = nuke.Boolean_Knob("cg_hold", "hold on all frames", True)
            hold.clearFlag(nuke.STARTLINE)
            hold.setTooltip("Show the edited frame on every frame (off: only on its own frame, black elsewhere).")
            k(hold)
    if not _single(wf):
        use_in = nuke.Boolean_Knob("cg_range_on", "input range", False)
        use_in.setFlag(nuke.STARTLINE)
        use_in.setTooltip("Off: send the input's whole frame range. On: send only 'first' to 'last'.")
        k(use_in)
        first = nuke.Int_Knob("cg_first", "first")
        last = nuke.Int_Knob("cg_last", "last")
        first.clearFlag(nuke.STARTLINE)
        last.clearFlag(nuke.STARTLINE)
        root = nuke.root()
        first.setValue(int(root.firstFrame()))
        last.setValue(int(root.lastFrame()))
        k(first)
        k(last)
    _add_ref_toggles(group, wf)
    if wf.get("max_frames"):
        mf = nuke.Int_Knob("cg_max_frames", "max frames")
        mf.setValue(int(wf["max_frames"]))
        mf.setTooltip("Longest range this node will send (default {}). {}".format(
            wf["max_frames"], wf.get("max_frames_input", {}).get("tooltip", "")).strip())
        k(mf)
    _add_workflow_knobs(group, wf)

    k(nuke.Text_Knob("cg_div_out", "output"))
    out_root = nuke.File_Knob("cg_out_root", "output root")
    out_root.setTooltip("Follows the script: {} is the evaluated project directory (one folder up from the "
                        ".nk when it is empty). A plain path works too.".format(PROJECT_TOKEN))
    k(out_root)
    out_root.setValue(_default_output_root(wf))
    if _has_cm_switch(wf):
        k(nuke.Text_Knob("cg_cm_label", "Color Management", " "))   # " ": an empty text would draw a divider line
        cm = _colour_management_knob(_is_fal(wf))
        cm.clearFlag(nuke.STARTLINE)
        k(cm)
    if not _is_text(wf) and not _is_fal(wf):         # fal: the PNG is read back the way it was sent
        out_cs = nuke.String_Knob("cg_out_cs", "output colorspace", _default_out_cs(wf))
        out_cs.setTooltip("Colorspace of the written EXRs and of the Read that loads them. 'raw' = untagged."
                          + ("" if wf["output"].get("convert", True) else
                             " This workflow's output is data (a matte): values are written untouched, only "
                             "labelled with this colorspace.")
                          + (" " + wf["output"]["tooltip"] if wf["output"].get("tooltip") else ""))
        if "cg_colour_management" in group.knobs():
            out_cs.clearFlag(nuke.STARTLINE)             # to the right of the ACES Roundtrip checkbox
        k(out_cs)
        hl = _output_highlights(wf)
        if hl:
            hl_knob = _make_knob(_local_default(wf, hl))
            hl_knob.clearFlag(nuke.STARTLINE)            # to the right of output colorspace
            k(hl_knob)
    ver = nuke.Int_Knob("cg_version", "version")
    ver.setValue(1)
    ver.setTooltip(("Output version: outputs/<Name>_{0}/<Name>_{0}_<colorspace>_v###. Separate from the source version."
                    if not _is_text(wf) else
                    "Version of the record kept in outputs/<Name>_{0}/: <Name>_{0}_v###.png / .mp4 (what was "
                    "sent) and .txt (the reply).").format(wf["suffix"]))
    k(ver)
    up_btn = nuke.PyScript_Knob("cg_version_up", "Version up output", "comfygizmos.version_up(nuke.thisNode())")
    up_btn.clearFlag(nuke.STARTLINE)
    k(up_btn)
    if wf["output"]["kind"] == "matte":
        mode = nuke.Enumeration_Knob("cg_output", "output", ["matte", "input + matte alpha"])
        mode.setTooltip("matte: rgba = the matte. input + matte alpha: the input with the matte as its alpha.")
        k(mode)
    elif wf["output"]["kind"] == "normals":
        mode = nuke.Enumeration_Knob("cg_output", "output", ["normals -1..1", "encoded 0..1"])
        mode.setTooltip("normals -1..1: decoded vectors (n*2-1), ready for Relight. encoded 0..1: the EXR as "
                        "written. If lighting comes out flipped, negate that channel (e.g. green).")
        k(mode)
    if not _is_fal(wf):
        host = nuke.String_Knob("cg_host", "ComfyUI", prefs()["host"])
        k(host)

    k(nuke.Text_Knob("cg_div_run", ""))
    render = nuke.PyScript_Knob("cg_render", "Render on fal" if _is_fal(wf) else "Render in ComfyUI",
                                "comfygizmos.render(nuke.thisNode())")
    if _is_fal(wf):
        render.setTooltip("Sends the frame to fal.ai - a paid call on the account whose key is in FAL_KEY.")
    render.setFlag(nuke.STARTLINE)
    k(render)
    k(nuke.PyScript_Knob("cg_cancel", "Cancel", "comfygizmos.cancel(nuke.thisNode())"))
    if not _is_text(wf):
        k(nuke.PyScript_Knob("cg_reload", "Reload result", "comfygizmos.load_result(nuke.thisNode())"))
        k(nuke.PyScript_Knob("cg_bring_in", "Bring in output", "comfygizmos.read_output(nuke.thisNode())"))
    k(nuke.Text_Knob("cg_status", "status", "not rendered"))
    if _is_text(wf):
        k(nuke.Text_Knob("cg_div_reply", "reply"))
        k(nuke.Multiline_Eval_String_Knob("cg_reply", "reply", ""))
        cp = nuke.PyScript_Knob("cg_copy_reply", "Copy reply", "comfygizmos.copy_reply(nuke.thisNode())")
        cp.setFlag(nuke.STARTLINE)
        k(cp)
        down = nuke.PyScript_Knob("cg_send_reply", "Send to prompt below",
                                  "comfygizmos.send_reply_down(nuke.thisNode())")
        down.setTooltip("Write the reply into the 'prompt' of the ComfyGizmos connected below this node "
                        "(e.g. a Nano Banana gizmo fed by this one).")
        k(down)
    if wf.get("extend_area"):
        auto = nuke.Boolean_Knob("cg_extend_auto", "cg_extend_auto", True)   # True until the user moves the box
        auto.setFlag(nuke.INVISIBLE)
        k(auto)
    for name in ("cg_prompt_id", "cg_result", "cg_result_first", "cg_result_last", "cg_result_cs",
                 "cg_result_crop", "cg_result_offset"):
        hidden = nuke.String_Knob(name, name)
        hidden.setFlag(nuke.INVISIBLE)
        k(hidden)


def _usage_text(wf):
    """Manifest 'usage' (lines of plain text) as the starting text of the 'How to use' notes."""
    return "{}\n\n{}".format(wf["label"], "\n".join("- " + t for t in wf.get("usage", [])))


def _ensure_usage(group, wf=None):
    """A 'How to use' tab with editable notes, filled from the manifest. Untouched notes follow manifest updates;
    once edited they are left alone (the hidden cg_usage_default remembers what was filled in). Nodes from the
    read-only version get the editable field instead."""
    try:
        wf = wf or workflows()[group["cg_workflow"].value()]
        if not wf.get("usage"):
            return
        text = _usage_text(wf)
        if "cg_usage" in group.knobs():                    # read-only label from the first version
            group.removeKnob(group["cg_usage"])
        names = [k.name() for k in group.allKnobs()]
        if "cg_usage_tab" in names and any(
                n.startswith(("cg_", "wf_")) and n not in ("cg_usage_notes", "cg_usage_default")
                for n in names[names.index("cg_usage_tab") + 1:]):
            # nodes made while the tab was added too early: the output knobs ended up on it - move the tab
            # (with the notes as they are) to the end
            kept = {n: group[n].getText() for n in ("cg_usage_notes", "cg_usage_default") if n in group.knobs()}
            for n in ("cg_usage_default", "cg_usage_notes", "cg_usage_tab"):
                if n in group.knobs():
                    group.removeKnob(group[n])
            group.addKnob(nuke.Tab_Knob("cg_usage_tab", "How to use"))
            notes = nuke.Multiline_Eval_String_Knob("cg_usage_notes", "", kept.get("cg_usage_notes", text))
            notes.setTooltip("How to use this gizmo - edit freely; your changes are saved with the script.")
            group.addKnob(notes)
            default = nuke.String_Knob("cg_usage_default", "cg_usage_default", kept.get("cg_usage_default", text))
            default.setFlag(nuke.INVISIBLE)
            group.addKnob(default)
        if "cg_usage_notes" not in group.knobs():
            if "cg_usage_tab" not in group.knobs():
                group.addKnob(nuke.Tab_Knob("cg_usage_tab", "How to use"))
            notes = nuke.Multiline_Eval_String_Knob("cg_usage_notes", "", text)
            notes.setTooltip("How to use this gizmo - edit freely; your changes are saved with the script.")
            group.addKnob(notes)
            default = nuke.String_Knob("cg_usage_default", "cg_usage_default", text)
            default.setFlag(nuke.INVISIBLE)
            group.addKnob(default)
        elif group["cg_usage_notes"].getText() == group["cg_usage_default"].getText() != text:
            group["cg_usage_notes"].setValue(text)        # never edited: take the new manifest text
            group["cg_usage_default"].setValue(text)
    except Exception:
        pass


def _add_ref_toggles(group, wf):
    """Manifest refs with 'toggle' (its default): a checkbox that adds / removes the ref's input arrow.
    Videos (frame-range refs) on one line, pictures on the next."""
    kind = None
    for ref in wf.get("refs", []):
        if "toggle" not in ref:
            continue
        knob = nuke.Boolean_Knob("cg_use_" + ref["name"], ref.get("label", ref["name"]), bool(ref["toggle"]))
        knob.setTooltip("Adds the '{}' input arrow to the node.".format(ref["name"]))
        if ref.get("range", False) != kind:
            knob.setFlag(nuke.STARTLINE)
            kind = ref.get("range", False)
        else:
            knob.clearFlag(nuke.STARTLINE)
        group.addKnob(knob)


def _ref_on(group, ref):
    knob = group.knobs().get("cg_use_" + ref["name"])
    return knob is None or bool(knob.value())


def _ref_index(group, ref):
    """The input number of a ref's arrow, None while it is switched off."""
    node = group.node(ref["name"])
    if node is None or node.Class() != "Input":
        return None
    return int(node["number"].value())


def _sync_ref_inputs(group):
    """Add / remove ref arrows to match the checkboxes; what is connected stays connected."""
    wf = workflows()[group["cg_workflow"].value()]
    refs = wf.get("refs", [])
    upstream = {}
    for ref in refs:
        i = _ref_index(group, ref)
        if i is not None:
            upstream[ref["name"]] = group.input(i)
    wanted = [ref for ref in refs if _ref_on(group, ref)]
    group.begin()
    try:
        for ref in refs:
            node = group.node(ref["name"])
            if ref in wanted and node is None:
                node = nuke.nodes.Input(name=ref["name"])
                write = group.node("SourceWrite_" + ref["name"])
                if write is not None:
                    write.setInput(0, node)
            elif ref not in wanted and node is not None:
                nuke.delete(node)
        first = 1 + _ref_offset(wf)
        for number, ref in enumerate(wanted, first):     # keep the arrows in manifest order after the plate
            group.node(ref["name"])["number"].setValue(number)
    finally:
        group.end()
    for number, ref in enumerate(wanted, first):
        group.setInput(number, upstream.get(ref["name"]))


def _add_workflow_knobs(group, wf):
    """The 'settings' part of the panel. One closed 'advanced' section holds, in this order: the enhancer
    buttons + refined prompt (if any), colorspace override, then the manifest's own 'advanced' knobs. With an
    enhancer it sits right under the 'refine prompt' checkbox; otherwise where the manifest puts 'advanced'
    (or at the end). Other manifest groups stay collapsible sections of their own."""
    k = group.addKnob
    hl = _output_highlights(wf)                        # that one sits in the output section
    specs = [s for s in wf.get("knobs", []) if s is not hl]
    enh = wf.get("enhancer")

    # split off the manifest's 'advanced' members (up to the next group, or the end)
    adv_members, main, in_adv = [], [], False
    for spec in specs:
        if spec["name"] == "advanced" and spec["type"] in ("group", "divider"):
            in_adv = True
            main.append({"name": "advanced", "type": "_advanced"})
            continue
        if in_adv and spec["type"] == "group":
            in_adv = False
        (adv_members if in_adv else main).append(spec)
    if enh:                                            # advanced goes right under the enhancer checkbox
        main = [m for m in main if m["type"] != "_advanced"]
        at = next((i + 1 for i, m in enumerate(main) if m["name"] == enh.get("after")), len(main))
        main.insert(at, {"name": "advanced", "type": "_advanced"})
    elif not any(m["type"] == "_advanced" for m in main):
        main.append({"name": "advanced", "type": "_advanced"})

    def add_advanced():
        k(nuke.Tab_Knob("cg_advanced", "advanced", nuke.TABBEGINCLOSEDGROUP))
        if enh:
            run = nuke.PyScript_Knob("cg_enhance", "Run enhancer only", "comfygizmos.enhance(nuke.thisNode())")
            run.setTooltip("Only the prompt enhancer runs (no image is made). Its rewrite lands in 'refined prompt'.")
            run.setFlag(nuke.STARTLINE)
            k(run)
            use = nuke.PyScript_Knob("cg_use_refined", "Use refined prompt", "comfygizmos.use_refined(nuke.thisNode())")
            use.setTooltip("Copy the refined prompt into 'prompt' and turn 'refine prompt' off.")
            k(use)
            k(nuke.Multiline_Eval_String_Knob("cg_refined", "refined prompt", ""))
            for spec in adv_members:
                if spec.get("near_refined"):
                    add_one(spec)
        if not wf.get("no_input") and not _is_fal(wf):   # the override is for what ComfyUI reads in
            k(_colorspace_override_knob())
        for spec in adv_members:
            if not (enh and spec.get("near_refined")):
                add_one(spec)
        k(nuke.Tab_Knob("cg_advanced_end", "", nuke.TABENDGROUP))

    def add_one(spec):
        k(_make_knob(_local_default(wf, spec)))
        if _is_fal(wf) and spec["name"] == "model" and wf.get("models"):
            cost = nuke.Text_Knob("cg_fal_cost", "cost", "")
            cost.setTooltip("fal's price for the picked model (checked when this gizmo was made). Every render is "
                            "billed to the account whose key is in FAL_KEY.")
            k(cost)
        if spec["name"] == "seed" and spec["type"] == "int":
            inc = nuke.Boolean_Knob("cg_seed_increment", "increment", True)
            inc.clearFlag(nuke.STARTLINE)
            inc.setTooltip("On: after each render is sent, the seed goes up by 1 (like ComfyUI's 'increment'), so "
                           "every render is a new attempt. The seed a render used is in its status line. Off: the "
                           "seed stays as typed, to reproduce a result.")
            k(inc)

    if specs:
        k(nuke.Text_Knob("cg_div_wf", "settings"))
    group_open = False
    for spec in main:
        if spec["type"] == "_advanced":
            if group_open:
                k(nuke.Tab_Knob("wf_group_end_adv", "", nuke.TABENDGROUP))
                group_open = False
            add_advanced()
        else:
            if spec["type"] == "group" and group_open:   # a new group closes the previous one
                k(nuke.Tab_Knob("wf_group_end_" + spec["name"], "", nuke.TABENDGROUP))
            group_open = group_open or spec["type"] == "group"
            add_one(spec)
        if wf.get("boxes") and spec["name"] == ("advanced" if enh else wf["boxes"].get("after")):
            _add_box_knobs(group, wf["boxes"])          # Flux: boxes follow the advanced section
    if group_open:
        k(nuke.Tab_Knob("wf_group_end", "", nuke.TABENDGROUP))


CM_LABEL = "ACES Roundtrip"


def _has_cm_switch(wf):
    """'colour management' switch: gizmos whose result is a display-referred picture. Not data (depth, normals,
    mattes), text replies or HDR makers (output 'no_colour_management': their result has to come back through
    ACES)."""
    out = wf.get("output", {})
    return (out.get("kind") == "image" and not out.get("raw") and out.get("convert", True)
            and not out.get("no_colour_management") and not wf.get("blender_only"))


def _nuke_aces():
    """(is ACES, what Nuke is on): OCIO colour management with an ACES config or working space. Nuke 14+'s
    default CG config is ACES-based (working space ACEScg), so it counts too."""
    root = nuke.root()

    def val(name):
        try:
            return str(root[name].value()) if name in root.knobs() else ""
        except Exception:
            return ""
    mode, config, working = val("colorManagement"), val("OCIO_config"), val("workingSpaceLUT")
    if mode and mode.lower() != "ocio":
        return False, "Nuke colour management (not OCIO)"
    if not (config or working):
        return False, "no OCIO config"
    aces = any("aces" in s.lower() for s in (config, working)) or "cg-config" in config.lower()
    return aces, "{} / working space {}".format(config or "OCIO", working or "?")


def _nuke_has_colorspace(name):
    """Whether Nuke's OCIO config has this colorspace (read from the working space menu)."""
    try:
        values = nuke.root()["workingSpaceLUT"].values()
    except Exception:
        return False
    return name in {v.split("\t")[0].split("/")[-1].strip() for v in values}


def _cm_default(group, wf):
    """New node: 'ACES Roundtrip' follows Nuke's setup; FalGizmos also fall back to highlights clip when
    roll off (ACES 1.x 'Output - sRGB') isn't in Nuke's config. Said in the status line."""
    if "cg_colour_management" not in group.knobs():
        return
    aces, what = _nuke_aces()
    group["cg_colour_management"].setValue(aces)
    _update_cm_knobs(group)
    text = "Nuke is {}in ACES ({}): ACES Roundtrip {}".format("" if aces else "not ", what,
                                                                   "on" if aces else "off")
    if _is_fal(wf) and aces and "wf_highlights" in group.knobs() and not _nuke_has_colorspace("Output - sRGB"):
        group["wf_highlights"].setValue("clip")
        text += "; highlights set to clip (no ACES 1.x 'Output - sRGB' for roll off)"
    _set_status(group, text)


def _output_highlights(wf):
    """The manifest's 'highlights' knob when it belongs beside 'output colorspace': ComfyUI gizmos with the ACES
    Roundtrip checkbox. Elsewhere (depth, normals, mattes, text) it only shapes the input and stays in settings;
    FalGizmos have no 'output colorspace' to put it next to. None = leave it where the manifest has it."""
    if not _has_cm_switch(wf) or _is_fal(wf):
        return None
    return next((s for s in wf.get("knobs", []) if s["name"] == "highlights"), None)


def _update_cm_knobs(group):
    """'output colorspace' and 'highlights' do nothing without the ACES round trip (plain sRGB both ways): greyed
    out then. Older nodes also get the checkbox's current name."""
    if "cg_colour_management" in group.knobs() and group["cg_colour_management"].label() != CM_LABEL:
        group["cg_colour_management"].setLabel(CM_LABEL)
    for name in ("cg_out_cs", "wf_highlights"):
        if name in group.knobs():
            group[name].setEnabled(not _cm_off(group))


def _cm_mismatch(group):
    """A warning for the status line when 'ACES Roundtrip' doesn't match Nuke's setup ('' when it does)."""
    if "cg_colour_management" not in group.knobs():
        return ""
    aces, _what = _nuke_aces()
    on = bool(group["cg_colour_management"].value())
    if on and not aces:
        return "warning: ACES Roundtrip is on but Nuke isn't in ACES"
    if aces and not on:
        return "note: ACES Roundtrip is off in an ACES script"
    return ""


def _colour_management_knob(fal_gizmo=False):
    cm = nuke.Boolean_Knob("cg_colour_management", CM_LABEL, True)
    if fal_gizmo:
        cm.setTooltip("On (default): the frame goes to fal through the ACES display transform and comes back "
                      "through its inverse ('highlights' decides roll off or clip). Off: no ACES round trip - "
                      "plain sRGB both ways (no tone curve), 'highlights' does nothing. A plain Read with 'raw' "
                      "ticked is sent and read back raw, pixels untouched. Files get 'srgb' / 'raw' in their "
                      "names.")
        return cm
    cm.setTooltip("On (default): ComfyUI converts the inputs from ACES and back (with 'highlights', where the "
                  "gizmo has it, deciding clip or roll off). Off: no ACES at all - Nuke writes the inputs as plain "
                  "sRGB (no tone curve) and reads the result back as sRGB; ComfyUI passes the pixels through "
                  "untouched; 'highlights' and 'output colorspace' do nothing. Like working without ACES. A plain "
                  "Read with 'raw' ticked is sent as it is. Sources and results get 'sRGB' in their names.")
    return cm


def _colorspace_override_knob():
    cs = nuke.String_Knob("cg_colorspace", "colorspace override")
    cs.setTooltip("Leave empty: worked out from the Read / the working space. Otherwise a ComfyUI-OCIO "
                  "colorspace name, e.g. 'ACES - ACEScg'.")
    return cs


def _single(wf):
    return wf.get("frames") == "single"


# 'send' knob (manifest "frames": "send"): label -> what goes to ComfyUI
SEND_MODES = {"frame": "frame", "frame range as video": "range", "text only": "none"}


def _has_send(wf):
    return wf.get("frames") == "send"


def _is_text(wf):
    return wf["output"]["kind"] == "text"


def _send_mode(group, wf):
    """'frame', 'range' or 'none' (text only) for this node right now."""
    if _has_send(wf):
        return SEND_MODES.get(group["cg_send"].value(), "frame")
    return "frame" if _single(wf) else "range"


def _custom_range(group):
    """True = send 'first' to 'last'; False = the input's whole range."""
    if "cg_range_on" in group.knobs():
        return bool(group["cg_range_on"].value())
    if "cg_input_range" in group.knobs():               # nodes made before 2026-10-23: the opposite checkbox
        return not group["cg_input_range"].value()
    return False


def _update_range_knobs(group):
    """first / last are only editable while they are used."""
    on = _custom_range(group)
    for name in ("cg_first", "cg_last"):
        if name in group.knobs():
            group[name].setEnabled(on)


def _update_send_knobs(group):
    """Show only the knobs the chosen 'send' mode uses."""
    if "cg_send" not in group.knobs():
        return
    mode = SEND_MODES.get(group["cg_send"].value(), "frame")
    for names, show in ((("cg_frame", "cg_frame_set"), mode == "frame"),
                        (("cg_range_on", "cg_input_range", "cg_first", "cg_last", "cg_max_frames"),
                         mode == "range"),
                        (("cg_colorspace", "cg_src_version", "cg_src_version_up"), mode != "none")):
        for name in names:
            if name in group.knobs():
                group[name].setVisible(show)


def _no_plate(group, wf):
    """True = text to image for this render: the gizmo has no input, or may run without its plate and has none."""
    return bool(wf.get("no_input") or (wf.get("no_plate") and group.input(0) is None))


def _update_plate_knobs(group):
    """'aspect ratio' only applies with no plate (a plate sets the aspect itself)."""
    if "wf_aspect_ratio" in group.knobs():
        group["wf_aspect_ratio"].setEnabled(group.input(0) is None)


def _apply_no_plate(prompt, wf, group):
    """Manifest 'no_plate' {remove, unlink, set, values, write_images}: take the plate's nodes out of the graph,
    after the knobs and refs are filled in (refs are copies of the plate's Read). 'set' copies a knob into an
    input; 'values' sets a fixed value (e.g. a switch to the text-to-image branch). Returns a status note."""
    spec = wf.get("no_plate")
    if not spec:
        return "text to image"
    values = []
    for t in spec.get("set", []):
        if "wf_" + t["knob"] not in group.knobs():
            raise _Abort("this node is older than text to image - make a new one, or connect a plate")
        value = _knob_value(group["wf_" + t["knob"]])
        prompt[t["node"]]["inputs"][t["input"]] = value
        values.append(str(value))
    for t in spec.get("values", []):
        prompt[t["node"]]["inputs"][t["input"]] = t["value"]
    for t in spec.get("unlink", []):
        prompt[t["node"]]["inputs"].pop(t["input"], None)
    for t in spec.get("relink", []):                     # e.g. the sampler's latent from an empty latent instead
        prompt[t["node"]]["inputs"][t["input"]] = list(t["from"])
    for nid in spec.get("remove", []):
        prompt.pop(nid, None)
    prompt[wf["write"]["node"]]["inputs"]["images"] = list(spec["write_images"])
    if spec.get("write_alpha"):
        prompt[wf["write"]["node"]]["inputs"]["alpha"] = list(spec["write_alpha"])
    return " ".join(["text to image"] + values)


def _default_out_cs(wf):
    out = wf["output"]
    return "raw" if out.get("raw") else out.get("colorspace", DEFAULT_COLORSPACE)


def _knob_value(knob):
    """A knob's value; text knobs as typed. Nuke's Eval string knobs run value() through TCL, so a prompt
    with [ ] or $ in it would arrive mangled ('[the wall]' -> 'the: Unknown command')."""
    if isinstance(knob, nuke.EvalString_Knob) and hasattr(knob, "getText"):   # String / Multiline knobs only
        return knob.getText()
    return knob.value()


def _local_default(wf, spec):
    """A knob default from ~/.nuke/comfygizmos_prefs.json ("knob_defaults": {workflow id: {knob: value}}) -
    for machine/account values that must not ship in the manifest (e.g. a GCP project)."""
    local = (prefs().get("knob_defaults") or {}).get(wf["id"], {})
    if spec.get("name") in local:
        spec = dict(spec, default=local[spec["name"]])
    return spec


def _make_knob(spec):
    name, label, kind = "wf_" + spec["name"], spec.get("label", spec["name"]), spec["type"]
    if kind == "divider":
        return nuke.Text_Knob("wf_" + spec["name"], label, spec.get("text", ""))
    if kind == "group":                              # collapsible (closed) section up to the next group / the end
        return nuke.Tab_Knob(name, label, nuke.TABBEGINCLOSEDGROUP)
    if kind == "multiline":
        knob = nuke.Multiline_Eval_String_Knob(name, label, str(spec.get("default", "")))
    elif kind == "int":
        knob = nuke.Int_Knob(name, label)
        knob.setValue(int(spec.get("default", 0)))
        if "min" in spec and "max" in spec:
            knob.setRange(int(spec["min"]), int(spec["max"]))
    elif kind == "float":
        knob = nuke.Double_Knob(name, label)
        knob.setRange(float(spec.get("min", 0.0)), float(spec.get("max", 1.0)))
        knob.setValue(float(spec.get("default", 0.0)))
    elif kind == "bool":
        knob = nuke.Boolean_Knob(name, label, bool(spec.get("default", False)))
        knob.setFlag(nuke.STARTLINE)
    elif kind == "bbox":                             # a box with handles in the viewer, in plate pixels
        knob = nuke.BBox_Knob(name, label)
        fmt = nuke.root().format()
        knob.setValue([0, 0, fmt.width(), fmt.height()])
    elif kind == "choice":                           # optional "labels": what the menu shows for each value
        labels = spec.get("labels") or spec["values"]
        knob = nuke.Enumeration_Knob(name, label, labels)
        knob.setValue(labels[spec["values"].index(spec.get("default", spec["values"][0]))])
    else:
        knob = nuke.String_Knob(name, label, str(spec.get("default", "")))
    if spec.get("tooltip"):
        knob.setTooltip(spec["tooltip"])
    return knob


# --------------------------------------------------------------------------- paths / plate

def _abs(path):
    path = (path or "").replace("\\", "/")
    if not path or os.path.isabs(path) or re.match(r"^[A-Za-z]:/", path) or path.startswith("//"):
        return path
    base = _project_dir() or _script_dir()
    return os.path.normpath(os.path.join(base, path)).replace("\\", "/") if base else ""


def _project_dir():
    try:
        return (nuke.root()["project_directory"].evaluate() or "").replace("\\", "/").rstrip("/")
    except Exception:
        return ""


def _script_dir():
    name = nuke.root().name()
    if not name or name == "Root":
        return ""
    return os.path.dirname(os.path.abspath(name)).replace("\\", "/")


def _default_output_root(wf=None):
    """What the knob shows: a reference to the project directory, not a fixed path. FalGizmos: Comp/Inputs/fal."""
    sub = FAL_OUTPUT_SUBPATH if _is_fal(wf) else prefs()["output_subpath"]
    return "{}/{}".format(PROJECT_TOKEN, sub.strip("/"))


def _shot_root():
    """Evaluated project directory, else one folder up from the .nk ('' if neither)."""
    return _project_dir() or (os.path.dirname(_script_dir()) if _script_dir() else "")


def _output_root(group):
    """The knob's folder, resolved. An empty knob gets the default reference back."""
    knob = group["cg_out_root"]
    text = knob.value().strip()
    if not text:
        text = _default_output_root(workflows().get(group["cg_workflow"].value()))
        knob.setValue(text)
    if PROJECT_TOKEN in text:
        # project_directory often holds an expression itself - use its evaluated value
        base = _shot_root()
        if not base:
            return ""
        text = text.replace(PROJECT_TOKEN, base)
        return _abs(text).rstrip("/") if "[" not in text else _abs(nuke.tcl("subst", text)).rstrip("/")
    return _abs(knob.evaluate().strip()).rstrip("/")


def _read_path(read):
    """A Read's file with expressions expanded but the frame token kept."""
    raw = (read["file"].value() or "").strip().replace("\\", "/")
    if "[" in raw or "$" in raw:
        try:
            expanded = (nuke.filename(read) or "").replace("\\", "/")
            if expanded and (not FRAME_TOKEN.search(raw) or FRAME_TOKEN.search(expanded)):
                raw = expanded
        except Exception:
            pass
    return _abs(raw)


def version_up(group):
    """Next OUTPUT version (the source version is separate)."""
    group["cg_version"].setValue(int(group["cg_version"].value()) + 1)
    _update_label(group)
    _set_status(group, "output version up -> v{:03d}".format(int(group["cg_version"].value())))


def version_up_source(group):
    """Next SOURCE version: the input is rendered again at the next 'Render in ComfyUI'."""
    group["cg_src_version"].setValue(int(group["cg_src_version"].value()) + 1)
    _set_status(group, "source version up -> v{:03d} (rendered at the next Render in ComfyUI)".format(
        int(group["cg_src_version"].value())))


_fitting_crop = False   # True while the crop area is set from the plate (not by the user)


NO_HANDLES = 0x8000     # DDImage Knob::NO_HANDLES - no viewer handles for this knob (not exposed as nuke.*)


def _crops_without_black_edge(group):
    """Older nodes: their internal crops had 'black outside' on (bbox 1 px bigger, a black edge in the source)."""
    for name in ("SourceCrop", "CropPreview"):
        node = group.node(name)
        if node is not None and node["crop"].value():
            node["crop"].setValue(False)


def _crop_handles(group):
    """No crop area in the viewer while crop is off. With 'reformat' on the viewer shows the cropped image, which
    starts at the crop's corner - the handles would be drawn in plate coordinates over it and look moved. Hide
    them then too; the values don't change. Crop off also greys out the crop knobs."""
    if "cg_crop_box" not in group.knobs():
        return
    on = _crop_on(group)
    for name in ("cg_crop_box", "cg_crop_preview"):
        if name in group.knobs():
            group[name].setEnabled(on)
    if not on or ("cg_crop_preview" in group.knobs() and group["cg_crop_preview"].value()):
        group["cg_crop_box"].setFlag(NO_HANDLES)
    else:
        group["cg_crop_box"].clearFlag(NO_HANDLES)


def _fit_crop_to_plate(group):
    """Crop area = the whole plate, until the user changes it."""
    global _fitting_crop
    if "cg_crop_auto" not in group.knobs() or not group["cg_crop_auto"].value() or group.input(0) is None:
        return
    fmt = group.input(0).format()
    _fitting_crop = True
    try:
        group["cg_crop_box"].setValue([fmt.x(), fmt.y(), fmt.r(), fmt.t()])
    finally:
        _fitting_crop = False


def _extend_ratio(group):
    """The picked 'aspect' preset as width / height of the picture as seen (pixel aspect counted), or None."""
    if "wf_extend_aspect" not in group.knobs():
        return None
    value = _knob_value(group["wf_extend_aspect"])
    if ":" not in value:
        return None
    w, h = value.split(":")
    return float(w) / float(h)


def _extend_box(fmt, ratio):
    """The smallest box of that shape holding the whole plate, centred on it (plate pixels)."""
    w, h = fmt.r() - fmt.x(), fmt.t() - fmt.y()
    if not ratio:
        return [fmt.x(), fmt.y(), fmt.r(), fmt.t()]
    ratio /= fmt.pixelAspect() or 1.0               # anamorphic: the shape on screen, not in squeezed pixels
    if w / float(h) < ratio:
        dw, dh = int(math.ceil(h * ratio - 1e-6)) - w, 0
    else:
        dw, dh = 0, int(math.ceil(w / ratio - 1e-6)) - h
    left, bottom = dw // 2, dh // 2
    return [fmt.x() - left, fmt.y() - bottom, fmt.r() + dw - left, fmt.t() + dh - bottom]


def _fit_extend_to_plate(group):
    """Extend area = the plate, or the 'aspect' preset's box around it, until the user drags it."""
    global _fitting_crop
    if "cg_extend_auto" not in group.knobs() or not group["cg_extend_auto"].value() or group.input(0) is None:
        return
    _fitting_crop = True
    try:
        group["wf_extend_area"].setValue(_extend_box(group.input(0).format(), _extend_ratio(group)))
    finally:
        _fitting_crop = False


def _extend_aspect_check(group):
    """Dragged out of the preset's shape (moving it keeps the shape): the menu goes back to 'custom'."""
    global _fitting_crop
    ratio = _extend_ratio(group)
    if not ratio or group.input(0) is None:
        return
    x, y, r, t = group["wf_extend_area"].value()
    if t - y <= 0 or abs((r - x) * (group.input(0).format().pixelAspect() or 1.0) / (t - y) - ratio) > 0.01 * ratio:
        _fitting_crop = True
        try:
            group["wf_extend_aspect"].setValue("custom")
        finally:
            _fitting_crop = False


def _extend_amounts(group):
    """(left, right, top, bottom) pixels to add: how far the extend area reaches outside the plate. A side pulled
    inside the plate adds nothing. Nodes made before the box keep their four number knobs."""
    if "wf_extend_area" in group.knobs():
        x, y, r, t = group["wf_extend_area"].value()
        plate = group.input(0)
        fmt = plate.format() if plate is not None else nuke.root().format()
        return (max(0, int(round(fmt.x() - x))), max(0, int(round(r - fmt.r()))),
                max(0, int(round(t - fmt.t()))), max(0, int(round(fmt.y() - y))))
    return tuple(int(group["wf_extend_" + side].value()) if "wf_extend_" + side in group.knobs() else 0
                 for side in ("left", "right", "top", "bottom"))


def _apply_extend(prompt, wf, group):
    """Manifest 'extend_area' {node, prefix}: pad the plate by the box (inputs <prefix>left/right/top/bottom).
    Returns (status note, 'left bottom' offset)."""
    spec = wf.get("extend_area")
    if not spec:
        return "", ""
    left, right, top, bottom = _extend_amounts(group)
    if not (left or right or top or bottom):
        raise _Abort("nothing to extend - pick an 'aspect', or with the panel open drag the 'extend area' box "
                     "outside the plate in the viewer")
    pre = spec.get("prefix", "")
    prompt[spec["node"]]["inputs"].update({pre + "left": left, pre + "right": right, pre + "top": top,
                                           pre + "bottom": bottom})
    return "extend L{} R{} T{} B{}".format(left, right, top, bottom), "{} {}".format(left, bottom)


def _crop_on(group):
    return "cg_crop_on" in group.knobs() and bool(group["cg_crop_on"].value())


# 'colour management' off: Nuke turns the inputs into sRGB-encoded pixels and reads the result back as sRGB;
# ComfyUI's OCIO nodes pass the pixels through raw. No ACES output transform anywhere, so no highlight roll-off.
CM_OFF_TAG = "sRGB"


def _cm_off(group):
    """The 'colour management' checkbox (advanced) is off."""
    return any(name in group.knobs() and not group[name].value()
               for name in ("cg_colour_management", "wf_colour_management"))   # wf_: first test nodes


def _srgb_names():
    """sRGB (texture, no tone curve) in any config: ACES 1.2 / 1.3 / 2.0 spellings, then nuke-default's 'sRGB'."""
    return colorspace.equivalents("Utility - sRGB - Texture") + ["sRGB"]


def _update_source_knobs(group):
    """Source version only matters when an input has to be rendered - grey it out when every connected
    input (plate and refs) is a plain Read."""
    if _is_fal(workflows().get(group["cg_workflow"].value())):
        for name in ("cg_src_version", "cg_src_version_up"):
            if name in group.knobs():
                group[name].setEnabled(True)               # fal: the input is always rendered to a PNG
        return
    cm_off = _cm_off(group)
    needs_render = any(group.input(i) is not None and (_direct_read(group, i) is None or
                                                       (cm_off and not _direct_read(group, i)["raw"].value()) or
                                                       not _bbox_is_format(_direct_read(group, i)))
                       for i in range(group.inputs())) or _crop_on(group)
    for name in ("cg_src_version", "cg_src_version_up"):
        if name in group.knobs():
            group[name].setEnabled(needs_render)


def _update_label(group):
    """Label = the output's name and version as plain text, e.g. 'WallFix' / 'v003'. A plain Read with no
    Name shows the plate's file name - the same name the output gets."""
    if "cg_name" not in group.knobs():
        return
    name = _clean_name(_knob_value(group["cg_name"]))
    if not name:
        read = _direct_read(group)
        name = plate_name(_read_path(read)) if read is not None else ""
    state = group["cg_state"].value() if "cg_state" in group.knobs() else ""
    label = "{}\nv{:03d}".format(name, int(group["cg_version"].value())).lstrip("\n")
    group["label"].setValue(label + ("\n" + state if state else ""))


def _set_state(group, state):
    """Short render state on the node's label: queued / rendering / done / failed / cancelled / no contact /
    refining / refined. It stays until the next render."""
    try:
        if "cg_state" not in group.knobs():
            knob = nuke.String_Knob("cg_state", "cg_state", "")
            knob.setFlag(nuke.INVISIBLE)
            group.addKnob(knob)
        if group["cg_state"].value() != state:
            group["cg_state"].setValue(state)
            _update_label(group)
            group["tile_color"].setValue(STATE_TILE.get(state, TILE_DEFAULT))
    except Exception:
        pass


def _clean_name(text):
    """User Name -> safe for folders/files ('Wall Fix!' -> 'Wall_Fix')."""
    return re.sub(r"[^\w.-]+", "_", (text or "").strip()).strip("_")


def plate_name(path):
    """'.../SH0400_plate_v002.%04d.exr' -> 'SH0400_plate_v002' (movies keep their whole name)."""
    name = os.path.basename(path.replace("\\", "/"))
    name = re.sub(r"\.[^.]+$", "", name)
    return re.sub(r"[._-]?(%0?\d*d|#+|@+)$", "", name)


def _bbox_is_format(node):
    """The node's bounding box is exactly its format. An EXR whose data window is smaller (a 4K picture placed
    on an 8K canvas) or bigger (overscan) is not: ComfyUI's OCIO Read loads only the data window."""
    try:
        b, f = node.bbox(), node.format()
        x, y, w, h = (b.x(), b.y(), b.w(), b.h()) if hasattr(b, "x") else tuple(b)
        return (int(x), int(y), int(w), int(h)) == (0, 0, f.width(), f.height())
    except Exception:
        return True


def _full_frame(group, write):
    """Put a chain in front of a source Write so the file's data window is exactly the input's format: black
    where the picture has no pixels, overscan cut off. Added at render time, so older nodes get it too.
    (Multiply 0 -> Crop to format = zeros over the whole format; Merge plus with bbox B = the input inside its
    own bbox, black outside it.)"""
    up = write.input(0)
    if up is None or up.name() == write.name() + "_FullFrame":
        return
    group.begin()
    try:
        zero = nuke.nodes.Multiply(name=write.name() + "_Zero", inputs=[up])
        zero["channels"].setValue("all")
        zero["value"].setValue(0)
        grow = nuke.nodes.Crop(name=write.name() + "_Grow", inputs=[zero])
        grow["reformat"].setValue(False)
        grow["crop"].setValue(False)
        for i, expr in enumerate(("0", "0", "input.width", "input.height")):
            grow["box"].setExpression(expr, i)
        merge = nuke.nodes.Merge2(name=write.name() + "_FullFrame", inputs=[grow, up])   # input 0 = B, 1 = A
        merge["operation"].setValue("plus")
        merge["bbox"].setValue("B")
        x, y = write.xpos(), write.ypos()
        for n, dy in ((zero, -150), (grow, -100), (merge, -50)):
            n.setXYpos(x + (110 if n is not merge else 0), y + dy)
        write.setInput(0, merge)
    finally:
        group.end()


def _direct_read(group, index=0):
    """The connected Read when it can be sent as-is: file numbers = Nuke frame numbers."""
    up = group.input(index)
    if up is None or up.Class() != "Read" or up["disable"].value():
        return None
    if (up["frame"].value() or "").strip() not in ("", "0"):
        return None                                  # frame offset / expression -> numbers differ
    return up


# --------------------------------------------------------------------------- render

def _clear_unsent(group, state=""):
    """Nothing was sent: take the 'rendering' off the node that writing its source frames put there, or it would
    look busy for ever (and still after reopening the script). A job that is really running is left alone."""
    if group.fullName() not in _jobs and "cg_state" in group.knobs() and group["cg_state"].value() == "rendering":
        _set_state(group, state)


def render(group, wait=False):
    """Send the input to ComfyUI (FalGizmos: to fal.ai). wait=True blocks until done (scripts / tests)."""
    if _is_fal(workflows().get(group["cg_workflow"].value())):
        return _render_fal(group, wait)
    try:
        job = _prepare(group)
    except _Abort as e:
        _clear_unsent(group)
        if str(e):
            _set_status(group, "not sent: " + str(e))
            if nuke.GUI:
                nuke.message("{}:\n\n{}".format(group.name(), e))
        return None
    except client.ComfyError as e:
        _set_status(group, "ComfyUI error")
        _clear_unsent(group, "failed")
        if nuke.GUI:
            nuke.message("{} - ComfyUI error:\n\n{}".format(group.name(), e))
        raise
    except Exception:                                      # e.g. the source render was cancelled in Nuke
        _set_status(group, "not sent")
        _clear_unsent(group, "failed")
        raise
    if wait:
        _poll(job, in_main=True)
        return job
    threading.Thread(target=_poll, args=(job,), daemon=True).start()
    return job


class _Abort(Exception):
    pass


def _prepare(group, mode="render"):
    """mode 'render': the full job. mode 'enhance': only the prompt enhancer (nothing is written)."""
    wf = workflows()[group["cg_workflow"].value()]
    host = group["cg_host"].value().strip() or client.DEFAULT_HOST
    if group.fullName() in _jobs:
        raise _Abort("a render is already running - Cancel it first")
    send = _send_mode(group, wf)                          # frame / range / none (text only)
    single = send != "range"
    no_plate = _no_plate(group, wf)
    if group.input(0) is None and send != "none" and not no_plate:
        raise _Abort("nothing connected to the input")
    if not client.is_up(host):
        raise _Abort("ComfyUI is not running at " + host)

    # frame range
    if wf.get("no_input"):
        first = last = 1                                  # one image, always numbered 0001
    elif send == "none":
        first = last = int(nuke.frame())                  # nothing is read - only used in names / logs
    elif single:
        first = last = int(group["cg_frame"].value())       # fixed - never follows the playhead
    elif _custom_range(group):
        first, last = int(group["cg_first"].value()), int(group["cg_last"].value())
    else:
        first, last = int(group.input(0).firstFrame()), int(group.input(0).lastFrame())
    count = last - first + 1
    if count < 1:
        raise _Abort("empty frame range {}-{}".format(first, last))
    _check_ref_prompt_tag(group, wf)
    max_frames = 0 if single else _max_frames(group, wf)
    if max_frames and count > max_frames:
        raise _Abort("{} frames ({}-{}) - 'max frames' is {}. Raise it, split the shot or set a "
                     "shorter range.".format(count, first, last, max_frames))

    # naming: <Name>_<gizmo>; a plain Read with no Name uses the plate's file name
    gizmo_name = wf["suffix"]
    typed = _clean_name(_knob_value(group["cg_name"])) if "cg_name" in group.knobs() else ""
    read = _direct_read(group)
    crop_on = _crop_on(group) and not no_plate
    mask_on = _mask_on(group, wf) and not no_plate
    if group.node("MaskToAlpha") is not None:
        group.node("MaskToAlpha")["disable"].setValue(not mask_on)
    cm_off = _cm_off(group)
    if read is not None and cm_off and not read["raw"].value():
        read_cm = read                                     # colour management off: Nuke makes the sRGB source
    else:
        read_cm = None
    if read is not None and not _bbox_is_format(read):
        read_cm = read                                     # data window != format: render it full frame
    if read is not None and (crop_on or mask_on or read_cm is not None):   # crop / mask / CM off: rendered first
        base = typed or plate_name(_read_path(read))
        read, src_path, nuke_cs, raw = None, None, None, False
    elif read is not None:
        src_path = _read_path(read)
        if not src_path:
            raise _Abort("the Read's path could not be made absolute - save the script first")
        raw = bool(read["raw"].value())
        nuke_cs = "" if raw else read["colorspace"].value()
        base = typed or plate_name(src_path)
    elif not (crop_on or mask_on):
        if not typed and send != "none" and not no_plate:
            raise _Abort("fill in 'Name' at the top - it is needed when the input is not a plain Read")
        src_path, nuke_cs, raw, base = None, None, False, typed or "Prompt"
    else:
        if not typed:
            raise _Abort("fill in 'Name' at the top - it is needed when the input is not a plain Read")
        src_path, nuke_cs, raw, base = None, None, False, typed
    stem = "{}_{}".format(base, gizmo_name)

    out_root = _output_root(group)
    if not out_root:
        raise _Abort("no output root: set the project directory, save the script, or type a path in "
                     "'output root'")
    version = int(group["cg_version"].value())
    out_dir = "{}/outputs/{}".format(out_root, stem)
    out_name = "{}_v{:03d}".format(stem, version)

    src_version = int(group["cg_src_version"].value()) if "cg_src_version" in group.knobs() else 1
    src_dir = "{}/sources/{}".format(out_root, stem)
    notes = []                                            # what happened to the inputs, for the status line
    if _cm_mismatch(group):
        notes.append(_cm_mismatch(group))
    crop = ""
    if read is None and send != "none" and not no_plate:
        src_path = "{}/{}_Source_{}v{:03d}.%04d.exr".format(src_dir, stem, CM_OFF_TAG + "_" if cm_off else "",
                                                            src_version)
        if "SourceCrop" in [n.name() for n in group.nodes()]:
            crop = _prepare_source_crop(group, src_path, first, crop_on)
        nuke_cs, rendered = _ensure_source(group, "SourceWrite", src_path, first, last, cm_off)
        if cm_off:
            raw = True                                     # already sRGB: ComfyUI reads it as is
        if crop:
            _save_source_crop(src_path, crop)
        notes.append("source v{:03d} {}{}".format(src_version, rendered or "reused",
                                                  " (crop {})".format(_crop_text(crop)) if crop else ""))
        nuke.tprint("[ComfyGizmos] {}: {}".format(group.name(), notes[-1]))

    # colorspace -> ComfyUI name
    available = client.colorspaces(host) if send != "none" else []
    comfy_cs = group["cg_colorspace"].value().strip() if "cg_colorspace" in group.knobs() else ""
    if send != "none" and not raw and not comfy_cs and not no_plate:
        if colorspace.is_default(nuke_cs):
            nuke_cs = DEFAULT_COLORSPACE
        comfy_cs = colorspace.to_comfy(nuke_cs, available)
        if not comfy_cs:
            raise _Abort("colorspace '{}' has no match in ComfyUI's OCIO config - set 'colorspace "
                         "override'".format(nuke_cs))

    refs = _prepare_refs(group, wf, available, src_dir, stem, src_version, first, notes, count, cm_off)

    # output colorspace
    out_cs = group["cg_out_cs"].value().strip() if "cg_out_cs" in group.knobs() else ""
    out_cs = out_cs or _default_out_cs(wf)
    out_raw = out_cs.lower() == "raw" or cm_off
    if not out_raw:
        mapped = colorspace.to_comfy(out_cs, available)
        if not mapped:
            raise _Abort("output colorspace '{}' has no match in ComfyUI's OCIO config".format(out_cs))
        out_cs = mapped

    prompt = _fill_graph(wf, group, src_path, raw, comfy_cs, first, last, out_dir, out_name, out_cs, out_raw,
                         single)
    models.localize_paths(prompt, client.server_is_windows(host))
    notes += _add_refs(prompt, wf, refs)
    view_note = _apply_output_views(prompt, available, host)
    if view_note:
        notes.append(view_note)
    _ocio_inputs(prompt, available)
    extend_note, extend_offset = _apply_extend(prompt, wf, group)
    if extend_note:
        notes.append(extend_note)
    if wf.get("mask_input") and not mask_on:              # no mask connected: inputs that only take the mask
        for t in wf["mask_input"].get("unlink_when_off", []):
            if t["node"] in prompt:
                prompt[t["node"]]["inputs"].pop(t["input"], None)
    if no_plate:
        notes.append(_apply_no_plate(prompt, wf, group))
    grid_note = _apply_frame_grid(prompt, wf, count)
    if grid_note:
        notes.append(grid_note)
    _apply_boxes(prompt, wf, group)
    size_note = _apply_size(prompt, wf, group) or _apply_aspect(prompt, wf, group)
    if size_note:
        notes.append(size_note)

    # a generated clip (one frame in, many out): the output range starts at the frame and runs N frames
    out_first, out_last = first, last
    gen = wf.get("generated_frames")
    if gen:
        n = _generated_count(group, gen)
        out_first, out_last = first, first + n - 1
        clip_fps = float(gen.get("model_fps", 24))
        if gen.get("script_fps"):                         # the clip runs at the script's fps
            clip_fps = float(nuke.root()["fps"].value())
            for t in gen["script_fps"]:
                prompt[t["node"]]["inputs"][t["input"]] = clip_fps
        for t in gen.get("seconds", []):                  # the clip length in seconds (at that fps)
            prompt[t["node"]]["inputs"][t["input"]] = round(n / clip_fps, 2)
        prompt[wf["write"]["node"]]["inputs"].update(
            {"first_frame": out_first, "last_frame": out_last, "start_number": out_first, "source_start": out_first})
    # a result whose frame count is only known afterwards (Nano Banana 3 layers: one frame per layer)
    open_last = _open_count(group, wf)
    if open_last:
        prompt[wf["write"]["node"]]["inputs"]["last_frame"] = 0          # 0 = write every image that comes back

    # file name: <Name>_<Gizmo>_<colorspace>_v###, version last. OCIO Write would put its colorspace tag after
    # the version, so ask it for the tag alone (its own rules) and send the full name with the tag switched off
    wr = prompt.get(wf["write"]["node"], {}).get("inputs", {})
    if not _is_text(wf) and wr.get("colorspace_in_name"):
        probe = os.path.basename(client.write_first_path(host, dict(wr, filename="cg"))).split(".")[0]
        tag = probe[len("cg_"):] if probe.startswith("cg_") else ""
        wr["filename"] = "{}_{}_v{:03d}".format(stem, tag, version) if tag else out_name
        wr["colorspace_in_name"] = False
    if cm_off and not _is_text(wf) and wr:
        wr["filename"] = "{}_{}_v{:03d}".format(stem, CM_OFF_TAG, version)   # raw pixels = sRGB-encoded
        wr["colorspace_in_name"] = False

    if _is_text(wf):                                    # a text reply: no images come back
        _apply_media(prompt, wf, send, count)
        prompt_id = client.submit(host, prompt)
        _after_submit_seed(group, notes)
        job = {"group": group.fullName(), "host": host, "prompt_id": prompt_id, "kind": "text",
               "text_node": wf["output"]["text_node"], "reply_path": "{}/{}.txt".format(out_dir, out_name),
               "started": time.time(), "notes": "; ".join(notes)}
        _jobs[group.fullName()] = job
        _save_job(group, job)
        group["cg_prompt_id"].setValue(prompt_id)
        what = {"none": "text only", "frame": "frame {}".format(first),
                "range": "frames {}-{} as video".format(first, last)}[send]
        _set_status(group, "queued - {}{}".format(what, " - " + "; ".join(notes) if notes else ""))
        _set_state(group, "queued")
        return job

    enh = wf.get("enhancer")
    if mode == "enhance":
        del prompt[wf["write"]["node"]]                     # only the enhancer's output node is left to run
        for f in enh["force"]:
            prompt[f["node"]]["inputs"][f["input"]] = f["value"]
        prompt_id = client.submit(host, prompt)
        job = {"group": group.fullName(), "host": host, "prompt_id": prompt_id, "kind": "enhance",
               "enhancer_node": enh["output_node"], "started": time.time()}
        _jobs[group.fullName()] = job
        _save_job(group, job)
        group["cg_prompt_id"].setValue(prompt_id)
        _set_status(group, "prompt enhancer queued")
        _set_state(group, "refining")
        return job

    # output naming = whatever OCIO Write will produce (<stem>_<tag>.####.exr)
    first_file = client.write_first_path(host, prompt[wf["write"]["node"]]["inputs"])
    result = _seq_pattern(first_file)
    if os.name == "nt" and len(os.path.abspath(first_file)) > MAX_PATH:
        # ComfyUI writes it, but Nuke (and its Python) can't open a path this long: it would look missing
        raise _Abort("the output path is {} characters, over Windows' {} - use a shorter Name or a shorter "
                     "project folder: {}".format(len(os.path.abspath(first_file)), MAX_PATH, first_file))
    existing = os.path.isfile(first_file)
    if existing and nuke.GUI and not nuke.ask(
            "The OUTPUT of this version already exists:\n{}\n\nOverwrite it?\n\n"
            "(No = nothing is sent. To keep it and render a new one, press 'Version up output' first.)".format(first_file)):
        raise _Abort("")

    refining = enh and "wf_" + enh["after"] in group.knobs() and group["wf_" + enh["after"]].value()
    newest = client.newest_output(result, out_first, out_last)   # to tell this job's files from an earlier render's
    watcher = client.NodeWatcher(host)                           # which step it is at, for the status line
    try:
        prompt_id = client.submit(host, prompt, client_id=watcher.client_id)
    except Exception:
        watcher.stop()
        raise
    watcher.prompt_id = prompt_id
    _after_submit_seed(group, notes)
    job = {"group": group.fullName(), "host": host, "prompt_id": prompt_id, "result": result,
           "first": out_first, "last": out_last,
           "colorspace": "sRGB (colour management off)" if cm_off else "raw" if out_raw else out_cs,
           "started": time.time(), "notes": "; ".join(notes), "crop": crop, "offset": extend_offset}
    if open_last:
        job["open_last"] = wf["write"]["node"]
    if refining:
        job["enhancer_node"] = enh["output_node"]           # show what the enhancer made of the prompt
    job.update({"watcher": watcher, "client_id": watcher.client_id, "write_node": wf["write"]["node"],
                "newest_before": newest, "refine_nodes": enh.get("nodes", []) if refining else [],
                "stages": {nid: client.stage_label(n) for nid, n in prompt.items()}})
    _jobs[group.fullName()] = job
    _save_job(group, job)
    group["cg_prompt_id"].setValue(prompt_id)
    what = "frame {}".format(first) if single else "{} frames".format(count)
    if gen:
        what = "{} frames from frame {}".format(out_last - out_first + 1, first)
    _set_state(group, "queued")
    _set_status(group, "queued - {}, {}{}".format(what, os.path.basename(result),
                                                  " - " + "; ".join(notes) if notes else ""))
    return job


def _restore_text_knobs(group):
    """Nodes made while the tall text editors existed (2026-10-21): drop the editor knob and show the text knob
    again - the text itself was always kept in the real knob."""
    for knob in list(group.allKnobs()):
        name = knob.name()
        if name.endswith("_ui") and knob.Class() == "PyCustom_Knob" and name[:-3] in group.knobs():
            group.removeKnob(knob)
            group[name[:-3]].clearFlag(nuke.INVISIBLE)


def _set_text(node, knob_name, text):
    """Set a text knob."""
    node[knob_name].setValue(text)


def _add_box_knobs(group, spec):
    """Area boxes (Flux 3 layout): per box an on switch, a description and a rectangle you drag in the viewer.
    Box N is <obj_N> in the prompt."""
    k = group.addKnob
    k(nuke.Tab_Knob("cg_boxes_group", "boxes", nuke.TABBEGINCLOSEDGROUP))
    root = nuke.root().format()
    w, h = root.width(), root.height()
    # box 1 top-left, 2 top-right, 3 bottom-left, 4 bottom-right (Nuke is y-up); more boxes reuse the corners
    corners = [(0.05, 0.55, 0.45, 0.95), (0.55, 0.55, 0.95, 0.95), (0.05, 0.05, 0.45, 0.45), (0.55, 0.05, 0.95, 0.45)]
    for i in range(1, int(spec.get("count", 4)) + 1):
        on = nuke.Boolean_Knob("cg_box{}_on".format(i), "box {}".format(i), False)
        on.setFlag(nuke.STARTLINE)
        on.setTooltip("Use this box. It is <obj_{}> in the prompt.".format(i))
        k(on)
        desc = nuke.String_Knob("cg_box{}_desc".format(i), "", "")
        desc.clearFlag(nuke.STARTLINE)
        desc.setTooltip("What is in the box, e.g. 'dress' or 'left window'.")
        k(desc)
        box = nuke.BBox_Knob("cg_box{}".format(i), "area")
        cx, cy, cr, ct = corners[(i - 1) % len(corners)]
        box.setValue([w * cx, h * cy, w * cr, h * ct])
        box.setTooltip("Drag it in the viewer (panel open), in the plate's pixels.")
        k(box)
    k(nuke.Tab_Knob("cg_boxes_group_end", "", nuke.TABENDGROUP))


def _apply_boxes(prompt, wf, group):
    """The ticked boxes -> Create Bounding Boxes in plate pixels (y down, canvas a multiple of 16)."""
    spec = wf.get("boxes")
    if not spec:
        return
    plate = group.input(0)
    pw, ph = (plate.width(), plate.height()) if plate is not None else (nuke.root().width(), nuke.root().height())
    cw, ch = max(64, int(round(pw / 16.0)) * 16), max(64, int(round(ph / 16.0)) * 16)
    sx, sy = cw / float(pw), ch / float(ph)
    boxes = []
    for i in range(1, int(spec.get("count", 4)) + 1):
        if "cg_box{}_on".format(i) not in group.knobs() or not group["cg_box{}_on".format(i)].value():
            continue
        x, y, r, t = group["cg_box{}".format(i)].value()
        x, r = sorted((min(max(x, 0), pw), min(max(r, 0), pw)))
        y, t = sorted((min(max(y, 0), ph), min(max(t, 0), ph)))
        if r - x < 1 or t - y < 1:
            continue
        boxes.append({"x": int(round(x * sx)), "y": int(round((ph - t) * sy)),          # Nuke is y-up
                      "width": int(round((r - x) * sx)), "height": int(round((t - y) * sy)),
                      "metadata": {"type": "obj", "text": "", "palette": [],
                                   "desc": _knob_value(group["cg_box{}_desc".format(i)]).strip()}})
    node = prompt[spec["node"]]["inputs"]
    node.update({"width": cw, "height": ch, "editor_state": {"__value__": boxes},
                 "last_incoming": {"__value__": []}})


def _apply_size(prompt, wf, group):
    """Manifest 'size': width/height for the model from the plate's aspect and a megapixels knob, rounded to a
    multiple (H3 works at its own size, not the plate's). Returns a status note."""
    spec = wf.get("size")
    if not spec:
        return ""
    plate = group.input(0)
    pw, ph = (plate.width(), plate.height()) if plate is not None else (nuke.root().width(), nuke.root().height())
    m = int(spec.get("multiple", 32))
    scale = int(spec.get("output_scale", 1))         # the model upscales by this after these sizes (LTX: stage 2 = x2)
    if spec.get("long_edge_knob"):                   # the knob is the long edge of the final output
        edge = float(group["wf_" + spec["long_edge_knob"]].value()) / scale
        w = max(m, int(round(edge * min(1.0, pw / float(ph)) / m)) * m)
        h = max(m, int(round(edge * min(1.0, ph / float(pw)) / m)) * m)
    else:
        mp = float(group["wf_" + spec.get("megapixels_knob", "megapixels")].value())
        area = mp * 1000000.0
        w = max(m, int(round((area * pw / float(ph)) ** 0.5 / m)) * m)
        h = max(m, int(round((area * ph / float(pw)) ** 0.5 / m)) * m)
    sizes = (("width", w), ("height", h), ("plate_width", int(pw)), ("plate_height", int(ph)),   # plate_*: back
             ("aspect_text", "{}x{}".format(w, h)))     # to plate size at the end; aspect_text: e.g. a rewriter's
    for key, value in sizes:
        for t in spec.get(key, []):
            if t["node"] in prompt:                     # text to image may have taken the plate's nodes out
                prompt[t["node"]]["inputs"][t["input"]] = value
    return "{}x{}".format(w * scale, h * scale)


def _apply_frame_grid(prompt, wf, count):
    """Manifest 'frame_grid' {step, offset, min, length: [targets], trim: [targets]}: the model only takes some
    frame counts (H3: 17k+5). The length targets get the sent count rounded UP to the grid; the trim targets get
    the real count, so the extra generated frames are dropped. Returns a status note."""
    spec = wf.get("frame_grid")
    if not spec:
        return ""
    step, offset = int(spec.get("step", 1)), int(spec.get("offset", 0))
    n = max(int(spec.get("min", 1)), count)
    if step > 1:
        n += (offset - n % step) % step
    for t in spec.get("length", []):
        prompt[t["node"]]["inputs"][t["input"]] = n
    for t in spec.get("trim", []):
        prompt[t["node"]]["inputs"][t["input"]] = count
    if spec.get("pad_read") and n != count:              # the source itself must have a grid length too:
        rd = prompt[wf["read"]["node"]]["inputs"]       # read past its end - OCIO Read holds the last frame
        rd["end_frame"] = int(rd["start_frame"]) + n - 1
        rd["edge_mode"] = "hold"
    return "model length {}".format(n) if n != count else ""


def _check_ref_prompt_tag(group, wf):
    """Manifest 'ref_prompt_tag' {ref, knob, tag}: when that ref is connected the prompt must name its tag (e.g.
    <Picture 1>), and must not when it isn't - the model reads the tag as a picture that has to exist."""
    spec = wf.get("ref_prompt_tag")
    if not spec:
        return
    ref = next((x for x in wf.get("refs", []) if x["name"] == spec["ref"]), None)
    i = _ref_index(group, ref) if ref else None
    connected = i is not None and group.input(i) is not None
    text = _knob_value(group["wf_" + spec["knob"]])
    if connected and spec["tag"] not in text:
        raise _Abort("'{}' is connected - name it in the prompt as {} and say what it is, e.g. 'vfx_edit: ... "
                     "matching the edited first frame {}'".format(spec["ref"], spec["tag"], spec["tag"]))
    if not connected and spec["tag"] in text:
        raise _Abort("the prompt mentions {} but nothing is connected to '{}' - remove it".format(
            spec["tag"], spec["ref"]))


def _apply_aspect(prompt, wf, group):
    """Manifest 'aspect' {node, input, landscape, portrait}: a model with only a wide / a tall format (Veo) gets
    the one matching the plate's orientation. Returns a status note."""
    spec = wf.get("aspect")
    if not spec:
        return ""
    plate = group.input(0)
    pw, ph = (plate.width(), plate.height()) if plate is not None else (nuke.root().width(), nuke.root().height())
    value = spec["landscape"] if pw >= ph else spec["portrait"]
    prompt[spec["node"]]["inputs"][spec["input"]] = value
    return value


def _generated_count(group, gen):
    """Manifest 'generated_frames' {knob, fps, min, step, offset}: frames for 'knob' seconds, snapped the way the
    model wants (H3: at least 5, then up to a 17n+5 length). Without 'fps' the knob is the frame count itself
    (a menu like "124 (5.2 s)")."""
    raw = group["wf_" + gen["knob"]].value()
    if "fps" not in gen:
        n = int(str(raw).split()[0])
        down = int(gen.get("round_down_step", 0))     # e.g. LTX: down to 8k+1, at least one step
        return 1 + max(1, (n - 1) // down) * down if down else n
    seconds = float(str(raw).split()[0])              # a number, or a menu label like "8 s (192 frames)"
    n = max(int(gen.get("min", 1)), int(round(seconds * float(gen.get("fps", 24)))))
    step, offset = int(gen.get("step", 1)), int(gen.get("offset", 0))
    if step > 1:
        n += (offset - n % step) % step
    return n


def _after_submit_seed(group, notes):
    """Once a render is in ComfyUI's queue: note the seed it used, and with 'increment' on, step the seed for
    the next render (ComfyUI's 'control after generate: increment'). Never for 'Run enhancer only'."""
    if "wf_seed" not in group.knobs():
        return
    seed = int(group["wf_seed"].value())
    wf = workflows().get(group["cg_workflow"].value(), {})
    zero_random = any(k["name"] == "seed" and k.get("zero_random") for k in wf.get("knobs", []))
    if zero_random and seed == 0:                       # e.g. Veo: 0 = a new random seed every render
        notes.append("seed random")
        return
    notes.append("seed {}".format(seed))
    if "cg_seed_increment" in group.knobs() and group["cg_seed_increment"].value():
        group["wf_seed"].setValue(seed + 1)


def _ref_position(group, ref, first, count):
    """A 'position' ref's place in the clip sent, as a frame index from its first frame (0 .. count-1).
    'at': 'last' = the last frame sent; {'knob': name} = that knob's frame number, 0 = the middle."""
    pos = ref["position"]
    if pos.get("at") == "last":
        return count - 1
    value = int(group["wf_" + pos["knob"]].value()) if "wf_" + pos["knob"] in group.knobs() else 0
    if value == 0:
        return (count - 1) // 2
    idx = value - first
    if not 0 <= idx < count:
        raise _Abort("'{}' frame {} is outside the frames sent ({}-{})".format(ref["name"], value, first,
                                                                             first + count - 1))
    return idx


def _prepare_refs(group, wf, available, src_dir, stem, src_version, frame, notes, count=1, cm_off=False):
    """Reference inputs that are connected -> [(ref spec, path, raw, comfy colorspace, first, last, position)].
    A 'range' ref (a video) sends its own frame range, up to its 'max_frames'; the others one frame. A
    'position' ref (a keyframe still) sends the frame at its place in the clip; position = its frame index."""
    refs = []
    first = frame
    for ref in wf.get("refs", []):
        position = None
        frame = first
        if ref.get("position"):
            position = _ref_position(group, ref, first, count)
            frame = first + position
        i = _ref_index(group, ref)
        if i is None or group.input(i) is None:
            if ref.get("required"):                      # the graph has no fallback for it (a string = what it is)
                what = ref["required"] if isinstance(ref["required"], str) else "it is required"
                raise _Abort("connect the '{}' input - {}".format(ref["name"], what))
            continue
        read = _direct_read(group, i)
        if ref.get("range"):
            src = read if read is not None else group.input(i)
            f, f_last = int(src.firstFrame()), int(src.lastFrame())
            if ref.get("max_frames"):
                f_last = min(f_last, f + int(ref["max_frames"]) - 1)
        if read is not None and ((cm_off and not read["raw"].value()) or not _bbox_is_format(read)):
            read = None                                  # CM off / data window != format: Nuke renders the source
        if read is not None:
            path = _read_path(read)
            if not path:
                raise _Abort("{}: the Read's path could not be made absolute".format(ref["name"]))
            raw = bool(read["raw"].value())
            nuke_cs = "" if raw else read["colorspace"].value()
            if not ref.get("range"):
                f = f_last = min(max(frame, int(read["first"].value())), int(read["last"].value()))   # hold its ends
        else:
            if not ref.get("range"):
                f = f_last = frame
            path = "{}/{}_Source_{}_{}v{:03d}.%04d.exr".format(src_dir, stem, ref["name"],
                                                               CM_OFF_TAG + "_" if cm_off else "", src_version)
            nuke_cs, rendered = _ensure_source(group, "SourceWrite_" + ref["name"], path, f, f_last, cm_off)
            notes.append("{} source v{:03d} {}".format(ref["name"], src_version, rendered or "reused"))
            nuke.tprint("[ComfyGizmos] {}: {}".format(group.name(), notes[-1]))
            raw = cm_off                                 # CM off: already sRGB, ComfyUI reads it as is
        cs = ""
        if not raw:
            cs = colorspace.to_comfy(DEFAULT_COLORSPACE if colorspace.is_default(nuke_cs) else nuke_cs, available)
            if not cs:
                raise _Abort("{}: colorspace '{}' has no match in ComfyUI's OCIO config".format(ref["name"], nuke_cs))
        refs.append((ref, path, raw, cs, f, f_last, position))
        if position is not None:
            notes.append("{} at frame {}".format(ref["name"], first + position))
    return refs


def _add_refs(prompt, wf, refs):
    """One OCIO Read per reference (a copy of the plate's), wired to the ref's targets. A ref 'slot'
    ({node, input with {} for the number, start, tag}) takes the next free numbered input, so the
    connected refs are numbered without gaps - as the model's prompt tags count them. A target's 'via' (a node
    id with an 'image' input) puts a copy of that node between the ref and the target. Returns tag notes."""
    _bypass_refs(prompt, wf, refs)
    if not refs:
        return []
    base = prompt[wf["read"]["node"]]
    used, tags = {}, []
    for ref, path, raw, cs, f, f_last, position in refs:
        if position is not None:
            for t in ref["position"]["targets"]:
                prompt[t["node"]]["inputs"][t["input"]] = position
        nid = "cg_" + ref["name"]
        node = copy.deepcopy(base)
        node["inputs"].update({"source": path, "frame_mode": _frame_mode(path), "raw_data": raw,
                               "start_frame": f, "end_frame": f_last, "frame_shift": f})
        if f_last != f:
            node["inputs"]["fps"] = float(nuke.root()["fps"].value())
        if not raw:
            node["inputs"]["input_colorspace"] = cs
        prompt[nid] = node
        targets = list(ref.get("targets", []))
        slot = ref.get("slot")
        if slot:
            n = used.get(slot["input"], int(slot.get("start", 0)))
            used[slot["input"]] = n + 1
            targets.append({"node": slot["node"], "input": slot["input"].format(n)})
            tags.append("{}=<{} {}>".format(ref["name"], slot.get("tag", "ref"), n + 1))
        for t in targets:
            src = [nid, 0]
            via = t.get("via")                          # a copy of this graph node goes in between (e.g. a downscale)
            if via and via in prompt:
                vid = "{}_{}".format(nid, via)
                prompt[vid] = copy.deepcopy(prompt[via])
                prompt[vid]["inputs"]["image"] = src
                src = [vid, 0]
            prompt[t["node"]]["inputs"][t["input"]] = src
        mirror = ref.get("mirror")                      # also into a second numbered input (a prompt rewriter)
        if mirror:
            n = used.get(mirror["input"], int(mirror.get("start", 0)))
            used[mirror["input"]] = n + 1
            src = [nid, 0]
            if mirror.get("video"):                     # a video ref goes in as a clip, not as pictures
                prompt[nid + "_video"] = {"class_type": "CreateVideo", "inputs": {
                    "images": src, "fps": float(nuke.root()["fps"].value())}}
                src = [nid + "_video", 0]
            prompt[mirror["node"]]["inputs"][mirror["input"].format(n)] = src
        for t in ref.get("flags", []):                  # switches that turn the ref's branch on
            prompt[t["node"]]["inputs"][t["input"]] = t.get("value", True)
    return ["tags " + ", ".join(tags)] if tags else []


def _bypass_refs(prompt, wf, refs):
    """Manifest ref 'bypass' [{node, outputs: [input name per output]}]: with the ref unconnected, each node is
    taken out of the graph and whatever used its output k is fed from its input outputs[k] instead."""
    connected = {r[0]["name"] for r in refs}
    for ref in wf.get("refs", []):
        if ref["name"] in connected:
            continue
        for spec in ref.get("bypass", []):
            nid = spec["node"]
            node = prompt.pop(nid)
            for other in prompt.values():
                for key, val in other["inputs"].items():
                    if isinstance(val, list) and len(val) == 2 and val[0] == nid:
                        other["inputs"][key] = node["inputs"][spec["outputs"][val[1]]]


def _frame_mode(path):
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    if ext in MOVIE_EXT:
        return "video"
    return "sequence" if FRAME_TOKEN.search(os.path.basename(path)) else "single"


def _crop_sidecar(src_path):
    """sources/.../X_Source_v001.%04d.exr -> sources/.../X_Source_v001.crop.json"""
    return re.sub(r"\.%0?\d*d\.[^./]+$", "", src_path) + ".crop.json"


def _save_source_crop(src_path, crop):
    with open(_crop_sidecar(src_path), "w", encoding="utf-8") as f:
        json.dump({"crop": crop}, f)


def _crop_text(crop):
    x, y, r, t, _w, _h = [int(float(v)) for v in crop.split()]
    return "{}x{} at {},{}".format(r - x, t - y, x, y)


def _prepare_source_crop(group, src_path, frame, crop_on):
    """Set the SourceCrop node for this source version; returns its crop 'x y r t W H' ('' = none).
    An existing source version keeps the area it was rendered with (its .crop.json), whatever the knob says."""
    node = group.node("SourceCrop")
    node["crop"].setValue(False)                          # bbox exactly the box (older nodes had black outside on)
    plate = group.input(0)
    pw, ph = (plate.width(), plate.height()) if plate is not None else (nuke.root().width(), nuke.root().height())
    crop = ""
    side = _crop_sidecar(src_path)
    if os.path.isfile(src_path % frame):                  # this source version exists: use what it was made with
        try:
            with open(side, encoding="utf-8") as f:
                crop = json.load(f).get("crop", "")
        except (OSError, ValueError):
            crop = ""                                      # rendered without a crop
    elif crop_on:
        x, y, r, t = group["cg_crop_box"].value()
        x, r = sorted((int(max(0, min(pw, x))), int(max(0, min(pw, r + 0.999)))))
        y, t = sorted((int(max(0, min(ph, y))), int(max(0, min(ph, t + 0.999)))))
        if r - x < 16 or t - y < 16:
            raise _Abort("the crop area is too small or outside the plate")
        crop = "{} {} {} {} {} {}".format(x, y, r, t, pw, ph)
    if crop:
        x, y, r, t, _w, _h = [float(v) for v in crop.split()]
        node["box"].setValue([x, y, r, t])
    node["disable"].setValue(not crop)
    return crop


def _ensure_source(group, write_name, path, first, last, cm_off=False):
    """Use the source if its frames are on disk; render only the frames that are missing.
    cm_off: written as sRGB (texture) for ComfyUI to read raw. Returns (colorspace, '' if nothing was rendered
    else what was)."""
    write = group.node(write_name)
    if cm_off:
        if not _set_colorspace(write["colorspace"], _srgb_names()):
            raise _Abort("colour management off: no sRGB colorspace in Nuke's OCIO config")
    else:
        _set_colorspace(write["colorspace"], colorspace.equivalents(DEFAULT_COLORSPACE))   # else keep the default
    cs = colorspace.unwrap_default(write["colorspace"].value())
    missing = [f for f in range(first, last + 1) if not os.path.isfile(path % f)]
    if not missing:
        return cs, ""
    _full_frame(group, write)
    _render_source(group, path, missing, write_name)
    if len(missing) == last - first + 1:
        return cs, "rendered"
    return cs, "rendered ({} missing frame(s))".format(len(missing))


def _max_frames(group, wf):
    if "cg_max_frames" in group.knobs():
        return int(group["cg_max_frames"].value())
    return int(wf.get("max_frames") or 0)


def _render_source(group, path, frames, write_name="SourceWrite"):
    """Render the given frames of an input to EXR (ACES2065-1 when the config has it)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write = group.node(write_name)
    write["file"].setValue(path)
    write["disable"].setValue(False)
    try:
        _set_status(group, "rendering source {}...".format(os.path.basename(path)))
        _set_state(group, "rendering")
        start = prev = frames[0]
        for f in frames[1:] + [None]:                # contiguous runs, so existing frames are left alone
            if f is not None and f == prev + 1:
                prev = f
                continue
            nuke.execute(write, start, prev, 1)
            start = prev = f
    finally:
        write["disable"].setValue(True)


def _apply_output_views(prompt, available, host):
    """Highlights 'roll off' asks for ACES 1.x 'Output - sRGB', which includes the ACES output transform. ACES 1.3 /
    2.0 configs have that transform only as a display + view, and a plain conversion to their display colorspace
    isn't tone-mapped, so 'roll off' would act like 'clip'. There, each such OCIO Read gets an OCIO Display after
    it (forward) and the OCIO Write one before it (inverse), with the Read / Write on ACES2065-1 instead.
    Returns a status note, or ''. Under ACES 1.x nothing changes."""
    def wanted(node):
        ins = node.get("inputs", {})
        if node.get("class_type") == "OCIORead":
            key = "output_colorspace"
        elif node.get("class_type") == "OCIOWrite":
            key = "from_colorspace" if "from_colorspace" in ins else "input_colorspace"
        else:
            return None
        val = ins.get(key)
        return val if isinstance(val, str) and ins.get("raw_data") is not True else None

    names = {nid: wanted(n) for nid, n in prompt.items()}
    names = {nid: v for nid, v in names.items() if v and colorspace.is_output_name(v)}
    if not names:
        return ""
    available = available or client.colorspaces(host)          # nothing was sent: the list wasn't fetched
    displays, views = client.display_views(host)
    scene = "ACES - ACES2065-1"                                 # mapped to the config's own name afterwards
    used = set()
    for nid, val in names.items():
        found = colorspace.output_view(val, available, displays, views)
        if not found:
            continue                                            # 1.x config, or no OCIO Display / view to use
        display, view = found
        ins = prompt[nid]["inputs"]
        vid = "cg_view_" + nid
        if prompt[nid]["class_type"] == "OCIORead":
            for other in prompt.values():                        # whatever took the Read's image takes the view's
                for key, src in other.get("inputs", {}).items():
                    if isinstance(src, list) and len(src) == 2 and src[0] == nid and src[1] == 0:
                        other["inputs"][key] = [vid, 0]
            ins["output_colorspace"] = scene
            prompt[vid] = {"class_type": "OCIODisplay", "_meta": {"title": "Highlights roll-off ({})".format(view)},
                           "inputs": {"image": [nid, 0], "in_colorspace": scene, "display": display, "view": view,
                                      "invert_direction": False, "mix": 1.0}}
        else:
            if not isinstance(ins.get("images"), list):
                continue
            prompt[vid] = {"class_type": "OCIODisplay", "_meta": {"title": "Highlights roll-off back ({})".format(view)},
                           "inputs": {"image": ins["images"], "in_colorspace": scene, "display": display,
                                      "view": view, "invert_direction": True, "mix": 1.0}}
            ins["images"] = [vid, 0]
            ins["from_colorspace"] = ins["input_colorspace"] = scene
        used.add(view)
    return "highlights rolled off with the {} view".format(" / ".join(sorted(used))) if used else ""


def _ocio_inputs(prompt, available):
    """Fit every OCIO node's colorspace inputs to ComfyUI's active config and to old and new ComfyUI-OCIO.

    The workflows were saved with ACES 1.2 names ('Utility - sRGB - Texture' for the working space); under an
    ACES 1.3 / 2.0 config the same space is 'sRGB Encoded Rec.709 (sRGB)'. OCIO Write's 'from_colorspace' was
    renamed 'input_colorspace' (ComfyUI-OCIO, 2026-08-16): both are sent, ComfyUI drops the one a node lacks."""
    for node in prompt.values():
        if not str(node.get("class_type", "")).startswith("OCIO"):
            continue
        ins = node.get("inputs", {})
        if node["class_type"] == "OCIOWrite" and isinstance(ins.get("from_colorspace"), str):
            ins["input_colorspace"] = ins["from_colorspace"]
        for key, val in list(ins.items()):
            if available and key.endswith("_colorspace") and isinstance(val, str) and val not in available:
                ins[key] = colorspace.to_comfy(val, available) or val   # no match: ComfyUI names it in its error


def _fill_graph(wf, group, src_path, raw, comfy_cs, first, last, out_dir, stem, out_cs, out_raw, single):
    prompt = copy.deepcopy(_api_graph(wf))
    frame_mode = _frame_mode(src_path) if src_path else "single"

    rd = prompt[wf["read"]["node"]]["inputs"] if wf.get("read") else {}   # no_input: nothing is read
    rd.update({
        "source": src_path, "frame_mode": frame_mode, "raw_data": raw,
        "start_frame": first, "end_frame": last, "frame_shift": first,
        "fps": float(nuke.root()["fps"].value()),
        "missing_frames": "black", "edge_mode": "hold",
    })
    if not raw:
        rd["input_colorspace"] = comfy_cs

    wr = prompt[wf["write"]["node"]]["inputs"]
    wr.update({
        "output_folder": out_dir, "filename": stem, "container": "sequence", "still_format": "exr",
        "first_frame": first, "last_frame": last, "start_number": first, "source_start": first,
        "colorspace_in_name": True, "render_nonce": uuid.uuid4().hex,   # always re-run the Write
        "profile": "none", "auto_colorspace": False, "raw_data": out_raw,
    })
    if not out_raw:
        wr["output_colorspace"] = out_cs
        if not wf["output"].get("convert", True):
            wr["from_colorspace"] = out_cs          # data (a matte): label only, values untouched

    mfi = wf.get("max_frames_input")
    if mfi and not single and _max_frames(group, wf):
        prompt[mfi["node"]]["inputs"][mfi["input"]] = _max_frames(group, wf)

    for spec in wf.get("knobs", []):
        if spec["type"] in ("divider", "group") or not (spec.get("node") or spec.get("targets")):
            continue                                 # node-less knobs (e.g. megapixels) are read elsewhere
        val = _knob_value(group["wf_" + spec["name"]])
        if not val and spec.get("env_fallback"):     # e.g. an empty GCP project -> GOOGLE_CLOUD_PROJECT
            val = os.environ.get(spec["env_fallback"], "")
        if spec["type"] == "int":
            val = int(val)
        elif spec["type"] == "float":
            val = float(val)
        elif spec["type"] == "bool":
            val = bool(val) != bool(spec.get("invert"))     # invert: the node's switch means the opposite
        elif spec["type"] == "choice" and spec.get("labels"):
            val = spec["values"][spec["labels"].index(val)]
        for target in spec.get("targets") or [{"node": spec["node"], "input": spec["input"]}]:
            tval = target["map"].get(str(val), val) if "map" in target else val   # per-target value (a mode)
            if target.get("json_key"):               # one field of a JSON text input (fal API Call's arguments)
                _set_json_key(prompt[target["node"]]["inputs"], target["input"], target["json_key"], tval)
            else:
                prompt[target["node"]]["inputs"][target["input"]] = tval     # one knob may drive several nodes
    nonce = wf.get("nonce")
    if nonce:                                        # a model without a seed: a new value makes ComfyUI call again
        prompt[nonce["node"]]["inputs"][nonce["input"]] = int(uuid.uuid4().int % 0x7FFFFFFF) + 1
    return prompt


def _set_json_key(inputs, name, key, val):
    """Set 'a.b' in the JSON text of inputs[name], keeping the rest (manifest knob target 'json_key')."""
    data = json.loads(inputs.get(name) or "{}")
    obj = data
    parts = key.split(".")
    for part in parts[:-1]:
        obj = obj.setdefault(part, {})
    obj[parts[-1]] = val
    inputs[name] = json.dumps(data, indent=2)


def _apply_media(prompt, wf, send, count):
    """Text gizmos: send the frame as a PNG, the range as an H.264 MP4 (both raw sRGB, shrunk by Plate
    Prep), or nothing at all (text only)."""
    media = wf["media"]
    model = prompt[media["node"]]["inputs"]
    for kind in ("frame", "range"):
        model[media[kind]["input"]] = ""
    if send == "none":
        for nid in (wf["read"]["node"], media["prep"], wf["write"]["node"]):
            prompt.pop(nid, None)
        return
    spec = media[send]
    wr = prompt[wf["write"]["node"]]["inputs"]
    wr.update(spec["write"])
    wr.update({"raw_data": True, "colorspace_in_name": False, "fps": float(nuke.root()["fps"].value())})
    prompt[media["prep"]]["inputs"].update({"max_width": spec["max_size"], "max_height": spec["max_size"],
                                           "max_frames": max(1, count)})
    model[spec["input"]] = [wf["write"]["node"], 0]      # OCIO Write's 'path' output -> the file Gemini reads
    model[spec["mime_input"]] = spec["mime"]


RESUME_STATES = ("queued", "rendering", "refining", "no contact")


def _seq_pattern(first_file):
    """'shot.1001.exr' -> 'shot.%04d.exr'."""
    return re.sub(r"\.(\d+)(\.[^./]+)$", lambda m: ".%0{}d{}".format(len(m.group(1)), m.group(2)), first_file)


def _save_job(group, job):
    """The sent job (minus its live websocket) in a hidden knob, so a reopened script can pick it back up."""
    if "cg_job" not in group.knobs():
        knob = nuke.String_Knob("cg_job", "cg_job", "")
        knob.setFlag(nuke.INVISIBLE)
        group.addKnob(knob)
    group["cg_job"].setValue(json.dumps({k: v for k, v in job.items() if k not in ("watcher", "written")}))


def resume_jobs():
    """onScriptLoad: gizmos still saying queued / rendering were waiting for ComfyUI when Nuke closed. Watch their
    jobs again - finished ones are brought in as usual. Nodes sent before jobs were saved on the node are rebuilt
    from ComfyUI's history (that works until ComfyUI restarts)."""
    if not nuke.GUI:
        return
    for n in nuke.allNodes("Group", recurseGroups=True):
        knobs = n.knobs()
        if "cg_workflow" not in knobs or "cg_state" not in knobs or "cg_prompt_id" not in knobs:
            continue
        if n["cg_state"].value() not in RESUME_STATES or n.fullName() in _jobs:
            continue
        if _is_fal(workflows().get(n["cg_workflow"].value())):
            _resume_fal(n)
            continue
        job = None
        if "cg_job" in knobs and n["cg_job"].value():
            try:
                job = json.loads(_knob_value(n["cg_job"]))   # as stored: value() may run its [ ] through TCL
            except ValueError:
                job = None
        pid = n["cg_prompt_id"].value()
        if not job or job.get("prompt_id") != pid:
            if not pid:                                    # it never got as far as ComfyUI
                _set_status(n, "the last render was never sent - render again")
                _set_state(n, "failed")
                continue
            job = {"prompt_id": pid, "started": time.time(), "rebuild": True, "cm_off": _cm_off(n)}
        job["group"] = n.fullName()
        job["host"] = job.get("host") or n["cg_host"].value().strip() or client.DEFAULT_HOST
        _jobs[n.fullName()] = job
        _set_status(n, "picking the ComfyUI job back up after Nuke was closed...")
        threading.Thread(target=_resume, args=(job, workflows().get(n["cg_workflow"].value(), {})),
                         daemon=True).start()


def _resume(job, wf):
    """Thread: rebuild a job from ComfyUI's history if needed, then watch it like a fresh one."""
    try:
        if job.pop("rebuild", False):
            entry = (client._request(job["host"], "/history/" + job["prompt_id"]) or {}).get(job["prompt_id"])
            if not entry:
                raise client.ComfyError("the job is no longer in ComfyUI's history (ComfyUI was restarted?) - "
                                        "check the outputs folder, or render again")
            graph = entry["prompt"][2]
            write = graph.get((wf.get("write") or {}).get("node", ""))
            if write is None:                             # 'Run enhancer only' sends the graph without its Write
                job.update({"kind": "enhance", "enhancer_node": (wf.get("enhancer") or {}).get("output_node")})
            elif _is_text(wf):
                raise client.ComfyError("a text job can't be picked back up - send it again")
            else:
                inputs = write["inputs"]
                job.update({"result": _seq_pattern(client.write_first_path(job["host"], inputs)),
                            "first": int(inputs.get("first_frame", 1)), "last": int(inputs.get("last_frame", 1)),
                            "colorspace": _rebuilt_cs(job, inputs),
                            "crop": "", "offset": ""})
                if wf.get("enhancer"):
                    job["enhancer_node"] = wf["enhancer"]["output_node"]
    except Exception as e:
        _jobs.pop(job["group"], None)
        nuke.executeInMainThread(_finish, (job, str(e)))
        return
    if job.get("client_id"):
        job["watcher"] = client.NodeWatcher(job["host"], job["client_id"])
        job["watcher"].prompt_id = job["prompt_id"]
    _poll(job)


def _rebuilt_cs(job, inputs):
    """Result colorspace of a job rebuilt from ComfyUI's history: raw is sRGB when colour management was off
    (job['cm_off'], read from the node in the main thread)."""
    if not inputs.get("raw_data"):
        return inputs.get("output_colorspace", "")
    return "sRGB (colour management off)" if job.pop("cm_off", False) else "raw"


def _poll(job, in_main=False):
    def ui(fn, *args):
        if in_main or not nuke.GUI:
            fn(*args)
        else:
            nuke.executeInMainThread(fn, args)

    missing_since = no_contact_since = None
    try:
        while True:
            try:
                state, info = client.status(job["host"], job["prompt_id"])
            except Exception as e:     # a failed status check says nothing about the job; real job errors come back
                no_contact_since = no_contact_since or time.time()    # as state 'error', not as an exception
                waited = int(time.time() - no_contact_since)
                if waited >= NO_CONTACT_SECONDS:
                    nuke.tprint("[ComfyGizmos] {}: no contact with ComfyUI: {}".format(job["group"], e))
                    ui(_state_by_name, job, "no contact")
                    ui(_status_by_name, job, _no_contact_text(job, waited))
                    return
                if waited >= 10:       # one slow reply during a busy step isn't worth showing
                    ui(_state_by_name, job, "no contact")
                    ui(_status_by_name, job, "no reply from ComfyUI for {}s, still trying (it may be busy or have "
                                             "crashed)...".format(waited))
                time.sleep(POLL_SECONDS)
                continue
            no_contact_since = None
            # Just after a job finishes it can be out of the queue but not yet in the history - only give up
            # on a 'missing' job when it stays missing.
            if state == "missing":
                missing_since = missing_since or time.time()
                if time.time() - missing_since < 10:
                    time.sleep(0.5)
                    continue
            else:
                missing_since = None
            elapsed = int(time.time() - job["started"])
            if state == "queued":
                ui(_state_by_name, job, "queued")
                ui(_status_by_name, job, "queued (position {}) {}s".format(info, elapsed))
            elif state == "running":
                watcher = job.get("watcher")
                if job.get("kind") == "enhance" or (watcher and watcher.current in job.get("refine_nodes", [])):
                    ui(_state_by_name, job, "refining")
                    ui(_status_by_name, job, "refining prompt... {}s".format(elapsed))
                else:
                    ui(_state_by_name, job, "rendering")
                    ui(_status_by_name, job, "{}... {}s".format(_stage_text(job, watcher), elapsed))
            elif state == "done":
                ui(_finish, job, None, info)
                return
            elif state in ("error", "missing"):
                ui(_finish, job, info or "the job disappeared from ComfyUI's queue")
                return
            time.sleep(POLL_SECONDS)
    finally:
        if job.get("watcher"):
            job["watcher"].stop()
        _jobs.pop(job["group"], None)


def _stage_text(job, watcher):
    """What a running job is doing: loading, sampling step, decoding, writing (with the frames on disk so far)."""
    current, progress = (watcher.current, watcher.progress) if watcher else (None, None)
    if current and current == job.get("write_node"):
        return _writing_text(job)
    if not current:                                       # no live messages: the files still show the writing
        return _writing_text(job, started_only=True) or "rendering in ComfyUI"
    stages = job.get("stages", {})
    label = stages.get(current) or stages.get(current.split(".")[0])      # '12.0.3' = a node made by node 12
    if not label:
        return "rendering in ComfyUI"
    if len(label) > 50:
        label = label[:49] + "..."
    if progress and progress[1] > 1:
        return "rendering in ComfyUI: {} {}/{}".format(label, *progress)
    return "rendering in ComfyUI: " + label


def _writing_text(job, started_only=False):
    """Status while OCIO Write runs. started_only: None until a frame is on disk. The folder (often a network
    drive) is read every WRITE_CHECK_SECONDS at most."""
    total = int(job.get("last", 0)) - int(job.get("first", 0)) + 1
    newest = job.get("newest_before")
    if newest is None or not job.get("result"):
        return None if started_only else "model done, writing the EXRs"
    now, check = time.time(), job.setdefault("written", {"time": 0, "frames": None, "start": None})
    if now - check["time"] >= WRITE_CHECK_SECONDS:
        check["time"] = now
        check["frames"] = client.written_frames(job["result"], job["first"], job["last"], newest)
        if check["frames"] and not check["start"]:
            check["start"] = (now, check["frames"])
    n = check["frames"]
    if started_only and not n:
        return None
    if n is None or total == 1:
        return "model done, writing the EXR" + ("s" if total > 1 else "")
    text = "model done, writing EXRs: {}/{} frames".format(n, total)
    if check["start"] and n < total:
        spent, done = check["time"] - check["start"][0], n - check["start"][1]
        if spent >= 10 and done > 0:
            left = int((total - n) * spent / done)
            text += ", about {} left".format("{} min".format(int(round(left / 60.0))) if left >= 90
                                             else "{}s".format(left))
    return text


def _no_contact_text(job, waited):
    where = " Check {} for the frames.".format(os.path.dirname(job["result"])) if job.get("result") else ""
    return ("no contact with ComfyUI for {} min, stopped watching. The job may still have finished.{}".format(
        waited // 60, where))


def _node(job):
    return nuke.toNode(job["group"])


def _state_by_name(job, state):
    node = _node(job)
    if node is not None:
        _set_state(node, state)


def _status_by_name(job, text):
    node = _node(job)
    if node is not None:
        _set_status(node, text)


def _finish(job, error, outputs=None):
    node = _node(job)
    if node is None:
        return
    if error:
        _set_status(node, "failed: " + error)
        _set_state(node, "cancelled" if error == "cancelled" else "failed")
        nuke.tprint("[ComfyGizmos] {}: {}".format(node.name(), error))
        return
    if job.get("kind") == "text":
        reply = _output_text(outputs, job["text_node"])
        _set_text(node, "cg_reply", reply)
        if reply:
            try:                                          # keep what was answered next to what was sent
                os.makedirs(os.path.dirname(job["reply_path"]), exist_ok=True)
                with open(job["reply_path"], "w", encoding="utf-8") as f:
                    f.write(reply + "\n")
            except OSError as e:
                nuke.tprint("[ComfyGizmos] {}: reply not saved: {}".format(node.name(), e))
        _set_status(node, "reply ready in {}s{}".format(int(time.time() - job["started"]),
                                                        " - " + job["notes"] if job.get("notes") else "")
                    if reply else "finished, but Gemini returned no text (blocked or empty)")
        _set_state(node, "done" if reply else "failed")
        return
    text = _output_text(outputs, job.get("enhancer_node"))
    if text and "cg_refined" in node.knobs():
        _set_text(node, "cg_refined", text)
    if job.get("kind") == "enhance":
        _set_status(node, "refined prompt ready in {}s - see 'refined prompt'".format(int(time.time() - job["started"]))
                    if text else "prompt enhancer finished but returned no text")
        _set_state(node, "refined" if text else "failed")
        return
    if job.get("open_last"):                              # as many frames as the Write says it wrote
        try:
            count = int(((outputs or {}).get(job["open_last"]) or {}).get("count", ["1"])[0])
        except (TypeError, ValueError):
            count = 1
        job["last"] = job["first"] + max(1, count) - 1
    missing = [f for f in range(job["first"], job["last"] + 1) if not os.path.isfile(job["result"] % f)]
    if missing:
        _set_status(node, "finished, but {} frame(s) are missing in {}".format(
            len(missing), os.path.dirname(job["result"])))
        _set_state(node, "failed")
        return
    node["cg_result"].setValue(job["result"])
    node["cg_result_first"].setValue(str(job["first"]))
    node["cg_result_last"].setValue(str(job["last"]))
    node["cg_result_cs"].setValue(job["colorspace"])
    if "cg_result_crop" in node.knobs():
        node["cg_result_crop"].setValue(job.get("crop", ""))
    if "cg_result_offset" in node.knobs():
        node["cg_result_offset"].setValue(job.get("offset", ""))
    got = load_result(node)
    _set_state(node, "done")
    _set_status(node, "done in {}s - {} - frames {}-{}{}".format(
        int(time.time() - job["started"]), os.path.basename(job["result"]), got[0], got[1],
        " - " + job["notes"] if job.get("notes") else ""))


def _output_text(outputs, node_id):
    """Text a PreviewAny-style output node showed, or ''."""
    if not outputs or not node_id:
        return ""
    texts = (outputs.get(node_id) or {}).get("text") or []
    return "\n".join(str(t) for t in texts).strip()


def enhance(group, wait=False):
    """Run only the prompt enhancer; its rewrite lands in 'refined prompt'."""
    try:
        job = _prepare(group, mode="enhance")
    except _Abort as e:
        _clear_unsent(group)
        if str(e):
            _set_status(group, "not sent: " + str(e))
            if nuke.GUI:
                nuke.message("{}:\n\n{}".format(group.name(), e))
        return None
    except Exception:
        _set_status(group, "not sent")
        _clear_unsent(group, "failed")
        raise
    if wait:
        _poll(job, in_main=True)
        return job
    threading.Thread(target=_poll, args=(job,), daemon=True).start()
    return job


def set_frame(group):
    """'Set to current frame': the frame to edit = where the playhead is now."""
    group["cg_frame"].setValue(int(nuke.frame()))


def copy_reply(group):
    """Text gizmos: the reply -> the clipboard."""
    text = _knob_value(group["cg_reply"]).strip()
    if not text:
        _set_status(group, "no reply yet")
        return
    try:
        from PySide6 import QtWidgets                     # Nuke 16+
    except ImportError:
        from PySide2 import QtWidgets
    QtWidgets.QApplication.clipboard().setText(text)
    _set_status(group, "reply copied to the clipboard")


def send_reply_down(group):
    """Text gizmos: the reply -> 'prompt' of every ComfyGizmo fed (directly or further down) by this node."""
    text = _knob_value(group["cg_reply"]).strip()
    if not text:
        _set_status(group, "no reply yet")
        return
    found, seen, todo = [], set(), list(group.dependent(nuke.INPUTS | nuke.HIDDEN_INPUTS, forceEvaluate=False))
    while todo:
        n = todo.pop()
        if n.fullName() in seen:
            continue
        seen.add(n.fullName())
        if "cg_workflow" in n.knobs() and "wf_prompt" in n.knobs():
            _set_text(n, "wf_prompt", text)
            found.append(n.name())
        todo.extend(n.dependent(nuke.INPUTS | nuke.HIDDEN_INPUTS, forceEvaluate=False))
    if found:
        _set_status(group, "reply sent to the prompt of " + ", ".join(sorted(found)))
    else:
        _set_status(group, "no ComfyGizmo with a prompt is connected below this node")
        if nuke.GUI:
            nuke.message("{}: connect a gizmo with a prompt (e.g. Nano Banana) below this node first.".format(
                group.name()))


def use_refined(group):
    """Refined prompt -> prompt, and stop refining (the rewrite is already in the prompt)."""
    text = _knob_value(group["cg_refined"]).strip() if "cg_refined" in group.knobs() else ""
    if not text:
        if nuke.GUI:
            nuke.message("{}: no refined prompt yet - press 'Run enhancer only' first.".format(group.name()))
        return
    _set_text(group, "wf_prompt", text)
    wf = workflows()[group["cg_workflow"].value()]
    after = (wf.get("enhancer") or {}).get("after")
    if after and "wf_" + after in group.knobs():
        group["wf_" + after].setValue(False)
    _set_status(group, "refined prompt copied into 'prompt', refine prompt off")


def _apply_hold(group, read):
    """Single-frame gizmos: hold the frame (or black). Range gizmos keep the Read's own defaults."""
    if "cg_hold" not in group.knobs():
        return
    hold = group["cg_hold"].value()
    for knob in ("before", "after"):
        _set_enum(read, knob, "hold" if hold else "black")


def load_result(group):
    """Point the internal Read at the last result and switch the output to it."""
    path = group["cg_result"].value()
    if not path:
        _set_status(group, "nothing rendered yet")
        return
    first, last = int(group["cg_result_first"].value()), int(group["cg_result_last"].value())
    res = group.node("Result")
    _point_read(res, path, first, last)
    _set_read_colorspace(res, _result_cs(group))
    wf = workflows().get(group["cg_workflow"].value(), {})
    _set_straight_alpha(res, wf)
    _ensure_straight_premult(group, wf)
    _apply_hold(group, res)
    crop = _knob_value(group["cg_result_crop"]) if _uncrop(wf) and "cg_result_crop" in group.knobs() else ""
    for prefix in ("Uncrop", "UncropDecoded"):           # crop-size result -> back into the plate frame
        if group.node(prefix + "_Move") is not None:     # (an upscaled crop isn't: off, also on older nodes)
            set_uncrop(group.node(prefix + "_Reformat"), group.node(prefix + "_Move"), crop)
    res["on_error"].setValue("black")
    # Read straight from disk: with localization on (e.g. an auto-localized network drive), a re-render of the same
    # version keeps showing the old local copy and 'reload' doesn't re-copy it. Also fixes nodes made earlier.
    _set_enum(res, "localizationPolicy", "off")
    res["reload"].execute()
    sw = group.node("OutputSwitch")
    if "cg_output" in group.knobs():
        sw["which"].setValue(1 + group["cg_output"].getValue())
    else:
        sw["which"].setValue(1)
    return int(res["first"].value()), int(res["last"].value())


def _straight(wf):
    return bool(wf.get("output", {}).get("straight_alpha"))


def _set_straight_alpha(read, wf):
    """Manifest output 'straight_alpha': the files hold unpremultiplied RGBA (the model's PNG-style alpha). The
    Read's 'premultiplied' box only says a file IS premultiplied (unpremult before the colour conversion, premult
    after) - it never premultiplies straight data - so keep it off and follow the Read with a Premult."""
    if _straight(wf):
        read["premultiplied"].setValue(False)


def _ensure_straight_premult(group, wf):
    """Nodes made before the internal Premult existed: put one between the Result Read and what it feeds."""
    if not _straight(wf) or group.node("StraightPremult") is not None:
        return
    with group:
        res = group.node("Result")
        users = [(n, i) for n in res.dependent(nuke.INPUTS, forceEvaluate=False) for i in range(n.inputs())
                 if n.input(i) is not None and n.input(i).name() == res.name()]
        pm = nuke.nodes.Premult(name="StraightPremult", inputs=[res])
        pm.setXYpos(res.xpos(), res.ypos() + 100)
        for n, i in users:
            n.setInput(i, pm)


def _point_read(read, path, first, last):
    """File + range in one go, like Nuke's file browser. Setting file, then first/last one by one lets
    Nuke's own re-scan and first<=last clamping win in the GUI."""
    read["file"].fromUserText("{} {}-{}".format(path, first, last))
    for knob, val in (("origfirst", first), ("origlast", last), ("last", last), ("first", first),
                      ("last", last)):   # last twice: first can't go above the old last
        read[knob].setValue(val)


def _result_cs(group):
    return group["cg_result_cs"].value() if "cg_result_cs" in group.knobs() else "raw"


def _set_read_colorspace(read, cs):
    """'raw' -> raw; otherwise the colorspace, trying this config's spelling (ACES 1.2 vs 1.3/2.0 names)."""
    if cs and (cs.startswith("sRGB (colour management off)") or cs == "sRGB"):
        read["raw"].setValue(False)
        if not _set_colorspace(read["colorspace"], _srgb_names()):
            nuke.tprint("[ComfyGizmos] {}: no sRGB colorspace in this config - set it by hand".format(read.name()))
        return
    if not cs or cs.lower() == "raw":
        read["raw"].setValue(True)
        return
    read["raw"].setValue(False)
    if not _set_colorspace(read["colorspace"], colorspace.equivalents(cs) + [cs.split(" - ")[-1]]):
        nuke.tprint("[ComfyGizmos] {}: colorspace '{}' not in this config - set it by hand".format(read.name(), cs))


def _set_colorspace(knob, names):
    """Set the first of names this OCIO config has ('ACES - ACEScg' in ACES 1.2, 'ACEScg' in 1.3 / 2.0).
    Names are checked against the knob's menu first: Nuke appends an unknown value instead of refusing it."""
    try:
        valid = {v.split("\t")[0].split("/")[-1].strip() for v in knob.values()}
    except Exception:
        valid = set()
    for name in names:
        if valid and name not in valid:
            continue
        try:
            knob.setValue(name)
        except Exception:
            continue
        if colorspace.unwrap_default(knob.value()) == name:
            return True
    return False


def _refresh_localization(read):
    """If this Read is localized, re-copy its files now - so a re-rendered version doesn't show the old copy."""
    try:
        if read["localizationPolicy"].value() == "off":
            return
        before = nuke.selectedNodes()
        for n in before:
            n.setSelected(False)
        read.setSelected(True)
        nuke.localization.forceUpdateSelectedNodes()
        read.setSelected(False)
        for n in before:
            n.setSelected(True)
    except Exception as e:                            # no localization in this Nuke / not available headless
        nuke.tprint("[ComfyGizmos] localization update skipped: {}".format(e))


def _node_size(node):
    """(width, height) in the node graph; a fresh node may not be drawn yet, so fall back to typical sizes."""
    w, h = node.screenWidth(), node.screenHeight()
    if w <= 0:
        w = 80
    if h <= 0:
        h = 78 if node.Class() == "Read" else 18       # a Read shows its thumbnail
    return w, h


def _stack_below(anchor, nodes, gap=30):
    """Place nodes straight under anchor, centred, one under another - no overlaps."""
    aw, ah = _node_size(anchor)
    y = anchor.ypos() + ah + gap
    for n in nodes:
        w, h = _node_size(n)
        n.setXYpos(int(anchor.xpos() + (aw - w) / 2), int(y))
        y += h + gap


def read_output(group):
    """Bring in output: a Read of the rendered EXRs next to this node. Mattes (LTX Alpha Gen) also get a Crop
    (to the plate's format) and a Shuffle (red -> alpha); normals an Expression (0-1 -> -1..1). A cropped render
    also gets Crop -> Undo crop, back to plate size and position. Returns the Read."""
    path = group["cg_result"].value()
    if not path:
        nuke.message("{}: nothing rendered yet.".format(group.name()))
        return None
    first, last = int(group["cg_result_first"].value()), int(group["cg_result_last"].value())
    n_frames = last - first + 1
    wf = workflows().get(group["cg_workflow"].value(), {})
    parent = nuke.toNode(group.fullName().rpartition(".")[0]) if "." in group.fullName() else nuke.root()
    with parent:
        for n in nuke.selectedNodes():
            n.setSelected(False)
        # several frames from a single-frame gizmo = layers (Nano Banana 3): frame k is layer k, back to front
        layers = _single(wf) and n_frames > 1

        def still_read(frame):
            # one frame: read the actual file as a still, so it shows on every frame (like a Read of that file)
            r = nuke.nodes.Read()
            r["file"].fromUserText(path % frame)
            _set_read_colorspace(r, _result_cs(group))
            _set_straight_alpha(r, wf)
            _refresh_localization(r)                 # keeps your localization policy, but never a stale copy
            return r

        if _single(wf) and (first == last or layers):
            read = still_read(first)
        else:
            read = nuke.nodes.Read()
            _point_read(read, path, first, last)
            _apply_hold(group, read)
            _set_read_colorspace(read, _result_cs(group))
            _set_straight_alpha(read, wf)
            _refresh_localization(read)
        read.setName("Read_" + re.sub(r"\W", "_", plate_name(path)))
        read.setXYpos(group.xpos() + 150, group.ypos())
        last = nuke.nodes.Premult(inputs=[read]) if _straight(wf) else read
        side = []                                         # layers 2+: (Read, Premult), each merged over the stack
        if layers:
            read["label"].setValue("layer 1 (background)")
            for i in range(1, n_frames):
                lr = still_read(first + i)
                lr.setName(read.name() + "_layer{}".format(i + 1))
                lr["label"].setValue("layer {}".format(i + 1))
                lp = nuke.nodes.Premult(inputs=[lr]) if _straight(wf) else lr
                last = nuke.nodes.Merge2(inputs=[last, lp])          # B = the layers so far, A = this one (over)
                last["label"].setValue("layer {} over".format(i + 1))
                side.append((lr, lp, last))
        crop_info = _knob_value(group["cg_result_crop"]) if "cg_result_crop" in group.knobs() else ""
        if not _uncrop(wf):
            crop_info = ""                                # upscaled crop: brought in as rendered
        kind = wf.get("output", {}).get("kind")
        if crop_info and kind == "normals":
            # decode first: the black the crops add outside the area stays 0 (decoded after, it would be -1)
            last = _decode_normals(read)
        if crop_info:
            # crop-size result: Read -> Crop -> Undo crop (back to the plate, as undoCrop.py does) [-> Shuffle]
            x, y, _r, _t, pw, ph = [float(v) for v in crop_info.split()]
            if last is not read:
                last.setXYpos(read.xpos(), read.ypos() + 120)
            crop = nuke.nodes.Crop(inputs=[last])
            crop["box"].setValue([0, 0, read.width(), read.height()])
            crop["crop"].setValue(True)                    # black outside (set explicitly: knob defaults may differ)
            crop.setXYpos(read.xpos(), last.ypos() + (120 if last is read else 50))
            undo = nuke.nodes.Crop(inputs=[crop])
            undo["reformat"].setValue(True)
            undo["crop"].setValue(False)
            undo["box"].setValue([-x, -y, -x + pw, -y + ph])
            undo["label"].setValue("Undo crop")
            undo.setXYpos(read.xpos(), crop.ypos() + 50)
            last = undo
            if wf.get("output", {}).get("kind") == "matte":
                last = nuke.nodes.Shuffle2(inputs=[undo])
                last["mappings"].setValue([(0, "rgba.red", "rgba.red"), (0, "rgba.red", "rgba.green"),
                                           (0, "rgba.red", "rgba.blue"), (0, "rgba.red", "rgba.alpha")])
                last["label"].setValue("red -> rgba")
                last.setXYpos(read.xpos(), undo.ypos() + 50)
        elif wf.get("output", {}).get("kind") == "matte":   # LTX Alpha Gen: Read -> Crop -> Shuffle
            crop = nuke.nodes.Crop(inputs=[last])
            crop["crop"].setValue(True)                    # black outside (set explicitly: knob defaults may differ)
            if crop_info:
                _x, _y, _r, _t, pw, ph = [float(v) for v in crop_info.split()]
                crop["box"].setValue([0, 0, pw, ph])
            else:
                crop["box"].setValue([0, 0, read.width(), read.height()])
            crop.setXYpos(read.xpos(), last.ypos() + 120)
            last = nuke.nodes.Shuffle2(inputs=[crop])
            last["mappings"].setValue([(0, "rgba.red", "rgba.red"), (0, "rgba.green", "rgba.green"),
                                       (0, "rgba.blue", "rgba.blue"), (0, "rgba.red", "rgba.alpha")])
            last["label"].setValue("red -> alpha")
            last.setXYpos(read.xpos(), crop.ypos() + 50)
        elif wf.get("output", {}).get("kind") == "normals":  # DSINE: Read -> decode
            last = _decode_normals(read)
            last.setXYpos(read.xpos(), read.ypos() + 120)
        off =wf.get("output", {}).get("offset")
        if off:                                           # outpaint: canvas grew left / down -> align to the plate
            tr = nuke.nodes.Transform(inputs=[last])
            used = _knob_value(group["cg_result_offset"]).split() if "cg_result_offset" in group.knobs() else []
            if len(used) == 2:
                left, bottom = float(used[0]), float(used[1])
            else:                                         # rendered before the offset was recorded
                amounts = _extend_amounts(group)
                left, bottom = float(amounts[0]), float(amounts[3])
            tr["translate"].setValue([-left, -bottom])
            tr["label"].setValue("aligned to plate")
            tr.setXYpos(read.xpos(), last.ypos() + 50)
            last = tr
        chain = [last]                                    # Read ... last, top to bottom
        while chain[0].fullName() != read.fullName() and chain[0].input(0) is not None:
            chain.insert(0, chain[0].input(0))
        _stack_below(group, chain)
        for k, (lr, lp, merge) in enumerate(side, 1):     # each layer in its own column to the left, its
            x = read.xpos() - 150 * k                         # Premult level with the Merge it feeds
            lp.setXYpos(x, merge.ypos())
            if lp is not lr:
                lr.setXYpos(x, merge.ypos() - 120)
        last.setSelected(True)
    return read


def cancel(group):
    if _is_fal(workflows().get(group["cg_workflow"].value())):
        return _cancel_fal(group)
    job = _jobs.get(group.fullName())
    prompt_id = job["prompt_id"] if job else group["cg_prompt_id"].value()
    if not prompt_id:
        return
    try:
        client.cancel(group["cg_host"].value().strip() or client.DEFAULT_HOST, prompt_id)
        _set_status(group, "cancelled")
        _set_state(group, "cancelled")
    except client.ComfyError as e:
        _set_status(group, "cancel failed: {}".format(e))


def _set_status(group, text):
    try:
        group["cg_status"].setValue(text)
    except Exception:
        pass


# --------------------------------------------------------------------------- FalGizmos (fal.ai, no ComfyUI)
#
# Same node, panel, naming, versions, crop, frame picking, status, Bring in output and job pick-up as the
# ComfyUI gizmos. What differs: Nuke renders the input as an 8-bit PNG through the highlights transform
# (Output - sRGB = roll off, sRGB texture = clip), the gizmo uploads it and calls the fal endpoint of the
# picked model itself, and the PNG fal returns is read back through the same transform. The manifest
# (fal_workflows/*.json) lists "models" {key: {label, endpoint, price, fixed args, scale, limits}} and knobs
# with "models" (shown only for those) + "arg" (the endpoint field they fill).

FAL_POLL_SECONDS = 2.0


def _fal_spec(wf, name):
    return next((s for s in wf.get("knobs", []) if s["name"] == name), None)


def _fal_value(group, spec):
    """A manifest knob's value as the endpoint wants it (choices as their value, numbers clamped)."""
    knob = group["wf_" + spec["name"]]
    kind = spec["type"]
    if kind == "choice":
        val = knob.value()
        labels = spec.get("labels")
        return spec["values"][labels.index(val)] if labels and val in labels else val
    if kind == "bool":
        return bool(knob.value())
    if kind == "int":
        val = int(knob.value())
        return max(int(spec.get("min", val)), min(int(spec.get("max", val)), val))
    if kind == "float":
        return float(knob.value())
    return _knob_value(knob)


def _fal_when(group, wf, spec):
    """A knob that only applies to some sub-models / settings ('when': {knob, in | not_in})."""
    when = spec.get("when")
    if not when:
        return True
    ref = _fal_spec(wf, when["knob"])
    if ref is None or "wf_" + ref["name"] not in group.knobs():
        return True
    val = _fal_value(group, ref)
    if "in" in when:
        return val in when["in"]
    return val not in when.get("not_in", [])


def _fal_model(group, wf):
    key = _fal_value(group, _fal_spec(wf, "model"))
    return key, wf["models"][key]


def _update_fal_knobs(group, wf):
    """Show only the picked model's settings (and only the ones its sub-model uses); cost line; scale greyed
    for a fixed-scale model."""
    try:
        key, model = _fal_model(group, wf)
    except (KeyError, ValueError, NameError, TypeError):
        return
    for spec in wf.get("knobs", []):
        name = "wf_" + spec["name"]
        if "models" in spec and name in group.knobs():
            group[name].setVisible(key in spec["models"] and _fal_when(group, wf, spec))
    if "wf_scale" in group.knobs():
        group["wf_scale"].setEnabled(bool(model.get("scale")))
    if "cg_fal_cost" in group.knobs():
        group["cg_fal_cost"].setValue(model.get("price", ""))
    if "wf_highlights" in group.knobs():
        group["wf_highlights"].setEnabled(not _cm_off(group))


def _fal_arguments(group, wf, key, model, notes):
    """The endpoint's input (without image_url): fixed values, the scale, then the picked model's knobs."""
    args = dict(model.get("fixed", {}))
    sc = model.get("scale")
    if sc and "wf_scale" in group.knobs():
        want = float(group["wf_scale"].value())
        got = max(float(sc["min"]), min(float(sc["max"]), want))
        if got != want:
            notes.append("scale {:g} -> {:g} ({}'s range is {:g}-{:g})".format(want, got, model["label"],
                                                                         sc["min"], sc["max"]))
        args[sc["arg"]] = got
    elif not sc:
        notes.append("{}: fixed scale".format(model["label"]))
    for spec in wf.get("knobs", []):
        if key not in spec.get("models", []) or not spec.get("arg") or not _fal_when(group, wf, spec):
            continue
        val = _fal_value(group, spec)
        if "omit" in spec and val == spec["omit"]:
            continue
        if "auto_below" in spec and isinstance(val, (int, float)) and val < spec["auto_below"]:
            continue                                     # -1 = let the model decide: not sent
        args[spec["arg"]] = val
    return args


def _fal_check_limits(model, path, w, h):
    lim = model.get("limits", {})
    name = model["label"]
    if lim.get("min_side") and min(w, h) < lim["min_side"]:
        raise _Abort("{} needs at least {} px a side; this frame is {}x{}".format(name, lim["min_side"], w, h))
    if lim.get("max_mp") and w * h / 1e6 > lim["max_mp"]:
        raise _Abort("{} takes at most {:g} megapixels; this frame is {}x{} ({:.1f} MP). Crop it, or pick another "
                     "model.".format(name, lim["max_mp"], w, h, w * h / 1e6))
    size = os.path.getsize(path)
    if lim.get("max_mb") and size > lim["max_mb"] * 1024 * 1024:
        raise _Abort("{} takes files up to {} MB; the PNG is {:.0f} MB. Crop it, or pick another "
                     "model.".format(name, lim["max_mb"], size / 1048576.0))


def _render_fal(group, wait=False):
    try:
        job = _prepare_fal(group)
    except _Abort as e:
        _clear_unsent(group)
        if str(e):
            _set_status(group, "not sent: " + str(e))
            if nuke.GUI:
                nuke.message("{}:\n\n{}".format(group.name(), e))
        return None
    except fal.FalError as e:
        _set_status(group, "fal error: {}".format(e))
        _set_state(group, "failed")
        if nuke.GUI:
            nuke.message("{} - fal error:\n\n{}".format(group.name(), e))
        return None
    if wait:
        _poll_fal(job, in_main=True)
        return job
    threading.Thread(target=_poll_fal, args=(job,), daemon=True).start()
    return job


def _prepare_fal(group):
    wf = workflows()[group["cg_workflow"].value()]
    if group.fullName() in _jobs:
        raise _Abort("a render is already running - Cancel it first")
    if group.input(0) is None:
        raise _Abort("nothing connected to the input")
    fal.key()                                             # no key: say how to set it before anything is rendered
    frame = int(group["cg_frame"].value())

    # naming: <Name>_<gizmo>; a plain Read with no Name uses the plate's file name
    typed = _clean_name(_knob_value(group["cg_name"]))
    read = _direct_read(group)
    base = typed or (plate_name(_read_path(read)) if read is not None else "")
    if not base:
        raise _Abort("fill in 'Name' at the top - it is needed when the input is not a plain Read")
    stem = "{}_{}".format(base, wf["suffix"])
    out_root = _output_root(group)
    if not out_root:
        raise _Abort("no output root: set the project directory, save the script, or type a path in "
                     "'output root'")
    version = int(group["cg_version"].value())
    src_version = int(group["cg_src_version"].value())
    key, model = _fal_model(group, wf)
    notes = [_cm_mismatch(group)] if _cm_mismatch(group) else []

    # highlights: the transform the PNG is written with - and read back through
    write = group.node("SourceWrite")
    write["raw"].setValue(False)
    cm_off = _cm_off(group)
    roll = not cm_off and ("wf_highlights" not in group.knobs() or
                           _fal_value(group, _fal_spec(wf, "highlights")) == "roll off")
    if cm_off and read is not None and read["raw"].value():
        write["raw"].setValue(True)                       # colour management off + raw Read: pixels untouched
        send_cs, tag = "raw", "raw"
        notes.append("colour management off: sent raw")
    elif roll and _set_colorspace(write["colorspace"], ["Output - sRGB"]):
        send_cs, tag = "Output - sRGB", "outsrgb"
    else:
        if roll:
            notes.append("no ACES 1.x 'Output - sRGB' in Nuke's config: highlights clipped")
        elif cm_off:
            notes.append("colour management off: plain sRGB")
        if not _set_colorspace(write["colorspace"], _srgb_names()):
            raise _Abort("no sRGB colorspace in Nuke's OCIO config")
        send_cs, tag = "sRGB", "srgb"

    # source: sources/<stem>/<stem>_Source_<tag>_v###.####.png, rendered only if it isn't on disk yet
    src_path = "{}/sources/{}/{}_Source_{}_v{:03d}.%04d.png".format(out_root, stem, stem, tag, src_version)
    crop = ""
    if group.node("SourceCrop") is not None:
        crop = _prepare_source_crop(group, src_path, frame, _crop_on(group))
    if os.path.isfile(src_path % frame):
        notes.append("source v{:03d} reused".format(src_version))
    else:
        os.makedirs(os.path.dirname(src_path), exist_ok=True)
        _full_frame(group, write)
        _render_source(group, src_path, [frame], "SourceWrite")
        notes.append("source v{:03d} rendered".format(src_version))
        if crop:
            _save_source_crop(src_path, crop)
    if crop:
        notes.append("crop {}".format(_crop_text(crop)))
    src_file = src_path % frame
    w, h = fal.png_size(src_file)
    _fal_check_limits(model, src_file, w, h)
    args = _fal_arguments(group, wf, key, model, notes)

    # output: outputs/<stem>/<stem>_<tag>_v###.####.png + a .json record of the request
    out_dir = "{}/outputs/{}".format(out_root, stem)
    result = "{}/{}_{}_v{:03d}.%04d.png".format(out_dir, stem, tag, version)
    first_file = result % frame
    if os.name == "nt" and len(os.path.abspath(first_file)) > MAX_PATH:
        raise _Abort("the output path is {} characters, over Windows' {} - use a shorter Name or a shorter "
                     "project folder: {}".format(len(os.path.abspath(first_file)), MAX_PATH, first_file))
    if os.path.isfile(first_file) and nuke.GUI and not nuke.ask(
            "The OUTPUT of this version already exists:\n{}\n\nOverwrite it?\n\n"
            "(No = nothing is sent. To keep it and render a new one, press 'Version up output' first.)".format(
                first_file)):
        raise _Abort("")

    _set_state(group, "rendering")
    _set_status(group, "uploading {} ({}x{})...".format(os.path.basename(src_file), w, h))
    args["image_url"] = fal.upload(src_file)
    handles = fal.submit(model["endpoint"], args)          # the paid step
    record = "{}/{}_{}_v{:03d}.json".format(out_dir, stem, tag, version)
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"model": model["label"], "endpoint": model["endpoint"], "arguments": args,
                       "price": model.get("price", ""), "request_id": handles["request_id"],
                       "source": src_file, "source_size": [w, h], "frame": frame, "highlights": send_cs,
                       "crop": crop, "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2)
    except OSError as e:
        nuke.tprint("[FalGizmos] {}: request record not saved: {}".format(group.name(), e))
    timeout = 60 * int(group["wf_timeout"].value()) if "wf_timeout" in group.knobs() else 900
    job = {"group": group.fullName(), "kind": "fal", "endpoint": model["endpoint"], "model": model["label"],
           "handles": handles, "record": record, "result": result, "first": frame, "last": frame,
           "colorspace": send_cs, "started": time.time(), "timeout": timeout, "deadline": time.time() + timeout,
           "notes": "; ".join(notes), "crop": crop, "offset": ""}
    _jobs[group.fullName()] = job
    _save_job(group, job)
    group["cg_prompt_id"].setValue(handles["request_id"])
    _set_state(group, "queued")
    _set_status(group, "sent to fal ({}) - frame {}{}".format(model["label"], frame,
                                                             " - " + job["notes"] if job["notes"] else ""))
    return job


def _poll_fal(job, in_main=False):
    def ui(fn, *args):
        if in_main or not nuke.GUI:
            fn(*args)
        else:
            nuke.executeInMainThread(fn, args)

    no_contact_since = None
    try:
        while True:
            if job.get("cancelled"):
                ui(_finish, job, "cancelled")
                return
            if time.time() > job.get("deadline", job["started"] + job.get("timeout", 900)):
                try:
                    fal.cancel(job["handles"].get("cancel_url"))
                except fal.FalError:
                    pass
                ui(_finish, job, "no result after {} min - the request was cancelled (raise 'timeout' under "
                                 "advanced)".format(job.get("timeout", 900) // 60))
                return
            try:
                state, text = fal.status(job["handles"]["status_url"])
            except fal.FalJobError as e:
                ui(_finish, job, "{} failed: {}".format(job.get("model", "fal"), e))
                return
            except fal.FalError as e:
                if e.code and 400 <= e.code < 500 and e.code not in (408, 429):
                    ui(_finish, job, str(e))                  # bad key, gone request...: waiting won't help
                    return
                no_contact_since = no_contact_since or time.time()
                waited = int(time.time() - no_contact_since)
                if waited >= NO_CONTACT_SECONDS:
                    ui(_state_by_name, job, "no contact")
                    ui(_status_by_name, job, "no contact with fal for {} min, stopped watching. Reopen the script "
                                             "or render again.".format(waited // 60))
                    return
                if waited >= 10:
                    ui(_state_by_name, job, "no contact")
                    ui(_status_by_name, job, "no reply from fal for {}s, still trying...".format(waited))
                time.sleep(FAL_POLL_SECONDS)
                continue
            no_contact_since = None
            elapsed = int(time.time() - job["started"])
            if state == "IN_QUEUE":
                ui(_state_by_name, job, "queued")
                ui(_status_by_name, job, "queued at fal ({}) {}s".format(text, elapsed))
            elif state == "IN_PROGRESS":
                ui(_state_by_name, job, "rendering")
                ui(_status_by_name, job, "{} on fal{} {}s".format(job.get("model", "rendering"),
                                                                ": " + text if text else "", elapsed))
            elif state == "COMPLETED":
                ui(_status_by_name, job, "downloading the result...")
                _fal_fetch(job)
                ui(_finish, job, None, None)
                return
            time.sleep(FAL_POLL_SECONDS)
    except Exception as e:                                 # fal errors, a full disk...: never leave it 'rendering'
        ui(_finish, job, str(e))
    finally:
        _jobs.pop(job["group"], None)


def _fal_fetch(job):
    """Download the result image to the output path (a JPEG answer is kept as .jpg) and note it in the record."""
    res = fal.result(job["handles"]["response_url"])
    urls = fal.image_urls(res)
    if not urls:
        raise fal.FalError("the result has no image (keys: {})".format(", ".join(res) if isinstance(res, dict)
                                                                          else type(res).__name__))
    path = job["result"] % job["first"]
    fal.download(urls[0], path)
    with open(path, "rb") as f:
        head = f.read(12)
    if head[:3] == b"\xff\xd8\xff":                       # asked for PNG, got JPEG: keep the right extension
        jpg = path[:-4] + ".jpg"
        os.replace(path, jpg)
        job["result"] = job["result"][:-4] + ".jpg"
    elif head[:8] != b"\x89PNG\r\n\x1a\n":
        raise fal.FalError("fal returned an image Nuke may not read (not PNG or JPEG): {}".format(path))
    try:
        with open(job["record"], encoding="utf-8") as f:
            rec = json.load(f)
        rec.update({"result": job["result"] % job["first"], "result_url": urls[0],
                    "seconds": int(time.time() - job["started"])})
        with open(job["record"], "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
    except (OSError, ValueError, KeyError):
        pass


def _resume_fal(node):
    """onScriptLoad: watch a fal request again (finished ones are downloaded and brought in as usual)."""
    try:
        job = json.loads(_knob_value(node["cg_job"])) if "cg_job" in node.knobs() else None
    except ValueError:
        job = None
    if not job or not (job.get("handles") or {}).get("status_url"):
        _set_status(node, "can't pick the fal request back up - render again")
        _set_state(node, "failed")
        return
    job["group"] = node.fullName()
    job["deadline"] = time.time() + job.get("timeout", 900)
    _jobs[node.fullName()] = job
    _set_status(node, "picking the fal request back up after Nuke was closed...")
    threading.Thread(target=_poll_fal, args=(job,), daemon=True).start()


def _cancel_fal(group):
    job = _jobs.get(group.fullName())
    if job is None and "cg_job" in group.knobs() and group["cg_job"].value():
        try:
            job = json.loads(_knob_value(group["cg_job"]))
        except ValueError:
            job = None
    if not job:
        return
    job["cancelled"] = True
    try:
        fal.cancel((job.get("handles") or {}).get("cancel_url"))
        _set_status(group, "cancelled")
    except fal.FalError as e:
        _set_status(group, "cancel sent, fal answered: {}".format(e))
    _set_state(group, "cancelled")
