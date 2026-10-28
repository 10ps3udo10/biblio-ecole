"""Build the ready-to-unzip Windows package (no installation, no admin rights).

Runs on any OS with network access:

    python tools/build_windows_bundle.py

Result: dist/biblio-ecole-windows-<VERSION>.zip, containing a top folder
biblio-ecole/ with the embeddable CPython for Windows, the dependencies'
Windows wheels, the tracked application files, the .bat launchers and the
French guide.
"""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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
    "tools/library_backup.py", "tools/local_install.py", "tools/windows_launcher.py",
]
# pip evaluates environment markers against the build machine, not Windows,
# so Windows-only dependencies are listed explicitly (tzdata: no system
# zoneinfo database on Windows).
WINDOWS_EXTRA_REQUIREMENTS = ["tzdata", "colorama"]

LAUNCHERS = {
    "Demarrer la bibliotheque.bat": "start",
    "Sauvegarder.bat": "backup",
    "Creer un compte administrateur.bat": "admin",
    "Activer le demarrage automatique.bat": "autostart on",
    "Desactiver le demarrage automatique.bat": "autostart off",
}
LAUNCHER_TITLES = {
    "start": "Bibliotheque de l'ecole - laissez cette fenetre ouverte",
    "backup": "Sauvegarde de la bibliotheque",
    "admin": "Compte administrateur de la bibliotheque",
    "autostart on": "Demarrage automatique",
    "autostart off": "Demarrage automatique",
}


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


def launcher_script(command):
    # ASCII only: cmd.exe reads .bat files in the OEM code page.
    title = LAUNCHER_TITLES[command]
    pause = "if errorlevel 1 pause" if command == "start" else "pause"
    return (
        "@echo off\r\n"
        f"title {title}\r\n"
        f'"%~dp0python\\python.exe" "%~dp0app\\tools\\windows_launcher.py" {command}\r\n'
        f"{pause}\r\n"
    )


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


def install_wheels(target, requirements):
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--quiet", "--no-compile",
        "--target", str(target),
        "--platform", "win_amd64", "--implementation", "cp",
        "--python-version", PYTHON_VERSION.rsplit(".", 1)[0], "--abi", f"cp{PYTHON_TAG}",
        "--only-binary=:all:", *requirements,
    ], check=True)


def build(project=PROJECT, output_dir=None):
    output_dir = output_dir or project / "dist"
    version = (project / "VERSION").read_text().strip()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "biblio-ecole"
        python_dir = root / "python"
        with zipfile.ZipFile(fetch_embed(output_dir / "cache")) as embed:
            embed.extractall(python_dir)
        (python_dir / f"python{PYTHON_TAG}._pth").write_text(path_file(), newline="")
        install_wheels(python_dir / "Lib" / "site-packages", runtime_requirements(project))
        for name in tracked_app_files(project):
            destination = root / "app" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / name, destination)
        for name, command in LAUNCHERS.items():
            (root / name).write_text(launcher_script(command), encoding="ascii", newline="")
        shutil.copy2(project / "docs" / "LISEZ-MOI.html", root / "LISEZ-MOI.html")
        output_dir.mkdir(exist_ok=True)
        bundle = output_dir / f"biblio-ecole-windows-{version}.zip"
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    archive.write(path, path.relative_to(root.parent).as_posix())
    print(bundle)
    return bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, help="output folder (default: dist/)")
    args = parser.parse_args()
    build(output_dir=args.output)


if __name__ == "__main__":
    main()
