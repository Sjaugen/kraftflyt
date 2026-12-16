"""Henter kraftdata for Norge og lagrer dem som CSV i data/, pluss data/latest.json for dashboardet.

Kilder (alle åpne, uten nøkkel):
  - Statnett driftsdata: flyt per forbindelse og produksjon/forbruk per land (kun øyeblikksbilde)
  - hvakosterstrommen.no: spotpris per time for NO1-NO5 (kan hentes bakover)
  - Elhub: forbruk per prisområde og kundegruppe per time (ca. 2 dagers etterslep)
  - Statnett: vurdering av kraftsituasjonen per prisområde (normal/stram/anstrengt/...)
  - NVE: fyllingsgrad i vannmagasinene per uke, hele landet og NO1-NO5 (fra 1995)

Bruk:  python fetch.py               # vanlig kjøring (hvert 15. min)
       python fetch.py --backfill 30 # hent priser og forbruk 30 dager bakover
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import entsoe

ROOT = Path(__file__).parent
DATA = ROOT / "data"
AREAS = ["NO1", "NO2", "NO3", "NO4", "NO5"]
COUNTRIES = ["NO", "SE", "DK", "FI"]
UA = {"User-Agent": "kraftflyt-dashboard (personal, non-commercial)"}
errors = []  # feil som kan skyldes koden: kjøringen feiler synlig til slutt (rød, e-post fra GitHub)
down = []  # kilden er nede eller sender tull: advarsel i kjøringen, men ikke rød (data fylles neste gang)


def report(name, e):
    """Timeout, nettverksfeil, 403, 429, 5xx og ENTSO-E uten gyldig svar er feil hos kilden -> down.
    Alt annet (f.eks. 400/401/404, endret svarformat) kan være feil i koden eller oppsettet -> errors."""
    if isinstance(e, urllib.error.HTTPError):  # sjekkes først: HTTPError er en underklasse av URLError
        is_down = e.code in (403, 429) or e.code >= 500
    else:
        is_down = isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, entsoe.SourceDown))
    (down if is_down else errors).append(f"{name}: {e!r}")


def get_json(url):
    """Prøver én gang til etter 5 s ved timeout, nettverksfeil, 403, 429 eller 5xx (enkeltfeil hos kilden)."""
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if attempt or e.code not in (403, 429) and e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt:
                raise
        time.sleep(5)


def upsert(path, header, key_cols, rows):
    """Slår sammen rader inn i en CSV, nøklet på key_cols. Returnerer antall nye/endrede rader."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                existing[tuple(r[c] for c in key_cols)] = r
    changed = 0
    for r in rows:
        r = {k: str(r[k]) for k in header}
        k = tuple(r[c] for c in key_cols)
        if existing.get(k) != r:
            existing[k] = r
            changed += 1
    if changed:
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=header)
            w.writeheader()
            w.writerows(sorted(existing.values(), key=lambda r: tuple(r[c] for c in key_cols)))
    return changed


def by_month(rows, time_col):
    out = {}
    for r in rows:
        out.setdefault(r[time_col][:7], []).append(r)
    return out


# ---------- Statnett: flyt per forbindelse (øyeblikksbilde) ----------
FLOW_HEADER = ["time_utc", "from", "to", "mw"]


def fetch_flow():
    d = get_json("https://driftsdata.statnett.no/restapi/PhysicalFlowMap/GetFlow")
    rows = []
    for x in d:
        a, b = x["OutAreaElspotId"], x["InAreaElspotId"]
        if not (a.startswith("NO") or b.startswith("NO")):
            continue
        t = datetime.fromtimestamp(x["MeasureDate"] / 1000, timezone.utc)
        t = t.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%MZ")
        rows.append({"time_utc": t, "from": a, "to": b, "mw": round(x["Value"], 1)})
    # Fra 10.12.2026 sendte Statnett nøyaktig 0 på 11 norske linjer samtidig, mens ENTSO-E viste flyt.
    # Mange nuller samtidig = manglende måling, ikke null flyt: lagres ikke, og kartet bruker ENTSO-E.
    zeros = [r for r in rows if r["mw"] == 0]
    if len(zeros) >= 3:
        down.append(f"flyt: Statnett sendte 0 på {len(zeros)} linjer ({', '.join(r['from'] + '-' + r['to'] for r in zeros)}); "
                      "regnet som manglende, kartet bruker ENTSO-E")
        rows = [r for r in rows if r["mw"] != 0]
    n = sum(upsert(DATA / "flow" / f"{m}.csv", FLOW_HEADER, ["time_utc", "from", "to"], rs)
            for m, rs in by_month(rows, "time_utc").items())
    print(f"flyt: {len(rows)} forbindelser, {n} nye rader")
    return rows


