# CLAUDE.md – Verkaufsautomat Wachteleier & Honig

## Projektkontext
- Grundgerät ist ein **gebrauchter Kühlschrank**. Der Kältekreis bleibt unangetastet. Außen kommt eine Holzverkleidung mit XPS-Dämmung, die Originaltür wird durch eine **eigene Tür** mit 3 Ausgabeklappen ersetzt.
- Innen sitzt ein **Karussell mit 3 Ebenen** auf einer Welle mit einem Antrieb. Die Sektoren sind universal und nehmen entweder 1 Wachteleier-Schachtel oder 1 Glas Honig à 500 g auf. Ziel sind 10–20 Positionen, realistisch ca. 12 bei Ø ≈ 400 mm (Rechner mit den aktuellen Maßen: 403 mm, `cad/lib/geometry.py`).
- **Ablauf:** Taster A (Eier) oder B (Honig), der Pi wählt den Sektor (Eier: ältestes Legedatum zuerst) → PayPal-QR (Orders API v2) → Zahlung freigegeben → Karussell dreht den Sektor vor die Klappe → **dann** Capture → nur die passende Klappe wird entriegelt.
- **Temperatur:** Der Pi regelt den Innenraum auf **10–15 °C** über ein Relais vor dem Kühlschrank. Bei Temperatur außerhalb des Fensters, Sensorfehler oder ab dem 28. Tag nach dem Legen (§ 22 Abs. 3 Tier-LMHV) wird der Eierverkauf gesperrt. Im Winter ist die Kühlung aus und es gibt nur Honig.
- **Hardware:** Raspberry Pi 3B (Logik, UI, Netz), dazu ESP32 (klassisch, WROOM-32) mit MicroPython als Motion-/I/O-Coprozessor, per USB am Pi (CP2102 → UART0, `/dev/esp32`). Der Pi flasht ihn selbst über USB (ADR 0007, ADR 0012). Die Software läuft mit dem System-Python direkt im Projektordner, ohne Docker und ohne venv (ADR 0010). Schrittmotor mit selbsthemmendem Schneckengetriebe und TMC2209. Hall-Sensoren für Home und Index. Fail-secure-Schlösser, Reed-Kontakte, DS18B20-Fühler.
- **Bedienung (ADR 0011):** 3 Edelstahltaster: A = Eier, B = Honig, Abbruch. A und B mit Zweifarb-LED (grün = kaufbar, rot = leer oder gesperrt, blinkend = Kauf läuft, aus = außer Betrieb). Kleines Display (3,5–5″) nur für Auswahl, Preis, QR und Countdown. Der Betreiber arbeitet über die Kommandozeile (`service_cli`), eine Web-UI ist zurückgestellt (optional nach M4).
- Beide Produkte stammen aus **eigener Erzeugung** (Direktvermarktung).
- Plan und Begründungen: `docs/technik.md` (technischer Gesamtplan), `docs/milestones.md`, `docs/adr/`. Die `README.md` ist ein Überblick mit technischen Eckdaten, ehrlichem Stand und bekannten Risiken (nichts glattziehen). Details stehen in `docs/technik.md`. Rechtliches: `docs/legal.md`.

## Sicherheitsregeln (nicht verhandelbar)
1. **Keine Capture vor verifizierter Positionierung.** Erst fahren und den Index prüfen, dann `capture`, dann entriegeln.
2. **Schlösser sind fail-secure.** Die Software darf nie annehmen, dass „stromlos = offen“ gilt. Jede Entriegelung ist zeitlich begrenzt.
3. **Journal vor Aktion:** Jeder Zustandswechsel eines Kaufs wird in SQLite geschrieben, *bevor* die Aktion ausgeführt wird. Die Recovery beim Boot liest dieses Journal.
4. **Im Zweifel zugunsten des Kunden:** Bezahlt, aber nicht nachweislich ausgegeben, heißt Rückerstattung plus Meldung an den Betreiber.
5. Verkauf ist nur möglich bei synchronisierter Uhrzeit, referenziertem Karussell, 24 V im Fenster (ESP32 misst `v24`, `MotionService.ready()` prüft) und ohne aktiven Fehler.
6. Die 230-V-Seite wird nur dokumentiert. Die Abnahme macht eine Elektrofachkraft. Netz- und Kleinspannung liegen in getrennten Gehäusen.

