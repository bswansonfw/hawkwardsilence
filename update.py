#!/usr/bin/env python3
"""BirdWeather PUC dashboard: fetch station data and build the site.

Version 1.0
Standard library only. Reads the station token from BIRDWEATHER_TOKEN and never
writes it anywhere. Coordinates are used in memory (rounded to 0.1 degree) to work
out sunrise and sunset, and are never saved or published.

Optional settings (environment variables):
  STATION_NAME  title shown on the page
  STATION_TZ    e.g. America/Los_Angeles (otherwise taken from the station)
  START_DATE    YYYY-MM-DD, first day to fetch (otherwise found automatically)
  HIDE_SPECIES  comma-separated common names to leave out of all saved data
"""
import csv, json, math, os, shutil, sys, time
import urllib.error, urllib.parse, urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.0"
BASE = os.environ.get("BIRDWEATHER_BASE", "https://app.birdweather.com")
TOKEN = os.environ.get("BIRDWEATHER_TOKEN", "").strip()
BUDGET_S = int(os.environ.get("BUDGET_SECONDS", "2400"))
PAUSE_S = float(os.environ.get("PAUSE_SECONDS", "0.25"))
SETTLE_DAYS = 3          # re-fetch recent days, so late uploads are picked up
EMPTY_DAYS_STOP = 60     # without a known start date, stop after this many empty days
DATA, SITE = Path("data"), Path("site")
ENV = {  # saved name -> API name
    "temperature": "temperature", "humidity": "humidity", "pressure": "barometricPressure",
    "sound": "soundPressureLevel", "aqi": "aqi", "eco2": "eco2", "voc": "voc"}
KEYS = list(ENV) + ["light"]
HIDE = {s.strip().lower() for s in os.environ.get("HIDE_SPECIES", "").split(",") if s.strip()}


class ApiError(Exception):
    pass


def request(path, body=None):
    """GET or POST JSON with retries. Error text never contains the URL or token."""
    headers = {"Accept": "application/json", "User-Agent": f"puc-dashboard/{VERSION}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    why = "unknown error"
    for attempt in range(5):
        wait = 2 ** attempt
        try:
            req = urllib.request.Request(BASE + path, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
            time.sleep(PAUSE_S)
            return out
        except urllib.error.HTTPError as e:
            why = f"HTTP {e.code}"
            if e.code in (401, 403, 404):
                raise ApiError(f"{why}: BirdWeather refused the request. Check the token.") from None
            if e.code < 500 and e.code != 429:
                raise ApiError(why) from None
            retry = e.headers.get("Retry-After", "")
            wait = min(int(retry), 120) if retry.isdigit() else wait
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            why = type(e).__name__
        time.sleep(wait)
    raise ApiError(f"BirdWeather did not answer after 5 tries ({why})")


def rest(path, **params):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    return request(f"/api/v1/stations/{urllib.parse.quote(TOKEN, safe='')}/{path}" + (f"?{q}" if q else ""))


def graphql(query, variables):
    out = request("/graphql", {"query": query, "variables": variables})
    if out.get("errors"):
        raise ApiError("GraphQL: " + "; ".join(str(e.get("message")) for e in out["errors"])[:300])
    return out["data"]


def parse_ts(s, tz):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(tz)


def fetch_day(day, tz):
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz) - timedelta(seconds=1)
    seen, cursor = {}, None
    while True:
        page = rest("detections", limit=100, cursor=cursor,
                    **{"from": start.isoformat(), "to": end.isoformat()}).get("detections") or []
        new = [d for d in page if d["id"] not in seen]
        for d in new:
            seen[d["id"]] = d
        if not new or len(page) < 100:
            break
        cursor = page[-1]["id"]
    return [d for d in seen.values() if parse_ts(d["timestamp"], tz).date() == day]


HISTORY = """query($id: ID!, $after: String, $period: InputDuration) {
  station(id: $id) { sensors { h: %s(first: 500, after: $after, period: $period) {
    nodes { timestamp %s } pageInfo { hasNextPage endCursor } } } } }"""


def fetch_sensor(station, day, tz, history, fields, sums):
    """Add one day of readings to sums[(date, hour)][name] = [total, n]."""
    after, period = None, {"from": day.isoformat(), "to": (day + timedelta(days=1)).isoformat()}
    q = HISTORY % (history, " ".join(fields.values()))
    while True:
        sensors = graphql(q, {"id": str(station), "after": after, "period": period})["station"]["sensors"]
        conn = (sensors or {}).get("h") or {}
        for n in conn.get("nodes") or []:
            if not n or not n.get("timestamp"):
                continue
            t = parse_ts(n["timestamp"], tz)
            for name, api in fields.items():
                if n.get(api) is not None:
                    c = sums[(t.date(), t.hour)][name]
                    c[0] += n[api]
                    c[1] += 1
        info = conn.get("pageInfo") or {}
        if not info.get("hasNextPage") or info.get("endCursor") in (None, after):
            return
        after = info["endCursor"]


def read_csv(p):
    if not p.exists():
        return []
    with p.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(p, fields, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def write_json(p, obj, **kw):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, **kw), encoding="utf-8")