# ---------- Statnett: produksjon/forbruk per land (øyeblikksbilde) ----------
NORDIC_HEADER = ["time_utc", "country", "production", "hydro", "wind", "thermal", "nuclear",
                 "not_specified", "consumption", "net_exchange"]
NORDIC_KEYS = {"production": "ProductionData", "hydro": "HydroData", "wind": "WindData",
               "thermal": "ThermalData", "nuclear": "NuclearData",
               "not_specified": "NotSpecifiedData", "consumption": "ConsumptionData",
               "net_exchange": "NetExchangeData"}


def num(s):
    s = re.sub(r"[^\d\-]", "", s or "")
    return int(s) if s not in ("", "-") else 0


def fetch_nordic():
    d = get_json("https://driftsdata.statnett.no/restapi/ProductionConsumption/GetLatestDetailedOverview")
    t = datetime.fromtimestamp(d["MeasuredAt"] / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    cols = [h["value"] for h in d["Headers"]]
    rows = []
    for c in COUNTRIES:
        if c not in cols:
            errors.append(f"nordic: land {c} mangler i Statnett-svaret")
            continue
        i = cols.index(c)
        r = {"time_utc": t, "country": c}
        for k, src in NORDIC_KEYS.items():
            r[k] = num(d[src][i]["value"])
        # Statnett: negativ net_exchange = eksport. Snu fortegnet så positiv = netto eksport.
        r["net_exchange"] = -r["net_exchange"]
        rows.append(r)
    n = upsert(DATA / "nordic" / f"{t[:7]}.csv", NORDIC_HEADER, ["time_utc", "country"], rows)
    print(f"produksjon/forbruk: {len(rows)} land, {n} nye rader")
    return rows


# ---------- hvakosterstrommen.no: priser ----------
PRICE_HEADER = ["time_start", "area", "nok_per_kwh", "eur_per_kwh"]


def fetch_prices(days):
    rows = []
    for d in days:
        for a in AREAS:
            url = f"https://www.hvakosterstrommen.no/api/v1/prices/{d:%Y}/{d:%m-%d}_{a}.json"
            try:
                for x in get_json(url):
                    rows.append({"time_start": x["time_start"], "area": a,
                                 "nok_per_kwh": x["NOK_per_kWh"], "eur_per_kwh": x["EUR_per_kWh"]})
            except urllib.error.HTTPError as e:
                if e.code == 404 and d > date.today():
                    continue  # morgendagens priser publiseres ca. kl. 13
                report(f"pris {a} {d}", e)
    n = sum(upsert(DATA / "prices" / f"{m}.csv", PRICE_HEADER, ["time_start", "area"], rs)
            for m, rs in by_month(rows, "time_start").items())
    print(f"priser: {len(rows)} rader hentet, {n} nye/endrede")
    return rows


# ---------- Elhub: forbruk per prisområde og kundegruppe ----------
CONS_HEADER = ["time_start", "area", "group", "kwh", "metering_points"]


def fetch_consumption(start, end):
    rows = []
    s = start
    while s < end:  # Elhub begrenser periodelengden; hent en uke av gangen
        e = min(s + timedelta(days=7), end)
        url = ("https://api.elhub.no/energy-data/v0/price-areas?dataset=CONSUMPTION_PER_GROUP_MBA_HOUR"
               f"&startDate={s:%Y-%m-%d}T00:00:00%2B01:00&endDate={e:%Y-%m-%d}T00:00:00%2B01:00")
        for a in get_json(url)["data"]:
            for x in a["attributes"]["consumptionPerGroupMbaHour"]:
                rows.append({"time_start": x["startTime"], "area": x["priceArea"],
                             "group": x["consumptionGroup"], "kwh": x["quantityKwh"],
                             "metering_points": x["meteringPointCount"]})
        s = e
    n = sum(upsert(DATA / "consumption" / f"{m}.csv", CONS_HEADER, ["time_start", "area", "group"], rs)
            for m, rs in by_month(rows, "time_start").items())
    print(f"forbruk (Elhub): {len(rows)} rader hentet, {n} nye/endrede")


# ---------- NVE: fyllingsgrad i vannmagasinene (ukentlig) ----------
RES_HEADER = ["date", "area", "iso_year", "iso_week", "fill_pct", "fill_twh", "capacity_twh"]
RES_STATS_HEADER = ["area", "iso_week", "min_pct", "median_pct", "max_pct"]
NVE = "https://biapi.nve.no/magasinstatistikk/api/Magasinstatistikk/"


def nve_area(x):
    """NVE-område -> 'NO' (hele landet) eller 'NO1'..'NO5'. Vassdragsregioner (VASS) hoppes over."""
    if x["omrType"] == "NO":
        return "NO"
    if x["omrType"] == "EL":
        return f"NO{x['omrnr']}"
    return None


def fetch_reservoir(full):
    # Siste uke er nok til vanlig; hele historikken (fra 1995, ~4 MB) bare ved --backfill eller første gang
    path = DATA / "reservoir" / "fyllingsgrad.csv"
    url = NVE + ("HentOffentligData" if full or not path.exists() else "HentOffentligDataSisteUke")
    rows = [{"date": x["dato_Id"], "area": a, "iso_year": x["iso_aar"], "iso_week": x["iso_uke"],
             "fill_pct": round(x["fyllingsgrad"] * 100, 2), "fill_twh": round(x["fylling_TWh"], 3),
             "capacity_twh": round(x["kapasitet_TWh"], 3)}
            for x in get_json(url) if (a := nve_area(x))]
    n = upsert(path, RES_HEADER, ["date", "area"], rows)
    stats = [{"area": a, "iso_week": x["iso_uke"], "min_pct": round(x["minFyllingsgrad"] * 100, 2),
              "median_pct": round(x["medianFyllingsGrad"] * 100, 2), "max_pct": round(x["maxFyllingsgrad"] * 100, 2)}
             for x in get_json(NVE + "HentOffentligDataMinMaxMedian") if (a := nve_area(x))]
    upsert(DATA / "reservoir" / "min_median_max.csv", RES_STATS_HEADER, ["area", "iso_week"], stats)
    print(f"magasin: {len(rows)} rader hentet, {n} nye/endrede")


def reservoir_summary():
    """Inneværende og forrige år per område, pluss min/median/maks per uke."""
    res, stats = DATA / "reservoir" / "fyllingsgrad.csv", DATA / "reservoir" / "min_median_max.csv"
    if not res.exists():
        return None
    with res.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    latest_date = max(r["date"] for r in rows)
    year = int(max(r["iso_year"] for r in rows if r["date"] == latest_date))
    weeks = {}
    for r in rows:
        y = int(r["iso_year"])
        if y >= year - 1:
            weeks.setdefault(r["area"], {}).setdefault(str(y), []).append([int(r["iso_week"]), float(r["fill_pct"])])
    for a in weeks.values():
        for s in a.values():
            s.sort()
    latest = [{"area": r["area"], "date": r["date"], "week": int(r["iso_week"]), "pct": float(r["fill_pct"]),
               "twh": float(r["fill_twh"]), "cap": float(r["capacity_twh"])} for r in rows if r["date"] == latest_date]
    st = {}
    if stats.exists():
        with stats.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                st.setdefault(r["area"], []).append([int(r["iso_week"]), float(r["min_pct"]),
                                                     float(r["median_pct"]), float(r["max_pct"])])
        for s in st.values():
            s.sort()
    return {"year": year, "latest": latest, "weekly": weeks, "stats": st, "week_balance": week_balance(rows)}


def week_balance(rows, n_weeks=6):
    """Magasinendring (GWh) mot forbruk (GWh) samme ISO-uke, per område. NVE-datoen er uke-søndagen,
    så uka er mandag-søndag (dato-6 .. dato). Bare uker der Elhub har alle timer tas med."""
    by_area = {}
    for r in rows:
        by_area.setdefault(r["area"], {})[r["date"]] = r
    dates = sorted({r["date"] for r in rows})[-(n_weeks + 1):]
    first = date.fromisoformat(dates[0]) - timedelta(days=6)
    months = sorted({(first + timedelta(days=i)).strftime("%Y-%m") for i in range((date.today() - first).days + 1)})
    cons, hours = {}, {}
    for r in read_csvs("consumption", months):
        d = r["time_start"][:10]
        cons[(d, r["area"])] = cons.get((d, r["area"]), 0) + float(r["kwh"]) / 1e6
        hours.setdefault((d, r["area"]), set()).add(r["time_start"])
    out = {}
    for prev, cur in zip(dates, dates[1:]):
        days = [(date.fromisoformat(cur) - timedelta(days=i)).isoformat() for i in range(7)]
        for area in by_area:
            members = AREAS if area == "NO" else [area]
            if not all(len(hours.get((d, a), ())) >= 23 for d in days for a in members):
                continue
            if prev not in by_area[area] or cur not in by_area[area]:
                continue
            drop = (float(by_area[area][prev]["fill_twh"]) - float(by_area[area][cur]["fill_twh"])) * 1000
            out.setdefault(area, []).append({"week": int(by_area[area][cur]["iso_week"]), "date": cur,
                                             "drop_gwh": round(drop), "cons_gwh": round(sum(cons[(d, a)] for d in days for a in members))})
    return out


# ---------- Statnett: vurdering av kraftsituasjonen per prisområde ----------
SIT_HEADER = ["date", "area", "situation", "description"]


def fetch_situation():
    d = get_json("https://driftsdata.statnett.no/restapi/ElspotPowerSituation/GetPowerSituations")
    today = date.today().isoformat()
    rows = [{"date": today, "area": x["elspotId"], "situation": x["powerSituation"],
             "description": x["translatedText"]["no"]["shortDescription"].strip()} for x in d]
    upsert(DATA / "situation.csv", SIT_HEADER, ["date", "area"], rows)
    print(f"kraftsituasjon: {', '.join(r['area'] + ' ' + r['situation'] for r in sorted(rows, key=lambda r: r['area']))}")
    return rows


def consumption_last_day():
    """Siste døgn der Elhub har alle 24 timer for alle områder: MWh per område og kundegruppe."""
    months = [date.today().strftime("%Y-%m"), (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")]
    by_day = {}
    for r in read_csvs("consumption", months):
        d = by_day.setdefault(r["time_start"][:10], {})
        d.setdefault(r["area"], {}).setdefault(r["group"], [0.0, set()])
        g = d[r["area"]][r["group"]]
        g[0] += float(r["kwh"]) / 1000
        g[1].add(r["time_start"])
    for day in sorted(by_day, reverse=True):
        areas = by_day[day]
        if len(areas) == 5 and all(len(g[1]) >= 23 for a in areas.values() for g in a.values()):
            return {"day": day, "areas": {a: {g: round(v[0]) for g, v in gs.items()} for a, gs in areas.items()}}
    return None


# ---------- Energinet: produksjon i DK1 (5-min, åpent API) ----------
GEN_HEADER = ["time_utc", "zone", "type", "mw"]


def fetch_energinet_dk1(days):
    start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:00")
    url = ("https://api.energidataservice.dk/dataset/ElectricityProdex5MinRealtime?limit=0&timezone=UTC"
           f"&start={start}&filter=%7B%22PriceArea%22:%5B%22DK1%22%5D%7D")
    acc = {}  # (time, type) -> [verdier]
    for x in get_json(url)["records"]:
        h = x["Minutes5UTC"][:13] + ":00Z"
        vals = {"wind": (x["OffshoreWindPower"] or 0) + (x["OnshoreWindPower"] or 0),
                "solar": x["SolarPower"] or 0,
                "other": (x["ProductionLt100MW"] or 0) + (x["ProductionGe100MW"] or 0)}  # termisk m.m.
        for t, v in vals.items():
            acc.setdefault((h, t), []).append(v)
    # bare hele timer (12 femminuttersverdier)
    rows = [{"time_utc": h, "zone": "DK1", "type": t, "mw": round(sum(v) / len(v))}
            for (h, t), v in acc.items() if len(v) == 12]
    by_day = {}
    for r in rows:
        by_day.setdefault(r["time_utc"][:10], []).append(r)
    n = sum(upsert(DATA / "energinet" / "generation" / f"{d}.csv", GEN_HEADER, ["time_utc", "zone", "type"], rs)
            for d, rs in by_day.items())
    print(f"energinet DK1: {len(rows)} rader, {n} nye/endrede")


# ---------- Elexon: North Sea Link (NO2–GB), halvtimesverdier, åpent API ----------
NSL_HEADER = ["time_utc", "mw"]


def fetch_nsl(days):
    """Flyt på North Sea Link fra Elexon (FUELHH, fuelType INTNSL), målt på britisk side.
    Positiv = import til GB = eksport fra NO2. Lagres som timesnitt (bare timer med begge halvtimer)."""
    end, d, acc = date.today(), date.today() - timedelta(days=days), {}
    while d <= end:  # Elexon tillater maks 7 dager per spørring
        e = min(d + timedelta(days=6), end)
        for x in get_json("https://data.elexon.co.uk/bmrs/api/v1/datasets/FUELHH?fuelType=INTNSL&format=json"
                          f"&settlementDateFrom={d}&settlementDateTo={e}")["data"]:
            acc.setdefault(x["startTime"][:13] + ":00Z", []).append(x["generation"])
        d = e + timedelta(days=1)
    rows = [{"time_utc": h, "mw": round(sum(v) / 2)} for h, v in acc.items() if len(v) == 2]
    n = sum(upsert(DATA / "elexon" / "nsl" / f"{m}.csv", NSL_HEADER, ["time_utc"], rs)
            for m, rs in by_month(rows, "time_utc").items())
    print(f"elexon NSL: {len(rows)} timer, {n} nye/endrede")


def no2_weekly(weeks=12):
    """Netto eksport fra NO2 per ISO-uke og forbindelse (GWh). Utland: DK1, DE, NL (ENTSO-E) og GB (Elexon);
    innenlands: NO1, NO5. Positiv = netto ut av NO2. Teller timer med data per forbindelse."""
    monday = date.today() - timedelta(days=date.today().weekday())
    first = monday - timedelta(weeks=weeks)
    acc = {}  # (uke, nabo) -> [sum MWh, timer]

    def add(t, nb, mw):
        d = datetime.strptime(t[:10], "%Y-%m-%d").date()
        if d < first:
            return
        y, w, _ = d.isocalendar()
        a = acc.setdefault((f"{y}-W{w:02d}", nb), [0.0, 0])
        a[0] += mw
        a[1] += 1

    for r in read_entsoe("flows", (date.today() - first).days + 1):
        if "NO2" in (r["from"], r["to"]):
            other = r["to"] if r["from"] == "NO2" else r["from"]
            add(r["time_utc"], other, float(r["mw"]) * (1 if r["from"] == "NO2" else -1))
    months = sorted({(first + timedelta(days=i)).strftime("%Y-%m") for i in range((date.today() - first).days + 1)})
    for r in read_csvs("elexon/nsl", months):
        add(r["time_utc"], "GB", float(r["mw"]))
    out = []
    for wk in sorted({k[0] for k in acc}):
        y, w = int(wk[:4]), int(wk[6:])
        start = date.fromisocalendar(y, w, 1)
        out.append({"week": w, "year": y, "start": start.isoformat(), "current": start == monday,
                    "gwh": {nb: round(v[0] / 1000, 1) for (k, nb), v in acc.items() if k == wk},
                    "hours": {nb: v[1] for (k, nb), v in acc.items() if k == wk}})
    return out


# ---------- ENTSO-E-sammendrag for dashboardet ----------
CAT_FOLD = {"oil": "other"}  # dashboardet viser: hydro, gas, wind, solar, nuclear, bio, other, coal


def read_entsoe(kind, days, base="entsoe"):
    out = []
    for i in range(days + 1):
        p = DATA / base / kind / f"{(date.today() - timedelta(days=i)).isoformat()}.csv"
        if p.exists():
            with p.open(newline="", encoding="utf-8") as f:
                out.extend(csv.DictReader(f))
    return out


def nok_per_eur_now(months):
    """Valutakurs fra hvakosterstrommen-prisene (NOK/EUR), siste tilgjengelige time."""
    rows = [r for r in read_csvs("prices", months) if float(r["eur_per_kwh"]) != 0]
    if not rows:
        return None
    r = max(rows, key=lambda r: r["time_start"])
    return float(r["nok_per_kwh"]) / float(r["eur_per_kwh"])


# Maks markedskapasitet per retning (MW), ENTSO-E/Nord Pool «Maximum NTC» fra 1.1.2024. Samme tall som CAP i index.html.
CAP_MAX = {"NO1>SE3": 2145, "SE3>NO1": 2095, "NO3>SE2": 600, "SE2>NO3": 1000, "NO4>SE1": 700, "SE1>NO4": 600,
           "NO4>SE2": 250, "SE2>NO4": 300, "NO2>DK1": 1632, "DK1>NO2": 1632, "NO2>DE": 1444, "DE>NO2": 1444,
           "NO2>NL": 723, "NL>NO2": 723}


def cable_limits(flows, now_h, margin=50):
    """Gjør ENTSO-E-utkoblingsmeldingene om til faktiske begrensninger på utenlandsforbindelsene.
    Hopper over meldinger som ikke senker kapasiteten (f.eks. tyske linjer med full NTC), og aktive meldinger
    som målt flyt siden start motsier (flyt over oppgitt kapasitet = tallet gjelder ikke grensen)."""
    path = DATA / "entsoe" / "outages.json"
    if not path.exists():
        return {"limits": None, "cap_now": {}}
    seen = {}
    for r in flows:
        mw = float(r["mw"])
        d = f"{r['from']}>{r['to']}" if mw >= 0 else f"{r['to']}>{r['from']}"
        seen.setdefault(d, []).append((r["time_utc"], abs(mw)))
    merged, cap_now, dropped = {}, {}, 0
    for o in json.loads(path.read_text(encoding="utf-8")):
        d = o["direction"].replace("->", ">")
        active = (o["start"] or "") <= now_h
        avail = o.get("available_now") if active else o["available_mw"]
        if d not in CAP_MAX or avail is None or avail >= CAP_MAX[d] - margin:
            continue
        if active and max((mw for t, mw in seen.get(d, []) if t >= (o["start"] or "")), default=0) > avail + margin:
            dropped += 1
            continue
        if active:
            cap_now[d] = min(cap_now.get(d, avail), avail)
        k = (o["link"], o["start"], o["end"], avail)
        m = merged.setdefault(k, {"link": o["link"], "start": o["start"], "end": o["end"], "available_mw": avail,
                                  "active": active, "type": o["type"], "dirs": [], "assets": [], "reason": o["reason"]})
        if o["direction"] not in m["dirs"]:
            m["dirs"].append(o["direction"])
        if o["asset"] and o["asset"] not in m["assets"]:
            m["assets"].append(o["asset"])
    print(f"kabelbegrensninger: {len(merged)} gjeldende/kommende, {dropped} meldinger motsagt av målt flyt og utelatt")
    return {"limits": sorted(merged.values(), key=lambda m: (m["start"] or "", m["link"])), "cap_now": cap_now}


def entsoe_summary(nok_per_eur):
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:00Z")
    now_h = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    prices = read_entsoe("prices", 1)
    flows = [r for r in read_entsoe("flows", 8) if r["time_utc"] >= since]
    gen = [r for r in read_entsoe("generation", 8) if r["time_utc"] >= since]
    # DK1 mangler produksjon per type hos ENTSO-E; Energinet fyller inn (termisk uten brenselsfordeling = "other")
    have = {(r["time_utc"], r["zone"]) for r in gen}
    gen += [r for r in read_entsoe("generation", 8, base="energinet")
            if r["time_utc"] >= since and (r["time_utc"], r["zone"]) not in have]
    load = read_entsoe("load", 2)
    if not (prices or flows or gen or load):
        return None

    price_now = {r["zone"]: round(float(r["eur_mwh"]) * nok_per_eur / 1000, 3)
                 for r in prices if r["time_utc"] == now_h} if nok_per_eur else {}
    load_now = {}
    for r in sorted(load, key=lambda r: r["time_utc"]):
        load_now[r["zone"]] = {"t": r["time_utc"], "mw": int(r["mw"])}

    mix = {}  # (time, zone) -> {kategori: MW}
    for r in gen:
        c = CAT_FOLD.get(r["type"], r["type"])
        d = mix.setdefault((r["time_utc"], r["zone"]), {})
        d[c] = d.get(c, 0) + int(r["mw"])
    mix_latest = {}
    for (t, z), d in sorted(mix.items()):
        mix_latest[z] = {"t": t, "mw": d}

    # Kraftmiks i import/eksport, enkel metode: kraften har avsenderområdets produksjonsmiks samme time.
    # Fordelt per utenlandsk område, så dashboardet kan filtrere på land.
    imp, exp, hours = {}, {}, set()
    for r in flows:
        a, b, v = r["from"], r["to"], float(r["mw"])
        if b.startswith("NO"):
            continue  # interne norske forbindelser
        hours.add(r["time_utc"])
        src, mwh = (a, v) if v > 0 else (b, -v)
        m = mix.get((r["time_utc"], src))
        tot = sum(m.values()) if m else 0
        bucket = (exp if v > 0 else imp).setdefault(b, {})
        if tot <= 0:
            bucket["unknown"] = bucket.get("unknown", 0) + mwh / 1000
            continue
        for c, x in m.items():
            bucket[c] = bucket.get(c, 0) + mwh * x / tot / 1000

    r2 = lambda d: {z: {k: round(v, 2) for k, v in cs.items() if round(v, 2)} for z, cs in d.items()}
    return {"price_now_nok": price_now, "load_now": load_now, "mix_latest": mix_latest,
            "flows_hourly": [{"t": r["time_utc"], "from": r["from"], "to": r["to"], "mw": float(r["mw"])} for r in flows],
            "trade_mix": {"hours": len(hours), "since": since, "import": r2(imp), "export": r2(exp)},
            **cable_limits(flows, now_h)}


# ---------- latest.json for dashboardet ----------
def read_csvs(folder, months):
    out = []
    for m in months:
        p = DATA / folder / f"{m}.csv"
        if p.exists():
            with p.open(newline="", encoding="utf-8") as f:
                out.extend(csv.DictReader(f))
    return out


def build_latest(flow, nordic, situation, days_back=7):
    today = date.today()
    start = today - timedelta(days=days_back)
    months = sorted({(start + timedelta(days=i)).strftime("%Y-%m") for i in range(days_back + 2)})
    since = start.isoformat()

    # Flyt: snitt per time per forbindelse, siste 7 dager
    hourly = {}
    for r in read_csvs("flow", months):
        if r["time_utc"] < since:
            continue
        k = (r["time_utc"][:13] + ":00Z", r["from"], r["to"])
        hourly.setdefault(k, []).append(float(r["mw"]))
    # Timer/linjer uten Statnett-måling fylles med ENTSO-E (samme retning, timesverdi)
    for r in read_entsoe("flows", days_back):
        if r["time_utc"] >= since:
            hourly.setdefault((r["time_utc"], r["from"], r["to"]), [float(r["mw"])])
    flow_hist =[{"t": t, "from": a, "to": b, "mw": round(sum(v) / len(v), 1)}
                 for (t, a, b), v in sorted(hourly.items())]

    prices = [{"t": r["time_start"], "area": r["area"], "nok": float(r["nok_per_kwh"])}
              for r in read_csvs("prices", months) if r["time_start"] >= since]

    nordic_hist = [{k: (r[k] if k in ("time_utc", "country") else int(r[k])) for k in NORDIC_HEADER}
                   for r in read_csvs("nordic", months) if r["country"] == "NO" and r["time_utc"] >= since]

    # Linjer Statnett ikke ga tall for nå: siste ENTSO-E-time (ca. 1 t forsinket), merket med src
    have, last = {(f["from"], f["to"]) for f in flow}, {}
    for r in read_entsoe("flows", 1):
        k = (r["from"], r["to"])
        if k not in have and r["time_utc"] >= last.get(k, {}).get("time_utc", ""):
            last[k] = r
    flow = flow + [{"time_utc": r["time_utc"], "from": r["from"], "to": r["to"], "mw": float(r["mw"]), "src": "ENTSO-E"}
                   for r in sorted(last.values(), key=lambda r: (r["from"], r["to"]))]

    latest = {"generated_utc":datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
              "flow_now": flow, "nordic_now": nordic, "flow_hourly": flow_hist,
              "prices": prices, "norway_balance": nordic_hist,
              "reservoir": reservoir_summary(), "situation": situation,
              "consumption_last_day": consumption_last_day(), "no2_weekly": no2_weekly(),
              "entsoe": entsoe_summary(nok_per_eur_now(months))}
    (DATA / "latest.json").write_text(json.dumps(latest, separators=(",", ":")), encoding="utf-8")
    print(f"latest.json skrevet ({len(flow_hist)} flyttimer, {len(prices)} priser)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", type=int, default=0, help="dager bakover for priser og forbruk")
    args = ap.parse_args()

    today = date.today()
    flow, nordic = [], []
    for name, fn in [("flyt", fetch_flow), ("produksjon/forbruk", fetch_nordic)]:
        try:
            res = fn()
            if name == "flyt":
                flow = res
            else:
                nordic = res
        except Exception as e:
            report(name, e)

    back = max(args.backfill, 1)
    try:
        fetch_prices([today + timedelta(days=i) for i in range(-back, 2)])
    except Exception as e:
        report("priser", e)
    try:
        fetch_consumption(today - timedelta(days=max(args.backfill, 7)), today)
    except Exception as e:
        report("forbruk", e)
    try:
        fetch_reservoir(full=args.backfill > 0)
    except Exception as e:
        report("magasin", e)
    situation = []
    try:
        situation = fetch_situation()
    except Exception as e:
        report("kraftsituasjon", e)

    try:
        fetch_energinet_dk1(max(args.backfill, 2))
    except Exception as e:
        report("energinet DK1", e)
    try:
        fetch_nsl(max(args.backfill, 2))
    except Exception as e:
        report("elexon NSL", e)

    # ENTSO-E: én gang i timen (kjøringen i første kvarter; data publiseres med ca. 1 t forsinkelse) og ved backfill.
    # Ekstern starter (cron-job.org) bruker workflow_dispatch hvert kvarter, så "manuell" kan ikke brukes som kriterium.
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if not os.environ.get("ENTSOE_TOKEN"):
        print("ENTSO-E: ENTSOE_TOKEN mangler, hopper over")
    elif args.backfill or datetime.now(timezone.utc).minute < 15:
        start = now - timedelta(days=min(max(args.backfill, 2), 7))
        if args.backfill > 7:  # lenger bakover: bare flyt (til ukeoversikten), i én spørring per retning
            entsoe.fetch_all(now - timedelta(days=args.backfill), start, upsert, DATA, print, report, kinds=("flyt",))
        while start < now:  # i bolker på 7 dager for å holde svarene små
            end = min(start + timedelta(days=7), now)
            entsoe.fetch_all(start, end, upsert, DATA, print, report)
            start = end
        try:
            entsoe.outages(DATA, print, errors)
        except Exception as e:
            report("entsoe utkoblinger", e)

    build_latest(flow, nordic, situation)

    for d in down:  # «::warning::» vises som gul advarsel på kjøringen i GitHub, uten å gjøre den rød
        print(f"::warning::Kilde nede: {d}")
    if errors:
        print("\nFEIL:", *errors, sep="\n  ", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
