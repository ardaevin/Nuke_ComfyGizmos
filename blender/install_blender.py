"""Install the Comfy Gizmos Addon for Blender (replacing the previous copy).

    python blender/install_blender.py [addons_dir]     default: the newest Blender's scripts/addons

Then enable "Comfy Gizmos Addon" in Preferences > Add-ons. The add-on gets its own copy of the parts it shares with
the Nuke gizmos (comfygizmos/models.PORTABLE: HTTP client, colorspace names, model tiers, workflows) in a
'shared' sub-package. The installer window (install.bat) calls install() when this folder is present."""
import glob
import importlib.util
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PKG = os.path.join(REPO, "comfygizmos")
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")
LABEL = "Also install the Blender add-on (newest Blender; then enable Comfy Gizmos Addon in Preferences > Add-ons)"


def _portable():
    """The shared file list, from the Nuke package itself, so a new shared module is picked up here too."""
    spec = importlib.util.spec_from_file_location("comfygizmos_models", os.path.join(PKG, "models.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.PORTABLE


def newest_addons_dir():
    if sys.platform.startswith("win"):
        base = os.path.join(os.environ.get("APPDATA", ""), "Blender Foundation", "Blender")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/Blender")
    else:
        base = os.path.expanduser("~/.config/blender")
    versions = [v for v in glob.glob(os.path.join(base, "*")) if re.match(r"^\d+\.\d+$", os.path.basename(v))]
    if not versions:
        raise RuntimeError("no Blender user folder found under {} - pass the addons folder".format(base))
    newest = max(versions, key=lambda v: tuple(int(x) for x in os.path.basename(v).split(".")))
    return os.path.join(newest, "scripts", "addons")


def install(target=None):
    """Returns the installed add-on folder."""
    target = target or newest_addons_dir()
    dst = os.path.join(target, "comfygizmos_blender")
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(os.path.join(HERE, "comfygizmos_blender"), dst, ignore=IGNORE)
    shared = os.path.join(dst, "shared")
    os.makedirs(shared)
    with open(os.path.join(shared, "__init__.py"), "w") as f:
        f.write('"""Copied from comfygizmos by install_blender.py - edit the originals."""\n')
    for name in _portable():
        src = os.path.join(PKG, name)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(shared, name), ignore=IGNORE)
        else:
            shutil.copy2(src, shared)
    return dst


if __name__ == "__main__":
    try:
        print("installed:", install(sys.argv[1] if len(sys.argv) > 1 else None))
    except RuntimeError as e:
        sys.exit(str(e))
