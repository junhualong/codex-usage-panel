"""Build an allowlisted, self-contained Windows x64 portable release."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app_runtime import VERSION

APP = "CodexUsagePanel"
DOCUMENTS = ("README.md", "使用说明.txt", "config.example.json", "LICENSE", "PRIVACY.md",
             "THIRD_PARTY_NOTICES.md", "docs/screenshots/mini.png", "docs/screenshots/details.png",
             "docs/screenshots/more.png", "docs/screenshots/light.png", "docs/screenshots/icons.png")
LICENSES = ("Python.txt", "Tk.txt", "Tcl.txt", "pyinstaller-COPYING.txt",
            "pywin32-win32-license.txt", "pywin32-win32com-License.txt", "Pillow-licenses-LICENSE")
REQUIRED = {*DOCUMENTS, *(f"licenses/{name}" for name in LICENSES),
            f"{APP}.exe", "panel.ico", "build-info.json", "_internal/python312.dll"}


def output_path(preview=False, tag=None):
    if tag is not None and tag != f"v{VERSION}":
        raise ValueError(f"Tag {tag!r} does not match app_runtime.VERSION v{VERSION}")
    directory = ROOT / "dist"
    if preview:
        return directory / "preview" / f"{APP}-v{VERSION}-preview-windows-x64.zip"
    return directory / f"{APP}-v{VERSION}-windows-x64.zip"


def bundle_files(app):
    """Only ship named application files and PyInstaller's runtime tree."""
    files = {}
    for directory, dirs, names in app.walk():
        for name in dirs + names:
            path = directory / name
            if path.is_symlink() or path.is_junction():
                raise RuntimeError(f"Refusing to package a linked path: {path}")
        for name in names:
            path = directory / name
            rel = path.relative_to(app).as_posix()
            if rel not in REQUIRED:
                if (not rel.startswith("_internal/") or any(p.startswith(".") for p in rel.split("/"))
                        or path.suffix.lower() in {".json", ".jsonl", ".log", ".lnk", ".tmp", ".db", ".pem", ".key"}
                        or ".sqlite" in name.lower()):
                    raise RuntimeError(f"Refusing to package local or unexpected data: {rel}")
            files[rel] = path
    missing = sorted(REQUIRED - files.keys())
    if missing:
        raise RuntimeError(f"Missing required package files: {missing}")
    return files


def smoke_test(bundle, folder):
    """Inspect the extracted EXE without opening the panel or registering a startup item."""
    bundle.extractall(folder)
    exe = folder / APP / f"{APP}.exe"
    profile = folder / "test profile"
    profile.mkdir()
    report = profile / "inspect.json"
    config = {"sessions_root": str(profile / "sessions"), "desktop_logs_root": str(profile / "logs")}
    (profile / "config.json").write_text(json.dumps(config), encoding="utf-8")
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY", "VIRTUAL_ENV", "CODEX_HOME"):
        env.pop(key, None)
    subprocess.run([str(exe), "--inspect", "--data-dir", str(profile), "--report", str(report)],
                   cwd=folder, env=env, check=True, timeout=45, capture_output=True)
    info = json.loads(report.read_text(encoding="utf-8"))
    if (not info["frozen"] or info["version"] != VERSION or info["build"] != VERSION
            or Path(info["app_dir"]) != exe.parent or Path(info["state_dir"]) != profile
            or info["watcher_running"] or info["panel_running"]):
        raise RuntimeError("Portable EXE failed isolated inspection")
    print(f"Isolated EXE inspection passed for v{VERSION}")


