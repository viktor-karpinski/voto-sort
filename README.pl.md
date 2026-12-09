# voto-sort

[English](README.md) · [Deutsch](README.de.md) · Polski · [Slovenčina](README.sk.md)

Zdjęcia z telefonu z powrotem w kolejności, w jakiej powstały.

macOS · Linux · Windows · jeden plik · bez zależności &nbsp; [![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

<img src="docs/scan.svg" alt="voto-sort czyta folder: sprawdzanie dysku, pasek postępu, zdjęcia na rok">

Z telefonu na laptopa, z laptopa na dysk, i każde zdjęcie ma w końcu datę kopiowania.
Prawdziwa data wciąż jest zapisana w każdym pliku. voto-sort ją odczytuje i według niej sortuje:

```
IMG_4812.JPG     →  2015/2015-04-26 161220 IMG_4812.JPG
IMG_1056.jpeg    →  2023/2023-07-02 to 07-04 Lisbon, Portugal/2023-07-04 143000 IMG_1056.jpeg
3f2a…-wa.jpeg    →  unknown-date/3f2a…-wa.jpeg
```

## Sortowanie według

| | |
|---|---|
| Roku | `2023/…` |
| Roku i miesiąca | `2023/05 May/…` |
| Wydarzenia | `2023/2023-07-02 to 07-04 Lisbon, Portugal/…` |
| Miejsca | `2023/Lisbon/…` |
| Tylko zmiana nazw | data w nazwie, bez nowych folderów |

Zrzuty ekranu i filmy mogą trafić do osobnych folderów, a identyczne duplikaty odkładane są na bok.
Nazwy miejsc pochodzą z OpenStreetMap, i tylko jeśli się zgodzisz.

<img src="docs/sort.svg" alt="voto-sort planuje, pokazuje podgląd, sortuje i sprawdza">

## Łączenie folderów

Masz folder dla każdego starego telefonu? Połącz je w jeden:

```bash
voto-sort -m "/Volumes/MY DRIVE/iphone5" "/Volumes/MY DRIVE/iphone11" "/Volumes/MY DRIVE/latest"
```

Wszystko w środku, razem z podfolderami, trafia do jednego posortowanego folderu: nowego `Photos` obok nich,
jednego z nich albo dowolnie nazwanego (`--into FOLDER`). Kopie, które są w kilku folderach, trafiają do `Duplicates/`.
Opróżnione foldery są na końcu usuwane. Cała reszta zostaje bez zmian.

## Bezpiecznie

- Zmieniają się tylko nazwy, foldery i daty plików. Same dane zdjęć nigdy nie są nadpisywane.
- Nic nie jest nadpisywane ani usuwane.
- Każdy ruch jest zapisywany. Odłączysz dysk w trakcie, a voto-sort dokończy tam, gdzie przerwał.
- Najpierw mała partia testowa, na końcu każdy plik jest sprawdzany z jego odciskiem.
- Sprawdza dysk przed i po, i zna limit plików w folderze na FAT32.
- `voto-sort undo` przywraca wszystko.

## Instalacja

macOS · Linux

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

Windows

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

Wymaga Pythona 3.9 lub nowszego. macOS ma go od razu.

## Użycie

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Albo uruchom `voto-sort` i przeciągnij folder do okna. `↑↓` ruch · `enter` wybór · `space` zaznacz · `ctrl-c` pauza.

Sprawdzanie dysku wymaga uprawnień administratora na Linuksie (`sudo`) i Windowsie (terminal jako administrator).
Bez nich jest pomijane, a ty dostajesz polecenie, żeby uruchomić je ręcznie.

## Polecenia

Kreator robi to wszystko za ciebie. Tu te same kroki osobno, do skryptów:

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

Każdy push jest testowany na Linuksie, Windowsie i macOS, na Pythonie od 3.9 do 3.15 i na obrazie dysku FAT32.

---

Autor: [Viktor Karpiński](https://github.com/viktor-karpinski)
