"""Henting fra ENTSO-E Transparency Platform (krever ENTSOE_TOKEN i miljøet).

Lagrer dagsfiler (UTC-dato) under data/entsoe/<type>/YYYY-MM-DD.csv, slik at hver kjøring
bare endrer de siste dagenes små filer i git.
"""
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

API = "https://web-api.tp.entsoe.eu/api"
EIC = {
    "NO1": "10YNO-1--------2", "NO2": "10YNO-2--------T", "NO3": "10YNO-3--------J",
    "NO4": "10YNO-4--------9", "NO5": "10Y1001A1001A48H",
    "SE1": "10Y1001A1001A44P", "SE2": "10Y1001A1001A45N", "SE3": "10Y1001A1001A46L",
    "FI": "10YFI-1--------U", "DK1": "10YDK-1--------W", "DE": "10Y1001A1001A82H", "NL": "10YNL----------L",
}
NO_ZONES = ["NO1", "NO2", "NO3", "NO4", "NO5"]
NEIGHBOURS = ["SE1", "SE2", "SE3", "FI", "DK1", "DE", "NL"]  # GB mangler i ENTSO-E etter Brexit
# Forbindelser (fra, til) som i Statnett-dataene; GB utelatt
LINKS = [("NO1", "NO2"), ("NO1", "NO3"), ("NO1", "NO5"), ("NO1", "SE3"), ("NO2", "DE"), ("NO2", "DK1"),
         ("NO2", "NL"), ("NO2", "NO5"), ("NO3", "NO4"), ("NO3", "NO5"), ("NO3", "SE2"), ("NO4", "FI"),
         ("NO4", "SE1"), ("NO4", "SE2")]
# ENTSO-E produksjonstyper (psrType) gruppert i kategorier
PSR = {"B01": "bio", "B02": "coal", "B03": "coal", "B04": "gas", "B05": "coal", "B06": "oil", "B07": "oil",
       "B08": "oil", "B09": "other", "B10": "hydro", "B11": "hydro", "B12": "hydro", "B13": "other",
       "B14": "nuclear", "B15": "other", "B16": "solar", "B17": "other", "B18": "wind", "B19": "wind",
       "B20": "other", "B25": "other"}
RES = {"PT15M": timedelta(minutes=15), "PT30M": timedelta(minutes=30), "PT60M": timedelta(hours=1),
       "P1D": timedelta(days=1), "P7D": timedelta(days=7)}


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return c
    return None


def _ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def query(params, start, end):
    """Returnerer liste av (attributter, [(tid_utc, verdi)]) per TimeSeries. Tom liste hvis ingen data."""
    body = _raw(params, start, end)
    root = ET.fromstring(body)
    if _local(root.tag) == "Acknowledgement_MarketDocument":
        text = (_find(root, "text").text or "") if _find(root, "text") is not None else ""
        if "No matching data" in text:
            return []
        raise RuntimeError(f"ENTSO-E: {text.strip()[:200]}")
    out = []
    for ts in (c for c in root if _local(c.tag) == "TimeSeries"):
        attrs = {}
        for c in ts.iter():
            n = _local(c.tag)
            if n in ("in_Domain.mRID", "out_Domain.mRID", "inBiddingZone_Domain.mRID",
                     "outBiddingZone_Domain.mRID", "psrType", "curveType"):
                attrs[n] = c.text
        points = []
        for per in (c for c in ts if _local(c.tag) == "Period"):
            ti = _find(per, "timeInterval")
            t0, t1 = _ts(_find(ti, "start").text), _ts(_find(ti, "end").text)
            step = RES[_find(per, "resolution").text]
            vals = {}
            for pt in (c for c in per if _local(c.tag) == "Point"):
                pos = int(_find(pt, "position").text)
                v = _find(pt, "price.amount")
                v = v if v is not None else _find(pt, "quantity")
                vals[pos] = float(v.text)
            # Kurvetype A03: posisjoner kan mangle når verdien er lik forrige -> fyll fremover
            n = round((t1 - t0) / step)
            last = None
            for pos in range(1, n + 1):
                last = vals.get(pos, last)
                if last is not None:
                    points.append((t0 + step * (pos - 1), last))
        out.append((attrs, points))
    return out


