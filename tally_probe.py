#!/usr/bin/env python3
"""
Die Stellprobe: sieht an jeder Kamera jemand die richtige Tally-Seite?

Die Regie startet eine Pruefrunde, jede offene Tally-Seite zeigt eine als
TEST markierte Anfrage, und der Mensch davor bestaetigt den Platz oder meldet
„falsche Kamera". Eine stehende Verbindung allein beantwortet das nicht.

Drei Regeln, an denen die Aussage haengt:

  * EIN PLATZ IST EIN MISCHER-EINGANG. Der QR-Code oeffnet `/tally/3`, die
    Geraete-Kennung `/tally/cam3` — beides ist dieselbe Kamera.
  * EINE ANTWORT GILT NUR FUER IHRE RUNDE. Jede Runde hat eine eigene
    Zufallskennung; was mit einer alten kommt, wird abgewiesen.
  * GEZAEHLT WIRD, WER JETZT DA IST. Jede Seite meldet sich, solange sie zu
    sehen ist. Bleibt sie aus, ist der Platz offline — auch wenn er vorher
    bestaetigt war.

Alles steht im Arbeitsspeicher und verschwindet mit der Runde: keine Namen von
Personen, keine Kennung, die ein Telefon wiedererkennt. Dieses Modul kennt
weder den Mischer noch GPIO und kann deshalb auch nichts schalten.
"""
import re
import secrets
import threading
import time

#: Eine vergessene Runde raeumt sich selbst weg, statt in der Sendung zu stehen.
DAUER_S = 600
#: Mehr offene Seiten je Kamera gibt es im Betrieb nicht; die Grenze haelt
#: einen wild gewordenen Absender aus dem Speicher.
SEITEN_JE_PLATZ = 20

ANTWORTEN = (None, "ok", "wrong")
SEITE_RE = re.compile(r"^[a-z0-9]{8,40}$")


class AlteRunde(Exception):
    """Die Meldung gehoert zu keiner laufenden Runde."""


def platz_von(cfg, seiten_id):
    """Zu welchem Mischer-Eingang gehoert `/tally/<seiten_id>`?"""
    if not isinstance(seiten_id, str):
        return None
    for d in cfg.get("devices") or []:
        if d.get("id") == seiten_id:
            return d["input"] if _ist_eingang(d.get("input")) else None
    if re.match(r"^[0-9]{1,5}$", seiten_id):
        return int(seiten_id)
    return None


def plaetze_aus(cfg):
    """Die Kameraplaetze der Konfiguration, je Eingang einmal."""
    namen = {}
    for d in cfg.get("devices") or []:
        eingang = d.get("input")
        if not _ist_eingang(eingang):
            continue
        name = str(d.get("name") or d.get("id") or "Eingang %d" % eingang)
        liste = namen.setdefault(eingang, [])
        if name not in liste:
            liste.append(name)
    return [{"input": e, "name": " / ".join(n)} for e, n in sorted(namen.items())]


def _ist_eingang(wert):
    return isinstance(wert, int) and not isinstance(wert, bool) and wert > 0


class Stellprobe:
    def __init__(self, stale_s, uhr=time.monotonic):
        self._stale_s = stale_s
        self._uhr = uhr
        self._lock = threading.Lock()
        self._runde = None

    def _laufende(self):
        r = self._runde
        if r and self._uhr() - r["start"] >= DAUER_S:
            r = self._runde = None
        return r

    def starten(self, cfg, eingaenge):
        """Neue Runde. Eine laufende endet damit, samt ihren Antworten."""
        if not isinstance(eingaenge, list) or not eingaenge:
            raise ValueError("Mindestens einen Kameraplatz auswählen.")
        gewuenscht = set()
        for e in eingaenge:
            if not _ist_eingang(e):
                raise ValueError("Ungültiger Kameraplatz.")
            gewuenscht.add(e)
        plaetze = [p for p in plaetze_aus(cfg) if p["input"] in gewuenscht]
        if len(plaetze) != len(gewuenscht):
            raise ValueError("Ein Kameraplatz ist nicht mehr eingerichtet.")
        codes = secrets.SystemRandom().sample(range(100, 1000), len(plaetze))
        with self._lock:
            self._runde = {
                "id": secrets.token_hex(8), "start": self._uhr(),
                "plaetze": {p["input"]: {"name": p["name"], "code": str(c), "seiten": {}}
                            for p, c in zip(plaetze, codes)},
            }

    def beenden(self):
        with self._lock:
            self._runde = None

    def anfrage(self, eingang):
        """Was eine Tally-Seite dieses Eingangs zeigen soll, sonst None."""
        with self._lock:
            r = self._laufende()
            p = r and r["plaetze"].get(eingang)
            if not p:
                return None
            return {"round": r["id"], "name": p["name"], "input": eingang, "code": p["code"]}

    def melden(self, runde, eingang, seite, antwort=None):
        """Lebenszeichen einer Seite, mit oder ohne Antwort.

        Ein Lebenszeichen ohne Antwort laesst eine frueher gegebene stehen.
        """
        if antwort not in ANTWORTEN:
            raise ValueError("answer must be 'ok', 'wrong' or missing")
        if not isinstance(seite, str) or not SEITE_RE.match(seite):
            raise ValueError("bad page")
        with self._lock:
            r = self._laufende()
            if not r or runde != r["id"] or eingang not in r["plaetze"]:
                raise AlteRunde()
            seiten = r["plaetze"][eingang]["seiten"]
            if seite not in seiten:
                for alt in [s for s, v in seiten.items() if not self._da(v)]:
                    del seiten[alt]
                if len(seiten) >= SEITEN_JE_PLATZ:
                    raise ValueError("too many pages")
                seiten[seite] = {"antwort": None, "gesehen": 0.0}
            seiten[seite]["gesehen"] = self._uhr()
            if antwort is not None:
                seiten[seite]["antwort"] = antwort

    def _da(self, seite):
        return self._uhr() - seite["gesehen"] <= self._stale_s

    def _stand(self, platz):
        antworten = [s["antwort"] for s in platz["seiten"].values() if self._da(s)]
        if not antworten:
            return "offline"
        # „Falsch" gewinnt gegen „bestaetigt": zwei Telefone an einem Platz,
        # eins davon falsch, ist ein Fehler und kein halber Erfolg.
        if "wrong" in antworten:
            return "wrong"
        return "ok" if "ok" in antworten else "open"

    def stand(self):
        with self._lock:
            r = self._laufende()
            if not r:
                return {"active": False, "places": []}
            return {
                "active": True, "round": r["id"],
                "remaining_s": int(DAUER_S - (self._uhr() - r["start"])),
                "places": [{"input": e, "name": p["name"], "code": p["code"],
                            "status": self._stand(p)}
                           for e, p in r["plaetze"].items()],
            }
