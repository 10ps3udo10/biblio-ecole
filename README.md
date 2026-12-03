# biblio-ecole

![Version](https://img.shields.io/badge/version-0.2.0-blue)

Gestion de la bibliothèque d'une école primaire : catalogue, élèves par classe,
prêts et retours à la douchette, étiquettes QR sur planches A4, sauvegardes.
L'application tourne entièrement en local sur le PC de l'école et s'utilise dans
le navigateur. Aucune donnée d'élève ne quitte le poste.

Projet dérivé de [Shelf-School](https://github.com/mrueda/shelf-school) (licence MIT),
voir [NOTICE.md](NOTICE.md).

## Installer sur le PC de l'école (Windows, sans droits d'administrateur)

1. Télécharger `Installer-Bibliotheque-<version>.exe` depuis la page
   [Releases](../../releases) du projet.
2. Double-cliquer dessus et suivre les étapes. Au premier lancement, le
   navigateur ouvre la page « Premier démarrage » pour créer le compte
   administrateur.
3. Le guide [docs/LISEZ-MOI.html](docs/LISEZ-MOI.html) (aussi dans le menu
   Démarrer) couvre l'utilisation quotidienne, la douchette, les étiquettes
   et la sauvegarde.

Pas de fenêtre de console : la bibliothèque tourne en arrière-plan, avec une
icône près de l'horloge (Ouvrir, Sauvegarder sur la clé USB, Arrêter). Pour
mettre à jour, il suffit de lancer le nouvel installateur : il arrête la
bibliothèque, remplace `app` et `python`, et ne touche jamais à `donnees`.

### Construire l'installateur

Le workflow GitHub **Installateur Windows** le construit et l'essaie sur
Windows (installation, mise à jour, désinstallation). Il se lance tout seul
quand on pousse un tag `v*` et ajoute l'installateur à la release du même nom.

À la main, sur Windows avec [Inno Setup 6](https://jrsoftware.org/isinfo.php) :

```bash
python tools/build_windows_bundle.py      # prépare dist/windows/biblio-ecole/
ISCC /DAppVersion=<version> tools/installateur.iss   # crée dist/Installer-Bibliotheque-<version>.exe
```

Le script télécharge le Python embarqué depuis python.org (empreinte SHA-256
vérifiée) et les roues Windows des dépendances. Seuls les fichiers suivis par
git sont copiés : jamais de base de données ni de photos.

## Développement

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate && python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8427

python -m pytest -q -m "not playwright"        # suite rapide
python -m playwright install chromium          # une fois
python -m pytest tests/test_playwright.py -q   # tests dans le navigateur
```

Sur macOS, `make help` liste aussi l'installation locale et le démarrage
automatique au lancement du Mac.

Les règles du domaine et les conventions du code sont dans [CLAUDE.md](CLAUDE.md).

## Licence

MIT, voir [LICENSE](LICENSE).
