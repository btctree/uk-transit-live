"""NaPTAN adapter — every public transport stop in Great Britain.

Free, keyless, OGL: https://beta-naptan.dft.gov.uk. The ~100MB national CSV is
downloaded once, reduced to the fields we need, cached on disk, and indexed
into a coarse lat/lon grid for fast viewport queries.
"""
import asyncio
import csv
import io
import json
import math
from pathlib import Path

import httpx

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(exist_ok=True)
CSV_URL = "https://beta-naptan.dft.gov.uk/Download/National/csv"
# bus/coach stop points + tram/metro platforms & access points
STOP_TYPES = {"BCT", "BCS", "BCQ", "TMU", "PLT", "MET"}

_index: dict | None = None
_status = {"state": "idle", "count": 0}


def status() -> dict:
    return dict(_status)


def _cell(lat: float, lon: float) -> str:
    return f"{int(lat * 20)}:{int(lon * 20)}"


def _load_from_disk() -> bool:
    f = DATA_DIR / "stops_gb.json"
    if not f.exists():
        return False
    stops = json.loads(f.read_text(encoding="utf-8"))
    cells: dict[str, list[int]] = {}
    names_l: list[str] = []
    full_l: list[str] = []
    for i, s in enumerate(stops):
        cells.setdefault(_cell(s[3], s[4]), []).append(i)
        nl = s[1].lower()
        il = s[2].lower() if s[2] else ""
        names_l.append(nl)
        full_l.append(f"{nl} {il}" if il else nl)
    global _index, _by_id
    _index = {"stops": stops, "cells": cells, "names_l": names_l, "full_l": full_l}
    _by_id = None
    _status.update(state="ready", count=len(stops))
    return True


def _parse_csv(text: str) -> list:
    stops = []
    rdr = csv.DictReader(io.StringIO(text))
    for row in rdr:
        if (row.get("Status") or "active").strip().lower() not in ("active", "act", ""):
            continue
        if (row.get("StopType") or "").strip() not in STOP_TYPES:
            continue
        try:
            lat = float(row["Latitude"])
            lon = float(row["Longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        stops.append([
            (row.get("ATCOCode") or "").strip(),
            (row.get("CommonName") or "").strip(),
            (row.get("Indicator") or "").strip(),
            round(lat, 5),
            round(lon, 5),
        ])
    return stops


async def ensure(client: httpx.AsyncClient) -> None:
    """Idempotent: load the disk cache, or download+build it once."""
    if _status["state"] in ("ready", "downloading"):
        return
    if await asyncio.to_thread(_load_from_disk):
        return
    _status["state"] = "downloading"
    try:
        r = await client.get(CSV_URL, timeout=900, follow_redirects=True,
                             headers={"User-Agent": "uk-transit-live/0.1"})
        r.raise_for_status()
        text = r.content.decode("utf-8-sig", errors="replace")
        stops = await asyncio.to_thread(_parse_csv, text)  # CPU-heavy: off the loop
        (DATA_DIR / "stops_gb.json").write_text(json.dumps(stops), encoding="utf-8")
        _load_from_disk()
    except Exception:
        _status["state"] = "error"


def in_bbox(min_lon: float, min_lat: float, max_lon: float, max_lat: float,
            limit: int = 400) -> list | None:
    """Stops inside a bbox (None while the index isn't ready)."""
    if _index is None:
        return None
    la0, la1 = int(min_lat * 20), int(max_lat * 20)
    lo0, lo1 = int(min_lon * 20), int(max_lon * 20)
    if (la1 - la0 + 1) * (lo1 - lo0 + 1) > 2500:
        return []  # viewport far too wide for stop display — zoom in
    out = []
    for la in range(la0, la1 + 1):
        for lo in range(lo0, lo1 + 1):
            for i in _index["cells"].get(f"{la}:{lo}", []):
                s = _index["stops"][i]
                if min_lat <= s[3] <= max_lat and min_lon <= s[4] <= max_lon:
                    out.append(s)
                    if len(out) >= limit:
                        return out
    return out


_by_id: dict[str, list] | None = None


def by_id(atco: str):
    """Look up one stop by ATCO code (None if index not ready / unknown)."""
    global _by_id
    if _index is None:
        return None
    if _by_id is None:
        _by_id = {s[0]: s for s in _index["stops"]}
    return _by_id.get(atco)


def search(query: str, lat: float | None = None, lon: float | None = None,
           limit: int = 4) -> list[dict]:
    """Fast in-RAM stop search across ~348k GB stops, biased by distance to
    (lat, lon) when provided. Matches every whitespace token against stop name
    and stand/direction indicator."""
    if _index is None:
        return []
    q = " ".join(query.strip().lower().split())
    if len(q) < 2:
        return []
    tokens = q.split(" ")
    stops = _index["stops"]
    names_l = _index["names_l"]
    full_l = _index["full_l"]

    has_loc = lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
    cos_lat = math.cos(math.radians(lat)) if has_loc else 1.0

    # Fast path for single-token queries avoids inner loop overhead.
    if len(tokens) == 1:
        t0 = tokens[0]
        hit_idxs = [i for i, fl in enumerate(full_l) if t0 in fl]
    else:
        t0, rest = tokens[0], tokens[1:]
        hit_idxs = [i for i, fl in enumerate(full_l)
                    if t0 in fl and all(tk in fl for tk in rest)]

    if not hit_idxs:
        return []

    scored: list[tuple[float, int, float | None]] = []
    for i in hit_idxs:
        s = stops[i]
        nl = names_l[i]
        # Small match-quality bonus (in metres) so among nearby stops, exact
        # or prefix matches outrank mid-word matches, while distance still wins
        # across towns.
        match_penalty = 0.0 if nl == q else (120.0 if nl.startswith(q) else 350.0)
        if has_loc:
            dm = math.hypot((s[3] - lat) * 111000.0, (s[4] - lon) * 111000.0 * cos_lat)
            score = dm + match_penalty
        else:
            dm = None
            score = match_penalty * 10.0 + len(nl)
        scored.append((score, i, dm))

    scored.sort(key=lambda x: x[0])
    out: list[dict] = []
    for _, i, dm in scored[:limit]:
        s = stops[i]
        out.append({
            "kind": "stop",
            "id": s[0],
            "name": s[1],
            "indicator": s[2],
            "lat": s[3],
            "lon": s[4],
            "distM": round(dm) if dm is not None else None,
        })
    return out
