# voto-sort

[English](README.md) · [Deutsch](README.de.md) · [Polski](README.pl.md) · Slovenčina

Fotky z mobilu znova v poradí, v akom vznikli.

macOS · Linux · Windows · jeden súbor · bez závislostí &nbsp; [![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

<img src="docs/scan.svg" alt="voto-sort číta priečinok: kontrola disku, priebeh, fotky podľa rokov">

Z mobilu na notebook, z notebooku na disk, a každá fotka má nakoniec dátum kopírovania.
Skutočný dátum je však stále v každom súbore. voto-sort ho prečíta a podľa neho triedi:

```
IMG_4812.JPG     →  2015/2015-04-26 161220 IMG_4812.JPG
IMG_1056.jpeg    →  2023/2023-07-02 to 07-04 Lisbon, Portugal/2023-07-04 143000 IMG_1056.jpeg
3f2a…-wa.jpeg    →  unknown-date/3f2a…-wa.jpeg
```

## Triedenie podľa

| | |
|---|---|
| Roka | `2023/…` |
| Roka a mesiaca | `2023/05 May/…` |
| Udalosti | `2023/2023-07-02 to 07-04 Lisbon, Portugal/…` |
| Miesta | `2023/Lisbon/…` |
| Len premenovať | dátum v názve, bez nových priečinkov |

Snímky obrazovky a videá môžu dostať vlastné priečinky a presné duplikáty idú bokom.
Názvy miest sú z OpenStreetMap, a len ak súhlasíš.

<img src="docs/sort.svg" alt="voto-sort plánuje, ukáže náhľad, triedi a kontroluje">

## Spojenie priečinkov

Máš priečinok pre každý starý mobil? Spoj ich do jedného:

```bash
voto-sort -m "/Volumes/MY DRIVE/iphone5" "/Volumes/MY DRIVE/iphone11" "/Volumes/MY DRIVE/latest"
```

Všetko v nich, aj podpriečinky, skončí v jednom roztriedenom priečinku: v novom `Photos` vedľa nich,
v jednom z nich alebo pod názvom, aký zadáš (`--into PRIEČINOK`). Kópie, ktoré sú vo viacerých priečinkoch, idú do `Duplicates/`.
Vyprázdnené priečinky sa na konci odstránia. Všetko ostatné ostane, ako je.

## Bezpečne

- Menia sa len názvy, priečinky a dátumy súborov. Samotné dáta fotiek sa nikdy neprepisujú.
- Nič sa neprepíše ani nezmaže.
- Každý presun sa zapisuje. Odpojíš disk uprostred a pokračuje tam, kde prestal.
- Najprv malá skúšobná dávka, na konci sa každý súbor porovná so svojím odtlačkom.
- Kontrola disku pred aj po, a pozná limit súborov v priečinku na FAT32.
- `voto-sort undo` všetko vráti späť.

## Inštalácia

macOS · Linux

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

Windows

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

Potrebuje Python 3.9 alebo novší. macOS ho už má.

## Použitie

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Alebo spusti `voto-sort` a pretiahni priečinok do okna. `↑↓` pohyb · `enter` výber · `space` označiť · `ctrl-c` pauza.

Kontrola disku potrebuje administrátorské práva na Linuxe (`sudo`) a Windowse (terminál ako správca).
Bez nich sa preskočí a dostaneš príkaz, ktorým ju spustíš ručne.

## Príkazy

Sprievodca to všetko spraví za teba. Tu sú tie isté kroky po jednom, pre skripty:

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

## Testy

```bash
python3 -m unittest discover -s tests -v
```

Každý push sa testuje na Linuxe, Windowse a macOS, na Pythone 3.9 až 3.15 a na obraze disku FAT32.

---

Vytvoril [Viktor Karpiński](https://github.com/viktor-karpinski)
