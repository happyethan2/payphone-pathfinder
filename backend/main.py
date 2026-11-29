import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import time
from collections import deque
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Literal, Optional
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("payphone_pathfinder")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    global _HTTP
    if _HTTP is not None:
        await _HTTP.aclose()
        _HTTP = None


app = FastAPI(title="Payphone Pathfinder", lifespan=_lifespan)
# /api/phones is ~1.3 MB of JSON and gzips to about a fifth
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


@app.exception_handler(httpx.HTTPError)
async def _upstream_error_handler(request: Request, exc: httpx.HTTPError):
    """Turn unhandled OSRM/Vroom transport failures into a readable 502.

    Without this, any upstream timeout, connection refusal (container restarting or
    still loading the map data) or 5xx bubbles up as a bare HTTP 500 with no body —
    which is what "it just does that sometimes" looked like from the frontend.
    Calls that already catch httpx.HTTPError themselves (the game API paths) are
    unaffected; this only catches what would otherwise be a 500.
    """
    logger.warning(
        "Upstream failure on %s: %s: %s",
        request.url.path, type(exc).__name__, exc,
    )
    return JSONResponse(
        status_code=502,
        content={"detail": (
            "A routing service (OSRM or Vroom) did not respond. It may be "
            "restarting or still loading map data. Wait a moment and try again — "
            "if it persists, check `docker compose ps` and `docker compose logs` "
            "on the host running this instance."
        )},
    )


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """FastAPI's own 422 echoes each bad input back, and an Infinity or NaN can't be written as
    JSON: that turned a rejected coordinate into a 500. Where and why is all a client needs."""
    return JSONResponse(status_code=422, content={"detail": [
        {"type": e.get("type"), "loc": list(e.get("loc", ())), "msg": e.get("msg")} for e in exc.errors()]})


OSRM_URLS = {
    "foot":    os.getenv("OSRM_FOOT_URL",    "http://osrm-foot:5000"),
    "bicycle": os.getenv("OSRM_BICYCLE_URL", "http://osrm-bicycle:5000"),
    "car":     os.getenv("OSRM_CAR_URL",     "http://osrm-car:5000"),
}
VROOM_URL          = os.getenv("VROOM_URL", "http://vroom:3000")
PAYPHONE_API_BASE  = os.getenv("PAYPHONE_API_BASE", "https://payphonetag.com/api")
PHONES_URL         = f"{PAYPHONE_API_BASE}/payphones"
PHOTO_COVERAGE_URL = f"{PAYPHONE_API_BASE}/photo-coverage"
FRONTEND_DIR       = os.getenv("FRONTEND_DIR", "/app/frontend")
# Per-phone hints (probably indoors, place, warnings, hours), made by phone-access/pipeline.py export-app
HINTS_FILE         = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hints.json")
CERT_FILE          = os.getenv("CERT_FILE", "/app/certs/cert.pem")

# CARTO began requiring an API key for their raster basemaps in Aug 2026; without one
# every tile carries an "API KEY REQUIRED" watermark. Free key, no account needed:
# https://carto.com/basemaps/apikey
# Served to the browser by /api/config.js. This key is *meant* to be public — it rides
# in the tile URLs the browser fetches, and CARTO scopes keys per domain. Not a secret,
# but it is still per-instance: hosts set their own in .env (never in .env.example).
CARTO_API_KEY      = os.getenv("CARTO_API_KEY", "")

# Address search for the start/end fields. Defaults to komoot's public Photon
# instance (free, fair use). Busy instances should self-host Photon and point this
# at it — the request format is identical. A blank value in .env means the default.
PHOTON_URL = (os.getenv("PHOTON_URL") or "https://photon.komoot.io").rstrip("/")
AU_BBOX    = "112.9,-43.8,153.7,-10.6"   # minLon,minLat,maxLon,maxLat

# Phone-access reports. REPORTS_FILE set makes this instance the collector: it stores
# reports there and never forwards, so the developer's server can't loop to itself.
# Otherwise it relays them to REPORTS_URL; "off" turns reporting off (blank means the default).
REPORTS_URL  = os.getenv("REPORTS_URL") or "https://pathfinder.happyethan.me/api/report"
REPORTS_FILE = os.getenv("REPORTS_FILE", "")

# Must match --max-table-size in docker-compose.yml
MAX_TABLE_COORDS = int(os.getenv("MAX_TABLE_COORDS", "200"))

# Stops split a route into sections, each solved on its own (and each within the table limit)
MAX_VIAS         = 8     # = Google Maps stops per leg - 2, so every leg still reaches a phone
MAX_ROUTE_PHONES = 500   # with stops; without them the table limit is the cap

# Straight-line length (sum of hops) a path preview, or a route's chain of stops, may have.
# Far past any real trip, but it keeps one request's OSRM answer to tens of thousands of points.
PATH_MAX_KM = {"car": 6000.0, "bicycle": 1500.0, "foot": 500.0}

# Wiki photo order in the navigation card; unknown types go last
PHOTO_ORDER = ("street", "front", "side", "board", "case", "livery", "other")
WIKI_BASE   = "https://wiki.payphonetag.com/"

# Payphone tuple indices — adjust here if the live API changes
IDX_ID     = 0
IDX_LON    = 1
IDX_LAT    = 2
IDX_HOLDER = 3
IDX_STATUS = 4

# Sentinel for unreachable OSRM pairs (must fit in Vroom's int32)
UNREACHABLE = 999_999_999

UPSTREAM_DOWN_DETAIL = (
    "The Payphone Tag game API is currently unavailable and no cached data "
    "exists yet. Please try again in a moment."
)

# ---------------------------------------------------------------------------
# Shared HTTP client — one connection pool for all upstream/OSRM/Vroom calls.
# Created lazily so importing this module (e.g. under pytest) needs no loop.
# ---------------------------------------------------------------------------
_HTTP: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _HTTP
    if _HTTP is None:
        _HTTP = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
    return _HTTP


# ---------------------------------------------------------------------------
# Phone data cache — one upstream fetch per TTL window, all clients share it.
# The last good snapshot is kept indefinitely: if the game API goes down we
# keep serving it (flagged stale) instead of erroring, and a short failure
# cooldown stops every client poll from hammering the struggling upstream.
# ---------------------------------------------------------------------------
_PHONES_CACHE: dict | None = None
_PHONES_CACHE_AT: float    = 0.0   # TTL marker (-inf from the cache-bust endpoint)
_PHONES_FETCHED_AT: float  = 0.0   # last successful fetch — for truthful data-age reporting
_PHONES_FETCHED_WALL: float = 0.0  # the same moment on the wall clock, sent to clients as fetched_at
_PHONES_CACHE_TTL: float   = 90.0  # seconds
_PHONES_REFRESH_MIN: float = 10.0  # a manual refresh re-pulls upstream at most this often (server-wide)
_PHONES_LOCK  = asyncio.Lock()
_PHONES_FAIL_UNTIL: float  = 0.0   # no upstream attempts before this (monotonic)
_PHONES_FAILS: int         = 0     # consecutive upstream failures
_PHONES_FAIL_COOLDOWN: float = 10.0
_UPSTREAM_RETRIES: int     = 1     # extra attempts after the first failure
_UPSTREAM_RETRY_DELAY: float = 0.5
_UPSTREAM_TIMEOUT: float   = 6.0   # per-attempt; keeps polling latency bounded

# ---------------------------------------------------------------------------
# Photo-coverage cache — which phones have a photo, from the game API.
# Cheap single call, so it uses the same resilient pattern and cadence as the
# other game-API caches (short TTL, single-flight, fail cooldown, stale fallback).
# ---------------------------------------------------------------------------
_PHOTO_CACHE: set[int] | None = None
_PHOTO_CACHE_AT: float   = 0.0
_PHOTO_CACHE_TTL: float  = 30.0  # match phone state cache TTL
_PHOTO_LOCK  = asyncio.Lock()
_PHOTO_FAIL_UNTIL: float = 0.0

# ---------------------------------------------------------------------------
# Past-captures cache — per-user with TTL; stale entries are kept as fallback
# ---------------------------------------------------------------------------
_CAPTURES_CACHE: dict[str, tuple[set[int], float]] = {}  # user_lower -> (ids, fetched_at)
_CAPTURES_CACHE_TTL: float = 30.0   # match phone state cache TTL
_CAPTURES_CACHE_MAX: int   = 200    # cap entries on shared instances
_CAPTURES_LOCK = asyncio.Lock()
_CAPTURES_FAIL_UNTIL: float = 0.0

