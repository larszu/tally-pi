"""
Die Stellprobe: weiss die Regie, wer wirklich vor welcher Kamera steht?

Geprueft wird, woran die Aussage haengt: eine Antwort zaehlt nur fuer ihre
Runde und ihren Platz, ein verschwundenes Telefon ist offline statt bestaetigt,
und die Probe schaltet nichts.
"""
import json
import socketserver
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guide_server as gs  # noqa: E402
import tally_probe as tp  # noqa: E402
from hilfe import temp_verzeichnis  # noqa: E402

CFG = {"atem_ip": "", "devices": [
    {"id": "cam1", "name": "Kamera 1", "input": 1},
    {"id": "cam2", "name": "Kamera 2", "input": 2},
    {"id": "cam3", "name": "Kamera 3", "input": 3},
    {"id": "cam3b", "name": "Kamera 3 ME 2", "input": 3, "me": 2},
    {"id": "leer", "name": "Ohne Eingang", "input": None},
]}
A, B = "a" * 16, "b" * 16


class DieRunde(unittest.TestCase):
    def setUp(self):
        self.jetzt = 100.0
        self.p = tp.Stellprobe(8.0, uhr=lambda: self.jetzt)

    def start(self, *eingaenge):
        self.p.starten(CFG, list(eingaenge))
        return self.p.stand()["round"]

    def status(self):
        return {p["input"]: p["status"] for p in self.p.stand()["places"]}

    def test_qr_adresse_und_kennung_sind_derselbe_platz(self):
        self.assertEqual(tp.platz_von(CFG, "3"), 3)
        self.assertEqual(tp.platz_von(CFG, "cam3"), 3)
        for fremd in ("x", "", None, 3, "leer"):
            self.assertIsNone(tp.platz_von(CFG, fremd))

    def test_geraete_am_selben_eingang_sind_ein_platz(self):
        self.assertEqual([p["input"] for p in tp.plaetze_aus(CFG)], [1, 2, 3])
        self.assertEqual(tp.plaetze_aus(CFG)[2]["name"], "Kamera 3 / Kamera 3 ME 2")

    def test_die_vier_staende(self):
        r = self.start(1, 2, 3)
        self.assertEqual(self.status(), {1: "offline", 2: "offline", 3: "offline"})
        self.p.melden(r, 1, A)
        self.p.melden(r, 2, A, "wrong")
        self.p.melden(r, 3, A, "ok")
        self.assertEqual(self.status(), {1: "open", 2: "wrong", 3: "ok"})

    def test_ein_lebenszeichen_loescht_die_antwort_nicht(self):
        r = self.start(1)
        self.p.melden(r, 1, A, "ok")
        self.p.melden(r, 1, A)
        self.assertEqual(self.status(), {1: "ok"})

    def test_bestaetigt_und_dann_weg_ist_offline(self):
        r = self.start(1)
        self.p.melden(r, 1, A, "ok")
        self.jetzt += 8.1
        self.assertEqual(self.status(), {1: "offline"})

    def test_ein_falsches_telefon_neben_einem_richtigen_ist_falsch(self):
        r = self.start(1)
        self.p.melden(r, 1, A, "ok")
        self.p.melden(r, 1, B, "wrong")
        self.assertEqual(self.status(), {1: "wrong"})
        self.jetzt += 5
        self.p.melden(r, 1, A)
        self.jetzt += 5
        self.assertEqual(self.status(), {1: "ok"})

    def test_antwort_aus_einer_alten_runde_zaehlt_nicht(self):
        alt = self.start(1)
        neu = self.start(1)
        self.assertNotEqual(alt, neu)
        with self.assertRaises(tp.AlteRunde):
            self.p.melden(alt, 1, A, "ok")
        self.assertEqual(self.status(), {1: "offline"})

    def test_ein_nicht_angefragter_platz_kann_nicht_antworten(self):
        r = self.start(1)
        self.assertIsNone(self.p.anfrage(2))
        with self.assertRaises(tp.AlteRunde):
            self.p.melden(r, 2, A, "ok")

    def test_eine_vergessene_runde_endet(self):
        r = self.start(1)
        self.jetzt += tp.DAUER_S
        self.assertIsNone(self.p.anfrage(1))
        self.assertFalse(self.p.stand()["active"])
        with self.assertRaises(tp.AlteRunde):
            self.p.melden(r, 1, A, "ok")

    def test_jeder_platz_hat_einen_eigenen_code(self):
        self.start(1, 2, 3)
        codes = [p["code"] for p in self.p.stand()["places"]]
        self.assertEqual(len(set(codes)), 3)
        self.assertEqual(self.p.anfrage(2)["code"], codes[1])

    def test_unfug_wird_abgewiesen(self):
        for eingaben in (None, [], "1", [True], ["1"], [99], [0]):
            with self.assertRaises(ValueError):
                self.p.starten(CFG, eingaben)
        r = self.start(1)
        for seite, antwort in ((None, "ok"), ("kurz", "ok"), (A, "ja"), ("<b>" * 5, "ok")):
            with self.assertRaises(ValueError):
                self.p.melden(r, 1, seite, antwort)

    def test_die_zahl_der_seiten_ist_begrenzt(self):
        r = self.start(1)
        for i in range(tp.SEITEN_JE_PLATZ):
            self.p.melden(r, 1, "seite%06d" % i)
        with self.assertRaises(ValueError):
            self.p.melden(r, 1, A)
        self.jetzt += 9
        self.p.melden(r, 1, A)

    def test_das_modul_kann_nichts_schalten(self):
        # Es kennt weder den Befehlskanal zum Mischer noch die Ausgaenge.
        quelle = (ROOT / "tally_probe.py").read_text(encoding="utf-8")
        for wort in ("cmd_channel", "gpiod", "TALLY_OUTPUTS", "import paths", "open("):
            self.assertNotIn(wort, quelle)


