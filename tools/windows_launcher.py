"""Lanceur Windows de la bibliothèque, sans fenêtre de console.

Lancé par les raccourcis de l'installateur avec python\\pythonw.exe (pas de
console). Il démarre le serveur en arrière-plan et affiche une icône près de
l'horloge : Ouvrir, Sauvegarder sur la clé USB, Arrêter.

Les données vivent dans le dossier « donnees » à côté du code : une mise à jour
remplace « app » et « python » sans toucher à la bibliothèque.

Commandes :
    start [--sans-navigateur]   démarre (ou ouvre le navigateur si déjà démarrée)
    stop                        arrête la copie en cours (utilisé par l'installateur)
    backup                      sauvegarde dans donnees\\sauvegardes
    admin                       crée un compte administrateur de secours (avec python.exe, dans une console)
"""
import argparse
import ctypes
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time
import webbrowser

TOOLS = Path(__file__).resolve().parent
APP = TOOLS.parent
PACKAGE = APP.parent
PORT = 8427
URL = f"http://localhost:{PORT}/"
FIRST_START_URL = URL + "premier-demarrage/"
TITLE = "Bibliothèque de l'école"
STOP_FILE = "arret.demande"
LOG_FILE = "journal.txt"
MUTEX_NAME = "BiblioEcole-Bibliotheque"
DRIVE_REMOVABLE = 2
ERROR_ALREADY_EXISTS = 183
SYNCHRONIZE = 0x00100000

sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(APP))

import library_backup  # noqa: E402
import local_install  # noqa: E402

log = logging.getLogger("biblio.lanceur")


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


def wait_for_server(timeout=60, port=PORT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server_running(port):
            return True
        time.sleep(0.5)
    return False


# --- Windows helpers (no-ops elsewhere, so the tests run on any system) ---

def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def acquire_single_instance():
    """Hold a named mutex for the life of the process. False if another copy holds it."""
    if os.name != "nt":
        return True
    kernel32 = _kernel32()
    acquire_single_instance.handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return ctypes.get_last_error() != ERROR_ALREADY_EXISTS


def launcher_running():
    """True while a launcher process holds the mutex (it is released when the process exits)."""
    if os.name != "nt":
        return server_running()
    kernel32 = _kernel32()
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def removable_drives():
    """Root folders of the plugged USB keys, e.g. [Path("E:\\")]."""
    if os.name != "nt":
        return []
    kernel32 = _kernel32()
    mask = kernel32.GetLogicalDrives()
    drives = []
    for index in range(26):
        root = f"{chr(ord('A') + index)}:\\"
        if mask & (1 << index) and kernel32.GetDriveTypeW(root) == DRIVE_REMOVABLE and os.path.exists(root):
            drives.append(Path(root))
    return drives


def show_error(message):
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, message, TITLE, 0x10)
    else:
        print(message, file=sys.stderr)


def open_folder(folder):
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(folder)


# --- Library operations ---

def pending_migrations():
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    return executor.migration_plan(executor.loader.graph.leaf_nodes())


def has_account():
    from django.contrib.auth import get_user_model
    return get_user_model().objects.exists()


def backup(data, destination=None):
    destination = Path(destination) if destination else data / "sauvegardes"
    if destination == data / "sauvegardes":
        destination.mkdir(exist_ok=True)
    archive = library_backup.create_backup(data / "db.sqlite3", data / "media", destination)
    log.info("Sauvegarde créée : %s", archive)
    return archive


def usb_backup(data, drives=None):
    """Back up to the only plugged USB key. Returns the message to show."""
    drives = removable_drives() if drives is None else drives
    if not drives:
        return "Aucune clé USB détectée. Branchez la clé de la bibliothèque, puis recommencez."
    if len(drives) > 1:
        names = ", ".join(str(drive) for drive in drives)
        return f"Plusieurs clés USB sont branchées ({names}). Laissez seulement celle de la bibliothèque, puis recommencez."
    try:
        archive = backup(data, drives[0])
    except Exception as exc:
        log.exception("Sauvegarde impossible")
        return f"La sauvegarde a échoué : {exc}"
    return f"Sauvegarde créée sur la clé {drives[0]} : {archive.name}"


def request_stop(data, timeout=30):
    """Ask the running launcher to stop, then wait until its process is gone."""
    if not launcher_running():
        return True
    (data / STOP_FILE).write_text("")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not launcher_running():
            return True
        time.sleep(0.5)
    return False