def hourly(points):
    """Snitt per time (MW-verdier / priser) fra 15-min eller timesoppløsning.
    Timer med færre punkter enn de andre (f.eks. siste, halvferdige time) droppes: de gir feil snitt."""
    acc = {}
    for t, v in points:
        h = t.replace(minute=0)
        acc.setdefault(h, []).append(v)
    full = max((len(v) for v in acc.values()), default=0)
    return {h: sum(v) / len(v) for h, v in acc.items() if len(v) == full}


class SourceDown(Exception):
    """ENTSO-E ga ikke gyldig svar etter 3 forsøk: feil hos dem, ikke i koden."""


def _raw(params, start, end):
    """Rå svar (bytes) fra ENTSO-E: XML, eller zip med én XML per melding (utkoblinger).
    Prøver inntil 3 ganger ved 429/5xx, nettverksfeil, intern feil hos ENTSO-E («An unexpected error
    occurred») eller svar som verken er XML eller zip; deretter SourceDown."""
    p = {"securityToken": os.environ["ENTSOE_TOKEN"], **params,
         "periodStart": start.strftime("%Y%m%d%H%M"), "periodEnd": end.strftime("%Y%m%d%H%M")}
    url = API + "?" + urllib.parse.urlencode(p)
    why = ""
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            body, why = e.read(), f"HTTP {e.code}"
            if e.code != 429 and e.code < 500 and b"An unexpected error occurred" not in body[:1000]:
                return body  # 4xx: ENTSO-E forklarer i en XML-kvittering
            continue
        except (urllib.error.URLError, TimeoutError) as e:
            why = repr(e)
            continue
        head = body.lstrip()[:15].lower()
        if b"An unexpected error occurred" in body[:1000]:
            why = "ENTSO-E: An unexpected error occurred"
        elif body[:2] == b"PK" or (head[:1] == b"<" and not head.startswith((b"<html", b"<!doctype html"))):
            return body
        else:
            why = f"svar starter med {body[:60]!r}"
    raise SourceDown(f"ENTSO-E svarte ikke etter 3 forsøk ({why})")


def _text(el, name):
    c = _find(el, name)
    return c.text.strip() if c is not None and c.text else None


