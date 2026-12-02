# Kraftflyt Norge

Egen oversikt over kraftflyt, priser og forbruk i Norge: flyt mellom prisområdene og til utlandet, spotpris for NO1–NO5 og forbruk per område.

- `fetch.py` henter data og lagrer dem som månedlige CSV-filer i `data/`, pluss `data/latest.json` som dashboardet leser. Bare standardbiblioteket i Python, ingen avhengigheter.
- `index.html` er dashboardet (statisk side, publiseres med GitHub Pages).
- `.github/workflows/fetch.yml` kjører `fetch.py` ca. hvert 15. minutt og committer nye data.

## Kilder

| Data | Kilde | Kan hentes bakover? |
|---|---|---|
| Flyt per forbindelse (MW) | Statnett driftsdata, `restapi/PhysicalFlowMap/GetFlow` (udokumentert) | Nei, bare øyeblikksbilde |
| Produksjon/forbruk per land | Statnett driftsdata, `restapi/ProductionConsumption/GetLatestDetailedOverview` | Nei |
| Spotpris NO1–NO5 per time | hvakosterstrommen.no | Ja |
| Forbruk per prisområde og kundegruppe | Elhub energy-data API (ca. 2 dagers etterslep) | Ja |
| Fyllingsgrad i vannmagasinene per uke, NO og NO1–NO5, pluss min/median/maks per uke | NVE magasinstatistikk (biapi.nve.no) | Ja, fra 1995 |

Fortegn: i `data/flow` er `mw` positiv når kraften går fra `from` til `to`. I `data/nordic` er `net_exchange` positiv ved netto eksport (Statnett bruker motsatt fortegn; det snus i `fetch.py`).

## Kjøre lokalt

```
python fetch.py               # vanlig kjøring
python fetch.py --backfill 30 # priser og forbruk 30 dager bakover
python -m http.server 8765    # åpne http://localhost:8765
```

## Senere

ENTSO-E Transparency Platform (krever API-nøkkel) gir flyt per forbindelse, forbruk og priser for nabolandene med historikk, slik at hull i Statnett-dataene kan fylles.