# ---------------------------------------------------------------------------
# Single-phone detail: capture checks and wiki photos. The game's phone feed shows every
# capture about 5 minutes late (on purpose), but its single-phone endpoint is current. A
# navigating client asks whether the player now holds its current stop or two; only that
# yes/no leaves this server. One answer per phone serves every client for the fastest
# client rate (10 s). The same answer carries the phone's wiki photos, kept for an hour.
# ---------------------------------------------------------------------------
_PHONE_CACHE: dict[int, tuple[dict, float]] = {}  # phone id -> ({holder, wiki_url, photos}, fetched_at)
_HOLDER_CACHE_TTL: float = 10.0
_PHONE_CACHE_MAX: int    = 500
_CAPTURE_CHECK_MAX: int  = 4      # current stop, the next one, recent skips
_PHOTOS_MAX_AGE: float   = 3600.0
# Photos are fetched as players browse, so they get a global brake on the game API
_PHOTO_FETCHES: deque = deque()   # monotonic times of recent uncached photo fetches
_PHOTO_FETCH_LIMIT: int    = 30
_PHOTO_FETCH_WINDOW: float = 10.0

# ---------------------------------------------------------------------------
# Road path preview (GET /api/path): cached, and at most 4 OSRM calls at once
# ---------------------------------------------------------------------------
_PATH_CACHE: dict[tuple, tuple[dict, float]] = {}
_PATH_CACHE_TTL: float = 3600.0
_PATH_CACHE_MAX: int   = 200
_PATH_SEM = asyncio.Semaphore(4)

# ---------------------------------------------------------------------------
# Geocode cache — place names barely change, and a shared instance sees the same
# few searches over and over; caching keeps us polite to the public Photon.
# ---------------------------------------------------------------------------
_GEO_CACHE: dict[tuple, tuple[dict, float]] = {}  # key -> (photon response, fetched_at)
_GEO_CACHE_TTL: float = 24 * 3600
_GEO_CACHE_MAX: int   = 500
_GEO_TIMEOUT: float   = 5.0
_GEO_HEADERS = {"User-Agent": "payphone-pathfinder (self-hosted; https://github.com/happyethan2/payphone-pathfinder)"}

# ---------------------------------------------------------------------------
# Phone reports (POST /api/report). No per-IP limits: behind the tunnel every client
# shares one address, at the collector each relay is one address, and CF-Connecting-IP
# can be forged off Cloudflare. Strict fields, a global cap, dedupe and review by hand instead.
# ponytail: one global cap, so a flood blocks everyone's reports for a minute; per-relay caps if that bites
# ponytail: dedupe is in memory, so a restart lets repeats through; review by hand catches them
# ponytail: no queue/retry, a failed send is a toast and the player taps again
# ponytail: a full file stops intake until it's moved aside; rotate it if reports ever get busy
# ---------------------------------------------------------------------------
_REPORT_TIMES: deque = deque()     # monotonic times of recently accepted reports
_REPORT_LIMIT: int      = 20
_REPORT_WINDOW: float   = 60.0
_REPORTS_SEEN: dict[tuple, tuple] = {}  # (phone, agent lowercased) -> (last verdict, its note, accepted at)
_REPORT_DEDUPE_S: float = 24 * 3600
_REPORTS_SEEN_MAX: int  = 2000
_REPORTS_MAX_BYTES: int = 5_000_000
_REPORT_TIMEOUT: float  = 8.0


def reset_caches() -> None:
    """Reset all module-level cache state. Used by the test suite.

    Also drops the shared HTTP client so each test event loop gets its own
    (requests are intercepted by respx in tests, so nothing real leaks).
    """
    global _HTTP
    global _PHONES_CACHE, _PHONES_CACHE_AT, _PHONES_FETCHED_AT, _PHONES_FETCHED_WALL, _PHONES_FAIL_UNTIL, _PHONES_FAILS
    global _PHOTO_CACHE, _PHOTO_CACHE_AT, _PHOTO_FAIL_UNTIL
    global _CAPTURES_CACHE, _CAPTURES_FAIL_UNTIL
    global _GEO_CACHE, _HINTS, _LATEST, _PHONE_CACHE, _PATH_CACHE, _REPORTS_SEEN
    _HTTP              = None
    _PHONE_CACHE       = {}
    _PATH_CACHE        = {}
    _PHOTO_FETCHES.clear()
    _REPORTS_SEEN      = {}
    _REPORT_TIMES.clear()
    _LATEST            = None
    _PHONES_CACHE      = None
    _PHONES_CACHE_AT   = 0.0
    _PHONES_FETCHED_AT = 0.0
    _PHONES_FETCHED_WALL = 0.0
    _PHONES_FAIL_UNTIL = 0.0
    _PHONES_FAILS      = 0
    _PHOTO_CACHE       = None
    _PHOTO_CACHE_AT    = 0.0
    _PHOTO_FAIL_UNTIL  = 0.0
    _CAPTURES_CACHE    = {}
    _CAPTURES_FAIL_UNTIL = 0.0
    _GEO_CACHE           = {}
    _HINTS               = None


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class StartEnd(BaseModel):
    lat: Optional[float] = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    lon: Optional[float] = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    phone_id: Optional[int] = None


class LatLon(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)


class RouteRequest(BaseModel):
    phone_ids: list[int]
    start: StartEnd
    end: Optional[StartEnd] = None  # None = open route: finish at the last phone
    profile: str  # "foot" | "bicycle" | "car"
    vias: list[LatLon] = []         # stops to pass through, in order


class OrienteerRequest(BaseModel):
    start: StartEnd
    end: StartEnd                   # destination (A→B, not a loop)
    profile: str                    # "foot" | "bicycle" | "car"
    time_budget_s: int              # available seconds (arrival - now - buffer, computed client-side)
    service_time_s: int = 60        # seconds spent tagging each phone (foot=60, bike=30, car=75)
    username: str
    cell: str = ""
    include_hostile: bool = True
    include_uncaptured: bool = True
    skip_visited: bool = False      # unheld and rival phones the player has captured before (needs their history)
    skip_mine: bool = True          # phones the player holds now
    skip_cellmates: bool = True     # phones their cellmates hold now
    max_candidates: int = 50        # cap VROOM input; quality degrades above ~50 jobs for 1 vehicle


class ReportRequest(BaseModel):
    # The shape community relays send the collector: keep accepting it, they update only at releases
    phone_id: int = Field(ge=1, le=2_147_483_647)
    verdict:  Literal["indoor", "outdoor", "locked"]
    agent:    str = Field(min_length=1, max_length=40)
    via:      Optional[str] = Field(default=None, pattern=r"^[a-z0-9.-]{1,64}$")  # set by a relay
    note:     Optional[str] = Field(default=None, max_length=140)  # optional free text, read only by the developer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _classify_phone(p, my_player_id: str | None, cellmate_player_ids: set[str]) -> str:
    holder = p[IDX_HOLDER]
    if not holder or str(holder) == "0":
        return "uncaptured"
    holder_str = str(holder)
    if my_player_id and holder_str == my_player_id:
        return "mine"
    if holder_str in cellmate_player_ids:
        return "cellmate"
    return "hostile"


async def _get_upstream_phones() -> dict:
    """One guarded upstream fetch with a short per-attempt timeout and retry."""
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(1 + _UPSTREAM_RETRIES):
        try:
            resp = await _http().get(PHONES_URL, timeout=_UPSTREAM_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("unexpected payload from game API")
            return data
        except (httpx.HTTPError, ValueError) as e:
            last_exc = e
            if attempt < _UPSTREAM_RETRIES:
                await asyncio.sleep(_UPSTREAM_RETRY_DELAY)
    raise last_exc


async def _get_phones_cached() -> tuple[dict, bool, float]:
    """Return (data, stale, age_s) for the payphone API payload.

    - Fresh cache hit: served without touching upstream.
    - Cache expired: one request refreshes it (single-flight lock); concurrent
      callers wait and reuse the result.
    - Upstream failure: last good snapshot is served flagged stale, and a
      cooldown prevents further upstream attempts for a few seconds.
    - Failure with no snapshot at all (cold start): 503 with a clear message.
    """
    global _PHONES_CACHE, _PHONES_CACHE_AT, _PHONES_FETCHED_AT, _PHONES_FETCHED_WALL, _PHONES_FAIL_UNTIL, _PHONES_FAILS

    now = time.monotonic()
    if _PHONES_CACHE is not None and (now - _PHONES_CACHE_AT) < _PHONES_CACHE_TTL:
        return _PHONES_CACHE, False, now - _PHONES_FETCHED_AT

    async with _PHONES_LOCK:
        now = time.monotonic()
        if _PHONES_CACHE is not None and (now - _PHONES_CACHE_AT) < _PHONES_CACHE_TTL:
            return _PHONES_CACHE, False, now - _PHONES_FETCHED_AT

        if now < _PHONES_FAIL_UNTIL:
            if _PHONES_CACHE is not None:
                return _PHONES_CACHE, True, now - _PHONES_FETCHED_AT
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL)

        try:
            data = await _get_upstream_phones()
        except (httpx.HTTPError, ValueError) as e:
            _PHONES_FAILS     += 1
            _PHONES_FAIL_UNTIL = time.monotonic() + _PHONES_FAIL_COOLDOWN
            if _PHONES_CACHE is not None:
                return _PHONES_CACHE, True, time.monotonic() - _PHONES_FETCHED_AT
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL) from e

        _PHONES_CACHE      = data
        _PHONES_CACHE_AT   = time.monotonic()
        _PHONES_FETCHED_AT = _PHONES_CACHE_AT
        _PHONES_FETCHED_WALL = time.time()
        _PHONES_FAILS      = 0
        return _PHONES_CACHE, False, 0.0


