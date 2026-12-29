"""Unified £0 UK search adapter.

Combines four free, keyless, open-licensed sources behind one fast endpoint:
  1. National Rail stations (local rail_stations.json — 0 ms, UK-wide, incl. CRS)
  2. GB bus/tram stops (local NaPTAN RAM index — ~15 ms, distance-biased)
  3. UK postcodes (api.postcodes.io — OGL v3.0 / MIT, only on postcode queries)
  4. Streets, towns & POIs (photon.komoot.io OSM geocoder -> Nominatim fallback)

Design rule: degrade, never 500. Any upstream hiccup returns partial results
from the remaining layers.
"""
import asyncio
import math
import re
import time

import httpx

from adapters import darwin, naptan

USER_AGENT = "uk-transit-live/1.0 (+https://github.com/btctree/uk-transit-live)"
UK_BBOX = "-8.7,49.8,1.9,60.9"  # minLon,minLat,maxLon,maxLat

# Full UK postcode (e.g. SW1A 1AA, M1 1AE, EC2A 1NT) and outward code (SW1A, M1)
_FULL_POSTCODE_RE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$")
_OUTCODE_RE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?$")

# Simple bounded TTL caches (protected against unbounded memory growth).
_cache: dict[tuple, tuple[float, object]] = {}
_CACHE_MAX = 500
_STATIONS_MEM: list[dict] | None = None
_STATIONS_LOCK = asyncio.Lock()


def _cache_get(key: tuple, ttl: float):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def _cache_put(key: tuple, value: object) -> None:
    if len(_cache) >= _CACHE_MAX:
        # Evict oldest quarter
        oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[: _CACHE_MAX // 4]
        for k, _ in oldest:
            _cache.pop(k, None)
    _cache[key] = (time.monotonic(), value)


def _dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    cos_lat = math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot((lat2 - lat1) * 111000.0, (lon2 - lon1) * 111000.0 * cos_lat)


def _valid_coords(lat: float | None, lon: float | None) -> bool:
    return (
        lat is not None and lon is not None
        and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0
    )


async def _get_stations(client: httpx.AsyncClient) -> list[dict]:
    global _STATIONS_MEM
    if _STATIONS_MEM:
        return _STATIONS_MEM
    async with _STATIONS_LOCK:
        if _STATIONS_MEM:
            return _STATIONS_MEM
        stns = await darwin.stations(client)
        if stns:
            _STATIONS_MEM = stns
        return stns


def _search_rail(stations: list[dict], query: str, lat: float | None,
                 lon: float | None, limit: int = 3) -> list[dict]:
    q = " ".join(query.strip().lower().split())
    if len(q) < 2 or not stations:
        return []
    tokens = q.split(" ")
    q_up = q.upper()
    has_loc = _valid_coords(lat, lon)
    scored: list[tuple[int, float, dict]] = []

    for s in stations:
        name = s.get("name") or ""
        crs = s.get("crs") or ""
        slat, slon = s.get("lat"), s.get("lon")
        if slat is None or slon is None:
            continue
        nl = name.lower()
        tier = None
        if len(q_up) == 3 and crs.upper() == q_up:
            tier = 0
        elif nl == q:
            tier = 1
        elif nl.startswith(q):
            tier = 2
        elif all(tk in nl for tk in tokens):
            tier = 3
        if tier is None:
            continue
        dm = _dist_m(lat, lon, slat, slon) if has_loc else None
        rank = dm if dm is not None else float(len(nl))
        scored.append((tier, rank, {
            "kind": "rail",
            "crs": crs,
            "name": name,
            "sub": f"National Rail · {crs}",
            "lat": slat,
            "lon": slon,
            "distM": round(dm) if dm is not None else None,
            "zoom": 14,
            "_exactCrs": tier == 0,
        }))

    scored.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in scored[:limit]]