def package(app, archive, inspect_exe=False):
    files = bundle_files(app)
    # Keep unfinished builds and inspection reports out of the uploaded artifacts.
    with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".pack-") as tmp:
        candidate = Path(tmp) / archive.name
        with zipfile.ZipFile(candidate, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
            for rel, path in sorted(files.items()):
                bundle.write(path, f"{APP}/{rel}")
        with zipfile.ZipFile(candidate) as bundle:
            if bundle.testzip() or bundle.namelist() != sorted(f"{APP}/{rel}" for rel in files):
                raise RuntimeError("ZIP integrity or file list mismatch")
            for rel in DOCUMENTS:
                if bundle.read(f"{APP}/{rel}") != (ROOT / rel).read_bytes():
                    raise RuntimeError(f"Bundled document differs from source: {rel}")
            if inspect_exe:
                smoke_test(bundle, Path(tmp) / "inspection")
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        checksums = Path(tmp) / "SHA256SUMS.txt"
        checksums.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
        candidate.replace(archive)
        checksums.replace(archive.parent / checksums.name)
    print(json.dumps({"archive": str(archive), "bytes": archive.stat().st_size, "sha256": digest,
                      "files": len(files)}, ensure_ascii=False))


def icon(path):
    # Original application icon: a compact usage chart, no external artwork.
    size = 48
    pixels = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            color = (28, 30, 36, 255)
            if 9 <= x < 16 and 25 <= y < 37:
                color = (142, 214, 178, 255)
            if 21 <= x < 28 and 17 <= y < 37:
                color = (158, 213, 255, 255)
            if 33 <= x < 40 and 9 <= y < 37:
                color = (158, 213, 255, 255)
            r, g, b, a = color
            pixels.extend((b, g, r, a))
    dib = struct.pack("<IIIHHIIIIII", 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    dib += pixels + bytes(((size + 31) // 32) * 4 * size)
    path.write_bytes(struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(dib), 22) + dib)


def collect_licenses(target):
    target.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    required = {"Python.txt": base / "LICENSE.txt", "Tk.txt": base / "tcl" / "tk8.6" / "license.terms",
                "Tcl.txt": ROOT / "packaging" / "licenses" / "Tcl.txt"}
    for name, source in required.items():
        if not source.is_file():
            raise FileNotFoundError(f"Required bundled license: {source}")
        shutil.copyfile(source, target / name)
    for package, suffixes in {"pyinstaller": ("COPYING.txt",),
                              "pywin32": ("win32/license.txt", "win32com/License.txt"),
                              "Pillow": ("licenses/LICENSE",)}.items():
        distribution = importlib.metadata.distribution(package)
        for suffix in suffixes:
            match = next((file for file in distribution.files if str(file).endswith(suffix)), None)
            if match is None:
                raise FileNotFoundError(f"Missing {package} license: {suffix}")
            name = package + "-" + suffix.replace("/", "-")
            shutil.copyfile(distribution.locate_file(match), target / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="Build separately in dist/preview")
    mode.add_argument("--tag", help="Require this release tag to match the application version")
    parser.add_argument("--smoke-test", action="store_true", help="Run --inspect on the extracted EXE")
    args = parser.parse_args()
    try:
        archive = output_path(args.preview, args.tag)
    except ValueError as exc:
        parser.error(str(exc))
    if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().lower() not in ("amd64", "x86_64"):
        raise SystemExit("Build using Windows x64 and 64-bit Python 3.12 with Tk.")
    if sys.version_info[:2] != (3, 12):
        raise SystemExit("The release is pinned to Python 3.12.")
    work = ROOT / ".local" / "build"
    dist = archive.parent
    if not args.preview and archive.exists():
        parser.error(f"{archive.name} already exists. Use --preview or a clean release workspace.")
    work.mkdir(parents=True, exist_ok=True)
    dist.mkdir(parents=True, exist_ok=True)
    app_icon = work / "panel.ico"
    icon(app_icon)
    numbers = tuple(int(x) for x in VERSION.split(".")) + (0,)
    version_file = work / "version_info.txt"
    version_file.write_text(
        f"VSVersionInfo(ffi=FixedFileInfo(filevers={numbers!r}, prodvers={numbers!r}, mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)), "
        f"kids=[StringFileInfo([StringTable('040904B0', [StringStruct('FileDescription', 'Codex Usage Panel'), StringStruct('ProductName', 'Codex Usage Panel'), "
        f"StringStruct('FileVersion', '{VERSION}'), StringStruct('ProductVersion', '{VERSION}'), StringStruct('OriginalFilename', 'CodexUsagePanel.exe')])]), "
        "VarFileInfo([VarStruct('Translation', [1033, 1200])])])", encoding="utf-8")
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed", "--noupx",
        "--name", "CodexUsagePanel", "--icon", str(app_icon), "--version-file", str(version_file),
        "--distpath", str(dist), "--workpath", str(work / "pyinstaller"), "--specpath", str(work),
        "--hidden-import", "win32com.client.dynamic", str(ROOT / "launcher.py"),
    ], cwd=ROOT, check=True)
    app = dist / "CodexUsagePanel"
    shutil.copyfile(app_icon, app / "panel.ico")
    for name in DOCUMENTS:
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, app / name)
    collect_licenses(app / "licenses")
    manifest = {"version": VERSION, "preview": args.preview, "python": platform.python_version(), "platform": platform.platform(),
                "dependencies": {name: importlib.metadata.version(name) for name in ("pyinstaller", "pyinstaller-hooks-contrib", "pywin32", "Pillow")}}
    (app / "build-info.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    package(app, archive, args.smoke_test)


if __name__ == "__main__":
    main()
