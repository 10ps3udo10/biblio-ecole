import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys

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


def test_autostart_writes_and_removes_startup_launcher(tmp_path):
    package = tmp_path / "biblio-ecole"
    folder = tmp_path / "Startup"
    target = launcher.autostart(True, package=package, folder=folder)
    assert target == folder / launcher.STARTUP_FILE
    content = target.read_bytes().decode()
    assert content == f'@echo off\r\nstart "Bibliotheque" /min "{package / launcher.START_SCRIPT}"\r\n'
    launcher.autostart(False, package=package, folder=folder)
    assert not target.exists()
    launcher.autostart(False, package=package, folder=folder)


@pytest.mark.parametrize("answer, expected", [("", None), ("e", Path("E:\\")), (" F: ", Path("F:\\")), ("G:\\", Path("G:\\"))])
def test_backup_destination_accepts_a_drive_letter(monkeypatch, tmp_path, answer, expected):
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    assert launcher.ask_backup_destination(tmp_path) == expected


@pytest.mark.parametrize("answer", ["EF", "1", "clé"])
def test_backup_destination_rejects_anything_else(monkeypatch, tmp_path, answer):
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    with pytest.raises(ValueError):
        launcher.ask_backup_destination(tmp_path)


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


def test_bundle_ships_application_but_no_tests_or_data():
    files = bundle.tracked_app_files()
    assert "manage.py" in files
    assert "library/models.py" in files
    assert not [name for name in files if name.startswith(("tests/", "docs-site/", ".github/"))]
    assert not [name for name in files if name.endswith(".sqlite3") or name.startswith("media/")]


def test_launchers_are_ascii_batch_files_calling_the_embedded_python():
    for name, command in bundle.LAUNCHERS.items():
        name.encode("ascii")
        script = bundle.launcher_script(command)
        script.encode("ascii")
        assert script.startswith("@echo off\r\n")
        assert f'"%~dp0python\\python.exe" "%~dp0app\\tools\\windows_launcher.py" {command}\r\n' in script
    assert launcher.START_SCRIPT in bundle.LAUNCHERS


def test_embedded_python_path_includes_application_folder():
    lines = bundle.path_file().split("\r\n")
    assert lines[:4] == [f"python{bundle.PYTHON_TAG}.zip", ".", "Lib\\site-packages", "..\\app"]


def test_french_guide_is_shipped():
    guide = (PROJECT / "docs" / "LISEZ-MOI.html").read_text(encoding="utf-8")
    assert '<html lang="fr">' in guide
    for script in bundle.LAUNCHERS:
        assert script in guide