async def _fetch_phones_data() -> dict:
    """Payphone API payload, ignoring staleness (routing still works on stale coords)."""
    data, _, _ = await _get_phones_cached()
    return data


async def _fetch_photo_coverage_ids() -> set[int]:
    """Return the set of payphone API IDs that have at least one photo.

    Sourced from the game API's /photo-coverage endpoint ({"ids": [...]}). One
    cheap call, cached with the same resilient pattern as the other game-API
    caches: short TTL, single-flight lock, failure cooldown, and stale fallback.
    """
    global _PHOTO_CACHE, _PHOTO_CACHE_AT, _PHOTO_FAIL_UNTIL

    now = time.monotonic()
    if _PHOTO_CACHE is not None and (now - _PHOTO_CACHE_AT) < _PHOTO_CACHE_TTL:
        return _PHOTO_CACHE

    async with _PHOTO_LOCK:
        now = time.monotonic()
        if _PHOTO_CACHE is not None and (now - _PHOTO_CACHE_AT) < _PHOTO_CACHE_TTL:
            return _PHOTO_CACHE
        if now < _PHOTO_FAIL_UNTIL:
            if _PHOTO_CACHE is not None:
                return _PHOTO_CACHE
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL)

        try:
            resp = await _http().get(PHOTO_COVERAGE_URL, timeout=_UPSTREAM_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("unexpected payload from game API")
            ids: set[int] = set(int(i) for i in payload.get("ids", []))
        except (httpx.HTTPError, ValueError, TypeError) as e:
            _PHOTO_FAIL_UNTIL = time.monotonic() + _PHONES_FAIL_COOLDOWN
            if _PHOTO_CACHE is not None:
                return _PHOTO_CACHE  # stale fallback
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL) from e

        _PHOTO_CACHE    = ids
        _PHOTO_CACHE_AT = time.monotonic()
        return _PHOTO_CACHE


def _resolve_player(data: dict, username: str, cell_tag: str | None):
    """Return (my_player_id, cellmate_player_ids, players_lookup).

    API structure:
      data['players'] = { player_id: {name, color, cellId?, ...} }
      data['cells']   = { cell_id:   {name, tag, color} }
      payphone[3]     = holder player_id (int, 0 = uncaptured)

    Steps:
      1. Find current player by matching name in players dict.
      2. Get their cellId (if any).
      3. Collect all player_ids that share the same cellId → cellmates.
    """
    players: dict = data.get("players", {})
    cells: dict   = data.get("cells", {})

    # No username (share-link visitors, first-time users): nobody is "me" and nobody
    # is a cellmate. Returning early matters — the name match below would otherwise
    # compare "" against "" and claim any player with a blank name as the user.
    if not username:
        return None, set(), players

    my_player_id: str | None = None
    my_cell_id: int | None   = None

    # 1. Find current player by username
    for pid, pdata in players.items():
        if isinstance(pdata, dict) and pdata.get("name", "").lower() == username.lower():
            my_player_id = str(pid)
            my_cell_id   = pdata.get("cellId")
            break

    # 2. Resolve cell for cellmate colouring:
    #    - Prefer the player's own cellId from the API
    #    - Fall back to the cell_tag param (so new/solo players can still see teammates)
    if my_cell_id is None and cell_tag:
        for cid, cdata in cells.items():
            if isinstance(cdata, dict) and cdata.get("tag", "").upper() == cell_tag.upper():
                my_cell_id = int(cid)
                break

    # 3. Collect all player IDs in the resolved cell as cellmates (excluding self)
    cellmate_player_ids: set[str] = set()
    if my_cell_id is not None:
        for pid, pdata in players.items():
            if isinstance(pdata, dict) and pdata.get("cellId") == my_cell_id \
                    and str(pid) != my_player_id:
                cellmate_player_ids.add(str(pid))

    return my_player_id, cellmate_player_ids, players


async def _osrm_table(coords: list[tuple[float, float]], profile: str) -> tuple[list, list]:
    """Return (durations_matrix, distances_matrix).

    coords is a list of (lat, lon) tuples; OSRM wants lon,lat.
    """
    base = OSRM_URLS.get(profile, OSRM_URLS["car"])
    coord_str = ";".join(f"{lon},{lat}" for lat, lon in coords)
    url = f"{base}/table/v1/driving/{coord_str}"
    resp = await _http().get(url, params={"annotations": "duration,distance"}, timeout=60.0)
    if resp.status_code == 400:
        raise HTTPException(
            502,
            f"OSRM rejected the table request ({len(coords)} coordinates). "
            "The --max-table-size limit may be too low — check docker-compose.yml.",
        )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != "Ok":
        raise HTTPException(502, f"OSRM table error: {body.get('message')}")

    def _clean(matrix):
        return [
            [UNREACHABLE if v is None else int(v) for v in row]
            for row in matrix
        ]

    return _clean(body["durations"]), _clean(body["distances"])


async def _osrm_route(coords: list[tuple[float, float]], profile: str, steps: bool = True) -> dict:
    """Return the first OSRM route object through coords (lat, lon) in order."""
    base = OSRM_URLS.get(profile, OSRM_URLS["car"])
    coord_str = ";".join(f"{lon},{lat}" for lat, lon in coords)
    resp = await _http().get(f"{base}/route/v1/driving/{coord_str}", params={
        "overview": "full",
        "geometries": "geojson",
        "steps": "true" if steps else "false",
    }, timeout=30.0)
    try:
        body = resp.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    # OSRM answers 400 when no road joins the points: the user's to fix, not a server fault
    if body.get("code") in ("NoRoute", "NoSegment"):
        raise HTTPException(400, f"No {profile} route joins these points. "
                                 "Move a point or switch transport mode.")
    resp.raise_for_status()
    if body.get("code") != "Ok" or not body.get("routes"):
        raise HTTPException(502, f"OSRM route error: {body.get('message')}")
    return body["routes"][0]


async def _build_route_geometry(
    visit_coords: list[tuple[float, float]],
    visit_labels: list[int | None],
    profile: str,
    vias_between: dict[int, list[tuple[float, float]]] | None = None,
) -> tuple[list, list, float, float]:
    """Fetch per-leg OSRM geometry concurrently (bounded) and assemble the
    response features/legs in visit order. vias_between[i]: stops leg i passes through.

    Returns (features, legs_summary, total_distance_m, total_duration_s).
    """
    sem = asyncio.Semaphore(8)
    vias_between = vias_between or {}

    async def leg_task(i: int) -> dict:
        async with sem:
            return await _osrm_route(
                [visit_coords[i], *vias_between.get(i, []), visit_coords[i + 1]], profile)

    legs = await asyncio.gather(*(leg_task(i) for i in range(len(visit_coords) - 1)))

    features = []
    legs_summary = []
    total_distance = 0.0
    total_duration = 0.0

    for i, leg in enumerate(legs):
        features.append({
            "type": "Feature",
            "geometry": leg["geometry"],
            "properties": {
                "leg_index":  i,
                "from_id":    visit_labels[i],
                "to_id":      visit_labels[i + 1],
                "distance_m": leg["distance"],
                "duration_s": leg["duration"],
            },
        })
        total_distance += leg["distance"]
        total_duration += leg["duration"]
        legs_summary.append({
            "from_id":    visit_labels[i],
            "to_id":      visit_labels[i + 1],
            "distance_m": leg["distance"],
            "duration_s": leg["duration"],
            "steps": [
                {
                    "instruction": s.get("maneuver", {}).get("type", ""),
                    "name":        s.get("name", ""),
                    "distance_m":  s.get("distance", 0),
                    "duration_s":  s.get("duration", 0),
                }
                for sub in leg.get("legs", []) for s in sub.get("steps", [])
            ],
        })

    return features, legs_summary, total_distance, total_duration


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two lat/lon points."""
    R = 6_371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


def _hops_km(points: list[tuple[float, float]]) -> float:
    return sum(_haversine_km(*a, *b) for a, b in zip(points, points[1:]))


def _assign_sections(
    anchors: list[tuple[float, float]], has_end: bool, coords: list[tuple[float, float]],
) -> list[int]:
    """Section index for each coord. Section k runs anchors[k] -> anchors[k+1]; without an end
    the last section is open after the last anchor. A phone joins the section it detours least
    from in a straight line (open section: its distance from the last anchor); ties go earlier.

    ponytail: straight lines, so a phone across a river or range can land in the wrong section;
    an OSRM table of anchors x phones would fix that at one more call per route.
    """
    closed = [(anchors[k], anchors[k + 1], _haversine_km(*anchors[k], *anchors[k + 1]))
              for k in range(len(anchors) - 1)]
    out = []
    for p in coords:
        costs = [_haversine_km(*a, *p) + _haversine_km(*p, *b) - ab for a, b, ab in closed]
        if not has_end:
            costs.append(_haversine_km(*anchors[-1], *p))
        out.append(min(range(len(costs)), key=costs.__getitem__))  # first minimum: ties go earlier
    return out


def _simplify(coords: list, tol_m: float = 20.0) -> list:
    """Douglas-Peucker on [lon, lat] points in a local metric frame, iterative so long routes
    can't overflow the stack. Keeps the endpoints."""
    n = len(coords)
    if n <= 2:
        return list(coords)
    kx = 111_320.0 * math.cos(math.radians(sum(c[1] for c in coords) / n))
    xs = [c[0] * kx for c in coords]
    ys = [c[1] * 110_540.0 for c in coords]
    keep = [False] * n
    keep[0] = keep[-1] = True
    tol2 = tol_m * tol_m
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        ax, ay = xs[a], ys[a]
        dx, dy = xs[b] - ax, ys[b] - ay
        seg2 = dx * dx + dy * dy
        best, at = tol2, -1
        for i in range(a + 1, b):
            px, py = xs[i] - ax, ys[i] - ay
            t = (px * dx + py * dy) / seg2 if seg2 else 0.0
            t = 0.0 if t < 0 else 1.0 if t > 1 else t
            ex, ey = px - t * dx, py - t * dy
            d2 = ex * ex + ey * ey
            if d2 > best:
                best, at = d2, i
        if at >= 0:
            keep[at] = True
            stack.append((a, at))
            stack.append((at, b))
    return [c for c, k in zip(coords, keep) if k]


