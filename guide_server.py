#!/usr/bin/env python3
"""Serves setup-guide.html, live GPIO status, and bindings API on port 8080."""
import html as html_mod
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path
import sys

# Die Pfade liegen in `paths.py` — dieselbe Datei liegt neben diesem Programm,
# auf dem Pi wie im Arbeitsverzeichnis. Der Pfad-Eintrag davor ist noetig, weil
# systemd die Programme mit einem anderen Arbeitsverzeichnis startet als dem
# Verzeichnis, in dem sie liegen.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_check  # noqa: E402
import paths  # noqa: E402
import cmd_channel  # noqa: E402
import tally_probe  # noqa: E402

ROOT = Path(__file__).resolve().parent
# Der Port. `GUIDE_PORT` gibt es, damit `run-local.py --port` nicht luegt:
# ein Schalter, der die Zahl nur in der Ausgabe aendert und nicht im Server,
# waere schlimmer als kein Schalter. Auf dem Pi ist die Variable nicht
# gesetzt und es bleibt bei 8080 — die systemd-Unit und der Kiosk-Browser
# merken nichts davon.
PORT = int(os.environ.get("GUIDE_PORT", "8080"))
DEBUG_GPIO = Path("/sys/kernel/debug/gpio")
# Die Pfade kommen aus `paths.py` — eine Stelle statt neunzehn. Ohne
# gesetzte Umgebungsvariablen sind es genau die alten, siehe dort.
BINDINGS_FILE = paths.BINDINGS_FILE
NUMATO_STATE_FILE = paths.NUMATO_STATE
ATEM_STATE_FILE = paths.ATEM_STATE
INPUT_STATE_FILE = paths.INPUT_STATE
TALLY_CONFIG_FILE = paths.TALLY_FILE
EVENT_LOG_FILE = paths.EVENTS_LOG
EVENT_LOG_MAX = 1_000_000  # bytes before rotation
EVENT_LOG_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# BEDARF 86 — die Tally-Seite eines entfernten Beitragenden.
#
#   > Remote guests have no reliable way to know they are live; the in-room
#   > tally chain is solved and stops at the venue boundary.
#
# Belegt durch steveseguin/vdo.ninja#569 (Tally im Director-View, 2020) und
# #654 (On-Air-Anzeige und HOERBARER Alarm fuer Gaeste, 2021) — beide seit
# Jahren offen.
#
# WAS HIER NICHT GEBAUT WIRD: die Erreichbarkeit. Der Pi steht im Haus-LAN;
# ein Gast im Homeoffice kommt ohne Tunnel oder Relay nicht heran. Ein Relay
# waere ein Cloud-Dienst mit Anmeldung, Hosting und NAT-Durchstich — das ist
# kein Detail dieser Seite, sondern ein eigenes Produkt, und es widerspraeche
# der Zusage dieses Repos („No build step, no cloud, no framework"). Wer die
# Seite von aussen erreichbar macht, tut das mit seinem eigenen Tunnel.
#
# WAS HIER GEBAUT WIRD: dass die Seite NICHT LUEGT, wenn sie die Verbindung
# verliert. Genau das ist der Teil, der ueber eine Fernstrecke bricht, und
# genau der fehlte:
#
#   1. Der Heartbeat war ein SSE-KOMMENTAR (`: ping`). Kommentare loesen
#      `onmessage` NICHT aus — die Seite konnte ihn also nicht sehen. Eine
#      halboffene Verbindung durch ein NAT (die Normallage einer Fernstrecke)
#      liefert nichts mehr, feuert aber auch kein `onerror`. Die Seite zeigte
#      den letzten Zustand weiter. FUER IMMER.
#   2. Es gab keinen Wachhund auf der Seite.
#   3. `offline` war ein dunkles Blau (#1e293b) neben `safe` (#111) — auf
#      einem Handy im Tageslicht nicht unterscheidbar.
#   4. Ein leerer Zustand fiel auf `safe` zurueck, also auf die BERUHIGENDE
#      Antwort. `tests/test_tally_state.py` haelt fuer die Server-Funktion
#      ausdruecklich fest: „Ein unbekannter Zustand darf nicht wie 'sicher'
#      aussehen." Fuer die Seite galt das Gegenteil.
#
# Die Zahlen stehen hier und werden in die Seite eingesetzt, damit Sender und
# Wachhund nicht getrennt voneinander verstellt werden koennen.
# ---------------------------------------------------------------------------

#: Abstand, in dem der Stream den Zustand auch UNVERAENDERT sendet (Sekunden).
TALLY_HEARTBEAT_S = 3.0
#: Ab wann die Seite ihren Zustand fuer veraltet erklaert (Sekunden).
#: Bewusst mehr als das Doppelte: ein einzelner verlorener Herzschlag ueber
#: eine Mobilfunkstrecke ist normal, zwei sind ein Befund.
TALLY_STALE_S = 8.0


def tally_stream_should_send(state, last_state, seconds_since_send,
                             heartbeat_s=TALLY_HEARTBEAT_S):
    """Soll der Stream jetzt senden?

    Zwei Gruende, und beide zaehlen: der Zustand hat sich GEAENDERT, oder der
    letzte Versand ist zu lange her. Der zweite ist der neue: ohne ihn kann
    die Seite eine tote Leitung nicht von einem ruhigen Mischer unterscheiden,
    und der Unterschied ist genau das, was ein Gast wissen muss.

    `last_state is None` heisst „noch nie gesendet" und muss senden -- sonst
    wartet ein frisch verbundener Gast bis zum naechsten Schnitt auf seine
    erste Auskunft.
    """
    if last_state is None or state != last_state:
        return True
    return seconds_since_send >= heartbeat_s


# Physical header pin for each BCM GPIO (2..27)
BCM_TO_PIN = {
    2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21,
    10: 19, 11: 23, 12: 32, 13: 33, 14: 8, 15: 10, 16: 36,
    17: 11, 18: 12, 19: 35, 20: 38, 21: 40, 22: 15, 23: 16,
    24: 18, 25: 22, 26: 37, 27: 13,
}

LINE_RE = re.compile(
    r"gpio-(\d+)\s+\(\s*GPIO(\d+)\s*(?:\|([^)]*?))?\s*\)"
    r"(?:\s+(in|out))?"
    r"(?:\s+(hi|lo))?"
)

# `pinctrl get` output, e.g. "17: ip    pd | lo // GPIO17 = input"
PINCTRL_RE = re.compile(
    r"^\s*(\d+):\s+(\S+)\s+(\S+)\s*\|\s*(\S+)"
)


def read_pinctrl_bias():
    """Return dict[bcm] -> 'pu' | 'pd' | 'none' by parsing `pinctrl get`."""
    try:
        out = subprocess.run(
            ["pinctrl", "get"],
            capture_output=True, text=True, timeout=2, check=False,
        ).stdout
    except (FileNotFoundError, subprocess.SubprocessError):
        return {}
    result = {}
    for line in out.splitlines():
        m = PINCTRL_RE.match(line)
        if not m:
            continue
        bcm = int(m.group(1))
        pull = m.group(3)
        if pull == "pu":
            result[bcm] = "pu"
        elif pull == "pd":
            result[bcm] = "pd"
        else:
            result[bcm] = "none"
    return result


def parse_gpio_state():
    result = {}
    try:
        text = DEBUG_GPIO.read_text(errors="replace")
    except Exception as e:
        return {"error": str(e)}
    bias_map = read_pinctrl_bias()
    for line in text.splitlines():
        m = LINE_RE.search(line)
        if not m:
            continue
        global_line = int(m.group(1))
        bcm = int(m.group(2))
        if bcm not in BCM_TO_PIN:
            continue
        consumer = (m.group(3) or "").strip()
        direction = m.group(4) or None
        value_s = m.group(5)
        value = 1 if value_s == "hi" else (0 if value_s == "lo" else None)
        result[str(bcm)] = {
            "bcm": bcm,
            "pin": BCM_TO_PIN[bcm],
            "consumer": consumer,
            "claimed": bool(consumer),
            "direction": direction,
            "value": value,
            "bias": bias_map.get(bcm),
            "global_line": global_line,
            "sysfs": consumer == "sysfs",
        }
    # Merge in software-level "pressed" state from gpio_watcher's burst
    # trackers. The raw pad level can flip HIGH while the user is still
    # holding the button (fiber link goes quiet between bursts), so the
    # UI's "GEDRÜCKT" badge needs the SW-tracked state, not just the
    # momentary level.
    try:
        input_state = json.loads(INPUT_STATE_FILE.read_text())
        for bcm_str, info in input_state.items():
            if bcm_str in result and isinstance(info, dict):
                result[bcm_str]["sw_pressed"] = bool(info.get("pressed"))
                ec = info.get("edge_count")
                if isinstance(ec, int):
                    result[bcm_str]["sw_edge_count"] = ec
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    except Exception:
        pass
    return result