def make_server(port=PORT):
    """Django's development server, with static files, bound to this PC only."""
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
    from django.core.wsgi import get_wsgi_application
    # No address reuse: on Windows it would let a second copy share the port.
    server = ThreadedWSGIServer(("127.0.0.1", port), WSGIRequestHandler, allow_reuse_address=False)
    server.set_app(StaticFilesHandler(get_wsgi_application()))
    return server


def make_tray(data, stop):
    import pystray
    from app_icon import draw_icon

    def notify(message):
        try:
            icon.notify(message, TITLE)
        except Exception:
            log.exception("Notification impossible")

    def on_backup():
        threading.Thread(target=lambda: notify(usb_backup(data)), daemon=True).start()

    icon = pystray.Icon(
        "biblio-ecole",
        draw_icon(64),
        TITLE,
        menu=pystray.Menu(
            pystray.MenuItem("Ouvrir la bibliothèque", lambda: webbrowser.open(URL), default=True),
            pystray.MenuItem("Sauvegarder sur la clé USB", on_backup),
            pystray.MenuItem("Ouvrir le dossier des sauvegardes", lambda: open_folder(data / "sauvegardes")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Arrêter la bibliothèque", lambda: stop()),
        ),
    )
    icon.notify_started = lambda: notify(
        "La bibliothèque est ouverte. Elle fonctionne en arrière-plan : son icône est près de l'horloge."
    )
    return icon


def run_until_stopped(data, server, tray_factory=make_tray):
    """Serve until « Arrêter » in the tray menu or a stop request from the installer."""
    stopped = threading.Event()

    def stop():
        if not stopped.is_set():
            stopped.set()
            server.shutdown()

    try:
        icon = tray_factory(data, stop)
    except Exception:
        log.exception("Icône près de l'horloge indisponible ; la bibliothèque fonctionne sans")
        icon = None

    def watch_stop_file():
        flag = data / STOP_FILE
        while not stopped.wait(1):
            if flag.exists():
                flag.unlink(missing_ok=True)
                log.info("Arrêt demandé par l'installateur")
                stop()
        if icon is not None:
            icon.stop()

    threading.Thread(target=watch_stop_file, daemon=True).start()
    if icon is not None:
        def setup(tray):
            tray.visible = True
            tray.notify_started()
        icon.run(setup=setup)
    stopped.wait()
    server.server_close()
    log.info("Bibliothèque arrêtée")


def send_output_to_log(data):
    """pythonw has no console: keep messages and errors in donnees\\journal.txt."""
    stream = open(data / LOG_FILE, "w", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    logging.basicConfig(stream=stream, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)


def start(data, open_browser=True):
    if not acquire_single_instance() or server_running():
        # Already open (double click on the icon): just show it.
        if open_browser and wait_for_server():
            webbrowser.open(URL)
        return
    send_output_to_log(data)
    (data / STOP_FILE).unlink(missing_ok=True)
    import django
    from django.core.management import call_command
    django.setup()
    # Request lines can contain searched names: keep them out of the log file.
    logging.getLogger("django.server").setLevel(logging.WARNING)
    if (data / "db.sqlite3").exists() and pending_migrations():
        log.info("Mise à jour détectée : sauvegarde de sécurité")
        backup(data)
    call_command("migrate", interactive=False, verbosity=0)
    server = make_server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Bibliothèque ouverte à l'adresse %s", URL)
    if open_browser:
        webbrowser.open(URL if has_account() else FIRST_START_URL)
    run_until_stopped(data, server)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    start_command = commands.add_parser("start")
    start_command.add_argument("--sans-navigateur", action="store_true", help="ne pas ouvrir le navigateur")
    commands.add_parser("stop")
    commands.add_parser("backup")
    commands.add_parser("admin")
    args = parser.parse_args(argv)
    data = data_dir()
    data.mkdir(parents=True, exist_ok=True)
    try:
        if args.command == "stop":
            return 0 if request_stop(data) else 1
        prepare(data)
        if args.command == "start":
            start(data, open_browser=not args.sans_navigateur)
        elif args.command == "admin":
            import django
            from django.core.management import call_command
            django.setup()
            call_command("createsuperuser")
        else:
            print(f"Sauvegarde créée : {backup(data)}")
    except Exception as exc:  # no console: tell the user in a message box
        log.exception("Erreur")
        show_error(f"La bibliothèque n'a pas pu démarrer.\n\n{exc}\n\nDétails dans {data / LOG_FILE}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