def outages(data_dir, log, errors):
    """Aktive og planlagte utkoblinger/reduksjoner på utenlandsforbindelsene (A78), nå til +30 dager.
    Skriver data/entsoe/outages.json (øyeblikksbilde, ikke historikk)."""
    import io
    import json
    import zipfile
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    links = [(a, b) for a, b in LINKS if not b.startswith("NO")]
    found = {}

    def one(pair):
        a, b = pair
        docs = []
        for src, dst in ((a, b), (b, a)):
            body = _raw({"documentType": "A78", "out_Domain": EIC[src], "in_Domain": EIC[dst]},
                        now - timedelta(days=1), now + timedelta(days=30))
            if body[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(body)) as z:
                    docs += [(pair, src, dst, z.read(n)) for n in z.namelist()]
            else:
                docs.append((pair, src, dst, body))
        return docs

    with ThreadPoolExecutor(max_workers=4) as ex:
        all_docs = [d for ds in ex.map(one, links) for d in ds]
    for (a, b), src, dst, body in all_docs:
        try:
            item = _outage_item(a, b, src, dst, body, now, errors)
        except Exception as e:  # én rar melding skal ikke stoppe resten
            errors.append(f"entsoe utkobling {src}->{dst}: kunne ikke lese melding ({e!r}; svar starter med {body[:80]!r})")
            continue
        if item is None:
            continue
        key = (item["mrid"], item["direction"])
        if key not in found or found[key]["rev"] < item["rev"]:
            found[key] = item
    items = sorted((i for i in found.values() if not i["cancelled"] and (i["end"] or "9") > now.strftime("%Y-%m-%dT%H:%MZ")),
                   key=lambda i: (i["start"] or "", i["link"]))
    (data_dir / "entsoe").mkdir(parents=True, exist_ok=True)
    (data_dir / "entsoe" / "outages.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"entsoe utkoblinger: {len(all_docs)} dokumenter, {len(items)} aktive/kommende")


def _outage_item(a, b, src, dst, body, now, errors):
    root = ET.fromstring(body)
    if _local(root.tag) == "Acknowledgement_MarketDocument":
        text = _text(root, "text") or ""
        if "No matching data" not in text:
            errors.append(f"entsoe utkoblinger {src}->{dst}: {text[:150]}")
        return None
    mrid, rev = _text(root, "mRID"), int(_text(root, "revisionNumber") or 0)
    status = _text(_find(root, "docStatus"), "value") if _find(root, "docStatus") is not None else None
    ts = _find(root, "TimeSeries")
    if ts is None:
        return None
    s_d, s_t = _text(ts, "start_DateAndOrTime.date"), _text(ts, "start_DateAndOrTime.time") or "00:00:00Z"
    e_d, e_t = _text(ts, "end_DateAndOrTime.date"), _text(ts, "end_DateAndOrTime.time") or "00:00:00Z"
    periods = []  # [start, end, mw] fra hver Available_Period
    for ap in (e for e in ts.iter() if _local(e.tag) == "Available_Period"):
        ti = _find(ap, "timeInterval")
        p0 = datetime.strptime(_text(ti, "start"), "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
        p1 = datetime.strptime(_text(ti, "end"), "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
        pts = sorted((int(_text(p, "position")), float(_text(p, "quantity"))) for p in ap if _local(p.tag) == "Point")
        step = RES.get(_text(ap, "resolution"))
        if step is None:  # ukjent oppløsning (f.eks. P1Y): bruk bare første verdi for hele intervallet
            step, pts = p1 - p0, pts[:1]
        for k, (pos, q) in enumerate(pts):
            a0 = p0 + (pos - 1) * step
            if a0 >= p1:
                break
            a1 = min(p1, p0 + (pts[k + 1][0] - 1) * step) if k + 1 < len(pts) else p1
            if periods and periods[-1][2] == q and periods[-1][1] == a0:
                periods[-1][1] = a1
            else:
                periods.append([a0, a1, q])
    now_q = [q for a0, a1, q in periods if a0 <= now < a1]
    qty = [q for _, _, q in periods]
    item = {"link": f"{a}-{b}", "direction": f"{src}->{dst}", "mrid": mrid, "rev": rev,
            "cancelled": status == "A09", "type": {"A53": "planlagt", "A54": "feil/uforutsett"}.get(_text(ts, "businessType"), _text(ts, "businessType")),
            "start": f"{s_d}T{s_t[:5]}Z" if s_d else None, "end": f"{e_d}T{e_t[:5]}Z" if e_d else None,
            "asset": _text(root, "name"), "reason": _text(_find(root, "Reason"), "text") if _find(root, "Reason") is not None else None,
            "available_mw": min(qty) if qty else None, "available_now": now_q[0] if now_q else None,
            "periods": [[a0.strftime("%Y-%m-%dT%H:%MZ"), a1.strftime("%Y-%m-%dT%H:%MZ"), q] for a0, a1, q in periods][:40]}
    return item


def fetch_all(start, end, upsert, data_dir, log, report, kinds=("priser", "forbruk", "produksjon", "flyt")):
    """Henter priser, forbruk, produksjon per type og fysisk flyt for [start, end).
    Feil sendes til report(navn, unntak), som skiller «kilden er nede» fra feil i koden."""
    def save(kind, header, keys, rows):
        zones = NO_ZONES + NEIGHBOURS if kind != "flows" else [f"{a}-{b}" for a, b in LINKS]
        have = {r.get("zone") or f"{r['from']}-{r['to']}" for r in rows}
        if missing := [z for z in zones if z not in have]:
            log(f"entsoe {kind}: ingen data for {', '.join(missing)}")
        by_day = {}
        for r in rows:
            by_day.setdefault(r["time_utc"][:10], []).append(r)
        return sum(upsert(data_dir / "entsoe" / kind / f"{d}.csv", header, keys, rs) for d, rs in by_day.items())

    def iso(t):
        return t.strftime("%Y-%m-%dT%H:%MZ")

    def run(name, fn):
        try:
            fn()
        except Exception as e:
            report(f"entsoe {name}", e)

    zones = NO_ZONES + NEIGHBOURS

    def pmap(fn, items):
        """ENTSO-E svarer tregt (flere sekunder per forespørsel); 6 parallelle holder oss langt under 400/min."""
        with ThreadPoolExecutor(max_workers=6) as ex:
            return list(ex.map(fn, items))

    # Priser (day-ahead), EUR/MWh per time; inkluderer morgendagen
    def prices():
        def one(z):
            return [{"time_utc": iso(h), "zone": z, "eur_mwh": round(v, 2)}
                    for _, pts in query({"documentType": "A44", "in_Domain": EIC[z], "out_Domain": EIC[z]},
                                        start, end + timedelta(days=1))
                    for h, v in hourly(pts).items()]
        rows = [r for rs in pmap(one, zones) for r in rs]
        log(f"entsoe priser: {len(rows)} timer, {save('prices', ['time_utc', 'zone', 'eur_mwh'], ['time_utc', 'zone'], rows)} nye/endrede")

    # Faktisk forbruk per prisområde (MW, timesnitt)
    def load():
        def one(z):
            return [{"time_utc": iso(h), "zone": z, "mw": round(v)}
                    for _, pts in query({"documentType": "A65", "processType": "A16", "outBiddingZone_Domain": EIC[z]}, start, end)
                    for h, v in hourly(pts).items()]
        rows = [r for rs in pmap(one, zones) for r in rs]
        log(f"entsoe forbruk: {len(rows)} timer, {save('load', ['time_utc', 'zone', 'mw'], ['time_utc', 'zone'], rows)} nye/endrede")

    # Produksjon per kategori (MW, timesnitt); serier med outBiddingZone er forbruk (pumping) og hoppes over
    def generation():
        def one(z):
            acc = {}
            series = query({"documentType": "A75", "processType": "A16", "in_Domain": EIC[z]}, start, end)
            if not series or all("inBiddingZone_Domain.mRID" not in a for a, _ in series):
                log(f"entsoe produksjon {z}: {len(series)} serier, eksempel {series[0][0] if series else '-'}")
            for attrs, pts in series:
                if "outBiddingZone_Domain.mRID" in attrs and "inBiddingZone_Domain.mRID" not in attrs:
                    continue
                cat = PSR.get(attrs.get("psrType"), "other")
                for h, v in hourly(pts).items():
                    acc[(h, cat)] = acc.get((h, cat), 0) + v
            return [{"time_utc": iso(h), "zone": z, "type": c, "mw": round(v)} for (h, c), v in acc.items()]
        rows = [r for rs in pmap(one, zones) for r in rs]
        log(f"entsoe produksjon: {len(rows)} rader, {save('generation', ['time_utc', 'zone', 'type', 'mw'], ['time_utc', 'zone', 'type'], rows)} nye/endrede")

    # Fysisk flyt per forbindelse: mw > 0 = fra 'from' til 'to' (samme fortegn som Statnett-filene)
    def flows():
        def one(link):
            a, b = link
            net = {}
            for src, dst, sign in ((a, b, 1), (b, a, -1)):
                for _, pts in query({"documentType": "A11", "out_Domain": EIC[src], "in_Domain": EIC[dst]}, start, end):
                    for h, v in hourly(pts).items():
                        net[h] = net.get(h, 0) + sign * v
            return [{"time_utc": iso(h), "from": a, "to": b, "mw": round(v)} for h, v in net.items()]
        rows = [r for rs in pmap(one, LINKS) for r in rs]
        log(f"entsoe flyt: {len(rows)} timer, {save('flows', ['time_utc', 'from', 'to', 'mw'], ['time_utc', 'from', 'to'], rows)} nye/endrede")

    for name, fn in [("priser", prices), ("forbruk", load), ("produksjon", generation), ("flyt", flows)]:
        if name in kinds:
            run(name, fn)
