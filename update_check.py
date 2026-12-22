#!/usr/bin/env python3
"""
Nach Updates sehen — in drei getrennten Schritten, von denen keiner den
naechsten ausloest:

  1. Nachsehen. Auf Knopfdruck, oder einmal am Tag, wenn das eingeschaltet ist.
     Vorgabe: aus. Gefragt wird GitHub nach dem letzten veroeffentlichten
     Release; Entwuerfe und Vorabversionen kommen dort nicht vor.
  2. Herunterladen. Nur im fertigen Programm fuer macOS und Windows, nur auf
     Knopfdruck, nur das Paket dieser Plattform. Groesse und SHA-256 muessen zu
     dem passen, was GitHub fuer genau dieses Paket angibt.
  3. Einspielen. Macht der Mensch. Ein laufendes Tally wird nie von hier aus
     beendet, und die installierte Fassung bleibt unangetastet liegen.

Geht etwas schief, steht der Grund da und das Programm laeuft weiter.

WAS DIE PRUEFSUMME NICHT LEISTET: sie kommt vom selben Server wie das Paket.
Sie faengt kaputte und vertauschte Downloads, keine gefaelschte
Veroeffentlichung. Dagegen hilft erst eine Signatur (Issue #34).
"""
import hashlib
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import paths

REPO = "larszu/tally-pi"
API = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASES = "https://github.com/%s/releases" % REPO
VERSION_FILE = Path(__file__).resolve().parent / "version.txt"
EINSTELLUNG = paths.CONF_DIR / "updates.json"
TAG_S = 24 * 3600
#: Groessenrahmen: ein Paket hat heute rund 12 MB.
MAX_PAKET = 200 * 1024 * 1024
MAX_ANTWORT = 1024 * 1024

VERSION_RE = re.compile(r"^v?([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})$")
DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


class UpdateFehler(Exception):
    """Mit einem Satz, den die Oberflaeche unveraendert zeigen kann."""


def installierte_version(datei=None):
    """Was `build-local.py` oder `bootstrap.sh` hineingeschrieben hat."""
    try:
        return (datei or VERSION_FILE).read_text(encoding="utf-8").strip()[:60] or None
    except OSError:
        return None


def zahlen(version):
    m = VERSION_RE.match(version or "")
    return tuple(int(x) for x in m.groups()) if m else None


def plattform():
    """`macos`/`windows` im fertigen Programm, `pi` auf dem Geraet, sonst `quelle`."""
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return "macos"
        if sys.platform.startswith("win"):
            return "windows"
    if str(Path(__file__).resolve().parent) == paths.PI_CONF:
        return "pi"
    return "quelle"


def release_lesen(roh, system):
    """Die GitHub-Antwort auf das Noetige eindampfen, oder UpdateFehler."""
    if not isinstance(roh, dict) or roh.get("draft") or roh.get("prerelease"):
        raise UpdateFehler("Die Antwort von GitHub ist kein veröffentlichtes Release.")
    tag = roh.get("tag_name")
    if not isinstance(tag, str) or not zahlen(tag):
        raise UpdateFehler("GitHub nennt eine Version, die sich nicht lesen lässt.")
    version = "%d.%d.%d" % zahlen(tag)
    return {
        "version": version, "tag": tag,
        "date": str(roh.get("published_at") or "")[:10],
        "notes": str(roh.get("body") or "").replace("\r\n", "\n").strip()[:4000],
        "page": "%s/tag/%s" % (RELEASES, tag),
        "package": _paket(roh.get("assets"), tag, version, system),
    }


def _paket(assets, tag, version, system):
    """Das Paket dieser Plattform, oder None. Der Name entscheidet, nichts sonst."""
    if system not in ("macos", "windows"):
        return None
    name = "tally-pi-local-%s-%s.zip" % (system, version)
    for a in assets if isinstance(assets, list) else []:
        if not isinstance(a, dict) or a.get("name") != name:
            continue
        digest = DIGEST_RE.match(str(a.get("digest") or ""))
        groesse = a.get("size")
        url = "%s/download/%s/%s" % (RELEASES, tag, name)
        if (a.get("state", "uploaded") != "uploaded" or not digest
                or a.get("browser_download_url") != url
                or not isinstance(groesse, int) or not 0 < groesse <= MAX_PAKET):
            return None
        return {"name": name, "size": groesse, "sha256": digest.group(1), "url": url}
    return None


class _NurHttps(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise UpdateFehler("GitHub hat auf eine ungesicherte Adresse verwiesen.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def netz_oeffnen(url):
    ctx = ssl.create_default_context()
    # Das gebaute Programm sucht die Zertifikate dort, wo sie auf dem
    # Bau-Rechner lagen. macOS bringt selbst welche mit.
    if sys.platform == "darwin" and os.path.exists("/etc/ssl/cert.pem"):
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    oeffner = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx), _NurHttps())
    return oeffner.open(urllib.request.Request(
        url, headers={"User-Agent": "tally-pi", "Accept": "application/vnd.github+json"
                      if url == API else "*/*"}), timeout=20)


def download_ordner():
    ordner = Path.home() / "Downloads"
    return ordner if ordner.is_dir() else paths.CONF_DIR / "updates"


def freier_name(ordner, name):
    """Nie eine vorhandene Datei ueberschreiben."""
    ziel = ordner / name
    n = 2
    while ziel.exists():
        ziel = ordner / ("%s-%d%s" % (Path(name).stem, n, Path(name).suffix))
        n += 1
    return ziel