async def _lookup_postcode(client: httpx.AsyncClient, query: str) -> list[dict]:
    raw = query.strip().upper()
    is_full = bool(_FULL_POSTCODE_RE.match(raw))
    is_out = (not is_full) and bool(_OUTCODE_RE.match(raw))
    if not is_full and not is_out:
        return []

    compact = raw.replace(" ", "")
    ck = ("pc", "full" if is_full else "out", compact)
    cached = _cache_get(ck, ttl=86400.0)
    if cached is not None:
        return cached

    url = (
        f"https://api.postcodes.io/postcodes/{compact}"
        if is_full else f"https://api.postcodes.io/outcodes/{compact}"
    )
    try:
        r = await client.get(url, timeout=3.5, headers={"User-Agent": USER_AGENT})
        if r.status_code != 200:
            _cache_put(ck, [])
            return []
        res = (r.json() or {}).get("result") or {}
        lat, lon = res.get("latitude"), res.get("longitude")
        if lat is None or lon is None:
            _cache_put(ck, [])
            return []

        if is_full:
            label = res.get("postcode") or raw
            parts = [res.get("admin_district"), res.get("region") or res.get("country")]
            zoom = 16
        else:
            label = res.get("outcode") or raw
            districts = res.get("admin_district") or []
            first_dist = districts[0] if isinstance(districts, list) and districts else None
            countries = res.get("country") or []
            first_country = countries[0] if isinstance(countries, list) and countries else None
            parts = [first_dist, first_country]
            zoom = 14

        sub = ", ".join(dict.fromkeys(p for p in parts if p)) or "UK postcode"
        out = [{
            "kind": "postcode",
            "name": label,
            "sub": sub,
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "zoom": zoom,
        }]
        _cache_put(ck, out)
        return out
    except Exception:
        return []


def _zoom_for_photon(osm_type: str | None, ptype: str | None) -> int:
    if ptype in ("house", "street"):
        return 16
    if ptype in ("locality", "district", "suburb"):
        return 14
    if ptype in ("city", "town", "village"):
        return 13
    if ptype in ("county", "state"):
        return 10
    return 15


def _format_photon(features: list[dict], lat: float | None, lon: float | None,
                   limit: int) -> list[dict]:
    has_loc = _valid_coords(lat, lon)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for f in features:
        props = f.get("properties") or {}
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        plon, plat = float(coords[0]), float(coords[1])
        # Enforce GB/UK bounds even if Photon returns stray hits near bbox edge.
        cc = (props.get("countrycode") or "").upper()
        if cc and cc != "GB":
            continue
        if not (49.7 <= plat <= 61.0 and -8.8 <= plon <= 2.0):
            continue

        # Build crisp primary name + disambiguating subtitle
        street = props.get("street")
        hnum = props.get("housenumber")
        name = props.get("name") or (f"{hnum} {street}".strip() if hnum and street else street)
        if not name:
            name = props.get("city") or props.get("town") or props.get("county")
        if not name:
            continue

        sub_parts = [
            street if street and street != name else None,
            props.get("district"),
            props.get("city") or props.get("town"),
            props.get("postcode"),
            props.get("county") if not (props.get("city") or props.get("town")) else None,
        ]
        sub = ", ".join(dict.fromkeys(p for p in sub_parts if p and p != name))
        # Deduplicate multiple road segments of the same street in the same
        # district/city (Photon often emits one feature per postcode block).
        area_key = (props.get("district") or props.get("city") or props.get("town") or props.get("county") or "").lower()
        dedup_key = (name.lower(), area_key)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        dm = _dist_m(lat, lon, plat, plon) if has_loc else None
        out.append({
            "kind": "place",
            "name": name,
            "sub": sub or "United Kingdom",
            "lat": round(plat, 6),
            "lon": round(plon, 6),
            "distM": round(dm) if dm is not None else None,
            "zoom": _zoom_for_photon(props.get("osm_value"), props.get("type")),
        })
        if len(out) >= limit:
            break
    return out


