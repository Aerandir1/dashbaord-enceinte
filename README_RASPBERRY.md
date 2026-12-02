# Déploiement sur Raspberry Pi (enceinte connectée)

## 1) Prérequis
- Raspberry Pi OS à jour
- Python 3 installé
- Accès réseau à la Pi (SSH)

## 2) Copier le projet sur la Raspberry
Exemple:
- `git clone <votre_repo>`
- ou copie des fichiers via SCP/USB

## 3) Installer l'environnement
```bash
cd /chemin/vers/Dashboard\ enceinte
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## 4) Configurer les variables
```bash
cp .env.example .env
# puis éditer .env avec vos valeurs
```

## 5) Lancer l'application
```bash
source .venv/bin/activate
set -a
source .env
set +a
python run.py
```

Le dashboard sera accessible sur:
- `http://IP_DE_LA_RASPBERRY:5000`

## 6) Démarrage automatique (systemd)
Créer `/etc/systemd/system/enceinte-dashboard.service` :

```ini
[Unit]
Description=Dashboard Enceinte Connectee
After=network.target

[Service]
User=pi
WorkingDirectory=/chemin/vers/Dashboard enceinte
EnvironmentFile=/chemin/vers/Dashboard enceinte/.env
Environment=XDG_RUNTIME_DIR=/run/user/1000
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
ExecStart=/chemin/vers/Dashboard enceinte/.venv/bin/python /chemin/vers/Dashboard enceinte/run.py
Restart=always

[Install]
WantedBy=multi-user.target
```

Puis:
```bash
sudo systemctl daemon-reload
sudo systemctl enable enceinte-dashboard
sudo systemctl start enceinte-dashboard
sudo systemctl status enceinte-dashboard
```

## 7) Option intégration matérielle
Le backend expose des routes API de contrôle:
- `POST /api/power`
- `POST /api/playback`
- `POST /api/volume`

Vous pouvez brancher ces routes à la vraie logique de l’enceinte (Bluetooth, ALSA, PulseAudio, MQTT, etc.) dans `app/views.py`.

## 8) Intégration AirPlay avec shairport-sync
Le bouton `AirPlay` du dashboard peut piloter directement le service `shairport-sync` via `systemctl`.

Installer et activer le service :
```bash
sudo apt install shairport-sync
sudo systemctl enable shairport-sync
sudo systemctl start shairport-sync
```

Variables optionnelles pour le dashboard :
```bash
export SHAIRPORT_SYNC_SERVICE=shairport-sync
export SHAIRPORT_SYNC_SYSTEMD_USER=false
export SHAIRPORT_SYNC_USE_SUDO=true
```

Si l'application Flask tourne sans les droits nécessaires, autoriser uniquement ce service dans `sudoers` par exemple avec `visudo` :
```bash
pi ALL=(root) NOPASSWD: /usr/bin/systemctl start shairport-sync, /usr/bin/systemctl stop shairport-sync, /usr/bin/systemctl is-active shairport-sync
```

Ensuite, le bouton `Activer/Couper AirPlay` démarre ou arrête `shairport-sync`, et l'état affiché dans l'interface reflète l'état réel du service.

## 9) Intégration Spotify avec librespot (service user sans mot de passe)
Créer un service user `librespot` pour éviter `sudo` et mot de passe.

Créer `~/.config/systemd/user/librespot.service` :

```ini
[Unit]
Description=Librespot (Spotify Connect)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/librespot --name "Raspberry Spotify"
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
```

Si `librespot` est compilé localement (par exemple dans `~/librespot/target/release/librespot`), utilisez ce chemin absolu dans `ExecStart`.

Si les logs montrent `Invalid --backend "alsa"`, retirez l'option `--backend alsa`: votre build ne supporte pas ALSA et utilise généralement `rodio` par défaut.

Activer le service user :
```bash
systemctl --user daemon-reload
systemctl --user enable --now librespot
systemctl --user status librespot
```