def read_json(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


ENV_FIELDS = ["hour"] + [c for k in KEYS for c in (k, k + "_n")]


def merge_env(sums):
    """Keep, for every hour and variable, the mean built from the most readings."""
    by_day = defaultdict(dict)
    for (d, h), vals in sums.items():
        by_day[d][h] = vals
    for d, hours in by_day.items():
        p = DATA / "environment" / f"{d}.csv"
        rows = {int(r["hour"]): r for r in read_csv(p)}
        for h, vals in hours.items():
            row = rows.setdefault(h, {"hour": h})
            for k, (total, n) in vals.items():
                if n >= int(row.get(k + "_n") or 0):
                    row[k], row[k + "_n"] = round(total / n, 2), n
        write_csv(p, ENV_FIELDS, [rows[h] for h in sorted(rows)])


def sun_minutes(day, lat, lon, tz):
    """Sunrise and sunset in local minutes after midnight (NOAA equations, ~1-2 min)."""
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                   - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
           + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    x = math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(dec)) - math.tan(la) * math.tan(dec)
    if abs(x) > 1:
        return None
    ha = math.degrees(math.acos(x))
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=tz)
    off = noon.utcoffset().total_seconds() / 60
    return [round(720 - 4 * (lon + ha) - eq + off), round(720 - 4 * (lon - ha) - eq + off)]


def needs_fetch(manifest, kind, day):
    got = manifest[kind].get(day.isoformat())
    return got is None or date.fromisoformat(got) < day + timedelta(days=SETTLE_DAYS)


def fetch_all():
    began = time.time()
    manifest = read_json(DATA / "manifest.json", {"detections": {}, "environment": {}})
    species = read_json(DATA / "species.json", {})
    sun = read_json(DATA / "sun.json", {})

    latest = (rest("detections", limit=1).get("detections") or [None])[0]
    if not latest:
        raise ApiError("The station has no detections yet.")
    station = latest.get("stationId") or latest.get("station_id")
    lat, lon = latest.get("lat"), latest.get("lon")
    tz_name, first = os.environ.get("STATION_TZ", "").strip(), None
    if station:
        try:
            s = graphql("query($id: ID!) { station(id: $id) { timezone earliestDetectionAt } }",
                        {"id": str(station)})["station"] or {}
            tz_name, first = tz_name or s.get("timezone") or "", s.get("earliestDetectionAt")
        except ApiError as e:
            print("Station details unavailable:", e)
    tz = ZoneInfo(tz_name or "America/Los_Angeles")
    start = os.environ.get("START_DATE", "").strip()
    start = date.fromisoformat(start) if start else parse_ts(first, tz).date() if first else None
    today, day = datetime.now(tz).date(), datetime.now(tz).date()
    env_ok, empty = bool(station), 0

    while (start is None or day >= start) and (start or empty < EMPTY_DAYS_STOP):
        if time.time() - began > BUDGET_S:
            print(f"Time budget used. Older days continue next run, from {day}.")
            break
        key, stamp = day.isoformat(), today.isoformat()
        p = DATA / "detections" / f"{key}.csv"
        if needs_fetch(manifest, "detections", day):
            rows = []
            for d in fetch_day(day, tz):
                sp = d.get("species") or {}
                name = sp.get("commonName") or "Unknown"
                if name.lower() in HIDE:
                    continue
                species[str(sp.get("id"))] = {"c": name, "s": sp.get("scientificName") or "",
                                              "g": sp.get("classification") or ""}
                rows.append({"time": parse_ts(d["timestamp"], tz).strftime("%H:%M:%S"),
                             "species_id": sp.get("id"), "species": name,
                             "confidence": round(d.get("confidence") or 0, 3),
                             "score": d.get("score"), "detection_id": d["id"]})
            rows.sort(key=lambda r: (r["time"], r["detection_id"]))
            write_csv(p, ["time", "species_id", "species", "confidence", "score", "detection_id"], rows)
            manifest["detections"][key] = stamp
            print(key, len(rows), "detections")
        empty = 0 if read_csv(p) else empty + 1
        if env_ok and needs_fetch(manifest, "environment", day):
            sums = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
            try:
                fetch_sensor(station, day, tz, "environmentHistory", ENV, sums)
                fetch_sensor(station, day, tz, "lightHistory", {"light": "clear"}, sums)
                merge_env(sums)
                manifest["environment"][key] = stamp
            except ApiError as e:
                print("Sensor history unavailable, continuing without it:", e)
                env_ok = False
        if key not in sun and lat is not None and lon is not None:
            sun[key] = sun_minutes(day, round(float(lat), 1), round(float(lon), 1), tz)
        # Saved every day, so an interrupted run loses nothing.
        write_json(DATA / "manifest.json", manifest, indent=0, sort_keys=True)
        write_json(DATA / "species.json", species, indent=0, sort_keys=True)
        write_json(DATA / "sun.json", sun, sort_keys=True)
        day -= timedelta(days=1)


