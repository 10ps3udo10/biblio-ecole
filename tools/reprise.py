"""Reprise des données d'une version 0.1 (paquet ZIP) dans l'installation actuelle.

La version 0.1 se dézippait dans un dossier « biblio-ecole » contenant « app »,
« python », des fichiers .bat et « donnees ». L'installateur range les données
ailleurs ; ce module les y copie. L'ancien dossier n'est jamais modifié.
"""
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import sqlite3

OK = 0
FAILED = 1
INVALID = 2
OLD_RUNNING = 3
ALREADY_DATA = 4
NOT_FOUND = 5
DECLINED = 6

CONTENT_TABLES = ("library_book", "library_borrower", "library_loan")
CHECKED_TABLES = CONTENT_TABLES + ("library_copy", "auth_user")
SECRET_FILE = ".shelf-school-secret"
NOTE_FILE = "reprise.txt"
OLD_STARTUP_FILE = "Bibliotheque de l'ecole.bat"
OLD_START_SCRIPT = "Demarrer la bibliotheque.bat"


class ImportRefused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def startup_folder():
    return Path(os.environ.get("APPDATA", Path.home())) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def is_old_package(folder):
    """A 0.1 folder: data next to the program, and no uninstaller (that would be the new install)."""
    folder = Path(folder)
    return (
        (folder / "donnees" / "db.sqlite3").is_file()
        and (folder / "app" / "manage.py").is_file()
        and not (folder / "unins000.exe").exists()
    )


def package_from_startup(startup=None):
    """The 0.1 folder named by its « démarrage automatique » file, if any."""
    target = Path(startup or startup_folder()) / OLD_STARTUP_FILE
    if not target.is_file():
        return None
    text = target.read_bytes().decode("oem" if os.name == "nt" else "utf-8", errors="replace")
    match = re.search(r'"([^"]+)[\\/]' + re.escape(OLD_START_SCRIPT) + '"', text)
    return Path(match.group(1)) if match else None


def candidate_folders(home=None):
    home = Path(home or Path.home())
    bases = [home]
    for name in ("Desktop", "Bureau", "Documents", "Downloads", "Téléchargements"):
        bases += [home / name, home / "OneDrive" / name]
    for base in bases:
        yield base / "biblio-ecole"
        if base.is_dir():
            # « Extraire tout » puts the folder inside one named after the ZIP.
            yield from sorted(base.glob("biblio-ecole*/biblio-ecole"))


def find_old_package(home=None, startup=None, exclude=None):
    """Most likely 0.1 folder: the one started with Windows, else the most recently used."""
    excluded = Path(exclude).resolve() if exclude else None
    from_startup = package_from_startup(startup)
    found = []
    for folder in ([from_startup] if from_startup else []) + list(candidate_folders(home)):
        if not is_old_package(folder):
            continue
        resolved = folder.resolve()
        if resolved != excluded and resolved not in [known.resolve() for known in found]:
            found.append(folder)
    if not found:
        return None
    if from_startup is not None and from_startup in found:
        return from_startup
    return max(found, key=lambda folder: (folder / "donnees" / "db.sqlite3").stat().st_mtime)


def _read_only(database):
    return sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)


def count_rows(database, tables=CHECKED_TABLES):
    with closing(_read_only(database)) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {
            table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] if table in existing else 0
            for table in tables
        }


def has_content(data):
    database = Path(data) / "db.sqlite3"
    return database.exists() and any(count_rows(database, CONTENT_TABLES).values())


def import_old(package, data, backup, old_running=lambda: False):
    """Copy the 0.1 library into data. Returns the copied row counts.

    Refuses (ImportRefused) rather than overwrite a library that already has
    books, borrowers or loans. The source folder is only read.
    """
    package, data = Path(package), Path(data)
    source = package / "donnees"
    if not (source / "db.sqlite3").is_file() or source.resolve() == data.resolve():
        raise ImportRefused(INVALID, f"Aucune ancienne bibliothèque dans :\n{package}\n\nChoisissez le dossier « biblio-ecole » qui contient le dossier « donnees ».")
    if old_running():
        raise ImportRefused(OLD_RUNNING, "L'ancienne bibliothèque est encore ouverte (fenêtre noire).")
    if has_content(data):
        raise ImportRefused(ALREADY_DATA, "La bibliothèque installée contient déjà des livres ou des élèves. Rien n'a été repris, pour ne rien écraser.")
    data.mkdir(parents=True, exist_ok=True)
    (data / "media").mkdir(exist_ok=True)
    target = data / "db.sqlite3"
    if target.exists():
        backup(data)  # empty library created by a first start: keep a copy anyway
    expected = count_rows(source / "db.sqlite3")
    temporary = data / "db.sqlite3.reprise"
    temporary.unlink(missing_ok=True)
    try:
        with closing(_read_only(source / "db.sqlite3")) as origin, closing(sqlite3.connect(temporary)) as copy:
            origin.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ImportRefused(FAILED, "La copie de la base est abîmée. Rien n'a été repris.")
        if count_rows(temporary) != expected:
            raise ImportRefused(FAILED, "La copie de la base est incomplète. Rien n'a été repris.")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    if (source / "media").is_dir():
        shutil.copytree(source / "media", data / "media", dirs_exist_ok=True)
    if (source / SECRET_FILE).is_file():
        shutil.copy2(source / SECRET_FILE, data / SECRET_FILE)
    if (source / "sauvegardes").is_dir():
        shutil.copytree(source / "sauvegardes", data / "sauvegardes" / "ancienne-version", dirs_exist_ok=True)
    (data / NOTE_FILE).write_text(
        f"Données reprises le {datetime.now():%d/%m/%Y à %H:%M} depuis {package}\n"
        "Cet ancien dossier n'a pas été modifié.\n",
        encoding="utf-8",
    )
    return expected


def remove_old_autostart(package, startup=None):
    """The 0.1 startup file would launch the old version at every login: remove it."""
    started = package_from_startup(startup)
    if started is not None and started.resolve() == Path(package).resolve():
        (Path(startup or startup_folder()) / OLD_STARTUP_FILE).unlink(missing_ok=True)
        return True
    return False
