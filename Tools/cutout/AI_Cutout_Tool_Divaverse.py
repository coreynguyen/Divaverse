"""
AI_Cutout_Tool_Divaverse.py - multi-engine background removal for images, image sequences and video
────────────────────────────────────────────────────────────────────────────────────────────────────
Drop PNG / JPG / WEBP / BMP / TIFF images, folders, videos or .mng containers on the window (or add
them with the buttons); each is cut out and written to the output folder as a transparent PNG (or
composited onto a chroma colour).

Engines (install what you want to use; missing ones are shown as unavailable):
  rembg           pip install rembg[gpu]   (or rembg + onnxruntime for CPU)
                  models are listed from the installed rembg: bria-rmbg, birefnet-general/-lite/
                  -portrait/-dis/-hrsod/-massive/-dynamic, isnet-anime, isnet-general-use, u2net...
  birefnet        pip install torch torchvision transformers timm kornia einops
                  BiRefNet (MIT) loaded from Hugging Face: General / HR / Lite / Lite-2K / Matting /
                  Portrait / Dynamic, plus BRIA RMBG-2.0 (same architecture; NON-COMMERCIAL licence,
                  gated: accept the terms on Hugging Face and `huggingface-cli login` first)
  transparent_bg  pip install transparent-background
  corridorkey     CorridorKey 2.0 by Corridor Digital, for pictures on a GREEN or BLUE background. Installed
                  by Setup into its own folder with its own Python; nothing of it ships with this tool.
  modnet          MODNet repo + checkpoint (PyTorch); portrait matting, good on video

Setup:            the Setup button in the window picks which Python to use and installs all of the above.
                  A double-click may start the Microsoft Store Python; the tool then switches to a
                  regular install when one has the packages it needs (--this-python disables that).
Drag & drop:      pip install tkinterdnd2   (optional; on Windows a built-in ctypes hook is used
                  when it is not installed)

Usage:
  python AI_Cutout_Tool_Divaverse.py [paths...]                 GUI (paths are queued)
  python AI_Cutout_Tool_Divaverse.py --headless a.png b.jpg --output out --engine rembg --model bria-rmbg
  python AI_Cutout_Tool_Divaverse.py --headless --source clip.mp4 --engine modnet
  python AI_Cutout_Tool_Divaverse.py --list-models
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
import zlib
from dataclasses import dataclass, asdict
from enum import IntEnum
from pathlib import Path

# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  PYTHON ENVIRONMENT  (stdlib only: runs before numpy/cv2/torch so pip can replace any of them)
# ══════════════════════════════════════════════════════════════════════════════════════════════════
# Kept outside %APPDATA% on purpose: Microsoft Store Python redirects AppData writes to a private
# per-package copy, so two installs would silently use different settings.
STATE_DIR = Path(os.path.expanduser("~")) / ".divaverse"
PYTHON_CHOICE = STATE_DIR / "cutout_python.json"
CORE_MODULES = {"numpy": "numpy", "PIL": "pillow", "cv2": "opencv-python"}


def is_store_python(exe: str) -> bool:
    e = exe.replace("/", "\\").lower()
    return "\\windowsapps\\" in e or "pythonsoftwarefoundation" in e


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def console_python(exe: str) -> str:
    """pythonw.exe -> the python.exe beside it (pip output and errors need a console)."""
    head, tail = os.path.split(exe)
    if tail.lower() == "pythonw.exe" and os.path.isfile(os.path.join(head, "python.exe")):
        return os.path.join(head, "python.exe")
    return exe


def find_pythons() -> list:
    """Every python.exe on this PC: the running one, PEP 514 registry entries, the per-user install
    folder, the script's own folder and Microsoft Store aliases. The Store install is listed once."""
    found = [console_python(sys.executable)]
    if sys.platform == "win32":
        import glob
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, r"Software\Python\PythonCore") as core:
                    for i in range(winreg.QueryInfoKey(core)[0]):
                        try:
                            with winreg.OpenKey(core, winreg.EnumKey(core, i) + r"\InstallPath") as k:
                                found.append(os.path.join(winreg.QueryValueEx(k, "")[0], "python.exe"))
                        except OSError:
                            pass
            except OSError:
                pass
        local = os.environ.get("LOCALAPPDATA", "")
        found += glob.glob(os.path.join(local, "Programs", "Python", "Python3*", "python.exe"))
        found += glob.glob(os.path.join(local, "Microsoft", "WindowsApps", "PythonSoftwareFoundation.*", "python.exe"))
        found.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "python.exe"))
    out, seen = [], set()
    for p in found:
        ver = re.search(r"Python\.(3\.\d+)", p)
        key = f"store{ver.group(1)}" if ver and is_store_python(p) else os.path.normcase(os.path.abspath(p))
        # lexists: Store aliases are reparse points that os.path.isfile() may reject
        if key not in seen and os.path.lexists(p):
            seen.add(key)
            out.append(p)
    return out


_PROBE = r"""
import json, sys, importlib.util as u
from importlib import metadata as m
v = {}
for d in ("numpy","pillow","opencv-python","opencv-python-headless","rembg","onnxruntime","onnxruntime-gpu",
          "onnxruntime-directml","torch","torchvision","transformers","transparent-background"):
    try: v[d] = m.version(d)
    except Exception: pass
print("@@" + json.dumps({"version": sys.version.split()[0], "packages": v,
      "core": all(u.find_spec(x) for x in ("numpy","PIL","cv2","tkinter"))}))
"""


def probe_python(exe: str) -> dict:
    """Version and installed packages of another interpreter ({} when it cannot be run)."""
    try:
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        r = subprocess.run([exe, "-c", _PROBE], capture_output=True, text=True, timeout=30, creationflags=flags,
                           cwd=os.path.expanduser("~"), stdin=subprocess.DEVNULL)
        line = next(ln for ln in r.stdout.splitlines() if ln.startswith("@@"))
        return json.loads(line[2:])
    except Exception:
        return {}


def read_python_choice() -> str:
    try:
        exe = json.loads(PYTHON_CHOICE.read_text(encoding="utf-8")).get("python", "")
        return exe if exe and os.path.lexists(exe) else ""
    except Exception:
        return ""


def write_python_choice(exe: str):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PYTHON_CHOICE.write_text(json.dumps({"python": exe}, indent=2), encoding="utf-8")


def pick_python(current: str, choice: str, pythons: list, probe=probe_python) -> str:
    """Interpreter this run should use. An explicit choice wins; otherwise a Store Python (what a
    double-click usually starts) hands over to a regular install that can open the window."""
    if choice:
        return choice
    if is_store_python(current):
        for p in pythons:
            if not is_store_python(p) and probe(p).get("core"):
                return p
    return current


def installed_dists() -> dict:
    from importlib import metadata
    out = {}
    for d in ("onnxruntime", "onnxruntime-gpu", "onnxruntime-directml", "rembg", "torch", "torchvision",
              "transparent-background", "transformers"):
        try:
            out[d] = metadata.version(d)
        except metadata.PackageNotFoundError:
            pass
    return out


def torch_lib_dir() -> str:
    spec = importlib.util.find_spec("torch")
    return os.path.join(os.path.dirname(spec.origin), "lib") if spec and spec.origin else ""


COMPONENTS = {
    "core": "Pillow, NumPy, OpenCV",
    "rembg_gpu": "rembg with NVIDIA GPU support",
    "torch": "PyTorch with CUDA",
    "transparent_bg": "transparent-background (InSPyReNet)",
    "birefnet": "BiRefNet / RMBG-2.0",
    "corridorkey": "CorridorKey 2.0 (green / blue screen)",
}


def pip_steps(name: str, dists: dict, has_cudnn9: bool, py=sys.version_info) -> list:
    """pip argument lists that install or repair one component."""
    if name == "core":
        return [["install", *CORE_MODULES.values()]]
    if name == "rembg_gpu":
        steps = []
        # these packages all own the same 'onnxruntime' folder: remove every one before reinstalling
        if any(d in dists for d in ("onnxruntime", "onnxruntime-directml")):
            steps.append(["uninstall", "-y", *[d for d in dists if d.startswith("onnxruntime")]])
        # 1.21+ : CUDA 12 / cuDNN 9 (the DLLs PyTorch 2.4+ cu12x ships) and has preload_dlls().
        # Without a matching torch the [cuda,cudnn] extras bring NVIDIA's own DLL wheels.
        spec = "onnxruntime-gpu" + ("" if has_cudnn9 else "[cuda,cudnn]")
        spec += ">=1.21,<1.24" if tuple(py[:2]) < (3, 14) else ""
        steps.append(["install", "--upgrade", spec] + ([] if "rembg" in dists else ["rembg"]))
        return steps
    if name == "torch":
        return [["install", "--upgrade", "--force-reinstall", "torch", "torchvision",
                 "--index-url", "https://download.pytorch.org/whl/cu128"]]
    if name == "transparent_bg":
        return [["install", "transparent-background"]]
    if name == "birefnet":
        return [["install", "transformers<5", "timm", "kornia", "einops"]]
    raise ValueError(name)