def load_bindings():
    if not BINDINGS_FILE.exists():
        return []
    try:
        data = json.loads(BINDINGS_FILE.read_text())
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def save_bindings(bindings):
    BINDINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    # atomic write so watcher sees complete file
    fd, tmp = tempfile.mkstemp(dir=str(BINDINGS_FILE.parent), prefix=".bindings-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(bindings, f, indent=2)
        os.replace(tmp, BINDINGS_FILE)
        try:
            os.chmod(BINDINGS_FILE, 0o664)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def validate_binding(b):
    """Raise ValueError if binding is malformed."""
    if not isinstance(b, dict):
        raise ValueError("binding must be object")
    source = b.get("source", "pi")
    if source not in ("pi", "numato"):
        raise ValueError("source must be pi|numato")
    if source == "pi":
        bcm = b.get("bcm")
        if not isinstance(bcm, int) or bcm not in BCM_TO_PIN:
            raise ValueError(f"bcm must be one of {sorted(BCM_TO_PIN)}")
    else:
        ch = b.get("channel")
        if not isinstance(ch, int) or ch < 0 or ch > 31:
            raise ValueError("channel must be 0..31")
    if b.get("trigger_edge") not in (None, "rising", "falling", "both"):
        raise ValueError("trigger_edge must be rising|falling|both")
    if b.get("bias") not in (None, "pull-up", "pull-down", "none"):
        raise ValueError("bias must be pull-up|pull-down|none")
    deb = b.get("debounce_ms", 20)
    if not isinstance(deb, int) or deb < 0 or deb > 5000:
        raise ValueError("debounce_ms must be 0..5000")
    action = b.get("action") or {}
    kind = action.get("kind")
    if kind not in ("press", "down_up", "variable"):
        raise ValueError("action.kind must be press|down_up|variable")
    if kind in ("press", "down_up"):
        for k in ("page", "row", "column"):
            v = action.get(k)
            if not isinstance(v, int) or v < 0 or v > 999:
                raise ValueError(f"action.{k} must be 0..999")
    if kind == "variable":
        name = action.get("variable", "")
        if not re.match(r"^[A-Za-z0-9_]{1,64}$", name):
            raise ValueError("action.variable must match [A-Za-z0-9_]{1,64}")


# ---------------------------------------------------------------------------
# Ein Pin kann nur EINEM gehoeren — und das weiss keiner der beiden Vertraege.
#
# BEFUND (Defektformen-Sweep, Form `vertrag-nur-feldnamen`, gemessen
# 2026-09-07). Der Pi fuehrt ZWEI Listen ueber dieselben physischen Leitungen:
#
#   `tally.json`    Geraete mit `out_gpio` (Lampe) und `in_gpio` (Taster)
#   `bindings.json` Companion-Bindungen mit `bcm`
#
# Beide haben einen ordentlichen Waechter, und beide pruefen ausschliesslich
# ihre EIGENEN Feldnamen. `validate_tally_config` fuehrt sogar ein `seen_gpio`
# und lehnt einen doppelt vergebenen Pin ab — aber nur innerhalb der
# Geraeteliste. `validate_binding` prueft `bcm in BCM_TO_PIN` und sonst
# nichts: nicht, ob zwei Bindungen auf demselben Pin sitzen, und erst recht
# nicht, ob der Pin schon eine Tally-Lampe traegt.
#
# Was dabei herauskommt, ist kein Datenfehler, sondern ein Geraetefehler:
# `pi-gpio-watcher` fordert die Leitung als EINGANG an, waehrend der
# Guide-Server sie als AUSGANG haelt. libgpiod gibt eine Leitung nur einmal
# heraus; wer zweiter ist, bekommt EBUSY. Je nach Startreihenfolge geht
# entweder die Lampe nicht an oder der Taster nicht — und keine Seite sagt,
# warum. Beide Oberflaechen zeigen ihre Zeile als gespeichert und gueltig.
#
# NICHT geaendert, mit Absicht: die beiden Listen sind sich auch UNEINIG,
# welche Pins es gibt. `USABLE_BCMS` laesst 17 Pins zu (ohne I2C, SPI, UART),
# `BCM_TO_PIN` alle 26. Eine Bindung darf also auf BCM 14 (UART TX) sitzen,
# ein Tally-Ausgang nicht. Das enger zu ziehen wuerde bestehende, laufende
# Installationen ungueltig machen — wer SPI abgeschaltet hat, benutzt BCM
# 7..11 voellig zu Recht. Der Widerspruch steht deshalb hier benannt statt
# stillschweigend behoben.
# ---------------------------------------------------------------------------
def pin_belegung(cfg, bindings):
    """bcm -> Klartext, wofuer der Pin vergeben ist.

    Eine Stelle, an der beide Listen zusammenkommen. Wer eine dritte Liste
    ueber dieselben Leitungen anlegt, traegt sie hier ein — sonst faellt die
    Kollision wieder erst am Geraet auf.
    """
    aus = {}
    for d in (cfg.get("devices") or []):
        if not isinstance(d, dict):
            continue
        name = d.get("name") or d.get("id") or "?"
        for feld, wofuer in (("out_gpio", "Tally-Ausgang"), ("in_gpio", "Taster")):
            bcm = d.get(feld)
            if isinstance(bcm, int):
                aus.setdefault(bcm, f"{wofuer} von \"{name}\"")
    for i, b in enumerate(bindings or []):
        if not isinstance(b, dict) or b.get("source", "pi") != "pi":
            continue
        bcm = b.get("bcm")
        if isinstance(bcm, int):
            aus.setdefault(bcm, f"Companion-Bindung #{i + 1}")
    return aus


def pruefe_pin_konflikte(cfg, bindings):
    """Wirft, wenn eine Leitung zweimal vergeben ist.

    Geprueft wird gegen BEIDE Listen zusammen — der Konflikt entsteht
    zwischen ihnen, und keiner der beiden Waechter kann ihn allein sehen.
    """
    belegt = {}
    def nimm(bcm, wofuer):
        if not isinstance(bcm, int):
            return
        if bcm in belegt:
            raise ValueError(
                f"GPIO {bcm} ist doppelt vergeben: {belegt[bcm]} und {wofuer}. "
                "Eine Leitung kann nur einem gehoeren — sonst bekommt der "
                "zweite Dienst beim Start EBUSY und faellt still aus.")
        belegt[bcm] = wofuer

    for d in (cfg.get("devices") or []):
        if not isinstance(d, dict):
            continue
        name = d.get("name") or d.get("id") or "?"
        nimm(d.get("out_gpio"), f"Tally-Ausgang von \"{name}\"")
        nimm(d.get("in_gpio"), f"Taster von \"{name}\"")
    for i, b in enumerate(bindings or []):
        if not isinstance(b, dict) or b.get("source", "pi") != "pi":
            continue
        nimm(b.get("bcm"), f"Companion-Bindung #{i + 1}")


# ---------------------------------------------------------------------------
# Netzwerk-Anzeige — drei Wege zu derselben Frage.
#
# WOFUER DIE ANZEIGE DA IST: Der Pi steht ohne Bildschirm im Rack, und die
# Oberflaeche beantwortet „unter welcher Adresse erreiche ich das Ding vom
# Handy aus?". Am Schreibtisch ist die Frage dieselbe — nur `ip` gibt es
# dort nicht: das Kommando ist Linux-eigen (iproute2). Auf dem Mac hiess die
# Antwort deshalb bis 2026-09-12 `[Errno 2] No such file or directory: 'ip'`
# und unter Windows genauso. Eine Fehlermeldung an der Stelle, wo eine
# Adresse stehen soll, ist keine Auskunft.
#
# WAS NICHT GETAN WIRD: `ipconfig` unter Windows auslesen. Dessen Ausgabe ist
# uebersetzt („Drahtlos-LAN-Adapter WLAN"), und ein Parser, der an einer
# deutschen Windows-Installation etwas anderes sieht als an einer englischen,
# ist schlimmer als keiner. Wo kein verlaessliches Kommando da ist, fragt der
# Server die Socket-Schnittstelle — die kennt keine Sprache.
# ---------------------------------------------------------------------------

def _ifaces_ip_kommando():
    """Linux: `ip -4 -j addr show` — Schnittstellennamen inklusive."""
    out = subprocess.run(
        ["ip", "-4", "-j", "addr", "show"],
        capture_output=True, text=True, timeout=3,
    )
    ifaces = []
    for i in json.loads(out.stdout):
        name = i.get("ifname")
        if name == "lo":
            continue
        addrs = [a.get("local") for a in i.get("addr_info", []) if a.get("local")]
        ifaces.append({"name": name, "addresses": addrs,
                       "state": i.get("operstate", "UNKNOWN")})
    return ifaces


def _ifaces_ifconfig(text=None):
    """macOS/BSD: `ifconfig -a`. Die Ausgabe ist nicht uebersetzt.

    `text` gibt es fuer den Test: dieser Zweig laeuft nur auf einem Mac, und
    ein Parser, der nur dort pruefbar ist, wird genau dann falsch, wenn
    niemand hinsieht. `tests/test_plattformen.py` schickt echte
    `ifconfig -a`-Ausgabe hindurch — auf jeder Plattform.
    """
    if text is None:
        text = subprocess.run(["ifconfig", "-a"], capture_output=True,
                              text=True, timeout=3).stdout
    ifaces, aktuell = [], None
    for zeile in text.splitlines():
        if zeile and not zeile[0].isspace():
            name = zeile.split(":", 1)[0].strip()
            up = "UP" in zeile.split("<", 1)[-1].split(">", 1)[0].split(",")
            aktuell = {"name": name, "addresses": [],
                       "state": "UP" if up else "DOWN"}
            if name != "lo0":
                ifaces.append(aktuell)
            else:
                aktuell = None
        elif aktuell is not None:
            teile = zeile.split()
            if teile and teile[0] == "inet" and len(teile) > 1:
                aktuell["addresses"].append(teile[1])
    return [i for i in ifaces if i["addresses"]]


def _ifaces_ueber_sockets():
    """Ueberall sonst (Windows): die Adressen, die das System selbst nennt.

    Ohne Schnittstellennamen — die gibt keine portable Schnittstelle her.
    Das steht als `note` dabei, statt einen Namen zu erfinden.
    """
    adressen = []

    def nimm(a):
        if a and not a.startswith("127.") and a not in adressen:
            adressen.append(a)

    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            nimm(res[4][0])
    except OSError:
        pass
    # Die Adresse, ueber die der Rechner ins LAN spricht. Kein Paket geht
    # raus — `connect` auf UDP waehlt nur die Route. Sie fehlt oben, wenn
    # der Hostname nicht aufloest, und genau die will der Nutzer sehen.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        nimm(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    if not adressen:
        return []
    return [{"name": "(diese Maschine)", "addresses": adressen, "state": "UP",
             "note": "Schnittstellennamen nennt dieses Betriebssystem nicht "
                     "ohne Zusatzpaket — die Adressen stimmen."}]


def get_ipconfig():
    """Return list of interfaces with their IPv4 addresses."""
    if sys.platform.startswith("linux"):
        wege = (_ifaces_ip_kommando, _ifaces_ueber_sockets)
    elif sys.platform == "darwin":
        wege = (_ifaces_ifconfig, _ifaces_ueber_sockets)
    else:
        wege = (_ifaces_ueber_sockets,)

    ifaces, fehler = [], []
    for weg in wege:
        try:
            ifaces = weg()
        except Exception as e:
            fehler.append(f"{weg.__name__}: {e}")
            continue
        if ifaces:
            break
    if not ifaces:
        # Auch das ist eine Auskunft: keine Adresse gefunden, und woran es lag.
        ifaces = [{"error": "; ".join(fehler) or "keine IPv4-Adresse gefunden"}]
    return {"hostname": socket.gethostname(), "interfaces": ifaces,
            "platform": sys.platform}


def get_numato_state():
    """Return Numato watcher state (written by numato_watcher.py)."""
    if not NUMATO_STATE_FILE.exists():
        return {"connected": False, "device": None}
    try:
        return json.loads(NUMATO_STATE_FILE.read_text())
    except Exception:
        return {"connected": False, "device": None, "error": "state parse error"}


# ---------------------------------------------------------------------------
# Tally support (ATEM only).
# ---------------------------------------------------------------------------
GPIO_TRIGGER_MODES = ("pgm", "pgm_pvw", "manual")
GPIO_INPUT_EDGES = ("falling", "rising", "both")
GPIO_INPUT_ACTIONS = ("none", "companion", "atem_aux", "atem_pgm", "atem_pvw")

# BCM pins safe to claim (avoid I2C/UART/SPI/EEPROM).
USABLE_BCMS = (4, 5, 6, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27)

DEFAULT_TALLY_CONFIG = {
    "atem_ip": "",
    # Each device groups the configuration for one ATEM source:
    #   id, name, input, me?, aux?           (browser-tally)
    #   out_gpio?, out_trigger?              (hardware tally-lamp output)
    #   in_gpio?, in_edge?, in_action_type?  (trigger-button input)
    #     in_atem_aux?, in_atem_source?      (when in_action_type=atem_aux)
    #     in_companion_page?, in_companion_row?, in_companion_col?
    #                                        (when in_action_type=companion)
    "devices": [],
}


def _migrate_device(d):
    """Rename legacy gpio/gpio_trigger fields to out_gpio/out_trigger."""
    if not isinstance(d, dict):
        return d
    if "out_gpio" not in d and "gpio" in d:
        d["out_gpio"] = d.pop("gpio")
    if "out_trigger" not in d and "gpio_trigger" in d:
        d["out_trigger"] = d.pop("gpio_trigger")
    return d


def load_tally_config():
    if not TALLY_CONFIG_FILE.exists():
        return dict(DEFAULT_TALLY_CONFIG)
    try:
        d = json.loads(TALLY_CONFIG_FILE.read_text())
        if not isinstance(d, dict):
            return dict(DEFAULT_TALLY_CONFIG)
        out = dict(DEFAULT_TALLY_CONFIG)
        out.update({k: v for k, v in d.items() if k in DEFAULT_TALLY_CONFIG})
        if not isinstance(out["devices"], list):
            out["devices"] = []
        out["devices"] = [_migrate_device(dev) for dev in out["devices"]
                          if isinstance(dev, dict)]
        return out
    except Exception:
        return dict(DEFAULT_TALLY_CONFIG)


# Felder, die der PI besitzt und ein Poster nicht mitbringt.
#
# WARUM ES DIESE LISTE GIBT (gemessen 2026-09-04). `POST /tally-config` schrieb
# das gepostete Objekt vollstaendig; `load_tally_config` fuellt fehlende
# Schluessel aus DEFAULT_TALLY_CONFIG nach, und dort ist `atem_ip` leer.
#
# Der Planer erzeugt eine Datei mit genau `{id, name, input}` je Geraet -- und
# zwar mit Absicht: `tallyMap.ts` laesst `out_gpio`, `out_trigger` und `me`
# ausdruecklich weg, weil das Verdrahtungs-Entscheidungen an der Hardware sind
# und der Plan sie nicht kennt. Woertlich dort: "eine erfundene Pin-Nummer
# waere schlimmer als ein fehlendes Feld".
#
# Genau diese Zurueckhaltung wurde hier bestraft: wer die Planer-Datei postete
# (oder von Hand nach tally.json kopierte), loeschte `atem_ip` und JEDE
# GPIO-Zuordnung. `tally_state_for_device` liefert danach fuer alles "offline",
# und keine Lampe schaltet mehr. Der Medienbruch war damit nicht bloss
# unbequem, er war zerstoererisch.
#
# Die Regel jetzt: der Poster besitzt die Rollen-Liste (id, name, input, me,
# aux). Der Pi besitzt die Verdrahtung. Ein Feld, das der Poster NICHT als
# Schluessel mitschickt, bleibt stehen; ein Feld, das er mitschickt -- auch
# leer oder null --, gewinnt. Absent heisst "weiss ich nicht", nicht "loesch
# das".
PI_OWNED_DEVICE_FIELDS = (
    "out_gpio",
    "out_trigger",
    "in_gpio",
    "in_edge",
    "in_action_type",
    "in_atem_aux",
    "in_atem_source",
    "in_companion_page",
    "in_companion_row",
    "in_companion_col",
)


def merge_tally_config(new_cfg, old_cfg):
    """Neue Konfiguration ueber die alte legen, ohne die Verdrahtung zu verlieren.

    Reine Funktion -- ohne Datei, ohne Netz, ohne Hardware pruefbar.
    """
    if not isinstance(new_cfg, dict):
        return new_cfg
    out = dict(new_cfg)

    # Top-Level: nur nachtragen, was gar nicht mitgeschickt wurde.
    for key in DEFAULT_TALLY_CONFIG:
        if key == "devices":
            continue
        if key not in out and isinstance(old_cfg, dict) and key in old_cfg:
            out[key] = old_cfg[key]

    old_by_id = {}
    for dev in (old_cfg or {}).get("devices") or []:
        if isinstance(dev, dict) and dev.get("id"):
            old_by_id[dev["id"]] = dev

    merged = []
    for dev in out.get("devices") or []:
        if not isinstance(dev, dict):
            continue
        alt_dev = old_by_id.get(dev.get("id"))
        if not alt_dev:
            merged.append(dev)
            continue
        neu_dev = dict(dev)
        for field in PI_OWNED_DEVICE_FIELDS:
            if field not in neu_dev and field in alt_dev:
                neu_dev[field] = alt_dev[field]
        merged.append(neu_dev)
    out["devices"] = merged
    return out


def save_tally_config(cfg):
    TALLY_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(TALLY_CONFIG_FILE.parent), prefix=".tally.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, TALLY_CONFIG_FILE)
        try:
            os.chmod(TALLY_CONFIG_FILE, 0o664)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def validate_tally_config(cfg):
    if not isinstance(cfg, dict):
        raise ValueError("config must be object")
    atem_ip = cfg.get("atem_ip", "") or ""
    if atem_ip and not re.match(r"^[0-9a-zA-Z\.\-]{1,64}$", atem_ip):
        raise ValueError("atem_ip contains invalid characters")
    devs = cfg.get("devices") or []
    if not isinstance(devs, list):
        raise ValueError("devices must be list")
    ids = set()
    seen_gpio = set()
    for d in devs:
        if not isinstance(d, dict):
            raise ValueError("device entry must be object")
        did = d.get("id", "")
        if not isinstance(did, str) or not re.match(r"^[A-Za-z0-9_\-]{1,32}$", did):
            raise ValueError("device id must match [A-Za-z0-9_-]{1,32}")
        if did in ids:
            raise ValueError(f"duplicate device id: {did}")
        ids.add(did)
        name = d.get("name", "")
        if not isinstance(name, str) or len(name) > 64:
            raise ValueError("device name must be string, max 64 chars")
        inp = d.get("input")
        if not isinstance(inp, int) or inp < 0 or inp > 99999:
            raise ValueError("device input must be non-negative int")
        me = d.get("me", 1)
        if not isinstance(me, int) or me < 1 or me > 4:
            raise ValueError("device me must be int 1..4")
        aux = d.get("aux", [])
        if not isinstance(aux, list):
            raise ValueError("device aux must be list")
        for a in aux:
            if not isinstance(a, int) or a < 1 or a > 32:
                raise ValueError("device aux entries must be int 1..32")

        def _check_pin(value, label):
            if value is None:
                return None
            if not isinstance(value, int) or value not in USABLE_BCMS:
                raise ValueError(f"{label} must be one of {USABLE_BCMS}")
            if value in seen_gpio:
                raise ValueError(f"GPIO {value} already used by another device "
                                 f"({label})")
            seen_gpio.add(value)
            return value

        # Hardware tally-lamp output (Pi drives pin from ATEM state).
        _check_pin(d.get("out_gpio"), "out_gpio")
        trig = d.get("out_trigger", "pgm")
        if trig not in GPIO_TRIGGER_MODES:
            raise ValueError(f"out_trigger must be one of {GPIO_TRIGGER_MODES}")
        if not isinstance(d.get("out_active_high", False), bool):
            raise ValueError("out_active_high must be true or false")

        # Trigger button input (Pi watches pin, fires action on edge).
        in_pin = _check_pin(d.get("in_gpio"), "in_gpio")
        edge = d.get("in_edge", "falling")
        if edge not in GPIO_INPUT_EDGES:
            raise ValueError(f"in_edge must be one of {GPIO_INPUT_EDGES}")
        act = d.get("in_action_type", "none")
        if act not in GPIO_INPUT_ACTIONS:
            raise ValueError(f"in_action_type must be one of {GPIO_INPUT_ACTIONS}")
        if in_pin is not None and act in ("atem_aux", "atem_pgm", "atem_pvw"):
            if act == "atem_aux":
                aux_n = d.get("in_atem_aux")
                if not isinstance(aux_n, int) or aux_n < 1 or aux_n > 32:
                    raise ValueError("in_atem_aux must be int 1..32")
            src = d.get("in_atem_source")
            if src is not None and (not isinstance(src, int) or src < 0 or src > 99999):
                raise ValueError("in_atem_source must be int 0..99999 or null")
            rel = d.get("in_atem_source_release")
            if rel is not None and (not isinstance(rel, int) or rel < 0 or rel > 99999):
                raise ValueError("in_atem_source_release must be int 0..99999 or null")
        if in_pin is not None and act == "companion":
            for f in ("in_companion_page", "in_companion_row", "in_companion_col"):
                v = d.get(f, 0)
                if not isinstance(v, int) or v < 0 or v > 99:
                    raise ValueError(f"{f} must be int 0..99")
            mode = d.get("in_companion_mode", "tap")
            if mode not in ("tap", "hold"):
                raise ValueError("in_companion_mode must be 'tap' or 'hold'")
        # Optional per-binding debounce override (libgpiod ms).
        deb = d.get("in_debounce_ms")
        if deb is not None and (not isinstance(deb, int) or deb < 0 or deb > 2000):
            raise ValueError("in_debounce_ms must be int 0..2000 or null")
        # Optional burst-release timeout (ms): if > 0, the gpio_watcher
        # uses a software burst tracker that collapses a stream of bouncy
        # edges into one logical press at the start and one release after
        # this many ms of edge-silence.
        hr = d.get("in_hold_release_ms")
        if hr is not None and (not isinstance(hr, int) or hr < 0 or hr > 10000):
            raise ValueError("in_hold_release_ms must be int 0..10000 or null")
        # Optional minimum edge count for the burst to be considered a
        # real press. Filters out single-edge crosstalk / sync glitches
        # on fibre-link inputs. Default 1 = legacy behavior.
        me = d.get("in_burst_min_edges")
        if me is not None and (not isinstance(me, int) or me < 1 or me > 100):
            raise ValueError("in_burst_min_edges must be int 1..100 or null")


def get_atem_state():
    if not ATEM_STATE_FILE.exists():
        return {"connected": False, "error": "atem watcher not running"}
    try:
        return json.loads(ATEM_STATE_FILE.read_text())
    except Exception:
        return {"connected": False, "error": "state parse error"}


# ---------------------------------------------------------------------------
# Tally outputs — eigene GPIO-Leitungen, Treiberart je Pin aus der Polaritaet.
#
# BEFUND 2026-09-28: Dieser Kommentar versprach bis dahin „open-drain", der
# Code darunter forderte PUSH_PULL an — jede Lampe, gleich welcher Polaritaet.
# Ein 5-V-Relaismodul (Optokoppler-LED zwischen VCC und IN) sah damit im
# Ruhezustand 3,3 V gegen 5 V: Reststrom durch die LED, Restglimmen des
# Relais, und ueber dieselbe LED floss Strom in einen Pin, der nur 3,3 V
# vertraegt. Die „Read-back-Mismatches" auf BCM 20/22 samt pinctrl-Hammer
# unten passen zu genau diesem Bild: ein Pin, den etwas von aussen haelt.
#
# Die Regel steht jetzt in `tally_ausgang_treiber()`, einer Zeile:
#   active-low  (Relaismodul, Optokoppler nach GND)  -> OPEN_DRAIN
#       Ruhe = hochohmig wie ein offener Kontakt, aktiv = nach GND gezogen.
#       Der Pin liefert nie Strom nach aussen, nur der Optokoppler zieht.
#   active-high (LED + Vorwiderstand, ULN2803-Eingang) -> PUSH_PULL
#       Hier MUSS der Pin Strom liefern, open-drain koennte es nicht.
# Companion (oder ein anderes System) schaltet ueber
# POST /tally-out/<bcm>/on|off|pulse und fasst den Pin nie selbst an.
# Die Verkabelung dazu: docs/hardware/README.md.
# ---------------------------------------------------------------------------
GPIO_CHIP = "/dev/gpiochip0"
TALLY_OUT_CONSUMER = "pi-tally-out"


class TallyOutputs:
    def __init__(self):
        self._lock = threading.Lock()
        self._req = None       # single multi-line gpiod.LineRequest
        self._bcms = []        # active line offsets, in claim order
        self._values = {}      # bcm -> bool (True = active/LOW/bridged)
        self._pulse_timers = {}  # bcm -> threading.Timer
        self._latched = set()  # bcms currently held manually (auto-driver paused)
        self._error = None
        self._value_off = None
        self._value_on = None
        self._treiber = {}     # bcm -> "open-drain" | "push-pull"

    def configure(self, bcms, active_high=None):
        """Claim the given BCM pins as tally outputs (idempotent).

        EINE libgpiod-Anforderung fuer alle Leitungen, aber je Leitung ihre
        eigene Treiberart — `active_high` ist {bcm: bool} aus `out_active_high`
        der Geraete, die Regel dazu ist `tally_ausgang_treiber()`:

          active-low  -> OPEN_DRAIN: AUS = hochohmig (wie offener Kontakt),
                                     AN  = nach GND gezogen, Optokoppler zieht
          active-high -> PUSH_PULL:  AUS = 0 V, AN = +3,3 V liefert Strom

        Ohne `active_high` (alte Aufrufer) gilt open-drain — der sichere
        Fall, der nie Strom in ein fremdes Modul drueckt.
        """
        try:
            import gpiod
            from gpiod.line import Bias, Direction, Drive, Value
        except Exception as e:
            with self._lock:
                self._error = f"gpiod not available: {e}"
                self._release_locked()
            return

        bcms = sorted({int(b) for b in bcms if isinstance(b, int) and 0 <= b <= 27})
        treiber = treiber_je_pin(bcms, active_high)
        with self._lock:
            if bcms == self._bcms and treiber == self._treiber and self._req is not None:
                return  # no change
            for t in self._pulse_timers.values():
                try: t.cancel()
                except Exception: pass
            self._pulse_timers.clear()
            # Drop stale latched-markers when the pin map changes — they refer
            # to pins that may no longer be claimed.
            self._latched.clear()
            self._release_locked()
            if not bcms:
                self._error = None
                return

            # Ruhe ist in beiden Treiberarten `Value.ACTIVE` (= logisch HIGH):
            # bei open-drain heisst das „nicht ziehen", bei push-pull „+3,3 V".
            # Was die Lampe daraus macht, entscheidet `tally_pin_treibt_tief`.
            drive_of = {"open-drain": Drive.OPEN_DRAIN, "push-pull": Drive.PUSH_PULL}
            config = {
                b: gpiod.LineSettings(
                    direction=Direction.OUTPUT,
                    drive=drive_of[treiber[b]],
                    bias=Bias.DISABLED,
                    output_value=Value.ACTIVE,
                )
                for b in bcms
            }
            self._value_off = Value.ACTIVE
            self._value_on  = Value.INACTIVE

            try:
                # ONE request with all lines — standard libgpiod 2.x pattern.
                self._req = gpiod.request_lines(
                    GPIO_CHIP, consumer=TALLY_OUT_CONSUMER, config=config,
                )
                self._bcms = list(bcms)
                self._treiber = dict(treiber)
                self._values = {b: False for b in bcms}
                self._error = None
                print(f"[tally-out] claimed GPIOs (single request, idle=HIGH): "
                      + ", ".join(f"{b}={treiber[b]}" for b in self._bcms),
                      flush=True)
            except Exception as e:
                self._error = f"claim failed: {e}"
                self._req = None
                self._bcms = []
                self._treiber = {}
                self._values = {}
                print(f"[tally-out] {self._error}", flush=True)

    def _release_locked(self):
        if self._req is not None:
            try: self._req.release()
            except Exception: pass
        self._req = None
        self._bcms = []
        self._treiber = {}
        self._values = {}

    def _write(self, bcm, on, source="auto"):
        # Update internal state, then push ALL claimed lines one-by-one
        # using per-offset set_value(). set_values(dict) was silently
        # dropping updates for some offsets on this Pi 5 / libgpiod 2.2.0
        # (BCM 20 reproducibly stuck at HIGH after a successful API call).
        # set_values(list) is not supported by the binding ("list indices
        # must be integers or slices, not Value"). Per-line set_value()
        # mostly works, but on some BCM pins (20, 22 observed on this Pi 5)
        # the kernel still reports the old level after a "successful" call.
        # Verify via read-back and fall back to pinctrl(8) if the kernel
        # didn't follow our write.
        prev = self._values.get(bcm)
        self._values[bcm] = bool(on)
        for b in self._bcms:
            v = self._value_on if self._values[b] else self._value_off
            self._req.set_value(b, v)
            # Read back: if the kernel-reported value disagrees with what
            # we just wrote, this line is the buggy-set_value() case.
            actual = None
            try:
                actual = self._req.get_value(b)
            except Exception:
                pass
            if actual is not None and actual != v:
                try:
                    log_event("pin_writeback_mismatch", bcm=b,
                              wanted=str(v), actual=str(actual), source=source,
                              treiber=self._treiber.get(b))
                except Exception:
                    pass
                if self._treiber.get(b) == "open-drain":
                    # Open-drain und „HIGH" gewollt heisst: der Pin zieht NICHT.
                    # Liest der Kernel trotzdem LOW, haelt etwas von aussen die
                    # Leitung unten — ein Kurzschluss nach GND, ein zweiter
                    # Treiber, ein Optokoppler-Eingang mit zu wenig Spannung.
                    # Das ist Elektrik, kein Softwarefehler, und `pinctrl dh`
                    # wuerde die Leitung heimlich auf push-pull umstellen und
                    # gegen die Ursache treiben. Also: sagen, nicht draufhauen.
                    try:
                        log_event("pin_extern_gehalten", bcm=b,
                                  wanted=str(v), actual=str(actual), source=source,
                                  hinweis="open-drain: externe Last haelt den Pegel; "
                                          "Verkabelung pruefen (docs/hardware)")
                    except Exception:
                        pass
                    continue
                # Sledgehammer fallback — bypass libgpiod entirely.
                # `pinctrl op <bcm> dh|dl` works even when set_value silently
                # no-ops, as confirmed by user testing.
                try:
                    self._pinctrl_set(b, v == self._value_off)
                    log_event("pin_pinctrl_fallback", bcm=b,
                              value=("HIGH" if v == self._value_off else "LOW"),
                              source=source)
                except Exception as e:
                    log_event("pin_pinctrl_fallback_failed", bcm=b, error=str(e))
        # Log only real transitions so the event log stays useful.
        if prev is not None and prev != bool(on):
            try:
                log_event("pin", bcm=bcm, value=bool(on), source=source)
            except Exception:
                pass

    @staticmethod
    def _pinctrl_set(bcm, high):
        """Fallback path: use `pinctrl set <bcm> dh|dl` to force the level.
        Required on this Pi 5 (libgpiod 2.2.0 set_value occasionally
        no-ops, or external load briefly fights the push-pull driver).
        `pinctrl` ships with raspi-utils on Raspberry Pi OS by default.
        Note: the subcommand is `set`, not `op` — `op` is the *value*
        the get-form prints to mean "output function"."""
        cmd = ["pinctrl", "set", str(int(bcm)), "dh" if high else "dl"]
        subprocess.run(cmd, check=True, timeout=2.0,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def set(self, bcm, on, respect_pulse=False, source=None):
        """on=True drives pin LOW (relay-module IN low → relay engaged).
        on=False drives pin HIGH (idle, relay disengaged).

        respect_pulse=True is used by the auto-driver — it skips pins
        with an active pulse timer or a manual latch.
        source: "auto" | "manual" | "latch" | "release-auto" — purely
        informational, propagated into the event log.
        """
        try:
            import gpiod  # noqa: F401
        except Exception as e:
            return False, f"gpiod not available: {e}"
        eff_source = source or ("auto" if respect_pulse else "manual")
        with self._lock:
            if self._req is None or bcm not in self._values:
                return False, f"GPIO{bcm} not configured as tally output"
            if respect_pulse and bcm in self._pulse_timers:
                return True, "skipped (pulse active)"
            if respect_pulse and bcm in self._latched:
                return True, "skipped (latch active)"
            if self._values.get(bcm) == bool(on) and not respect_pulse:
                t = self._pulse_timers.pop(bcm, None)
                if t:
                    try: t.cancel()
                    except Exception: pass
                return True, "ok"
            try:
                self._write(bcm, on, source=eff_source)
                if not respect_pulse:
                    t = self._pulse_timers.pop(bcm, None)
                    if t:
                        try: t.cancel()
                        except Exception: pass
                return True, "ok"
            except Exception as e:
                # surface the error so the auto-driver loop can be debugged
                print(f"[tally-out] set({bcm}, {on}) failed: {e}", flush=True)
                return False, f"set failed: {e}"

    def pulse(self, bcm, ms):
        ok, msg = self.set(bcm, True)
        if not ok:
            return ok, msg
        ms = max(1, min(60_000, int(ms)))

        def _release():
            with self._lock:
                self._pulse_timers.pop(bcm, None)
            self.set(bcm, False)

        timer = threading.Timer(ms / 1000.0, _release)
        timer.daemon = True
        with self._lock:
            old = self._pulse_timers.get(bcm)
            if old:
                try: old.cancel()
                except Exception: pass
            self._pulse_timers[bcm] = timer
        timer.start()
        return True, f"pulse {ms}ms"

    def latch(self, bcm, on):
        """Drive pin to `on` (True=LOW, False=HIGH) and pause the auto-driver
        for this pin until release() is called. Used by the UI test buttons
        as a hold/toggle."""
        # We need the latched-marker added atomically with the pin write,
        # otherwise the auto-driver (running every 250 ms) can squeeze in
        # between the set() return and the _latched.add() call and overwrite
        # the value we just wrote. Once that race happens, future auto-driver
        # ticks DO skip the pin because by then it's in _latched, so the bad
        # value sticks until the user toggles again.
        try:
            import gpiod  # noqa: F401
        except Exception as e:
            return False, f"gpiod not available: {e}"
        with self._lock:
            if self._req is None or bcm not in self._values:
                return False, f"GPIO{bcm} not configured as tally output"
            try:
                self._write(bcm, on, source="latch")
            except Exception as e:
                print(f"[tally-out] latch({bcm}, {on}) failed: {e}", flush=True)
                return False, f"latch failed: {e}"
            # Cancel any in-flight pulse and mark latched, all under the same lock.
            t = self._pulse_timers.pop(bcm, None)
            if t:
                try: t.cancel()
                except Exception: pass
            self._latched.add(bcm)
        try:
            log_event("latch", bcm=bcm, value=bool(on), action="latch")
        except Exception:
            pass
        return True, "latched"

    def release(self, bcm):
        """Remove the manual latch — the auto-driver will reclaim the pin
        on its next tick."""
        with self._lock:
            was = bcm in self._latched
            self._latched.discard(bcm)
        if was:
            try:
                log_event("latch", bcm=bcm, action="release")
            except Exception:
                pass
        return True, "released"

    def state(self):
        with self._lock:
            return {
                "configured": list(self._bcms),
                "values": {str(b): self._values.get(b, False) for b in self._bcms},
                "latched": sorted(self._latched),
                "treiber": {str(b): self._treiber.get(b) for b in self._bcms},
                "error": self._error,
            }


class NumatoTallyOutputs:
    """Tally-Ausgaenge ueber ein Numato-USB-Board — dieselbe Schnittstelle wie
    `TallyOutputs`, aber der Draht ist ein anderer.

    Wo `TallyOutputs` selbst eine libgpiod-Leitung haelt, HAT dieser Backend
    kein Board: der `numato_watcher` besitzt es (ein serieller Anschluss
    gehoert einem Prozess). Hier werden die Lampen-Anliegen nur ueber den
    Numato-Befehlskanal dorthin geschickt — genau wie ATEM-Befehle zum
    ATEM-Watcher gehen.

    Konventionen wie beim Pi-Backend, damit Auto-Treiber und Diagnose
    unveraendert bleiben:
      * `set(bcm, on)` mit on=True heisst „Pin auf LOW ziehen" (Relais an bei
        active-low). Am Numato ist LOW = `gpio clear`, HIGH = `gpio set` —
        das Anliegen wird beim Senden entsprechend gedreht.
      * `_values[bcm]` speichert dasselbe wie beim Pi (True = LOW getrieben),
        `_bcms`/`_latched`/`_error` heissen gleich (die Diagnose liest sie).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._bcms = []
        self._values = {}        # bcm -> bool (True = LOW getrieben)
        self._sent = {}          # bcm -> zuletzt WIRKLICH gesendeter LOW-Wunsch
        self._pulse_timers = {}
        self._latched = set()
        self._error = None
        self._session = None     # Sitzung des Watchers; wechselt bei Neustart

    def configure(self, bcms, active_high=None):
        # `active_high` wird angenommen, aber nicht gebraucht: ein Numato-Kanal
        # ist immer 3,3-V-Push-Pull, eine Treiberart gibt es dort nicht zu
        # waehlen. Die Grenzen der Kanalgruppen (2 mA!) meldet numato_watcher.
        chans = sorted({int(b) for b in bcms if isinstance(b, int) and 0 <= b <= 31})
        with self._lock:
            for t in self._pulse_timers.values():
                try: t.cancel()
                except Exception: pass
            self._pulse_timers.clear()
            self._latched.clear()
            self._bcms = list(chans)
            self._values = {b: False for b in chans}
            self._sent = {}
            self._error = None

    def _aktuelle_session(self):
        d = get_numato_state()
        return d.get("session") if isinstance(d, dict) else None

    def _sende(self, bcm, low_gewuenscht):
        """An den Watcher schicken — LOW-Wunsch in `gpio set/clear` uebersetzt.

        Am Numato ist `on=True` = `gpio set` = HIGH. „Pin auf LOW" ist also
        `on=False`. Nur bei echter Aenderung (oder nach Watcher-Neustart)
        wird gesendet, damit der 250-ms-Auto-Treiber nicht bei jedem Takt
        einen Socket aufmacht.
        """
        sess = self._aktuelle_session()
        if sess != self._session:
            # Watcher neu gestartet -> unser „schon gesendet" gilt nicht mehr.
            self._session = sess
            self._sent = {}
        if self._sent.get(bcm) == bool(low_gewuenscht):
            return True, "unveraendert"
        try:
            antwort = cmd_channel.NUMATO.sende(
                {"cmd": "set", "channel": int(bcm), "on": (not low_gewuenscht)},
                timeout=1.0)
            self._sent[bcm] = bool(low_gewuenscht)
            self._error = None
            return True, antwort.get("message", "ok") if isinstance(antwort, dict) else "ok"
        except Exception as e:
            # Nicht als gesendet merken -> der naechste Takt versucht es erneut.
            self._error = f"numato: {e}"
            return False, str(e)

    def set(self, bcm, on, respect_pulse=False, source=None):
        with self._lock:
            if bcm not in self._values:
                return False, f"Kanal {bcm} nicht als Tally-Ausgang konfiguriert"
            if respect_pulse and bcm in self._pulse_timers:
                return True, "skipped (pulse active)"
            if respect_pulse and bcm in self._latched:
                return True, "skipped (latch active)"
            self._values[bcm] = bool(on)
            ok, msg = self._sende(bcm, on)
            if not respect_pulse:
                t = self._pulse_timers.pop(bcm, None)
                if t:
                    try: t.cancel()
                    except Exception: pass
            return ok, msg

    def pulse(self, bcm, ms):
        ok, msg = self.set(bcm, True)
        if not ok:
            return ok, msg
        ms = max(1, min(60_000, int(ms)))

        def _release():
            with self._lock:
                self._pulse_timers.pop(bcm, None)
            self.set(bcm, False)

        timer = threading.Timer(ms / 1000.0, _release)
        timer.daemon = True
        with self._lock:
            old = self._pulse_timers.get(bcm)
            if old:
                try: old.cancel()
                except Exception: pass
            self._pulse_timers[bcm] = timer
        timer.start()
        return True, f"pulse {ms}ms"

    def latch(self, bcm, on):
        with self._lock:
            if bcm not in self._values:
                return False, f"Kanal {bcm} nicht als Tally-Ausgang konfiguriert"
            self._values[bcm] = bool(on)
            ok, msg = self._sende(bcm, on)
            t = self._pulse_timers.pop(bcm, None)
            if t:
                try: t.cancel()
                except Exception: pass
            self._latched.add(bcm)
        try:
            log_event("latch", bcm=bcm, value=bool(on), action="latch")
        except Exception:
            pass
        return ok, ("latched" if ok else msg)

    def release(self, bcm):
        with self._lock:
            was = bcm in self._latched
            self._latched.discard(bcm)
        if was:
            try:
                log_event("latch", bcm=bcm, action="release")
            except Exception:
                pass
        return True, "released"

    def state(self):
        with self._lock:
            return {
                "configured": list(self._bcms),
                "values": {str(b): self._values.get(b, False) for b in self._bcms},
                "latched": sorted(self._latched),
                "error": self._error,
                "backend": "numato",
            }


def _libgpiod_verfuegbar():
    try:
        import gpiod  # noqa: F401
        return True
    except Exception:
        return False


def make_tally_outputs():
    """Den Ausgangs-Backend waehlen: Pi-Stecker (libgpiod) oder Numato-USB.

    `TALLY_GPIO_BACKEND=pi|numato` erzwingt einen; ohne die Variable (oder
    `auto`) faellt die Wahl auf libgpiod, wenn es da ist (der Pi), sonst auf
    Numato (Mac/Windows haben keinen Header, aber einen USB-Anschluss).
    """
    wahl = os.environ.get("TALLY_GPIO_BACKEND", "auto").strip().lower()
    if wahl == "pi":
        return TallyOutputs()
    if wahl == "numato":
        return NumatoTallyOutputs()
    return TallyOutputs() if _libgpiod_verfuegbar() else NumatoTallyOutputs()


TALLY_OUTPUTS = make_tally_outputs()


def reconfigure_tally_outputs():
    cfg = load_tally_config()
    devs = [d for d in (cfg.get("devices") or [])
            if isinstance(d, dict) and isinstance(d.get("out_gpio"), int)]
    bcms = [d["out_gpio"] for d in devs]
    active_high = {d["out_gpio"]: bool(d.get("out_active_high", False)) for d in devs}
    TALLY_OUTPUTS.configure(bcms, active_high)


# ---------------------------------------------------------------------------
# Die EINE Uebersetzung zwischen „die Lampe brennt" und „der Pin liegt tief".
#
# BEFUND (Defektformen-Sweep, Form `zwei-rechnungen`, gemessen 2026-09-07).
# Dieselbe Uebersetzung stand an VIER Stellen, drei davon voneinander
# unabhaengig:
#
#   1. Der Auto-Treiber:      `TALLY_OUTPUTS.set(bcm, on_air != active_high)`
#   2. Die Diagnose (Soll):   `sw_on = sw_low if not active_high else (not sw_low)`
#   3. Die Diagnose (Ist):    `kernel_on = (pin_level == 0) if not active_high else …`
#   4. Der Browser, ZWEIMAL:  `action = isHigh ? 'latch-off' : 'latch-on'`
#      (`setup-guide.html`, einmal auf der Geraetekarte, einmal in der
#      Diagnose-Tabelle — Zeichen fuer Zeichen dieselbe Zeile, zweimal
#      abgeschrieben).
#
# Was daran nicht nur unschoen war:
#
#   * Die beiden Browser-Stellen lasen ihre Polaritaet aus VERSCHIEDENEN
#     Quellen. Die Geraetekarte nahm `devices[i]` — den ungespeicherten Stand
#     des Formulars; die Diagnose-Tabelle nahm `devs[i]` aus `/tally-diagnostics`
#     — den gespeicherten. Wer die Polaritaet umstellte und nicht speicherte,
#     hatte zwei Knoepfe fuer denselben Pin, die einander entgegengesetzte
#     Kommandos schickten.
#   * Der Browser schickte einen PEGEL, kein Anliegen. Fuer eine active-high
#     Lampe hiess „einschalten" `latch-off`, und genau so steht es seither im
#     Ereignis-Log (`log_event("tally-out", action=action)`): fuer jede
#     active-high Lampe protokolliert das Log das Gegenteil dessen, was
#     passiert ist. Ein Log, das man umdenken muss, ist beim Fehlersuchen
#     schlimmer als keins.
#
# Deshalb: der Browser schickt `lamp-on`/`lamp-off` (das Anliegen), der Kern
# schlaegt die Polaritaet in der gespeicherten Konfiguration nach und rechnet
# sie hier um — an dieser einen Stelle.
# ---------------------------------------------------------------------------
def tally_lampe_soll_leuchten(trigger, state):
    """Brennt die Hardware-Lampe in diesem Tally-Zustand?

    `trigger` ist `out_trigger`: "pgm" (nur Live), "pgm_pvw" (Live + Preview)
    oder "manual" (gar nicht automatisch — das entscheidet der Aufrufer, nicht
    diese Funktion).
    """
    if trigger == "pgm_pvw":
        return state in ("pgm", "pvw")
    return state == "pgm"


def tally_ausgang_treiber(active_high):
    """Treiberart eines Tally-Ausgangs aus seiner Polaritaet — die EINE Regel.

    active-low  (Relaismodul mit Optokoppler nach GND, Kontakt-Eingang einer
                 CCU ueber Optokoppler): "open-drain". Der Pin liefert nie
                 Strom nach aussen; AUS ist hochohmig wie ein offener Kontakt.
    active-high (LED mit Vorwiderstand, Eingang eines ULN2803, PhotoMOS-LED):
                 "push-pull". Hier muss der Pin die +3,3 V liefern.

    Ein Pi-5-Pin treibt ab Werk 4 mA (RP1, DRIVE=0x1), ein Pi 4 8 mA. Was
    mehr braucht, bekommt eine Treiberstufe — siehe docs/hardware/README.md.
    """
    return "push-pull" if bool(active_high) else "open-drain"


def treiber_je_pin(bcms, active_high=None):
    """{bcm: Treiberart} fuer eine Liste von Pins; `active_high` ist
    {bcm: bool} oder None (dann open-drain fuer alle — der Fall, der nie
    Strom in ein fremdes Modul drueckt)."""
    active_high = active_high or {}
    return {int(b): tally_ausgang_treiber(active_high.get(int(b), False))
            for b in bcms}


def tally_pin_treibt_tief(active_high, leuchtet):
    """Muss der Pin auf LOW gezogen werden, damit die Lampe `leuchtet`?

    Das ist genau das Argument, das `TallyOutputs.set(bcm, on)` erwartet:
    True = Pin auf LOW ziehen. Bei einer Relaisplatine (active-low, der
    Normalfall) heisst LOW = Lampe an; bei einer direkt angeschlossenen LED
    (active-high) genau umgekehrt.
    """
    return bool(leuchtet) != bool(active_high)


def tally_out_polaritaet(cfg, bcm):
    """`out_active_high` des Geraets, dem dieser Ausgang gehoert.

    Unbekannter Pin -> False (active-low), die sichere Vorgabe: sie ist auch
    die Vorgabe im Formular und im Schema.
    """
    for d in (cfg.get("devices") or []):
        if d.get("out_gpio") == bcm:
            return bool(d.get("out_active_high", False))
    return False


def build_tally_diagnostics():
    """Aggregate everything you'd otherwise need 5 SSH calls for, into one
    JSON the UI polls. Per-device: ATEM state, software-wanted value,
    actual kernel pin level, polarity. Plus ATEM connection / PGM / PVW."""
    cfg = load_tally_config()
    atem = get_atem_state()
    pins = parse_gpio_state()
    sw_values = dict(TALLY_OUTPUTS._values)  # type: ignore[attr-defined]
    latched   = set(TALLY_OUTPUTS._latched)  # type: ignore[attr-defined]

    devices_out = []
    for d in cfg.get("devices") or []:
        bcm = d.get("out_gpio")
        active_high = bool(d.get("out_active_high", False))
        state = tally_state_for_device(cfg, d.get("id"), atem_state=atem)

        # What the software thinks the pin's "logical" state is right now.
        # _values: True = pin driven LOW. For active-low this means "on",
        # for active-high it means "off".
        sw_low = sw_values.get(bcm) if isinstance(bcm, int) else None
        sw_on  = None
        if sw_low is not None:
            sw_on = (sw_low == tally_pin_treibt_tief(active_high, True))

        # Actual kernel pin level (independent of software).
        pin_info = pins.get(str(bcm), {}) if isinstance(bcm, int) else {}
        pin_level = pin_info.get("value")  # 0=lo, 1=hi
        kernel_on = None
        if pin_level is not None:
            # active-low: pin LOW (0) means on
            # active-high: pin HIGH (1) means on
            kernel_on = ((pin_level == 0) == tally_pin_treibt_tief(active_high, True))

        consistent = (sw_on == kernel_on) if (sw_on is not None and kernel_on is not None) else None

        devices_out.append({
            "id": d.get("id"),
            "name": d.get("name"),
            "atem_input": d.get("input"),
            "atem_me": d.get("me", 1),
            "state": state,             # pgm | pvw | safe | offline | unknown
            "out_gpio": bcm,
            "out_trigger": d.get("out_trigger", "pgm"),
            "out_active_high": active_high,
            "treiber": tally_ausgang_treiber(active_high),  # open-drain | push-pull
            "sw_on": sw_on,             # what code thinks (True=lamp should be on)
            "pin_level": pin_level,     # 0=lo, 1=hi, None=not claimed
            "kernel_on": kernel_on,     # True if pin's physical level matches "on" for this polarity
            "consistent": consistent,   # True if sw and kernel agree
            "latched": (bcm in latched) if isinstance(bcm, int) else False,
        })

    return {
        "atem": {
            "connected": atem.get("connected", False),
            "pgm": atem.get("pgm"),
            "pvw": atem.get("pvw"),
            "aux": atem.get("aux"),
            "error": atem.get("error"),
        },
        "devices": devices_out,
        "claimed_bcms": list(TALLY_OUTPUTS._bcms),  # type: ignore[attr-defined]
        "tally_out_error": TALLY_OUTPUTS._error,    # type: ignore[attr-defined]
    }


# ---------------------------------------------------------------------------
# pi-gpio-watcher service control (used by Tally tab to free GPIO pins
# so Companion's RPi_GPIO module can drive them as tally outputs).
# ---------------------------------------------------------------------------
WATCHER_UNIT = "pi-gpio-watcher.service"


def systemd_vorhanden():
    """Gibt es hier ueberhaupt einen Dienstverwalter, den man fragen kann?

    Auf dem Pi ja. Auf einem Mac und unter Windows nein — und dann ist die
    Frage „laeuft die Unit?" nicht falsch beantwortet, sondern gar nicht
    gestellt. Vorher stand in der Oberflaeche `error: [Errno 2] ... 'systemctl'`
    an der Stelle, wo „aktiv" oder „inaktiv" steht; das liest sich wie ein
    kaputter Dienst und ist doch nur ein anderes Betriebssystem.
    """
    return sys.platform.startswith("linux") and shutil.which("systemctl") is not None


def watcher_status():
    if not systemd_vorhanden():
        return {
            "active": False, "enabled": False,
            "active_state": "kein systemd", "enabled_state": "kein systemd",
            "unsupported": True,
            "reason": f"{sys.platform} hat kein systemd — der GPIO-Watcher "
                      f"laeuft hier als gewoehnlicher Prozess (run-local.py "
                      f"startet ihn mit).",
        }

    def _run(args):
        try:
            r = subprocess.run(["systemctl", *args, WATCHER_UNIT],
                               capture_output=True, text=True, timeout=3)
            return (r.stdout or r.stderr).strip()
        except Exception as e:
            return f"error: {e}"
    active = _run(["is-active"])
    enabled = _run(["is-enabled"])
    return {
        "active": active == "active",
        "enabled": enabled == "enabled",
        "active_state": active,
        "enabled_state": enabled,
    }


def watcher_set(action):
    if action == "enable":
        cmd = ["systemctl", "enable", "--now", WATCHER_UNIT]
    elif action == "disable":
        cmd = ["systemctl", "disable", "--now", WATCHER_UNIT]
    else:
        raise ValueError("action must be 'enable' or 'disable'")
    if not systemd_vorhanden():
        raise RuntimeError(
            f"kein systemd auf {sys.platform} — diese Umschaltung gibt es nur "
            f"auf dem Pi. Lokal bestimmt `run-local.py --no-gpio`, ob der "
            f"Watcher laeuft.")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or f"exit {r.returncode}")


def tally_state_for_device(cfg, device_id, atem_state=None):
    """Return 'pgm' | 'pvw' | 'safe' | 'offline' | 'unknown' for a device.

    Considers device.me (which ME bus) and device.aux (list of aux outputs
    that also count as PGM if the device's input is routed there).
    If device_id is a plain integer string (e.g. "5"), treat it as an
    ad-hoc device watching that input on ME 1.
    """
    if atem_state is None:
        atem_state = get_atem_state()
    if not atem_state.get("connected"):
        return "offline"

    device = next((d for d in cfg.get("devices", []) if d.get("id") == device_id), None)
    if device is None and isinstance(device_id, str) and device_id.isdigit():
        # Ad-hoc device: URL path is the input number itself.
        device = {"input": int(device_id), "me": 1, "aux": []}
    if not device:
        return "unknown"

    inp = device.get("input")
    if not isinstance(inp, int):
        return "safe"
    me = device.get("me") or 1
    aux_watch = device.get("aux") or []

    # atem_watcher writes pgm/pvw as {"<me>": input_num} dicts (0-indexed ME),
    # older versions used [{me, input}] lists — support both.
    def _collect(bus):
        out = set()
        if isinstance(bus, dict):
            for k, v in bus.items():
                try:
                    # atem_watcher uses 0-indexed ME; device.me is 1-indexed
                    if int(k) == (me - 1) and isinstance(v, int):
                        out.add(v)
                except Exception:
                    pass
        elif isinstance(bus, list):
            for e in bus:
                if isinstance(e, dict) and e.get("me") == me:
                    out.add(e.get("input"))
        return out

    pgm_inputs = _collect(atem_state.get("pgm"))
    pvw_inputs = _collect(atem_state.get("pvw"))

    # If any watched aux output carries this input, treat as PGM.
    atem_aux = atem_state.get("aux") or {}
    if isinstance(atem_aux, dict):
        for a in aux_watch:
            if atem_aux.get(str(a)) == inp:
                return "pgm"

    if inp in pgm_inputs:
        return "pgm"
    if inp in pvw_inputs:
        return "pvw"
    return "safe"


# ---------------------------------------------------------------------------
# Event log (JSONL)
# ---------------------------------------------------------------------------
def log_event(kind, **fields):
    """Append a single JSON line to the event log. Thread-safe, best-effort.

    kind: short string like 'tally', 'config', 'atem', 'bindings'.
    """
    rec = {"ts": time.time(), "kind": kind}
    rec.update(fields)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    try:
        with EVENT_LOG_LOCK:
            EVENT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            # simple size-based rotation
            try:
                if EVENT_LOG_FILE.exists() and EVENT_LOG_FILE.stat().st_size > EVENT_LOG_MAX:
                    rotated = rotated_log_file()
                    try:
                        if rotated.exists():
                            rotated.unlink()
                    except Exception:
                        pass
                    os.replace(EVENT_LOG_FILE, rotated)
            except Exception:
                pass
            with open(EVENT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def rotated_log_file():
    """Die vorherige Fassung des Ereignis-Logs. Eine Stelle, zwei Nutzer:
    `log_event` dreht dorthin, `read_event_log` liest von dort nach."""
    return EVENT_LOG_FILE.with_suffix(".log.1")


def read_event_log(limit=200):
    """Return most recent <limit> event lines (newest last) as list of dicts.

    BEFUND (Defektformen-Sweep, Form `fixture-erreicht-grenze-nicht`, gemessen
    2026-09-08). Hier stand nur `EVENT_LOG_FILE`. Das ist richtig, solange die
    Datei nicht rotiert — und genau das ist in keinem Test je passiert: die
    Rotationsgrenze liegt bei 1 MB, und kein Lauf hat je so viel geschrieben.

    Im Betrieb passiert es sehr wohl. `pi-guide` laeuft als Dienst durch und
    schreibt bei jedem Tally-Wechsel und jedem ATEM-Buswechsel eine Zeile;
    1 MB sind rund 9000 davon. In dem Moment, in dem die Datei dreht, hat die
    NEUE Datei genau eine Zeile — und das Log-Fenster, in dem gerade jemand
    200 Ereignisse las, zeigt eine. Die anderen 8999 liegen in
    `events.log.1`, und niemand las sie.

    Der Leser folgt deshalb dem Schreiber: reicht die aktuelle Datei nicht,
    wird aus der gedrehten nachgelegt.
    """
    def zeilen(pfad):
        if not pfad.exists():
            return []
        with open(pfad, "r", encoding="utf-8", errors="replace") as f:
            return f.readlines()

    if not EVENT_LOG_FILE.exists() and not rotated_log_file().exists():
        return []
    try:
        n = max(1, int(limit))
        lines = zeilen(EVENT_LOG_FILE)[-n:]
        if len(lines) < n:
            # Aelter zuerst: die gedrehte Datei liegt VOR der aktuellen.
            lines = zeilen(rotated_log_file())[-(n - len(lines)):] + lines
        out = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                out.append({"ts": 0, "kind": "raw", "line": ln})
        return out
    except Exception:
        return []


# BEDARF 86 — die Seite. `__STALE_MS__` und `__HEARTBEAT_MS__` werden beim
# Ausliefern aus `TALLY_STALE_S`/`TALLY_HEARTBEAT_S` eingesetzt, damit Sender
# und Wachhund nicht getrennt voneinander verstellt werden koennen.
# ---------------------------------------------------------------------------
# BEDARF 104 — eine Nachricht an jemanden, der NICHT auf Comms ist.
#
#   > Speakers cannot read a cue sheet and are not on talkback. Messages are
#   > passed by A PERSON WALKING, or by hand signals from the wings.
#
# Belegt an `cpvalente/ontime#371` (2023-04-30): „Speaker are very busy and
# stressed on stage and wish strong visual helpers on the active speech. This
# is one piece of few wishes/requests from our collection what speakers told
# us after a event was happen."
#
# ─── EIN EMPFAENGER, DER NICHT BEDIENEN KANN ───────────────────────────────
#
# Diese Seite ist NICHT die Tally-Seite mit anderem Text. Der Empfaenger steht
# im Licht, redet, und hat keine Hand frei. Daraus folgt alles Weitere:
#
#   * KEINE Bedienelemente. Kein Knopf, kein Menue, kein Ton-Freischalter --
#     der Tally-Seite steht er gut zu Gesicht (der Gast sitzt vor dem Laptop),
#     hier waere er ein Ding, das der Redner versehentlich trifft.
#   * EINE Nachricht. Nicht die letzten drei, keine Liste, keine Historie.
#     Wer im Reden liest, liest genau eine Zeile.
#   * Die Dringlichkeit steht in WORTEN und in der Farbe. Farbe allein traegt
#     die Auskunft nicht -- dieselbe Regel wie auf der Tally-Seite, und aus
#     demselben Grund: ein Teil der Leute unterscheidet Rot und Gruen nicht.
#
# ─── EINE NACHRICHT LAEUFT AB ──────────────────────────────────────────────
#
# Der gefaehrlichste Zustand dieser Seite ist nicht der leere, sondern der
# ALTE: „NOCH 2 MINUTEN", zehn Minuten spaeter unveraendert. Der Redner
# richtet sich danach. Deshalb traegt jede Nachricht ihren Zeitpunkt und eine
# Lebensdauer, und die Seite raeumt sie selbst weg -- ohne dass jemand im
# Regieraum daran denken muss.
#
# Und deshalb liegt der Zustand unter /run und nicht unter /opt: eine
# Nachricht ueberlebt den Neustart NICHT. Ein Cue von gestern Abend, der nach
# dem Booten wieder auf dem Schirm steht, ist genau die Luege, gegen die
# Bedarf 86 die Tally-Seite abgedichtet hat.
#
# ─── WAS HIER NICHT GEBAUT WIRD ────────────────────────────────────────────
#
# Kein Countdown und kein Ablauf. Ontime ist eine Ablauf-Uhr, und die
# „visual helpers on the active speech" aus dem Beleg sind dort an einen
# ZEITPLAN gebunden. Der Pi hat keinen. Das Ablaufblatt der Produktion liegt
# im Planer (`runOfShowSheetForProject`, Bedarf 33); hier einen zweiten
# Zeitplan zu fuehren hiesse, zwei Wahrheiten ueber denselben Abend zu haben,
# und die zweite haette niemand gepflegt. Was hier gebaut wird, ist der Weg
# fuer die Nachricht -- der Teil, den heute ein Mensch zu Fuss erledigt.
#
# KEINE Empfangsbestaetigung. Sie braeuchte eine Handlung des Redners, und
# genau die gibt es nicht. Eine erfundene Bestaetigung („angezeigt" statt
# „gelesen") waere schlimmer als keine: die Regie glaubte, die Nachricht sei
# angekommen.
# ---------------------------------------------------------------------------

CUE_FILE = paths.CUE_FILE

#: Dringlichkeiten. Drei, weil es drei Handzeichen aus der Gasse gibt --
#: „Info", „zum Schluss kommen", „sofort aufhoeren". Mehr Stufen kann niemand
#: im Reden unterscheiden.
CUE_KINDS = ("info", "wrap", "stop")

CUE_KIND_WORD = {
    "info": "",
    "wrap": "ZUM SCHLUSS KOMMEN",
    "stop": "BITTE JETZT BEENDEN",
}

#: Vorgabe-Lebensdauer einer Nachricht (Sekunden). Zwei Minuten: lang genug,
#: dass sie im Redefluss auffaellt, kurz genug, dass sie nicht zur Tapete
#: wird. Der Sender kann sie je Nachricht ueberschreiben.
CUE_DEFAULT_TTL_S = 120
#: Obergrenze. Eine Nachricht, die eine Stunde stehen bleibt, ist keine
#: Nachricht mehr, sondern eine Behauptung ueber die Gegenwart.
CUE_MAX_TTL_S = 900
#: Zeichen. Was laenger ist, liest im Reden niemand.
CUE_MAX_CHARS = 120


def normalise_cue(raw, now):
    """Macht aus einer Eingabe eine Nachricht -- oder gibt None zurueck.

    Streng, und mit Absicht: eine halb gueltige Nachricht auf einem Schirm im
    Licht ist schlimmer als keine. Wer nichts schickt, loescht (siehe
    `/cue/clear`); wer Unsinn schickt, bekommt einen Fehler und keine leere
    Zeile auf der Buehne.
    """
    if not isinstance(raw, dict):
        raise ValueError("expected JSON object")
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text is required")
    text = " ".join(text.split())[:CUE_MAX_CHARS]
    kind = raw.get("kind", "info")
    if kind not in CUE_KINDS:
        raise ValueError("kind must be one of %s" % (", ".join(CUE_KINDS),))
    ttl = raw.get("ttl_s", CUE_DEFAULT_TTL_S)
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
        raise ValueError("ttl_s must be a number")
    ttl = int(ttl)
    if ttl < 1 or ttl > CUE_MAX_TTL_S:
        raise ValueError("ttl_s must be between 1 and %d" % CUE_MAX_TTL_S)
    return {"text": text, "kind": kind, "ttl_s": ttl, "at": float(now)}


def cue_view(cue, now):
    """Was die Seite JETZT zeigen soll.

    Drei Antworten und keine vierte: eine gueltige Nachricht, „nichts
    anliegend", oder -- der Fall, um den es geht -- eine ABGELAUFENE, die
    weggeraeumt wird. Abgelaufen heisst hier wirklich weg: die Seite zeigt
    dann `none`, nicht den alten Text in blass.
    """
    if not isinstance(cue, dict) or not cue.get("text"):
        return {"state": "none", "text": "", "kind": "info", "age_s": 0}
    at = cue.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        # Ohne Zeitpunkt laesst sich nicht sagen, ob sie noch gilt -- und
        # „gilt vermutlich noch" ist genau die Annahme, die hier verboten ist.
        return {"state": "none", "text": "", "kind": "info", "age_s": 0}
    alter = max(0.0, float(now) - float(at))
    ttl = cue.get("ttl_s")
    if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl < 1:
        ttl = CUE_DEFAULT_TTL_S
    if alter >= ttl:
        return {"state": "none", "text": "", "kind": "info", "age_s": int(alter)}
    kind = cue.get("kind")
    if kind not in CUE_KINDS:
        kind = "info"
    return {"state": "cue", "text": str(cue["text"]), "kind": kind, "age_s": int(alter)}


def load_cue():
    try:
        return json.loads(CUE_FILE.read_text())
    except Exception:
        return {}


def save_cue(cue):
    CUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(CUE_FILE.parent), prefix=".cue.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cue, f)
        os.replace(tmp, CUE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


#: Die laufende Stellprobe. Nur im Arbeitsspeicher, siehe `tally_probe.py`.
PROBE = tally_probe.Stellprobe(TALLY_STALE_S)


def probe_view():
    """Stand der Pruefrunde fuer die Regie, je Platz mit dem echten Tally."""
    cfg = load_tally_config()
    view = PROBE.stand()
    atem = get_atem_state()
    for p in view["places"]:
        p["state"] = tally_state_for_device(cfg, str(p["input"]), atem)
    view["choices"] = tally_probe.plaetze_aus(cfg)
    return view


TALLY_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tally __ID__</title>
<style>
  html,body{margin:0;padding:0;height:100%;background:#000;color:#fff;font-family:system-ui,sans-serif;overflow:hidden}
  #bg{position:fixed;inset:0;background:#000;transition:background 80ms linear}
  #label{position:fixed;top:10px;left:10px;font-size:14px;opacity:.6;mix-blend-mode:difference;pointer-events:none}
  #state{position:fixed;bottom:10px;left:10px;font-size:12px;opacity:.5;mix-blend-mode:difference;pointer-events:none}
  #bg.pgm{background:#e11d48}
  #bg.pvw{background:#16a34a}
  #bg.safe{background:#111}
  /* Kein Zustand, dem man trauen darf, sieht aus wie `safe`. Vorher war
     `offline` ein dunkles Blau neben Fast-Schwarz — auf einem Handy im
     Tageslicht nicht unterscheidbar, und damit die gefaehrlichste Anzeige
     ueberhaupt: der Gast entspannt sich, weil die Seite dunkel ist. */
  #bg.offline{background:#b45309}
  #bg.unknown{background:#b45309}
  #bg.stale{background:repeating-linear-gradient(45deg,#b45309 0 28px,#111 28px 56px)}
  /* Der grosse Text sagt es AUCH IN WORTEN. Farbe allein traegt die Auskunft
     nicht: ein Teil der Leute unterscheidet Rot und Gruen nicht, und ein
     gesprungener Bildschirm gar nichts. */
  #big{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;
       font-size:clamp(28px,9vw,80px);font-weight:800;letter-spacing:.04em;
       text-align:center;padding:0 6vw;text-shadow:0 2px 8px rgba(0,0,0,.6);
       pointer-events:none}
  #big.hidden{display:none}
  #sound{position:fixed;bottom:10px;right:10px;font-size:12px;padding:6px 10px;
         border:1px solid rgba(255,255,255,.4);border-radius:6px;background:rgba(0,0,0,.35);
         color:#fff;cursor:pointer}
  #sound.armed{opacity:.35}
  body:fullscreen #label,body:fullscreen #state{display:none}
  /* Die Stellprobe liegt UNTEN und laesst die Farbflaeche darueber frei: das
     echte Tally bleibt zu sehen. */
  #probe{position:fixed;left:0;right:0;bottom:0;background:#F6F5F0;color:#132040;
         padding:12px 16px max(12px,env(safe-area-inset-bottom));cursor:default}
  #probe[hidden]{display:none}
  #probe p{margin:0 0 10px;font-size:clamp(16px,4.6vw,24px);line-height:1.3}
  #probe strong{font-weight:800}
  #probeAntwort{display:flex;gap:10px;flex-wrap:wrap}
  #probeAntwort button{flex:1 1 140px;min-height:52px;font:inherit;font-weight:700;
         font-size:17px;border:2px solid #132040;border-radius:10px;background:none;
         color:#132040;cursor:pointer}
  #probeAntwort #probeOk{background:#132040;color:#F6F5F0}
</style></head><body>
<div id="bg" class="unknown"></div>
<div id="big">VERBINDE ...</div>
<div id="label">__NAME__</div>
<div id="state">verbinde ...</div>
<button id="sound" type="button">Ton aktivieren</button>
<div id="probe" role="status" hidden>
  <p><strong>TEST</strong> · Code <strong id="probeCode"></strong><br><span id="probeText"></span></p>
  <div id="probeAntwort">
    <button id="probeOk" type="button">Ja, stimmt</button>
    <button id="probeFalsch" type="button">Falsche Kamera</button>
  </div>
</div>
<script>
(function(){
  var STALE_MS=__STALE_MS__, HEARTBEAT_MS=__HEARTBEAT_MS__;
  var bg=document.getElementById('bg');
  var st=document.getElementById('state');
  var big=document.getElementById('big');
  var soundBtn=document.getElementById('sound');
  var lastSeen=0, current='unknown', audio=null;

  // Was gross auf dem Bildschirm steht. `safe` und `pgm` brauchen es nicht in
  // Worten -- die Farbe fuellt das ganze Bild und ist eindeutig. Alles andere
  // ist ein Zustand, den der Gast NICHT erraten koennen soll.
  var WORT={pgm:'', pvw:'', safe:'',
            offline:'MISCHER NICHT ERREICHBAR',
            unknown:'KEINE AUSKUNFT',
            stale:'KEINE VERBINDUNG'};

  function set(state){
    if(!WORT.hasOwnProperty(state)) state='unknown';
    var vorher=current;
    current=state;
    bg.className=state;
    st.textContent=state.toUpperCase();
    if(WORT[state]){ big.textContent=WORT[state]; big.classList.remove('hidden'); }
    else { big.classList.add('hidden'); }
    probeZeigen();
    // Der Ton kommt beim EINTRITT in PGM, nicht bei jedem Herzschlag.
    if(state==='pgm' && vorher!=='pgm') alarm();
  }

  // vdo.ninja#654 verlangt den hoerbaren Alarm ausdruecklich. Browser lassen
  // Ton erst nach einer Geste zu -- deshalb der Knopf, und deshalb sagt die
  // Seite auch, ob der Ton wirklich scharf ist. Ein stiller Alarm, den man
  // fuer scharf haelt, ist schlimmer als gar keiner.
  function armSound(){
    try{
      var Ctx=window.AudioContext||window.webkitAudioContext;
      if(!Ctx) return;
      audio=new Ctx();
      if(audio.resume) audio.resume();
      soundBtn.textContent='Ton ist an';
      soundBtn.classList.add('armed');
    }catch(e){ soundBtn.textContent='Ton nicht moeglich'; }
  }
  function alarm(){
    if(navigator.vibrate) try{ navigator.vibrate([120,60,120]); }catch(e){}
    if(!audio) return;
    try{
      var o=audio.createOscillator(), g=audio.createGain();
      o.type='square'; o.frequency.value=880;
      g.gain.value=0.12;
      o.connect(g); g.connect(audio.destination);
      o.start(); o.stop(audio.currentTime+0.25);
    }catch(e){}
  }
  soundBtn.addEventListener('click',function(e){ e.stopPropagation(); armSound(); });

  // DIE STELLPROBE. Die Kennung der Seite ist gewuerfelt und gilt bis zum
  // Neuladen; sie trennt zwei Telefone am selben Platz und sagt sonst nichts.
  var probe=null, probeFertig='', probeTakt=null;
  var seite=''; while(seite.length<16) seite+=Math.random().toString(36).slice(2,10);
  var probeBox=document.getElementById('probe');
  function probeZeigen(){
    // Auf Sendung und ohne Verbindung hat die Anfrage nichts auf dem Schirm
    // verloren. Gemeldet wird weiter: die Seite ist ja noch da.
    probeBox.hidden=!probe||probeFertig===probe.round||current==='pgm'||current==='stale';
  }
  function probeSetzen(p){
    var neu=p&&(!probe||probe.round!==p.round);
    probe=p||null;
    if(neu){
      document.getElementById('probeCode').textContent=p.code;
      document.getElementById('probeText').textContent=
        'Steht dieses Gerät an '+p.name+' (Eingang '+p.input+')?';
      probeMelden();
    }
    if(probe&&!probeTakt) probeTakt=setInterval(probeMelden,HEARTBEAT_MS);
    if(!probe&&probeTakt){ clearInterval(probeTakt); probeTakt=null; }
    probeZeigen();
  }
  function probeMelden(antwort){
    if(!probe||document.hidden) return;
    var runde=probe.round, daten={id:'__ID__',round:runde,page:seite};
    if(antwort) daten.answer=antwort;
    fetch('/probe/answer',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(daten)}).then(function(r){
        // Erst wenn die Regie die Antwort hat, verschwindet die Frage.
        if(antwort&&r.ok){ probeFertig=runde; probeZeigen(); }
      }).catch(function(){});
  }
  probeBox.addEventListener('click',function(e){ e.stopPropagation(); });
  document.getElementById('probeOk').addEventListener('click',function(){ probeMelden('ok'); });
  document.getElementById('probeFalsch').addEventListener('click',function(){ probeMelden('wrong'); });
  document.addEventListener('visibilitychange',function(){ probeMelden(); });

  function sah(d){ lastSeen=Date.now(); set(d.state||'unknown'); probeSetzen(d.probe); }

  // DER WACHHUND. Ohne ihn kann die Seite eine tote Leitung nicht von einem
  // ruhigen Mischer unterscheiden -- und eine halboffene Verbindung durch ein
  // NAT feuert weder `onmessage` noch `onerror`.
  setInterval(function(){
    if(lastSeen && Date.now()-lastSeen>STALE_MS && current!=='stale') set('stale');
  }, 1000);

  function connect(){
    try { var ev=new EventSource('/tally/stream?id=__ID__'); } catch(e){ return fallback(); }
    ev.onmessage=function(e){
      try{ sah(JSON.parse(e.data)); }catch(_){}
    };
    ev.onerror=function(){ set('stale'); ev.close(); setTimeout(connect,2000); };
  }
  function fallback(){
    set('stale');
    setTimeout(function poll(){
      fetch('/tally/state?id=__ID__',{cache:'no-store'}).then(r=>r.json()).then(d=>{
        sah(d); setTimeout(poll,HEARTBEAT_MS/4);
      }).catch(()=>{ set('stale'); setTimeout(poll,2000); });
    },100);
  }
  connect();
  document.addEventListener('click',function(){
    if(!document.fullscreenElement) document.documentElement.requestFullscreen&&document.documentElement.requestFullscreen();
    else document.exitFullscreen&&document.exitFullscreen();
  });
})();
</script></body></html>"""


CUE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cue</title>
<style>
  html,body{margin:0;padding:0;height:100%;background:#000;color:#fff;
            font-family:system-ui,sans-serif;overflow:hidden}
  /* KEIN Bedienelement auf dieser Seite. Der Empfaenger steht im Licht und
     redet; alles Anfassbare ist ein Ding, das er versehentlich trifft. */
  #bg{position:fixed;inset:0;background:#000;transition:background 120ms linear}
  #bg.info{background:#1d4ed8}
  #bg.wrap{background:#b45309}
  #bg.stop{background:#b91c1c}
  #bg.none{background:#000}
  /* KEINE VERBINDUNG sieht anders aus als „nichts anliegend". Sonst haelt
     der Redner eine tote Leitung fuer Ruhe -- derselbe Fehler, den Bedarf 86
     auf der Tally-Seite abgestellt hat. */
  #bg.stale{background:repeating-linear-gradient(45deg,#334155 0 40px,#000 40px 80px)}
  #wort{position:fixed;left:0;right:0;top:8vh;text-align:center;
        font-size:clamp(18px,4vw,40px);font-weight:700;letter-spacing:.12em;
        opacity:.85;pointer-events:none}
  #text{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;
        font-size:clamp(34px,11vw,140px);font-weight:800;line-height:1.05;
        text-align:center;padding:0 5vw;text-shadow:0 2px 10px rgba(0,0,0,.6);
        pointer-events:none}
  #fuss{position:fixed;bottom:3vh;left:0;right:0;text-align:center;
        font-size:clamp(12px,1.6vw,18px);opacity:.55;pointer-events:none}
