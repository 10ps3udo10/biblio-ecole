# biblio-ecole

![Version](https://img.shields.io/badge/version-0.1.0--dev-blue)

Gestion de la bibliothèque d'une école primaire : catalogue, élèves par classe,
prêts et retours à la douchette, étiquettes QR sur planches A4, sauvegardes.
L'application tourne entièrement en local sur le PC de l'école et s'utilise dans
le navigateur. Aucune donnée d'élève ne quitte le poste.

Projet dérivé de [Shelf-School](https://github.com/mrueda/shelf-school) (licence MIT),
voir [NOTICE.md](NOTICE.md).

## Installer sur le PC de l'école (Windows, sans droits d'administrateur)

1. Récupérer le paquet `biblio-ecole-windows-<version>.zip` : soit en lançant
   le workflow GitHub **Paquet Windows** (onglet *Actions*, artefact
   `biblio-ecole-windows`), soit en le construisant (voir plus bas).
2. Suivre le guide [docs/LISEZ-MOI.html](docs/LISEZ-MOI.html), aussi présent
   dans le paquet. Il couvre l'installation, le démarrage, la durée de prêt,
   l'impression des planches, la douchette et la sauvegarde.

Le paquet contient un Python 3.12 « embarqué » officiel et toutes les
dépendances : il suffit de dézipper puis de double-cliquer sur
`Demarrer la bibliotheque.bat`. Les données vont dans le dossier `donnees`
à côté du programme ; une mise à jour remplace seulement `app` et `python`.

### Construire le paquet

Depuis n'importe quel système, avec accès à Internet :

```bash
python tools/build_windows_bundle.py      # crée dist/biblio-ecole-windows-<version>.zip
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