def build():
    """Pack saved CSVs into site/data.json for the page."""
    files = {p.stem: read_csv(p) for p in sorted((DATA / "detections").glob("*.csv"))}
    used = [d for d, r in files.items() if r]
    SITE.mkdir(exist_ok=True)
    shutil.copy("index.html", SITE / "index.html")
    if not used:
        write_json(SITE / "data.json", {"days": []})
        return
    d0, d1 = date.fromisoformat(used[0]), date.fromisoformat(max(files))
    days = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
    meta, sun = read_json(DATA / "species.json", {}), read_json(DATA / "sun.json", {})
    index, species, flat = {}, [], []
    for di, d in enumerate(days):
        cells = defaultdict(int)
        for r in files.get(d, []):
            sid = r["species_id"]
            if r["species"].lower() in HIDE:
                continue
            if sid not in index:
                index[sid] = len(species)
                species.append(meta.get(sid) or {"c": r["species"], "s": "", "g": ""})
            h, m = int(r["time"][:2]), int(r["time"][3:5])
            conf = min(19, int(float(r["confidence"]) * 20 + 1e-9))
            cells[((h * 60 + m) // 10, index[sid], conf)] += 1
        for (slot, sp, conf), n in sorted(cells.items()):
            flat += [di, slot, sp, conf, n]
    env = {k: [None] * (len(days) * 24) for k in KEYS}
    for di, d in enumerate(days):
        for r in read_csv(DATA / "environment" / f"{d}.csv"):
            for k in KEYS:
                if r.get(k) not in (None, ""):
                    env[k][di * 24 + int(r["hour"])] = float(r[k])
    temps = sorted(v for v in env["temperature"] if v is not None)
    if temps and temps[len(temps) // 2] > 45:   # a median this high can only be Fahrenheit
        env["temperature"] = [None if v is None else round((v - 32) / 1.8, 2) for v in env["temperature"]]
    write_json(SITE / "data.json", {
        "version": VERSION, "name": os.environ.get("STATION_NAME", "").strip(),
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "days": days, "missing": [i for i, d in enumerate(days) if d not in files],
        "species": species, "rows": flat, "sun": [sun.get(d) for d in days],
        "env": {k: v for k, v in env.items() if any(x is not None for x in v)},
    }, separators=(",", ":"))
    print(f"Built site: {len(days)} days, {len(species)} species, {sum(flat[4::5])} detections")


if __name__ == "__main__":
    failed = None
    if not TOKEN:
        failed = "BIRDWEATHER_TOKEN is not set. Add it under Settings > Secrets and variables > Actions."
    else:
        try:
            fetch_all()
        except ApiError as e:
            failed = str(e)
    build()
    if failed:
        print("ERROR:", failed)
        # With saved data the site stays up; without any, fail loudly.
        sys.exit(0 if any((DATA / "detections").glob("*.csv")) else 1)
