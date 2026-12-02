# Betriebsanleitung

Für den Betreiber: befüllen, prüfen, Störungen beheben, sichern.

> ⚠️ Stand 2026-12-02: Geschrieben vor dem Einbau. Die Befehle sind im Simulator bzw. mit Testdaten geprüft, die Handgriffe am Gerät noch nicht. Die Zahlung ist noch simuliert, der Automat darf so nicht öffentlich stehen. Intervalle sind Startwerte, der Feldtest (M4) korrigiert sie.

## 1. Befehle
Alle Befehle laufen auf dem Pi (per SSH) aus `software/`. Einmal je Sitzung:
```bash
cd ~/Verkaufsautomat/software && export PYTHONPATH=src:firmware/esp32:../cad/lib
alias automat='python3 -m vending.core.service_cli'
```

| Befehl | Wirkung |
|---|---|
| `automat overview` | Übersicht: Läuft das Hauptprogramm, was ist kaufbar, Temperaturen, Bestand, letzte Reinigung und Sicherung, letzte 5 Meldungen |
| `automat stock` | Belegung aller Fächer |
| `automat fill 0-3 egg 01.12.2026` | Eier mit Legedatum eintragen |
| `automat fill 4-11 honey` | Honig eintragen |
| `automat empty 5` | Fach als leer eintragen |
| `automat block 5 Glas gesprungen` | Fach sperren, der Grund ist frei wählbar. Leere Fächer werden übergangen |
| `automat unblock 5` | Sperre aufheben, Ware und Legedatum bleiben |
| `automat temps 24` | Temperaturverlauf der letzten 24 Stunden |
| `automat purchases 20` | Die letzten 20 Käufe mit Verlauf und Rückerstattungen |
| `automat cleaned Boden und Fächer` | Reinigung eintragen |

Diese Befehle brauchen keinen ESP32 und gehen auch bei laufendem Automaten. Fächer zählen ab 0: Fach = Ebene × Fächer je Ebene + Sektor. `stock` zeigt die Zuordnung.

`overview` nennt den Grund, wenn ein Produkt nicht kaufbar ist:

| Anzeige | Bedeutung |
|---|---|
| `ok` | kaufbar |
| `empty` | kein Bestand oder alles gesperrt |
| `expired` | alle Eier über der 28-Tage-Frist |
| `climate` | Eier gesperrt: Temperatur außerhalb 10–15 °C oder Fühlerfehler |
| `clock` | Uhr nicht synchron, meist fehlt das Netz |
| `fault` | Automat nicht bereit, der Grund steht in Klammern |

`NOT RUNNING` heißt: Seit über 10 Minuten kam kein Temperatureintrag, das Hauptprogramm läuft also nicht. Die übrigen Zeilen sind dann der letzte bekannte Stand.

## 2. Befüllen
1. Haupttür öffnen. Der Verkauf stoppt, beide LEDs werden rot.
2. Karussell am Handrad drehen, Fächer füllen. Alte Eier herausnehmen.
3. Bestand eintragen (`fill`, `empty`), Legedatum von der Schachtel ablesen. `fill` hebt auch eine Sperre auf.
4. Mit `automat stock` gegen die echten Fächer prüfen. ⚠️ Der Automat glaubt dem Eintrag, er sieht nicht, was im Fach liegt.
5. Haupttür schließen. ⚠️ **Hände weg vom Karussell:** Es macht sofort eine Referenzfahrt. Danach ist der Verkauf frei.

Bleibt die Tür länger als 10 Minuten offen, kommt eine Meldung. Das ist normal.

⚠️ Das MHD von Honig speichert der Automat nicht. Beim Befüllen selbst prüfen.

## 3. Meldungen
Sie kommen per Telegram, sobald der Bot eingerichtet ist (`docs/technik.md`, Abschnitt 7). Alle stehen außerdem im Journal, die letzten 5 in `overview`.

| Meldung | Was tun |
|---|---|
| Ausverkauft | nachfüllen |
| Automat verkauft seit 10 min nicht | Grund steht dabei: Tür, Klappe, 24 V oder ESP32 prüfen |
| Fach … nicht erreicht, gesperrt | Abschnitt 4, Blockade. Danach `unblock` |
| Referenzfahrt gescheitert | Abschnitt 4, Blockade |
| Ebene … gesperrt | Schloss und Klappe dieser Ebene prüfen, dann die Fächer mit `unblock` freigeben |
| Klappe … bleibt offen | Klappe schließen, Klappenkontakt prüfen |
| Automat: ALARM FLAP_FORCED | Eine Klappe ging ohne Freigabe auf. Auf Schäden und fehlende Ware prüfen |
| Automat: SAFE HEARTBEAT | Der ESP32 hörte den Pi nicht mehr und hat abgeschaltet. Bei Wiederholung `journalctl -u vending` ansehen |
| Neustart während der Ausgabe, Fach … gesperrt | Nachsehen, ob die Ware noch da ist: `unblock` oder `empty` |
| Neustart bei offener Klappe | Nachsehen, ob das Fach leer ist. Der Automat hat es als verkauft gebucht |
| Rückerstattung … Cent | Nur zur Information. `automat purchases` zeigt den Grund |
| Rückerstattung abgelehnt, bitte von Hand | Bei PayPal mit der Capture-Nummer aus der Meldung erstatten |
| Order … nicht abfragbar | Bei PayPal prüfen, ob abgebucht wurde, und dann erstatten |
| Eier gesperrt: … °C | Tür, Kühlschrank und Fühler prüfen. Die Sperre endet von selbst, wenn die Temperatur 15 Minuten im Fenster liegt. Im Winter normal |
| Temperaturfühler … liefert keine Werte | Stecker und Leitung prüfen. Luftfühler: Kühlschrank bleibt aus. Eierfühler: Eier sind gesperrt |
| Kühlschrank läuft seit 60 min ohne Ergebnis | Tür dicht? Verflüssiger frei? Sonst Kältekreis defekt |
| Luft fällt schnell, obwohl der Kühlschrank aus sein sollte | Relais klebt vermutlich: Kühlschrank vom Netz trennen, Relais durch eine Elektrofachkraft tauschen lassen |

