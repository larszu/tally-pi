# PROJECT_CONTEXT – tally-pi
Stand 2026-12-16 · erzeugt aus Issues, PRs, Doku, git log, Memory (keine Chats) · Verifikationsstatus je Punkt: getestet / nur gebaut / unklar

## Zweck, Zielgruppe, Reife, Version
- ATEM-Tally-Lampen, Browser-Tally und GPIO-Trigger-Taster auf einem Raspberry Pi neben Bitfocus Companion; läuft auch auf macOS und Windows (GPIO dort über ein Numato-USB-Modul); eine Weboberfläche, Python nur Standardbibliothek, kein Cloud-Dienst, kein Build-Schritt (README).
- Funktionen je Kamera/Quelle: Browser-Tally (QR, rot PGM, grün PVW), Tally-Lampe (GPIO-Ausgang), Trigger-Taster (ATEM Aux/PGM/PVW oder Companion-Taste); dazu Stage-Cue, Live-Diagnose, Burst-Tracker für verrauschte Eingänge (README).
- Zielgruppe: Lars' eigene Veranstaltungstechnik und Kunden mit ATEM-Anlagen; Oberflächensprache Deutsch (README).
- Reife: Version 0.x, Lizenz proprietär (Copyright Lars Zumpe, "Alle Rechte vorbehalten") trotz öffentlichem Repo (LICENSE, PR #6). 126 Commits.
- Version: neuestes Release v0.2.0 (2026-09-30), davor v0.1.1, v0.1.0, v0.0.1 (gh release list). Seitdem nur Doku-Commits auf main (Lizenz-Kontakt 2026-12-14, README PR #31 2026-12-15); kein neuer Tag.
- Schnittstellen: tally.json unter /opt/pi-guide, Zustand unter /run/pi-guide, systemd-Units pi-guide, pi-atem-watcher, pi-gpio-watcher, pi-numato-watcher, pi-status (README).

## Entscheidungen (Datum, Quelle, wer: Nutzer/KI)
- 2026-08-18: Umbenennung zu tally-pi, Kundenmarke entfernt (PR #4).
- 2026-09-03: proprietäre Lizenz statt offener Lizenz (PR #6, LICENSE; Nutzer).
- 2026-09-04: Post auf /tally-config darf die Verdrahtung nicht löschen (PR #8, Bugfix).
- 2026-09-06: Browser-Tally zeigt nie rot/grün/schwarz ohne Beleg; bei Verbindungsverlust bernsteinfarbene Seite mit Klartext (PR #10).
- 2026-09-06: Stage-Cue (/cue, /cue/display), Nachricht läuft nach 120 s (max 900 s) ab (PR #11, README).
- 2026-09-07: Setup-Oberfläche auf die Markenpalette ADR-007 (PR #12).
- 2026-09-08: ein Pin darf nur einer Funktion gehören; eine Umrechnung "Lampe an" auf "Pin tief" (PR #14, #15).
- 2026-09-16: native Funktion auf Mac/Windows mit Numato-USB-GPIO, Release baut Mac/Windows-Pakete (PR #22, #23, #24).
- 2026-09-26/28: Projektseite auf Brand Guide 2.0; Elektrik-Doku mit Treiberart je Ausgang und vier Schaltplänen (PR #26, #27; Memory: tally-pi-elektrik-befund).
- 2026-09-28: Zielbild "universelles Tally-Interface" mit isoliertem I/O-HAT statt weiterer Software-Filter (Memory: tally-pi-elektrik-befund; Nutzer-Ziel, Umsetzung offen).
- 2026-12-15: README auf Ist-Stand verkürzt, Demo-Link entfernt, Beispiel-IPs aus 192.0.2.0/24, "Where this is going" durch "Scope" ersetzt (PR #31).
- Entwicklungsansatz: Tests und Tally-Entscheidung gesichert durch 46 Tests ATEM-Paketlayout (PR #7); Lampe/Polarität zentral (PR #14).

## Abgelehnt oder verworfen (mit Grund)
- Zukunftstabelle "Where this is going" (Vergleich mit TallyMan): durch kurzen Scope-Abschnitt ersetzt (PR #28 eingeführt, PR #31 entfernt).
- Demo-Link im README: entfernt, weil GitHub Pages laut PR #31 im Repo nicht aktiv ist (siehe Widersprüche).
- Software-Filter gegen Störungen als Dauerlösung: Hardware-Isolation ist das Ziel (Memory: tally-pi-elektrik-befund).
- Remote-Zugang durch tally-pi selbst: bewusst keiner, VPN/Tunnel liegt beim Betreiber (README).

## Bekannte Bugs und Grenzen
- Elektrisch nackt: Pi-GPIO 3,3 V, 4 mA (Pi 5) ohne Isolation; große Lasten nur über Relais/Optokoppler/Treiber (README, Memory: tally-pi-elektrik-befund, Stand 2026-09-28).
- Numato 32-Kanal: nur Kanäle 8-15 mit 25 mA, andere 2 mA; Eingänge brauchen externen 4,7-kOhm-Pull-up (README).
- OLED-Statusanzeige nur Pi (I2C) (README).
- macOS-Build nur ad-hoc signiert, erster Start über Rechtsklick Öffnen (README).
- Windows-CI-Test `test_der_leser_sieht_nie_ein_fragment` (WinError 5 beim Rename in paths.atomic_write_json) flackert auch auf main (Memory: tally-pi-elektrik-befund, 2026-09-28; seitdem unbelegt, ob behoben).
- Issue #2 (geschlossen, Titel "??"): Interface stabil nur mit pi-tally-out; Verdacht Überlast mit Buttons; Burst-Tracker kompensiert 500-1000 Flanken je Druck in Software (Issue #2, Memory).
- Browser-Tally nur im lokalen Netz (README).

## Verifikationsstand je Kernfunktion
| Funktion | Stand | Beleg |
|---|---|---|
| ATEM-UDP-Client (Port 9910) und Tally-Entscheidung | getestet (Unit-Tests) | tests/test_atem_protocol.py, test_tally_state.py, PR #7 |
| Browser-Tally mit Verbindungsverlust | getestet (Unit) | tests/test_tally_page.py, PR #10 |
| Burst-Tracker, Pin-Konflikte, Lampenpolarität | getestet (Unit) | tests/test_burst_tracker.py, test_pin_konflikte.py, test_lampen_polaritaet.py |
| Stage-Cue | getestet (Unit) | tests/test_cue.py |
| Numato-USB (Mac/Windows) | getestet in Software; echte Hardware unbelegt | tests/test_numato_*.py, PR #22/#23 |
| Lokaler Start (Mac/Windows/Linux) | getestet | tests/test_lokaler_start.py, PR #20 |
| Pi-Installation (bootstrap.sh), systemd, Kiosk | nur gebaut; Pi-Hardwaretest in Repo nicht belegt | README, bootstrap.sh |
| Echte GPIO-Lampen/Taster am Pi | unklar (Elektrik-Befund offen) | Memory: tally-pi-elektrik-befund |
| Hardware-Doku/Schaltpläne | geprüft nur durch Test auf Vorhandensein | tests/test_hardware_doku.py, PR #27 |
| CI "verify" (Ubuntu, macOS, Windows) | grün auf main (2026-12-15) | gh run list |
| Release-Build Mac/Windows | gebaut, v0.2.0 | gh release list, PR #23 |

## Abhängigkeiten zu anderen LZ-Repos
- lz-camera-bridge: Tally komplett inkl. TSL-Ausgaben in der Bridge (Memory: tally-vollstaendig-in-der-bridge); `scripts/build-site.py` byte-gleich mit camera-bridge, intercom, media-station (Issue #29).
- lz-media-station: `scripts/actions_node_runtime.py` gleich (Issue #29).
- Brand-Guide 2.0 / lzm-brand für Projektseite (PR #26).
- Extern: Bitfocus Companion (HTTP-API), Raspberry Pi OS (README).

## Offene Punkte (Issues)
- #30 Isolierter GPIO-Ausgang: Optokoppler und Companion-GPIO (Zielbild isoliertes I/O-HAT, Recherchelinks).
- #29 ATEM-Python als eigenes Paket; Build-Skripte aus gemeinsamer Vorlage statt Kopien.
- Aus Memory: isoliertes I/O-HAT einplanen (Opto-Eingänge 3-30 V, Relais/SSR-Ausgänge, TVS); Belegung nach BMD-DB25 (Memory: tally-pi-elektrik-befund).

## Widersprüche Doku/Code
- Repo-Homepage zeigt auf https://larszu.github.io/tally-pi/, PR #31 schreibt aber "GitHub Pages ist im Repo derzeit nicht aktiv"; zugleich laufen "Deploy Web (GitHub Pages)"-Workflows erfolgreich (gh repo view, PR #31, gh run list). Zustand der Seite unbelegt.
- Repo ist öffentlich, die Lizenz aber proprietär ("Other"), README zeigt Installation per `curl … | sudo bash` aus main (LICENSE, README). Kein Fehler, aber Spannung zwischen Sichtbarkeit und Rechten.
- Memory (2026-09-28) nennt den Docstring "open-drain", Code setze push-pull; README (2026-12-15) beschreibt: Pegel LOW open-drain, HIGH push-pull. Aktueller Code nicht geprüft, Doku inzwischen angepasst.
