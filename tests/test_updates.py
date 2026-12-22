"""
Updates: nachsehen, laden, einspielen — und keins davon ungefragt.

Alles gegen ein nachgestelltes GitHub; die Tests gehen nicht ins Netz.
"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guide_server as gs  # noqa: E402
import update_check as uc  # noqa: E402
from hilfe import temp_verzeichnis  # noqa: E402

PAKET = b"PK" + b"tally" * 1000


def release(version="0.9.0", inhalt=PAKET, **anders):
    tag = "v" + version
    d = {"tag_name": tag, "draft": False, "prerelease": False,
         "published_at": "2026-12-01T10:00:00Z", "body": "Neues\r\nund mehr",
         "assets": [{
             "name": "tally-pi-local-%s-%s.zip" % (system, version), "state": "uploaded",
             "size": len(inhalt), "digest": "sha256:" + hashlib.sha256(inhalt).hexdigest(),
             "browser_download_url": "%s/download/%s/tally-pi-local-%s-%s.zip"
                                     % (uc.RELEASES, tag, system, version)}
             for system in ("macos", "windows")]}
    d.update(anders)
    return d


class GitHub:
    """Antwortet wie GitHub und merkt sich, wonach gefragt wurde."""

    def __init__(self, rel=None, paket=PAKET, fehler=None):
        self.rel, self.paket, self.fehler, self.fragen = rel or release(), paket, fehler, []

    def __call__(self, url):
        self.fragen.append(url)
        if self.fehler:
            raise self.fehler
        return io.BytesIO(json.dumps(self.rel).encode() if url == uc.API else self.paket)


class Fall(unittest.TestCase):
    def setUp(self):
        self._tmp = temp_verzeichnis()
        self.tmp = Path(self._tmp.__enter__())
        self.addCleanup(self._tmp.__exit__, None, None, None)

    def updater(self, github, version="0.2.0", system="macos"):
        return uc.Updater(oeffne=github, version=version, system=system,
                          einstellung=self.tmp / "updates.json", ordner=self.tmp / "laden")

    def geladen(self):
        ordner = self.tmp / "laden"
        return sorted(p.name for p in ordner.iterdir()) if ordner.exists() else []


class Nachsehen(Fall):
    def test_neuer_gleich_aelter_und_unbekannt(self):
        for hier, erwartet in (("0.2.0", True), ("0.9.0", False), ("0.10.0", False),
                               ("dev", None), ("main abc1234", None), ("", None)):
            with self.subTest(hier=hier):
                u = self.updater(GitHub(), version=hier)
                u.pruefen()
                self.assertIs(u.stand()["newer"], erwartet)

    def test_nachsehen_laedt_nichts(self):
        g = GitHub()
        u = self.updater(g)
        u.pruefen()
        self.assertEqual(g.fragen, [uc.API])
        self.assertEqual(self.geladen(), [])
        self.assertEqual(u.stand()["release"]["notes"], "Neues\nund mehr")

    def test_entwurf_und_vorabversion_werden_abgelehnt(self):
        for feld in ("draft", "prerelease"):
            u = self.updater(GitHub(release(**{feld: True})))
            u.pruefen()
            self.assertIsNone(u.stand()["release"])
            self.assertTrue(u.stand()["error"])

    def test_unlesbare_version_wird_nicht_geraten(self):
        for tag in ("nightly", "v1.2", "v1.2.3-beta", None, 7):
            u = self.updater(GitHub(release(tag_name=tag)))
            u.pruefen()
            self.assertIsNone(u.stand()["release"], tag)

    def test_ausfall_loescht_das_alte_ergebnis_und_nennt_den_grund(self):
        g = GitHub()
        u = self.updater(g)
        u.pruefen()
        for fehler, wort in (
                (urllib.error.URLError("weg"), "Keine Verbindung"),
                (TimeoutError(), "Keine Verbindung"),
                (urllib.error.HTTPError(uc.API, 403, "", {}, None), "keine weiteren Anfragen"),
                (urllib.error.HTTPError(uc.API, 500, "", {}, None), "500")):
            g.fehler = fehler
            u.pruefen()
            s = u.stand()
            self.assertIsNone(s["release"])
            self.assertIn(wort, s["error"])
            self.assertEqual(s["installed"], "0.2.0")

    def test_kaputte_antwort(self):
        for text in (b"<html>", b"[]", b"\xff\xfe", b"x" * (uc.MAX_ANTWORT + 5)):
            u = self.updater(lambda url, t=text: io.BytesIO(t))
            u.pruefen()
            self.assertTrue(u.stand()["error"])


class Laden(Fall):
    def test_laedt_das_paket_der_plattform_und_ueberschreibt_nie(self):
        g = GitHub()
        u = self.updater(g, system="windows")
        u.pruefen()
        u.laden("0.9.0")
        self.assertTrue(g.fragen[-1].endswith("/v0.9.0/tally-pi-local-windows-0.9.0.zip"))
        u.laden("0.9.0")
        self.assertEqual(self.geladen(), ["tally-pi-local-windows-0.9.0-2.zip",
                                          "tally-pi-local-windows-0.9.0.zip"])
        self.assertEqual(Path(u.stand()["file"]).read_bytes(), PAKET)

    def test_kaputtes_paket_bleibt_nicht_liegen(self):
        for paket in (PAKET[:-1], PAKET + b"x", b"X" + PAKET[1:], b""):
            u = self.updater(GitHub(paket=paket))
            u.pruefen()
            with self.assertRaises(uc.UpdateFehler):
                u.laden("0.9.0")
            self.assertEqual(self.geladen(), [])
            self.assertIsNone(u.stand()["file"])

    def test_abbruch_mitten_im_download(self):
        class Reisst(io.BytesIO):
            def read(self, n=-1):
                if self.tell():
                    raise ConnectionResetError()
                return super().read(100)
        g = GitHub()
        u = self.updater(lambda url: g(url) if url == uc.API else Reisst(PAKET))
        u.pruefen()
        with self.assertRaisesRegex(uc.UpdateFehler, "Keine Verbindung"):
            u.laden("0.9.0")
        self.assertEqual(self.geladen(), [])

    def test_nur_die_gezeigte_version(self):
        u = self.updater(GitHub())
        with self.assertRaises(uc.UpdateFehler):
            u.laden("0.9.0")
        u.pruefen()
        with self.assertRaises(uc.UpdateFehler):
            u.laden("0.8.0")

    def test_ohne_pruefsumme_oder_mit_fremder_adresse_kein_paket(self):
        for feld, wert in (("digest", None), ("digest", "md5:1"), ("size", 0),
                           ("size", uc.MAX_PAKET + 1), ("state", "starter"),
                           ("browser_download_url", "https://example.org/a.zip"),
                           ("name", "tally-pi-local-macos-0.8.0.zip")):
            r = release()
            r["assets"][0][feld] = wert
            u = self.updater(GitHub(r))
            u.pruefen()
            self.assertIsNone(u.stand()["release"]["size"], (feld, wert))
            with self.assertRaises(uc.UpdateFehler):
                u.laden("0.9.0")

    def test_pi_und_quellbaum_bekommen_kein_desktop_paket(self):
        for system in ("pi", "quelle"):
            u = self.updater(GitHub(), system=system)
            u.pruefen()
            self.assertIs(u.stand()["newer"], True)
            with self.assertRaises(uc.UpdateFehler):
                u.laden("0.9.0")


class Automatik(Fall):
    def test_vorgabe_aus_und_hoechstens_einmal_am_tag(self):
        u = self.updater(GitHub())
        self.assertFalse(u.automatisch())
        self.assertFalse(u.faellig())
        u.automatisch_setzen(True)
        self.assertTrue(u.faellig())
        u.pruefen()
        self.assertFalse(u.faellig())
        self.assertTrue(u.faellig(uc.time.time() + uc.TAG_S + 1))
        for wert in ("ja", 1, None):
            with self.assertRaises(uc.UpdateFehler):
                u.automatisch_setzen(wert)

    def test_unleserliche_einstellung_heisst_aus(self):
        for text in ("", "[]", '{"auto": "ja"}'):
            (self.tmp / "updates.json").write_text(text, encoding="utf-8")
            self.assertFalse(self.updater(GitHub()).automatisch())


class UeberHttp(Fall):
    def setUp(self):
        super().setUp()
        self.g = GitHub()
        for name, wert in (("UPDATER", self.updater(self.g)),
                           ("EVENT_LOG_FILE", self.tmp / "events.log")):
            p = mock.patch.object(gs, name, wert)
            p.start()
            self.addCleanup(p.stop)
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), gs.Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def ruf(self, pfad, obj=None):
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    "http://127.0.0.1:%d%s" % (self.srv.server_address[1], pfad),
                    data=None if obj is None else json.dumps(obj).encode()), timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode())

    def test_drei_getrennte_schritte(self):
        self.assertIsNone(self.ruf("/update")[1]["release"])
        self.assertEqual(self.g.fragen, [], "das Oeffnen der Seite fragt niemanden")
        self.assertIs(self.ruf("/update/check", {})[1]["newer"], True)
        self.assertEqual(self.geladen(), [])
        self.assertEqual(self.ruf("/update/download", {})[0], 400)
        code, d = self.ruf("/update/download", {"version": "0.9.0"})
        self.assertEqual(code, 200, d)
        self.assertEqual(self.geladen(), ["tally-pi-local-macos-0.9.0.zip"])
        self.assertIs(self.ruf("/update/settings", {"auto": True})[1]["auto"], True)
        self.assertEqual(self.ruf("/update/settings", {"auto": "x"})[0], 400)


def run_local():
    spec = importlib.util.spec_from_file_location("run_local", ROOT / "run-local.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class EinstellungenBleiben(Fall):
    """Ein Update ist ein neuer Programmordner. Die Kameras liegen nicht darin."""

    def setUp(self):
        super().setUp()
        self.rl = run_local()
        self.fest = self.tmp / "benutzer"
        self.ordner = self.tmp / "programm"
        (self.ordner / ".local-run" / "conf").mkdir(parents=True)
        (self.ordner / ".local-run" / "conf" / "tally.json").write_text("alt")
        alt = os.getcwd()
        os.chdir(self.ordner)
        self.addCleanup(os.chdir, alt)

    def ort(self, frozen, angabe=""):
        import paths
        with mock.patch.multiple(self.rl, FROZEN=frozen, MAC=True, WINDOWS=False), \
                mock.patch.object(paths, "default_dirs",
                                  lambda: (str(self.fest / "conf"), str(self.fest / "state"))):
            return self.rl.arbeitsverzeichnis(angabe)

    def test_fertiges_programm_uebernimmt_die_alte_konfiguration_einmal(self):
        self.assertEqual(self.ort(True), self.fest)
        datei = self.fest / "conf" / "tally.json"
        self.assertEqual(datei.read_text(), "alt")
        self.assertTrue(Path(".local-run/conf/tally.json").exists())
        datei.write_text("neu")
        self.ort(True)
        self.assertEqual(datei.read_text(), "neu")

    def test_uebernimmt_auch_nach_einem_start_mit_der_beispiel_konfiguration(self):
        # Windows, von v0.2.0: neuer Ordner gestartet, `.local-run` erst danach daneben gelegt.
        conf = self.fest / "conf"
        conf.mkdir(parents=True)
        (conf / "tally.json").write_text(json.dumps(self.rl.DEMO_TALLY))
        (conf / "bindings.json").write_text('{"bindings": []}')
        self.ort(True)
        self.assertEqual((conf / "tally.json").read_text(), "alt")

    def test_eigene_einstellungen_werden_nie_ersetzt(self):
        conf = self.fest / "conf"
        conf.mkdir(parents=True)
        (conf / "tally.json").write_text(json.dumps(self.rl.DEMO_TALLY))
        for name, text in (("bindings.json", '{"bindings": [1]}'), ("tally.json", '{"devices": []}'), ("tally.json", "{")):
            (conf / name).write_text(text)
            self.ort(True)
            self.assertEqual((conf / name).read_text(), text)

    def test_quellbaum_und_dir_bleiben_wie_sie_waren(self):
        self.assertEqual(self.ort(False), Path(".local-run").resolve())
        self.assertEqual(self.ort(True, "x"), Path("x").resolve())
        self.assertFalse(self.fest.exists())


@unittest.skipIf(sys.platform.startswith("win") or not shutil.which("git"),
                 "bootstrap.sh laeuft nur auf dem Pi")
class WartungAufDemPi(Fall):
    """Der Git-Teil aus `bootstrap.sh`, gegen ein Wegwerf-Repo."""

    def git(self, *a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org",
                        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *a],
                       cwd=str(self.quelle), check=True, capture_output=True)

    def stand(self, text, tag):
        (self.quelle / "stand").write_text(text)
        self.git("add", ".")
        self.git("commit", "-m", text)
        self.git("tag", "-a", tag, "-m", tag)

    def einspielen(self, zweig):
        skript = (ROOT / "bootstrap.sh").read_text(encoding="utf-8")
        block = skript[skript.index('if [ -d "$REPO_DIR/.git" ]'):skript.index('log "3/7')]
        r = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + block + '\nprintf %s "$INSTALLED_VERSION"'],
            env={**os.environ, "REPO_DIR": str(self.tmp / "opt"), "REPO_BRANCH": zweig,
                 "REPO_URL": self.quelle.as_uri()}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return (self.tmp / "opt" / "stand").read_text(), r.stdout.splitlines()[-1]

    def test_vor_und_zurueck_zwischen_releases_und_main(self):
        self.quelle = self.tmp / "quelle"
        self.quelle.mkdir()
        self.git("init", "-q", "-b", "main")
        self.stand("eins", "v1.0.0")
        self.stand("zwei", "v1.1.0")
        self.assertEqual(self.einspielen("v1.0.0"), ("eins", "v1.0.0"))
        self.assertEqual(self.einspielen("v1.1.0"), ("zwei", "v1.1.0"))
        self.assertEqual(self.einspielen("v1.0.0"), ("eins", "v1.0.0"))
        stand, version = self.einspielen("main")
        self.assertEqual(stand, "zwei")
        self.assertRegex(version, r"^main [0-9a-f]{7,}$")


if __name__ == "__main__":
    unittest.main()
