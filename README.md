# tally-pi

[Product page](https://tally.zumpelars.de/en/) · [Downloads](https://tally.zumpelars.de/en/#download) · Free to use.

**ATEM tally lamps, browser tally and GPIO trigger buttons on a Raspberry Pi.**

tally-pi turns a Raspberry Pi into a small tally appliance next to
[Bitfocus Companion](https://bitfocus.io/companion/). It reads one Blackmagic
ATEM switcher over the network and gives you hardware tally lamps, tally pages
for phones and physical trigger buttons, all set up in one web interface.
No cloud, no build step, Python standard library only.

The same code also runs on **macOS and Windows**, from source or as a
ready-made download from the [Releases](../../releases) page. There, real GPIO
comes from a Numato USB adapter.

[![verify](https://github.com/larszu/tally-pi/actions/workflows/syntax.yml/badge.svg)](https://github.com/larszu/tally-pi/actions/workflows/syntax.yml)
![platform](https://img.shields.io/badge/platform-Pi%20%C2%B7%20macOS%20%C2%B7%20Windows-c51a4a)
![python](https://img.shields.io/badge/python-stdlib%20only-3776ab)

<div align="center">
<img src="docs/img/setup-ui.png" alt="tally-pi setup interface, Tally tab" width="820">
</div>

## What it does

Each camera (or any ATEM source) gets up to three functions, freely combined:

| Function | What it gives you |
|---|---|
| **Browser-Tally** | A QR-code link that any phone or tablet opens. The page turns red (PGM), green (PVW) or near-black (safe) from the live ATEM state. Optional beep and vibration when the camera goes live. |
| **Tally-Lampe** | A GPIO output follows the camera's state. Trigger PGM, PGM+PVW or manual. Polarity per device. |
| **Trigger-Taster** | A button on a GPIO input fires an action: set an ATEM Aux, switch PGM or PVW, or press a Companion button over its HTTP API. Optional release action for hold-to-switch. |

Plus:

- **Stage cue** (`/cue`, `/cue/display`): short messages from the control room
  to a screen on stage. Each cue expires on its own.
- **Live diagnostics**: what the software wants each pin to do, next to what
  the kernel reports, and a live event log.
- **Burst tracker** for noisy inputs (fibre GPIO converters, long cables): a
  flurry of edges counts as one press and one release.

The browser tally only shows red, green or black when it can back that up.
If the Pi cannot reach the switcher, or the page has heard nothing from the
Pi for 8 seconds, the page turns amber and says why in words
(`MISCHER NICHT ERREICHBAR`, `KEINE VERBINDUNG`, `KEINE AUSKUNFT`).

The interface language is German.

## Screenshots

Device card: the three functions in one collapsible card, with a live
PGM/PVW/SAFE badge.

<img src="docs/img/device-card.png" alt="Device card with Browser-Tally, Tally-Lampe and Trigger-Taster" width="820">

Diagnostics and event log:

<img src="docs/img/diagnostics.png" alt="Tally diagnostics table and live event log" width="820">

Browser tally on a phone:

<p>
  <img src="docs/img/browser-tally-pgm.png" alt="Browser tally showing PGM (red)" width="200">
  <img src="docs/img/browser-tally-pvw.png" alt="Browser tally showing PVW (green)" width="200">
</p>

<sub>Made by `docs/screenshots.py`: headless Chromium against the real
`guide_server.py` with demo data. The empty pin columns and `gpiod not
available` are expected, that machine has no GPIO.</sub>

## Try it without a Pi

You need Python 3.9 or newer.

```bash
python3 run-local.py --demo      # Linux, macOS
py -3 run-local.py --demo        # Windows
```

Or double-click `start-local.command` (macOS) or `start-local.bat` (Windows).
Then open `http://localhost:8080/`.

This starts the same services the Pi runs, with config and state in
`.local-run/` instead of `/opt/pi-guide` and `/run/pi-guide`. `--demo` lays
down an example state (three cameras, PGM 1, PVW 2) and does not contact a
switcher.

| Option | Effect |
|---|---|
| `--demo` | example state instead of a real switcher |
| `--atem 192.0.2.10` | connect to a real ATEM at that address |
| `--port 8081` | serve on another port (default 8080) |
| `--host 127.0.0.1` | this machine only (default: all interfaces, so a phone on the same network can connect) |
| `--dir <path>` | put config and state elsewhere (default `.local-run`, in the ready-made build the user folder) |
| `--no-gpio` | do not start the GPIO watchers |
| `--open` | open the interface in the default browser |

On macOS and Windows the first start asks for firewall access. Allow it if
phones on the network should reach the tally pages.

### Ready-made builds for macOS and Windows

Each `v*` tag builds `tally-pi-local-<system>-<version>.zip` and attaches it to
the [Releases](../../releases) page. Unzip and run `tally-pi-local`. No Python
needed. It is the same source, packaged with PyInstaller
(`tally-pi-local.spec`, `scripts/build-local.py`, `.github/workflows/release.yml`).

The macOS build is only ad-hoc-signed. On first launch, right-click and choose
**Open**.

The ready-made build keeps its settings in the user folder:
`~/Library/Application Support/tally-pi` on macOS, `%LOCALAPPDATA%\tally-pi` on
Windows. v0.2.0 and older kept them in `.local-run` in the folder they were
started in; a new version copies `.local-run/conf` from the folder it is started
in, as long as nothing has been set up yet.

**From v0.2.0 on Windows:** that folder is the old program folder. Copy
`.local-run` from it into the new program folder before the first start,
otherwise tally-pi starts with the example cameras.

### Updates

**Hilfe → Version und Updates** shows the installed version. Nothing happens
without a click:

1. **Nach Updates suchen** asks GitHub for the latest published release.
   Drafts and pre-releases are ignored. A daily check can be switched on; it is
   off by default and only shows a hint.
2. **Herunterladen** (ready-made builds only) saves the package for this system
   to the Downloads folder of the computer tally-pi runs on, and checks size and
   SHA-256. Existing files are never overwritten.
3. Installing is manual, after the show: quit tally-pi, keep the old program
   folder, unzip and start the new one. The old folder is the way back. Coming
   from v0.2.0 on Windows, copy `.local-run` over first (see above).

The checksum comes from GitHub together with the package. It detects damaged
downloads; the packages are not signed.

On a Raspberry Pi, run the bootstrap of the wanted release over SSH. It restarts
the tally services and keeps cameras, GPIO mapping and settings:

```bash
curl -fsSL https://raw.githubusercontent.com/larszu/tally-pi/<tag>/bootstrap.sh \
  | sudo REPO_BRANCH=<tag> bash
```

The same command with an earlier tag goes back. This works for releases after
v0.2.0.

### GPIO on macOS and Windows: Numato USB adapter

With a [Numato Lab USB GPIO module](https://numato.com/product-category/digital/gpio/)
(8/16/32/64 channels) plugged in, trigger buttons and tally lamps work on a
desktop too. `numato_watcher.py` owns the board and reads inputs and drives
outputs. In the device settings, `in_gpio` and `out_gpio` then mean Numato
channels instead of Pi BCM pins.

- On the 32-channel board only channels 8–15 drive 25 mA; the others drive
  2 mA, too little for a relay module or an LED. Inputs need an external
  4.7 kΩ pull-up. The interface shows these hints per board.
- No board connected: the interface says so. Nothing is simulated.
- Force a backend with `TALLY_GPIO_BACKEND=pi|numato` (default `auto`).
  Needs `pyserial`; the ready-made builds include it.

The OLED status display is Pi-only (I²C).

## Install on a Raspberry Pi

Requirements: Raspberry Pi 5 (Pi 4 works) with the
[Companion Pi image](https://github.com/bitfocus/companion-pi) or Raspberry Pi
OS with Companion in `/opt/companion/`.

```bash
curl -fsSL https://raw.githubusercontent.com/larszu/tally-pi/main/bootstrap.sh \
  | sudo bash
```

Or clone first and inspect:

```bash
git clone https://github.com/larszu/tally-pi.git
cd tally-pi
sudo bash bootstrap.sh
```

`bootstrap.sh` installs the apt packages (X.org, Chromium, libgpiod and
others), clones the repo to `/opt/tally-pi`, enables I²C, deploys the
services to `/opt/pi-guide` and `/opt/pi-status`, installs systemd units and
udev rules, and sets up autologin with a Chromium kiosk. The kiosk runs as the
Pi's regular user; override with `TARGET_USER=<name>`.

Reboot once after the first install (I²C). Running `bootstrap.sh` again
updates in place without a reboot. Another branch:
`curl … /<branch>/bootstrap.sh | sudo REPO_BRANCH=<branch> bash`.

`update-on-pi.sh` only copies the runtime files to `/opt/pi-guide` and
restarts the watcher services, for quick tests from a working copy.

## Operation

After start-up the HDMI screen shows three tabs:

- `http://<pi>:8080/`: tally-pi interface (Status, Tally, Hilfe)
- `http://<pi>:8000/`: Companion
- `http://<pi>:8000/#/connections`: Companion connections

Leave the kiosk with <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>Q</kbd>.

### Set up a camera

1. Open the **Tally** tab, enter the ATEM address, click **Übernehmen**. The
   status turns green and the source list fills with the ATEM input names.
2. **+ Gerät** adds a device: name, ATEM input, ME.
3. Open the blocks you need:
   - **Browser-Tally**: the QR code works right away. Aux outputs can also
     count as PGM. On the phone, tap **Ton aktivieren** once for beep and
     vibration.
   - **Tally-Lampe**: GPIO pin, *Auslöser* (PGM, PGM+PVW, manual) and
     *Pegel bei on-air* (LOW for opto-coupled relay modules, HIGH for an LED
     with resistor). **Test** latches the pin.
   - **Trigger-Taster**: GPIO pin, *Flanke*, then the *Aktion*: ATEM
     Aux/PGM/PVW with optional source on release, or a Companion button
     (page/row/column, tap or hold). For fibre or other noisy inputs set
     *Halten (ms)* to 5000 or more and *Min-Flanken* to 100 or more.
4. **Speichern**.

The browser tally pages are served on the local network only. Remote access
needs a VPN or tunnel of your own; tally-pi includes none.

### Camera check (Stellprobe)

Before the show, `/probe` (button **Stellprobe** in the *Tally* tab) asks every
camera position whether the right phone is in front of it.

1. Choose the cameras, click **Prüfrunde starten**. Every open tally page of
   these cameras shows a box marked TEST with camera name, input number and a
   three-digit code. The tally colour above it stays live.
2. The operator taps **Ja, stimmt** or **Falsche Kamera**.
3. The control page shows each position as *Offen*, *Bestätigt*, *Falsche
   Kamera* or *Offline* (no visible tally page for 8 s, also after a
   confirmation).

The box disappears as soon as the camera goes on air. An answer counts only for
its own round; a round ends after 10 minutes. The check sends nothing to the
ATEM or the GPIO outputs, and answers are kept in memory only.

### Stage cue

- `/cue`: control page with a text field, three signals (info, wrap, stop)
  and *clear*.
- `/cue/display`: stage screen. One large message, no controls. Urgency is
  shown in words and colour.

A cue expires after 120 s by default (max 900 s). If the connection drops,
the display shows `KEINE VERBINDUNG ZUR REGIE` and removes the old text.
There is no read receipt and no countdown.

### Troubleshooting triggers

1. Watch the **Live-Tally-Log**. Each release line shows `[N edges]`. Real
   presses produce hundreds of edges, crosstalk glitches usually fewer than
   20. Set *Min-Flanken* between the two.
2. **Trigger feuern** and **Dry-Run** in the trigger block test the action
   without the physical button.
3. The **Status** tab shows live pin levels and the burst tracker's pressed
   state.

## Hardware and wiring

Full guide with schematics: **[docs/hardware/README.md](docs/hardware/README.md)**.
It covers a relay module on the Pi, an isolated 8-channel I/O interface for
CCU tally inputs, fibre beltpacks, switcher GPI, 12 V lamps and zoom-demand
buttons, plus the Numato channel groups.

Short version:

- **Target:** Raspberry Pi 5 (Debian 13 trixie, aarch64); Pi 4 works.
- **Usable pins** (input and output): BCM 4, 5, 6, 12, 13, 16–27. The
  interface rejects I²C, UART, SPI and EEPROM pins and does not allow the
  same pin as input and output.
- **Outputs** are 3.3 V, 4 mA on a Pi 5 (8 mA on a Pi 4). *Pegel = LOW* drives
  open-drain, *Pegel = HIGH* drives push-pull. Anything bigger goes through a
  relay, opto-coupler or driver.
- **Relay module:** VCC to 3.3 V, JD-VCC to an external 5 V supply with the
  jumper removed, common GND. Never 5 V on the opto-coupler side.
- **Inputs** use the internal pull-up; button between pin and GND, 100 nF
  across it.
- **OLED (optional):** SSD1306 128×64 on I²C bus 1, address `0x3C`.

## How it is built

| File | Role |
|---|---|
| `setup-guide.html` | The web interface. Plain HTML/CSS/JS. |
| `guide_server.py` | HTTP server on port 8080: interface, config, tally pages (`/tally/…`), cue (`/cue/…`), diagnostics, log stream. Drives the tally outputs. |
| `atem_watcher.py` | ATEM client over UDP, no external library. Writes the switcher state, accepts `set_aux`, `set_program`, `set_preview`. |
| `gpio_watcher.py` | Reads Pi GPIO inputs (libgpiod) and fires the actions. |
| `numato_watcher.py`, `numato_io.py` | Numato USB board: inputs, outputs, port discovery. |
| `tally_actions.py` | Shared "edge to action" logic for both GPIO sources. |
| `cmd_channel.py` | Local command channel: unix socket, loopback TCP on Windows. |
| `paths.py` | Config and state paths per platform (`PI_GUIDE_CONF`, `PI_GUIDE_STATE`). |
| `pi_status.py` | Optional OLED status display. |
| `run-local.py` | Starts all services on a desktop. |
| `bootstrap.sh`, `update-on-pi.sh` | Pi installer and quick redeploy. |

systemd units on the Pi:

| Unit | Purpose | Default |
|---|---|---|
| `pi-guide.service` | web server, tally outputs | enabled |
| `pi-atem-watcher.service` | ATEM connection | enabled |
| `pi-gpio-watcher.service` | Pi GPIO inputs | enabled |
| `pi-numato-watcher.service` | Numato USB board | enabled |
| `pi-status.service` | OLED display | disabled |

Config lives in `/opt/pi-guide/tally.json` and is written by the interface.
Runtime state lives in `/run/pi-guide/` (tmpfs, cleared on reboot). Example
`tally.json`:

```json
{
  "atem_ip": "192.0.2.10",
  "devices": [
    {
      "id": "cam1", "name": "Kamera 1", "input": 1, "me": 1, "aux": [],
      "out_gpio": 17, "out_trigger": "pgm", "out_active_high": false,
      "in_gpio": 27, "in_edge": "falling", "in_debounce_ms": 20,
      "in_hold_release_ms": 5000, "in_burst_min_edges": 100,
      "in_action_type": "atem_aux", "in_atem_aux": 1,
      "in_atem_source": 5, "in_atem_source_release": 10010,
      "in_companion_mode": "tap"
    }
  ]
}
```

`/opt/pi-guide/bindings.json` holds older GPIO bindings and is still read.
New setups use the Tally tab.

## Tests

```bash
python3 -m unittest discover -s tests
```

The `verify` workflow runs the tests on Ubuntu, macOS and Windows. They cover
the ATEM packet format, the tally state decision, the burst tracker, pin
conflicts, the cue, the Numato board and a real local start of the server.

## Project page and demo

`.github/workflows/pages.yml` renders this README and the docs into a web page
and adds a live demo built by `scripts/build-demo.py`: the real
`setup-guide.html`, with every answer computed beforehand by
`guide_server.py`. It publishes to GitHub Pages only when Pages is enabled for
the repository; otherwise the run builds and skips publishing.

## Scope

tally-pi reads **one ATEM switcher**. Other switchers, TSL UMD input or
output and multi-switcher tally logic are not implemented.

## License

Proprietary. The source is published for inspection; it is not open source.
Official builds may be used free of charge. Details and contact: [LICENSE](LICENSE).