## 4. Störungen
**Blockade** (`STALL`, `INDEX`, `HOME_FAIL`): Der Automat fährt nicht von selbst wieder an.
1. Haupttür öffnen und nachsehen, was klemmt. Karussell am Handrad einmal ganz drehen.
2. Haupttür schließen. Die Referenzfahrt startet von selbst.
3. Gesperrte Fächer prüfen und mit `unblock` freigeben.

**Notöffnung ohne Strom:** Haupttür mit dem Schlüssel öffnen, Karussell am Handrad drehen, Ware von innen entnehmen. Die Klappen bleiben ohne Strom verriegelt, das ist Absicht. Danach den Bestand mit `empty` nachtragen.

**Nach einem Stromausfall** ist nichts zu tun. Der Pi startet, wartet auf die Uhrzeit aus dem Netz, klärt einen offenen Kauf (im Zweifel Rückerstattung) und macht eine Referenzfahrt. Der Kühlschrank bleibt mindestens 6 Minuten aus. Danach `automat overview` ansehen. ⚠️ Ohne Internet gibt es keine Uhrzeit und keinen Verkauf.

**Karussell von Hand über den Pi fahren:** Der ESP32 gehört immer nur einem Programm.
```bash
sudo systemctl stop vending
automat                      # dann: status, home, next, present 5, quit
sudo systemctl start vending
```
⚠️ Dabei fährt das Karussell auch bei offener Haupttür. Niemand darf hineingreifen. Solange der Dienst steht, ist auch der Kühlschrank aus.

## 5. Reinigung und Wartung

| Wann | Was |
|---|---|
| wöchentlich | `automat overview` ansehen: letzte Sicherung, älteste Eier, Meldungen |
| bei jedem Befüllen | Fächer auf Bruch und Schmutz prüfen |
| monatlich | Fächer und Innenraum reinigen und trocknen, Tauwasserablauf prüfen, danach `automat cleaned …` |
| monatlich | Jede Klappe von Hand ziehen: Sie muss verriegelt sein |
| vierteljährlich | Verflüssiger und Lüftungsöffnungen von Staub und Insekten befreien, Dichtungen und Elektronikbox auf Feuchte prüfen |
| vierteljährlich | Sicherung testen (Abschnitt 6) |
| halbjährlich | Prüftaste des Fehlerstrom-Schutzschalters drücken |

Vor Arbeiten am Verflüssiger den Netzstecker ziehen. Arbeiten an der 230-V-Seite macht nur eine Elektrofachkraft.

## 6. Datensicherung
Jede Nacht um 3:30 Uhr kopiert ein Timer das Journal (Käufe, Bestand, Temperaturen, Ereignisse) auf einen USB-Stick und prüft die Kopie. Die letzten 30 bleiben erhalten.

⚠️ `data/secrets.env` ist **nicht** dabei, Zugangsdaten sollen nicht auf einem Stick liegen. Nach einem Ausfall der SD-Karte trägst du sie neu ein.

⚠️ Eine fehlgeschlagene Sicherung löst keine Telegram-Meldung aus (F8). Sie fällt in `overview` auf, wenn das Datum alt ist.

**Einrichten** (einmalig, Stick als FAT32 mit dem Namen `BACKUP`):
```bash
sudo mkdir -p /mnt/backup
echo 'LABEL=BACKUP /mnt/backup vfat nofail,noatime,uid=1000,umask=077 0 0' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount /mnt/backup
sudo cp systemd/vending-backup.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now vending-backup.timer
sudo systemctl start vending-backup && automat overview       # erste Sicherung sofort
```
Ist der Stick nicht eingehängt, bricht die Sicherung mit einem Fehler ab, statt auf die SD-Karte zu schreiben. Log: `journalctl -u vending-backup`.

**Testen:** `python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('SELECT * FROM stock').fetchall())" /mnt/backup/journal-test-JJJJ-MM-TT.sqlite` zeigt den Bestand aus der Sicherung.

**Zurückspielen:**
```bash
sudo systemctl stop vending
mkdir -p ../data/alt && mv ../data/journal-test.sqlite* ../data/alt/      # auch -wal und -shm
cp /mnt/backup/journal-test-JJJJ-MM-TT.sqlite ../data/journal-test.sqlite
automat stock                # mit den echten Fächern vergleichen, fill und empty
sudo systemctl start vending
```
⚠️ Der Bestand ist dann so alt wie die Sicherung. Vor dem Start unbedingt abgleichen, sonst verkauft der Automat leere Fächer. Käufe seit der Sicherung stehen nur noch bei PayPal.
