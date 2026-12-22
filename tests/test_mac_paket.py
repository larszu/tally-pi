"""Das Mac-Programm bis v0.2.0 startete nicht. Woran es lag, bleibt hier fest."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class DasPaketStartet(unittest.TestCase):
    def test_keine_ausdrueckliche_ad_hoc_identitaet(self):
        # Jede genannte Identitaet, auch "-", schaltet bei PyInstaller die
        # Hardened Runtime ein. Ohne Team-ID laedt sie die Python-Bibliothek
        # nicht.
        spec = (ROOT / "tally-pi-local.spec").read_text(encoding="utf-8")
        self.assertRegex(spec, r"(?m)^codesign = None$")
        self.assertIn("codesign_identity=codesign", spec)

    def test_der_bau_startet_was_er_gebaut_hat(self):
        # Vor dem Packen: ein Zip, das niemand starten kann, soll gar nicht
        # erst entstehen.
        bau = (ROOT / "scripts" / "build-local.py").read_text(encoding="utf-8")
        probe = re.search(r"subprocess\.run\(\[str\(programm\), \"--help\"\]", bau)
        self.assertTrue(probe)
        self.assertLess(probe.start(), bau.index("shutil.make_archive("))


if __name__ == "__main__":
    unittest.main()
