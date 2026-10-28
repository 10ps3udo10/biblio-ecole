"""Lanceur du paquet Windows : démarrage, comptes, sauvegarde, démarrage automatique.

Exécuté par le Python embarqué du paquet (python\\python.exe), sans droits
d'administrateur. Les données vivent dans le dossier « donnees » à côté du
code, pour qu'une mise à jour puisse remplacer « app » et « python » sans
toucher à la bibliothèque.
"""
import argparse
import os
from pathlib import Path
import socket
import sys
import threading
import webbrowser

TOOLS = Path(__file__).resolve().parent
APP = TOOLS.parent
PACKAGE = APP.parent
PORT = 8427
URL = f"http://localhost:{PORT}/"
STARTUP_FILE = "Bibliotheque de l'ecole.bat"
START_SCRIPT = "Demarrer la bibliotheque.bat"

sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(APP))

import library_backup  # noqa: E402
import local_install  # noqa: E402


def data_dir(package=PACKAGE):
    return package / "donnees"


def prepare(data):
    """Create the data folder and set the environment Django reads at import."""
    (data / "media").mkdir(parents=True, exist_ok=True)
    env = local_install.environment(data)
    env["BIBLIO_DATA_DIR"] = str(data)
    env["DJANGO_ALLOWED_HOSTS"] = "localhost,127.0.0.1"
    env["DJANGO_SETTINGS_MODULE"] = "school_library.settings"
    os.environ.update(env)


def server_running(port=PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def pending_migrations():
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    return executor.migration_plan(executor.loader.graph.leaf_nodes())


def has_administrator():
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(is_active=True, is_superuser=True).exists()


def start(data):
    if server_running():
        print("La bibliothèque est déjà ouverte. Ouverture du navigateur…")
        webbrowser.open(URL)
        return
    import django
    from django.core.management import call_command
    django.setup()
    database = data / "db.sqlite3"
    if database.exists() and pending_migrations():
        print("Mise à jour détectée : sauvegarde de sécurité avant de continuer…")
        backup(data)
    call_command("migrate", interactive=False, verbosity=0)
    if not has_administrator():
        print()
        print("Premier démarrage : créez le compte administrateur de la bibliothèque.")
        print("Notez bien l'identifiant et le mot de passe choisis.")
        print()
        call_command("createsuperuser")
    print()
    print(f"La bibliothèque est ouverte à l'adresse {URL}")
    print("Laissez cette fenêtre ouverte (vous pouvez la réduire).")
    print("Pour arrêter la bibliothèque, fermez cette fenêtre.")
    print()
    threading.Timer(1.5, webbrowser.open, args=[URL]).start()
    call_command("runserver", f"127.0.0.1:{PORT}", use_reloader=False)


def backup(data, destination=None):
    destination = Path(destination) if destination else data / "sauvegardes"
    if destination == data / "sauvegardes":
        destination.mkdir(exist_ok=True)
    archive = library_backup.create_backup(data / "db.sqlite3", data / "media", destination)
    print(f"Sauvegarde créée : {archive}")
    return archive


def ask_backup_destination(data):
    print("Pour sauvegarder sur une clé USB, branchez-la, tapez sa lettre (par exemple E) puis Entrée.")
    print(f"Pour sauvegarder dans {data / 'sauvegardes'}, appuyez seulement sur Entrée.")
    letter = input("Lettre de la clé USB : ").strip().rstrip(":\\").upper()
    if not letter:
        return None
    if len(letter) != 1 or not letter.isalpha():
        raise ValueError("Tapez une seule lettre, par exemple E.")
    return Path(f"{letter}:\\")


def admin():
    import django
    from django.core.management import call_command
    django.setup()
    call_command("createsuperuser")


def startup_folder():
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart(enable, package=PACKAGE, folder=None):
    """Add or remove a launcher in the user's Startup folder (no admin rights needed)."""
    target = (folder or startup_folder()) / STARTUP_FILE
    if not enable:
        target.unlink(missing_ok=True)
        print("Démarrage automatique désactivé.")
        return target
    script = package / START_SCRIPT
    content = f'@echo off\r\nstart "Bibliotheque" /min "{script}"\r\n'
    # cmd.exe reads batch files in the console's OEM code page.
    encoding = "oem" if os.name == "nt" else "utf-8"
    try:
        data = content.encode(encoding)
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"Le chemin {package} contient des caractères que Windows ne sait pas lancer au démarrage. "
            "Déplacez le dossier, par exemple dans Documents\\biblio-ecole, puis recommencez."
        ) from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    print("Démarrage automatique activé : la bibliothèque s'ouvrira à chaque ouverture de session.")
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("start")
    commands.add_parser("admin")
    commands.add_parser("backup")
    auto = commands.add_parser("autostart")
    auto.add_argument("state", choices=["on", "off"])
    args = parser.parse_args(argv)
    data = data_dir()
    try:
        if args.command == "autostart":
            autostart(args.state == "on")
            return 0
        prepare(data)
        if args.command == "start":
            start(data)
        elif args.command == "admin":
            admin()
        else:
            backup(data, ask_backup_destination(data))
    except KeyboardInterrupt:
        print("\nBibliothèque arrêtée.")
    except Exception as exc:  # shown to a non-technical user in a console window
        print(f"\nErreur : {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
