"""Reprise des données d'une version 0.1 (paquet ZIP) par l'installateur."""
import hashlib
import importlib.util
from pathlib import Path
import sqlite3

import pytest


PROJECT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, PROJECT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load("windows_launcher")
reprise = launcher.reprise


def make_database(path, books=(), borrowers=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE library_book (id INTEGER PRIMARY KEY, title TEXT)")
        connection.execute("CREATE TABLE library_borrower (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE library_loan (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE auth_user (id INTEGER PRIMARY KEY, username TEXT)")
        connection.executemany("INSERT INTO library_book (title) VALUES (?)", [(title,) for title in books])
        connection.executemany("INSERT INTO library_borrower DEFAULT VALUES", [()] * borrowers)
        connection.execute("INSERT INTO auth_user (username) VALUES ('ancienne')")
    connection.close()
    return path


def make_old_package(folder, books=("Le Gruffalo",), borrowers=2):
    (folder / "app").mkdir(parents=True)
    (folder / "app" / "manage.py").write_text("")
    make_database(folder / "donnees" / "db.sqlite3", books, borrowers)
    (folder / "donnees" / "media" / "covers").mkdir(parents=True)
    (folder / "donnees" / "media" / "covers" / "photo.jpg").write_bytes(b"photo")
    (folder / "donnees" / reprise.SECRET_FILE).write_text("ancien-secret\n")
    (folder / "donnees" / "sauvegardes").mkdir()
    (folder / "donnees" / "sauvegardes" / "shelf-school-1.tar.gz").write_bytes(b"x")
    return folder


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def no_backup(data):
    raise AssertionError("no backup expected")


def titles(database):
    with sqlite3.connect(database) as connection:
        rows = [row[0] for row in connection.execute("SELECT title FROM library_book")]
    connection.close()
    return rows


def write_old_startup(folder, package):
    folder.mkdir(parents=True, exist_ok=True)
    script = package / reprise.OLD_START_SCRIPT
    (folder / reprise.OLD_STARTUP_FILE).write_text(f'@echo off\r\nstart "Bibliotheque" /min "{script}"\r\n')


def test_import_copies_database_photos_secret_and_backups_without_touching_the_source(tmp_path):
    old = make_old_package(tmp_path / "biblio-ecole")
    before = digest(old / "donnees" / "db.sqlite3")
    data = tmp_path / "installe" / "donnees"

    counts = reprise.import_old(old, data, backup=no_backup)

    assert counts["library_book"] == 1 and counts["library_borrower"] == 2 and counts["auth_user"] == 1
    assert titles(data / "db.sqlite3") == ["Le Gruffalo"]
    assert (data / "media" / "covers" / "photo.jpg").read_bytes() == b"photo"
    assert (data / reprise.SECRET_FILE).read_text() == "ancien-secret\n"
    assert (data / "sauvegardes" / "ancienne-version" / "shelf-school-1.tar.gz").exists()
    assert str(old) in (data / reprise.NOTE_FILE).read_text(encoding="utf-8")
    assert digest(old / "donnees" / "db.sqlite3") == before
    assert not (data / "db.sqlite3.reprise").exists()


def test_import_never_overwrites_a_library_with_books(tmp_path):
    old = make_old_package(tmp_path / "biblio-ecole")
    data = tmp_path / "donnees"
    make_database(data / "db.sqlite3", books=["Déjà là"])

    with pytest.raises(reprise.ImportRefused) as refused:
        reprise.import_old(old, data, backup=no_backup)

    assert refused.value.code == reprise.ALREADY_DATA
    assert titles(data / "db.sqlite3") == ["Déjà là"]


def test_import_replaces_an_empty_library_after_backing_it_up(tmp_path):
    old = make_old_package(tmp_path / "biblio-ecole")
    data = tmp_path / "donnees"
    make_database(data / "db.sqlite3")
    saved = []

    reprise.import_old(old, data, backup=saved.append)

    assert saved == [data]
    assert titles(data / "db.sqlite3") == ["Le Gruffalo"]


def test_import_waits_until_the_old_black_window_is_closed(tmp_path):
    old = make_old_package(tmp_path / "biblio-ecole")
    data = tmp_path / "donnees"

    with pytest.raises(reprise.ImportRefused) as refused:
        reprise.import_old(old, data, backup=no_backup, old_running=lambda: True)

    assert refused.value.code == reprise.OLD_RUNNING
    assert not (data / "db.sqlite3").exists()


@pytest.mark.parametrize("name", ["vide", "donnees"])
def test_import_rejects_a_folder_without_old_library(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    with pytest.raises(reprise.ImportRefused) as refused:
        reprise.import_old(folder, tmp_path / "donnees", backup=no_backup)
    assert refused.value.code == reprise.INVALID


def test_finder_prefers_the_folder_started_with_windows(tmp_path):
    home = tmp_path / "home"
    in_downloads = make_old_package(home / "Downloads" / "biblio-ecole-windows-0.1.1" / "biblio-ecole")
    in_home = make_old_package(home / "biblio-ecole")
    startup = tmp_path / "Startup"

    assert reprise.find_old_package(home=home, startup=startup) in (in_home, in_downloads)
    write_old_startup(startup, in_downloads)
    assert reprise.find_old_package(home=home, startup=startup) == in_downloads


def test_finder_ignores_the_new_installation_and_incomplete_folders(tmp_path):
    home = tmp_path / "home"
    installed = make_old_package(home / "Documents" / "biblio-ecole")
    (installed / "unins000.exe").write_bytes(b"")
    (home / "Desktop" / "biblio-ecole" / "donnees").mkdir(parents=True)

    assert reprise.find_old_package(home=home, startup=tmp_path / "Startup") is None


def test_old_autostart_is_removed_only_for_the_imported_folder(tmp_path):
    startup = tmp_path / "Startup"
    old = make_old_package(tmp_path / "biblio-ecole")
    write_old_startup(startup, tmp_path / "autre")
    assert not reprise.remove_old_autostart(old, startup=startup)
    assert (startup / reprise.OLD_STARTUP_FILE).exists()
    write_old_startup(startup, old)
    assert reprise.remove_old_autostart(old, startup=startup)
    assert not (startup / reprise.OLD_STARTUP_FILE).exists()


def test_installer_command_finds_imports_and_disables_old_autostart(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "old_version_running", lambda: False)
    home = tmp_path / "home"
    startup = tmp_path / "Startup"
    old = make_old_package(home / "biblio-ecole")
    write_old_startup(startup, old)
    data = tmp_path / "installe" / "donnees"

    code = launcher.import_old_command(data, silent=True, home=home, startup=startup)

    assert code == reprise.OK
    assert titles(data / "db.sqlite3") == ["Le Gruffalo"]
    assert not (startup / reprise.OLD_STARTUP_FILE).exists()
    # Next update: the library has content, nothing is asked or copied again.
    assert launcher.import_old_command(data, silent=True, home=home, startup=startup) == reprise.ALREADY_DATA


def test_installer_command_reports_when_nothing_is_found(tmp_path):
    code = launcher.import_old_command(tmp_path / "donnees", silent=True, home=tmp_path / "home", startup=tmp_path / "Startup")
    assert code == reprise.NOT_FOUND


def test_installer_command_returns_refusal_code_when_old_version_is_open(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "old_version_running", lambda: True)
    old = make_old_package(tmp_path / "biblio-ecole")
    code = launcher.import_old_command(tmp_path / "donnees", folder=old, silent=True)
    assert code == reprise.OLD_RUNNING


def test_import_works_on_a_real_migrated_database(tmp_path):
    """Same schema as a real 0.1 library, created by Django's migrations."""
    import os
    import subprocess
    import sys
    old = tmp_path / "biblio-ecole"
    (old / "app").mkdir(parents=True)
    (old / "app" / "manage.py").write_text("")
    env = {**os.environ, "BIBLIO_DATA_DIR": str(old / "donnees"), "DJANGO_SECRET_KEY": "x",
           "DJANGO_SETTINGS_MODULE": "school_library.settings"}
    (old / "donnees").mkdir()
    subprocess.run([sys.executable, "-c", (
        "import django; django.setup(); from django.core.management import call_command; "
        "call_command('migrate', verbosity=0); from django.contrib.auth import get_user_model; "
        "from library.models import Book, Borrower; get_user_model().objects.create_superuser('ancienne', '', 'x'); "
        "Book.objects.create(title='Livre de la version 0.1'); Borrower.objects.create(first_name='Lea', last_name='Martin')"
    )], cwd=PROJECT, env=env, check=True)

    counts = reprise.import_old(old, tmp_path / "donnees", backup=no_backup)

    assert counts == reprise.count_rows(old / "donnees" / "db.sqlite3")
    assert counts["library_book"] == 1 and counts["library_borrower"] >= 1 and counts["auth_user"] == 1
    assert titles(tmp_path / "donnees" / "db.sqlite3") == ["Livre de la version 0.1"]