CK_WORKER = r'''"""Divaverse cutout tool: keeps CorridorKey 2.0 (https://github.com/nikopueringer/CorridorKey2.0) loaded and
keys single images. Runs in CorridorKey's own Python. One JSON request per stdin line, one JSON reply per
stdout line; images travel as .npy files. Ends when stdin closes."""
import json
import os
import sys
import traceback

replies = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
os.dup2(2, 1)  # everything the libraries print goes to stderr (shown in the tool's log)
sys.stdout = sys.stderr
os.environ["HF_HUB_OFFLINE"] = os.environ["TRANSFORMERS_OFFLINE"] = "1"
sys.path.insert(0, sys.argv[1])

import numpy as np
import torch
import torch.nn.functional as F
from corridorkey import runtime as rt
from corridorkey.video_io import ceil_to_multiple, preprocess_video_frame_views


class Keyer:
    def __init__(self, package_root):
        if not torch.cuda.is_available():
            raise RuntimeError("CorridorKey needs an NVIDIA GPU, and its PyTorch cannot see one. Update the NVIDIA driver.")
        self.model = rt.load_model(rt.RuntimePaths.from_package(package_root), device="cuda")
        self.low_vram = False
        self.parts = ("foundations", "stage1", "stage2")

    def place(self, *wanted):
        for name in self.parts:
            part = getattr(self.model, name)
            part.cuda() if name in wanted or not self.low_vram else part.cpu()
        if self.low_vram:
            torch.cuda.empty_cache()

    def key(self, bgr):
        try:
            return self._key(bgr)
        except torch.OutOfMemoryError:
            if self.low_vram:
                raise
            print("[corridorkey] out of video memory; retrying in low-memory mode")
        self.low_vram = True
        torch.cuda.empty_cache()
        rt.configure_low_vram_inference(self.model, rt.InferenceConfig(low_vram=True))
        return self._key(bgr)

    @torch.no_grad()
    def _key(self, bgr):
        """Same steps as corridorkey.runtime.run_inference for a one-frame clip without a hint."""
        m, (h, w) = self.model, bgr.shape[:2]
        H, W = ceil_to_multiple(h, 128), ceil_to_multiple(w, 128)
        left, top = (W - w) // 2, (H - h) // 2
        meta = {"shape_hw": (H, W), "model_native_hw": (h, w), "output_hw": (h, w),
                "pad": (left, W - w - left, top, H - h - top)}
        rgb, display, _ = preprocess_video_frame_views(bgr, meta, need_model=True)
        rgb, display = rgb[None, None].cuda(), display[None, None].cuda()
        auto = lambda: torch.autocast("cuda", dtype=torch.bfloat16)

        self.place("foundations")
        f = m.foundations
        motion = None
        if f.rvm is not None:
            small = F.interpolate(display[0].float(), size=(H // 4, W // 4), mode="bilinear", align_corners=False)
            with auto():
                motion, _ = f.rvm(small[None].clamp(0, 1), state=None)
            stat = lambda t: t.view(1, 1, -1, 1, 1).float()
            motion = (motion.float() - stat(f.rvm_mean)) / stat(f.rvm_std).clamp(min=1e-6)
            motion = motion.half().float()  # their pipeline stores these features as float16
        radio, moge = rt._build_foundation_inputs(display)
        with auto():
            feats = f(rgb_cradio=radio[0], rgb_moge=moge[0])
        radio = feats["cradio"][None] if "cradio" in feats else None

        self.place("stage1")
        hint = torch.zeros(1, 1, 1, H, W, dtype=torch.bfloat16, device=rgb.device)
        quality = torch.full((1, 1), -1.0, dtype=torch.bfloat16, device=rgb.device)  # "find the subject yourself"
        with auto():
            baton = m.stage1(rgb, hint, feats["moge"][None], cradio_feat=radio, rvm_feat=motion, t_stride=1.0,
                             hint_quality=quality)["baton"].float().half().float()
        del feats, radio, moge, motion, hint

        self.place("stage2")
        with auto():
            logits = m.stage2(rgb, baton)
        logits = logits[0] if isinstance(logits, tuple) else logits
        out = rt._render_predictions_torch(meta, {"alpha", "fg"}, None, logits[0])
        return np.dstack([out["fg"][0], out["alpha"][0][..., :1]])  # uint16 B, G, R, straight alpha


def main():
    try:
        keyer = Keyer(sys.argv[1])
        replies.write(json.dumps({"ok": True, "gpu": torch.cuda.get_device_name(0)}) + "\n")
    except BaseException as e:
        traceback.print_exc()
        replies.write(json.dumps({"ok": False, "error": str(e) or type(e).__name__}) + "\n")
        return 1
    if "--test" in sys.argv:  # a grey disc on green: proves model, weights and GPU work together
        import time
        img = np.full((512, 512, 3), (64, 177, 0), np.uint8)
        yy, xx = np.mgrid[0:512, 0:512]
        img[np.hypot(yy - 256, xx - 256) < 120] = 128
        t0 = time.time()
        alpha = keyer.key(img)[..., 3] / 65535
        good = alpha[256, 256] > 0.9 and alpha[20, 20] < 0.1
        print(f"CorridorKey test: {'OK' if good else 'UNEXPECTED RESULT'}  subject {alpha[256, 256]:.2f}, "
              f"background {alpha[20, 20]:.2f}, {time.time() - t0:.1f} s on {torch.cuda.get_device_name(0)}")
        return 0 if good else 1
    for line in sys.stdin:
        try:
            req = json.loads(line)
            np.save(req["output"], keyer.key(np.load(req["input"])))
            replies.write(json.dumps({"ok": True}) + "\n")
        except Exception as e:
            traceback.print_exc()
            replies.write(json.dumps({"ok": False, "error": str(e) or type(e).__name__}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

# CorridorKey needs Python 3.11+ and its own torch, so it lives apart from this tool's Python. The commit
# is pinned because the worker calls functions inside it.
CK_COMMIT = "485f5e9ab759ead6138cc990776184b59d6ea971"
CK_ZIP = f"https://codeload.github.com/nikopueringer/CorridorKey2.0/zip/{CK_COMMIT}"
CK_UTILS3D = "https://github.com/EasternJournalist/utils3d/archive/83bfa5bda008803f6521ce9547f94023b8afeddd.zip"
CK_TORCH = ["torch==2.9.1", "torchvision==0.24.1", "--index-url", "https://download.pytorch.org/whl/cu128"]
CK_TERMS = ("CorridorKey 2.0 is made by Corridor Digital and downloaded from them, not part of this tool.\n\n"
            "- Free to use, also for commercial images. What you make with it is yours.\n"
            "- You may not sell it, charge for access to it, or offer it as a paid service.\n"
            "- Companies with over US$20 million revenue need a paid seat.\n"
            "- It also downloads models from NVIDIA, Microsoft and Google under their own licences.\n\n"
            "Full terms: github.com/nikopueringer/CorridorKey2.0 (LICENSE)")


def ck_dir() -> Path:
    return STATE_DIR / "corridorkey2"


def ck_python() -> Path:
    return ck_dir() / "venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def ck_installed() -> bool:
    try:
        done = json.loads((ck_dir() / "installed.json").read_text(encoding="utf-8"))
        return done.get("commit") == CK_COMMIT and ck_python().exists()
    except Exception:
        return False


def ck_write_worker() -> Path:
    path = ck_dir() / "worker.py"
    if not path.exists() or path.read_text(encoding="utf-8") != CK_WORKER:
        path.write_text(CK_WORKER, encoding="utf-8")
    return path


def install_corridorkey() -> int:
    """Download CorridorKey, a private Python, its packages and models. Safe to run again after a failure:
    finished downloads are kept."""
    import shutil
    import urllib.request
    import zipfile
    root = ck_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / "installed.json").unlink(missing_ok=True)
    free = shutil.disk_usage(root).free / 2**30
    print(f"Folder : {root}  ({free:.0f} GB free)\n\n{CK_TERMS}\n")
    if free < 20:
        print("This needs about 20 GB of free space while installing.")
        return 1

    def step(title, cmd, **env):
        print(f"\n== {title}\n> {subprocess.list2cmdline([str(c) for c in cmd])}\n", flush=True)
        return subprocess.call([str(c) for c in cmd], env={**os.environ, **env})

    src = root / "src"
    if not (src / ".commit").exists() or (src / ".commit").read_text() != CK_COMMIT:
        print("== CorridorKey source", flush=True)
        part, tmp = root / "src.zip", root / "src_new"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            urllib.request.urlretrieve(CK_ZIP, part)
            with zipfile.ZipFile(part) as z:
                z.extractall(tmp)
        except Exception as e:
            print(f"Download failed: {e}")
            return 1
        new = next(tmp.iterdir())
        if not (new / "corridorkey" / "runtime.py").is_file():
            print("The download does not look like CorridorKey.")
            return 1
        for keep in ("weights", "vfms"):  # models already downloaded for an earlier version
            if (src / keep).is_dir():
                shutil.copytree(src / keep, new / keep, dirs_exist_ok=True, copy_function=shutil.move)
        shutil.rmtree(src, ignore_errors=True)
        shutil.move(str(new), str(src))
        shutil.rmtree(tmp, ignore_errors=True)
        part.unlink()
        (src / ".commit").write_text(CK_COMMIT)

    # uv fetches Python 3.12 and installs packages; everything it writes stays inside `root`
    tools = root / "tools"
    if step("Installer", [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "--target", tools, "uv"]):
        return 1
    uv = next((p for p in (tools / "bin" / "uv.exe", tools / "Scripts" / "uv.exe", tools / "bin" / "uv") if p.exists()), None)
    if uv is None:
        print("uv was not installed where expected.")
        return 1
    env = {"UV_PYTHON_INSTALL_DIR": str(root / "python"), "UV_CACHE_DIR": str(root / "cache"), "UV_LINK_MODE": "copy",
           "HF_HOME": str(root / "hf"), "HF_HUB_DISABLE_SYMLINKS_WARNING": "1", "PYTHONUTF8": "1", "PYTHONPATH": "", "PYTHONHOME": ""}
    env = {k: v for k, v in env.items() if v}
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):  # would leak the other Pythons into this one
        os.environ.pop(name, None)
    if not ck_python().exists() and step("Python 3.12 (private copy)", [uv, "venv", "--python", "3.12", root / "venv"], **env):
        return 1
    if step("PyTorch for NVIDIA GPUs (about 3 GB)", [uv, "pip", "install", "--python", ck_python(), *CK_TORCH], **env):
        return 1
    reqs = root / "requirements.txt"  # utils3d from a zip, so git is not needed
    lines = (src / "requirements.txt").read_text(encoding="utf-8").splitlines()
    reqs.write_text("\n".join(f"utils3d @ {CK_UTILS3D}" if ln.startswith("utils3d") else ln for ln in lines
                              if ln.strip()) + "\n", encoding="utf-8")
    if step("Other packages", [uv, "pip", "install", "--python", ck_python(), "-r", reqs], **env):
        return 1
    if step("Models (about 5 GB)", [ck_python(), src / "scripts" / "download_weights.py"], **env):
        return 1
    if step("Test on your GPU", [ck_python(), ck_write_worker(), src, "--test"], **env):
        print("\nEverything was downloaded, but the test failed. The messages above say why.")
        return 1
    (root / "installed.json").write_text(json.dumps({"commit": CK_COMMIT}), encoding="utf-8")
    shutil.rmtree(root / "cache", ignore_errors=True)
    print("\nCorridorKey is ready. Pick it under Method.")
    return 0


def run_repair(name: str) -> int:
    """Runs in its own console with the GUI closed (Windows cannot replace DLLs that are in use)."""
    import tempfile
    if name == "corridorkey":
        return install_corridorkey()
    dists = installed_dists()
    lib = torch_lib_dir()
    has9 = bool(lib) and os.path.isfile(os.path.join(lib, "cudnn64_9.dll"))
    print(f"Python : {sys.executable}\nInstall: {COMPONENTS[name]}\n")
    extra = []
    if name != "torch":  # never let a dependency swap the CUDA torch build for the CPU one
        pins = [f"{d}=={dists[d]}" for d in ("torch", "torchvision") if d in dists]
        if pins:
            f = Path(tempfile.gettempdir()) / "divaverse_cutout_constraints.txt"
            f.write_text("\n".join(pins), encoding="utf-8")
            extra = ["-c", str(f)]
    for step in pip_steps(name, dists, has9):
        cmd = [sys.executable, "-m", "pip", *step, *(extra if step[0] == "install" else [])]
        print("> " + subprocess.list2cmdline(cmd) + "\n", flush=True)
        rc = subprocess.call(cmd)
        if rc:
            print(f"\npip failed with exit code {rc}. The messages above say why.")
            return rc
    if name == "rembg_gpu":
        print("\nChecking the GPU...", flush=True)
        subprocess.call([sys.executable, os.path.abspath(__file__), "--this-python", "--gpu-info"])
    return 0


def launcher_text(exe: str, args: list) -> str:
    line = subprocess.list2cmdline([exe, os.path.abspath(__file__), *args]).replace("%", "%%")
    return f"@echo off\r\nchcp 65001 >nul\r\ntitle Divaverse AI Cutout Tool\r\n{line}\r\nif errorlevel 1 pause\r\n"


def spawn_self(exe: str, *args):
    """Start this script under `exe` in a new console. On Windows Explorer starts it: a direct child of
    Store Python can inherit that package's AppData redirection, and pip would then install into a
    private copy of the other Python's folder instead of the real one."""
    if sys.platform != "win32":
        subprocess.Popen([exe, os.path.abspath(__file__), *args])
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for old in STATE_DIR.glob("launch_*.cmd"):
        try:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass
    cmd = STATE_DIR / f"launch_{os.getpid()}.cmd"
    cmd.write_bytes(launcher_text(exe, list(args)).encode("utf-8"))
    subprocess.Popen(["explorer.exe", str(cmd)])


def bootstrap(argv: list):
    """Handle --repair, choose the interpreter, and check the packages the window itself needs."""
    exe = console_python(sys.executable)
    if argv[:1] == ["--repair"]:
        time.sleep(1.5)  # let the window that launched us finish closing
        rc = run_repair(argv[1])
        try:
            input("\nPress Enter to " + ("open the tool again..." if rc == 0 else "close and open the tool again..."))
        except EOFError:
            pass
        spawn_self(exe, "--this-python")
        sys.exit(0)
    if "--this-python" not in argv:
        choice = read_python_choice()
        target = pick_python(exe, choice, find_pythons() if not choice and is_store_python(exe) else [])
        if not _same_path(target, exe):
            print(f"Started by {exe}\nSwitching to {target}\n", flush=True)
            args = [os.path.abspath(a) if os.path.exists(a) else a for a in argv]  # the new console has another cwd
            cli = {"--headless", "--gpu-info", "--list-models", "--dump-frames", "-h", "--help"} & set(argv)
            try:
                if not cli and sys.platform == "win32":
                    spawn_self(target, *args, "--this-python", "--switched-from", exe)
                    sys.exit(0)
                sys.exit(subprocess.call([target, os.path.abspath(__file__), *argv, "--this-python"]))
            except OSError as e:
                print(f"Could not start it ({e}); continuing with this Python.")
    missing = [pkg for mod, pkg in CORE_MODULES.items() if importlib.util.find_spec(mod) is None]
    if missing:
        print(f"{exe}\nis missing: {', '.join(missing)}")
        if sys.stdin is not None and sys.stdin.isatty():
            if input("Install them into this Python now? [Y/n] ").strip().lower() in ("", "y", "yes"):
                if run_repair("core") == 0:
                    return
                input("Press Enter to close...")
        sys.exit(1)


if __name__ == "__main__":
    bootstrap(sys.argv[1:])

import numpy as np

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    cv2 = None
    HAS_CV2 = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    Image = None
    HAS_PIL = False

APP_NAME = "Divaverse - AI Cutout Tool"

# ── Defaults ──────────────────────────────────────────────────────────────────────────────────────
DEFAULT_MODNET_REPO = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                                   "Programs", "Python", "Python310", "MODNet")
DEFAULT_MODNET_CKPT = os.path.join(DEFAULT_MODNET_REPO, "pretrained", "modnet_photographic_portrait_matting.ckpt")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif", ".webp"}
CONTAINER_EXT = {".mng"}
VIDEO_EXT = {".mp4", ".avi", ".mkv", ".mov", ".webm", ".m4v"}


def _nat_key(path: str):
    name = os.path.basename(path).lower()
    return [int(c) if c.isdigit() else c for c in re.split(r"(\d+)", name)]


def settings_path() -> Path:
    return STATE_DIR / "ai_cutout_tool.json"


def legacy_settings_path() -> Path:
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "Divaverse" / "ai_cutout_tool.json"


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  MNG DEMUXER  (MNG-VLC / MNG-LC subset: embedded PNG datastreams)
# ══════════════════════════════════════════════════════════════════════════════════════════════════
MNG_SIG = b"\x8aMNG\r\n\x1a\n"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
# MNG-level chunks inherited by embedded images that don't define their own; order satisfies the PNG
# chunk-ordering rules when injected after IHDR.
_GLOBAL_INHERIT = ("iCCP", "sRGB", "cHRM", "gAMA", "sBIT", "PLTE", "tRNS", "bKGD", "pHYs")


def _png_chunk(typ: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + typ + data + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF)


def _iter_chunks(buf: bytes, off: int):
    n = len(buf)
    while off + 8 <= n:
        ln = struct.unpack_from(">I", buf, off)[0]
        typ = buf[off + 4:off + 8]
        end = off + 12 + ln
        if end > n:
            raise ValueError(f"truncated chunk {typ!r} at offset {off}")
        yield off, typ.decode("latin1"), buf[off + 8:off + 8 + ln]
        off = end


def mng_extract(data: bytes):
    """Split a MNG datastream into standalone PNG datastreams: ([(png_bytes, (w, h)), ...], (cw, ch)).
    Each IHDR..IEND span is repackaged verbatim with a PNG signature and inherited MNG globals."""
    if not data.startswith(MNG_SIG):
        raise ValueError("not a MNG datastream (bad signature)")
    canvas = (0, 0)
    globals_: dict = {}
    frames = []
    cur = None
    cur_types: set = set()
    cur_dim = (0, 0)
    for off, typ, payload in _iter_chunks(data, 8):
        if typ == "MHDR":
            canvas = struct.unpack_from(">II", payload, 0)
        elif typ == "IHDR":
            if len(payload) < 13:
                raise ValueError(f"bad IHDR at offset {off}")
            cur = [_png_chunk(b"IHDR", payload)]
            cur_types = {"IHDR"}
            cur_dim = struct.unpack_from(">II", payload, 0)
        elif typ == "JHDR":
            raise ValueError(f"JNG (JPEG) frame at offset {off} is not supported")
        elif typ == "DHDR":
            raise ValueError(f"MNG delta-image (DHDR) at offset {off} is not supported")
        elif typ == "IEND":
            if cur is None:
                continue
            inject = b"".join(_png_chunk(t.encode("latin1"), globals_[t])
                              for t in _GLOBAL_INHERIT if t in globals_ and t not in cur_types)
            frames.append((PNG_SIG + cur[0] + inject + b"".join(cur[1:]) + _png_chunk(b"IEND", b""), cur_dim))
            cur = None
        elif cur is not None:
            cur.append(_png_chunk(typ.encode("latin1"), payload))
            cur_types.add(typ)
        elif typ in _GLOBAL_INHERIT:
            if payload:  # zero-length global == cancel that global (MNG 1.0 §10)
                globals_[typ] = payload
            else:
                globals_.pop(typ, None)
    return frames, canvas


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  SOURCE ITEMS  (one frame each: a file on disk, an in-memory MNG frame, or a video frame)
# ══════════════════════════════════════════════════════════════════════════════════════════════════
class SourceItem:
    """One input frame. `name` is used for 'keep names' output (its stem + .png)."""

    def __init__(self, name: str, path: str | None = None, data: bytes | None = None):
        self.name = name
        self.path = path
        self.data = data

    def rgb(self) -> np.ndarray:
        src = self.path if self.data is None else io.BytesIO(self.data)
        with Image.open(src) as im:
            if im.mode in ("RGBA", "LA", "P") and "A" in im.convert("RGBA").getbands():
                im = im.convert("RGBA")
                bg = Image.new("RGBA", im.size, (255, 255, 255, 255))  # flatten existing alpha on white
                im = Image.alpha_composite(bg, im)
            return np.asarray(im.convert("RGB")).copy()

    def __repr__(self):
        return f"<SourceItem {self.name} {'mem' if self.path is None else 'file'}>"


def _mng_items(mng_path: str, log=print) -> list:
    with open(mng_path, "rb") as f:
        frames, canvas = mng_extract(f.read())
    stem = Path(mng_path).stem
    items = []
    for i, (png, dim) in enumerate(frames):
        if canvas != (0, 0) and dim != canvas:
            log(f"[mng] WARN {stem} frame {i + 1}: {dim[0]}x{dim[1]} != canvas {canvas[0]}x{canvas[1]} "
                "(sub-frame placement ignored)")
        items.append(SourceItem(f"{stem}_{i + 1:04d}.png", data=png))
    log(f"[mng] {os.path.basename(mng_path)}: {len(items)} frame(s), canvas {canvas[0]}x{canvas[1]}")
    return items


class VideoFrames:
    """Sequential decoder; frames stay in memory, optional marker stabilization."""

    def __init__(self, filename):
        if not HAS_CV2:
            raise RuntimeError("OpenCV is required for video input")
        self.filename = str(Path(filename).resolve())
        probe = cv2.VideoCapture(self.filename)
        if not probe.isOpened():
            raise RuntimeError("Cannot open video: " + self.filename)
        try:
            self.count = int(probe.get(cv2.CAP_PROP_FRAME_COUNT))
            self.fps = float(probe.get(cv2.CAP_PROP_FPS))
            if self.count < 1:
                self.count = 0
                while probe.grab():
                    self.count += 1
        finally:
            probe.release()
        if self.count < 1:
            raise RuntimeError("No video frames found")
        self.cap = None
        self.next_frame = 0
        self.last_frame = None
        self.tracker = None
        self.stabilize_enabled = False
        self.log = print

    def frame(self, index):
        if index == self.next_frame - 1 and self.last_frame is not None:
            return self.last_frame.copy()
        if self.cap is None or index < self.next_frame:
            if self.cap is not None:
                self.cap.release()
            self.cap = cv2.VideoCapture(self.filename)
            if not self.cap.isOpened():
                raise RuntimeError("Cannot reopen input video")
            self.next_frame = 0
            self.tracker = None
        frame = None
        while self.next_frame <= index:
            ok, frame = self.cap.read()
            if not ok:
                raise RuntimeError(f"Video decode stopped before frame {index + 1}")
            if self.stabilize_enabled:
                if self.tracker is None:
                    self.tracker = MarkerTracker(self.filename, frame, self.log)
                frame = self.tracker.stabilize(frame, self.next_frame)
            self.next_frame += 1
        self.last_frame = frame.copy()
        return frame

    def close(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None


class VideoItem(SourceItem):
    def __init__(self, video: VideoFrames, index: int):
        super().__init__(f"{Path(video.filename).stem}_{index + 1:06d}.png", path=video.filename)
        self.video = video
        self.index = index

    def rgb(self) -> np.ndarray:
        return cv2.cvtColor(self.video.frame(self.index), cv2.COLOR_BGR2RGB)


def source_kind(path: str) -> str:
    if os.path.isdir(path):
        return "folder"
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in CONTAINER_EXT:
        return "mng"
    return ""


def build_items(src: str, log=print) -> list:
    """A source path -> frames: an image, a .mng's frames, a video's frames, or a folder's images and
    expanded .mng containers (natural sort; videos inside folders are not expanded)."""
    kind = source_kind(src)
    if kind == "image":
        return [SourceItem(os.path.basename(src), path=src)]
    if kind == "mng":
        return _mng_items(src, log)
    if kind == "video":
        reader = VideoFrames(src)
        log(f"[video] {os.path.basename(src)}: {reader.count} frames at {reader.fps:.3f} fps")
        return [VideoItem(reader, i) for i in range(reader.count)]
    if kind == "folder":
        items = []
        for f in sorted(os.listdir(src), key=_nat_key):
            p = os.path.join(src, f)
            k = source_kind(p)
            if k == "image":
                items.append(SourceItem(f, path=p))
            elif k == "mng":
                try:
                    items.extend(_mng_items(p, log))
                except Exception as e:
                    log(f"[mng] FAIL {f}: {e}")
        return items
    return []


def why_unreadable(path: str, exc: Exception) -> str:
    """Plain reason an input file could not be opened; falls back to the exception text."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except FileNotFoundError:
        return f"the file is no longer at {path} (moved, renamed, or dragged out of a zip or browser that deleted its copy)"
    except OSError as e:
        return f"Windows will not open it: {e.strerror or e}" if sys.platform == "win32" else f"cannot open it: {e.strerror or e}"
    if not head:
        return "the file is empty (0 bytes); the download probably did not finish"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1"):
        kind = "AVIF" if head[8:11] == b"avi" else "HEIC"
        return f"it is really {kind} data with the wrong extension; open it in Paint and save it as PNG"
    if head.lstrip().lower().startswith((b"<!doc", b"<html", b"<?xml", b"{")):
        return "it is a web page or text file, not an image; download the image again"
    return str(exc)


def first_item(src: str) -> SourceItem:
    """First frame of a folder or .mng without expanding the whole source."""
    if source_kind(src) == "folder":
        for f in sorted(os.listdir(src), key=_nat_key):
            p = os.path.join(src, f)
            if source_kind(p) == "image":
                return SourceItem(f, path=p)
            if source_kind(p) == "mng":
                return _mng_items(p, lambda _m: None)[0]
        raise RuntimeError("no images in this folder")
    return build_items(src, lambda _m: None)[0]


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  DEVICES
# ══════════════════════════════════════════════════════════════════════════════════════════════════
def norm_device(d) -> str:
    """GUI labels ('CUDA:0  NVIDIA ...', 'DirectML:0 ...', 'CPU') / CLI / saved settings ->
    'cpu' | 'cuda:N' | 'dml:N' | 'auto'. Lower-cased because engines test device.startswith("cuda")."""
    d = (str(d or "").strip().split() or ["auto"])[0].lower()
    d = re.sub(r"^directml", "dml", d)
    if d in ("cuda", "dml"):
        d += ":0"
    return d if d in ("auto", "cpu") or re.fullmatch(r"(cuda|dml):\d+", d) else "auto"


_ORT_PRELOADED = False


def _ort_import(log=print):
    """Import onnxruntime. On a CUDA build only (onnxruntime-gpu >= 1.21), pre-load the CUDA/cuDNN
    DLLs once (found in the nvidia-* pip wheels or torch's lib folder); DirectML/CPU builds skip it.
    Returns the module or None; failures are logged instead of swallowed."""
    global _ORT_PRELOADED
    try:
        import onnxruntime as ort
    except Exception as e:  # ImportError or a DLL load failure inside the package
        log(f"[ort] onnxruntime import failed: {e}")
        return None
    if (not _ORT_PRELOADED and hasattr(ort, "preload_dlls")
            and "CUDAExecutionProvider" in ort.get_available_providers()):
        _ORT_PRELOADED = True
        try:
            ort.preload_dlls()
        except Exception as e:
            log(f"[ort] preload_dlls failed: {e}")
    return ort


# Smallest valid ONNX model (one Relu on a float[1]); creating a session with it proves whether a
# provider really loads. get_available_providers() only lists what the build was compiled with.
_TINY_ONNX = (b"\x08\x08" b"\x3a\x33" b"\x0a\x0c\x0a\x01x\x12\x01y\x22\x04Relu" b"\x12\x01g"
              b"\x5a\x0f\x0a\x01x\x12\x0a\x0a\x08\x08\x01\x12\x04\x0a\x02\x08\x01"
              b"\x62\x0f\x0a\x01y\x12\x0a\x0a\x08\x08\x01\x12\x04\x0a\x02\x08\x01" b"\x42\x02\x10\x0d")


def scan_cuda_imports(dll_path: str) -> list:
    """CUDA/cuDNN DLL names referenced by onnxruntime_providers_cuda.dll."""
    import mmap
    with open(dll_path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        names = {x.decode().lower() for x in re.findall(rb"(?i)\b(?:cublas|cublasLt|cufft|cudart|cudnn)64_\d+\.dll", m)}
    return sorted(names)


def _cuda_dll_dirs() -> list:
    import glob
    import site
    dirs = [torch_lib_dir()]
    for sp in {*site.getsitepackages(), site.getusersitepackages(), *sys.path}:
        dirs += glob.glob(os.path.join(sp, "nvidia", "*", "bin"))
    dirs += [os.path.join(v, "bin") for k, v in os.environ.items() if k.upper().startswith("CUDA_PATH")]
    dirs += os.environ.get("PATH", "").split(os.pathsep)
    return [d for d in dict.fromkeys(dirs) if d and os.path.isdir(d)]


def load_cuda_dlls(names: list) -> list:
    """Load the named DLLs from torch, the nvidia-* wheels, CUDA_PATH or PATH; returns those missing."""
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    k32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    missing = []
    for n in sorted(names, key=lambda n: "cublaslt" not in n):  # cublas depends on cublasLt
        if k32.GetModuleHandleW(n):
            continue
        for d in _cuda_dll_dirs():
            if os.path.isfile(os.path.join(d, n)):
                try:
                    os.add_dll_directory(os.path.abspath(d))
                    ctypes.WinDLL(os.path.join(d, n))
                    break
                except OSError:
                    continue
        else:
            missing.append(n)
    return missing


_ORT_CUDA: tuple | None = None


def ort_cuda_check(log=print) -> tuple:
    """(works, reason). Creates a real CUDA session; on failure names the DLLs that are missing."""
    global _ORT_CUDA
    if _ORT_CUDA is not None:
        return _ORT_CUDA
    ort = _ort_import(log)
    if ort is None:
        _ORT_CUDA = (False, "onnxruntime is not installed")
        return _ORT_CUDA
    if "CUDAExecutionProvider" not in ort.get_available_providers():
        _ORT_CUDA = (False, f"This Python has the CPU-only onnxruntime {ort.__version__}")
        return _ORT_CUDA
    missing = []
    if sys.platform == "win32":
        try:
            dll = os.path.join(os.path.dirname(ort.__file__), "capi", "onnxruntime_providers_cuda.dll")
            missing = load_cuda_dlls(scan_cuda_imports(dll))
        except Exception as e:
            log(f"[ort] CUDA DLL scan failed: {e}")
    if missing:
        _ORT_CUDA = (False, f"onnxruntime-gpu {ort.__version__} needs {', '.join(missing)}, "
                            "which this Python does not have")
        return _ORT_CUDA
    try:
        prov = ort.InferenceSession(_TINY_ONNX, providers=["CUDAExecutionProvider"]).get_providers()
        ok = "CUDAExecutionProvider" in prov
        _ORT_CUDA = (ok, "" if ok else f"onnxruntime {ort.__version__} fell back to CPU")
    except Exception as e:
        _ORT_CUDA = (False, str(e).strip().splitlines()[0][:300])
    return _ORT_CUDA


def gpu_report() -> list:
    """Lines describing what the GPU stacks actually see (shown at startup and by --gpu-info)."""
    out = []
    try:
        from importlib import metadata
        dists = {}
        for name in ("onnxruntime", "onnxruntime-gpu", "onnxruntime-directml", "rembg", "torch"):
            try:
                dists[name] = metadata.version(name)
            except metadata.PackageNotFoundError:
                pass
        out.append("[gpu] packages: " + (", ".join(f"{k}=={v}" for k, v in dists.items()) or "none"))
        ort_pkgs = [k for k in dists if k.startswith("onnxruntime")]
        if len(ort_pkgs) > 1:
            out.append(f"[gpu] WARNING: {' + '.join(ort_pkgs)} installed together; they share the "
                       "'onnxruntime' module and the last one installed wins. Uninstall all, then install "
                       "only onnxruntime-gpu.")
        elif ort_pkgs == ["onnxruntime-directml"]:
            out.append("[gpu] onnxruntime-directml: rembg uses the GPU via DirectML (device 'DirectML:N'). "
                       "torch engines need a CUDA torch build instead.")
        elif ort_pkgs == ["onnxruntime"]:
            out.append("[gpu] WARNING: CPU-only onnxruntime installed -> rembg runs on CPU. "
                       "pip uninstall -y onnxruntime && pip install onnxruntime-gpu")
    except Exception as e:
        out.append(f"[gpu] package scan failed: {e}")
    try:
        import torch
        cu = torch.cuda.is_available()
        out.append(f"[gpu] torch {torch.__version__}  build CUDA={torch.version.cuda}  cuda.is_available={cu}"
                   + (f"  {torch.cuda.get_device_name(0)}" if cu else ""))
        if torch.version.cuda is None:
            out.append("[gpu] WARNING: CPU-only torch build (birefnet/modnet/transparent_bg run on CPU). "
                       "Install a CUDA wheel from https://download.pytorch.org/whl/cu128 (or your CUDA version)")
    except ImportError:
        out.append("[gpu] torch not installed")
    except Exception as e:
        out.append(f"[gpu] torch probe failed: {e}")
    msgs = []
    ort = _ort_import(log=msgs.append)
    out += msgs
    if ort is not None:
        try:
            out.append(f"[gpu] onnxruntime {ort.__version__}  device={ort.get_device()}  "
                       f"providers={ort.get_available_providers()}")
        except Exception as e:
            out.append(f"[gpu] onnxruntime probe failed: {e}")
        if "CUDAExecutionProvider" in ort.get_available_providers():
            ok, why = ort_cuda_check(out.append)
            out.append("[gpu] onnxruntime CUDA session: " + ("OK" if ok else f"FAILED - {why}"))
    return out


def detect_devices() -> list:
    """[(device_id, label)]; CUDA via torch, or via onnxruntime when torch is absent."""
    devices = [("cpu", "CPU")]
    try:
        import torch
        if torch.cuda.is_available():
            for i in range(torch.cuda.device_count()):
                devices.append((f"cuda:{i}", f"CUDA:{i}  {torch.cuda.get_device_name(i)}"))
    except ImportError:
        pass
    ort = _ort_import(log=lambda _m: None)
    if ort is not None:
        prov = ort.get_available_providers()
        if "CUDAExecutionProvider" in prov and len(devices) == 1:
            devices.append(("cuda:0", "CUDA:0  (ONNX Runtime)"))
        if "DmlExecutionProvider" in prov:  # rembg/ONNX only; DXGI adapter order
            names = _dxgi_adapters()
            for i, n in enumerate(names or ["default adapter"]):
                devices.append((f"dml:{i}", f"DirectML:{i}  {n}  (rembg only)"))
    return devices


def _dxgi_adapters() -> list:
    """Hardware adapter names in DXGI enumeration order (= DirectML device_id). Windows only."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes as wt

        class GUID(ctypes.Structure):
            _fields_ = [("a", wt.DWORD), ("b", wt.WORD), ("c", wt.WORD), ("d", ctypes.c_ubyte * 8)]

        class DESC1(ctypes.Structure):  # DXGI_ADAPTER_DESC1
            _fields_ = [("Description", wt.WCHAR * 128), ("VendorId", wt.UINT), ("DeviceId", wt.UINT),
                        ("SubSysId", wt.UINT), ("Revision", wt.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                        ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                        ("Luid", ctypes.c_int64), ("Flags", wt.UINT)]

        iid = GUID(0x770aae78, 0xf26f, 0x4dba, (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))
        factory = ctypes.c_void_p()
        if ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0:
            return []
        vt = lambda obj, i: ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents[i]
        HR = ctypes.c_long
        EnumAdapters1 = ctypes.WINFUNCTYPE(HR, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p))(vt(factory, 12))
        Release = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)
        names = []
        i = 0
        while True:
            ad = ctypes.c_void_p()
            if EnumAdapters1(factory, i, ctypes.byref(ad)) != 0:  # DXGI_ERROR_NOT_FOUND ends the list
                break
            desc = DESC1()
            GetDesc1 = ctypes.WINFUNCTYPE(HR, ctypes.c_void_p, ctypes.POINTER(DESC1))(vt(ad, 10))
            if GetDesc1(ad, ctypes.byref(desc)) == 0:
                names.append(desc.Description + (" [software]" if desc.Flags & 2 else ""))
            Release(vt(ad, 2))(ad)
            i += 1
        Release(vt(factory, 2))(factory)
        return names
    except Exception:
        return []


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  ALPHA / COLOUR POST-PROCESSING  (shared by every engine)
# ══════════════════════════════════════════════════════════════════════════════════════════════════
class PostProcess(IntEnum):
    NONE = 0
    LIGHT = 1
    STANDARD = 2
    AGGRESSIVE = 3


POST_LABELS = {"None": PostProcess.NONE, "Light": PostProcess.LIGHT,
               "Standard": PostProcess.STANDARD, "Aggressive": PostProcess.AGGRESSIVE}


def refine_alpha(alpha: np.ndarray, level: PostProcess) -> np.ndarray:
    """Drop faint noise, close pinholes, optionally erode the fringe, soften by a hair."""
    if level == PostProcess.NONE or not HAS_CV2:
        return alpha
    a = alpha.copy()
    a[a < {PostProcess.LIGHT: 15, PostProcess.STANDARD: 25, PostProcess.AGGRESSIVE: 40}[level]] = 0
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    if level >= PostProcess.STANDARD:
        a = cv2.morphologyEx(a, cv2.MORPH_CLOSE, k, iterations=1)
    if level >= PostProcess.AGGRESSIVE:
        a = cv2.erode(a, k, iterations=1)
    return cv2.GaussianBlur(a, (3, 3), sigmaX=0.8)


def _blur(x: np.ndarray, r: int) -> np.ndarray:
    out = cv2.blur(x, (r, r))
    return out[..., None] if out.ndim == 2 and x.ndim == 3 else out


def decontaminate(rgb: np.ndarray, alpha: np.ndarray, r: int = 90) -> np.ndarray:
    """Estimate the true foreground colour in semi-transparent edge pixels (removes the background
    colour fringe / halo). Blur-fusion foreground estimation, two passes (large then small radius)."""
    if not HAS_CV2:
        return rgb
    img = rgb.astype(np.float32) / 255.0
    a = (alpha.astype(np.float32) / 255.0)[..., None]

    def estimate(F, B, rad):
        ba = _blur(a, rad)
        bF = _blur(F * a, rad) / (ba + 1e-5)
        bB = _blur(B * (1 - a), rad) / ((1 - ba) + 1e-5)
        F = bF + a * (img - a * bF - (1 - a) * bB)
        return np.clip(F, 0, 1), bB

    F, bB = estimate(img, img, r)
    F, _ = estimate(F, bB, 6)
    return (F * 255.0 + 0.5).astype(np.uint8)


SHEER_HINT = "see-through fabric was cut out as solid"


def _smooth(x, a, b):
    t = np.clip((x - a) / (b - a), 0, 1)
    return t * t * (3 - 2 * t)


def light_areas(a: np.ndarray, fabric: np.ndarray, subject: np.ndarray) -> np.ndarray:
    """0..1: how much each neighbourhood lets the background through, judged by its mean density.
    Solid parts in the fabric's colour (horns, lined sleeves) measured 0.79 and up, sheer fabric including
    its dark folds 0.77 and down. Dense pixels of any colour count, so a highlight on a shiny black boot is
    judged with the leather around it. Outlines are left out: antialiasing makes them light."""
    k = max(9, min(a.shape) // 35) | 1
    inner = cv2.erode(subject.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(np.float32)
    inner *= fabric | (a > 0.9)
    n = cv2.blur(inner, (k, k))
    mean = cv2.blur(a * inner, (k, k)) / np.maximum(n, 1e-4)
    mean = np.where(n > 0.02, mean, a)  # strips too thin to have an inside: judge the pixel itself
    area = 1 - _smooth(mean, 0.72, 0.80)
    # Sheer pieces hang in front of the background and border on it; a highlight on a shiny boot or satin
    # ribbon borders on dense material. Folds next to a sheer piece belong to it.
    light = np.zeros(a.shape, np.uint8)
    count, lab, st, _ = cv2.connectedComponentsWithStats((fabric & subject & (a < 0.72)).astype(np.uint8), connectivity=4)
    for i in range(1, count):
        x, y, w, h, area_px = st[i]
        if area_px < max(40, 2.2e-4 * a.size):
            continue
        sl = np.s_[max(0, y - 5):y + h + 5, max(0, x - 5):x + w + 5]
        part = (lab[sl] == i).astype(np.uint8)
        ring = (cv2.dilate(part, np.ones((9, 9), np.uint8)) > 0) & (part == 0)
        open_air, dense = (~subject[sl])[ring].mean(), ((a[sl] > 0.9) & subject[sl])[ring].mean()
        if open_air > 0.25 and open_air > 1.3 * dense:
            light[sl] |= part
    near = cv2.blur(cv2.dilate(light, np.ones((2 * k + 1, 2 * k + 1), np.uint8)).astype(np.float32), (k, k))
    sure = near * (1 - _smooth(cv2.GaussianBlur(a, (0, 0), 1.0), 0.74, 0.86))
    return np.maximum(area * np.maximum(near, n < 0.02), sure).astype(np.float32)


def flat_background(rgb: np.ndarray, matte: np.ndarray):
    """(colour, spread) of the studio background, measured where the matte is empty along the border."""
    b = max(4, min(rgb.shape[:2]) // 50)
    edge = np.ones(matte.shape, bool)
    edge[b:-b, b:-b] = False
    px = rgb[edge & (matte < 5)]
    if len(px) < 50:
        return None, 0.0
    med = np.median(px, axis=0)
    return med, float(np.percentile(np.abs(px - med).max(1), 75))


def sheer_cutout(rgb: np.ndarray, matte: np.ndarray, color: str = "", opacity: int = 28, keep=()):
    """Recover real transparency of sheer fabric shot on a flat, known background.

    A matte model finds the silhouette but calls sheer fabric solid, with the background baked into its
    colour. With background B known, a pixel I = a*F + (1-a)*B is solved for the fabric's alpha and true
    colour F by assuming full-density fabric removes (100 - opacity)% of the light. It applies only to
    pixels of the fabric's hue, so skin (also behind the fabric) keeps the model's alpha.
    Returns (fg uint8, alpha uint8, weight float 0..1, problem text)."""
    none = np.zeros(matte.shape, np.float32)
    bg, spread = flat_background(rgb, matte)
    if bg is None or spread > 14:
        return rgb, matte, none, "Sheer fabric needs a plain single-colour background; this image does not have one."
    I, B, m = rgb.astype(np.float32) / 255, (bg / 255).astype(np.float32), matte.astype(np.float32) / 255
    to_lab = lambda c: cv2.cvtColor(np.float32(c).reshape(1, 1, 3), cv2.COLOR_RGB2LAB)[0, 0]
    d = cv2.cvtColor(I, cv2.COLOR_RGB2LAB) - to_lab(B)
    chroma, hue = np.hypot(d[..., 1], d[..., 2]), np.degrees(np.arctan2(d[..., 2], d[..., 1]))
    room = np.where(I > B, np.maximum(1 - B, 0.05), np.maximum(B, 0.05))
    loss = (np.abs(I - B) / room).max(2)
    a = np.clip(loss / max(0.2, 1 - opacity / 100), 0, 1)

    if color:
        p = to_lab([int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]) - to_lab(B)
        neutral, centre = math.hypot(p[1], p[2]) < 6, math.degrees(math.atan2(p[2], p[1]))
    else:  # most common hue among light, clearly tinted pixels, ignoring skin tones
        c = (m > 0.3) & (a > 0.08) & (a < 0.6) & (chroma > 7) & ~((hue > 10) & (hue < 85))
        if c.sum() < 0.002 * max(1, int((m > 0.3).sum())):
            return rgb, matte, none, "No sheer fabric found automatically. Use 'Pick fabric' and click on it."
        hist = np.histogram(hue[c], 72, (-180, 180), weights=chroma[c])[0]
        hist = sum(np.roll(hist, s) for s in (-2, -1, 0, 1, 2))
        neutral, centre = False, -177.5 + 5 * int(hist.argmax())
    if neutral:  # black / grey / white fabric: lack of colour is the criterion
        fabric = 1 - _smooth(chroma, 5, 10)
    else:
        off = np.abs((hue - centre + 180) % 360 - 180)
        fabric = (1 - _smooth(off, 20, 38)) * _smooth(chroma, 2, 6)

    # Parts that look like bare background: thin fabric, or a solid white badge / eye / button. Inside
    # thin fabric the surroundings are light; a solid part is ringed by a dense outline.
    plain = (chroma < 6) & (a < 0.25)
    solid = np.zeros(matte.shape, np.uint8)
    ring_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    n, lab, st, _ = cv2.connectedComponentsWithStats((plain & (m > 0.5)).astype(np.uint8), connectivity=4)
    for i in range(1, n):
        x, y, w, h, area = st[i]
        if area < 12:
            continue
        sl = np.s_[max(0, y - 4):y + h + 4, max(0, x - 4):x + w + 4]
        part = (lab[sl] == i).astype(np.uint8)
        ring = (cv2.dilate(part, ring_k) > 0) & (part == 0)
        if not (m[sl][ring] < 0.5).any() and np.median(a[sl][ring]) > 0.5:
            solid[sl] |= cv2.dilate(part, ring_k)
    for u, v in keep:  # 'Keep solid' clicks, as fractions of the image: protect the part of that colour
        seed = (min(rgb.shape[1] - 1, int(u * rgb.shape[1])), min(rgb.shape[0] - 1, int(v * rgb.shape[0])))
        fill = np.zeros((rgb.shape[0] + 2, rgb.shape[1] + 2), np.uint8)
        cv2.floodFill(rgb.copy(), fill, seed, 0, (9, 9, 9), (9, 9, 9), 4 | cv2.FLOODFILL_MASK_ONLY | (1 << 8))
        solid |= cv2.dilate(fill[1:-1, 1:-1], ring_k)

    # thin fabric must connect to the outside through other fabric; anything enclosed stays as it was
    outside = m < 0.02
    outside[[0, -1]] = outside[:, [0, -1]] = True
    path = (((fabric > 0.3) | plain) & (a < 0.95) & (solid == 0)) | outside
    n, lab = cv2.connectedComponents(cv2.morphologyEx(path.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8)))
    reach = np.zeros(n, bool)
    reach[np.unique(lab[outside])] = True
    reach[0] = False
    w = np.where(reach[lab] & (solid == 0), np.maximum(fabric, plain), 0).astype(np.float32)
    w *= light_areas(np.clip(loss / 0.72, 0, 1), w > 0.3, m > 0.9)
    w = cv2.GaussianBlur(w, (0, 0), 1.0) * (1 - cv2.GaussianBlur(solid.astype(np.float32), (0, 0), 1.0))

    alpha = (w * a + (1 - w) * m) * _smooth(m, 0, 0.15)
    F = np.clip((I - (1 - alpha[..., None]) * B) / np.maximum(alpha[..., None], 1e-3), 0, 1)
    return (F * 255 + 0.5).astype(np.uint8), (alpha * 255 + 0.5).astype(np.uint8), w, ""


def has_sheer(rgb: np.ndarray, matte: np.ndarray) -> bool:
    """True when the matte calls a noticeable amount of see-through looking fabric solid."""
    _, alpha, w, problem = sheer_cutout(rgb, matte)
    wrong = (w > 0.5) & (matte > 150) & (alpha < 0.6 * matte)
    return not problem and wrong.sum() > 0.02 * max(1, int((matte > 150).sum()))


def trim_to_content(rgba: np.ndarray, pad: int, threshold: int = 8) -> np.ndarray:
    """Crop to the opaque bounding box plus `pad` transparent pixels (sprite-friendly output)."""
    ys, xs = np.nonzero(rgba[:, :, 3] > threshold)
    if len(xs) == 0:
        return rgba
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    crop = rgba[y0:y1, x0:x1]
    if pad <= 0:
        return crop
    out = np.zeros((crop.shape[0] + 2 * pad, crop.shape[1] + 2 * pad, 4), np.uint8)
    out[pad:pad + crop.shape[0], pad:pad + crop.shape[1]] = crop
    return out


CHROMA_PRESETS = {
    "None (transparent)": None,
    "Green": (0, 177, 64),
    "Blue": (0, 0, 255),
    "Magenta": (255, 0, 255),
    "Red": (255, 0, 0),
    "White": (255, 255, 255),
    "Black": (0, 0, 0),
    "Grey #808080": (128, 128, 128),
}


def composite_on_color(rgba: np.ndarray, bg_rgb) -> np.ndarray:
    a = rgba[:, :, 3:4].astype(np.float32) / 255.0
    out = rgba[:, :, :3].astype(np.float32) * a + np.array(bg_rgb, np.float32) * (1.0 - a)
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  ENGINES  - each produces only an alpha matte (uint8 HxW); the pipeline does the rest
# ══════════════════════════════════════════════════════════════════════════════════════════════════
class EngineBase:
    name = ""
    label = ""
    requires = ""  # pip hint shown when unavailable
    warning = ""  # set by load() when it works but not as requested (e.g. CPU instead of GPU)

    @classmethod
    def available(cls) -> bool:
        return True

    @classmethod
    def problem(cls, opts) -> str:
        """Why this engine cannot run right now, or ''."""
        return "" if cls.available() else "Not installed in this Python."

    def load(self, device: str, log=print, **opts):
        raise NotImplementedError

    def matte(self, rgb: np.ndarray) -> np.ndarray:
        raise NotImplementedError

    def device_info(self) -> str:
        return "?"

    def close(self):
        """Release what garbage collection cannot (a helper process)."""


def _importable(*mods) -> bool:
    return all(importlib.util.find_spec(m) is not None for m in mods)


# rembg sessions that need extra inputs (custom model paths, prompts, a remote API) are hidden.
_REMBG_HIDDEN = re.compile(r"(_custom$|^sam$|^atlascloud$)")
_REMBG_FALLBACK = ["bria-rmbg", "birefnet-general", "birefnet-general-lite", "birefnet-portrait",
                   "birefnet-dis", "birefnet-hrsod", "birefnet-massive", "isnet-anime", "isnet-general-use",
                   "u2net_human_seg", "u2net", "u2netp", "silueta"]
_REMBG_HINTS = {
    "bria-rmbg": "BRIA RMBG (rembg's default) - strong general model",
    "birefnet-general": "BiRefNet general - best detail/hair, slower",
    "birefnet-general-lite": "BiRefNet lite - faster",
    "birefnet-portrait": "BiRefNet portrait - people",
    "birefnet-massive": "BiRefNet trained on a massive dataset",
    "birefnet-dynamic": "BiRefNet dynamic resolution",
    "isnet-anime": "anime / illustrated characters (game art)",
    "isnet-general-use": "IS-Net general",
    "u2net_human_seg": "U2-Net human (legacy)",
    "u2net_cloth_seg": "clothing parsing (not a cutout)",
}


def rembg_models() -> list:
    try:
        from rembg.sessions import sessions_names
        names = [n for n in sessions_names if not _REMBG_HIDDEN.search(n) and n != "u2net_cloth_seg"]
        pref = {n: i for i, n in enumerate(_REMBG_FALLBACK)}
        return sorted(names, key=lambda n: (pref.get(n, 99), n))
    except (Exception, SystemExit):  # rembg may exit() when its onnxruntime backend is broken
        return list(_REMBG_FALLBACK)


class RembgEngine(EngineBase):
    name, label, requires = "rembg", "rembg (ONNX)", "pip install rembg[gpu]  (or rembg onnxruntime)"

    @classmethod
    def available(cls):
        return _importable("rembg", "onnxruntime")

    def __init__(self):
        self.session = None
        self.model = ""
        self._prov = "CPU"

    def load(self, device, log=print, model="bria-rmbg", **_):
        ort = _ort_import(log)  # before rembg: CUDA/cuDNN DLLs must be loaded first
        from rembg import new_session
        providers = ["CPUExecutionProvider"]
        log(f"[rembg] requested device: {device}")
        if device.startswith("cuda"):
            works, why = ort_cuda_check(log)
            if works:
                providers = [("CUDAExecutionProvider", {"device_id": int(device.split(":")[1])}), "CPUExecutionProvider"]
            else:  # onnxruntime raises instead of falling back when the CUDA DLLs are missing
                self.warning = f"rembg is running on the CPU (slow). {why}."
                log(f"[rembg] {self.warning}")
        so = None
        if device.startswith("dml"):
            avail = ort.get_available_providers() if ort is not None else []
            if "DmlExecutionProvider" in avail:
                providers = [("DmlExecutionProvider", {"device_id": int(device.split(":")[1])}),
                             "CPUExecutionProvider"]
                so = ort.SessionOptions()
                so.enable_mem_pattern = False  # required by the DirectML EP
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            else:
                self.warning = "rembg is running on the CPU: this onnxruntime has no DirectML support."
                log(f"[rembg] DmlExecutionProvider missing (available: {avail}); pip install onnxruntime-directml")
        log(f"[rembg] loading '{model}' (first use downloads it to ~/.u2net)...")
        if so is None:
            self.session = new_session(model, providers=providers)
        else:  # new_session() always passes its own SessionOptions, so build the session directly
            from rembg.sessions import sessions_class
            cls = next(c for c in sessions_class if c.name() == model)
            self.session = cls(model, so, providers=providers)
        self.model = model
        # onnxruntime silently drops CUDA when cudart/cuBLAS/cuDNN DLLs fail to load; ask the session.
        inner = getattr(self.session, "inner_session", None)
        actual = inner.get_providers() if inner is not None else []
        self._prov = ("CUDA" if "CUDAExecutionProvider" in actual else
                      "DirectML" if "DmlExecutionProvider" in actual else "CPU")
        log(f"[rembg] session providers: {actual or '?'}")
        if device.startswith("dml") and self._prov != "DirectML":
            log("[rembg] WARNING: DirectML requested but the session fell back to CPU")
        if device.startswith("cuda") and self._prov != "CUDA" and not self.warning:
            self.warning = "rembg fell back to the CPU for this model (slow)."
            log(f"[rembg] {self.warning}")
        log(f"[rembg] ready ({self._prov})")

    def matte(self, rgb):
        from rembg import remove
        # not post_process_mask: it thresholds the matte at 127, which makes sheer fabric and hair solid or gone
        m = remove(Image.fromarray(rgb), session=self.session, only_mask=True)
        return np.asarray(m.convert("L")).copy()

    def device_info(self):
        return f"rembg/{self.model} ({self._prov})"


# Hugging Face repos for the BiRefNet family: label -> (repo id, inference size (w, h) or None = dynamic)
BIREFNET_VARIANTS = {
    "General": ("ZhengPeng7/BiRefNet", (1024, 1024)),
    "General HR (2048)": ("ZhengPeng7/BiRefNet_HR", (2048, 2048)),
    "General Lite": ("ZhengPeng7/BiRefNet_lite", (1024, 1024)),
    "Lite 2K (2560x1440)": ("ZhengPeng7/BiRefNet_lite-2K", (2560, 1440)),
    "Matting (soft edges, hair)": ("ZhengPeng7/BiRefNet-matting", (1024, 1024)),
    "Matting HR (2048)": ("ZhengPeng7/BiRefNet_HR-Matting", (2048, 2048)),
    "Portrait": ("ZhengPeng7/BiRefNet-portrait", (1024, 1024)),
    "Dynamic (native size)": ("ZhengPeng7/BiRefNet_dynamic", None),
    "BRIA RMBG-2.0 (non-commercial, gated)": ("briaai/RMBG-2.0", (1024, 1024)),
}


class BiRefNetEngine(EngineBase):
    name, label = "birefnet", "BiRefNet / RMBG-2.0 (PyTorch)"
    requires = "pip install torch torchvision transformers timm kornia einops"

    @classmethod
    def available(cls):
        return _importable("torch", "torchvision", "transformers")

    def __init__(self):
        self.model = None
        self.dev = None
        self.size = (1024, 1024)
        self.half = False
        self.repo = ""

    def load(self, device, log=print, variant="General", repo="", **_):
        import torch
        from transformers import AutoModelForImageSegmentation
        repo_id, size = BIREFNET_VARIANTS.get(variant, BIREFNET_VARIANTS["General"])
        if repo.strip():
            repo_id = repo.strip()  # custom repo with the same interface
        if device.startswith("cuda") and not torch.cuda.is_available():
            log(f"[birefnet] CUDA requested but torch.cuda.is_available() is False "
                f"(torch {torch.__version__}, build CUDA={torch.version.cuda}); using CPU")
        self.dev = torch.device(device if device.startswith("cuda") and torch.cuda.is_available() else "cpu")
        torch.set_float32_matmul_precision("high")
        log(f"[birefnet] loading {repo_id} on {self.dev} (first use downloads it)...")
        model = AutoModelForImageSegmentation.from_pretrained(repo_id, trust_remote_code=True)
        model.to(self.dev).eval()
        self.half = self.dev.type == "cuda"
        if self.half:
            model.half()
        self.model, self.size, self.repo = model, size, repo_id
        log(f"[birefnet] ready ({'fp16' if self.half else 'fp32'})")

    def matte(self, rgb):
        import torch
        h, w = rgb.shape[:2]
        if self.size is None:  # dynamic model: native size rounded to /32, long side capped at 2048
            s = min(1.0, 2048.0 / max(w, h))
            tw, th = max(32, int(w * s) // 32 * 32), max(32, int(h * s) // 32 * 32)
        else:
            tw, th = self.size
        x = cv2.resize(rgb, (tw, th), interpolation=cv2.INTER_AREA if tw < w else cv2.INTER_LINEAR)
        x = (x.astype(np.float32) / 255.0 - np.array([0.485, 0.456, 0.406], np.float32)) / \
            np.array([0.229, 0.224, 0.225], np.float32)
        t = torch.from_numpy(x.transpose(2, 0, 1)).unsqueeze(0).to(self.dev)
        if self.half:
            t = t.half()
        with torch.no_grad():
            pred = self.model(t)[-1].sigmoid().float().cpu()[0, 0].numpy()
        pred = cv2.resize(pred, (w, h), interpolation=cv2.INTER_LINEAR)
        return np.clip(pred * 255.0 + 0.5, 0, 255).astype(np.uint8)

    def device_info(self):
        return f"{self.repo} ({self.dev}, {'fp16' if self.half else 'fp32'})"


class TransBgEngine(EngineBase):
    name, label, requires = "transparent_bg", "transparent-background (InSPyReNet)", "pip install transparent-background"
    MODES = ["base", "fast", "base-nightly"]

    @classmethod
    def available(cls):
        return _importable("transparent_background")

    def __init__(self):
        self.remover = None
        self._dev = ""

    def load(self, device, log=print, tb_mode="base", **_):
        from transparent_background import Remover
        td = device if device.startswith("cuda") else "cpu"
        if td.startswith("cuda"):
            try:
                import torch
                if not torch.cuda.is_available():
                    log("[transparent_bg] CUDA unavailable, using CPU")
                    td = "cpu"
            except ImportError:
                td = "cpu"
        self._dev = td
        log(f"[transparent_bg] loading mode='{tb_mode}' device='{td}'...")
        self.remover = Remover(mode=tb_mode, device=td)
        log("[transparent_bg] ready")

    def matte(self, rgb):
        m = self.remover.process(Image.fromarray(rgb), type="map")
        if not isinstance(m, Image.Image):
            m = Image.fromarray(np.asarray(m))
        return np.asarray(m.convert("L")).copy()

    def device_info(self):
        return f"transparent-background ({self._dev})"


class MODNetEngine(EngineBase):
    name, label, requires = "modnet", "MODNet (portrait matting)", "MODNet repo + checkpoint, pip install torch torchvision"

    @classmethod
    def available(cls):
        return _importable("torch", "torchvision")

    @classmethod
    def problem(cls, opts):
        if not cls.available():
            return "PyTorch is not installed in this Python."
        if not os.path.isfile(os.path.join(opts.modnet_repo, "src", "models", "modnet.py")):
            return "MODNet folder is wrong: src\\models\\modnet.py is not in it."
        if not os.path.isfile(opts.modnet_ckpt):
            return "The MODNet checkpoint file was not found."
        return ""

    def __init__(self):
        self.model = None
        self._device = None
        self._ref = 512

    def load(self, device, log=print, modnet_repo=DEFAULT_MODNET_REPO, modnet_ckpt=DEFAULT_MODNET_CKPT,
             modnet_ref_size=512, **_):
        import torch
        import torch.nn as nn
        repo = str(Path(modnet_repo).resolve())
        if repo not in sys.path:
            sys.path.insert(0, repo)
        from src.models.modnet import MODNet
        if device.startswith("cuda") and not torch.cuda.is_available():
            log(f"[modnet] CUDA requested but torch.cuda.is_available() is False "
                f"(torch {torch.__version__}, build CUDA={torch.version.cuda}); using CPU")
        self._device = torch.device(device if device.startswith("cuda") and torch.cuda.is_available() else "cpu")
        self._ref = int(modnet_ref_size)
        ckpt = Path(modnet_ckpt)
        if not ckpt.exists():
            raise FileNotFoundError(f"MODNet checkpoint not found: {ckpt}")
        log(f"[modnet] loading {ckpt.name}  device={self._device}  ref={self._ref}")
        model = MODNet(backbone_pretrained=False)
        if self._device.type == "cuda":
            model = nn.DataParallel(model)
        model.load_state_dict(torch.load(str(ckpt), map_location=self._device, weights_only=False))
        model.to(self._device).eval()
        self.model = model
        log("[modnet] ready")

    def matte(self, rgb):
        import torch
        import torch.nn.functional as F
        h, w = rgb.shape[:2]
        x = (rgb.astype(np.float32) / 255.0 - 0.5) / 0.5
        im = torch.from_numpy(x.transpose(2, 0, 1)).unsqueeze(0)
        ref = self._ref
        if max(h, w) < ref or min(h, w) > ref:
            if w >= h:
                rw, rh = ref, int(h / w * ref)
            else:
                rh, rw = ref, int(w / h * ref)
        else:
            rh, rw = h, w
        rh, rw = max(32, rh - rh % 32), max(32, rw - rw % 32)
        im = F.interpolate(im, (rh, rw), mode="area").to(self._device)
        with torch.no_grad():
            _, _, matte = self.model(im, True)
        matte = F.interpolate(matte, (h, w), mode="area")[0, 0].cpu().numpy()
        return (np.clip(matte, 0, 1) * 255).astype(np.uint8)

    def device_info(self):
        return f"MODNet ({self._device})"


def screen_colour(rgb: np.ndarray) -> str:
    """'green', 'blue' or '' from the picture's border."""
    b = max(2, min(rgb.shape[:2]) // 50)
    edge = np.concatenate([rgb[:b].reshape(-1, 3), rgb[:, :b].reshape(-1, 3), rgb[:, -b:].reshape(-1, 3)])
    r, g, bl = np.median(edge, axis=0)
    return "green" if g > 60 and g > 1.3 * max(r, bl) else "blue" if bl > 60 and bl > 1.3 * max(r, g) else ""


def despill(fg: np.ndarray, screen: str, strength: float) -> np.ndarray:
    """Move screen colour beyond the average of the other two channels into them (as CorridorKey does for
    green; here for blue screens too)."""
    if not screen or strength <= 0:
        return fg
    c = 1 if screen == "green" else 2
    others = [i for i in range(3) if i != c]
    f = fg.astype(np.float32)
    spill = np.maximum(0, f[..., c] - f[..., others].mean(-1)) * strength
    f[..., c] -= spill
    for i in others:
        f[..., i] += spill / 2
    return np.clip(f + 0.5, 0, 255).astype(np.uint8)


class CorridorKeyEngine(EngineBase):
    """CorridorKey 2.0 in its own Python, kept loaded in a helper process. It returns the unmixed foreground
    colour as well as alpha, so the matte clean-up and fringe removal of the other engines are not used."""
    name, label = "corridorkey", "CorridorKey 2.0 (Corridor Digital)"
    requires = "install it from the Setup window"

    @classmethod
    def available(cls):
        return ck_installed()

    def __init__(self):
        import tempfile
        self.proc = None
        self.gpu = ""
        self.tmp = tempfile.TemporaryDirectory(prefix="divaverse_ck_", ignore_cleanup_errors=True)

    def load(self, device, log=print, **_):
        import atexit
        gpu = device.split(":")[1] if device.startswith("cuda") else "0"  # this tool's own torch may be CPU-only
        log("[corridorkey] loading (about 5 GB, the first time is slow)...")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
        env.update(CUDA_VISIBLE_DEVICES=gpu, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [str(ck_python()), str(ck_write_worker()), str(ck_dir() / "src")], env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            creationflags=0x08000000 if sys.platform == "win32" else 0)  # CREATE_NO_WINDOW
        atexit.register(self.close)
        err = self.proc.stderr

        def pump():
            for line in err:
                if line.strip():
                    log("[corridorkey] " + line.rstrip())

        threading.Thread(target=pump, daemon=True).start()
        try:
            self.gpu = self._reply()["gpu"]
        except Exception:
            self.close()
            raise
        log("[corridorkey] ready")

    def _reply(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"CorridorKey stopped unexpectedly (exit code {self.proc.wait(10)}). The log says why.")
        reply = json.loads(line)
        if not reply["ok"]:
            raise RuntimeError("CorridorKey: " + reply["error"])
        return reply

    def key(self, rgb: np.ndarray) -> tuple:
        """(straight foreground uint8 RGB, alpha uint8)."""
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError("CorridorKey is no longer running. Start again to reload it.")
        src, dst = os.path.join(self.tmp.name, "in.npy"), os.path.join(self.tmp.name, "out.npy")
        np.save(src, rgb[..., ::-1])
        self.proc.stdin.write(json.dumps({"input": src, "output": dst}) + "\n")
        self.proc.stdin.flush()
        self._reply()
        out = (np.load(dst).astype(np.float32) / 257 + 0.5).astype(np.uint8)
        return out[..., 2::-1].copy(), out[..., 3].copy()

    def matte(self, rgb):
        return self.key(rgb)[1]

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(10)
        self.tmp.cleanup()

    def device_info(self):
        return f"CorridorKey 2.0 ({self.gpu})"


ENGINES = {e.name: e for e in (RembgEngine, BiRefNetEngine, TransBgEngine, MODNetEngine, CorridorKeyEngine)}


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  PROCESSING PIPELINE
# ══════════════════════════════════════════════════════════════════════════════════════════════════
SPILL_LEVELS = {"Off": 0.0, "Normal": 0.5, "Strong": 1.0}


@dataclass
class Options:
    engine: str = "rembg"
    device: str = "auto"
    model: str = "bria-rmbg"                  # rembg
    variant: str = "General"                  # birefnet
    repo: str = ""                            # birefnet custom repo
    tb_mode: str = "base"                     # transparent_bg
    modnet_repo: str = DEFAULT_MODNET_REPO
    modnet_ckpt: str = DEFAULT_MODNET_CKPT
    modnet_ref_size: int = 512
    post: str = "Standard"                    # POST_LABELS key
    decontaminate: bool = True                # remove background colour fringe
    sheer: bool = False                       # solve transparency of sheer fabric on a flat background
    sheer_color: str = ""                     # '' = find the fabric colour, else #rrggbb
    sheer_opacity: int = 28                   # higher = fabric comes out more solid
    trim: bool = False                        # crop to content
    pad: int = 4
    chroma: str = "None (transparent)"        # CHROMA_PRESETS key
    output: str = ""
    naming: str = "keep"                      # keep | sequence
    suffix: str = ""                          # appended to kept names (e.g. "_cut")
    overwrite: bool = True
    stabilize: bool = True                    # video: use calibrated wall markers
    spill: str = "Normal"                     # corridorkey: SPILL_LEVELS key
    start_on_add: bool = False                # GUI: start without pressing the button. Off by default; not named
                                              # auto_process so an old settings file cannot switch it on
    geometry: str = ""                        # GUI: window size and position
    show_log: bool = False
    preview_back: str = "Checker"

    def engine_opts(self) -> dict:
        return {"rembg": {"model": self.model},
                "birefnet": {"variant": self.variant, "repo": self.repo},
                "transparent_bg": {"tb_mode": self.tb_mode},
                "modnet": {"modnet_repo": self.modnet_repo, "modnet_ckpt": self.modnet_ckpt,
                           "modnet_ref_size": self.modnet_ref_size}}.get(self.engine, {})

    def resolved_device(self) -> str:
        d = norm_device(self.device)
        if d != "auto":
            return d
        devs = [d for d, _ in detect_devices()]
        gpu = [d for d in devs if d.startswith("cuda")] or [d for d in devs if d.startswith("dml")]
        return gpu[0] if gpu else "cpu"


class EngineCache:
    """Keeps the last loaded engine so repeated drops don't reload the model."""

    def __init__(self):
        self.key = None
        self.engine = None
        self.lock = threading.Lock()

    def get(self, opts: Options, log=print) -> EngineBase:
        key = (opts.engine, opts.resolved_device(), json.dumps(opts.engine_opts(), sort_keys=True))
        with self.lock:
            if self.engine is not None and self.key == key and getattr(self.engine, "alive", lambda: True)():
                return self.engine
            cls = ENGINES[opts.engine]
            if not cls.available():
                raise RuntimeError(f"{cls.label} is not installed: {cls.requires}")
            self.close()
            if "torch" in sys.modules:  # give the previous model's VRAM back before loading the next
                import gc
                gc.collect()
                sys.modules["torch"].cuda.empty_cache()
            eng = cls()
            eng.load(key[1], log=log, **opts.engine_opts())
            self.engine, self.key = eng, key
            return eng

    def close(self):
        engine, self.engine, self.key = self.engine, None, None
        if engine is not None:
            engine.close()


def cut_out(engine: EngineBase, rgb: np.ndarray, opts: Options, keep=(), notes: list | None = None) -> np.ndarray:
    """rgb (HxWx3 uint8) -> rgba (HxWx4 uint8): matte, edge cleanup, fringe removal, trim."""
    if isinstance(engine, CorridorKeyEngine):
        screen = screen_colour(rgb)
        if not screen and notes is not None:
            notes.append("CorridorKey expects a green or blue background and this image does not have one. Check the "
                         "result, or use another method with 'See-through fabric'.")
        fg, alpha = engine.key(rgb)
        if len(np.unique(alpha)) == 1:
            raise RuntimeError("CorridorKey found no subject in this image")
        rgba = np.dstack((despill(fg, screen, SPILL_LEVELS.get(opts.spill, 0.5)), alpha))
        return trim_to_content(rgba, opts.pad) if opts.trim else rgba
    alpha = engine.matte(rgb)
    if alpha.shape[:2] != rgb.shape[:2]:
        alpha = cv2.resize(alpha, (rgb.shape[1], rgb.shape[0]), interpolation=cv2.INTER_LINEAR)
    if len(np.unique(alpha)) == 1:
        raise RuntimeError("model returned a flat matte (nothing found)")
    alpha = refine_alpha(alpha, POST_LABELS.get(opts.post, PostProcess.STANDARD))
    fg = decontaminate(rgb, alpha) if opts.decontaminate else rgb
    if opts.sheer:
        sheer_fg, alpha, w, problem = sheer_cutout(rgb, alpha, opts.sheer_color, opts.sheer_opacity, keep)
        w = np.clip(w * 4, 0, 1)[..., None]
        fg = (sheer_fg * w + fg * (1 - w) + 0.5).astype(np.uint8)
        if problem and notes is not None:
            notes.append(problem)
    elif notes is not None and SHEER_HINT not in notes and has_sheer(rgb, alpha):
        notes.append(SHEER_HINT)
    rgb = fg
    rgba = np.dstack((rgb, alpha))
    if opts.trim:
        rgba = trim_to_content(rgba, opts.pad)
    return rgba


def output_name(item: SourceItem, index: int, total: int, opts: Options) -> str:
    if opts.naming == "sequence":
        return f"{index:0{max(len(str(total)), 4)}d}.png"
    return f"{Path(item.name).stem}{opts.suffix}.png"


def unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while os.path.exists(f"{stem}_{n}{ext}"):
        n += 1
    return f"{stem}_{n}{ext}"


def resolve_output(path: str, item: SourceItem, src: str, index: int, claimed: dict) -> str:
    """Keep outputs from destroying anything: never the source image itself, and never a file that a
    different source wrote in this session (a/girl.png and b/girl.png, or girl.png and girl.jpg)."""
    stem, ext = os.path.splitext(path)
    if item.data is None and _same_path(path, item.path):
        stem += "_cutout"
        path = stem + ext
    owner = (os.path.normcase(os.path.abspath(src)), index)
    n = 2
    while claimed.setdefault(os.path.normcase(os.path.abspath(path)), owner) != owner or \
            (n > 2 and item.data is None and _same_path(path, item.path)):
        path = f"{stem}_{n}{ext}"
        n += 1
    return path


def save_rgba(rgba: np.ndarray, path: str, chroma):
    if chroma is not None:
        Image.fromarray(composite_on_color(rgba, chroma), "RGB").save(path, "PNG")
    else:
        Image.fromarray(rgba, "RGBA").save(path, "PNG", optimize=False)


def default_output_for(src: str) -> str:
    base = os.path.dirname(os.path.abspath(src)) if os.path.isfile(src) else src
    return os.path.join(base, "AI_Cutouts")


def process_source(engine: EngineBase, src: str, opts: Options, out_dir: str, log=print,
                   progress=None, cancel: threading.Event | None = None, counter=None, claimed=None,
                   errors: list | None = None, keep=(), notes: list | None = None) -> tuple:
    """Cut out every frame of one source path. Returns (ok, fail, last_output_path, total_frames).
    `counter` is a shared [n] for sequence numbering across several sources in one run; `claimed`
    maps the output files written this session to the source that owns them; reasons for failed frames
    are appended to `errors`."""
    claimed = {} if claimed is None else claimed
    items = build_items(src, log)
    if not items:
        raise RuntimeError("no supported images/frames")
    video = items[0].video if isinstance(items[0], VideoItem) else None
    if video is not None:
        video.log = log
        video.stabilize_enabled = bool(opts.stabilize) and read_calibration(src) is not None
        if opts.stabilize and not video.stabilize_enabled:
            log(f"[video] {os.path.basename(src)}: no marker calibration, stabilization off")
    chroma = CHROMA_PRESETS.get(opts.chroma)
    ok = fail = 0
    last = ""
    total = len(items)
    try:
        for i, item in enumerate(items):
            if cancel is not None and cancel.is_set():
                log("[cancelled]")
                break
            if counter is not None:
                counter[0] += 1
            idx = counter[0] if counter is not None else i + 1
            path = os.path.join(out_dir, output_name(item, idx, max(total, idx), opts))
            path = resolve_output(path, item, src, i, claimed)
            if not opts.overwrite:
                path = unique_path(path)
            try:
                rgba = cut_out(engine, item.rgb(), opts, keep, notes if video is None or i == 0 else None)
                save_rgba(rgba, path, chroma)
                ok += 1
                last = path
            except Exception as e:
                fail += 1
                on_disk = item.path is not None and not isinstance(item, VideoItem)
                why = why_unreadable(item.path, e) if on_disk else str(e)
                log(f"[failed] {item.name}: {why}")
                if errors is not None:
                    errors.append(why)
            if progress is not None:
                progress(i + 1, total, last)
    finally:
        if video is not None:
            video.close()
    return ok, fail, last, total


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  VIDEO MARKER CALIBRATION + STABILIZATION
# ══════════════════════════════════════════════════════════════════════════════════════════════════
MARKER_NAMES = ["Wall TL (+)", "Wall TR (box X)", "Wall BL (triangle)", "Wall BR (circle)", "Floor anchor (+)"]


def config_path(source):
    return Path(str(Path(source).resolve()) + ".divaverse-markers.json")


def first_frame(source):
    source = str(source)
    if Path(source).suffix.lower() in VIDEO_EXT:
        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            raise RuntimeError("Cannot open video: " + source)
        try:
            ok, frame = cap.read()
        finally:
            cap.release()
        if not ok:
            raise RuntimeError("Cannot decode first frame of video")
        return frame
    frame = cv2.imread(source, cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError("Choose a video file or image first")
    return frame


def read_calibration(source, frame_shape=None):
    path = config_path(source)
    if not path.exists():
        return None
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("schema") != 1:
        raise ValueError("Unsupported marker calibration schema")
    if len(cfg.get("wall", [])) != 4 or len(cfg.get("floor", [])) != 2:
        raise ValueError("Calibration needs four wall markers and one floor anchor")
    if frame_shape is not None:
        h, w = frame_shape[:2]
        if cfg.get("size") != [w, h]:
            raise ValueError("Calibration image dimensions do not match source video")
    return cfg


class MarkerTracker:
    """Tracks the user-labelled wall symbols (normalized cross-correlation against frame-0 templates)
    and estimates a similarity transform with RANSAC. The floor point is metadata, not tracked."""

    def __init__(self, source, first_bgr, log=print):
        cfg = read_calibration(source, first_bgr.shape)
        if not cfg:
            raise RuntimeError("Calibrate this video first (Calibrate Markers)")
        self.log = log
        self.ref = np.float32(cfg["wall"])
        self.floor = cfg["floor"]
        h, w = first_bgr.shape[:2]
        gray = cv2.cvtColor(first_bgr, cv2.COLOR_BGR2GRAY)
        radius = max(12, min(54, round(w * 0.035)))
        self.search = max(28, min(160, round(w * 0.085)))
        self.centers = self.ref.copy()
        self.matrix = np.float32([[1, 0, 0], [0, 1, 0]])
        self.templates = []
        for p in self.ref:
            x, y = (int(round(v)) for v in p)
            x0, y0 = max(0, x - radius), max(0, y - radius)
            x1, y1 = min(w, x + radius + 1), min(h, y + radius + 1)
            if x1 - x0 < 8 or y1 - y0 < 8:
                raise ValueError("Marker selection is too close to a frame border")
            self.templates.append((gray[y0:y1, x0:x1].copy(), (x - x0, y - y0)))

    def stabilize(self, bgr, index):
        if index == 0:
            return bgr
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        H, W = gray.shape
        src, dst = [], []
        for i, (templ, (dx, dy)) in enumerate(self.templates):
            ph, pw = templ.shape
            cx, cy = self.centers[i]
            xmin, ymin = max(0, int(round(cx - dx - self.search))), max(0, int(round(cy - dy - self.search)))
            xmax, ymax = min(W, int(round(cx - dx + pw + self.search))), min(H, int(round(cy - dy + ph + self.search)))
            roi = gray[ymin:ymax, xmin:xmax]
            if roi.shape[0] < ph or roi.shape[1] < pw:
                continue
            _, score, _, loc = cv2.minMaxLoc(cv2.matchTemplate(roi, templ, cv2.TM_CCOEFF_NORMED))
            if not np.isfinite(score) or score < 0.61:
                continue
            found = np.float32([xmin + loc[0] + dx, ymin + loc[1] + dy])
            self.centers[i] = found
            src.append(found)
            dst.append(self.ref[i])
        if len(src) >= 3:
            matrix, inlier = cv2.estimateAffinePartial2D(np.float32(src), np.float32(dst),
                                                         method=cv2.RANSAC, ransacReprojThreshold=6.0)
            if matrix is not None and inlier is not None and int(inlier.sum()) >= 3:
                scale = math.hypot(matrix[0, 0], matrix[1, 0])
                if 0.70 < scale < 1.40:  # reject implausible zoom from bad matches
                    self.matrix = matrix.astype(np.float32)
                else:
                    self.log(f"[tracking] frame {index + 1}: implausible zoom {scale:.3f}; using last transform")
            else:
                self.log(f"[tracking] frame {index + 1}: inconsistent markers; using last transform")
        elif index % 12 == 0:
            self.log(f"[tracking] frame {index + 1}: {len(src)}/4 markers matched; using last transform")
        return cv2.warpAffine(bgr, self.matrix, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def calibrate(parent, source, log=print):
    """Modal: click four background markers, then the floor anchor. Saved beside the video in source
    pixel coordinates (independent of the display scale)."""
    import tkinter as tk
    from tkinter import messagebox
    from PIL import ImageTk
    source = str(source)
    frame = first_frame(source)
    h, w = frame.shape[:2]
    try:
        old = read_calibration(source, frame.shape)
        points = [tuple(p) for p in old["wall"]] + [tuple(old["floor"])] if old else []
    except Exception:
        points = []
    dlg = tk.Toplevel(parent)
    dlg.title("Calibrate markers - first frame")
    dlg.configure(bg=THEME["bg"])
    dlg.transient(parent)
    dlg.grab_set()
    scale = min(900 / w, 690 / h, 1.0)
    pw, ph = max(1, round(w * scale)), max(1, round(h * scale))
    pic = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize((pw, ph), Image.Resampling.LANCZOS)
    tk_pic = ImageTk.PhotoImage(pic, master=dlg)
    instructions = tk.Label(dlg, bg=THEME["bg"], fg=THEME["fg"], font=("Segoe UI", 11), pady=8)
    instructions.pack(fill="x", padx=8)
    canvas = tk.Canvas(dlg, width=pw, height=ph, bg="#151515", highlightthickness=0, cursor="crosshair")
    canvas.pack(padx=10)
    canvas.create_image(0, 0, image=tk_pic, anchor="nw")
    canvas.image = tk_pic
    footer = tk.Frame(dlg, bg=THEME["bg"])
    footer.pack(fill="x", padx=8, pady=10)

    def draw():
        canvas.delete("marker")
        for i, (x, y) in enumerate(points):
            px, py = x * scale, y * scale
            c = "#4debb9" if i == 4 else "#ffd05d"
            canvas.create_oval(px - 5, py - 5, px + 5, py + 5, outline=c, width=2, tags="marker")
            canvas.create_line(px - 12, py, px + 12, py, fill=c, tags="marker")
            canvas.create_line(px, py - 12, px, py + 12, fill=c, tags="marker")
            canvas.create_text(px + 8, py - 18, anchor="w", text=MARKER_NAMES[i], fill=c,
                               font=("Segoe UI", 10, "bold"), tags="marker")
        if len(points) < 5:
            instructions.config(text=f"Click {len(points) + 1}/5: {MARKER_NAMES[len(points)]}   •   right-click to undo")
        else:
            instructions.config(text="All 5 positions set. Save, or right-click to correct the last one.")

    def add(event):
        if len(points) < 5:
            points.append((max(0, min(w - 1, round(event.x / scale))), max(0, min(h - 1, round(event.y / scale)))))
            draw()

    def undo(_e=None):
        if points:
            points.pop()
            draw()

    def save():
        if len(points) != 5:
            messagebox.showwarning("Incomplete calibration", "Select all four wall markers and the floor anchor.", parent=dlg)
            return
        cfg = {"schema": 1, "source": Path(source).name, "size": [w, h],
               "wall": [list(p) for p in points[:4]], "floor": list(points[4]),
               "explanation": "Wall points: TL cross, TR boxed-X, BL triangle, BR circle; floor: pivot reference"}
        config_path(source).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        log(f"[calibration] saved 4 wall markers + floor anchor: {config_path(source)}")
        dlg.destroy()

    canvas.bind("<Button-1>", add)
    canvas.bind("<Button-3>", undo)
    tk.Button(footer, text="Undo last", command=undo).pack(side="left", padx=4)
    tk.Button(footer, text="Reset", command=lambda: (points.clear(), draw())).pack(side="left", padx=4)
    tk.Button(footer, text="Save calibration", command=save, bg=THEME["accent"], fg="white").pack(side="right", padx=4)
    tk.Button(footer, text="Cancel", command=dlg.destroy).pack(side="right", padx=4)
    draw()
    dlg.wait_window()


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  DRAG & DROP  - tkinterdnd2 when installed, else a ctypes WM_DROPFILES hook on Windows
# ══════════════════════════════════════════════════════════════════════════════════════════════════
def make_root():
    """Root window: TkinterDnD.Tk when tkinterdnd2 is installed (cross-platform DnD), else tk.Tk."""
    try:
        from tkinterdnd2 import TkinterDnD
        return TkinterDnD.Tk(), "tkinterdnd2"
    except Exception:
        import tkinter as tk
        return tk.Tk(), ""


class WinFileDrop:
    """Accept files dropped from Explorer on a Tk window without extra packages: DragAcceptFiles +
    a subclassed window procedure that handles WM_DROPFILES. Also lets a non-elevated Explorer drop
    into an elevated process (UIPI message filter).

    The window procedure runs inside Tk's event loop while tkinter has released the GIL, so it must
    not touch tkinter at all (calling widget.after() there aborts Python with "PyEval_RestoreThread:
    ... GIL is released"). It only queues the paths; the GUI's timer collects them with take()."""
    WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA = 0x0233, 0x004A, 0x0049

    def __init__(self, widget):
        import ctypes
        from ctypes import wintypes as wt
        self.widget = widget
        self.pending = []
        self.lock = threading.Lock()
        u32, sh = ctypes.windll.user32, ctypes.windll.shell32
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        u32.SetWindowLongPtrW.restype = ctypes.c_void_p
        u32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
        u32.CallWindowProcW.restype = LRESULT
        u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        sh.DragQueryFileW.restype = wt.UINT
        sh.DragQueryFileW.argtypes = [ctypes.c_void_p, wt.UINT, ctypes.c_void_p, wt.UINT]
        sh.DragFinish.argtypes = [ctypes.c_void_p]
        sh.DragAcceptFiles.argtypes = [wt.HWND, wt.BOOL]
        hwnd = widget.winfo_id()
        try:
            f = u32.ChangeWindowMessageFilterEx
            f.argtypes = [wt.HWND, wt.UINT, wt.DWORD, ctypes.c_void_p]
            for m in (self.WM_DROPFILES, self.WM_COPYDATA, self.WM_COPYGLOBALDATA):
                f(hwnd, m, 1, None)  # MSGFLT_ALLOW
        except AttributeError:
            pass

        def proc(h, msg, wp, lp):
            if msg == self.WM_DROPFILES:
                n = sh.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                paths = []
                for i in range(n):
                    ln = sh.DragQueryFileW(wp, i, None, 0)
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    sh.DragQueryFileW(wp, i, ctypes.addressof(buf), ln + 1)
                    paths.append(buf.value)
                sh.DragFinish(wp)
                with self.lock:  # no tkinter calls in here (see class docstring)
                    self.pending.extend(paths)
                return 0
            return u32.CallWindowProcW(self.old, h, msg, wp, lp)

        self.proc = self.WNDPROC(proc)  # keep a reference: the window holds a raw pointer to it
        self.old = u32.SetWindowLongPtrW(hwnd, -4, ctypes.cast(self.proc, ctypes.c_void_p))  # GWLP_WNDPROC
        sh.DragAcceptFiles(hwnd, True)

    def take(self) -> list:
        with self.lock:
            out, self.pending = self.pending, []
        return out


def enable_drop(root, widgets, callback, dnd_mode: str) -> str:
    """Wire file drops to callback(list_of_paths). Returns a description of the mechanism."""
    if dnd_mode == "tkinterdnd2":
        from tkinterdnd2 import DND_FILES

        def on_drop(event):
            callback(list(root.tk.splitlist(event.data)))
            return event.action

        for w in widgets:
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", on_drop)
        return "tkinterdnd2"
    if sys.platform == "win32":
        try:
            root.update_idletasks()
            drop = WinFileDrop(root)
            root._win_drop = drop

            def poll():  # collect queued drops on the Tk thread, outside the window procedure
                paths = drop.take()
                if paths:
                    callback(paths)
                root.after(100, poll)

            root.after(100, poll)
            return "native (WM_DROPFILES)"
        except Exception as e:
            return f"unavailable ({e})"
    return "unavailable (pip install tkinterdnd2)"


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  GUI
# ══════════════════════════════════════════════════════════════════════════════════════════════════
THEME = {"bg": "#1d2028", "panel": "#262a35", "entry": "#161920", "fg": "#e8ebf2", "muted": "#9aa3b2",
         "accent": "#3a7bd5", "ok": "#4ccb8a", "warn": "#e6b450", "err": "#e5676b", "drop": "#2d3240",
         "line": "#3a4050", "button": "#323847", "banner": "#4a3a1c"}

ENGINE_TITLES = {
    "transparent_bg": "InSPyReNet (transparent-background)",
    "birefnet": "BiRefNet / RMBG-2.0",
    "modnet": "MODNet (portraits)",
    "rembg": "rembg (many models)",
    "corridorkey": "CorridorKey 2.0 (green / blue screen)",
}
ENGINE_HINTS = {
    "transparent_bg": "General purpose: whole figures, props, video.",
    "birefnet": "Fine detail. Matting variants keep soft hair edges.",
    "modnet": "Real people only, fast. Tails, wings and props are often lost.",
    "rembg": "ONNX models, including one for anime / drawn characters.",
    "corridorkey": "Only for pictures on green or blue. Best for sheer fabric and hair. Video is keyed frame by frame.",
}
ENGINE_COMPONENT = {"transparent_bg": "transparent_bg", "birefnet": "birefnet", "rembg": "rembg_gpu", "modnet": "torch",
                    "corridorkey": "corridorkey"}
DEVICE_AUTO = "Automatic (GPU if available)"
PREVIEW_BACKS = {"Checker": None, "Black": (0, 0, 0), "White": (255, 255, 255), "Magenta": (255, 0, 255)}


def checkerboard(w: int, h: int, s: int = 10) -> Image.Image:
    yy, xx = np.mgrid[0:h, 0:w]
    c = np.where(((xx // s) + (yy // s)) % 2 == 0, 205, 160).astype(np.uint8)
    return Image.fromarray(np.dstack([c, c, c]), "RGB")


class PreviewPair:
    """Source and result canvases sharing one zoom/pan, so edges can be compared at the same spot."""

    def __init__(self, tk, parent, left_text, right_text):
        self.images = [None, None]
        self.texts = [left_text, right_text]
        self.refs = [None, None]
        self.back = None
        self.zoom, self.cx, self.cy = 1.0, 0.5, 0.5
        self._pending = False
        self._drag = None
        self.pick = None  # one-shot callback(image x, image y) for the next click on the source
        self.canvases = []
        for i in range(2):
            c = tk.Canvas(parent, bg=THEME["entry"], highlightthickness=0, width=60, height=60)
            c.bind("<Configure>", lambda e: self.redraw())
            c.bind("<MouseWheel>", lambda e: self._wheel(e, e.delta))
            c.bind("<Button-4>", lambda e: self._wheel(e, 1))
            c.bind("<Button-5>", lambda e: self._wheel(e, -1))
            c.bind("<ButtonPress-1>", self._press)
            c.bind("<B1-Motion>", self._pan)
            c.bind("<Double-1>", lambda e: self._press(e) if self.pick else self.fit())
            self.canvases.append(c)

    def set(self, side, image, text=""):
        self.images[side], self.texts[side] = image, text
        self.redraw()

    def fit(self):
        self.zoom, self.cx, self.cy = 1.0, 0.5, 0.5
        self.redraw()

    def redraw(self):
        if not self._pending:
            self._pending = True
            self.canvases[0].after_idle(self._draw)

    def _scale(self, c, im):
        return min(c.winfo_width() / im.width, c.winfo_height() / im.height, 1.0) * self.zoom

    def _wheel(self, e, delta):
        side = self.canvases.index(e.widget)
        im = self.images[side]
        if im is None:
            return
        c, old = e.widget, self._scale(e.widget, im)
        self.zoom = max(1.0, min(32.0, self.zoom * (1.25 if delta > 0 else 0.8)))
        new = self._scale(c, im)
        dx, dy = e.x - c.winfo_width() / 2, e.y - c.winfo_height() / 2  # keep the point under the cursor
        self.cx += dx * (1 / old - 1 / new) / im.width
        self.cy += dy * (1 / old - 1 / new) / im.height
        self.redraw()

    def start_pick(self, callback):
        self.pick = callback
        self.canvases[0].config(cursor="crosshair")

    def end_pick(self):
        self.pick = None
        self.canvases[0].config(cursor="")

    def _press(self, e):
        self._drag = (e.x, e.y)
        im = self.images[0]
        if self.pick is None or e.widget is not self.canvases[0] or im is None:
            return
        c, s = e.widget, self._scale(e.widget, im)
        centre = []
        for size, n, pos in ((c.winfo_width(), im.width, self.cx), (c.winfo_height(), im.height, self.cy)):
            half = size / 2 / s / n
            centre.append(0.5 if half >= 0.5 else min(1 - half, max(half, pos)))
        x = centre[0] * im.width + (e.x - c.winfo_width() / 2) / s
        y = centre[1] * im.height + (e.y - c.winfo_height() / 2) / s
        self._drag = None
        if 0 <= x < im.width and 0 <= y < im.height:
            pick = self.pick
            self.end_pick()
            pick(int(x), int(y))

    def _pan(self, e):
        im = self.images[self.canvases.index(e.widget)]
        if im is None or self._drag is None:
            return
        s = self._scale(e.widget, im)
        self.cx -= (e.x - self._drag[0]) / s / im.width
        self.cy -= (e.y - self._drag[1]) / s / im.height
        self._drag = (e.x, e.y)
        self.redraw()

    def _draw(self):
        from PIL import ImageTk
        self._pending = False
        for i, c in enumerate(self.canvases):
            c.delete("all")
            W, H, im = c.winfo_width(), c.winfo_height(), self.images[i]
            if im is None or W < 8 or H < 8:
                c.create_text(W / 2, H / 2, text=self.texts[i], fill=THEME["muted"], width=max(60, W - 40),
                              justify="center", font=("Segoe UI", 10))
                continue
            s = self._scale(c, im)
            hw, hh = W / 2 / s / im.width, H / 2 / s / im.height  # half the view in image fractions
            cx = 0.5 if hw >= 0.5 else min(1 - hw, max(hw, self.cx))
            cy = 0.5 if hh >= 0.5 else min(1 - hh, max(hh, self.cy))
            if i == 0 or self.images[0] is None:
                self.cx, self.cy = cx, cy
            box = (max(0.0, cx - hw) * im.width, max(0.0, cy - hh) * im.height,
                   min(1.0, cx + hw) * im.width, min(1.0, cy + hh) * im.height)
            size = (max(1, round((box[2] - box[0]) * s)), max(1, round((box[3] - box[1]) * s)))
            flt = Image.Resampling.LANCZOS if s < 1 else Image.Resampling.NEAREST if s > 3 else Image.Resampling.BILINEAR
            part = im.resize(size, flt, box=box)
            if part.mode == "RGBA":
                bg = checkerboard(*size) if self.back is None else Image.new("RGB", size, self.back)
                part = Image.alpha_composite(bg.convert("RGBA"), part)
            self.refs[i] = ImageTk.PhotoImage(part.convert("RGB"), master=c)
            c.create_image(W // 2, H // 2, image=self.refs[i])


class QueueEntry:
    __slots__ = ("iid", "path", "kind", "state", "status", "output", "frames", "made_with", "seq0", "error", "keep")

    def __init__(self, iid, path, kind):
        self.iid, self.path, self.kind = iid, path, kind
        self.state = "queued"  # queued | working | done | failed | stopped
        self.status, self.output, self.frames, self.made_with = "Queued", "", "", ""
        self.error = ""
        self.keep = []  # 'Keep solid' clicks, as fractions of the image
        self.seq0 = None  # first sequence number, kept so a redo replaces its own files


def load_settings() -> Options:
    o = Options()
    path = settings_path()
    try:
        data = json.loads((path if path.exists() else legacy_settings_path()).read_text(encoding="utf-8"))
        for k, v in data.items():
            if hasattr(o, k) and isinstance(v, type(getattr(o, k))):
                setattr(o, k, v)
    except Exception:
        pass
    if o.engine not in ENGINES:
        o.engine = Options.engine
    return o


def save_settings(o: Options):
    try:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(o), indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[ui] settings not saved: {e}")


def enable_dpi_awareness():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


class App:
    WINDOW_ONLY = ("geometry", "show_log", "preview_back")  # options that are not Tk variables

    def __init__(self, initial_paths: list, opts: Options, switched_from: str = ""):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        enable_dpi_awareness()
        self.root, dnd = make_root()
        self.S = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.root.title(APP_NAME)
        self.opts = opts
        self.root.minsize(self.px(980), self.px(690))
        self.root.geometry(self.opts.geometry or f"{self.px(1240)}x{self.px(840)}")
        self.root.configure(bg=THEME["bg"])
        self.cache = EngineCache()
        self.cancel = threading.Event()
        self.worker = None
        self.entries: dict = {}
        self.order: list = []
        self.claimed: dict = {}
        self.seq_next = 1
        self.msgs: list = []
        self.msg_lock = threading.Lock()
        self.ready = False  # True once the GPU probe has finished
        self.start_when_ready = False
        self.devices = [("cpu", "CPU")]
        self.models = list(_REMBG_FALLBACK)
        self.problem_fix = None
        self.preview_token = 0
        self.setup_win = None
        self.after_stop = None  # action waiting for the current run to stop
        self._style()
        self._build()
        self.drop_mode = enable_drop(self.root, [self.root, self.drop_zone, self.tree], self.add_paths, dnd)
        self.log(f"[python] {sys.version.split()[0]}  {sys.executable}")
        if switched_from:
            self.log(f"[python] switched here from {switched_from}")
        self.log(f"[ui] drag & drop: {self.drop_mode}")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(60, self._pump)
        threading.Thread(target=self._probe, daemon=True).start()
        if initial_paths:
            self.root.after(150, lambda: self.add_paths(initial_paths))

    def px(self, n):
        return round(n * self.S)

    def _probe(self):
        """Import torch/onnxruntime and test the GPU off the UI thread (takes seconds)."""
        try:
            devices = detect_devices()
            for line in gpu_report():
                self.log(line)
            self._post("ready", devices, rembg_models() if RembgEngine.available() else None)
        except BaseException as e:  # rembg may call sys.exit() at import
            self.log(f"[gpu] probe failed: {e}")
            self._post("ready", [("cpu", "CPU")], None)

    # ── look ──────────────────────────────────────────────────────────────────────────────────────
    def _style(self):
        from PIL import ImageDraw, ImageTk
        s = self.ttk.Style(self.root)
        s.theme_use("clam")
        T = THEME
        flat = dict(bordercolor=T["line"], lightcolor=T["line"], darkcolor=T["line"])
        s.configure(".", font=("Segoe UI", 10), background=T["bg"], foreground=T["fg"], focuscolor=T["accent"], **flat)
        s.configure("Panel.TFrame", background=T["panel"])
        s.configure("Panel.TLabel", background=T["panel"])
        s.configure("Muted.TLabel", background=T["panel"], foreground=T["muted"], font=("Segoe UI", 9))
        s.configure("Head.TLabel", background=T["panel"], font=("Segoe UI", 11, "bold"))
        s.configure("Sub.TLabel", foreground=T["muted"])
        s.configure("Banner.TFrame", background=T["banner"])
        s.configure("Banner.TLabel", background=T["banner"], foreground="#ffe2a8")
        # clam draws an X in ticked boxes, which reads as "off": use drawn indicators instead
        n, k = self.px(15), 4

        def box(on, circle):
            im = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            r = (k, k, n * k - k, n * k - k)
            fill, line = (T["accent"], T["accent"]) if on and not circle else (T["entry"], T["accent"] if on else "#6b7488")
            (d.ellipse if circle else lambda b, **kw: d.rounded_rectangle(b, radius=3 * k, **kw))(r, fill=fill, outline=line, width=k + 1)
            m = n * k
            if on and circle:
                d.ellipse((m * .3, m * .3, m * .7, m * .7), fill=T["accent"])
            elif on:
                d.line([(m * .25, m * .52), (m * .43, m * .70), (m * .76, m * .32)], fill="white", width=int(k * 2), joint="curve")
            im = im.resize((n, n), Image.Resampling.LANCZOS)
            wide = Image.new("RGBA", (n + self.px(6), n), (0, 0, 0, 0))
            wide.paste(im, (0, 0))
            return ImageTk.PhotoImage(wide, master=self.root)

        self._marks = [box(o, c) for c in (False, True) for o in (False, True)]
        for name, off, on in (("Checkbutton", *self._marks[:2]), ("Radiobutton", *self._marks[2:])):
            s.element_create(f"Dv.{name}.mark", "image", off, ("selected", on))
            s.layout(f"T{name}", [(f"{name}.padding", {"sticky": "nswe", "children": [
                (f"Dv.{name}.mark", {"side": "left", "sticky": ""}), (f"{name}.label", {"side": "left"})]})])
            s.configure(f"T{name}", background=T["panel"], padding=2)
            s.map(f"T{name}", background=[("active", T["panel"])], foreground=[("active", "white"), ("disabled", "#6b7280")])
        s.configure("Bar.TCheckbutton", background=T["bg"])
        s.map("Bar.TCheckbutton", background=[("active", T["bg"])])
        s.configure("TButton", background=T["button"], padding=(10, 4), relief="flat")
        s.map("TButton", background=[("disabled", "#2a2e38"), ("active", T["accent"])], foreground=[("disabled", "#6b7280")])
        s.configure("Primary.TButton", background=T["accent"], foreground="white", padding=(18, 8), font=("Segoe UI", 11, "bold"))
        s.map("Primary.TButton", background=[("disabled", "#2f4466"), ("active", "#4a8de6")], foreground=[("disabled", "#8fa3c4")])
        for w in ("TEntry", "TSpinbox", "TCombobox"):
            s.configure(w, fieldbackground=T["entry"], insertcolor=T["fg"], arrowcolor=T["fg"], background=T["button"], padding=3)
        s.map("TCombobox", fieldbackground=[("readonly", T["entry"])], foreground=[("readonly", T["fg"])],
              selectbackground=[("readonly", T["entry"])], selectforeground=[("readonly", T["fg"])],
              bordercolor=[("focus", T["accent"])])
        s.map("TEntry", bordercolor=[("focus", T["accent"])])
        for k_, v in (("background", T["entry"]), ("foreground", T["fg"]), ("selectBackground", T["accent"])):
            self.root.option_add(f"*TCombobox*Listbox.{k_}", v)
        s.configure("Treeview", background=T["entry"], fieldbackground=T["entry"], rowheight=self.px(24))
        s.configure("Treeview.Heading", background="#2f3442", relief="flat", padding=4)
        s.map("Treeview.Heading", background=[("active", T["button"])])
        s.map("Treeview", background=[("selected", "#2f5c9c")], foreground=[("selected", "white")])
        s.configure("TScrollbar", background=T["button"], troughcolor=T["entry"], arrowcolor=T["muted"])
        s.map("TScrollbar", background=[("disabled", T["entry"]), ("active", T["accent"])])
        s.configure("TProgressbar", troughcolor=T["entry"], background=T["accent"], thickness=self.px(8))

    # ── layout ────────────────────────────────────────────────────────────────────────────────────
    def _build(self):
        tk, ttk, o, root, px = self.tk, self.ttk, self.opts, self.root, self.px
        self.V = V = {}
        for k, v in asdict(o).items():
            if k not in self.WINDOW_ONLY:
                V[k] = tk.BooleanVar(value=v) if isinstance(v, bool) else tk.StringVar(value=str(v))
        self.engine_title = tk.StringVar()
        self.device_title = tk.StringVar(value=DEVICE_AUTO)
        self.status_var = tk.StringVar(value="Checking GPU...")
        self.progress_var = tk.DoubleVar(value=0)
        self.env_var = tk.StringVar(value="Checking GPU...")

        body = ttk.Frame(root, padding=(px(12), px(12), px(12), px(6)))
        body.pack(side="top", fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)

        self.banner = ttk.Frame(body, style="Banner.TFrame", padding=(px(10), px(6)))
        self.banner_text = ttk.Label(self.banner, style="Banner.TLabel", wraplength=px(820), justify="left")
        self.banner_text.pack(side="left", fill="x", expand=True)
        ttk.Button(self.banner, text="Dismiss", command=self.banner.grid_remove).pack(side="right")
        self.banner_btn = ttk.Button(self.banner, text="Fix...", command=lambda: self.problem_fix and self.problem_fix())
        self.banner_btn.pack(side="right", padx=px(6))
        self.banner.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, px(8)))
        self.banner.grid_remove()

        left = ttk.Frame(body, style="Panel.TFrame", padding=px(12))
        left.grid(row=1, column=0, sticky="nsw", padx=(0, px(10)))
        self._engine_panel(left)
        self._output_panel(left)
        self._video_panel(left)
        env = ttk.Frame(left, style="Panel.TFrame")
        env.pack(side="bottom", fill="x")
        ttk.Button(env, text="Setup...", command=self.open_setup).pack(side="right", anchor="s")
        ttk.Label(env, textvariable=self.env_var, style="Muted.TLabel", justify="left").pack(side="left")

        right = ttk.Frame(body)
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=2, minsize=px(130))
        right.rowconfigure(3, weight=5, minsize=px(200))
        bar = ttk.Frame(right)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, px(6)))
        for text, cmd in (("Add files...", self.add_files), ("Add folder...", self.add_folder),
                          ("Remove", self.remove_selected), ("Clear finished", self.clear_done), ("Clear all", self.clear_all)):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, px(4)))
        ttk.Checkbutton(bar, text="Start without pressing the button", variable=V["start_on_add"],
                        style="Bar.TCheckbutton").pack(side="right")

        qf = ttk.Frame(right)
        qf.grid(row=1, column=0, sticky="nsew")
        qf.columnconfigure(0, weight=1)
        qf.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(qf, columns=("type", "frames", "status", "made"), selectmode="extended", height=4)
        for c, text, w, stretch in (("#0", "Source", 320, True), ("type", "Type", 70, False), ("frames", "Frames", 70, False),
                                    ("status", "Status", 150, False), ("made", "Made with", 230, False)):
            self.tree.heading(c, text=text, anchor="w")
            self.tree.column(c, width=px(w), anchor="w", stretch=stretch)
        for tag, col in (("done", "ok"), ("failed", "err"), ("working", "warn"), ("stopped", "warn")):
            self.tree.tag_configure(tag, foreground=THEME[col])
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(qf, orient="vertical", command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.drop_zone = tk.Label(qf, text="Drop images, folders, videos or .mng files here\nor click to choose files",
                                  bg=THEME["drop"], fg=THEME["fg"], font=("Segoe UI", 12), cursor="hand2")
        self.drop_zone.bind("<Button-1>", lambda e: self.add_files())
        self.menu = tk.Menu(root, tearoff=0, bg=THEME["panel"], fg=THEME["fg"], activebackground=THEME["accent"])
        self.menu.add_command(label="Cut out again with current settings", accelerator="F5", command=self.redo_selected)
        self.menu.add_command(label="Open result", accelerator="Enter", command=self.open_selected_output)
        self.menu.add_command(label="Open output folder", command=self.open_output)
        self.menu.add_separator()
        self.menu.add_command(label="Remove from list", accelerator="Del", command=self.remove_selected)
        self.tree.bind("<<TreeviewSelect>>", lambda e: (self.show_preview(), self._refresh_run()))
        self.tree.bind("<Button-3>", self._context)
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.tree.bind("<Control-a>", lambda e: self.tree.selection_set(self.order))
        self.tree.bind("<Return>", lambda e: self.open_selected_output())
        self.tree.bind("<Double-1>", lambda e: self.open_selected_output())

        ph = ttk.Frame(right)
        ph.grid(row=2, column=0, sticky="ew", pady=(px(8), px(2)))
        ttk.Label(ph, text="Source  |  Result     wheel: zoom   drag: pan   double-click: fit", style="Sub.TLabel").pack(side="left")
        self.back_var = tk.StringVar(value=o.preview_back)
        cb = ttk.Combobox(ph, textvariable=self.back_var, values=list(PREVIEW_BACKS), state="readonly", width=9)
        cb.pack(side="right")
        ttk.Label(ph, text="View result on", style="Sub.TLabel").pack(side="right", padx=px(6))
        cb.bind("<<ComboboxSelected>>", lambda e: self._set_back())
        pv = ttk.Frame(right)
        pv.grid(row=3, column=0, sticky="nsew")
        pv.rowconfigure(0, weight=1)
        self.preview = PreviewPair(tk, pv, "", "")
        for i, c in enumerate(self.preview.canvases):
            pv.columnconfigure(i, weight=1, uniform="pv")
            c.grid(row=0, column=i, sticky="nsew", padx=(px(6) if i else 0, 0))
        self._set_back()

        bottom = ttk.Frame(root, padding=(px(12), 0, px(12), px(10)))
        bottom.pack(side="bottom", fill="x", before=body)
        ttk.Progressbar(bottom, maximum=100, variable=self.progress_var).pack(fill="x", pady=(0, px(8)))
        row = ttk.Frame(bottom)
        row.pack(fill="x")
        self.run_btn = ttk.Button(row, style="Primary.TButton", command=self.run_clicked)
        self.run_btn.pack(side="left")
        ttk.Button(row, text="Open output folder", command=self.open_output).pack(side="left", padx=px(8))
        self.log_btn = ttk.Button(row, command=self.toggle_log)
        self.log_btn.pack(side="right")
        ttk.Label(row, textvariable=self.status_var).pack(side="left", padx=px(6))
        from tkinter import scrolledtext
        self.log_frame = ttk.Frame(bottom)
        self.log_box = scrolledtext.ScrolledText(self.log_frame, height=9, bg="#12151b", fg="#cfd5e0", relief="flat",
                                                 font=("Consolas", 9), state="disabled", wrap="word")
        self.log_box.pack(fill="x", pady=(px(8), 0))
        self._show_log(o.show_log)

        root.bind("<Control-o>", lambda e: self.add_files())
        root.bind("<F5>", lambda e: self.redo_selected())
        root.bind("<Escape>", lambda e: self.preview.end_pick() if self.preview.pick else self.stop())
        for k in V:
            V[k].trace_add("write", lambda *_: self._sync())
        self._fill_engines()
        self._sync()
        self._refresh_queue()

    LABEL_W = 92

    def _field(self, parent, label, widget_fn, row):
        ttk = self.ttk
        parent.columnconfigure(0, minsize=self.px(self.LABEL_W))
        parent.columnconfigure(1, weight=1)
        ttk.Label(parent, text=label, style="Panel.TLabel").grid(row=row, column=0, sticky="w", pady=self.px(3))
        w = widget_fn(parent)
        w.grid(row=row, column=1, sticky="ew", pady=self.px(3))
        return w

    def _combo(self, parent, label, var, values, row):
        return self._field(parent, label, lambda p: self.ttk.Combobox(p, textvariable=var, values=values,
                                                                      state="readonly", width=33), row)

    def _section(self, parent, title, top=0):
        f = self.ttk.Frame(parent, style="Panel.TFrame")
        f.pack(fill="x", pady=(self.px(top), 0))
        self.ttk.Label(f, text=title, style="Head.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, self.px(4)))
        return f

    def _engine_panel(self, parent):
        ttk, V = self.ttk, self.V
        f = self._section(parent, "Cutout")
        self.engine_cb = self._combo(f, "Method", self.engine_title, [], 1)
        self.engine_cb.bind("<<ComboboxSelected>>", lambda e: self._engine_picked())
        self.engine_hint = ttk.Label(f, style="Muted.TLabel", wraplength=self.px(260), justify="left")
        self.engine_hint.grid(row=2, column=1, sticky="w")
        self.install_btn = ttk.Button(f, text="Install it...", command=self.open_setup)
        self.install_btn.grid(row=3, column=1, sticky="w", pady=self.px(4))
        self.eng_opts = ttk.Frame(f, style="Panel.TFrame")
        self.eng_opts.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.post_cb = self._combo(f, "Edge cleanup", V["post"], list(POST_LABELS), 5)
        self.decon_cb = ttk.Checkbutton(f, text="Remove background colour from edges", variable=V["decontaminate"])
        self.decon_cb.grid(row=6, column=1, sticky="w")
        self.device_cb = self._combo(f, "Run on", self.device_title, [DEVICE_AUTO], 7)
        self.sheer_cb = ttk.Checkbutton(f, text="See-through fabric (plain background)", variable=V["sheer"])
        self.sheer_cb.grid(row=8, column=1, sticky="w")
        self.sheer_box = sh = ttk.Frame(f, style="Panel.TFrame")
        sh.grid(row=9, column=1, sticky="ew")
        self.sheer_swatch = self.tk.Label(sh, width=8, font=("Segoe UI", 9), relief="flat")
        self.sheer_swatch.grid(row=0, column=0, sticky="ns")
        ttk.Button(sh, text="Pick fabric", command=self.pick_fabric).grid(row=0, column=1, padx=self.px(4))
        ttk.Button(sh, text="Auto", width=5, command=lambda: V["sheer_color"].set("")).grid(row=0, column=2)
        ttk.Button(sh, text="Keep solid...", command=self.pick_solid).grid(row=1, column=1, padx=self.px(4), pady=self.px(4), sticky="ew")
        ttk.Button(sh, text="Reset", width=5, command=self.reset_solid).grid(row=1, column=2)
        ttk.Label(sh, text="Solidity %", style="Muted.TLabel").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(sh, from_=0, to=75, increment=5, textvariable=V["sheer_opacity"], width=5).grid(row=2, column=1, sticky="w", padx=self.px(4))
        self.device_cb.bind("<<ComboboxSelected>>", lambda e: self._device_picked())
        self.model_hint = None
        V["engine"].trace_add("write", lambda *_: self._engine_options())
        V["model"].trace_add("write", lambda *_: self._update_model_hint())

    def pick_fabric(self):
        if self.preview.images[0] is None:
            self.status_var.set("Select an image in the list first")
            return

        def picked(x, y):
            im = np.asarray(self.preview.images[0].convert("RGB"))[max(0, y - 2):y + 3, max(0, x - 2):x + 3]
            self.V["sheer_color"].set("#%02x%02x%02x" % tuple(int(v) for v in np.median(im.reshape(-1, 3), axis=0)))
            self.status_var.set("Fabric colour set. Cut out again to apply it")

        self.preview.start_pick(picked)
        self.status_var.set("Click the sheer fabric in the source picture, where the background shows through")

    def pick_solid(self):
        e = self._selected()
        if e is None or self.preview.images[0] is None:
            self.status_var.set("Select an image in the list first")
            return

        def picked(x, y):
            im = self.preview.images[0]
            e.keep = e.keep + [((x + 0.5) / im.width, (y + 0.5) / im.height)]
            self.status_var.set(f"{len(e.keep)} part(s) kept solid in this image. Cut out again to apply")

        self.preview.start_pick(picked)
        self.status_var.set("Click a part of the source picture that wrongly became see-through")

    def reset_solid(self):
        e = self._selected()
        if e is not None:
            e.keep = []
            self.status_var.set("Kept-solid parts cleared for this image")

    def _fill_engines(self):
        """Usable methods first; the others stay visible and say why they are not usable."""
        self.engine_ids = {}
        for name in sorted(ENGINE_TITLES, key=lambda n: bool(ENGINES[n].problem(self.opts))):
            bad = ENGINES[name].problem(self.opts)
            self.engine_ids[ENGINE_TITLES[name] + ("  - not set up" if bad else "")] = name
        self.engine_cb.config(values=list(self.engine_ids))
        self._engine_options()

    def _engine_picked(self):
        self.V["engine"].set(self.engine_ids[self.engine_title.get()])
        self.engine_cb.selection_clear()

    def _device_picked(self):
        label = self.device_title.get()
        self.V["device"].set("auto" if label == DEVICE_AUTO else next(d for d, lab in self.devices if lab == label))
        self.device_cb.selection_clear()

    def _engine_options(self):
        ttk, V, p = self.ttk, self.V, self.eng_opts
        for c in p.winfo_children():
            c.destroy()
        self.model_hint = None
        e = V["engine"].get()
        self.engine_title.set(next(t for t, n in self.engine_ids.items() if n == e))
        self.opts.engine = e
        self._update_engine_hint()
        if e == "rembg":
            if self.ready and V["model"].get() not in self.models:
                V["model"].set(self.models[0])
            self._combo(p, "Model", V["model"], self.models, 0)
            self.model_hint = ttk.Label(p, style="Muted.TLabel", wraplength=self.px(260))
            self.model_hint.grid(row=1, column=1, sticky="w")
            self._update_model_hint()
        elif e == "birefnet":
            self._combo(p, "Variant", V["variant"], list(BIREFNET_VARIANTS), 0)
            self._field(p, "Custom repo", lambda q: ttk.Entry(q, textvariable=V["repo"]), 1)
            ttk.Label(p, text="Optional Hugging Face id", style="Muted.TLabel").grid(row=2, column=1, sticky="w")
        elif e == "transparent_bg":
            self._combo(p, "Mode", V["tb_mode"], TransBgEngine.MODES, 0)
        elif e == "corridorkey":
            self._combo(p, "Spill removal", V["spill"], list(SPILL_LEVELS), 0)
        elif e == "modnet":
            self._combo(p, "Detail size", V["modnet_ref_size"], ["256", "512", "768", "1024"], 0)
            self._path_field(p, "MODNet folder", V["modnet_repo"], 1, folder=True)
            self._path_field(p, "Checkpoint", V["modnet_ckpt"], 2, folder=False, types=[("Checkpoint", "*.ckpt")])

    def _update_engine_hint(self):
        e = self.opts.engine
        bad = ENGINES[e].problem(self.opts)
        self.engine_hint.config(text=bad or ENGINE_HINTS[e], foreground=THEME["err"] if bad else THEME["muted"])
        if bad and not ENGINES[e].available():
            self.install_btn.grid()
        else:
            self.install_btn.grid_remove()

    def _update_model_hint(self):
        if self.model_hint is not None and self.model_hint.winfo_exists():
            self.model_hint.config(text=_REMBG_HINTS.get(self.V["model"].get(), ""))

    def _path_field(self, parent, label, var, row, folder=True, types=None):
        ttk = self.ttk
        from tkinter import filedialog
        fr = self._field(parent, label, lambda p: ttk.Frame(p, style="Panel.TFrame"), row)
        fr.columnconfigure(0, weight=1)
        en = ttk.Entry(fr, textvariable=var, width=20)
        en.grid(row=0, column=0, sticky="ew")
        en.bind("<Configure>", lambda e: en.xview_moveto(1))  # the end of a path is the useful part

        def pick():
            cur = var.get()
            init = cur if os.path.isdir(cur) else os.path.dirname(cur)
            sel = (filedialog.askdirectory(parent=self.root, initialdir=init or None) if folder else
                   filedialog.askopenfilename(parent=self.root, initialdir=init or None,
                                              filetypes=(types or []) + [("All files", "*.*")]))
            if sel:
                var.set(os.path.normpath(sel))
                en.xview_moveto(1)

        ttk.Button(fr, text="...", width=3, command=pick).grid(row=0, column=1, padx=(self.px(4), 0))

    def _output_panel(self, parent):
        ttk, V, px = self.ttk, self.V, self.px
        f = self._section(parent, "Output", 14)
        self._path_field(f, "Save to", V["output"], 1, folder=True)
        ttk.Label(f, text="Empty: an AI_Cutouts folder beside each source", style="Muted.TLabel").grid(row=2, column=1, sticky="w")
        nm = self._field(f, "File names", lambda p: ttk.Frame(p, style="Panel.TFrame"), 3)
        ttk.Radiobutton(nm, text="Same as source", value="keep", variable=V["naming"]).pack(side="left")
        ttk.Radiobutton(nm, text="0001, 0002...", value="sequence", variable=V["naming"]).pack(side="left", padx=px(8))
        self.suffix_entry = self._field(f, "Add to name", lambda p: ttk.Entry(p, textvariable=V["suffix"]), 4)
        self._combo(f, "Background", V["chroma"], list(CHROMA_PRESETS), 5)
        tr = ttk.Frame(f, style="Panel.TFrame")
        tr.grid(row=6, column=1, sticky="w")
        ttk.Checkbutton(tr, text="Crop to subject, margin", variable=V["trim"]).pack(side="left")
        self.pad_spin = ttk.Spinbox(tr, from_=0, to=256, textvariable=V["pad"], width=4)
        self.pad_spin.pack(side="left", padx=px(6))
        ttk.Label(tr, text="px", style="Panel.TLabel").pack(side="left")
        ttk.Checkbutton(f, text="Replace files from earlier runs", variable=V["overwrite"]).grid(row=7, column=1, sticky="w")

    def _video_panel(self, parent):
        self.video_holder = self.ttk.Frame(parent, style="Panel.TFrame")
        self.video_holder.pack(fill="x")
        self.video_panel = f = self._section(self.video_holder, "Video", 14)
        self.ttk.Checkbutton(f, text="Stabilize using wall markers", variable=self.V["stabilize"]).grid(
            row=1, column=0, columnspan=2, sticky="w")
        self.ttk.Button(f, text="Set markers for selected video...", command=self.calibrate_selected).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=self.px(4))

    # ── state ─────────────────────────────────────────────────────────────────────────────────────
    def _sync(self):
        o = self.opts
        for k, var in self.V.items():
            try:
                cur, val = getattr(o, k), var.get()
                setattr(o, k, bool(val) if isinstance(cur, bool) else int(val) if isinstance(cur, int) else str(val))
            except (ValueError, self.tk.TclError):
                pass
        o.device = norm_device(o.device)
        self.device_title.set(next((lab for d, lab in self.devices if d == o.device), DEVICE_AUTO))
        self.suffix_entry.config(state="normal" if o.naming == "keep" else "disabled")
        self.pad_spin.config(state="normal" if o.trim else "disabled")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", o.sheer_color):
            o.sheer_color = ""
        self.sheer_swatch.config(text="" if o.sheer_color else "auto", bg=o.sheer_color or THEME["entry"], fg=THEME["muted"])
        own_edges = o.engine == "corridorkey"  # it returns finished edges and colour
        self.post_cb.config(state="disabled" if own_edges else "readonly")
        for cb in (self.decon_cb, self.sheer_cb):
            cb.config(state="disabled" if own_edges else "normal")
        if o.sheer and not own_edges:
            self.sheer_box.grid()
        else:
            self.sheer_box.grid_remove()
        self._update_engine_hint()
        self._refresh_run()

    def _made_with(self, o: Options) -> str:
        what = {"rembg": o.model, "birefnet": o.repo or o.variant, "transparent_bg": o.tb_mode,
                "modnet": o.modnet_ref_size, "corridorkey": f"spill {o.spill.lower()}"}[o.engine]
        if o.engine == "corridorkey":
            return f"CorridorKey 2.0 · {what}"
        return ("See-through · " if o.sheer else "") + f"{ENGINE_TITLES[o.engine].split(' (')[0]} · {what} · {o.post}"

    def _targets(self) -> tuple:
        """What the main button will do: (rows, label)."""
        rows = [i for i in self.order if self.entries[i].state in ("queued", "failed", "stopped")]
        if rows:
            return rows, f"Cut out {len(rows)} item{'s' * (len(rows) != 1)}"
        rows = [i for i in self.order if i in set(self.tree.selection())]
        if rows and len(rows) < len(self.order):
            return rows, f"Redo selected ({len(rows)})"
        return list(self.order), f"Redo all ({len(self.order)})" if len(self.order) > 1 else "Redo with these settings"

    def _refresh_run(self):
        if self.worker is not None:
            self.run_btn.config(text="Stopping..." if self.cancel.is_set() else "Stop",
                                state="disabled" if self.cancel.is_set() else "normal")
            return
        rows, label = self._targets()
        ok = bool(rows) and self.ready and not ENGINES[self.opts.engine].problem(self.opts)
        self.run_btn.config(text=label if rows else "Cut out", state="normal" if ok else "disabled")

    def _refresh_queue(self):
        if self.order:
            self.drop_zone.place_forget()
        else:
            self.drop_zone.place(x=0, y=0, relwidth=1, relheight=1)
        if any(e.kind == "video" for e in self.entries.values()):
            self.video_panel.pack(fill="x", pady=(self.px(14), 0))
        else:
            self.video_panel.pack_forget()
            self.video_holder.config(height=1)
        self._refresh_run()
        self.show_preview()

    def _row(self, e: QueueEntry):
        if self.tree.exists(e.iid):
            self.tree.item(e.iid, values=(e.kind, e.frames, e.status, e.made_with), tags=(e.state,))

    def show_problem(self, text, fix=None, label="Fix..."):
        self.problem_fix = fix
        self.banner_text.config(text=text)
        if fix:
            self.banner_btn.config(text=label)
            self.banner_btn.pack(side="right", padx=self.px(6))
        else:
            self.banner_btn.pack_forget()
        self.banner.grid()

    def log(self, msg):
        self._post("log", str(msg))

    def _post(self, kind, *args):
        with self.msg_lock:
            self.msgs.append((kind,) + args)

    def _pump(self):
        with self.msg_lock:
            msgs, self.msgs = self.msgs, []
        try:
            for m in msgs:
                getattr(self, "_on_" + m[0])(*m[1:])
        finally:
            self.root.after(60, self._pump)

    def _on_log(self, text):
        self.log_box.config(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _on_status(self, text):
        self.status_var.set(text)

    def _on_progress(self, v):
        self.progress_var.set(100.0 * v)

    def _on_problem(self, text, component):
        if component == "rembg_gpu":
            self.show_problem(text + "\nThe button installs the GPU version: this window closes, a console shows the "
                              "download (about 250 MB or more), then the tool opens again.",
                              lambda: self._repair(component), "Install GPU support")
        else:
            self.show_problem(text, self.open_setup if component else None, "Open Setup...")

    def _on_sheer_found(self, rows):
        def redo():
            self.V["sheer"].set(True)
            self.start([i for i in self.order if i in set(rows)])

        self.show_problem(f"{len(rows)} image(s) seem to have see-through fabric that came out solid. "
                          "This turns on 'See-through fabric' and cuts them out again.", redo, "Turn on and redo")

    def _on_ready(self, devices, models):
        self.ready = True
        self.devices = devices
        if models:
            self.models = models
        self.device_cb.config(values=[DEVICE_AUTO] + [lab for _, lab in devices])
        if self.opts.device != "auto" and self.opts.device not in [d for d, _ in devices]:
            self.log(f"[ui] saved device {self.opts.device} is not available; using automatic")
            self.V["device"].set("auto")
        gpu = next((lab.split("  ")[1] for d, lab in devices if d.startswith("cuda")), "no NVIDIA GPU found")
        kind = "Microsoft Store" if is_store_python(sys.executable) else "regular install"
        self.env_var.set(f"Python {sys.version.split()[0]} ({kind})\n{gpu}")
        self.status_var.set("Ready")
        self._fill_engines()
        self._sync()
        if self.start_when_ready:
            self.start_when_ready = False
            self.start([i for i in self.order if self.entries[i].state == "queued"])

    def _on_row(self, iid, state, status, output, frames, made_with):
        e = self.entries.get(iid)
        if e is None:
            return
        e.state, e.status = state, status
        e.output, e.frames, e.made_with = output or e.output, frames or e.frames, made_with or e.made_with
        self._row(e)
        sel = self.tree.selection()
        if output and not sel:
            self.tree.selection_set(iid)
        elif iid in sel[:1] and (output or state in ("done", "failed", "stopped")):
            self.show_preview()

    def _on_finished(self, seq_next):
        stopped = self.cancel.is_set()
        self.worker = None
        self.seq_next = seq_next
        self._refresh_run()
        if self.after_stop is not None:
            action, self.after_stop = self.after_stop, None
            action()
            return
        queued = [i for i in self.order if self.entries[i].state == "queued"]
        if self.opts.start_on_add and queued and not stopped:  # files dropped while busy
            self.start(queued)

    # ── queue ─────────────────────────────────────────────────────────────────────────────────────
    def add_paths(self, paths):
        known = {os.path.normcase(e.path) for e in self.entries.values()}
        new, skipped, gone = [], [], []
        for p in paths:
            p = os.path.abspath(p)
            kind = source_kind(p)
            if not os.path.exists(p):
                gone.append(p)
            elif not kind:
                skipped.append(os.path.basename(p))
            elif os.path.normcase(p) in known:
                continue
            else:
                iid = self.tree.insert("", "end", text=os.path.basename(p) or p)
                e = QueueEntry(iid, p, kind)
                if kind == "image":
                    e.frames = "1"
                elif kind == "folder":
                    try:
                        e.frames = str(sum(os.path.splitext(f)[1].lower() in IMAGE_EXT for f in os.listdir(p)))
                    except OSError as exc:
                        self.log(f"[queue] {p}: {exc}")
                self.entries[iid] = e
                self.order.append(iid)
                known.add(os.path.normcase(p))
                new.append(iid)
                self._row(e)
        if gone:
            self.log("[queue] not found: " + ", ".join(gone))
            self.show_problem(f"{len(gone)} item(s) not added because the file does not exist: {gone[0]}\n"
                              "Files dragged out of a zip or a browser are temporary: save them to a folder first.")
        if skipped:
            self.log(f"[queue] unsupported: {', '.join(skipped)}")
            self.status_var.set(f"Skipped {len(skipped)} unsupported file(s): {', '.join(skipped)[:80]}")
        elif not new and not gone and paths:
            self.status_var.set("Already in the list")
        if not new:
            return
        self.tree.selection_set(new[0])
        self.tree.see(new[0])
        self._refresh_queue()
        if self.opts.start_on_add:
            if not self.ready:
                self.start_when_ready = True
            elif self.worker is None:
                self.start([i for i in self.order if self.entries[i].state == "queued"])

    def add_files(self):
        from tkinter import filedialog
        sel = filedialog.askopenfilenames(parent=self.root, filetypes=[
            ("Everything supported", " ".join("*" + x for x in sorted(IMAGE_EXT | VIDEO_EXT | CONTAINER_EXT))),
            ("Images", " ".join("*" + x for x in sorted(IMAGE_EXT))),
            ("Videos", " ".join("*" + x for x in sorted(VIDEO_EXT))), ("MNG", "*.mng"), ("All files", "*.*")])
        if sel:
            self.add_paths(list(sel))

    def add_folder(self):
        from tkinter import filedialog
        sel = filedialog.askdirectory(parent=self.root)
        if sel:
            self.add_paths([sel])

    def _remove(self, iids):
        for iid in iids:
            if self.worker is not None and self.entries[iid].state in ("working", "queued"):
                continue
            self.tree.delete(iid)
            del self.entries[iid]
            self.order.remove(iid)
        if not self.order:
            self.seq_next, self.claimed = 1, {}  # an emptied list starts a new batch
        self._refresh_queue()

    def remove_selected(self):
        self._remove(list(self.tree.selection()))

    def clear_done(self):
        self._remove([i for i in self.order if self.entries[i].state == "done"])

    def clear_all(self):
        self._remove(list(self.order))

    def _selected(self):
        sel = self.tree.selection()
        return self.entries.get(sel[0]) if sel else None

    def _context(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
            self.menu.tk_popup(event.x_root, event.y_root)

    # ── preview ───────────────────────────────────────────────────────────────────────────────────
    def _set_back(self):
        self.opts.preview_back = self.back_var.get()
        self.preview.back = PREVIEW_BACKS.get(self.opts.preview_back)
        self.preview.redraw()

    def show_preview(self):
        """Decode the selected row's images on a thread; stale results are dropped by token."""
        e = self._selected()
        self.preview_token += 1
        if e is None:
            self.preview.set(0, None, "Select a row to see it here" if self.order else "")
            self.preview.set(1, None, "")
            return
        threading.Thread(target=self._load_preview, args=(self.preview_token, e.path, e.kind, e.output, e.state, e.status, e.error),
                         daemon=True).start()

    def _load_preview(self, token, path, kind, output, state, status, error):
        src = out = None
        no_src = "No preview"
        text = f"Result: {status.lower()}"
        try:
            if kind == "image":
                with Image.open(path) as im:
                    src = im.convert("RGBA")
            elif kind == "video":
                src = Image.fromarray(cv2.cvtColor(first_frame(path), cv2.COLOR_BGR2RGB))
            else:
                src = Image.fromarray(first_item(path).rgb())
        except Exception as exc:
            no_src = "Cannot open this: " + (why_unreadable(path, exc) if kind == "image" else str(exc))
            self.log(f"[preview] {path}: {exc}")
        if output:
            try:
                with Image.open(output) as im:
                    out = im.convert("RGBA")
            except FileNotFoundError:
                text = f"The result is no longer at\n{output}"
            except Exception as exc:
                text = f"Cannot open the result: {exc}"
        elif state == "failed":
            text = f"Failed: {error}" if error else "Failed. The log says why."
        self._post("preview", token, src, out, text, path, no_src)

    def _on_preview(self, token, src, out, text, path, no_src):
        if token != self.preview_token:
            return
        if path != getattr(self, "_preview_path", None):
            self._preview_path = path
            self.preview.fit()
        self.preview.set(0, src, no_src)
        self.preview.set(1, out, text)

    # ── actions ───────────────────────────────────────────────────────────────────────────────────
    def _show_log(self, on):
        self.opts.show_log = on
        self.log_btn.config(text="Hide log" if on else "Show log")
        if on:
            self.log_frame.pack(fill="x")
        else:
            self.log_frame.pack_forget()

    def toggle_log(self):
        self._show_log(not self.opts.show_log)

    def open_output(self):
        e = self._selected()
        path = os.path.dirname(e.output) if e and e.output else self.opts.output.strip() or (default_output_for(e.path) if e else "")
        if path and os.path.isdir(path):
            _open_in_shell(path)
        else:
            self.status_var.set("The output folder does not exist until something is cut out")

    def open_selected_output(self):
        e = self._selected()
        if e and e.output and os.path.exists(e.output):
            _open_in_shell(e.output if e.kind == "image" else os.path.dirname(e.output))

    def calibrate_selected(self):
        from tkinter import messagebox
        e = self._selected()
        if not e or e.kind != "video":
            messagebox.showinfo("Markers", "Select a video in the list first.", parent=self.root)
            return
        try:
            calibrate(self.root, e.path, log=self.log)
        except Exception as exc:
            messagebox.showerror("Markers", str(exc), parent=self.root)

    def run_clicked(self):
        if self.worker is not None:
            self.stop()
        else:
            self.start(self._targets()[0])

    def redo_selected(self):
        sel = set(self.tree.selection())
        self.start([i for i in self.order if i in sel])

    def stop(self):
        if self.worker is not None:
            self.cancel.set()
            self._refresh_run()

    def start(self, rows):
        if self.worker is not None or not rows or not self.ready:
            return
        self._sync()
        bad = ENGINES[self.opts.engine].problem(self.opts)
        if bad:
            self.show_problem(f"{ENGINE_TITLES[self.opts.engine]} cannot run: {bad}", self.open_setup, "Open Setup...")
            return
        self.banner.grid_remove()
        self._save()
        self.cancel.clear()
        self.progress_var.set(0)
        opts = Options(**asdict(self.opts))
        todo = [self.entries[i] for i in rows]
        for e in todo:
            e.state, e.status = "queued", "Queued"
            self._row(e)
        self.worker = threading.Thread(target=self._work, args=(todo, opts, self._made_with(opts), self.seq_next), daemon=True)
        self._refresh_run()
        self.worker.start()

    def _work(self, todo, opts: Options, made_with: str, seq_next: int):
        t0 = time.monotonic()
        written = failed = 0
        left = list(todo)
        reasons = []  # (source name, why)
        sheer = []  # rows that look like they need the see-through option
        try:
            self._post("status", "Loading model...")
            engine = self.cache.get(opts, log=self.log)
            self.log(f"[run] {engine.device_info()} | {len(todo)} source(s)")
            if engine.warning:
                self._post("problem", engine.warning, ENGINE_COMPONENT[opts.engine])
            self._post("status", "Cutting out...")
            for n, e in enumerate(todo):
                if self.cancel.is_set():
                    break
                self._post("row", e.iid, "working", "Working...", "", "", made_with)

                def progress(i, total, last, e=e, n=n):
                    self._post("progress", (n + i / total) / len(todo))
                    self._post("status", f"{os.path.basename(e.path)}  {i} / {total}")
                    if total > 1 and i % 5 == 0:
                        self._post("row", e.iid, "working", f"Working {i} / {total}", last, str(total), "")

                errors, notes = [], []
                e.error = ""
                try:
                    out_dir = opts.output.strip() or default_output_for(e.path)
                    os.makedirs(out_dir, exist_ok=True)
                    counter = None
                    if opts.naming == "sequence":
                        e.seq0 = seq_next if e.seq0 is None else e.seq0
                        counter = [e.seq0 - 1]
                    ok, bad, last, total = process_source(engine, e.path, opts, out_dir, log=self.log, progress=progress,
                                                          cancel=self.cancel, counter=counter, claimed=self.claimed,
                                                          errors=errors, keep=tuple(e.keep), notes=notes)
                    if SHEER_HINT in notes:
                        sheer.append(e.iid)
                    elif notes:
                        self.log(f"[sheer] {os.path.basename(e.path)}: {notes[0]}")
                        self._post("problem", f"{os.path.basename(e.path)}: {notes[0]}", "")
                    if counter:
                        seq_next = max(seq_next, counter[0] + 1)
                    written += ok
                    failed += bad
                    if bad:
                        e.error = errors[0]
                        reasons.append((os.path.basename(e.path), errors[0]))
                        row = ("failed", f"Failed {bad} of {total}" if total > 1 else "Failed")
                    elif ok < total:
                        row = ("stopped", f"Stopped at {ok} / {total}")
                    else:
                        row = ("done", "Done")
                    self._post("row", e.iid, *row, last, str(total), "")
                except Exception as exc:
                    failed += 1
                    e.error = str(exc)
                    reasons.append((os.path.basename(e.path), str(exc)))
                    self.log(f"[failed] {e.path}: {exc}")
                    self._post("row", e.iid, "failed", "Failed", "", "", "")
                left.remove(e)
            if sheer and not reasons:
                self._post("sheer_found", sheer)
            if reasons:
                more = f"  (and {len(reasons) - 1} more; select a row to see its reason)" if len(reasons) > 1 else ""
                self._post("problem", f"{reasons[0][0]}: {reasons[0][1]}{more}", "")
            self._post("status", f"{'Stopped' if self.cancel.is_set() else 'Finished'}: {written} written, {failed} failed, "
                                 f"{time.monotonic() - t0:.1f} s")
            self.log(f"[run] {written} written, {failed} failed, {time.monotonic() - t0:.1f} s")
        except BaseException as exc:  # includes SystemExit raised inside third-party packages
            import traceback
            self.log(traceback.format_exc())
            for e in left:
                self._post("row", e.iid, "failed", "Failed", "", "", "")
            self._post("problem", f"{ENGINE_TITLES[opts.engine]} did not load: {str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__}",
                       ENGINE_COMPONENT[opts.engine])
            self._post("status", "Failed")
        finally:
            self._post("finished", seq_next)

    # ── setup window ──────────────────────────────────────────────────────────────────────────────
    def open_setup(self):
        tk, ttk, px = self.tk, self.ttk, self.px
        if self.setup_win is not None and self.setup_win.winfo_exists():
            self.setup_win.lift()
            return
        w = self.setup_win = tk.Toplevel(self.root)
        w.title("Setup")
        w.configure(bg=THEME["panel"])
        w.transient(self.root)
        f = ttk.Frame(w, style="Panel.TFrame", padding=px(14))
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Python used by this tool", style="Head.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(f, text="Each Python has its own packages. The one you pick is used however the tool is started.",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, px(6)))
        lst = ttk.Frame(f, style="Panel.TFrame")
        lst.grid(row=2, column=0, columnspan=3, sticky="ew")
        lst.columnconfigure(0, weight=1)
        ttk.Label(lst, text="Looking for Python installs...", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="Packages in the current Python", style="Head.TLabel").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(px(16), 0))
        ttk.Label(f, text="Installing closes this tool, runs pip in a console, then opens the tool again.",
                  style="Muted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", pady=(0, px(6)))
        for r, (name, ok, text) in enumerate(self._component_states(), 5):
            ttk.Label(f, text=COMPONENTS[name], style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=px(4))
            ttk.Label(f, text=text, style="Muted.TLabel", foreground=THEME["ok"] if ok else THEME["warn"],
                      wraplength=px(330), justify="left").grid(row=r, column=1, sticky="w", padx=px(14))
            ttk.Button(f, text="Reinstall" if ok else "Install", command=lambda n=name: self._repair(n)).grid(row=r, column=2, sticky="e")

        def scan():
            self._post("pythons", w, lst, [(p, probe_python(p)) for p in find_pythons()])

        threading.Thread(target=scan, daemon=True).start()

    def _component_states(self) -> list:
        d = installed_dists()
        ok, why = _ORT_CUDA or (False, "")
        states = []
        rembg_ok = ok and "rembg" in d
        states.append(("rembg_gpu", rembg_ok, "Working on the GPU" if rembg_ok else
                       why if "rembg" in d and why else "Not installed" if "rembg" not in d else "Not tested yet"))
        t_ok = any(x.startswith("cuda") for x, _ in self.devices) and "torch" in d
        states.append(("torch", t_ok, f"{d['torch']}, GPU available" if t_ok else
                       f"{d['torch']}, cannot use the GPU" if "torch" in d else "Not installed"))
        for name, cls in (("transparent_bg", TransBgEngine), ("birefnet", BiRefNetEngine)):
            a = cls.available()
            states.append((name, a, "Installed" if a else "Not installed"))
        a = ck_installed()
        states.append(("corridorkey", a, "Installed, separate from the Pythons above" if a else
                       "Not installed. About 9 GB to download; gets its own folder and Python"))
        return states

    def _on_pythons(self, win, frame, rows):
        ttk, px = self.ttk, self.px
        if not win.winfo_exists():
            return
        for c in frame.winfo_children():
            c.destroy()
        for r, (exe, info) in enumerate(rows):
            cur = _same_path(exe, console_python(sys.executable)) or (is_store_python(exe) and is_store_python(sys.executable)
                                                                      and info.get("version") == sys.version.split()[0])
            pk = info.get("packages", {})
            have = [f"{k} {pk[k]}" for k in ("torch", "onnxruntime-gpu", "onnxruntime", "rembg", "transparent-background") if k in pk]
            kind = "Microsoft Store" if is_store_python(exe) else "regular install"
            head = f"Python {info.get('version', '?')} ({kind}){'  - in use' if cur else ''}"
            box = ttk.Frame(frame, style="Panel.TFrame")
            box.grid(row=r, column=0, sticky="ew", pady=px(4))
            ttk.Label(box, text=head, style="Panel.TLabel").pack(anchor="w")
            ttk.Label(box, text=exe + "\n" + (", ".join(have) or ("no AI packages" if info else "could not be started")),
                      style="Muted.TLabel", wraplength=px(600), justify="left").pack(anchor="w")
            if info:
                ttk.Button(frame, text="Always use this" if cur else "Use this", command=lambda p=exe, c=cur: self._use_python(p, c)).grid(
                    row=r, column=1, sticky="e", padx=(px(12), 0))

    def _use_python(self, exe, current):
        write_python_choice(exe)
        if current:
            self.status_var.set("This Python will be used every time")
            self.setup_win.destroy()
        elif self._idle(lambda: self._use_python(exe, current)):
            self._save()
            spawn_self(exe, "--this-python")
            self.on_close()

    def _repair(self, name):
        if name == "corridorkey":
            from tkinter import messagebox
            if not messagebox.askokcancel("Install CorridorKey 2.0", CK_TERMS + "\n\nDownload about 9 GB and install it?",
                                          parent=self.setup_win or self.root):
                return
        if self._idle(lambda: self._repair(name)):
            self._save()
            spawn_self(console_python(sys.executable), "--repair", name)
            self.on_close()

    def _idle(self, retry) -> bool:
        """True when nothing is running; otherwise stop the run and call `retry` once it has ended."""
        if self.worker is None:
            return True
        self.after_stop = retry
        self.stop()
        self.status_var.set("Stopping after the current image, then continuing...")
        return False

    def _save(self):
        self.opts.geometry = self.root.geometry() if self.root.state() == "normal" else self.opts.geometry
        save_settings(self.opts)

    def on_close(self):
        self._sync()
        self._save()
        self.cancel.set()
        if self.worker is None:
            self.cache.close()
        elif self.cache.engine is not None:  # mid-run: the helper process must not outlive the window
            self.cache.engine.close()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def _open_in_shell(path):
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606 - user-chosen local path
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", path])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════════════════════════════════════
def main(argv=None):
    ap = argparse.ArgumentParser(description="AI background removal (multi-engine)")
    ap.add_argument("paths", nargs="*", help="images, folders, videos or .mng files")
    ap.add_argument("--source", default=None, help="(legacy) a single source path; added to `paths`")
    ap.add_argument("--output", default="", help="output folder (default: AI_Cutouts beside each source)")
    ap.add_argument("--headless", action="store_true", help="process and exit (no window)")
    ap.add_argument("--engine", default=None, choices=list(ENGINES))
    ap.add_argument("--device", default=None, help="auto | cpu | cuda:0 | dml:0")
    ap.add_argument("--model", default=None, help="rembg model (see --list-models)")
    ap.add_argument("--variant", default=None, choices=list(BIREFNET_VARIANTS), help="BiRefNet variant")
    ap.add_argument("--repo", default=None, help="custom Hugging Face repo for the birefnet engine")
    ap.add_argument("--tb-mode", default=None, choices=TransBgEngine.MODES)
    ap.add_argument("--modnet-repo", default=None)
    ap.add_argument("--modnet-ckpt", default=None)
    ap.add_argument("--modnet-ref-size", type=int, default=None)
    ap.add_argument("--post", default=None, choices=list(POST_LABELS))
    ap.add_argument("--no-decontaminate", action="store_true", help="keep the original edge colours")
    ap.add_argument("--sheer", nargs="?", const="", default=None, metavar="#RRGGBB",
                    help="solve see-through fabric on a plain background; optional fabric colour")
    ap.add_argument("--sheer-opacity", type=int, default=None, metavar="0-75", help="higher = more solid (default 28)")
    ap.add_argument("--trim", type=int, default=None, metavar="PAD", help="crop to content with PAD px padding")
    ap.add_argument("--naming", default=None, choices=["keep", "sequence"])
    ap.add_argument("--suffix", default=None)
    ap.add_argument("--no-overwrite", action="store_true")
    ap.add_argument("--chroma", default=None, choices=[k.split()[0].lower() for k in CHROMA_PRESETS if CHROMA_PRESETS[k]],
                    help="composite onto a solid colour instead of transparent")
    ap.add_argument("--no-stabilize", action="store_true")
    ap.add_argument("--dump-frames", metavar="DIR", default=None, help="write raw .mng frames to DIR and exit")
    ap.add_argument("--list-models", action="store_true", help="list engines and models, then exit")
    ap.add_argument("--gpu-info", action="store_true", help="print GPU / onnxruntime / torch diagnostics, then exit")
    ap.add_argument("--this-python", action="store_true", help="do not switch to another installed Python")
    ap.add_argument("--switched-from", default="", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    paths = list(a.paths) + ([a.source] if a.source else [])

    if a.gpu_info:
        for line in gpu_report():
            print(line)
        print("devices:", detect_devices())
        return 0

    if a.list_models:
        for e in ENGINES.values():
            print(f"{e.name:15s} {'OK ' if e.available() else '-- '} {e.label}" +
                  ("" if e.available() else f"   [{e.requires}]"))
        print("\nrembg models:")
        for m in rembg_models():
            print(f"  {m:24s} {_REMBG_HINTS.get(m, '')}")
        print("\nbirefnet variants:")
        for k, (repo, size) in BIREFNET_VARIANTS.items():
            print(f"  {k:40s} {repo}  {'dynamic' if size is None else '%dx%d' % size}")
        return 0

    if a.dump_frames:
        os.makedirs(a.dump_frames, exist_ok=True)
        n = 0
        for src in paths:
            items = build_items(src)
            for i, it in enumerate(items):
                if it.data is not None:
                    with open(os.path.join(a.dump_frames, f"{i + 1:0{max(4, len(str(len(items))))}d}.png"), "wb") as fh:
                        fh.write(it.data)
                    n += 1
        print(f"Dumped {n} frame(s) -> {a.dump_frames}")
        return 0

    o = load_settings()
    for k, v in (("engine", a.engine), ("device", a.device), ("model", a.model), ("variant", a.variant),
                 ("repo", a.repo), ("tb_mode", a.tb_mode), ("modnet_repo", a.modnet_repo),
                 ("modnet_ckpt", a.modnet_ckpt), ("modnet_ref_size", a.modnet_ref_size), ("post", a.post),
                 ("naming", a.naming), ("suffix", a.suffix)):
        if v is not None:
            setattr(o, k, v)
    if a.output:
        o.output = a.output
    if a.no_decontaminate:
        o.decontaminate = False
    if a.sheer is not None:
        if a.sheer and not re.fullmatch(r"#[0-9a-fA-F]{6}", a.sheer):
            ap.error("--sheer colour must look like #cfa8e0")
        o.sheer, o.sheer_color = True, a.sheer
    if a.sheer_opacity is not None:
        o.sheer_opacity = max(0, min(75, a.sheer_opacity))
    if a.trim is not None:
        o.trim, o.pad = True, a.trim
    if a.no_overwrite:
        o.overwrite = False
    if a.no_stabilize:
        o.stabilize = False
    if a.chroma:
        o.chroma = next(k for k in CHROMA_PRESETS if k.split()[0].lower() == a.chroma)

    if not a.headless:
        App(paths, o, a.switched_from).run()
        return 0

    if not paths:
        print("no input paths")
        return 1
    if not HAS_CV2 or not HAS_PIL:
        print("pip install pillow opencv-python numpy")
        return 1
    bad = ENGINES[o.engine].problem(o)
    if bad:
        print(f"{o.engine}: {bad}  {ENGINES[o.engine].requires}")
        return 1
    engine = EngineCache().get(o)
    print(f"Engine: {engine.device_info()}  post={o.post}  decontaminate={o.decontaminate}  "
          f"trim={o.pad if o.trim else 'off'}  bg={o.chroma}")
    ok = fail = 0
    t0 = time.time()
    counter = [0] if o.naming == "sequence" else None
    claimed: dict = {}
    for src in paths:
        out = o.output or default_output_for(src)
        os.makedirs(out, exist_ok=True)

        def progress(i, total, last, src=src):
            print(f"  [{i}/{total}] {os.path.basename(src)} -> {os.path.basename(last) if last else '(failed)'}")

        try:
            k, f, _, _ = process_source(engine, src, o, out, progress=progress, counter=counter, claimed=claimed)
            ok += k
            fail += f
        except Exception as e:
            print(f"  FAIL {src}: {e}")
            fail += 1
    print(f"\nDone: {ok} ok, {fail} failed, {time.time() - t0:.1f}s")
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