class Updater:
    def __init__(self, oeffne=netz_oeffnen, version=None, system=None,
                 einstellung=None, ordner=None):
        self._oeffne = oeffne
        self.version = version if version is not None else installierte_version()
        self.system = system or plattform()
        self._einstellung = einstellung or EINSTELLUNG
        self._ordner = ordner
        self._arbeit = threading.Lock()
        self._release = None
        self._geprueft = None
        self._fehler = None
        self._datei = None

    # ── Einstellung ─────────────────────────────────────────────────────
    def automatisch(self):
        d = paths.read_json(self._einstellung, {})
        return isinstance(d, dict) and d.get("auto") is True

    def automatisch_setzen(self, an):
        if not isinstance(an, bool):
            raise UpdateFehler("Ungültige Einstellung.")
        paths.atomic_write_json(self._einstellung, {"auto": an})

    # ── Stand ───────────────────────────────────────────────────────────
    def stand(self):
        r = self._release
        hier = zahlen(self.version)
        neuer = None
        if r:
            # Ohne lesbare eigene Version wird nichts behauptet.
            neuer = zahlen(r["version"]) > hier if hier else None
        return {
            "installed": self.version, "system": self.system,
            "auto": self.automatisch(), "checked_at": self._geprueft,
            "error": self._fehler, "newer": neuer,
            "release": r and {
                "version": r["version"], "tag": r["tag"], "date": r["date"],
                "notes": r["notes"], "page": r["page"],
                "size": r["package"]["size"] if r["package"] else None,
            },
            "file": self._datei, "releases": RELEASES,
        }

    # ── Schritt 1 ───────────────────────────────────────────────────────
    def pruefen(self):
        with self._arbeit:
            try:
                with self._oeffne(API) as antwort:
                    text = antwort.read(MAX_ANTWORT + 1)
                if len(text) > MAX_ANTWORT:
                    raise UpdateFehler("Die Antwort von GitHub ist unerwartet groß.")
                neu = release_lesen(json.loads(text.decode("utf-8")), self.system)
            except Exception as e:
                # Ein frueheres Ergebnis verschwindet: es saehe sonst aus wie
                # die Antwort auf diese Frage.
                self._release = None
                self._fehler = _klartext(e)
                return
            if self._release and self._release["version"] != neu["version"]:
                self._datei = None
            self._release, self._fehler, self._geprueft = neu, None, time.time()

    # ── Schritt 2 ───────────────────────────────────────────────────────
    def laden(self, version):
        """Das Paket holen, das die Oberflaeche gerade zeigt — kein anderes."""
        if not self._arbeit.acquire(blocking=False):
            raise UpdateFehler("Es läuft schon eine Abfrage oder ein Download.")
        try:
            r = self._release
            if not r or r["version"] != version:
                raise UpdateFehler("Bitte zuerst nach Updates suchen.")
            p = r["package"]
            if not p:
                raise UpdateFehler("Für dieses System gibt es kein prüfbares Paket. "
                                   "Die Release-Seite zeigt, was es gibt.")
            try:
                self._datei = str(self._holen(p))
            except Exception as e:
                raise UpdateFehler(_klartext(e)) from e
        finally:
            self._arbeit.release()

    def _holen(self, p):
        ordner = Path(self._ordner or download_ordner())
        ordner.mkdir(parents=True, exist_ok=True)
        teil = freier_name(ordner, p["name"] + ".part")
        try:
            summe, menge = hashlib.sha256(), 0
            with self._oeffne(p["url"]) as antwort, open(teil, "xb") as f:
                while True:
                    block = antwort.read(256 * 1024)
                    if not block:
                        break
                    menge += len(block)
                    if menge > p["size"]:
                        break
                    summe.update(block)
                    f.write(block)
            if menge != p["size"]:
                raise UpdateFehler("Der Download ist unvollständig und wurde verworfen.")
            if summe.hexdigest() != p["sha256"]:
                raise UpdateFehler("Die Prüfsumme stimmt nicht. Der Download wurde verworfen.")
            ziel = freier_name(ordner, p["name"])
            os.rename(teil, ziel)
            return ziel
        finally:
            try:
                teil.unlink()
            except OSError:
                pass

    # ── Einmal am Tag, wenn gewuenscht ──────────────────────────────────
    def faellig(self, jetzt=None):
        if not self.automatisch():
            return False
        return self._geprueft is None or (jetzt or time.time()) - self._geprueft >= TAG_S

    def starte_automatik(self):
        def schleife():
            while True:
                if self.faellig():
                    self.pruefen()
                time.sleep(3600)
        threading.Thread(target=schleife, daemon=True).start()


def _klartext(e):
    if isinstance(e, UpdateFehler):
        return str(e)
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return "GitHub nimmt gerade keine weiteren Anfragen an. Später noch einmal versuchen."
        if e.code == 404:
            return "GitHub kennt kein veröffentlichtes Release."
        return "GitHub antwortet mit einem Fehler (%d)." % e.code
    if isinstance(e, ValueError):
        return "Die Antwort von GitHub ist nicht lesbar."
    if isinstance(e, urllib.error.URLError) or isinstance(e, (TimeoutError, ConnectionError)):
        return "Keine Verbindung zu GitHub."
    if isinstance(e, OSError):
        return "Der Download ließ sich nicht speichern oder brach ab (%s)." % (e.strerror or e)
    return "Unerwarteter Fehler beim Update (%s)." % type(e).__name__