</style></head><body>
<div id="bg" class="stale"></div>
<div id="wort"></div>
<div id="text">...</div>
<div id="fuss"></div>
<script>
(function(){
  var STALE_MS=__STALE_MS__;
  var bg=document.getElementById('bg');
  var wort=document.getElementById('wort');
  var text=document.getElementById('text');
  var fuss=document.getElementById('fuss');
  var lastSeen=0;

  var WORT={info:'', wrap:'ZUM SCHLUSS KOMMEN', stop:'BITTE JETZT BEENDEN'};

  function zeige(d){
    if(d && d.state==='cue'){
      bg.className=d.kind||'info';
      wort.textContent=WORT[d.kind]||'';
      text.textContent=d.text||'';
      fuss.textContent='';
    } else {
      // „Nichts anliegend" ist ein SCHWARZER Schirm ohne Text. Der Redner
      // soll nichts lesen muessen, um zu wissen, dass nichts anliegt.
      bg.className='none';
      wort.textContent='';
      text.textContent='';
      fuss.textContent='';
    }
  }

  function veraltet(){
    // Der alte Text verschwindet. Eine Nachricht ueber eine tote Leitung ist
    // keine Nachricht mehr, und „noch 2 Minuten" von vorhin schickt den
    // Redner in die Irre.
    bg.className='stale';
    wort.textContent='';
    text.textContent='';
    fuss.textContent='KEINE VERBINDUNG ZUR REGIE';
  }

  var es=new EventSource('/cue/stream');
  es.onmessage=function(ev){
    lastSeen=Date.now();
    try{ zeige(JSON.parse(ev.data)); }catch(e){ veraltet(); }
  };
  es.onerror=function(){ if(Date.now()-lastSeen>STALE_MS) veraltet(); };
  setInterval(function(){ if(Date.now()-lastSeen>STALE_MS) veraltet(); }, 1000);
})();
</script></body></html>
"""


CUE_CONTROL_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cue senden</title>
<style>
  body{margin:0;padding:16px;background:#0b0f19;color:#e5e7eb;font-family:system-ui,sans-serif}
  h1{font-size:18px;margin:0 0 4px}
  p.hint{font-size:13px;color:#9ca3af;margin:0 0 14px;max-width:46em}
  input,button,select{font:inherit}
  #text{width:100%;box-sizing:border-box;padding:10px;font-size:18px;border-radius:6px;
        border:1px solid #374151;background:#111827;color:#e5e7eb}
  .reihe{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
  button{padding:10px 16px;border-radius:6px;border:1px solid #374151;background:#1f2937;
         color:#e5e7eb;cursor:pointer}
  button.info{background:#1d4ed8;border-color:#1d4ed8}
  button.wrap{background:#b45309;border-color:#b45309}
  button.stop{background:#b91c1c;border-color:#b91c1c}
  #jetzt{margin-top:16px;padding:10px;border:1px solid #374151;border-radius:6px;
         background:#111827;font-size:14px}
  a{color:#93c5fd}
</style></head><body>
<h1>Cue an die Buehne</h1>
<p class="hint">Eine Nachricht, gross auf dem Schirm unter
<a href="/cue/display">/cue/display</a>. Sie laeuft nach __TTL__ Sekunden von
selbst ab &mdash; eine alte Nachricht, die stehen bleibt, schickt den Redner
in die Irre. Es gibt KEINE Empfangsbestaetigung: der Redner kann nichts
druecken, und „angezeigt" ist nicht „gelesen".</p>
<input id="text" maxlength="__MAXCHARS__" placeholder="Noch 5 Minuten">
<div class="reihe">
  <button class="info" data-kind="info">Info senden</button>
  <button class="wrap" data-kind="wrap">Zum Schluss kommen</button>
  <button class="stop" data-kind="stop">Bitte jetzt beenden</button>
  <button id="clear">Schirm leeren</button>
</div>
<div id="jetzt">&mdash;</div>
<script>
(function(){
  var text=document.getElementById('text');
  var jetzt=document.getElementById('jetzt');
  function zeige(d){
    jetzt.textContent = (d && d.state==='cue')
      ? 'Steht auf dem Schirm: "' + d.text + '" (' + d.kind + ', seit ' + d.age_s + ' s)'
      : 'Schirm ist leer.';
  }
  function senden(kind){
    if(!text.value.trim()) return;
    fetch('/cue',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text:text.value,kind:kind})})
      .then(function(r){return r.json();}).then(zeige);
  }
  Array.prototype.forEach.call(document.querySelectorAll('button[data-kind]'),function(b){
    b.addEventListener('click',function(){ senden(b.getAttribute('data-kind')); });
  });
  document.getElementById('clear').addEventListener('click',function(){
    fetch('/cue/clear',{method:'POST'}).then(function(r){return r.json();}).then(zeige);
  });
  var es=new EventSource('/cue/stream');
  es.onmessage=function(ev){ try{ zeige(JSON.parse(ev.data)); }catch(e){} };
})();
</script></body></html>
"""