## Konventionen
- **Sprache:** Code, Bezeichner, Commits und Docstrings auf Englisch, Doku in `docs/` auf Deutsch.
- **Einheiten:** Längen in mm, Winkel im Code in Grad (Suffix `_deg`), Temperaturen in °C, Geld in **Cent als int** (nie float).
- **Parameter:** Alle Maße stehen in `cad/params/params.json`. Weder CAD-Makros noch Software haben hartkodierte Maße. Die Software liest die Sektorzahl aus der Konfiguration.
- **Hardware nur über HAL:** `vending.hal.interfaces`. Jede HAL hat einen Simulator (`vending.hal.sim`), die Tests laufen ohne Hardware.
- **Laufzeit (ADR 0010):** System-Python, Abhängigkeiten nur aus apt (`python3-serial`, `gpiod`, ab M2 `python3-pygame`, `python3-segno`), `esptool`, `mpremote` und `ruff` per pipx (esptool: apt-Paket ohne ESP32-Stub, ADR 0012). Kein Docker, keine venv, keine neuen pip-Abhängigkeiten. Aufruf aus `software/` mit `PYTHONPATH=src:firmware/esp32:../cad/lib`, Daten in `data/` der Repo-Wurzel (von `software/` aus `../data`). Seriell `/dev/esp32` (udev-Symlink, ADR 0012).
- **Tests:** `unittest`-kompatibel (stdlib, damit sie ohne pip auf dem Pi laufen), pytest als Runner erlaubt. Jede Änderung an Zahlung oder Zustandsmaschine braucht einen Simulator-Test.
- **Python:** ≥ 3.11, Typannotationen, `ruff` für Stil und Lint. Möglichst wenige Abhängigkeiten.
- **ESP32-Firmware** (`software/firmware/esp32`): MicroPython. Die Logik liegt in reinen Modulen ohne `machine`-Import, damit sie unter CPython testbar ist. MicroPython kann weniger als CPython (z. B. kein `Exception.__init__(self, …)`), Änderungen deshalb immer auch am Gerät prüfen. `main.py` darf nichts mit `print` ausgeben, weil UART0 gleichzeitig Protokoll, REPL und Bootloader ist. Strapping-Pins sind tabu (`electronics/pinout.md`).
- **Protokoll Pi↔ESP32:** Zeilenbasiert, ASCII, `CMD arg…\n` → `OK …` / `ERR code …` / asynchron `EVT …`. Spezifiziert in `docs/protocol-esp32.md`.
- **Secrets** (PayPal Client-ID und Secret) liegen nur in `data/secrets.env` in der Repo-Wurzel (gitignored, `chmod 600`), niemals im Repo.
- **ADRs:** Neue Architekturentscheidungen kommen als `docs/adr/NNNN-titel.md` (Kontext, Entscheidung, Alternativen, Folgen).
- **Risiken und abweichende Meinungen** werden in der Doku mit ⚠️ bzw. 🔶 markiert.

## Skill-Pflicht
Vor jeder Aufgabe prüfen, ob ein vorhandener Skill (Projekt, Plugin oder eingebaut) dazu passt. **Wenn es einen gibt, muss er verwendet werden**: per Skill-Tool aufrufen, bevor die Arbeit beginnt. Nur wenn keiner passt, wird ohne Skill gearbeitet. Bei Konflikten gehen die Sicherheitsregeln und Konventionen dieser Datei vor.