class UeberHttp(unittest.TestCase):
    """Der Abnahmetest des Tickets, gegen einen laufenden Server."""

    def setUp(self):
        self._tmp = temp_verzeichnis()
        tmp = Path(self._tmp.__enter__())
        self._alt = {n: getattr(gs, n) for n in
                     ("TALLY_CONFIG_FILE", "ATEM_STATE_FILE", "EVENT_LOG_FILE", "PROBE",
                      "TALLY_OUTPUTS")}
        self._alt_sende = gs.cmd_channel.sende
        gs.TALLY_CONFIG_FILE = tmp / "tally.json"
        gs.ATEM_STATE_FILE = tmp / "atem.json"
        gs.EVENT_LOG_FILE = tmp / "events.log"
        gs.PROBE = tp.Stellprobe(1.0)
        gs.TALLY_CONFIG_FILE.write_text(json.dumps(CFG), encoding="utf-8")
        self.atem(pgm=9)
        self.geschaltet = geschaltet = []

        class Ausgaenge:
            def __getattr__(self, name):
                return lambda *a, **k: geschaltet.append(name)
        gs.TALLY_OUTPUTS = Ausgaenge()
        gs.cmd_channel.sende = lambda *a, **k: geschaltet.append("atem")

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True
        self.srv = Server(("127.0.0.1", 0), gs.Handler)
        self.basis = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for n, v in self._alt.items():
            setattr(gs, n, v)
        gs.cmd_channel.sende = self._alt_sende
        self._tmp.__exit__(None, None, None)

    def atem(self, pgm):
        gs.ATEM_STATE_FILE.write_text(json.dumps(
            {"connected": True, "ts": time.time(), "pgm": {"0": pgm}, "pvw": {}, "aux": {}}),
            encoding="utf-8")

    def ruf(self, pfad, obj=None):
        daten = None if obj is None else json.dumps(obj).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    self.basis + pfad, data=daten), timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode())

    def status(self):
        return {p["input"]: p["status"] for p in self.ruf("/probe/state")[1]["places"]}

    def test_getrennt_falsch_bestaetigt_und_die_verspaetete_antwort(self):
        code, d = self.ruf("/probe/start", {"inputs": [1, 2, 3]})
        self.assertEqual(code, 200, d)
        runde = d["round"]
        # Drei Seiten: zwei ueber den QR-Code, eine ueber die Kennung.
        for seite in ("1", "2", "cam3"):
            self.assertEqual(self.ruf("/tally/state?id=" + seite)[1]["probe"]["round"], runde)
        self.ruf("/probe/answer", {"id": "1", "round": runde, "page": A})
        self.assertEqual(self.status()[1], "open")
        time.sleep(1.2)            # Platz 1 meldet sich nicht mehr
        self.ruf("/probe/answer", {"id": "2", "round": runde, "page": A, "answer": "wrong"})
        self.ruf("/probe/answer", {"id": "cam3", "round": runde, "page": B, "answer": "ok"})
        self.assertEqual(self.status(), {1: "offline", 2: "wrong", 3: "ok"})

        self.ruf("/probe/start", {"inputs": [1, 2, 3]})
        code, d = self.ruf("/probe/answer",
                           {"id": "1", "round": runde, "page": A, "answer": "ok"})
        self.assertEqual(code, 409)
        self.assertEqual(self.status(), {1: "offline", 2: "offline", 3: "offline"})

    def test_der_echte_zustand_laeuft_weiter_und_nichts_wird_geschaltet(self):
        self.ruf("/probe/start", {"inputs": [1]})
        self.assertEqual(self.ruf("/tally/state?id=1")[1]["state"], "safe")
        self.atem(pgm=1)
        self.assertEqual(self.ruf("/tally/state?id=1")[1]["state"], "pgm")
        self.assertEqual(self.ruf("/probe/state")[1]["places"][0]["state"], "pgm")
        self.ruf("/probe/stop", {})
        self.assertNotIn("probe", self.ruf("/tally/state?id=1")[1])
        self.assertEqual(self.geschaltet, [])

    def test_der_strom_bringt_die_anfrage_ohne_auf_den_herzschlag_zu_warten(self):
        with urllib.request.urlopen(self.basis + "/tally/stream?id=1", timeout=5) as r:
            def naechste():
                while True:
                    z = r.readline().decode()
                    if z.startswith("data: "):
                        return json.loads(z[6:])
            self.assertNotIn("probe", naechste())
            los = time.monotonic()
            self.ruf("/probe/start", {"inputs": [1]})
            self.assertIn("probe", naechste())
            self.assertLess(time.monotonic() - los, gs.TALLY_HEARTBEAT_S - 0.5)

    def test_das_protokoll_nennt_nur_zahlen(self):
        r = self.ruf("/probe/start", {"inputs": [1]})[1]["round"]
        self.ruf("/probe/answer", {"id": "1", "round": r, "page": A, "answer": "ok"})
        self.ruf("/probe/stop", {})
        text = gs.EVENT_LOG_FILE.read_text(encoding="utf-8")
        self.assertIn('"ok": 1', text)
        for geheim in (A, r, "Kamera"):
            self.assertNotIn(geheim, text)

    def test_falsche_eingaben_antworten_mit_400(self):
        self.assertEqual(self.ruf("/probe/start", {"inputs": [42]})[0], 400)
        self.assertEqual(self.ruf("/probe/start", [1])[0], 400)
        self.assertFalse(self.ruf("/probe/state")[1]["active"])


if __name__ == "__main__":
    unittest.main()