async def _lookup_nominatim(client: httpx.AsyncClient, query: str,
                            lat: float | None, lon: float | None,
                            limit: int = 4) -> list[dict]:
    try:
        r = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "format": "json",
                "countrycodes": "gb",
                "limit": str(limit),
                "q": query,
            },
            timeout=4.0,
            headers={"User-Agent": USER_AGENT},
        )
        if r.status_code != 200:
            return []
        has_loc = _valid_coords(lat, lon)
        out: list[dict] = []
        for m in (r.json() or []):
            try:
                plat, plon = float(m["lat"]), float(m["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            parts = [p.strip() for p in (m.get("display_name") or "").split(",") if p.strip()]
            if not parts:
                continue
            name = parts[0]
            sub = ", ".join(parts[1:3]) or "United Kingdom"
            dm = _dist_m(lat, lon, plat, plon) if has_loc else None
            out.append({
                "kind": "place",
                "name": name,
                "sub": sub,
                "lat": round(plat, 6),
                "lon": round(plon, 6),
                "distM": round(dm) if dm is not None else None,
                "zoom": 15,
            })
        return out
    except Exception:
        return []


async def _lookup_places(client: httpx.AsyncClient, query: str,
                         lat: float | None, lon: float | None,
                         limit: int = 4) -> list[dict]:
    q = " ".join(query.strip().split())
    if len(q) < 3:
        return []
    # Quantise bias coordinates to ~1 km so nearby requests share cache entries.
    has_loc = _valid_coords(lat, lon)
    qlat = round(lat, 2) if has_loc else None
    qlon = round(lon, 2) if has_loc else None
    ck = ("places", q.lower(), qlat, qlon)
    cached = _cache_get(ck, ttl=600.0)
    if cached is not None:
        return cached

    params = {"q": q, "limit": str(limit + 3), "lang": "en", "bbox": UK_BBOX}
    if has_loc:
        params["lat"] = f"{lat:.4f}"
        params["lon"] = f"{lon:.4f}"
    try:
        r = await client.get(
            "https://photon.komoot.io/api",
            params=params,
            timeout=3.5,
            headers={"User-Agent": USER_AGENT},
        )
        if r.status_code == 200:
            data = r.json() or {}
            res = _format_photon(data.get("features") or [], lat, lon, limit)
            if res:
                _cache_put(ck, res)
                return res
    except Exception:
        pass

    # Fallback: Nominatim (only when Photon fails or yields nothing).
    res = await _lookup_nominatim(client, q, lat, lon, limit)
    if res:
        _cache_put(ck, res)
    return res


async def search(client: httpx.AsyncClient, query: str,
                 lat: float | None = None, lon: float | None = None,
                 include_places: bool = True) -> dict:
    """Run unified search across rail stations, NaPTAN stops, UK postcodes,
    and OSM places concurrently. Always returns HTTP-200-safe payload."""
    q = " ".join((query or "").strip().split())
    if len(q) < 2:
        return {"query": q, "results": []}

    raw_up = q.upper()
    is_full_pc = bool(_FULL_POSTCODE_RE.match(raw_up))

    stations_task = asyncio.create_task(_get_stations(client))
    pc_task = asyncio.create_task(_lookup_postcode(client, q))
    stops_task = (
        asyncio.create_task(asyncio.to_thread(naptan.search, q, lat, lon, 4))
        if not is_full_pc else asyncio.create_task(asyncio.sleep(0, result=[]))
    )
    places_task = (
        asyncio.create_task(_lookup_places(client, q, lat, lon, 4))
        if (include_places and not is_full_pc)
        else asyncio.create_task(asyncio.sleep(0, result=[]))
    )

    stations, postcodes, stops, places = await asyncio.gather(
        stations_task, pc_task, stops_task, places_task
    )

    # If a full-postcode-shaped query missed postcodes.io (e.g. typo/retired),
    # fall back to places so the user isn't left empty-handed.
    if is_full_pc and not postcodes and include_places:
        places = await _lookup_places(client, q, lat, lon, 4)

    rails = _search_rail(stations, q, lat, lon, limit=3)

    # Merge in clear priority order, capped at 8 items for mobile readability:
    #   1. Exact UK postcode / exact 3-letter rail CRS
    #   2. National Rail stations (up to 3)
    #   3. Nearby bus/tram stops (up to 3)
    #   4. Streets, towns & POIs (fill up to 8 total)
    exact_crs = [r for r in rails if r.pop("_exactCrs", False)]
    other_rails = [r for r in rails if r not in exact_crs]

    merged: list[dict] = []
    merged.extend(postcodes[:1])
    merged.extend(exact_crs[:1])
    merged.extend(other_rails[:2 if exact_crs else 3])
    merged.extend(stops[:3])
    for p in places:
        if len(merged) >= 8:
            break
        merged.append(p)

    return {"query": q, "results": merged[:8]}
