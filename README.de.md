# voto-sort

[English](README.md) · Deutsch · [Polski](README.pl.md) · [Slovenčina](README.sk.md)

Deine Handyfotos, wieder in der Reihenfolge, in der du sie gemacht hast.

macOS · Linux · Windows · eine Datei · keine Abhängigkeiten &nbsp; [![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

<img src="docs/scan.svg" alt="voto-sort liest einen Ordner: Laufwerksprüfung, Fortschrittsbalken, Fotos pro Jahr">

Vom Handy auf den Laptop, vom Laptop auf die Festplatte, und am Ende trägt jedes Foto das Datum der Kopie.
Das echte Datum steckt aber noch in jeder Datei. voto-sort liest es aus und sortiert danach:

```
IMG_4812.JPG     →  2015/2015-04-26 161220 IMG_4812.JPG
IMG_1056.jpeg    →  2023/2023-07-02 to 07-04 Lisbon, Portugal/2023-07-04 143000 IMG_1056.jpeg
3f2a…-wa.jpeg    →  unknown-date/3f2a…-wa.jpeg
```

## Sortieren nach

| | |
|---|---|
| Jahr | `2023/…` |
| Jahr und Monat | `2023/05 May/…` |
| Ereignis | `2023/2023-07-02 to 07-04 Lisbon, Portugal/…` |
| Ort | `2023/Lisbon/…` |
| Nur umbenennen | Datum im Namen, keine neuen Ordner |

Screenshots und Videos können eigene Ordner bekommen, exakte Duplikate kommen zur Seite.
Ortsnamen kommen von OpenStreetMap, und nur, wenn du zustimmst.

<img src="docs/sort.svg" alt="voto-sort plant, zeigt eine Vorschau, sortiert und prüft">

## Ordner zusammenführen

Einen Ordner pro altem Handy? Führ sie zu einem zusammen:

```bash
voto-sort -m "/Volumes/MY DRIVE/iphone5" "/Volumes/MY DRIVE/iphone11" "/Volumes/MY DRIVE/latest"
```

Alles darin, auch Unterordner, landet in einem sortierten Ordner: einem neuen `Photos` daneben,
einem der Ordner oder einem Namen deiner Wahl (`--into ORDNER`). Kopien, die in mehreren Ordnern liegen, kommen nach `Duplicates/`.
Die geleerten Ordner werden am Ende entfernt. Alles andere bleibt, wie es ist.

## Sicher

- Nur Namen, Ordner und Dateidaten ändern sich. Die Fotodaten selbst werden nie neu geschrieben.
- Nichts wird überschrieben oder gelöscht.
- Jeder Schritt wird protokolliert. Ziehst du das Laufwerk mittendrin ab, geht es dort weiter, wo es aufgehört hat.
- Erst eine kleine Testrunde, am Ende wird jede Datei mit ihrem Fingerabdruck verglichen.
- Laufwerksprüfung davor und danach, und es kennt das Ordnerlimit von FAT32.
- `voto-sort undo` stellt alles wieder her.

## Installieren

macOS · Linux

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

Windows

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

Braucht Python 3.9 oder neuer. macOS hat es schon dabei.

## Benutzen

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Oder `voto-sort` starten und einen Ordner ins Fenster ziehen. `↑↓` bewegen · `enter` wählen · `space` ankreuzen · `ctrl-c` Pause.

Die Laufwerksprüfung braucht Adminrechte unter Linux (`sudo`) und Windows (Terminal als Administrator).
Ohne sie wird sie übersprungen, und du bekommst den Befehl, um sie selbst auszuführen.

## Befehle

Der Assistent erledigt das alles für dich. Hier dieselben Schritte einzeln, für Skripte:

```
voto-sort scan   FOLDER [FOLDER ...] [--into FOLDER] [--no-health]
voto-sort plan   RUN [--by year|month|event|location|flat] [--names dated|compact|keep]
                     [--screenshots] [--videos] [--duplicates] [--places]
voto-sort apply  RUN [--only FOLDER]
voto-sort dates  RUN
voto-sort verify RUN
voto-sort undo   [RUN]
voto-sort status RUN
voto-sort runs
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Jeder Push wird unter Linux, Windows und macOS getestet, mit Python 3.9 bis 3.15 und auf einem FAT32-Laufwerksabbild.

---

Gemacht von [Viktor Karpiński](https://github.com/viktor-karpinski)