async def _vroom_solve(
    coords: list[tuple[float, float]],
    start_idx: int,
    end_idx: int | None,
    job_indices: list[tuple[int, int]],  # [(phone_id, coord_index), ...]
    durations: list[list[int]],
    distances: list[list[int]],
) -> list[int]:
    """Return ordered list of phone_ids as solved by Vroom.

    end_idx None solves an open route: Vroom finishes at whichever job is best last.
    """
    vehicle = {"id": 0, "start_index": start_idx, "profile": "driving"}
    if end_idx is not None:
        vehicle["end_index"] = end_idx
    vroom_req = {
        "vehicles": [vehicle],
        "jobs": [
            {"id": phone_id, "location_index": coord_idx}
            for phone_id, coord_idx in job_indices
        ],
        "matrices": {
            "driving": {
                "durations": durations,
                "distances": distances,
            }
        },
    }
    resp = await _http().post(VROOM_URL, json=vroom_req, timeout=120.0)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code", 0) != 0:
        raise HTTPException(502, f"Vroom error: {body.get('error', 'unknown')}")

    routes = body.get("routes", [])
    if not routes:
        raise HTTPException(502, "Vroom returned no routes")

    steps = routes[0].get("steps", [])
    return [s["id"] for s in steps if s.get("type") == "job"]


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.post("/api/phones/refresh")
async def bust_phones_cache():
    """Force-expire the phone data cache so the next /api/phones call re-fetches upstream.

    A no-op while the snapshot is under _PHONES_REFRESH_MIN old, so clients tapping
    refresh together still cause one upstream pull; the failure cooldown also still
    applies, so this can't be used to hammer the game API while it is down.
    """
    global _PHONES_CACHE_AT
    if time.monotonic() - _PHONES_FETCHED_AT >= _PHONES_REFRESH_MIN:
        _PHONES_CACHE_AT = float("-inf")  # not 0: monotonic() counts from boot, so a fresh machine is still inside the TTL
    return {"ok": True}


_HINTS: dict | None = None  # read once; a new file arrives with a new deploy


@app.get("/api/phone-hints")
async def get_phone_hints():
    """Phone id -> {kind: indoor|never|null, conf: high|medium|null, place, warn, days, listed, open, n}.
    kind null: a phone that only carries a warning (a remote community). See README "Indoor phones"."""
    global _HINTS
    if _HINTS is None:
        try:
            with open(HINTS_FILE, encoding="utf-8") as f:
                _HINTS = {"phones": json.load(f).get("phones", {})}
        except (OSError, ValueError, AttributeError):  # AttributeError: the file isn't a JSON object
            _HINTS = {"phones": {}}  # no dataset on this instance: the app just shows no hints
    return _HINTS


@app.get("/api/photo-coverage")
async def get_photo_coverage():
    """Return IDs of phones that have at least one photo, from the game API."""
    ids = await _fetch_photo_coverage_ids()
    return {"has_photo": sorted(ids)}