| Aufgabe | Skill |
|---|---|
| Fragen zu Code, Architektur oder Dateibezügen | `graphify` (zuerst `graphify query`), nach Codeänderungen `graphify update .` |
| Code schreiben, ändern, refaktorieren | `ponytail` (per Hook aktiv) |
| Review einer Änderung oder vor einem Commit | `ponytail-review` (Pflicht bei Zahlung, Zustandsmaschine, Journal, Protokoll), für Sicherheitsthemen zusätzlich `security-review` |
| Repo-Audit, Meilenstein-Abschluss | `ponytail-audit` und `ponytail-debt` |
| Modulstruktur verbessern | `improve-codebase-architecture` (mit Angabe des Bereichs) |
| Vereinfachen ohne Bugsuche | `simplify` |
| Diagramme, Charts, Berichtsseiten | `dataviz`, `artifact-design` bzw. `artifact-diagramming` |
| Claude-Code-Einstellungen, Hooks, Berechtigungen | `update-config` |
| Kein passender Skill vorhanden, aber die Aufgabe kommt öfter vor | `find-skills` (suchen, prüfen, dann den Nutzer fragen) |

In der Antwort kurz nennen, welcher Skill benutzt wurde. Wenn keiner passte, ebenfalls kurz sagen.

## Arbeitsweise (ponytail)
Das Plugin `ponytail@ponytail` ist auf Projektebene aktiv (`.claude/settings.json`, Modus `full`). Es gilt: die kleinste vollständige Änderung, stdlib zuerst, kein Code „für später“.
- **Vorrang:** Die Sicherheitsregeln oben stehen über ponytail. Journal-Schreibvorgänge, Zeitlimits für Entriegelungen, Recovery, Rückerstattung, Index-Prüfung und Plausibilitätsprüfungen der Sensoren sind niemals „überflüssiger Code“ und werden nicht weggekürzt.
- **HAL ist kein YAGNI:** Jede HAL-Schnittstelle hat zwei Implementierungen (Hardware und Simulator). Diese Abstraktion bleibt bestehen.
- **Abkürzungen kennzeichnen:** Eine bewusste Vereinfachung mit bekannter Grenze bekommt einen Code-Kommentar `# shortcut: <limit>, <when to upgrade>` (auf Englisch, wie der Code). `/ponytail-debt` sammelt diese Kommentare.
- **Review:** Vor jedem Commit, der Zahlung, Zustandsmaschine, Journal oder ESP32-Protokoll berührt, läuft `/ponytail-review`. Es ersetzt nicht den Pflicht-Simulatortest.
- **Meilenstein-Abschluss:** `/ponytail-audit` für das ganze Repo und `/ponytail-debt`. Das Ergebnis kommt als offene Punkte in `docs/milestones.md`.
- **Architektur:** `/improve-codebase-architecture` (Projekt-Skill) nur gezielt aufrufen, mit Angabe des Bereichs.

## Kommandos
```bash
python3 cad/lib/geometry.py [--params cad/params/params.json]     # Sektorrechner
freecadcmd cad/macros/carousel.py                                  # (FreeCAD nötig) erzeugt cad/out/carousel.FCStd/.step
sudo apt install python3-serial gpiod curl pipx && pipx install esptool mpremote ruff   # einmalig (ADR 0010)
cd software && export PYTHONPATH=src:firmware/esp32:../cad/lib    # für alle folgenden Befehle
python3 -m unittest discover -s tests -v                          # Tests (tests/_paths.py setzt den Pfad auch selbst)
python3 -m unittest discover -s tests -k test_home_offset         # einzelner Test
python3 -m vending.core.app --sim                                 # Hauptprogramm, alles simuliert
python3 -m vending.core.service_cli --sim
python3 -m vending.core.service_cli --port /dev/esp32             # echte Hardware
ruff check .
firmware/esp32/flash.sh                                           # ESP32 komplett neu flashen
```

