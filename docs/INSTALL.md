# Installation

The scanner has three parts. Install the server once, then as many cameras as you like:

| Part | Where | How |
|---|---|---|
| [Server](#1-the-server) | One Linux machine (it can be the one running Ollama) | Docker |
| [Camera station](#2-a-camera-station) | Each machine with a USB webcam: a PC, a laptop, a Raspberry Pi | Docker, AppImage, or Python |
| [Phone](#3-a-phone-as-a-station) | An Android phone | The app |

There is also a way to run [everything on one machine](#everything-on-one-machine-without-docker)
without Docker, as the scanner this project grew from.

Like the rest of the project, these instructions were written by an AI coding assistant
directed by the author ([README](../README.md#how-this-project-was-built)). Where a step was
measured or was never tried, it says so.

## 1. The server

The server (web pages, card data, OCR reader, AI requests, your collection) runs as a container
on an x86-64 Linux machine with Docker and the Compose plugin. It needs no camera.

```bash
git clone https://github.com/SilentKernel81/scanner-server.git && cd scanner-server
mkdir -p data scanned_cards        # before the first start, so they belong to you, not root
docker compose up -d --build
docker compose logs -f             # the first start downloads the card data (about 75 MB)
```

Then open `http://<server>:5000`: an empty list of cameras, and **Collection**. Stop with
`docker compose stop` (the app closes its databases, like Ctrl+C).

Files: `deploy/Dockerfile` (target `server`), `deploy/docker-compose.yml`, `deploy/docker-compose.gpu.yml`,
`scripts/docker-entrypoint.sh`.

- **Your data** is in `data/` (card data, collection, scanned cards, decks, settings, the
  stations, API keys entered in Settings, backups, logs) and `scanned_cards/` (capture images as
  uploaded), next to the compose file. Nothing else needs keeping.
- **Another user id**: the container runs as 1000:1000, the owner the two folders must have.
  Set `SCANNER_UID` / `SCANNER_GID` in `.env` beside the compose file if yours differ;
  `SCANNER_PORT` changes the port. `SCANNER_BIND` (e.g. `127.0.0.1`) publishes it on one address
  of the machine only - for a server that nothing else on the network needs to reach; unset, it
  is on every address, which the stations and the phone need.
- **A password for the risky settings** (optional): Settings -> Server -> *Settings password*, or
  `SCANNER_SETTINGS_PASSWORD` in `.env`. Everything else stays open - see *Who may use the server*
  in docs/PROGRAM_DOCUMENTATION.md.
- **Firewall**: the stations and your browser must reach the port (5000). Ports published by
  Docker usually bypass `ufw`.

### Vision AI

Open any camera's page (or, before a camera exists, enter the keys in `.env`) and choose the
provider in **Settings → Card recognition**. It is one choice for all cameras, remembered on the
server.

- **Cloud**: pick the provider and paste the API key into the field that appears - it is saved
  to `data/api_keys.env` and used right away. Or put `GEMINI_API_KEY=...`, `OPENAI_API_KEY=...`
  / `ANTHROPIC_API_KEY=...` in `.env` beside the compose file (see `.env.example`) and run
  `docker compose up -d` again.
- **Ollama on the same machine**: the container reaches it as `host.docker.internal:11434`
  (the default `LOCAL_AI_ENDPOINT`). Ollama must listen on more than 127.0.0.1
  (`OLLAMA_HOST=0.0.0.0`) and a firewall must let the Docker network reach port 11434. Pick
  *Local* and a vision model in Settings.
- **Ollama elsewhere**: set `LOCAL_AI_ENDPOINT=http://<host>:11434/v1/chat/completions` in
  `.env`.

Without any AI the server still reads most cards with OCR; the ones OCR can't confirm go to
the review queue.

### OCR on an NVIDIA GPU

Optional: OCR takes 0.10 s per card on a GPU instead of 0.67 s on the CPU (measured: RTX 4070
Ti SUPER against 4 cores of a Ryzen 7 7800X3D). It needs the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
on the host.

```bash
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.gpu.yml up -d --build
```

`data/logs/ai.log` then says `light-ocr ready (webgpu)` instead of `(cpu)`. Use the same two
`-f` options for every later `docker compose` command.

### Moving an existing collection in

From the single-machine scanner (or another server): stop both, copy its `data/` folder -
`cards_database.db`, `scan_inventory.db`, `settings.json`, `captures/`, `review/`, `backups/` -
into the server's `data/`, and start the server. It adds what is new to the database at
startup and makes a backup of the day. Check the card and deck counts on the collection page
against the old installation before deleting anything there.

From the Android app working on its own: its **CSV** export is the server's own format - import
it on the collection page.

## 2. A camera station

A camera station is a Linux machine with a USB webcam: x86-64 or ARM64, a Raspberry Pi 5 is
tested. It runs `station_client.py`, which finds, captures and focuses on the cards and sends
each one to the server. It keeps nothing - its settings (focus, rotation, fixed area) are
saved on the server - and it has no interface of its own: you use its page on the server.

A webcam with a manual focus control (`v4l2-ctl --list-ctrls` shows `focus_absolute`) lets the
scanner lock the focus; others keep their own autofocus.

### With Docker

```bash
git clone https://github.com/SilentKernel81/scanner-server.git && cd scanner-server
docker compose -f deploy/docker-compose.client.yml up -d --build
```

Then open the station's **setup page**, `http://<the station's address>:8080`, and choose the
server, the station's name and the camera:

- **Server address** with a *Test connection* button (and the station token, if the server
  has one). Until an address is saved the station only shows this page.
- **Name** and **id** - the id is how the server knows the station; it defaults to the
  machine's name.
- **Camera**: the USB cameras and Raspberry Pi cameras found on the machine. *Show picture*
  takes one picture from the chosen camera.
- **Status**: connected or not, the camera and its pictures a second, the temperature.

*Save and restart* writes the choices to the volume `station-data` (`data/station.json`) and
restarts the station with them. Cards captured but not yet on the server are kept through
this and any other restart (volume `station-captures`) and sent afterwards. If the server
address or the station's id was changed while some were waiting, the page shows them as
*kept, not sent* and asks whether to send them to the server it has now or delete them.

The page is behind a **password**. The first time it is opened it asks you to choose one (at
least 8 characters) - until then, whoever opens it first chooses it, so do that right after
starting the station, or set `SCANNER_SETUP_PASSWORD` in `.env`. Only a hash of the password
is kept (`data/station_login.json`). Forgotten: delete that file in the volume and restart
the station. The page is plain HTTP, so this keeps out the curious on your network, not
someone who can listen on it.

The settings can also be fixed in a `.env` file, as before the setup page existed - a value
set there wins, and the page shows it as fixed:

```bash
ls /dev/v4l/by-id/                 # find your camera: ...-video-index0
cp .env.station.example .env       # then edit it: the server's address, the camera, a name
docker compose -f deploy/docker-compose.client.yml up -d --build
docker compose -f deploy/docker-compose.client.yml logs -f
```

The station appears on the server's start page; its page is `http://<server>:5000/scan/<id>`.
It starts again by itself after a reboot. [DOCKER_GUIDE.md](DOCKER_GUIDE.md) walks through the
server and a station step by step, with what each command should print.

**On the same machine as the server**: use the same folder and `SCANNER_SERVER=http://server:5000`
(the server's name on the Docker network the two share) - the machine's own address is often
blocked by its firewall from inside a container.

| Setting | |
|---|---|
| `SCANNER_SERVER` | The server's address |
| `SCANNER_CAMERA` | `auto` (default: a USB camera if there is one, else a Pi camera), `usb` or `picamera` |
| `SCANNER_CAMERA_INDEX` | The camera: `N` of `/dev/videoN`, or its `/dev/v4l/by-id/...` path - that one stays the same camera when the numbers change. Default: `camera.usb_index` in `config.yaml` (`auto`: the first USB camera that is not a laptop's own) |
| `SCANNER_STATION_ID` | 1-40 letters, digits, `-` or `_`. Default: the machine's name. It is how the server knows the station: keep it, or the station appears as a new one |
| `SCANNER_STATION_NAME` | Shown on the server (it can be renamed there) |
| `SCANNER_STATION_TOKEN` | The server's station token, when it has one |
| `SCANNER_SETUP_PORT` | The setup page's port on the machine (default 8080) |
| `SCANNER_SETUP_HOST` | The address the setup page listens on (default: every address; the server's desktop program sets `127.0.0.1` unless "Reachable from other devices" is on) |
| `SCANNER_SETUP_PASSWORD` | The setup page's password (default: chosen on the page at its first visit) |

- The container gets the host's `/dev` with access to video devices only, so the camera can
  be unplugged and plugged in again without restarting it. Unplugging while it runs has not
  been tested; restart the container if the camera does not come back.
- Nothing is kept in the container: it can be removed and rebuilt at any time.
- Files: `deploy/Dockerfile` (target `client`), `deploy/docker-compose.client.yml`,
  `requirements-client.txt`. The image is about 510 MB.

### Without Docker

```bash
git clone https://github.com/SilentKernel81/scanner-server.git && cd scanner-server
python3 -m venv venv && venv/bin/pip install -r requirements-client.txt
sudo apt install v4l-utils         # v4l2-ctl: focus control (pacman -S v4l-utils, ...)
venv/bin/python station.py --server http://<server>:5000
```

Options `--id`, `--name`, `--token`, or the environment variables above. Your user needs
access to the camera (`sudo usermod -aG video $USER`, then log out and in).

### As a standalone Linux AppImage (with system tray icon)

For a Linux PC or laptop that only needs the camera station (no server, no Docker, no Python
install), build a self-contained AppImage (~105 MB):

```bash
./scripts/build-station-appimage.sh
./dist/Card_Scanner_Station-x86_64.AppImage
```

- **System tray icon** (StatusNotifierItem + DBusMenu over the session D-Bus — zero GTK/Qt
  dependencies): left-click opens the setup page (`http://localhost:8080`); right-click offers
  **Open Setup Page**, **Open Server** (appears once a server is configured), **Restart**
  (releases the camera cleanly and restarts), and **Quit**.
- **First run**: opens the setup page automatically in your browser when no server is configured
  yet; once configured, subsequent launches start quietly in the tray. Launching a second copy
  opens the setup page of the running station instead of starting a duplicate.
- **Data location**: stored in `~/.mtg-scanner-station` (separate from a local server's
  `~/.mtg-scanner`), or wherever `MTG_SCANNER_HOME` points.
- **Extra flags**: `--no-tray`, `--no-browser`, `--quit` (stops a running station cleanly), plus
  every `station.py` flag (`--server`, `--id`, `--name`, `--token`, `--setup-port`).
- Tested on x86-64 Linux (Omarchy / Hyprland) over session D-Bus; other desktops and `aarch64`
  AppImage builds were not tried.

### On a Raspberry Pi

Raspberry Pi OS (64-bit) with Docker, and the steps above. Measured on a Pi 5 (8 GB) with an
Anker PowerConf C200 on Wi-Fi: the image builds there in 37 s; about half a core idle and 70%
while scanning, 75 °C without throttling; 1.6 s per card over a pile.

A Raspberry Pi **camera module** needs a second compose file, which builds another image
(Debian with Raspberry Pi's camera software, 1.3 GB) and gives the container the Pi's devices:

```bash
sudo apt install docker.io docker-cli docker-compose docker-buildx    # Raspberry Pi OS (Debian 13)
docker compose -f deploy/docker-compose.client.yml -f deploy/docker-compose.client-pi.yml up -d --build
```

On the setup page choose the Raspberry Pi camera, press *Show picture* and drag a rectangle
around the box: only that part of the sensor is then used, at its full resolution - with a
wide lens the box is a small part of the picture. The camera keeps its own autofocus (no
focus lock).

Tried on a Pi 4 (4 GB) with a Camera Module 3 Wide, on a test server: four sessions of 15-17
cards from the Pi's own Python, then the container set up through its page - connected, 14
pictures a second, settings kept over a restart of the container. No session of cards has
been run from the container yet, and the Pi ran at 77-79 °C with a heatsink, close to where it
slows itself down (80 °C): it wants a fan. A USB webcam on a Pi 5 remains the tested setup.

Without Docker the same station runs from the Pi's own Python:

```bash
sudo apt install --no-install-recommends python3-picamera2 python3-opencv python3-socketio \
     python3-websocket python3-requests python3-yaml
# in a copy of the project (git clone). Of it a station needs: station.py and config.yaml,
# and in src/card_scanner/ the folder station/ and the files __init__.py, paths.py, config.py,
# config_loader.py and settings.py - laid out as they are in the project
python3 station.py                 # then the setup page, http://<the Pi>:8080
```

### When something is away

- **No server at startup**: the station waits for it (its camera settings come from there).
- **Server or network down while scanning**: the station keeps scanning; the captures wait
  and are sent when the server is back. A capture sent twice is one card.
- **No camera**: the station says so on its page and picks the camera up when it is plugged in.

### A station token

Without one, any program on your network can send cards to the server. To require a token,
set it on the server - `SCANNER_STATION_TOKEN=<something long>` in its `.env`, then
`docker compose up -d` - and give every station the same value (`SCANNER_STATION_TOKEN`, or
the field in the phone app's Settings).

## 3. A phone as a station

Install the Android app ([mtg-scanner-android](https://github.com/SilentKernel81/mtg-scanner-android),
built from its repository). In its Settings turn on **Send cards to a scanner server** and
enter the server's address (`http://<server>:5000`); **Test connection** checks it. The phone
then finds and captures the cards and the server does the rest. The phone's name and token
are set in the same place.

The phone shows its own camera and each card's result; its page on the server
(*Cards and review on the server* in the app) has its scanned cards and review queue. Without
a connection it keeps capturing and sends the cards when it is back, also after the app was
closed. With the switch off the app works on its own, with its own AI settings and inventory.

## Updating

On the server, then on each camera station:

```bash
git pull
docker compose up -d --build                                # server (add the GPU file if you use it)
docker compose -f deploy/docker-compose.client.yml up -d --build   # camera station
```

Update the server first: a station reconnects by itself a few seconds after the server is
back, and scanning continues.

**Coming from a version before the package** (before 2026-10-13: the Python files flat in
`src/`, or still in the top folder): the code is one package now, `src/card_scanner/`, with a
camera station's part in `station/`. `git pull` moves the files; your `data/`,
`scanned_cards/`, `config.yaml` and `.env` stay where they are, `python app.py` still starts
the server, and the OCR reader stays in `src/ocr/`. What changes:

- with Docker: nothing but a rebuild (`up -d --build`), of the server and of each station;
- a station without Docker is started as **`python station.py --server ...`**; the card data
  is downloaded with `python scripts/setup_database.py`, old pictures are removed with
  `python scripts/cleanup.py`;
- an installation made with `scripts/deploy.sh`: `./scripts/deploy.sh --update`.
  Coming from the layout with the files in `src/`, that one run writes both services anew
  (the station's now starts `station.py`). **If the machine only runs the server**
  (`camera.type: remote`), run `./scripts/deploy.sh` once more afterwards: the update is
  carried out by the script from before it, which can no longer ask the settings about the
  camera and installs a station's service by mistake - the second run removes it.
  Coming from the layout with the code in the top folder, run it twice in any case (see
  below). From now on the script hands over to its new version after a pull, so later
  updates are one run. Tried on 2026-10-13 in a container with a stand-in for `systemctl`
  (what the script writes and asks for - not services really starting), not on an
  installed machine;
- a station whose files were copied by hand: lay them out as under the Pi camera above;
- a copy of the project made without Git (rsync, a zip unpacked over the old one) keeps the
  old files. Delete them: in `src/` everything but `card_scanner/` and `ocr/`; in the top
  folder every `.py` except `app.py` and `station.py`, and the folders `server/`, `games/`,
  `templates/`, `static/` and `ocr/` if they are still there.

**Coming from a version with the code in the top folder** (before 2026-10-12; what follows
describes the step to the layout of that day, which the paragraph above then continues): the Python
files are in `src/` now, the pages in `src/server/` and the OCR reader in `src/ocr/`.
`git pull` moves them; your `data/`, `scanned_cards/`, `config.yaml` and `.env` stay where
they are and are used as before, and `python app.py` still starts the server. What changes:

- with Docker: nothing but a rebuild (`up -d --build`), of the server and of each station;
- a station without Docker is started as `python src/station_client.py ...`, the card data
  is downloaded with `python src/setup_database.py`;
- an installation made with `scripts/deploy.sh`: run `./scripts/deploy.sh --update` **and
  then `./scripts/deploy.sh` once more**. The update that crosses this change is still
  carried out by the old script - it was already running when `git pull` replaced it - and
  the old script restarts the station's service on a file that has moved and looks for the
  OCR reader in the old folder. The second run is the new script: it writes the two
  services again (the station's names the new file) and takes the OCR reader's installed
  packages along to `src/ocr/`. Until it has run, the station's service does not start
  (the first run still says "Restarted mtg-scanner-station") and cards are read by the
  vision AI only. Tried on 2026-10-12 in a Debian 13 container running systemd and in a
  clone on a laptop, not on a machine that had been installed for real;
- a station whose files were copied by hand into one folder no longer starts that way: the
  code looks for `config.yaml` in the folder *above* its own - lay it out as described under
  the Pi camera above;
- a copy of the project made without Git (rsync, a zip unpacked over the old one) keeps the
  old files in the top folder. Delete them: every `.py` there except `app.py`, and the
  folders `server/`, `games/`, `templates/`, `static/` and `ocr/`.

**Coming from a version with the Docker files in the top folder** (before 2026-10-12): they
are in `deploy/` now, and the documents in `docs/`. `git pull` moves them; your `data/`,
`scanned_cards/` and `.env` stay where they are and are used as before. What changes is the
command for a station and for the GPU file - `-f deploy/docker-compose....yml` as above;
the server's plain `docker compose up -d --build` is the same. The compose files now name
their project `scanner-server`: if your folder has another name, run `docker compose down`
with the *old* files before pulling (containers of the old name would be in the way), and a
station set up on its setup page has its settings in a volume of the old name
(`<folder>_station-data`) - copy it to `scanner-server_station-data`, or set the station up
again on its page. Card data is updated from the web interface (**Settings → Card data → Update
card database**, or the Database counter when it shows a dot).

## Backups

- **Your cards** - the collection, the scanned cards and the decks: the collection page's
  Settings (in the right corner of the header) makes and restores backups in `data/backups/`. One is made
  automatically the first time the server starts each day (the last 7 are kept).
- **Everything** - card data, settings, stations, API keys, review queue: stop the server and
  copy its `data/` folder.

## Everything on one machine, without Docker

One machine can be server and camera at once, by running both programs: the server
(`app.py`) and a camera station (`station_client.py`) that sends its cards to it. The server
itself opens no camera. It could until 2026-10-12: on a machine set up as a service before
that, `./scripts/deploy.sh --update` adds the station's service itself, so the camera keeps
scanning after the update - unless `config.yaml` says `camera.type: remote` ("no camera on
this machine"), which installs and starts only the server.
`scripts/deploy.sh` sets both up on a Linux PC (apt, pacman, dnf, zypper):

```bash
git clone https://github.com/SilentKernel81/scanner-server.git && cd scanner-server
./scripts/deploy.sh                # packages, venv, .env, camera check, OCR reader, card data
./scripts/deploy.sh --camera 2     # use /dev/video2
./scripts/start.sh                 # the server and this machine's camera; Ctrl+C stops both
                                   # or: ./scripts/deploy.sh --service (both start on boot)
```

`http://localhost:5000` lists the cameras - this machine's among them, under the machine's
name - and other stations can connect as well. The camera, its name and the server's address
can be changed on the station's setup page, `http://localhost:8080`.
`./scripts/start.sh --no-station` starts only the server, for a machine without a camera
(as does `camera.type: remote` in `config.yaml`).

Tried on a PC: the start script with a server and a station on one machine (the station
connected, Ctrl+C stopped both), and both service files checked with `systemd-analyze
verify`. Not tried: `deploy.sh --service` installing and starting the two services,
`--update` adding the station's service to an older installation, and scanning with a camera
this way.

| Option | What it does |
|---|---|
| `--service` / `--remove-service` | Install and start / stop and remove the two systemd services: `mtg-scanner` (the server) and `mtg-scanner-station` (this machine's camera). Your data is kept |
| `--update` | Pull the latest code first, then update packages and restart the services. An installation from before 2026-10-12 gets the camera's service added here |
| `--camera N` | Use USB camera `/dev/videoN` (sets `camera.usb_index` in `config.yaml`) |
| `--picamera` | Raspberry Pi camera module (this option of the script is untested; the camera module itself was tried as a station, see below) |
| `--skip-database` / `--refresh-cards` | Don't download the card data / download the latest |

The script is safe to run again: each step is skipped when it is already done. It installs
[light-ocr](https://github.com/arcships/light-ocr) into `src/ocr/` when Node.js 22+ with npm is
there (it needs glibc 2.38 or newer - Debian 13, Ubuntu 24.04); without it every card goes to
the vision AI. `scripts/backup.sh` archives `data/`, the capture images and `.env` to
`~/scanner-backups/`, and `scripts/start.sh` starts the app after checking the key and the
card data.

While the server runs, `scripts/backup.sh` asks it for the database snapshots (all files at one
moment; `SCANNER_URL` if it is not at `http://localhost:5000`), so it can be run at any time -
also with Docker, from the folder that holds `data/`. To bring such an archive back: stop the
server, unpack it over the installation's folder (`tar -xzf scanner-backup-<time>.tar.gz`), and
start the server. This replaces everything with the state of the archive. (Not tried on a whole
server; the snapshots themselves are checked when they are made.)

```bash
sudo systemctl status mtg-scanner       # is it running?
journalctl -u mtg-scanner -f            # live logs (the app also writes data/logs/)
```

## As a desktop program (AppImage)

One file that holds the server, this computer's camera station, Python, the Python packages,
Node.js and the OCR reader - nothing to install (`v4l2-ctl` from v4l-utils is still used when
it is there: focus lock and sweeps). Built by `scripts/build-appimage.sh` (needs `uv`, `curl`,
`tar`, `git`; downloads Node.js and appimagetool once) and by the workflow
`.github/workflows/appimage.yml` when a release is published.

```bash
chmod +x Card_Scanner-x86_64.AppImage
./Card_Scanner-x86_64.AppImage              # starts the server and the camera station, opens the page
./Card_Scanner-x86_64.AppImage --no-browser # without opening the browser
./Card_Scanner-x86_64.AppImage --no-station # only the server (the cameras are elsewhere)
./Card_Scanner-x86_64.AppImage --quit       # stops the one that runs
```

- **Your files** (collection, settings, keys, backups, logs, captures) are in
  `~/.mtg-scanner`; `MTG_SCANNER_HOME=/some/folder` chooses another. A
  `config.yaml` there is laid over the shipped one - it only needs the settings you change.
  A checkout of the project keeps its own `data/` and does not see these files: to run a
  checkout on the AppImage's collection, start it with `MTG_SCANNER_HOME=~/.mtg-scanner`.
- **Only this computer can open the pages** until "Reachable from other devices" is switched
  on in Settings → Server (applies after a restart). The station's setup page
  (`http://localhost:8080`: which camera, its name) follows the same rule.
- **Settings → Server** has Restart and Quit. A second start shows the program that runs.
- **First start**: the card data (~150 MB) is downloaded in the background; the pages work
  meanwhile.

## Troubleshooting

**The station's page says "No camera station connected"** - the station isn't running, or
can't reach the server: check `SCANNER_SERVER` and the log on the station
(`docker compose -f deploy/docker-compose.client.yml logs`). It keeps trying.

**The station is refused** - "wrong or missing station token" in the server's log: give the
station the server's token.

**"No camera found" on the station** - `v4l2-ctl --list-devices` lists the cameras; set
`SCANNER_CAMERA_INDEX`. Only one program can use a camera at a time.

**Permission denied on /dev/video0 (without Docker)** - add your user to the `video` group:
`sudo usermod -aG video $USER`, then log out and in.

**Port 5000 is in use on the server** - set `SCANNER_PORT` in `.env` (stations then use that
port in `SCANNER_SERVER`).

**OCR runs on the CPU although there is a GPU** - `data/logs/ai.log` says `light-ocr ready
(cpu)`: start the server with the GPU compose file, and check `nvidia-smi` works on the host
and `docker info` lists the `nvidia` runtime.

**OCR did not start** - `data/logs/ocr.log` has the reason. Outside Docker it is usually an
older system library (light-ocr needs glibc 2.38) or a missing `npm install` in `src/ocr/`.

**"Vision AI disabled"** - no API key for the selected provider: enter one in Settings, or
switch to a local model.

**The server doesn't start** - `docker compose logs` shows why. With an empty `data/` it
first downloads the card data; without internet it stops there.

## If something goes wrong: the support file

Settings > Server > Support file shows what the file would hold and downloads it: plain text you can read before sending it to whoever helps you. The program sends nothing by itself. When the pages will not open, make it from the command line. It is written to `data/support/` (`~/.mtg-scanner/data/support/` for the desktop program):

```bash
./Card_Scanner-x86_64.AppImage --support-bundle                        # the desktop program
docker exec mtg-scanner-server python app.py --support-bundle          # the Docker server
venv/bin/python app.py --support-bundle                                # from a checkout
```

Keys, passwords, home folders, network addresses and the computer's name are removed. Card names, camera names and what was read from your cards stay, so the file shows part of your collection.