PROBE_PAGE = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stellprobe</title>
<style>
  body{margin:0;padding:20px;background:#132040;color:#E1ECEF;
       font:16px/1.5 "Public Sans",system-ui,sans-serif}
  main{max-width:720px;margin:0 auto}
  h1{font-size:24px;margin:0 0 4px;color:#F6F5F0}
  p{margin:0 0 16px;color:#B9C7D8}
  ul{list-style:none;margin:0 0 16px;padding:0;display:grid;gap:8px}
  li{background:#1D324F;border-radius:10px;padding:10px 14px;display:flex;
     align-items:center;gap:6px 14px;flex-wrap:wrap}
  li label{display:flex;align-items:center;gap:12px;flex:1;min-height:32px;cursor:pointer}
  li input{width:20px;height:20px;accent-color:#F6F5F0}
  .name{flex:1 1 160px;font-weight:600;color:#F6F5F0}
  .name small{display:block;font-weight:400;color:#B9C7D8}
  .code{font-variant-numeric:tabular-nums;font-weight:700}
  .stand{flex:0 0 150px;text-align:center;border-radius:8px;padding:6px 10px;
         font-weight:700;border:1px solid rgba(246,245,240,.35)}
  .stand.ok{background:#2F7D5C;border-color:#2F7D5C;color:#fff}
  .stand.wrong{background:#B04A3F;border-color:#B04A3F;color:#fff}
  .stand.offline{border-style:dashed}
  .reihe{display:flex;gap:10px;flex-wrap:wrap}
  button{font:inherit;font-weight:600;min-height:44px;padding:8px 18px;border-radius:10px;
         border:1px solid rgba(246,245,240,.35);background:none;color:#F6F5F0;cursor:pointer}
  button.haupt{background:#F6F5F0;color:#132040}
  button:disabled{opacity:.45;cursor:not-allowed}
  button:focus-visible,input:focus-visible,a:focus-visible{outline:2px solid #D6402E;outline-offset:3px}
  a{color:#E1ECEF}
  #meldung{min-height:1.5em;margin-top:14px;color:#F6F5F0}
  [hidden]{display:none!important}
</style></head><body><main>
<h1>Stellprobe</h1>
<p id="lage" role="status">Lade …</p>
<ul id="liste"></ul>
<div class="reihe">
  <button id="start" class="haupt" type="button" hidden>Prüfrunde starten</button>
  <button id="neu" class="haupt" type="button" hidden>Neue Runde</button>
  <button id="ende" type="button" hidden>Runde beenden</button>
</div>
<div id="meldung" role="alert"></div>
<p><a href="/">Zurück zur Übersicht</a></p>
</main>
<script>
(function(){
  var WORT={open:'Offen',ok:'Bestätigt',wrong:'Falsche Kamera',offline:'Offline'};
  var TALLY={pgm:'auf Sendung, Anfrage ausgeblendet',pvw:'Vorschau'};
  function el(id){ return document.getElementById(id); }
  var letzte='', abgewaehlt={}, eingaenge=[];

  function zeile(p,aktiv){
    var li=document.createElement('li'), name=document.createElement('span');
    name.className='name'; name.textContent=p.name;
    var klein=document.createElement('small');
    klein.textContent='Eingang '+p.input+(aktiv&&TALLY[p.state]?' · '+TALLY[p.state]:'');
    name.appendChild(klein);
    if(aktiv){
      var code=document.createElement('span'); code.className='code'; code.textContent='Code '+p.code;
      var st=document.createElement('span'); st.className='stand '+p.status; st.textContent=WORT[p.status];
      li.appendChild(name); li.appendChild(code); li.appendChild(st);
    } else {
      var lab=document.createElement('label'), box=document.createElement('input');
      box.type='checkbox'; box.checked=!abgewaehlt[p.input];
      box.addEventListener('change',function(){ abgewaehlt[p.input]=!box.checked; auswahl(); });
      lab.appendChild(box); lab.appendChild(name); li.appendChild(lab);
    }
    return li;
  }
  function auswahl(){ el('start').disabled=!eingaenge.some(function(e){ return !abgewaehlt[e]; }); }
  function zeige(d){
    var liste=d.active?d.places:d.choices;
    // Neu zeichnen nur bei Aenderung, sonst verliert die Tastatur jede
    // Sekunde ihren Platz.
    var marke=JSON.stringify([d.active,liste]);
    if(marke!==letzte){
      letzte=marke; el('liste').textContent='';
      liste.forEach(function(p){ el('liste').appendChild(zeile(p,d.active)); });
    }
    eingaenge=liste.map(function(p){ return p.input; });
    if(d.active){
      var gut=d.places.filter(function(p){ return p.status==='ok'; }).length;
      el('lage').textContent=gut+' von '+d.places.length+' Plätzen bestätigt. Endet von selbst in '+
        Math.ceil(d.remaining_s/60)+' min.';
    } else {
      el('lage').textContent=liste.length
        ? 'Welche Kameraplätze sollen sich melden? Die Tally-Seite muss dort geöffnet sein.'
        : 'Noch keine Kamera eingerichtet. Lege sie im Tab „Tally“ an.';
    }
    el('start').hidden=d.active||!liste.length; el('neu').hidden=el('ende').hidden=!d.active;
    if(!d.active) auswahl();
  }
  function holen(){
    return fetch('/probe/state',{cache:'no-store'}).then(function(r){ return r.json(); })
      .then(function(d){ zeige(d); el('liste').style.opacity=''; }).catch(function(){
        // Ein alter Stand darf nicht wie ein aktueller aussehen.
        el('liste').style.opacity='.35'; el('lage').textContent='Keine Verbindung zu Tally Pi.';
      });
  }
  function senden(anfrage){
    el('meldung').textContent='';
    anfrage.then(function(r){ return r.json(); }).then(function(d){
      if(d.error) el('meldung').textContent=d.error; else zeige(d);
    }).catch(function(){ el('meldung').textContent='Das hat nicht geklappt. Bitte noch einmal versuchen.'; });
  }
  function starten(plaetze){
    senden(fetch('/probe/start',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({inputs:plaetze})}));
  }
  el('start').addEventListener('click',function(){
    starten(eingaenge.filter(function(e){ return !abgewaehlt[e]; }));
  });
  el('neu').addEventListener('click',function(){ starten(eingaenge); });
  el('ende').addEventListener('click',function(){ senden(fetch('/probe/stop',{method:'POST'})); });
  (function takt(){ holen().then(function(){ setTimeout(takt,1000); }); })();
})();
</script></body></html>
"""


def render_cue_page():
    """Die Buehnen-Seite. Rein, ohne Netz und ohne Handler.

    Der Wachhund liest DIESELBE Zahl wie die Tally-Seite (`TALLY_STALE_S`).
    Zwei getrennte Zahlen hiessen zwei Wahrheiten darueber, wann eine Leitung
    als tot gilt -- und die eine liesse sich verstellen, ohne dass jemand die
    andere anfasst.
    """
    return CUE_PAGE.replace("__STALE_MS__", str(int(TALLY_STALE_S * 1000)))


def render_cue_control_page():
    """Die Regie-Seite. Hier DUERFEN Knoepfe sein -- hier sitzt jemand davor."""
    return (
        CUE_CONTROL_PAGE.replace("__TTL__", str(int(CUE_DEFAULT_TTL_S)))
        .replace("__MAXCHARS__", str(int(CUE_MAX_CHARS)))
    )


def render_tally_page(device_id, name):
    """Die Tally-Seite fuer ein Geraet — rein, ohne Netz und ohne Handler.

    Setzt VIER Platzhalter, und die beiden neuen sind der Punkt: Sender und
    Wachhund lesen dieselben Zahlen (`TALLY_HEARTBEAT_S`/`TALLY_STALE_S`).
    Waeren sie in der Seite fest eingetragen, koennte jemand den Herzschlag
    verstellen und der Wachhund liefe unbemerkt in die falsche Richtung —
    entweder schlaegt er staendig an, oder er schlaegt nie an.

    Der NAME WIRD MASKIERT. Er kommt aus `tally.json` oder, bei einem Ad-hoc-
    Geraet, aus dem LANGEN NAMEN DES MISCHERS — also von einem Geraet im Netz.
    Er wurde bis hierher roh in das HTML gesetzt; ein `<` darin zerlegte die
    Seite, und das ist auf einem Tally-Schirm kein Schoenheitsfehler.
    """
    return (
        TALLY_PAGE.replace("__ID__", html_mod.escape(str(device_id), quote=True))
        .replace("__NAME__", html_mod.escape(str(name)))
        .replace("__STALE_MS__", str(int(TALLY_STALE_S * 1000)))
        .replace("__HEARTBEAT_MS__", str(int(TALLY_HEARTBEAT_S * 1000)))
    )


#: Kennt die installierte Version und das letzte Ergebnis der Suche.
UPDATER = update_check.Updater()


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text, code=200):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit=64 * 1024):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > limit:
            return b""
        return self.rfile.read(length)

    def do_GET(self):
        if self.path in ("/", ""):
            self.path = "/setup-guide.html"
        elif self.path == "/ipconfig":
            self._send_json(get_ipconfig())
            return
        elif self.path == "/gpio":
            self._send_json(parse_gpio_state())
            return
        elif self.path == "/tally-diagnostics":
            self._send_json(build_tally_diagnostics())
            return
        elif self.path == "/numato":
            self._send_json(get_numato_state())
            return
        elif self.path == "/bindings":
            self._send_json(load_bindings())
            return
        elif self.path == "/atem":
            self._send_json(get_atem_state())
            return
        elif self.path == "/tally-config":
            self._send_json(load_tally_config())
            return
        elif self.path == "/tally-out":
            self._send_json(TALLY_OUTPUTS.state())
            return
        elif self.path == "/update":
            self._send_json(UPDATER.stand())
            return
        elif self.path == "/service/pi-gpio-watcher":
            self._send_json(watcher_status())
            return
        elif self.path.startswith("/logs"):
            self._handle_logs()
            return
        elif self.path.startswith("/tally/state"):
            self._handle_tally_state()
            return
        elif self.path.startswith("/tally/stream"):
            self._handle_tally_stream()
            return
        elif self.path.startswith("/tally/"):
            self._handle_tally_page()
            return
        # BEDARF 104 — der Cue an die Buehne. Die Reihenfolge ist wichtig:
        # `/cue/display` und `/cue/stream` VOR `/cue`, sonst faengt die
        # Regie-Seite die Buehnen-Seite ab.
        elif self.path.startswith("/cue/display"):
            self._send_html(render_cue_page())
            return
        elif self.path.startswith("/cue/state"):
            self._send_json(cue_view(load_cue(), time.time()))
            return
        elif self.path.startswith("/cue/stream"):
            self._handle_cue_stream()
            return
        elif self.path == "/cue" or self.path.startswith("/cue?"):
            self._send_html(render_cue_control_page())
            return
        elif self.path == "/probe":
            self._send_html(PROBE_PAGE)
            return
        elif self.path == "/probe/state":
            self._send_json(probe_view())
            return
        return super().do_GET()

    def _query(self):
        from urllib.parse import urlparse, parse_qs
        return parse_qs(urlparse(self.path).query)

    def _device_id_from_path(self):
        # /tally/<id> or /tally/state?id=... or /tally/stream?id=...
        from urllib.parse import urlparse
        p = urlparse(self.path)
        parts = [seg for seg in p.path.split("/") if seg]
        if len(parts) >= 2 and parts[0] == "tally" and parts[1] not in ("state", "stream"):
            return parts[1]
        qs = self._query()
        v = qs.get("id", [""])[0]
        return v

    def _handle_tally_page(self):
        did = self._device_id_from_path()
        if not re.match(r"^[A-Za-z0-9_\-]{1,32}$", did or ""):
            self.send_error(400, "bad device id")
            return
        cfg = load_tally_config()
        device = next((d for d in cfg.get("devices", []) if d.get("id") == did), None)
        if device:
            name = device.get("name", did)
        elif did.isdigit():
            # Ad-hoc: use ATEM input long name if available
            atem = get_atem_state() or {}
            info = (atem.get("inputs") or {}).get(did) or {}
            long_name = info.get("long") or ""
            name = f"Input {did}" + (f" – {long_name}" if long_name else "")
        else:
            name = did
        html = render_tally_page(did, name).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def _send_html(self, text, code=200):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_cue_stream(self):
        # BEDARF 104 — derselbe Herzschlag wie beim Tally, aus demselben
        # Grund: ohne ihn kann die Buehnen-Seite eine tote Leitung nicht von
        # „nichts anliegend" unterscheiden, und der Redner haelt Stille fuer
        # Ruhe. Gesendet wird bei Zustandswechsel ODER wenn der letzte Versand
        # zu lange her ist.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_payload = None
        last_send = 0.0
        try:
            while True:
                jetzt = time.time()
                view = cue_view(load_cue(), jetzt)
                # Das Alter waechst jede Sekunde; verglichen wird nur das,
                # was den Schirm aendert. Sonst gaebe es nie einen
                # unveraenderten Zustand und der Herzschlag waere sinnlos.
                payload = (view["state"], view["text"], view["kind"])
                if tally_stream_should_send(payload, last_payload, jetzt - last_send):
                    self.wfile.write(("data: " + json.dumps(view) + "\n\n").encode())
                    self.wfile.flush()
                    last_payload = payload
                    last_send = jetzt
                time.sleep(0.2)
        except Exception:
            return

    def _handle_tally_state(self):
        did = self._device_id_from_path()
        if not did:
            self.send_error(400, "missing id")
            return
        cfg = load_tally_config()
        self._send_json(self._tally_payload(cfg, did))

    def _tally_payload(self, cfg, did):
        """Was eine Tally-Seite erfaehrt: ihr Zustand, und die Stellprobe dazu."""
        payload = {"id": did, "state": tally_state_for_device(cfg, did)}
        probe = PROBE.anfrage(tally_probe.platz_von(cfg, did))
        if probe:
            payload["probe"] = probe
        return payload

    def _handle_tally_stream(self):
        did = self._device_id_from_path()
        if not did:
            self.send_error(400, "missing id")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_payload = None
        # BEDARF 86 — 5-Hz-Takt; gesendet wird bei ZUSTANDSWECHSEL und
        # zusaetzlich alle `TALLY_HEARTBEAT_S` auch unveraendert.
        #
        # Vorher stand hier alle ~15 s ein SSE-KOMMENTAR (`: ping`). Der haelt
        # Proxys wach und ist fuer die Seite UNSICHTBAR: Kommentare loesen
        # `onmessage` nicht aus. Eine halboffene Verbindung lieferte damit
        # nichts mehr, ohne dass die Seite es merken konnte. Ein echtes
        # Daten-Ereignis haelt Proxys genauso wach und ist ausserdem sichtbar.
        last_sent = 0.0
        try:
            while True:
                cfg = load_tally_config()
                payload = self._tally_payload(cfg, did)
                now = time.monotonic()
                if tally_stream_should_send(payload, last_payload, now - last_sent):
                    self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                    self.wfile.flush()
                    last_payload = payload
                    last_sent = now
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            return

    def _handle_logs(self):
        from urllib.parse import urlparse, parse_qs
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        if p.path == "/logs/stream":
            self._handle_logs_stream()
            return
        try:
            limit = int(qs.get("limit", ["200"])[0])
        except Exception:
            limit = 200
        limit = max(1, min(2000, limit))
        self._send_json({"events": read_event_log(limit=limit)})

    def _handle_logs_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            EVENT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not EVENT_LOG_FILE.exists():
                EVENT_LOG_FILE.touch()
            with open(EVENT_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                f.seek(0, 2)
                heartbeat = 0
                while True:
                    ln = f.readline()
                    if ln:
                        ln = ln.strip()
                        if ln:
                            self.wfile.write(f"data: {ln}\n\n".encode())
                            self.wfile.flush()
                        heartbeat = 0
                    else:
                        time.sleep(0.3)
                        heartbeat += 1
                        if heartbeat >= 30:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            heartbeat = 0
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            return

    def do_POST(self):
        if self.path == "/bindings":
            body = self._read_body()
            try:
                data = json.loads(body or b"[]")
                if not isinstance(data, list):
                    raise ValueError("expected JSON array")
                for b in data:
                    validate_binding(b)
                # Gegen die ANDERE Liste: ein Pin, den eine Tally-Lampe
                # treibt, kann nicht gleichzeitig ein Taster sein. Siehe
                # `pruefe_pin_konflikte`.
                pruefe_pin_konflikte(load_tally_config(), data)
                save_bindings(data)
                log_event("bindings", action="save", count=len(data))
                self._send_json({"ok": True, "count": len(data)})
            except Exception as e:
                log_event("bindings", action="save_failed", error=str(e))
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return
        if self.path == "/tally-config":
            body = self._read_body()
            try:
                data = json.loads(body or b"{}")
                # Die Verdrahtung des Pi ueberlebt einen Post, der sie nicht
                # kennt. Siehe merge_tally_config.
                data = merge_tally_config(data, load_tally_config())
                validate_tally_config(data)
                pruefe_pin_konflikte(data, load_bindings())
                save_tally_config(data)
                reconfigure_tally_outputs()
                devs = data.get("devices") or []
                log_event("config", action="tally_save",
                          atem_ip=data.get("atem_ip"),
                          devices=len(devs),
                          out_gpios=sum(1 for d in devs if isinstance(d.get("out_gpio"), int)),
                          in_gpios=sum(1 for d in devs if isinstance(d.get("in_gpio"), int)))
                self._send_json({"ok": True})
            except Exception as e:
                log_event("config", action="tally_save_failed", error=str(e))
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return
        if self.path.startswith("/tally-out/"):
            self._handle_tally_out_post()
            return
        if self.path == "/cue":
            body = self._read_body()
            try:
                cue = normalise_cue(json.loads(body or b"{}"), time.time())
                save_cue(cue)
                # `cue_kind` und nicht `kind`: der erste Parameter von
                # `log_event` heisst selbst `kind`, und ein zweiter mit
                # demselben Namen ist ein TypeError. Der fiel nicht beim
                # Schreiben auf, sondern erst im Rauchtest -- und er war
                # boesartig: die Nachricht stand schon auf dem Schirm, die
                # Regie bekam eine 400 und haette sie noch einmal geschickt.
                log_event("cue", action="send", cue_kind=cue["kind"], ttl_s=cue["ttl_s"])
                self._send_json(cue_view(cue, time.time()))
            except Exception as e:
                log_event("cue", action="send_failed", error=str(e))
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return
        if self.path == "/cue/clear":
            try:
                save_cue({})
                log_event("cue", action="clear")
                self._send_json(cue_view({}, time.time()))
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return
        if self.path.startswith("/probe/"):
            self._handle_probe_post()
            return
        if self.path == "/input-test":
            self._handle_input_test()
            return
        if self.path.startswith("/update/"):
            self._handle_update_post()
            return
        if self.path == "/service/pi-gpio-watcher":
            body = self._read_body()
            try:
                data = json.loads(body or b"{}")
                action = data.get("action")
                if action not in ("enable", "disable"):
                    raise ValueError("action must be 'enable' or 'disable'")
                watcher_set(action)
                log_event("guide", action="watcher_" + action)
                resp = {"ok": True}
                resp.update(watcher_status())
                self._send_json(resp)
            except Exception as e:
                log_event("guide", action="watcher_failed", error=str(e))
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return
        self.send_error(404)

    def _handle_probe_post(self):
        try:
            data = json.loads(self._read_body() or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
            cfg = load_tally_config()
            if self.path == "/probe/answer":
                PROBE.melden(data.get("round"),
                             tally_probe.platz_von(cfg, data.get("id")),
                             data.get("page"), data.get("answer"))
                self._send_json({"ok": True})
                return
            if self.path == "/probe/start":
                PROBE.starten(cfg, data.get("inputs"))
                log_event("probe", action="start", places=len(PROBE.stand()["places"]))
            elif self.path == "/probe/stop":
                stand = [p["status"] for p in PROBE.stand()["places"]]
                PROBE.beenden()
                # Zahlen statt Plaetze: das Protokoll bleibt, die Runde nicht.
                log_event("probe", action="stop",
                          **{s: stand.count(s) for s in ("ok", "open", "wrong", "offline")})
            else:
                self.send_error(404)
                return
            self._send_json(probe_view())
        except tally_probe.AlteRunde:
            self._send_json({"ok": False, "error": "Diese Prüfrunde ist vorbei."}, code=409)
        except ValueError as e:
            self._send_json({"ok": False, "error": str(e)}, code=400)

    def _handle_tally_out_post(self):
        # /tally-out/<bcm>/(on|off|pulse|lamp-on|lamp-off|latch-on|latch-off|release)
        #
        # `lamp-on`/`lamp-off` sagen das ANLIEGEN („die Lampe soll brennen"),
        # `latch-on`/`latch-off` den PEGEL („zieh den Pin tief"). Die
        # Oberflaeche benutzt ausschliesslich das Anliegen; die Pegel-Form
        # bleibt fuer Companion und alles andere, was den Pin direkt fahren
        # will. Siehe den Kopf von `tally_pin_treibt_tief`.
        from urllib.parse import urlparse, parse_qs
        p = urlparse(self.path)
        parts = [seg for seg in p.path.split("/") if seg]
        if len(parts) != 3 or parts[0] != "tally-out":
            self._send_json({"ok": False, "error": "bad path"}, code=400)
            return
        try:
            bcm = int(parts[1])
        except ValueError:
            self._send_json({"ok": False, "error": "bad bcm"}, code=400)
            return
        action = parts[2]
        if action == "on":
            ok, msg = TALLY_OUTPUTS.set(bcm, True)
        elif action == "off":
            ok, msg = TALLY_OUTPUTS.set(bcm, False)
        elif action == "pulse":
            qs = parse_qs(p.query)
            try:
                ms = int(qs.get("ms", ["200"])[0])
            except ValueError:
                self._send_json({"ok": False, "error": "bad ms"}, code=400)
                return
            ok, msg = TALLY_OUTPUTS.pulse(bcm, ms)
        elif action in ("lamp-on", "lamp-off"):
            polaritaet = tally_out_polaritaet(load_tally_config(), bcm)
            ok, msg = TALLY_OUTPUTS.latch(
                bcm, tally_pin_treibt_tief(polaritaet, action == "lamp-on"))
        elif action == "latch-on":
            ok, msg = TALLY_OUTPUTS.latch(bcm, True)
        elif action == "latch-off":
            ok, msg = TALLY_OUTPUTS.latch(bcm, False)
        elif action == "release":
            ok, msg = TALLY_OUTPUTS.release(bcm)
        else:
            self._send_json({"ok": False, "error": "unknown action"}, code=400)
            return
        log_event("tally-out", bcm=bcm, action=action, ok=ok, msg=msg)
        self._send_json({"ok": ok, "message": msg, "state": TALLY_OUTPUTS.state()},
                        code=200 if ok else 409)

    def _handle_input_test(self):
        """Simulate a trigger-button press for a device.

        Body: {"id": "<device_id>", "dry_run": bool, "edge": "falling"|"rising"}
        dry_run=true  → log an `input` event but don't fire the action
        dry_run=false → fire the configured action exactly as the watcher would

        Either way the event lands in the Live-Tally-Log so the user can
        verify the wiring/config without touching the physical button.
        """
        import urllib.request, urllib.parse
        body = self._read_body()
        try:
            data = json.loads(body or b"{}")
        except Exception as e:
            self._send_json({"ok": False, "error": f"bad JSON: {e}"}, code=400)
            return
        did = data.get("id")
        dry = bool(data.get("dry_run", True))
        edge = data.get("edge", "falling")
        if edge not in ("falling", "rising"):
            self._send_json({"ok": False, "error": "edge must be falling/rising"}, code=400)
            return
        cfg = load_tally_config()
        dev = next((d for d in (cfg.get("devices") or []) if d.get("id") == did), None)
        if not dev:
            self._send_json({"ok": False, "error": f"device {did!r} not found"}, code=404)
            return
        bcm = dev.get("in_gpio")
        if not isinstance(bcm, int):
            self._send_json({"ok": False, "error": "device has no in_gpio configured"}, code=400)
            return
        act = dev.get("in_action_type", "none")
        label = dev.get("name") or did
        trig = dev.get("in_edge", "falling")
        if trig != "both" and trig != edge:
            log_event("input", bcm=bcm, edge=edge, label=label,
                      action="ignored", reason=f"trigger={trig}",
                      dry_run=dry, simulated=True)
            self._send_json({"ok": True, "fired": False,
                             "msg": f"edge {edge} ignored (trigger={trig})"})
            return
        if act == "none":
            log_event("input", bcm=bcm, edge=edge, label=label,
                      action="none", dry_run=dry, simulated=True)
            self._send_json({"ok": True, "fired": False, "msg": "no action configured"})
            return
        # Plan the action.
        plan = {"label": label, "bcm": bcm, "edge": edge, "simulated": True,
                "dry_run": dry}
        if act in ("atem_aux", "atem_pgm", "atem_pvw"):
            src_press = dev.get("in_atem_source")
            if not isinstance(src_press, int):
                src_press = dev.get("input")
            src_release = dev.get("in_atem_source_release")
            if not isinstance(src_release, int):
                src_release = None
            # Same press/release decision as the watcher.
            configured = dev.get("in_edge", "falling")
            if configured == "rising":
                is_press = (edge == "rising")
            else:
                is_press = (edge == "falling")
            target = src_press if is_press else src_release
            if target is None:
                target = src_press  # fall back when no release source set
            plan.update(action=act, source=target,
                        me=int(dev.get("me") or 1),
                        phase="press" if is_press else "release")
            if act == "atem_aux":
                plan["aux"] = int(dev.get("in_atem_aux") or 0)
        elif act == "companion":
            mode = dev.get("in_companion_mode", "tap")
            sub = "press"
            if mode == "hold":
                sub = "down" if edge == "falling" else "up"
            plan.update(action="companion_" + sub,
                        page=dev.get("in_companion_page", 1),
                        row=dev.get("in_companion_row", 0),
                        column=dev.get("in_companion_col", 0))
        else:
            self._send_json({"ok": False, "error": f"unknown action_type {act!r}"}, code=400)
            return
        if dry:
            log_event("input", **plan, ok=True)
            self._send_json({"ok": True, "fired": False, "dry_run": True,
                             "msg": "dry-run logged"})
            return
        # Real fire: replicate the watcher's behavior here.
        try:
            if act in ("atem_aux", "atem_pgm", "atem_pvw"):
                if not isinstance(plan["source"], int):
                    raise RuntimeError("missing source")
                if act == "atem_aux" and not plan.get("aux"):
                    raise RuntimeError("missing aux number")
                # Der Weg zum Watcher steht in `cmd_channel` — Unix-Socket
                # auf Linux und macOS, Loopback-Port unter Windows. Hier
                # interessiert nur: der Befehl geht durch, oder er scheitert
                # mit einem Grund, der gleich im Protokoll steht.
                if act == "atem_aux":
                    cmd = {"cmd": "set_aux", "aux": plan["aux"], "source": plan["source"]}
                else:
                    sub = "set_program" if act == "atem_pgm" else "set_preview"
                    cmd = {"cmd": sub, "me": plan["me"], "source": plan["source"]}
                cmd_channel.sende(cmd)
            elif act == "companion":
                sub = plan["action"].split("_", 1)[1]
                url = f"http://localhost:8000/api/location/{plan['page']}/{plan['row']}/{plan['column']}/{sub}"
                req = urllib.request.Request(url, data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=5):
                    pass
            log_event("input", **plan, ok=True)
            self._send_json({"ok": True, "fired": True, "msg": "fired"})
        except Exception as e:
            log_event("input", **plan, ok=False, error=str(e))
            self._send_json({"ok": False, "fired": False, "error": str(e)}, code=502)

    def _handle_update_post(self):
        try:
            data = json.loads(self._read_body() or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
            if self.path == "/update/check":
                UPDATER.pruefen()
            elif self.path == "/update/download":
                UPDATER.laden(data.get("version"))
                log_event("guide", action="update_download", version=data.get("version"))
            elif self.path == "/update/settings":
                UPDATER.automatisch_setzen(data.get("auto"))
            else:
                self.send_error(404)
                return
            self._send_json(UPDATER.stand())
        except (update_check.UpdateFehler, ValueError, OSError) as e:
            self._send_json({"ok": False, "error": str(e)}, code=400)

    def log_message(self, *a, **k):
        pass


def start_transition_logger():
    """Background thread that logs tally state changes and ATEM link events.

    Central place so that a state change is logged once, not once per SSE
    subscriber.
    """
    last_states = {}
    last_atem_connected = None
    last_pgm = {}   # me-index (0-based, as atem_watcher emits) -> input num
    last_pvw = {}

    def _bus_dict(bus):
        """Normalize pgm/pvw payload to {me_index_int: input_num}."""
        out = {}
        if isinstance(bus, dict):
            for k, v in bus.items():
                try:
                    out[int(k)] = v if isinstance(v, int) else None
                except Exception:
                    pass
        elif isinstance(bus, list):
            for e in bus:
                if isinstance(e, dict):
                    try:
                        out[int(e.get("me")) - 1] = e.get("input")
                    except Exception:
                        pass
        return out

    def loop():
        nonlocal last_atem_connected
        while True:
            try:
                cfg = load_tally_config()
                atem = get_atem_state()
                connected = bool(atem.get("connected"))
                if connected != last_atem_connected:
                    log_event("atem", connected=connected,
                              error=atem.get("error") or "")
                    last_atem_connected = connected
                pgm_now = _bus_dict(atem.get("pgm"))
                pvw_now = _bus_dict(atem.get("pvw"))
                for me_idx, inp in pgm_now.items():
                    if last_pgm.get(me_idx) != inp:
                        log_event("atem", bus="pgm", me=me_idx + 1, input=inp)
                        last_pgm[me_idx] = inp
                for me_idx, inp in pvw_now.items():
                    if last_pvw.get(me_idx) != inp:
                        log_event("atem", bus="pvw", me=me_idx + 1, input=inp)
                        last_pvw[me_idx] = inp
                current_ids = set()
                for d in cfg.get("devices") or []:
                    did = d.get("id")
                    if not did:
                        continue
                    current_ids.add(did)
                    state = tally_state_for_device(cfg, did, atem_state=atem)
                    prev = last_states.get(did)
                    if prev != state:
                        log_event("tally", id=did, state=state,
                                  input=d.get("input"), me=d.get("me", 1))
                        last_states[did] = state
                    # Auto-drive hardware tally output if configured.
                    bcm = d.get("out_gpio")
                    trig = d.get("out_trigger", "pgm")
                    if isinstance(bcm, int) and trig != "manual":
                        on_air = tally_lampe_soll_leuchten(trig, state)
                        active_high = bool(d.get("out_active_high", False))
                        TALLY_OUTPUTS.set(
                            bcm, tally_pin_treibt_tief(active_high, on_air),
                            respect_pulse=True)
                for gone in [k for k in last_states if k not in current_ids]:
                    last_states.pop(gone, None)
            except Exception:
                pass
            time.sleep(0.25)

    t = threading.Thread(target=loop, name="transition-logger", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    # Bind address: default to all interfaces so admins can reach it from
    # the LAN. Set GUIDE_HOST=127.0.0.1 in the systemd unit to lock it down.
    host = os.environ.get("GUIDE_HOST", "0.0.0.0")

    # SO_REUSEADDR bedeutet auf den beiden Familien NICHT dasselbe, und der
    # Unterschied ist genau der, der hier zaehlt:
    #
    #   POSIX    erlaubt das Binden, waehrend ein alter Socket noch in
    #            TIME_WAIT haengt. Ohne das scheitert jeder Neustart des
    #            Dienstes fuer eine Minute — deshalb steht es hier.
    #   Windows  erlaubt ZWEI Prozessen denselben Port. Welcher die Anfragen
    #            bekommt, ist nicht vorhersagbar. Ein zweiter versehentlich
    #            gestarteter `run-local.py` wuerde die Oberflaeche dann
    #            abwechselnd bedienen, und niemand saehe, warum die Seite
    #            manchmal veraltete Werte zeigt.
    #
    # Also: an, wo es hilft; aus, wo es schadet. Unter Windows meldet das
    # Binden dann ehrlich „Port belegt", und `run-local.py` faengt genau das
    # vorher schon ab und sagt es in einem Satz.
    socketserver.ThreadingTCPServer.allow_reuse_address = (
        not sys.platform.startswith("win"))
    try:
        reconfigure_tally_outputs()
    except Exception as e:
        print(f"[tally-out] init failed: {e}", flush=True)
    start_transition_logger()
    UPDATER.starte_automatik()
    log_event("guide", action="start", host=host, port=PORT)
    # Threading server so SSE streams do not block other requests.
    try:
        httpd = socketserver.ThreadingTCPServer((host, PORT), Handler)
    except OSError as e:
        # Die haeufigste Lage beim lokalen Start: der Port ist schon belegt.
        # Ein Stapelabzug mit `errno 98` beantwortet die Frage „was ist los?"
        # nicht; ein Satz mit dem naechsten Schritt schon.
        print(f"[guide] Port {PORT} laesst sich nicht belegen: {e}", flush=True)
        print(f"[guide] Laeuft schon ein Tally-Pi auf {host}:{PORT}? "
              f"Sonst mit einem anderen Port starten "
              f"(`run-local.py --port {PORT + 1}`).", flush=True)
        sys.exit(1)
    with httpd:
        httpd.daemon_threads = True
        print(f"Serving guide on http://{host}:{PORT}/")
        httpd.serve_forever()