Autoriser le service user à rester actif après reboot (même sans session ouverte) :
```bash
sudo loginctl enable-linger pi
```

Variables dashboard (dans `.env`) :
```bash
LIBRESPOT_SERVICE=librespot
LIBRESPOT_SYSTEMD_USER=true
LIBRESPOT_USE_SUDO=false
```

Le bouton `Activer/Couper Spotify` du dashboard démarre ou arrête alors le service user `librespot` sans demander de mot de passe.

## 10) go-librespot : volume synchronisé avec l'appli Spotify (expérimental)

Avec librespot, le volume de l'appli Spotify et le potar du dashboard sont deux étages indépendants qui se multiplient. L'installeur peut installer [go-librespot](https://github.com/devgianlu/go-librespot) à la place, pour que les deux potars se comportent comme des jumeaux : tourner l'un fait bouger l'autre.

```bash
sudo ./deploy/install.sh --spotify=go-librespot   # ou sans option : le script pose la question
sudo ./deploy/install.sh --spotify=librespot      # revenir à librespot
```

Fonctionnement :

- go-librespot tourne en `external_volume` : il n'applique aucun volume au son. Le seul étage reste le mixeur du dashboard, avec sa courbe perceptive.
- Le dashboard écoute le websocket local de go-librespot (`127.0.0.1:3678/events`). Un changement dans l'appli Spotify règle le mixeur, et le potar suit en direct (SSE). Tourner le potar, ou régler le volume par Onde, renvoie la valeur à Spotify (`POST /player/volume`).
- L'unité systemd garde le nom `librespot.service` : sudoers, exclusivité avec AirPlay et renommage n'ont pas changé.
- Fichiers : binaire `/usr/local/bin/go-librespot` (version figée par `GO_LIBRESPOT_VERSION` dans `install.sh`), config `/var/lib/go-librespot/config.yml` (régénérée à chaque installation), identifiants `/var/lib/go-librespot/state.json`.
- Logs : `journalctl -fu librespot` (go-librespot) et `journalctl -fu dashboard-enceinte` (pont).

Différences de niveau sonore entre les deux :

| | librespot | go-librespot |
|---|---|---|
| Normalisation | désactivée par défaut | activée par défaut (−14 LUFS, 5 à 8 dB de moins) : **désactivée** dans `deploy/go-librespot.yml` |
| Volume Spotify | atténuation logicielle **avant** le mixeur (50 % par défaut = −30 dB, 60 % = −24 dB, 70 % = −18 dB) | aucune (`external_volume`) |
| Marge avant le mixeur | le volume Spotify | `GO_LIBRESPOT_GAIN_DB` (−26 dB par défaut), via `pcm.golibrespot` de `/etc/asound.conf` |
| Potar du dashboard | mixeur du DAC (courbe `-M`) | le même mixeur |

Pourquoi le master pouvait monter près de 100 % avec librespot et coupait vers 47 % avec go-librespot : librespot atténuait déjà le son de 20 à 30 dB avec le volume Spotify. go-librespot, lui, envoyait le son à pleine échelle, et le mixeur à 47 % (−19 dB) suffisait à faire saturer l'ampli. La marge fixe rend à go-librespot ce que faisait le volume Spotify de librespot : les deux potars gardent toute leur course.

Réglage : page **Réglages** du dashboard, « Gain Spotify » (appliqué tout de suite, Spotify redémarre quelques secondes ; la valeur survit à `install.sh`). À la main : `GO_LIBRESPOT_GAIN_DB` dans `/etc/default/enceinte`, puis `sudo ./deploy/install.sh --spotify=go-librespot` (régénère `/etc/asound.conf`) et `sudo systemctl restart librespot`. Remonter par pas de 2 dB (−24, −22…) tant que l'ampli ne coupe pas potar à fond. `VOLUME_MAX_PERCENT` (plafond du mixeur, toutes sources) reste disponible mais vaut 100 par défaut.