async def _fetch_past_capture_ids(username: str, cell: str) -> set[int]:
    global _CAPTURES_FAIL_UNTIL

    key = username.lower()
    now = time.monotonic()
    cached = _CAPTURES_CACHE.get(key)
    if cached is not None and (now - cached[1]) < _CAPTURES_CACHE_TTL:
        return cached[0]

    async with _CAPTURES_LOCK:
        now = time.monotonic()
        cached = _CAPTURES_CACHE.get(key)
        if cached is not None and (now - cached[1]) < _CAPTURES_CACHE_TTL:
            return cached[0]

        data = await _fetch_phones_data()
        player_id, _, _ = _resolve_player(data, username, cell or None)
        if not player_id:
            return set()

        if now < _CAPTURES_FAIL_UNTIL:
            if cached is not None:
                return cached[0]
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL)

        try:
            resp = await _http().get(
                f"{PAYPHONE_API_BASE}/player/{player_id}/past-captures",
                timeout=_UPSTREAM_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("unexpected payload from game API")
        except (httpx.HTTPError, ValueError) as e:
            _CAPTURES_FAIL_UNTIL = time.monotonic() + _PHONES_FAIL_COOLDOWN
            if cached is not None:
                return cached[0]  # stale fallback
            raise HTTPException(503, UPSTREAM_DOWN_DETAIL) from e

        ids: set[int] = set(int(i) for i in payload.get("payphoneIds", []))

        # Cap the per-user cache on shared instances — evict the oldest entry
        if key not in _CAPTURES_CACHE and len(_CAPTURES_CACHE) >= _CAPTURES_CACHE_MAX:
            oldest = min(_CAPTURES_CACHE, key=lambda k: _CAPTURES_CACHE[k][1])
            del _CAPTURES_CACHE[oldest]
        _CAPTURES_CACHE[key] = (ids, time.monotonic())
        return ids


def _trim_phone(d: dict) -> dict:
    """The parts of the game's single-phone answer we use. Photo URLs are kept only on the
    wiki (the page loads them), and the wiki page link only for a plain cabinet id."""
    by = d.get("captured_by")
    cab = d.get("cabinet_id")
    cab = str(cab) if cab is not None else ""
    ok = lambda u: isinstance(u, str) and u.startswith(WIKI_BASE)
    raw = d.get("photos")
    photos = []
    for ph in raw if isinstance(raw, list) else []:  # odd photo data must never break a capture check
        if isinstance(ph, dict) and ok(ph.get("medium")) and ok(ph.get("full")):
            photos.append({"type": str(ph.get("type") or "other").lower(), "label": str(ph.get("label") or ""),
                           "medium": ph["medium"], "full": ph["full"]})
    rank = {t: i for i, t in enumerate(PHOTO_ORDER)}
    photos.sort(key=lambda ph: rank.get(ph["type"], len(PHOTO_ORDER)))
    addr = d.get("address")
    return {
        "holder":   str(by) if by not in (None, 0, "0", "") else None,
        "address":  " ".join(addr.split())[:80] or None if isinstance(addr, str) else None,  # the game's listing
        "wiki_url": f"{WIKI_BASE}wiki/Payphone:{cab}" if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", cab) else None,
        "photos":   photos,
    }


async def _phone_detail(pid: int, max_age: float) -> dict:
    """One phone from the game's single-phone endpoint, trimmed; an answer up to max_age old is reused."""
    hit = _PHONE_CACHE.get(pid)
    if hit is not None and time.monotonic() - hit[1] < max_age:
        return hit[0]
    resp = await _http().get(f"{PAYPHONE_API_BASE}/payphone/{pid}", timeout=_UPSTREAM_TIMEOUT)
    resp.raise_for_status()
    d = resp.json()
    if not isinstance(d, dict):
        raise ValueError("unexpected payload from game API")
    detail = _trim_phone(d)
    _PHONE_CACHE.pop(pid, None)  # re-insert so dict order stays oldest-first
    if len(_PHONE_CACHE) >= _PHONE_CACHE_MAX:
        del _PHONE_CACHE[next(iter(_PHONE_CACHE))]
    _PHONE_CACHE[pid] = (detail, time.monotonic())
    return detail


async def _phone_holder(pid: int) -> str | None:
    """The player id holding a phone right now (None: unheld)."""
    return (await _phone_detail(pid, _HOLDER_CACHE_TTL))["holder"]


@app.get("/api/phone-photos/{pid}")
async def phone_photos(pid: int):
    """A phone's wiki photos, best first, and its wiki page. The game API sends no CORS header,
    so the browser can't ask it directly."""
    hit = _PHONE_CACHE.get(pid)
    shape = lambda d: {"id": pid, "wiki_url": d["wiki_url"], "photos": d["photos"]}
    if hit is None or time.monotonic() - hit[1] >= _PHOTOS_MAX_AGE:
        now = time.monotonic()
        while _PHOTO_FETCHES and now - _PHOTO_FETCHES[0] > _PHOTO_FETCH_WINDOW:
            _PHOTO_FETCHES.popleft()
        if len(_PHOTO_FETCHES) >= _PHOTO_FETCH_LIMIT:
            if hit is not None:
                return shape(hit[0])
            raise HTTPException(429, "Lots of people are looking at photos right now. Try again in a few seconds.")
        _PHOTO_FETCHES.append(now)
    try:
        return shape(await _phone_detail(pid, _PHOTOS_MAX_AGE))
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise HTTPException(404, f"Phone {pid} not found") from e
        err = e
    except (httpx.HTTPError, ValueError) as e:
        err = e
    logger.warning("Phone photos failure for %s: %s: %s", pid, type(err).__name__, err)
    hit = _PHONE_CACHE.get(pid)
    if hit is not None:
        return shape(hit[0])  # stale is better than nothing
    raise HTTPException(502, "The Payphone Tag wiki photos are unavailable right now. Try again shortly.")


@app.get("/api/capture-check")
async def capture_check(
    username: str = Query(...),
    ids:      str = Query(..., description="Comma-separated phone ids, at most 4"),
    cell:     str = Query(default=""),
):
    """Which of these phones does the player hold right now? For a navigating client's current stops,
    so a capture ticks within seconds instead of after the feed's 5-minute delay. A phone the game
    can't answer for is left out; the client asks again on its next check."""
    try:
        wanted = list(dict.fromkeys(int(i) for i in ids.split(",") if i.strip()))
    except ValueError:
        raise HTTPException(400, "ids must be comma-separated phone ids")
    if not 0 < len(wanted) <= _CAPTURE_CHECK_MAX:
        raise HTTPException(400, f"Give 1 to {_CAPTURE_CHECK_MAX} phone ids")
    data, _, _ = await _get_phones_cached()
    me, _, _ = _resolve_player(data, username, cell or None)
    if not me:
        return {"mine": []}
    holders = await asyncio.gather(*(_phone_holder(i) for i in wanted), return_exceptions=True)
    return {"mine": [i for i, h in zip(wanted, holders) if h == me]}


@app.get("/api/past-captures")
async def get_past_captures(
    username: str = Query(...),
    cell:     str = Query(default=""),
):
    ids = await _fetch_past_capture_ids(username, cell)
    return {"captured": sorted(ids)}


def _reports_on() -> bool:
    return bool(REPORTS_FILE) or REPORTS_URL.lower() != "off"


def _instance_name(request: Request) -> str:
    """This server's web address as a report's label. Never an IP: those are a host's, not a name."""
    try:
        host = (request.url.hostname or "").lower()
    except ValueError:  # a malformed Host such as "[x"
        return "unknown"
    try:
        ipaddress.ip_address(host)
        return "ip"
    except ValueError:
        return host if re.fullmatch(r"[a-z0-9.-]{1,64}", host) else "unknown"


def _store_report(rec: dict) -> None:
    try:
        if os.path.isfile(REPORTS_FILE) and os.path.getsize(REPORTS_FILE) >= _REPORTS_MAX_BYTES:
            logger.warning("Reports file %s is full; move it aside to take more", REPORTS_FILE)
            raise HTTPException(503, "Reports can't be saved right now. Try again later.")
        with open(REPORTS_FILE, "a", encoding="utf-8") as f:
            # ASCII-only: escapes the newlines and U+2028/U+0085 a game name may hold, so one record per line
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        logger.warning("Can't write reports file %s: %s", REPORTS_FILE, e)
        raise HTTPException(503, "Reports can't be saved right now. Try again later.") from e


async def _forward_report(body: dict) -> None:
    try:
        resp = await _http().post(REPORTS_URL, json=body, headers=_GEO_HEADERS, timeout=_REPORT_TIMEOUT)
        resp.raise_for_status()  # a redirect raises too: it would drop the POST body
    except (httpx.HTTPError, httpx.InvalidURL) as e:  # InvalidURL: a mistyped REPORTS_URL
        # Caught here so the generic handler doesn't blame OSRM/Vroom
        status = getattr(getattr(e, "response", None), "status_code", None)
        logger.warning("Report forward failed: %s %s: %s", status, type(e).__name__, e)
        raise HTTPException(502, "Couldn't send the report to the Pathfinder server. Try again later.") from e


@app.post("/api/report")
async def report_phone(req: ReportRequest, request: Request):
    """A player's verdict on a phone's access, for correcting the indoor list by hand."""
    if not _reports_on():
        raise HTTPException(503, "Reporting is off on this server")
    if req.via and not REPORTS_FILE:
        raise HTTPException(400, "This server doesn't collect reports")  # a relay pointed at a relay: stop here
    data = await _fetch_phones_data()
    if not any(len(p) > IDX_ID and p[IDX_ID] == req.phone_id for p in data.get("payphones", [])):
        raise HTTPException(404, f"Phone #{req.phone_id} isn't in the game")
    me, _, players = _resolve_player(data, req.agent.strip(), None)
    if not me:
        raise HTTPException(422, "That agent name isn't in the game. Check it in your profile.")
    agent = players[me]["name"]
    note = " ".join((req.note or "").split()) or None  # one line, so it reads cleanly in the file

    # Keyed without the verdict so a change of mind (indoor, outdoor, indoor) is always stored: newest wins
    key = (req.phone_id, agent.lower())
    now = time.monotonic()
    seen = _REPORTS_SEEN.get(key)
    if seen is not None and seen[:2] == (req.verdict, note) and now - seen[2] < _REPORT_DEDUPE_S:
        return {"ok": True}
    while _REPORT_TIMES and now - _REPORT_TIMES[0] > _REPORT_WINDOW:
        _REPORT_TIMES.popleft()
    if len(_REPORT_TIMES) >= _REPORT_LIMIT:
        raise HTTPException(429, "Lots of reports right now. Try again in a minute.")
    _REPORT_TIMES.append(now)  # failed sends count too, so a retry storm can't hammer the collector

    if REPORTS_FILE:
        _store_report({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "phone": req.phone_id,
                       "verdict": req.verdict, "agent": agent, "via": req.via or _instance_name(request), "note": note})
    else:
        await _forward_report({"phone_id": req.phone_id, "verdict": req.verdict, "agent": agent,
                               "via": _instance_name(request), "note": note})
    _REPORTS_SEEN.pop(key, None)  # re-insert so dict order stays oldest-first
    if len(_REPORTS_SEEN) >= _REPORTS_SEEN_MAX:
        del _REPORTS_SEEN[next(iter(_REPORTS_SEEN))]
    _REPORTS_SEEN[key] = (req.verdict, note, now)
    return {"ok": True}


@app.get("/api/phones")
async def get_phones(
    request: Request,
    # Optional so share links render for someone who has never used this instance.
    # With no username nothing is classified "mine"/"cellmate" — held phones come
    # back "hostile" and unheld "uncaptured", which is accurate, just uncoloured.
    username: str = Query(default=""),
    cell: str = Query(default=""),
):
    data, stale, age_s = await _get_phones_cached()
    # One snapshot serves every poll until the next fetch: a browser that already holds it
    # gets a bodiless 304 and its HTTP cache hands fetch() the stored copy. Weak, as gzip
    # re-encodes the body; the URL carries the username and cell, so the tag needn't.
    fetched_at = _PHONES_FETCHED_WALL
    headers = {"ETag": f'W/"{fetched_at:.3f}-{int(stale)}"', "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    my_player_id, cellmate_player_ids, players = _resolve_player(data, username, cell or None)

    result = []
    for p in data.get("payphones", []):
        if len(p) <= IDX_STATUS:
            continue
        if p[IDX_STATUS] != "active":
            continue

        status = _classify_phone(p, my_player_id, cellmate_player_ids)
        holder = p[IDX_HOLDER]
        holder_name = None
        if holder and str(holder) != "0":
            player_data = players.get(str(holder))
            if isinstance(player_data, dict):
                holder_name = player_data.get("name")

        result.append({
            "id":          p[IDX_ID],
            "lon":         p[IDX_LON],
            "lat":         p[IDX_LAT],
            "status":      status,
            "holder_name": holder_name,
        })

    me = players.get(my_player_id) if my_player_id else None
    emoji = me.get("emoji") if isinstance(me, dict) else None

    return JSONResponse({"phones": result, "emoji": emoji, "stale": stale, "data_age_s": int(age_s),
                         "fetched_at": fetched_at}, headers=headers)


async def _photon(path: str, params: dict, key: tuple) -> dict:
    """GET a Photon endpoint, cached. Returns Photon's GeoJSON untouched."""
    hit = _GEO_CACHE.get(key)
    if hit is not None and time.monotonic() - hit[1] < _GEO_CACHE_TTL:
        return hit[0]
    try:
        resp = await _http().get(f"{PHOTON_URL}{path}", params=params,
                                 headers=_GEO_HEADERS, timeout=_GEO_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("features"), list):
            raise ValueError("unexpected payload from Photon")
    except (httpx.HTTPError, ValueError) as e:
        # Caught here so the generic handler doesn't blame OSRM/Vroom
        logger.warning("Geocoder failure on %s: %s: %s", path, type(e).__name__, e)
        raise HTTPException(502, "Address search is unavailable right now. "
                                 "Choose the point on the map instead.") from e
    _GEO_CACHE.pop(key, None)  # re-insert so dict order stays oldest-first
    if len(_GEO_CACHE) >= _GEO_CACHE_MAX:
        del _GEO_CACHE[next(iter(_GEO_CACHE))]
    _GEO_CACHE[key] = (data, time.monotonic())
    return data


@app.get("/api/geocode")
async def geocode(
    q:   str             = Query(..., min_length=3, max_length=200),
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lon: Optional[float] = Query(default=None, ge=-180, le=180),
):
    """Address search, limited to Australia. lat/lon bias results toward the map view."""
    q = " ".join(q.split())
    if len(q) < 3:
        raise HTTPException(422, "Search needs at least 3 characters")
    params: dict = {"q": q, "limit": 5, "lang": "en", "bbox": AU_BBOX}
    if lat is not None and lon is not None:
        # ~1 km is plenty for biasing, makes nearby searches share a cache entry,
        # and avoids handing a third party the user's exact position.
        params["lat"], params["lon"] = round(lat, 2), round(lon, 2)
    return await _photon("/api/", params, ("q", q.lower(), params.get("lat"), params.get("lon")))


@app.get("/api/reverse")
async def reverse_geocode(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
):
    """Name for a point picked on the map."""
    lat, lon = round(lat, 5), round(lon, 5)
    return await _photon("/reverse", {"lat": lat, "lon": lon, "lang": "en", "limit": 1}, ("r", lat, lon))


@app.get("/api/health")
async def health():
    """Liveness + upstream/service state, for status pages and debugging.

    Always returns 200; monitors should keyword-match on "status": "ok".
    Upstream state is reported passively from the cache — a health poll never
    adds load to the game API.
    """
    now = time.monotonic()

    async def probe(url: str) -> bool:
        try:
            resp = await _http().get(url, timeout=2.0)
            return resp.status_code < 500
        except httpx.HTTPError:
            return False

    service_names = ["osrm_foot", "osrm_bicycle", "osrm_car", "vroom"]
    results = await asyncio.gather(
        probe(f"{OSRM_URLS['foot']}/nearest/v1/driving/138.60,-34.93"),
        probe(f"{OSRM_URLS['bicycle']}/nearest/v1/driving/138.60,-34.93"),
        probe(f"{OSRM_URLS['car']}/nearest/v1/driving/138.60,-34.93"),
        probe(f"{VROOM_URL}/health"),
    )
    services = dict(zip(service_names, results))

    upstream = {
        "last_success_age_s": int(now - _PHONES_FETCHED_AT) if _PHONES_CACHE is not None else None,
        "consecutive_failures": _PHONES_FAILS,
        "serving_stale": _PHONES_CACHE is not None and _PHONES_FAILS > 0,
    }

    upstream_ok = _PHONES_FAILS == 0
    status = "ok" if upstream_ok and all(services.values()) else "degraded"
    return {"status": status, "version": APP_VERSION, "upstream": upstream, "services": services}


# This server's version: deploy.sh bakes in `git describe --tags`, so "v2.1.0" on a release and
# "v2.1.0-3-gdb9a587" three commits past it; "unknown" when the image was built another way.
APP_VERSION = os.getenv("APP_VERSION") or "unknown"
LATEST_RELEASE_URL = "https://api.github.com/repos/happyethan2/payphone-pathfinder/releases/latest"
_LATEST: tuple[dict | None, float] | None = None  # (latest release, checked at)


@app.get("/api/version")
async def get_version():
    """This server's version and the latest published release (asked of GitHub at most every 6 hours)."""
    global _LATEST
    now = time.monotonic()
    if _LATEST is None or now - _LATEST[1] > (6 * 3600 if _LATEST[0] else 600):
        rel = _LATEST[0] if _LATEST else None  # a failed check keeps the last answer
        try:
            resp = await _http().get(LATEST_RELEASE_URL, headers={"Accept": "application/vnd.github+json"}, timeout=5.0)
            resp.raise_for_status()
            j = resp.json()
            tag, url = str(j["tag_name"]), str(j["html_url"])
            if not url.startswith("https://github.com/"):  # the page links it
                raise ValueError(f"unexpected release url {url!r}")
            rel = {"tag": tag, "url": url}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            logger.warning("Latest-release check failed: %s: %s", type(e).__name__, e)
        _LATEST = (rel, now)
    return {"version": APP_VERSION, "latest": _LATEST[0]}


async def _route_section(
    a_coord: tuple[float, float], b_coord: tuple[float, float] | None, job_phone_ids: list[int],
    phone_lookup: dict[int, tuple[float, float]], profile: str, a_name: str, b_name: str,
) -> list[int]:
    """Order one section's phones from a_coord to b_coord (None: finish at the best last phone).
    a_name/b_name word the errors, e.g. "Start"/"end" or "Stop 1"/"Stop 2"."""
    # Layout: [a, phone_0, ..., phone_N(, b)]
    all_coords: list[tuple[float, float]] = [a_coord]
    job_indices: list[tuple[int, int]] = []  # (phone_id, coord_index)
    for pid in job_phone_ids:
        job_indices.append((pid, len(all_coords)))
        all_coords.append(phone_lookup[pid])
    end_idx: int | None = None
    if b_coord is not None:
        end_idx = len(all_coords)
        all_coords.append(b_coord)
    if len(all_coords) < 2:
        return []  # an open section with no phones: nothing to check or order

    # OSRM distance/duration matrix
    durations, distances = await _osrm_table(all_coords, profile)

    # Fail early with a clear message instead of a cryptic error at the
    # geometry stage when the road network can't connect the selection.
    if end_idx is not None and durations[0][end_idx] >= UNREACHABLE:
        raise HTTPException(
            400,
            f"{a_name} and {b_name} are not connected by {profile} routing. "
            "Move an endpoint or switch transport mode.",
        )
    unreachable = [
        pid for pid, ci in job_indices
        if durations[0][ci] >= UNREACHABLE
        or (end_idx is not None and durations[ci][end_idx] >= UNREACHABLE)
    ]
    if unreachable:
        # An id means nothing to a player: name the first few by their listing. A phone the game
        # can't answer for right now keeps just its id.
        found = await asyncio.gather(*(_phone_detail(pid, _PHOTOS_MAX_AGE) for pid in unreachable[:3]),
                                     return_exceptions=True)
        addrs = [d.get("address") if isinstance(d, dict) else None for d in found]
        shown = ", ".join(f"#{pid} ({a})" if a else f"#{pid}"
                          for pid, a in zip(unreachable[:10], addrs + [None] * 7))
        n     = len(unreachable)
        more  = f" (+{n - 10} more)" if n > 10 else ""
        raise HTTPException(
            400,
            f"{n} selected phone{'' if n == 1 else 's'} can't be reached by {profile}: "
            f"{shown}{more}. Deselect {'it' if n == 1 else 'them'} or switch transport mode.",
        )

    # Vroom TSP solve — skipped when there is nothing left to order.
    # If every selected phone is also an endpoint (e.g. "start here, end at this
    # phone, and that phone is my only selection"), job_phone_ids is empty. That's a
    # legitimate request, but Vroom rejects a jobs-less problem with an HTTP 400,
    # which used to bubble out as a bare 500. With no jobs to sequence, the direct
    # start→end route already *is* the answer — there is nothing to solve.
    if not job_indices:
        return []
    return await _vroom_solve(
        coords=all_coords,
        start_idx=0,
        end_idx=end_idx,
        job_indices=job_indices,
        durations=durations,
        distances=distances,
    )


@app.post("/api/route")
async def solve_route(req: RouteRequest):
    if req.profile not in OSRM_URLS:
        raise HTTPException(400, f"Unknown profile '{req.profile}'. Use: foot, bicycle, car")
    if not req.phone_ids:
        raise HTTPException(400, "phone_ids must not be empty")
    if len(req.vias) > MAX_VIAS:
        raise HTTPException(400, f"At most {MAX_VIAS} stops per route")

    # Dedupe while preserving selection order (duplicate job ids break Vroom)
    phone_ids = list(dict.fromkeys(req.phone_ids))

    data = await _fetch_phones_data()
    phone_lookup: dict[int, tuple[float, float]] = {
        p[IDX_ID]: (p[IDX_LAT], p[IDX_LON])
        for p in data.get("payphones", [])
        if len(p) > IDX_LAT
    }

    def _resolve_coord(se: StartEnd) -> tuple[float, float]:
        if se.phone_id is not None:
            if se.phone_id not in phone_lookup:
                raise HTTPException(404, f"Phone {se.phone_id} not found")
            return phone_lookup[se.phone_id]
        if se.lat is None or se.lon is None:
            raise HTTPException(400, "start/end must have lat+lon or phone_id")
        return (se.lat, se.lon)

    has_end     = req.end is not None
    start_coord = _resolve_coord(req.start)
    end_coord   = _resolve_coord(req.end) if has_end else None
    via_coords  = [(v.lat, v.lon) for v in req.vias]
    # Section k runs from anchor k to anchor k + 1; without an end the last one is open
    anchors     = [start_coord, *via_coords] + ([end_coord] if has_end else [])

    # If start/end snap to a phone_id, remove that phone from the jobs list
    # (the vehicle's presence at start/end covers the capture).
    snapped_start_id = req.start.phone_id
    snapped_end_id   = req.end.phone_id if has_end else None

    job_phone_ids = [
        pid for pid in phone_ids
        if pid != snapped_start_id and pid != snapped_end_id
    ]

    def _check_known():
        for pid in job_phone_ids:
            if pid not in phone_lookup:
                raise HTTPException(404, f"Phone {pid} not found in Payphone Tag data")

    if not via_coords:
        # OSRM's table service rejects requests above --max-table-size coordinates:
        # start + jobs (+ end, unless the route is open)
        max_jobs = MAX_TABLE_COORDS - 1 - (1 if has_end else 0)
        if len(job_phone_ids) > max_jobs:
            raise HTTPException(
                400,
                f"Too many phones selected ({len(job_phone_ids)}). The maximum is "
                f"{max_jobs} per route — split the selection into smaller batches.",
            )
        _check_known()
        names = ["Start", "end"]
        sections = [job_phone_ids]
    else:
        _check_known()
        # Stops ride inside legs, so a chain of far-flung stops would make one huge OSRM geometry
        if _hops_km(anchors) > PATH_MAX_KM[req.profile]:
            raise HTTPException(400, f"Those stops are too far apart to route by {req.profile} "
                                     f"(over {PATH_MAX_KM[req.profile]:,.0f} km between them).")
        if len(job_phone_ids) > MAX_ROUTE_PHONES:
            raise HTTPException(
                400,
                f"Too many phones selected ({len(job_phone_ids)}). The maximum is "
                f"{MAX_ROUTE_PHONES} per route with stops — deselect some.",
            )
        names = ["Start", *(f"Stop {i + 1}" for i in range(len(via_coords))), "End"]
        owner = _assign_sections(anchors, has_end, [phone_lookup[pid] for pid in job_phone_ids])
        sections = [[pid for pid, k in zip(job_phone_ids, owner) if k == s] for s in range(len(via_coords) + 1)]
        cap = MAX_TABLE_COORDS - 2
        for k, ids in enumerate(sections):
            if len(ids) > cap:
                where = f"between {names[k]} and {names[k + 1]}" if k + 1 < len(anchors) else f"after {names[k]}"
                raise HTTPException(
                    400,
                    f"Too many phones {where} ({len(ids)}). The maximum is {cap} per section — "
                    "add a stop between them or deselect some.",
                )

    orders = await asyncio.gather(*(
        _route_section(anchors[k], anchors[k + 1] if k + 1 < len(anchors) else None, ids,
                       phone_lookup, req.profile, names[k], names[k + 1])
        for k, ids in enumerate(sections)))
    ordered_ids = [pid for ids in orders for pid in ids]

    # Prepend/append snapped phones back into the final ordered list
    final_order: list[int] = []
    if snapped_start_id is not None:
        final_order.append(snapped_start_id)
    final_order.extend(ordered_ids)
    # ...but don't list it twice when start and end snap to the same phone.
    if snapped_end_id is not None and snapped_end_id != snapped_start_id:
        final_order.append(snapped_end_id)

    # Build visit sequence for geometry: start → phone_0 → ... → phone_N → end.
    # Walk only the solved jobs here, not final_order: a snapped endpoint's
    # coordinate *is* start_coord/end_coord, so including it would repeat that point
    # and emit a zero-length leading/trailing leg — two wasted OSRM round-trips per
    # route and junk entries in path.features. The endpoints instead carry their
    # phone id as a label, so legs are still attributed correctly.
    # Stops never end a leg: they ride along inside the leg that passes them.
    visit_coords, visit_labels = [start_coord], [snapped_start_id]
    vias_between: dict[int, list[tuple[float, float]]] = {}
    pending: list[tuple[float, float]] = []
    for k, ids in enumerate(orders):
        for pid in ids:
            if pending:
                vias_between[len(visit_coords) - 1], pending = pending, []
            visit_coords.append(phone_lookup[pid])
            visit_labels.append(pid)
        if k < len(via_coords):
            pending.append(via_coords[k])
    if has_end:  # an open route's geometry simply stops at the last phone...
        if pending:
            vias_between[len(visit_coords) - 1] = pending
        visit_coords.append(end_coord)
        visit_labels.append(snapped_end_id)
    elif pending:  # ...or at its last stop, when stops come after every phone
        if pending[:-1]:
            vias_between[len(visit_coords) - 1] = pending[:-1]
        visit_coords.append(pending[-1])
        visit_labels.append(None)

    features, legs_summary, total_distance, total_duration = \
        await _build_route_geometry(visit_coords, visit_labels, req.profile, vias_between)

    out = {
        "ordered_ids":      final_order,
        "total_distance_m": total_distance,
        "total_duration_s": total_duration,
        "path": {
            "type":     "FeatureCollection",
            "features": features,
        },
        "legs": legs_summary,
    }
    if via_coords:
        # Stop i comes after the first via_after[i] entries of ordered_ids
        base = 1 if snapped_start_id is not None else 0
        out["via_after"] = [base + sum(len(ids) for ids in orders[:i + 1]) for i in range(len(via_coords))]
    return out


@app.get("/api/path")
async def road_path(
    profile: str = Query(...),
    points:  str = Query(..., description="lat,lon;lat,lon;… — 2 to 10 points"),
):
    """The road through the plan's points, for the preview line and Along Path. Simplified to
    20 m: plenty for a line on the map and for picking phones within a kilometre of it."""
    if profile not in OSRM_URLS:
        raise HTTPException(400, f"Unknown profile '{profile}'. Use: foot, bicycle, car")
    bad = HTTPException(400, "points must be lat,lon pairs separated by ;")
    try:
        pts = [tuple(round(float(v), 5) for v in part.split(",")) for part in points.split(";")]
    except ValueError:
        raise bad
    if not 2 <= len(pts) <= 10:
        raise HTTPException(400, "Give 2 to 10 points")
    if any(len(p) != 2 or not (-90 <= p[0] <= 90 and -180 <= p[1] <= 180) for p in pts):
        raise bad  # also catches nan, which fails every comparison
    if _hops_km(pts) > PATH_MAX_KM[profile]:
        raise HTTPException(400, f"That path is too long to preview by {profile} "
                                 f"(over {PATH_MAX_KM[profile]:,.0f} km between the points).")
    key = (profile, tuple(pts))
    hit = _PATH_CACHE.get(key)
    if hit is None or time.monotonic() - hit[1] >= _PATH_CACHE_TTL:
        # The whole job under the semaphore: OSRM, parsing its answer, simplifying and serialising
        async with _PATH_SEM:
            route = await _osrm_route(pts, profile, steps=False)

            def build() -> bytes:
                coords = _simplify(route["geometry"]["coordinates"])
                return json.dumps({
                    "distance_m": route["distance"],
                    "duration_s": route["duration"],
                    "geometry":   {"type": "LineString", "coordinates": [[round(x, 5), round(y, 5)] for x, y in coords]},
                }, separators=(",", ":")).encode()
            body = await asyncio.to_thread(build)
        _PATH_CACHE.pop(key, None)  # re-insert so dict order stays oldest-first
        if len(_PATH_CACHE) >= _PATH_CACHE_MAX:
            del _PATH_CACHE[next(iter(_PATH_CACHE))]
        _PATH_CACHE[key] = hit = (body, time.monotonic())
    return Response(hit[0], media_type="application/json", headers={"Cache-Control": "max-age=3600"})


@app.post("/api/orienteer")
async def solve_orienteer(req: OrienteerRequest):
    """Time-budget orienteering: find the most phones capturable travelling from start to end
    within req.time_budget_s seconds (includes req.service_time_s per stop for tagging).

    Candidates are filtered to phones within a corridor ellipse between start and end
    (scaled to the time budget and profile speed), capped at req.max_candidates.
    """
    if req.profile not in OSRM_URLS:
        raise HTTPException(400, f"Unknown profile '{req.profile}'. Use: foot, bicycle, car")
    if not (req.include_hostile or req.include_uncaptured):
        raise HTTPException(400, "At least one of include_hostile or include_uncaptured must be true")

    # Clamp client-supplied candidate cap to what the OSRM table service allows
    max_candidates = min(req.max_candidates, MAX_TABLE_COORDS - 2)

    # Build phone lookup
    data = await _fetch_phones_data()
    phone_lookup: dict[int, tuple[float, float]] = {}
    for p in data.get("payphones", []):
        if len(p) > IDX_LAT:
            phone_lookup[p[IDX_ID]] = (p[IDX_LAT], p[IDX_LON])

    # Resolve start coords
    if req.start.phone_id is not None:
        if req.start.phone_id not in phone_lookup:
            raise HTTPException(404, f"Start phone {req.start.phone_id} not found")
        start_lat, start_lon = phone_lookup[req.start.phone_id]
    elif req.start.lat is not None and req.start.lon is not None:
        start_lat, start_lon = req.start.lat, req.start.lon
    else:
        raise HTTPException(400, "start must have lat+lon or phone_id")

    # Resolve end coords
    if req.end.phone_id is not None:
        if req.end.phone_id not in phone_lookup:
            raise HTTPException(404, f"End phone {req.end.phone_id} not found")
        end_lat, end_lon = phone_lookup[req.end.phone_id]
    elif req.end.lat is not None and req.end.lon is not None:
        end_lat, end_lon = req.end.lat, req.end.lon
    else:
        raise HTTPException(400, "end must have lat+lon or phone_id")

    # Classify phones
    my_player_id, cellmate_player_ids, _ = _resolve_player(data, req.username, req.cell or None)
    # Without the history the route would include phones asked to be skipped: fail instead
    visited = await _fetch_past_capture_ids(req.username, req.cell) if req.skip_visited else set()

    # Corridor ellipse filter — keep phones where dist(start,p) + dist(p,end) ≤ max_corridor
    # Conservative profile speeds so the ellipse doesn't miss reachable phones
    PROFILE_SPEED_KMH: dict[str, float] = {"foot": 4.0, "bicycle": 12.0, "car": 40.0}
    speed = PROFILE_SPEED_KMH.get(req.profile, 10.0)
    max_corridor_km = (req.time_budget_s / 3600.0) * speed * 1.5  # 1.5× slack factor

    candidates: list[tuple[int, float, float, float]] = []  # (phone_id, lat, lon, corridor_km)

    for p in data.get("payphones", []):
        if len(p) <= IDX_STATUS or p[IDX_STATUS] != "active":
            continue
        status = _classify_phone(p, my_player_id, cellmate_player_ids)
        # Mine and Cellmates decide their own phones; the visited skip only narrows the rest
        if {"mine": req.skip_mine, "cellmate": req.skip_cellmates}.get(status, p[IDX_ID] in visited):
            continue
        if status == "hostile"    and not req.include_hostile:
            continue
        if status == "uncaptured" and not req.include_uncaptured:
            continue
        lat, lon   = p[IDX_LAT], p[IDX_LON]
        d_start    = _haversine_km(start_lat, start_lon, lat, lon)
        d_end      = _haversine_km(end_lat,   end_lon,   lat, lon)
        corridor   = d_start + d_end
        if corridor <= max_corridor_km:
            candidates.append((p[IDX_ID], lat, lon, corridor))

    if not candidates:
        raise HTTPException(404, "No candidate phones found within the route corridor and time budget")

    # Cap to nearest-corridor-first N candidates
    if len(candidates) > max_candidates:
        candidates.sort(key=lambda c: c[3])
        candidates = candidates[:max_candidates]

    # Build coordinate list: [start, phone_0…phone_N, end]
    all_coords: list[tuple[float, float]] = [(start_lat, start_lon)]
    job_indices: list[tuple[int, int]] = []
    for phone_id, lat, lon, _ in candidates:
        coord_idx = len(all_coords)
        all_coords.append((lat, lon))
        job_indices.append((phone_id, coord_idx))
    all_coords.append((end_lat, end_lon))
    end_coord_idx = len(all_coords) - 1

    # OSRM matrix
    durations, distances = await _osrm_table(all_coords, req.profile)

    # VROOM solve — A→B with time budget and per-stop service time
    vroom_req = {
        "vehicles": [{
            "id":          0,
            "start_index": 0,
            "end_index":   end_coord_idx,
            "profile":     "driving",
            "time_window": [0, req.time_budget_s],
        }],
        "jobs": [
            {"id": phone_id, "location_index": coord_idx, "service": req.service_time_s}
            for phone_id, coord_idx in job_indices
        ],
        "matrices": {
            "driving": {
                "durations": durations,
                "distances": distances,
            }
        },
    }
    resp = await _http().post(VROOM_URL, json=vroom_req, timeout=120.0)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code", 0) != 0:
        raise HTTPException(502, f"Vroom error: {body.get('error', 'unknown')}")

    routes = body.get("routes", [])
    if not routes:
        raise HTTPException(502, "Vroom returned no routes")

    ordered_ids = [s["id"] for s in routes[0].get("steps", []) if s.get("type") == "job"]

    if not ordered_ids:
        raise HTTPException(404, "No phones can be reached within the time budget")

    # Use VROOM's own duration accounting (includes travel + per-stop service time)
    vroom_travel_s  = routes[0].get("duration", 0)
    vroom_service_s = routes[0].get("service", 0)
    total_duration_vroom = vroom_travel_s + vroom_service_s

    # Build geometry: start → phones → end
    visit_coords = [(start_lat, start_lon)] + [phone_lookup[pid] for pid in ordered_ids] + [(end_lat, end_lon)]
    visit_labels = [None] + ordered_ids + [None]

    features, legs_summary, total_distance, _ = \
        await _build_route_geometry(visit_coords, visit_labels, req.profile)

    return {
        "ordered_ids":      ordered_ids,
        "total_distance_m": total_distance,
        "total_duration_s": total_duration_vroom,
        "path": {
            "type":     "FeatureCollection",
            "features": features,
        },
        "legs": legs_summary,
    }


@app.get("/cert.pem")
async def download_cert():
    """Serve the self-signed CA cert so mobile devices can install it."""
    from fastapi.responses import FileResponse
    if not os.path.isfile(CERT_FILE):
        raise HTTPException(404, "No certificate is configured on this instance")
    return FileResponse(CERT_FILE, media_type="application/x-pem-file",
                        headers={"Content-Disposition": "attachment; filename=payphone-pathfinder.pem"})


@app.get("/api/config.js")
async def serve_config_js():
    """Expose per-instance frontend config as a JS global.

    The frontend has no build step and is mounted read-only, so it can't be
    templated at deploy time. A tiny blocking <script src> is the simplest way to
    get host config into top-level code (TILE_URLS is built synchronously, before
    any fetch could resolve) with no flash of unkeyed tiles.
    """
    payload = json.dumps({"cartoApiKey": CARTO_API_KEY, "reports": _reports_on()})
    return Response(
        content=f"window.PP_CONFIG = {payload};\n",
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma":        "no-cache",
            "Expires":       "0",
        },
    )


@app.get("/")
async def serve_index():
    """Serve index.html with no-cache headers so browsers always get the latest version.

    The stylesheet link gets ?v=<hash of styles.css>: Cloudflare's browser TTL overrides
    our no-cache on static files, so only a new URL is sure to fetch a changed one. Hashed
    per request, not at startup, because a frontend-only deploy doesn't restart this process."""
    with open(os.path.join(FRONTEND_DIR, "index.html"), encoding="utf-8") as f:
        html = f.read()
    try:
        with open(os.path.join(FRONTEND_DIR, "styles.css"), "rb") as f:
            v = hashlib.sha256(f.read()).hexdigest()[:10]
        html = html.replace('href="styles.css"', f'href="styles.css?v={v}"', 1)
    except OSError:
        pass  # gone for a moment (a checkout of the live tree): the plain link beats a 500
    return Response(
        content=html,
        media_type="text/html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma":        "no-cache",
            "Expires":       "0",
        },
    )


class RevalidatingStaticFiles(StaticFiles):
    """No build step means no hashed filenames, so a browser that heuristically
    caches styles.css keeps showing the old one after a change. Make it ask every
    time; the ETag turns an unchanged file into a cheap 304."""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Static files — MUST be mounted after all API routes.
# Conditional so the module also imports outside Docker (tests, local uvicorn).
if os.path.isdir(FRONTEND_DIR):
    app.mount("/", RevalidatingStaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
