import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import pytest


PROJECT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, PROJECT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load("windows_launcher")
bundle = load("build_windows_bundle")


def test_data_dir_setting_moves_database_and_media_only(tmp_path):
    code = (
        "from school_library import settings as s;"
        "print(s.DATABASES['default']['NAME']); print(s.MEDIA_ROOT); print(s.STATICFILES_DIRS[0])"
    )
    env = {**os.environ, "BIBLIO_DATA_DIR": str(tmp_path)}
    lines = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, env=env,
                           check=True, capture_output=True, text=True).stdout.splitlines()
    assert lines == [str(tmp_path / "db.sqlite3"), str(tmp_path / "media"), str(PROJECT / "static")]


def test_without_data_dir_the_database_stays_in_the_project():
    env = {key: value for key, value in os.environ.items() if key != "BIBLIO_DATA_DIR"}
    output = subprocess.run(
        [sys.executable, "-c", "from school_library import settings as s; print(s.DATABASES['default']['NAME'])"],
        cwd=PROJECT, env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert output == str(PROJECT / "db.sqlite3")


def test_prepare_creates_private_data_folder_and_local_only_environment(tmp_path, monkeypatch):
    for key in ("BIBLIO_DATA_DIR", "DJANGO_ALLOWED_HOSTS", "DJANGO_SECRET_KEY", "DJANGO_SETTINGS_MODULE"):
        monkeypatch.delenv(key, raising=False)
    data = tmp_path / "donnees"
    launcher.prepare(data)
    assert (data / "media").is_dir()
    secret = (data / ".shelf-school-secret").read_text().strip()
    assert os.environ["DJANGO_SECRET_KEY"] == secret
    assert os.environ["BIBLIO_DATA_DIR"] == str(data)
    assert os.environ["DJANGO_ALLOWED_HOSTS"] == "localhost,127.0.0.1"
    launcher.prepare(data)
    assert os.environ["DJANGO_SECRET_KEY"] == secret


def test_server_running_detects_a_listening_port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert launcher.server_running(port)
    assert not launcher.server_running(port)


def test_backup_goes_to_the_data_folder_by_default(tmp_path):
    import sqlite3
    data = tmp_path / "donnees"
    (data / "media").mkdir(parents=True)
    sqlite3.connect(data / "db.sqlite3").close()
    archive = launcher.backup(data)
    assert archive.parent == data / "sauvegardes"
    assert archive.name.endswith(".tar.gz")


def test_runtime_requirements_exclude_test_tools_and_add_windows_needs():
    requirements = bundle.runtime_requirements()
    assert not [line for line in requirements if line.startswith("pytest")]
    assert any(line.startswith("Django") for line in requirements)
    assert "tzdata" in requirements
    assert "pystray==0.19.5" in bundle.TRAY_REQUIREMENTS


def test_bundle_ships_application_but_no_tests_or_data():
    files = bundle.tracked_app_files()
    assert "manage.py" in files
    assert "library/models.py" in files
    assert not [name for name in files if name.startswith(("tests/", "docs-site/", ".github/"))]
    assert not [name for name in files if name.endswith(".sqlite3") or name.startswith("media/")]


def test_embedded_python_path_includes_application_folder():
    lines = bundle.path_file().split("\r\n")
    assert lines[:4] == [f"python{bundle.PYTHON_TAG}.zip", ".", "Lib\\site-packages", "..\\app"]


def test_french_guide_explains_the_installer():
    guide = (PROJECT / "docs" / "LISEZ-MOI.html").read_text(encoding="utf-8")
    assert '<html lang="fr">' in guide
    assert "Installer-Bibliotheque-" in guide
    # Only the 0.1 takeover section may still name the old backup script.
    assert "Demarrer la bibliotheque.bat" not in guide
    assert guide.count(".bat") == 1 and "Sauvegarder.bat" in guide


def test_usb_backup_needs_exactly_one_key(tmp_path):
    data = tmp_path / "donnees"
    (data / "media").mkdir(parents=True)
    import sqlite3
    sqlite3.connect(data / "db.sqlite3").close()
    assert "Aucune clé USB" in launcher.usb_backup(data, drives=[])
    assert "Plusieurs clés USB" in launcher.usb_backup(data, drives=[tmp_path / "E", tmp_path / "F"])
    key = tmp_path / "cle"
    key.mkdir()
    message = launcher.usb_backup(data, drives=[key])
    assert message.startswith("Sauvegarde créée sur la clé")
    assert len(list(key.glob("*.tar.gz"))) == 1


def test_stop_request_when_nothing_runs_returns_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "launcher_running", lambda: False)
    assert launcher.request_stop(tmp_path, timeout=0)
    assert not (tmp_path / launcher.STOP_FILE).exists()


class FakeServer:
    def __init__(self):
        self.calls = []

    def shutdown(self):
        self.calls.append("shutdown")

    def server_close(self):
        self.calls.append("close")


def test_stop_file_from_the_installer_stops_the_library(tmp_path):
    server = FakeServer()

    def no_tray(data, stop):
        raise RuntimeError("no desktop session")

    (tmp_path / launcher.STOP_FILE).write_text("")
    launcher.run_until_stopped(tmp_path, server, tray_factory=no_tray)
    assert server.calls == ["shutdown", "close"]
    assert not (tmp_path / launcher.STOP_FILE).exists()


def test_tray_menu_stop_stops_the_library(tmp_path):
    server = FakeServer()

    class Tray:
        def __init__(self, stop):
            self.stop_library = stop
            self.visible = False

        def run(self, setup):
            setup(self)
            self.stop_library()

        def notify_started(self):
            pass

        def stop(self):
            pass

    launcher.run_until_stopped(tmp_path, server, tray_factory=lambda data, stop: Tray(stop))
    assert server.calls == ["shutdown", "close"]


def test_server_serves_pages_and_static_files():
    import urllib.request
    server = launcher.make_server(port=0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/css/library.css") as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_icon_file_has_every_windows_size(tmp_path):
    from PIL import Image
    sys.path.insert(0, str(PROJECT / "tools"))
    from app_icon import ICO_SIZES, save_ico
    with Image.open(save_ico(tmp_path / "biblio.ico")) as icon:
        assert sorted(size for size, _ in icon.info["sizes"]) == ICO_SIZES


def test_installer_never_touches_the_data_folder():
    script = (PROJECT / "tools" / "installateur.iss").read_bytes()
    assert script.startswith(b"\xef\xbb\xbf"), "Inno Setup needs UTF-8 with BOM for French text"
    text = script.decode("utf-8-sig")
    assert "PrivilegesRequired=lowest" in text
    assert "AppId={{6F1E3C2A-8B4D-4E7F-9A15-B1B110E7EC01}" in text
    assert "donnees" not in "\n".join(line for line in text.splitlines() if line.startswith("Type:"))
    assert "pythonw.exe" in text and "python.exe\"" not in text
