# VeloxGuard-data

Javni podaci za aplikaciju VeloxGuard: baza kamera za nadzor brzine u Hrvatskoj i podaci o
najnovijoj verziji aplikacije.

| Datoteka | Sadržaj |
|---|---|
| `cameras.json` | kamere s "koridorima prilaza" (linija ceste kojom se do kamere dolazi) |
| `manifest.json` | verzija baze, broj kamera i SHA-256 |
| `ispravci.json` | ručni ispravci koji se primjenjuju preko podataka iz OpenStreetMapa |
| `update.json` | najnovija verzija aplikacije |
| `build_cameras.py` | gradi `cameras.json` i `manifest.json` |

Bazu jednom tjedno iz [Geofabrikova izvatka](https://download.geofabrik.de/europe/croatia.html)
obnavlja GitHub Action (`Actions → Baza kamera → Run workflow` za ručno
pokretanje). Ako broj kamera padne za više od 10 %, nova baza se ne objavljuje.

## Ručni ispravci (`ispravci.json`)

```json
{
  "ukloni": ["123456"],
  "izmijeni": {
    "234567": { "speedLimit": 60 },
    "345678": { "samoSmjer": 90 }
  },
  "dodaj": [
    { "id": "rucno-1", "latitude": 45.8, "longitude": 16.0, "speedLimit": 50 }
  ]
}
```

`samoSmjer` je azimut vožnje koji kamera nadzire (0 sjever, 90 istok, 180 jug, 270 zapad).

Najbolje je grešku ispraviti i u [OpenStreetMapu](https://www.openstreetmap.org), pa dolazi svima.

## Licenca podataka

Podaci o kamerama i cestama: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright),
[Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/). `cameras.json` je izvedena
baza i dostupna je pod istom licencom.

Podaci mogu biti nepotpuni ili zastarjeli. Ograničenja i prometni znakovi na cesti uvijek imaju prednost.
