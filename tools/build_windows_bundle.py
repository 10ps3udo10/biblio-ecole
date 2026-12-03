"""Prepare the files of the Windows installer.

Runs on any OS with network access (Pillow needed for the icon):

    python tools/build_windows_bundle.py

Result: dist/windows/biblio-ecole/ with the embeddable CPython for Windows,
the dependencies' Windows wheels, the tracked application files, the icon and
the French guide. tools/installateur.iss turns that folder into
Installer-Bibliotheque-<VERSION>.exe (Inno Setup, on Windows).
"""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = "3.12.10"
PYTHON_TAG = "312"
EMBED_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
# Pinned on first download over HTTPS from python.org.
EMBED_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"

# Tracked paths copied into app/. Tests, docs site and CI files stay out.
APP_PATHS = [
    "manage.py", "VERSION", "LICENSE", "NOTICE.md",
    "library", "school_library", "templates", "static",
    "tools/app_icon.py", "tools/library_backup.py", "tools/local_install.py", "tools/reprise.py", "tools/windows_launcher.py",
]
# pip evaluates environment markers against the build machine, not Windows,
# so Windows-only dependencies are listed explicitly (tzdata: no system
# zoneinfo database on Windows).
WINDOWS_EXTRA_REQUIREMENTS = ["tzdata", "colorama"]
# Icon near the clock. Installed without dependencies: its macOS/Linux-only
# dependencies would otherwise be requested when building from those systems.
# It needs Pillow (already there through qrcode[pil]) and six.
TRAY_REQUIREMENTS = ["pystray==0.19.5", "six"]


def runtime_requirements(project=PROJECT):
    lines = (project / "requirements.txt").read_text().splitlines()
    kept = [line.strip() for line in lines if line.strip() and not line.startswith(("#", "pytest"))]
    return kept + WINDOWS_EXTRA_REQUIREMENTS


def tracked_app_files(project=PROJECT):
    output = subprocess.run(
        ["git", "ls-files", "-z", "--", *APP_PATHS],
        cwd=project, check=True, capture_output=True,
    ).stdout.decode()
    return [name for name in output.split("\0") if name]


def path_file():
    # Embeddable Python ignores PYTHONPATH; sys.path comes from this file.
    return f"python{PYTHON_TAG}.zip\r\n.\r\nLib\\site-packages\r\n..\\app\r\nimport site\r\n"


def fetch_embed(cache):
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / EMBED_URL.rsplit("/", 1)[1]
    if not archive.exists():
        print(f"Downloading {EMBED_URL}", flush=True)
        with urllib.request.urlopen(EMBED_URL) as response, open(archive, "wb") as output:
            shutil.copyfileobj(response, output)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != EMBED_SHA256:
        archive.unlink()
        raise SystemExit(f"Checksum mismatch for {archive.name}: {digest}")
    return archive


def install_wheels(target, requirements, *options):
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--quiet", "--no-compile",
        "--target", str(target),
        "--platform", "win_amd64", "--implementation", "cp",
        "--python-version", PYTHON_VERSION.rsplit(".", 1)[0], "--abi", f"cp{PYTHON_TAG}",
        "--only-binary=:all:", *options, *requirements,
    ], check=True)


def build(project=PROJECT, output_dir=None):
    output_dir = output_dir or project / "dist"
    root = output_dir / "windows" / "biblio-ecole"
    shutil.rmtree(root, ignore_errors=True)
    python_dir = root / "python"
    with zipfile.ZipFile(fetch_embed(output_dir / "cache")) as embed:
        embed.extractall(python_dir)
    (python_dir / f"python{PYTHON_TAG}._pth").write_text(path_file(), newline="")
    site_packages = python_dir / "Lib" / "site-packages"
    install_wheels(site_packages, runtime_requirements(project))
    install_wheels(site_packages, TRAY_REQUIREMENTS, "--no-deps")
    for name in tracked_app_files(project):
        destination = root / "app" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(project / name, destination)
    shutil.copy2(project / "docs" / "LISEZ-MOI.html", root / "LISEZ-MOI.html")
    sys.path.insert(0, str(project / "tools"))
    from app_icon import save_ico
    save_ico(root / "biblio.ico")
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache)
    print(root)
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, help="output folder (default: dist/)")
    args = parser.parse_args()
    build(output_dir=args.output)


if __name__ == "__main__":
    main()