## Architektur (dateiübergreifend)
- **Eine Firmware-Logik, zwei Laufzeiten:** `firmware/esp32/carousel_fw/` (`machine_logic.Machine`, `protocol.Dispatcher`) läuft auf dem ESP32 *und* im Simulator. `vending.hal.sim` importiert genau diesen Code: `FakeMechanics` ersetzt die Pins, `SimTransport` speist Zeilen direkt in den `Dispatcher`. Tests und `--sim` prüfen damit die echte Firmware samt Protokoll. Nur `firmware/esp32/main.py` (Pins, WDT, stdin-Protokoll, Schrittschleife) und `flash.sh` ist hardwaregebunden und ungetestet.
- **Kette:** `core.service_cli` → `core.motion_service.MotionService` (Position → Ebene/Sektor, Keepalive-Thread) → `hal.esp32.Esp32Carousel` (Zeilenprotokoll, sammelt `EVT`) → `SerialTransport` (UART) oder `SimTransport`.
- **Konfiguration:** `vending.config.load()` leitet `MachineConfig` aus `cad/params/params.json` ab. `MotionService.connect()` schickt nach jedem (Re)Connect alle Werte als `CFG` an den ESP32, denn der startet nach einem Reset mit Defaults.
- **Kauf:** `core.purchase.PurchaseMachine` (`tick()`-gesteuert, ein Thread) → `core.journal.Journal` (SQLite: Käufe, Bestand, Ereignisse), `MotionService`, `payment.PaymentProvider` (bisher nur `payment.sim.SimPayment`, PayPal ist zurückgestellt). Ein offener Kauf wird nach dem Start zuerst geklärt, ohne Capture und ohne Entriegeln. `tests/test_purchase.py` simuliert Strom-, Netz- und Prozessausfall.
- **Hauptprogramm:** `core.app.App.step()` ist die einzige Schleife: `PurchaseMachine.tick()`, Karussell-Aufsicht (Konfiguration, Referenzfahrt, Sperre nach Blockade bis zum Öffnen der Haupttür), Taster und LEDs (`hal.gpio.GpioPanel` / `hal.sim.SimPanel`), Anzeige (`ui.View` → `ui.display.Screen`). Jede Änderung der Kaufbarkeit steht als Ereignis `SALE` im Journal, daraus liest `service_cli overview` den Zustand ohne ESP32. `core.notify` enthält Telegram und `sd_notify`. Zahlung simuliert, Journal `data/journal-test.sqlite`.
- **Klima:** `climate.Climate.tick()` läuft in derselben Schleife (Kühlschrank, Boxheizung, Eier-Sperre, Alarme, Temperaturlog). Fühler liest `hal.w1.W1Thermometers` in einem Thread, weil eine Messung blockiert. Werte und Fühler-IDs unter `climate` in `params.json`.
- **Betreiber-Befehle** (`service_cli.run_operator`: `overview`, `stock`, `fill`, `block`, `backup` …) lesen und schreiben nur das Journal, auch neben dem laufenden Dienst. Anleitung: `docs/betrieb.md`.
- **Der echte PayPal-Client fehlt noch.**

## Stand
- M0 (Gerüst) ist erledigt. M1 (Karussell-Prototyp) läuft: Geometrierechner, Karussell-Makro, HAL, Simulator, ESP32-Firmware (Protokoll v2 läuft auf dem Gerät, 2026-12-02, aber ohne Motor, Sensoren und Schlösser) und Service-CLI.
- Umgebung: Git ist eingerichtet (Branch `main`, Remote `origin` = `git@github-verkaufsautomat:0JochenSp0/Verkaufsautomat.git`). Der SSH-Alias `github-verkaufsautomat` in `~/.ssh/config` nutzt den Deploy-Key `~/.ssh/verkaufsautomat_deploy` mit Schreibrecht. GitHub-CLI `gh` liegt in `~/.local/bin` (Release-Binary, Update manuell, nicht eingeloggt). Docker ist abgeschafft (ADR 0010). Ob `python3-serial`, pipx, `esptool`, `mpremote` und `ruff` schon installiert sind, mit `which`/`python3 -c 'import serial'` prüfen, die Installation macht der Nutzer selbst. FreeCAD fehlt.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- When graphify-out/graph.json exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. Read raw files only for lines the graph or an earlier read already located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. When the answer is under a Markdown heading, `graphify section "<heading>"` prints that section's text, so the .md need not be opened. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- A committed graphify-out/graph.json is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.
