"""Endpoint contract tests with all upstreams (game API, OSRM, Vroom) mocked."""
import hashlib
import json
import re
import time
from pathlib import Path

import httpx
import pytest

import main
from conftest import SAMPLE_PHONES, mock_phones_ok


def _host(url: str) -> str:
    return httpx.URL(url).host


OSRM_HOSTS  = {profile: _host(url) for profile, url in main.OSRM_URLS.items()}
VROOM_HOST  = _host(main.VROOM_URL)
UNREACH     = main.UNREACHABLE


def _matrix(n: int, value: int = 100) -> list[list[int]]:
    return [[0 if i == j else value for j in range(n)] for i in range(n)]


def mock_osrm_table(router, profile: str, durations, distances=None):
    return router.get(host=OSRM_HOSTS[profile], path__regex=r"/table/.*").mock(
        return_value=httpx.Response(200, json={
            "code": "Ok",
            "durations": durations,
            "distances": distances or durations,
        })
    )


def mock_osrm_routes(router, profile: str):
    leg = {
        "geometry": {"type": "LineString", "coordinates": [[138.60, -34.92], [138.61, -34.93]]},
        "distance": 1000.0,
        "duration": 120.0,
        "legs": [{"steps": [{"maneuver": {"type": "turn"}, "name": "Main St",
                             "distance": 500, "duration": 60}]}],
    }
    return router.get(host=OSRM_HOSTS[profile], path__regex=r"/route/.*").mock(
        return_value=httpx.Response(200, json={"code": "Ok", "routes": [leg]})
    )


def mock_vroom_rejects_empty(router):
    """Mimic vroom-express refusing a problem with no jobs (HTTP 400).

    This is what actually produced the reported HTTP 500: the backend filtered every
    selected phone out of the jobs list, posted an empty problem anyway, and let the
    resulting HTTPStatusError escape.
    """
    return router.post(host=VROOM_HOST).mock(
        return_value=httpx.Response(400, json={"code": 1, "error": "Invalid jobs."})
    )


def mock_vroom(router, job_order, duration=240, service=0):
    steps = [{"type": "start"}] + [{"type": "job", "id": i} for i in job_order] + [{"type": "end"}]
    return router.post(host=VROOM_HOST).mock(
        return_value=httpx.Response(200, json={
            "code": 0,
            "routes": [{"steps": steps, "duration": duration, "service": service}],
        })
    )


# ── /api/phones ─────────────────────────────────────────────────────

async def test_phones_shaping(client, mock_api):
    mock_phones_ok(mock_api)

    r = await client.get("/api/phones", params={"username": "GhostScout"})

    assert r.status_code == 200
    body = r.json()
    assert body["stale"] is False
    phones = {p["id"]: p for p in body["phones"]}
    # Inactive phone 5 filtered out
    assert set(phones) == {1, 2, 3, 4, 6}
    assert phones[1]["status"] == "uncaptured"
    assert phones[2]["status"] == "mine"
    assert phones[3]["status"] == "cellmate"
    assert phones[4]["status"] == "hostile"
    assert phones[6]["status"] == "uncaptured"
    # holder_name resolved from the players map (escaping is the frontend's job)
    assert phones[4]["holder_name"] == "<b>Rival</b>"
    assert phones[1]["holder_name"] is None
    # The viewer's own emoji, for the avatar
    assert body["emoji"] == "💤"


async def test_phones_username_case_insensitive(client, mock_api):
    mock_phones_ok(mock_api)

    r = await client.get("/api/phones", params={"username": "ghostscout"})

    phones = {p["id"]: p for p in r.json()["phones"]}
    assert phones[2]["status"] == "mine"
    assert r.json()["emoji"] == "💤"


async def test_phones_player_without_emoji(client, mock_api):
    mock_phones_ok(mock_api)

    r = await client.get("/api/phones", params={"username": "Mate"})

    assert r.json()["emoji"] is None


async def test_phones_without_username(client, mock_api):
    """Share links must render for someone who has never used this instance."""
    mock_phones_ok(mock_api)

    r = await client.get("/api/phones")

    assert r.status_code == 200
    phones = {p["id"]: p for p in r.json()["phones"]}
    assert set(phones) == {1, 2, 3, 4, 6}
    # Nobody is "me", so nothing is mine or a cellmate — held phones read hostile.
    assert not any(p["status"] in ("mine", "cellmate") for p in phones.values())
    assert phones[2]["status"] == "hostile"
    assert phones[1]["status"] == "uncaptured"
    # Holder names are public data and still resolve, so tooltips keep working.
    assert phones[4]["holder_name"] == "<b>Rival</b>"
    assert r.json()["emoji"] is None


async def test_phones_blank_username_does_not_match_blank_player(client, mock_api):
    """A player with no name must not be claimed as the anonymous viewer."""
    payload = json.loads(json.dumps(SAMPLE_PHONES))
    payload["players"]["7"]["name"] = ""
    mock_api.get(main.PHONES_URL).mock(return_value=httpx.Response(200, json=payload))

    r = await client.get("/api/phones", params={"username": ""})

    assert r.status_code == 200
    phones = {p["id"]: p for p in r.json()["phones"]}
    assert phones[2]["status"] != "mine"


# ── /api/past-captures ──────────────────────────────────────────────

async def test_past_captures_happy_path(client, mock_api):
    mock_phones_ok(mock_api)
    captures = mock_api.get(f"{main.PAYPHONE_API_BASE}/player/7/past-captures").mock(
        return_value=httpx.Response(200, json={"payphoneIds": [10, 2, "11"]})
    )

    r = await client.get("/api/past-captures", params={"username": "GhostScout"})

    assert r.status_code == 200
    assert r.json()["captured"] == [2, 10, 11]
    assert captures.call_count == 1

    # Cached per-user: a second request stays off the game API
    await client.get("/api/past-captures", params={"username": "GhostScout"})
    assert captures.call_count == 1


async def test_past_captures_separate_users(client, mock_api):
    mock_phones_ok(mock_api)
    mine = mock_api.get(f"{main.PAYPHONE_API_BASE}/player/7/past-captures").mock(
        return_value=httpx.Response(200, json={"payphoneIds": [1]})
    )
    mates = mock_api.get(f"{main.PAYPHONE_API_BASE}/player/8/past-captures").mock(
        return_value=httpx.Response(200, json={"payphoneIds": [2]})
    )

    r1 = await client.get("/api/past-captures", params={"username": "GhostScout"})
    r2 = await client.get("/api/past-captures", params={"username": "Mate"})

    assert r1.json()["captured"] == [1]
    assert r2.json()["captured"] == [2]
    assert mine.call_count == 1 and mates.call_count == 1


async def test_past_captures_unknown_user_is_empty(client, mock_api):
    mock_phones_ok(mock_api)

    r = await client.get("/api/past-captures", params={"username": "NoSuchPlayer"})

    assert r.status_code == 200
    assert r.json()["captured"] == []


async def test_past_captures_stale_fallback(client, mock_api):
    mock_phones_ok(mock_api)
    captures = mock_api.get(f"{main.PAYPHONE_API_BASE}/player/7/past-captures").mock(
        return_value=httpx.Response(200, json={"payphoneIds": [10]})
    )
    await client.get("/api/past-captures", params={"username": "GhostScout"})

    # Entry expires, then the captures endpoint starts failing
    ids, _ = main._CAPTURES_CACHE["ghostscout"]
    main._CAPTURES_CACHE["ghostscout"] = (ids, time.monotonic() - main._CAPTURES_CACHE_TTL - 1)
    captures.mock(return_value=httpx.Response(500))

    r = await client.get("/api/past-captures", params={"username": "GhostScout"})

    assert r.status_code == 200
    assert r.json()["captured"] == [10]


# ── /api/route ──────────────────────────────────────────────────────

ROUTE_START_END = {
    "start": {"lat": -34.91, "lon": 138.59},
    "end":   {"lat": -34.98, "lon": 138.66},
}


async def test_route_unknown_profile(client):
    r = await client.post("/api/route", json={
        "phone_ids": [1], "profile": "helicopter", **ROUTE_START_END,
    })
    assert r.status_code == 400
    assert "Unknown profile" in r.json()["detail"]


async def test_route_empty_ids(client):
    r = await client.post("/api/route", json={
        "phone_ids": [], "profile": "car", **ROUTE_START_END,
    })
    assert r.status_code == 400


async def test_route_too_many_phones(client, mock_api):
    mock_phones_ok(mock_api)
    r = await client.post("/api/route", json={
        "phone_ids": list(range(1, main.MAX_TABLE_COORDS + 1)),  # 200 jobs + 2 endpoints
        "profile": "car", **ROUTE_START_END,
    })
    assert r.status_code == 400
    assert "Too many phones" in r.json()["detail"]


async def test_route_table_limit_counts_actual_coordinates(client, mock_api, monkeypatch):
    # 4 coordinates allowed: an open route fits 3 phones, a closed one only 2
    monkeypatch.setattr(main, "MAX_TABLE_COORDS", 4)
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(4))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[1, 2, 3])
    open_r = await client.post("/api/route", json={"phone_ids": [1, 2, 3], "profile": "car",
                                                   "start": {"lat": -34.91, "lon": 138.59}})
    assert open_r.status_code == 200
    closed_r = await client.post("/api/route", json={"phone_ids": [1, 2, 3], "profile": "car", **ROUTE_START_END})
    assert closed_r.status_code == 400
    assert "maximum is 2" in closed_r.json()["detail"]


async def test_route_happy_path(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(4))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[4, 1])

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4], "profile": "car", **ROUTE_START_END,
    })

    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [4, 1]
    # start→4, 4→1, 1→end
    assert len(body["path"]["features"]) == 3
    assert len(body["legs"]) == 3
    assert body["total_distance_m"] == pytest.approx(3000.0)
    assert body["total_duration_s"] == pytest.approx(360.0)
    assert body["legs"][0]["steps"][0]["name"] == "Main St"
    # Leg endpoints line up with the visit order
    assert [l["to_id"] for l in body["legs"]] == [4, 1, None]


async def test_route_dedupes_phone_ids(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(4))
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom(mock_api, job_order=[1, 4])

    r = await client.post("/api/route", json={
        "phone_ids": [1, 1, 4, 4, 1], "profile": "car", **ROUTE_START_END,
    })

    assert r.status_code == 200
    vroom_req = json.loads(vroom.calls.last.request.content)
    assert [j["id"] for j in vroom_req["jobs"]] == [1, 4]


async def test_route_unreachable_phone_clear_error(client, mock_api):
    mock_phones_ok(mock_api)
    durations = _matrix(4)
    durations[0][1] = UNREACH  # start → phone 1 impossible
    mock_osrm_table(mock_api, "foot", durations)
    _mock_phone(mock_api, 1, {"address": " 557 ALBANY HWY  NR LANCASTER, MCKAIL "})

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4], "profile": "foot", **ROUTE_START_END,
    })

    assert r.status_code == 400
    assert r.json()["detail"] == ("1 selected phone can't be reached by foot: "
                                  "#1 (557 ALBANY HWY NR LANCASTER, MCKAIL). Deselect it or switch transport mode.")


async def test_route_disconnected_endpoints_clear_error(client, mock_api):
    mock_phones_ok(mock_api)
    durations = _matrix(4)
    durations[0][3] = UNREACH  # start → end impossible
    mock_osrm_table(mock_api, "foot", durations)

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4], "profile": "foot", **ROUTE_START_END,
    })

    assert r.status_code == 400
    assert "Start and end are not connected" in r.json()["detail"]


async def test_route_unknown_phone_404(client, mock_api):
    mock_phones_ok(mock_api)
    r = await client.post("/api/route", json={
        "phone_ids": [999], "profile": "car", **ROUTE_START_END,
    })
    assert r.status_code == 404


async def test_route_snapped_endpoints_cover_captures(client, mock_api):
    mock_phones_ok(mock_api)
    # Start snapped to phone 1, end snapped to phone 4 → only phone 6 remains a job
    mock_osrm_table(mock_api, "car", _matrix(3))
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom(mock_api, job_order=[6])

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4, 6],
        "start": {"phone_id": 1}, "end": {"phone_id": 4},
        "profile": "car",
    })

    assert r.status_code == 200
    assert r.json()["ordered_ids"] == [1, 6, 4]
    vroom_req = json.loads(vroom.calls.last.request.content)
    assert [j["id"] for j in vroom_req["jobs"]] == [6]
    # A snapped endpoint's coordinate *is* start_coord/end_coord, so the visit list
    # must not repeat it: start(=1)→6 and 6→end(=4), not four legs with two of
    # zero length. Endpoint legs are still attributed to their phone id.
    legs = r.json()["legs"]
    assert len(legs) == 2
    assert [(l["from_id"], l["to_id"]) for l in legs] == [(1, 6), (6, 4)]


async def test_route_single_phone_that_is_the_endpoint(client, mock_api):
    """The bug from Discord: one selected phone which is also the end point.

    Filtering endpoint-snapped phones out of the jobs list leaves nothing to solve.
    Vroom rejects a jobs-less problem with a 400, which used to surface as a bare
    HTTP 500. It's a legitimate request, so it must return a direct start→end route.
    """
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(2))
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom_rejects_empty(mock_api)

    r = await client.post("/api/route", json={
        "phone_ids": [1],
        "start": {"lat": -34.91, "lon": 138.59},
        "end":   {"phone_id": 1},
        "profile": "car",
    })

    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1]
    assert len(body["legs"]) == 1
    assert body["legs"][0]["to_id"] == 1
    # Nothing to sequence → Vroom should never have been asked.
    assert not vroom.called


async def test_route_all_selected_are_endpoints(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(2))
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom_rejects_empty(mock_api)

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4],
        "start": {"phone_id": 1}, "end": {"phone_id": 4},
        "profile": "car",
    })

    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 4]
    assert len(body["legs"]) == 1
    assert (body["legs"][0]["from_id"], body["legs"][0]["to_id"]) == (1, 4)
    assert not vroom.called


async def test_route_start_and_end_same_phone_not_duplicated(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(3))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[6])

    r = await client.post("/api/route", json={
        "phone_ids": [1, 6],
        "start": {"phone_id": 1}, "end": {"phone_id": 1},
        "profile": "car",
    })

    assert r.status_code == 200
    ordered = r.json()["ordered_ids"]
    assert ordered == [1, 6]
    assert ordered.count(1) == 1


# ── Open routes (no end) ────────────────────────────────────────────

OPEN_START = {"start": {"lat": -34.91, "lon": 138.59}}


async def test_route_open_finishes_at_last_phone(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table(mock_api, "car", _matrix(3))   # start + 2 phones, no end
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom(mock_api, job_order=[4, 1])
    r = await client.post("/api/route", json={"phone_ids": [1, 4], "profile": "car", **OPEN_START})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [4, 1]
    # start→4, 4→1 — no leg back out to an end point
    assert [(leg["from_id"], leg["to_id"]) for leg in body["legs"]] == [(None, 4), (4, 1)]
    vehicle = json.loads(vroom.calls.last.request.content)["vehicles"][0]
    assert "end_index" not in vehicle
    assert table.calls.last.request.url.path.count(";") == 2   # 3 coordinates


async def test_route_explicit_null_end_is_open(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(3))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[1, 4])
    r = await client.post("/api/route", json={"phone_ids": [1, 4], "profile": "car", **OPEN_START, "end": None})
    assert r.status_code == 200
    assert len(r.json()["legs"]) == 2


async def test_route_open_unreachable_phone_clear_error(client, mock_api):
    mock_phones_ok(mock_api)
    durations = _matrix(3)
    durations[0][1] = UNREACH
    mock_osrm_table(mock_api, "car", durations)
    _mock_phone(mock_api, 1, status=503)  # the game can't say where it is: the id still names it
    r = await client.post("/api/route", json={"phone_ids": [1, 4], "profile": "car", **OPEN_START})
    assert r.status_code == 400
    assert "can't be reached by car: #1. Deselect it" in r.json()["detail"]


async def test_route_open_only_phone_is_start(client, mock_api):
    # Nothing left to visit: no solve, no legs, still a valid answer
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(1))
    vroom = mock_vroom(mock_api, job_order=[])
    r = await client.post("/api/route", json={"phone_ids": [1], "profile": "car", "start": {"phone_id": 1}})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1]
    assert body["legs"] == []
    assert vroom.call_count == 0


async def test_route_upstream_failure_returns_502(client, mock_api):
    """OSRM/Vroom falling over must not read as a bare 500 in the frontend."""
    mock_phones_ok(mock_api)
    mock_api.get(host=OSRM_HOSTS["car"], path__regex=r"/table/.*").mock(
        return_value=httpx.Response(500, text="osrm exploded")
    )

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4], "profile": "car", **ROUTE_START_END,
    })

    assert r.status_code == 502
    detail = r.json()["detail"]
    assert "OSRM" in detail and "Vroom" in detail


async def test_route_upstream_connect_error_returns_502(client, mock_api):
    mock_phones_ok(mock_api)
    mock_api.get(host=OSRM_HOSTS["car"], path__regex=r"/table/.*").mock(
        side_effect=httpx.ConnectError("connection refused")
    )

    r = await client.post("/api/route", json={
        "phone_ids": [1, 4], "profile": "car", **ROUTE_START_END,
    })

    assert r.status_code == 502


# ── /api/config.js ──────────────────────────────────────────────────

async def test_config_js_exposes_carto_key(client, monkeypatch):
    monkeypatch.setattr(main, "CARTO_API_KEY", "test-key-123")
    r = await client.get("/api/config.js")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/javascript")
    assert "window.PP_CONFIG" in r.text
    assert '"cartoApiKey": "test-key-123"' in r.text


async def test_config_js_blank_key_is_valid_js(client, monkeypatch):
    monkeypatch.setattr(main, "CARTO_API_KEY", "")
    r = await client.get("/api/config.js")

    assert r.status_code == 200
    assert '"cartoApiKey": ""' in r.text


# ── / (index.html) ──────────────────────────────────────────────────

async def test_index_links_stylesheet_by_content_hash(client, tmp_path, monkeypatch):
    # The real index.html, so its link text can't drift from what serve_index rewrites
    real = Path(__file__).resolve().parents[2] / "frontend" / "index.html"
    (tmp_path / "index.html").write_bytes(real.read_bytes())
    css = tmp_path / "styles.css"
    css.write_bytes(b"a {}")
    monkeypatch.setattr(main, "FRONTEND_DIR", str(tmp_path))

    r = await client.get("/")
    assert f'href="styles.css?v={hashlib.sha256(b"a {}").hexdigest()[:10]}"' in r.text
    assert 'href="styles.css"' not in r.text
    assert r.headers["cache-control"] == "no-cache, no-store, must-revalidate"

    css.write_bytes(b"b {}")  # a frontend deploy: the next page load names the new file, no restart
    r = await client.get("/")
    assert f'href="styles.css?v={hashlib.sha256(b"b {}").hexdigest()[:10]}"' in r.text

    css.unlink()  # mid-checkout: still the page, with the plain link
    r = await client.get("/")
    assert r.status_code == 200 and 'href="styles.css"' in r.text


# ── /api/orienteer ──────────────────────────────────────────────────

async def test_orienteer_happy_path(client, mock_api):
    mock_phones_ok(mock_api)
    # Candidates: 1 + 6 (uncaptured) and 4 (hostile); mine/cellmate excluded → 5 coords
    mock_osrm_table(mock_api, "car", _matrix(5))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[1, 4], duration=500, service=120)

    r = await client.post("/api/orienteer", json={
        "start": {"lat": -34.92, "lon": 138.60},
        "end":   {"lat": -34.97, "lon": 138.65},
        "profile": "car",
        "time_budget_s": 3600,
        "service_time_s": 60,
        "username": "GhostScout",
    })

    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 4]
    assert body["total_duration_s"] == 620  # vroom travel + service accounting
    assert len(body["path"]["features"]) == 3


async def test_orienteer_excludes_own_and_cellmate_phones(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table(mock_api, "car", _matrix(5))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[1])

    r = await client.post("/api/orienteer", json={
        "start": {"lat": -34.92, "lon": 138.60},
        "end":   {"lat": -34.97, "lon": 138.65},
        "profile": "car",
        "time_budget_s": 3600,
        "service_time_s": 60,
        "username": "GhostScout",
    })

    assert r.status_code == 200
    # Table request: start + candidates {1, 4, 6} + end = 5 coordinates
    coord_str = str(table.calls.last.request.url.path).split("/")[-1]
    assert coord_str.count(";") == 4


def _orienteer_job_ids(vroom) -> list[int]:
    return sorted(j["id"] for j in json.loads(vroom.calls.last.request.content)["jobs"])


async def test_orienteer_skip_switches(client, mock_api):
    # Past captures 1 (unheld now) and 2 (mine). Mine and Cellmates decide phones 2 and 3;
    # skipping visited phones only drops 1
    mock_phones_ok(mock_api)
    mock_api.get(f"{main.PAYPHONE_API_BASE}/player/7/past-captures").mock(
        return_value=httpx.Response(200, json={"payphoneIds": [1, 2]}))
    mock_osrm_table_sized(mock_api, "car")
    mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom(mock_api, job_order=[3])
    base = {"start": {"lat": -34.92, "lon": 138.60}, "end": {"lat": -34.97, "lon": 138.65},
            "profile": "car", "time_budget_s": 3600, "username": "GhostScout"}

    r = await client.post("/api/orienteer", json={**base, "skip_mine": False, "skip_cellmates": False})
    assert r.status_code == 200
    assert _orienteer_job_ids(vroom) == [1, 2, 3, 4, 6]

    r = await client.post("/api/orienteer", json={**base, "skip_visited": True, "skip_mine": False,
                                                   "skip_cellmates": False})
    assert r.status_code == 200
    assert _orienteer_job_ids(vroom) == [2, 3, 4, 6]

    r = await client.post("/api/orienteer", json={**base, "skip_visited": True})
    assert r.status_code == 200
    assert _orienteer_job_ids(vroom) == [4, 6]


async def test_orienteer_skip_visited_fails_without_history(client, mock_api):
    mock_phones_ok(mock_api)
    mock_api.get(f"{main.PAYPHONE_API_BASE}/player/7/past-captures").mock(return_value=httpx.Response(500))
    r = await client.post("/api/orienteer", json={
        "start": {"lat": -34.92, "lon": 138.60}, "end": {"lat": -34.97, "lon": 138.65},
        "profile": "car", "time_budget_s": 3600, "username": "GhostScout", "skip_visited": True})
    assert r.status_code == 503


# ── /api/photo-coverage ─────────────────────────────────────────────

async def test_photo_coverage_happy_path(client, mock_api):
    route = mock_api.get(main.PHOTO_COVERAGE_URL).mock(
        return_value=httpx.Response(200, json={"ids": [46, 17, 40]})
    )

    r = await client.get("/api/photo-coverage")

    assert r.status_code == 200
    assert r.json()["has_photo"] == [17, 40, 46]  # sorted
    assert route.call_count == 1

    # Second request within TTL is served from cache — no extra upstream call
    await client.get("/api/photo-coverage")
    assert route.call_count == 1


async def test_photo_coverage_missing_ids_key_is_empty(client, mock_api):
    route = mock_api.get(main.PHOTO_COVERAGE_URL).mock(
        return_value=httpx.Response(200, json={})
    )

    r = await client.get("/api/photo-coverage")

    assert r.status_code == 200
    assert r.json()["has_photo"] == []

    # An empty coverage set must still cache — no re-fetch within the TTL
    await client.get("/api/photo-coverage")
    assert route.call_count == 1


async def test_photo_coverage_cold_failure_503(client, mock_api):
    mock_api.get(main.PHOTO_COVERAGE_URL).mock(return_value=httpx.Response(500))

    r = await client.get("/api/photo-coverage")

    assert r.status_code == 503
    assert r.json()["detail"] == main.UPSTREAM_DOWN_DETAIL


async def test_photo_coverage_cooldown_skips_upstream(client, mock_api):
    # With no cached snapshot, a hit inside the failure cooldown must 503
    # immediately without touching upstream.
    main._PHOTO_FAIL_UNTIL = time.monotonic() + main._PHONES_FAIL_COOLDOWN
    route = mock_api.get(main.PHOTO_COVERAGE_URL).mock(return_value=httpx.Response(200, json={"ids": [1]}))

    r = await client.get("/api/photo-coverage")

    assert r.status_code == 503
    assert route.call_count == 0


async def test_photo_coverage_stale_fallback(client, mock_api):
    main._PHOTO_CACHE    = {42}
    main._PHOTO_CACHE_AT = time.monotonic() - main._PHOTO_CACHE_TTL - 1
    mock_api.get(main.PHOTO_COVERAGE_URL).mock(return_value=httpx.Response(500))

    r = await client.get("/api/photo-coverage")

    assert r.status_code == 200
    assert r.json()["has_photo"] == [42]


# ── /api/health ─────────────────────────────────────────────────────

def _mock_services(router, vroom_up=True):
    for host in OSRM_HOSTS.values():
        router.get(host=host, path__regex=r"/nearest/.*").mock(
            return_value=httpx.Response(200, json={"code": "Ok"})
        )
    vroom_route = router.get(host=VROOM_HOST, path="/health")
    if vroom_up:
        vroom_route.mock(return_value=httpx.Response(200, text="OK"))
    else:
        vroom_route.mock(side_effect=httpx.ConnectError("refused"))


async def test_health_ok(client, mock_api):
    mock_phones_ok(mock_api)
    _mock_services(mock_api)
    await client.get("/api/phones", params={"username": "GhostScout"})

    r = await client.get("/api/health")

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["version"] == main.APP_VERSION
    assert body["upstream"]["consecutive_failures"] == 0
    assert body["upstream"]["serving_stale"] is False
    assert body["upstream"]["last_success_age_s"] == 0
    assert all(body["services"].values())


async def test_health_degraded_when_service_down(client, mock_api):
    _mock_services(mock_api, vroom_up=False)

    r = await client.get("/api/health")

    body = r.json()
    assert body["status"] == "degraded"
    assert body["services"]["vroom"] is False
    assert body["services"]["osrm_foot"] is True


async def test_health_degraded_when_upstream_failing(client, mock_api):
    _mock_services(mock_api)
    main._PHONES_CACHE = SAMPLE_PHONES
    main._PHONES_CACHE_AT = time.monotonic()
    main._PHONES_FETCHED_AT = time.monotonic()
    main._PHONES_FAILS = 3

    r = await client.get("/api/health")

    body = r.json()
    assert body["status"] == "degraded"
    assert body["upstream"]["consecutive_failures"] == 3
    assert body["upstream"]["serving_stale"] is True


# ── /api/version ─────────────────────────────────────────────────

RELEASE = {"tag_name": "v2.1.0", "html_url": "https://github.com/happyethan2/payphone-pathfinder/releases/tag/v2.1.0"}


async def test_version_and_latest_release_cached(client, mock_api, monkeypatch):
    monkeypatch.setattr(main, "APP_VERSION", "v2.1.0-3-gdb9a587")
    gh = mock_api.get(main.LATEST_RELEASE_URL).mock(return_value=httpx.Response(200, json=RELEASE))
    for _ in range(2):
        r = await client.get("/api/version")
        assert r.json() == {"version": "v2.1.0-3-gdb9a587", "latest": {"tag": "v2.1.0", "url": RELEASE["html_url"]}}
    assert gh.call_count == 1  # GitHub asked once, then cached


async def test_version_when_github_fails_or_lies(client, mock_api):
    gh = mock_api.get(main.LATEST_RELEASE_URL).mock(return_value=httpx.Response(500))
    r = await client.get("/api/version")
    assert r.status_code == 200 and r.json() == {"version": main.APP_VERSION, "latest": None}
    main._LATEST = None
    gh.mock(return_value=httpx.Response(200, json={**RELEASE, "html_url": "javascript:alert(1)"}))
    assert (await client.get("/api/version")).json()["latest"] is None


# ── Phone hints ───────────────────────────────────────────────────

HINT = {"kind": "indoor", "conf": "high", "place": "University", "warn": "May be closed weekends", "days": [0, 1, 2, 3, 4],
        "listed": None, "open": [8, 21], "n": 42, "where": "UniSA Playford Building, Level 3"}


async def test_phone_hints(client, tmp_path, monkeypatch):
    f = tmp_path / "hints.json"
    f.write_text(json.dumps({"generated_at": "x", "phones": {"12": HINT}}))
    monkeypatch.setattr(main, "HINTS_FILE", str(f))

    r = await client.get("/api/phone-hints")

    assert r.status_code == 200
    assert r.json() == {"phones": {"12": HINT}}
    f.write_text("{}")  # read once per process: a new file comes with a new deploy
    assert (await client.get("/api/phone-hints")).json()["phones"] == {"12": HINT}


async def test_phone_hints_missing_file(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "HINTS_FILE", str(tmp_path / "absent.json"))

    r = await client.get("/api/phone-hints")

    assert r.status_code == 200 and r.json() == {"phones": {}}


async def test_phone_hints_not_an_object(client, tmp_path, monkeypatch):
    f = tmp_path / "hints.json"
    f.write_text("[]")
    monkeypatch.setattr(main, "HINTS_FILE", str(f))

    r = await client.get("/api/phone-hints")

    assert r.status_code == 200 and r.json() == {"phones": {}}


def test_committed_hints_file_shape():
    with open(main.HINTS_FILE, encoding="utf-8") as f:
        phones = json.load(f)["phones"]
    assert phones, "backend/data/hints.json is empty"
    for pid, p in phones.items():
        assert pid.isdigit() and set(p) == set(HINT)
        assert p["kind"] in ("indoor", "never", None) and p["conf"] in (("high", "medium") if p["kind"] else (None,))
        assert p["kind"] or p["warn"], "a phone that isn't indoors is only listed for its warning"
        assert p["days"] is None or (p["days"] and all(d in range(7) for d in p["days"]))
        assert p["listed"] is None or (len(p["listed"]) == 7 and all(0 <= a < b <= 1440 for day in p["listed"] for a, b in day))
        assert p["open"] is None or (len(p["open"]) == 2 and all(0 <= h < 24 for h in p["open"]) and p["open"][0] != p["open"][1])
        assert isinstance(p["n"], int)
        assert p["where"] is None or 0 < len(p["where"]) <= 48


# ── /api/route with stops ───────────────────────────────────────────
# SAMPLE_PHONES sit on a diagonal line, 0.01° apart: 1, 2, 3, 4, (5), 6 from the start corner on

def _ncoords(request) -> int:
    return request.url.path.split("/")[-1].count(";") + 1


def mock_osrm_table_sized(router, profile: str, unreachable=None):
    """A table answer sized to the request. unreachable(n) -> [(i, j)] pairs to mark impossible."""
    def answer(request):
        n = _ncoords(request)
        m = _matrix(n)
        for i, j in (unreachable(n) if unreachable else []):
            m[i][j] = UNREACH
        return httpx.Response(200, json={"code": "Ok", "durations": m, "distances": m})
    return router.get(host=OSRM_HOSTS[profile], path__regex=r"/table/.*").mock(side_effect=answer)


def mock_vroom_echo(router):
    """Vroom that keeps the jobs in the order it was given them."""
    def answer(request):
        jobs = json.loads(request.content)["jobs"]
        steps = [{"type": "start"}] + [{"type": "job", "id": j["id"]} for j in jobs] + [{"type": "end"}]
        return httpx.Response(200, json={"code": 0, "routes": [{"steps": steps}]})
    return router.post(host=VROOM_HOST).mock(side_effect=answer)


VIA_46   = {"lat": -34.96, "lon": 138.64}    # between phones 4 and 6
VIA_AT_3 = {"lat": -34.94, "lon": 138.62}
VIA_AT_4 = {"lat": -34.95, "lon": 138.63}
VIA_AT_6 = {"lat": -34.97, "lon": 138.65}


def _route_calls(route):
    return sorted(_ncoords(c.request) for c in route.calls)


async def test_route_two_sections(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [6, 1, 4], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_46]})
    assert r.status_code == 200
    body = r.json()
    assert table.call_count == 2 and vroom.call_count == 2
    assert sorted(_ncoords(c.request) for c in table.calls) == [3, 4]  # [start,1,4,stop] and [stop,6,end]
    assert body["ordered_ids"] == [1, 4, 6]
    assert body["via_after"] == [2]
    # The stop rides inside the 4 -> 6 leg: one 3-point OSRM call, no leg ends at it
    assert [l["to_id"] for l in body["legs"]] == [1, 4, 6, None]
    assert _route_calls(routes) == [2, 2, 2, 3]
    assert len(body["legs"][2]["steps"]) == 1  # steps flattened across the sub-legs


async def test_route_stop_after_snapped_start(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "car")
    mock_osrm_routes(mock_api, "car")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 4, 6], "profile": "car",
                                              "start": {"phone_id": 1}, "end": ROUTE_START_END["end"],
                                              "vias": [VIA_46]})
    assert r.status_code == 200
    assert r.json()["ordered_ids"] == [1, 4, 6]
    assert r.json()["via_after"] == [2]  # the snapped start counts as one


async def test_route_consecutive_stops_share_one_leg(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 6], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_AT_3, VIA_AT_4]})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 6] and body["via_after"] == [1, 1]
    assert [l["to_id"] for l in body["legs"]] == [1, 6, None]
    assert _route_calls(routes) == [2, 2, 4]          # 1 -> stop 1 -> stop 2 -> 6
    assert 2 in [_ncoords(c.request) for c in table.calls]  # the empty section is still checked


async def test_route_disconnected_empty_section(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "foot", unreachable=lambda n: [(0, 1)] if n == 2 else [])
    mock_osrm_routes(mock_api, "foot")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 6], "profile": "foot",
                                              **ROUTE_START_END, "vias": [VIA_AT_3, VIA_AT_4]})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("Stop 1 and Stop 2 are not connected by foot routing")


async def test_route_open_ends_on_last_stop(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 4], "profile": "car", **OPEN_START,
                                              "vias": [VIA_AT_6]})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 4] and body["via_after"] == [2]
    assert [(l["from_id"], l["to_id"]) for l in body["legs"]] == [(None, 1), (1, 4), (4, None)]
    assert table.call_count == 1  # the empty open section after the stop needs no table
    assert _route_calls(routes) == [2, 2, 2]


async def test_route_open_with_phones_after_last_stop(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    vroom = mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [6, 1], "profile": "car", **OPEN_START,
                                              "vias": [VIA_AT_3]})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 6] and body["via_after"] == [1]
    assert [l["to_id"] for l in body["legs"]] == [1, 6]
    assert _route_calls(routes) == [2, 3]
    vehicles = [json.loads(c.request.content)["vehicles"][0] for c in vroom.calls]
    assert sorted("end_index" in v for v in vehicles) == [False, True]


async def test_route_section_cap(client, mock_api, monkeypatch):
    monkeypatch.setattr(main, "MAX_TABLE_COORDS", 4)
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "car")
    r = await client.post("/api/route", json={"phone_ids": [1, 2, 3], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_AT_6]})
    assert r.status_code == 400
    assert r.json()["detail"] == ("Too many phones between Start and Stop 1 (3). The maximum is 2 per "
                                  "section — add a stop between them or deselect some.")
    assert not table.called  # checked before any OSRM call


async def test_route_total_cap_with_stops(client, mock_api, monkeypatch):
    monkeypatch.setattr(main, "MAX_ROUTE_PHONES", 2)
    mock_phones_ok(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 2, 3], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_AT_6]})
    assert r.status_code == 400
    assert "maximum is 2 per route with stops" in r.json()["detail"]


async def test_route_stop_validation(client, mock_api):
    mock_phones_ok(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1], "profile": "car", **ROUTE_START_END,
                                              "vias": [VIA_46] * 9})
    assert r.status_code == 400 and r.json()["detail"] == "At most 8 stops per route"
    r = await client.post("/api/route", json={"phone_ids": [1], "profile": "car", **ROUTE_START_END,
                                              "vias": [{"lon": 138.6}]})
    assert r.status_code == 422


async def test_route_unreachable_phone_in_second_section(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "car", unreachable=lambda n: [(0, 1)] if n == 3 else [])
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 4, 6], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_46]})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("1 selected phone can't be reached by car: #6.")


async def test_route_osrm_noroute_is_400(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "car")
    mock_vroom_echo(mock_api)
    mock_api.get(host=OSRM_HOSTS["car"], path__regex=r"/route/.*").mock(
        return_value=httpx.Response(400, json={"code": "NoRoute", "message": "Impossible route between points"}))
    r = await client.post("/api/route", json={"phone_ids": [1, 4, 6], "profile": "car",
                                              **ROUTE_START_END, "vias": [VIA_46]})
    assert r.status_code == 400
    assert "No car route" in r.json()["detail"]


async def test_route_without_stops_has_no_via_after(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table(mock_api, "car", _matrix(4))
    mock_osrm_routes(mock_api, "car")
    mock_vroom(mock_api, job_order=[4, 1])
    r = await client.post("/api/route", json={"phone_ids": [1, 4], "profile": "car", **ROUTE_START_END, "vias": []})
    assert r.status_code == 200
    assert set(r.json()) == {"ordered_ids", "total_distance_m", "total_duration_s", "path", "legs"}


# ── /api/path ───────────────────────────────────────────────────────

def mock_osrm_path(router, profile="car", coords=None):
    coords = coords or [[138.6000001, -34.9200004], [138.605, -34.925], [138.61, -34.93], [138.62, -34.91]]
    return router.get(host=OSRM_HOSTS[profile], path__regex=r"/route/.*").mock(
        return_value=httpx.Response(200, json={"code": "Ok", "routes": [
            {"geometry": {"type": "LineString", "coordinates": coords}, "distance": 3456.7, "duration": 321.0}]}))


async def test_path_shape_and_simplified(client, mock_api):
    route = mock_osrm_path(mock_api)
    r = await client.get("/api/path", params={"profile": "car", "points": "-34.92,138.6;-34.93,138.61;-34.91,138.62"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "max-age=3600"
    assert r.json() == {"distance_m": 3456.7, "duration_s": 321.0, "geometry": {"type": "LineString",
                        "coordinates": [[138.6, -34.92], [138.61, -34.93], [138.62, -34.91]]}}  # middle collinear point gone
    assert route.call_count == 1
    req = route.calls.last.request
    assert _ncoords(req) == 3 and req.url.params["steps"] == "false"


async def test_path_cached(client, mock_api):
    route = mock_osrm_path(mock_api)
    for _ in range(2):
        r = await client.get("/api/path", params={"profile": "car", "points": "-34.92,138.6;-34.93,138.61"})
        assert r.status_code == 200
    assert route.call_count == 1


async def test_path_bad_requests(client, mock_api):
    route = mock_osrm_path(mock_api)
    for params in ({"profile": "car", "points": "-34.92,138.6"},
                   {"profile": "car", "points": ";".join(["-34.92,138.6"] * 11)},
                   {"profile": "car", "points": "-34.92,abc;-34.93,138.61"},
                   {"profile": "car", "points": "-34.92;-34.93,138.61"},
                   {"profile": "car", "points": "nan,138.6;-34.93,138.61"},
                   {"profile": "car", "points": "-134.92,138.6;-34.93,138.61"},
                   {"profile": "jetpack", "points": "-34.92,138.6;-34.93,138.61"}):
        assert (await client.get("/api/path", params=params)).status_code == 400, params
    assert not route.called
    route.mock(return_value=httpx.Response(400, json={"code": "NoSegment", "message": "Could not find a matching segment"}))
    r = await client.get("/api/path", params={"profile": "car", "points": "-34.92,138.6;-34.93,138.61"})
    assert r.status_code == 400 and "No car route" in r.json()["detail"]


# ── /api/phone-photos ───────────────────────────────────────────────

W = main.WIKI_BASE


def _photo(t, name, medium=None):
    return {"type": t, "label": f"{t} view", "thumb": f"{W}t/{name}", "medium": medium or f"{W}m/{name}",
            "full": f"{W}f/{name}", "uploader": "someone"}


PHONE_7 = {"id": 7, "captured_by": 7, "cabinet_id": "AB-12_3", "photos": [
    _photo("other", "o.jpg"), _photo("Front", "f.jpg"), _photo("mystery", "x.jpg"),
    _photo("street", "s.jpg"), _photo("side", "sd.jpg"),
    _photo("board", "js.jpg", medium="javascript:alert(1)"),
    _photo("case", "h.jpg", medium="http://wiki.payphonetag.com/m/h.jpg"),
    _photo("livery", "e.jpg", medium="https://evil.example/m/e.jpg"),
]}


def _mock_phone(router, pid, payload=None, status=200):
    return router.get(f"{main.PAYPHONE_API_BASE}/payphone/{pid}").mock(
        return_value=httpx.Response(status, json=payload if payload is not None else {}))


async def test_phone_photos_sorted_and_filtered(client, mock_api):
    up = _mock_phone(mock_api, 7, PHONE_7)
    r = await client.get("/api/phone-photos/7")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == 7 and body["wiki_url"] == f"{W}wiki/Payphone:AB-12_3"
    assert [p["type"] for p in body["photos"]] == ["street", "front", "side", "other", "mystery"]
    assert body["photos"][1] == {"type": "front", "label": "Front view", "medium": f"{W}m/f.jpg", "full": f"{W}f/f.jpg"}
    await client.get("/api/phone-photos/7")
    assert up.call_count == 1  # cached


async def test_phone_photos_wiki_url_validation(client, mock_api):
    for pid, cab, want in ((11, 123, f"{W}wiki/Payphone:123"), (12, "../etc", None), (13, None, None),
                           (14, "x" * 41, None), (15, "a b", None)):
        _mock_phone(mock_api, pid, {"cabinet_id": cab, "photos": []})
        assert (await client.get(f"/api/phone-photos/{pid}")).json()["wiki_url"] == want, cab


async def test_phone_photos_upstream_404(client, mock_api):
    _mock_phone(mock_api, 7, status=404)
    assert (await client.get("/api/phone-photos/7")).status_code == 404


async def test_phone_photos_stale_or_502(client, mock_api):
    up = _mock_phone(mock_api, 7, PHONE_7)
    await client.get("/api/phone-photos/7")
    detail, _ = main._PHONE_CACHE[7]
    main._PHONE_CACHE[7] = (detail, time.monotonic() - main._PHOTOS_MAX_AGE - 1)
    up.mock(return_value=httpx.Response(500))
    r = await client.get("/api/phone-photos/7")
    assert r.status_code == 200 and len(r.json()["photos"]) == 5  # stale beats nothing
    main._PHONE_CACHE.clear()
    assert (await client.get("/api/phone-photos/7")).status_code == 502


async def test_phone_photos_global_limit(client, mock_api):
    up = _mock_phone(mock_api, 7, PHONE_7)
    main._PHOTO_FETCHES.extend([time.monotonic()] * main._PHOTO_FETCH_LIMIT)
    r = await client.get("/api/phone-photos/7")
    assert r.status_code == 429 and not up.called


# ── Stops: review follow-ups ────────────────────────────────────────

async def test_route_open_ends_on_two_trailing_stops(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1], "profile": "car", **OPEN_START,
                                              "vias": [VIA_AT_4, VIA_AT_6]})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1] and body["via_after"] == [1, 1]
    # 1 -> stop 1 -> stop 2 is one leg that ends at the last stop
    assert [(l["from_id"], l["to_id"]) for l in body["legs"]] == [(None, 1), (1, None)]
    assert _route_calls(routes) == [2, 3]
    assert sorted(_ncoords(c.request) for c in table.calls) == [2, 3]  # the empty open section needs none


async def test_route_snapped_end_with_stop_on_the_end_leg(client, mock_api):
    mock_phones_ok(mock_api)
    mock_osrm_table_sized(mock_api, "car")
    routes = mock_osrm_routes(mock_api, "car")
    mock_vroom_echo(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [1, 4, 6], "profile": "car",
                                              "start": ROUTE_START_END["start"], "end": {"phone_id": 6},
                                              "vias": [VIA_46]})
    assert r.status_code == 200
    body = r.json()
    assert body["ordered_ids"] == [1, 4, 6] and body["via_after"] == [2]
    assert [(l["from_id"], l["to_id"]) for l in body["legs"]] == [(None, 1), (1, 4), (4, 6)]
    assert _route_calls(routes) == [2, 2, 3]  # 4 -> stop -> end (phone 6)


async def test_route_open_last_section_cap(client, mock_api, monkeypatch):
    monkeypatch.setattr(main, "MAX_TABLE_COORDS", 4)
    mock_phones_ok(mock_api)
    r = await client.post("/api/route", json={"phone_ids": [3, 4, 6], "profile": "car", **OPEN_START,
                                              "vias": [{"lat": -34.93, "lon": 138.61}]})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("Too many phones after Stop 1 (3). The maximum is 2 per section")


async def test_route_rejects_bad_coordinates(client, mock_api):
    mock_phones_ok(mock_api)
    for bad in ({"lat": float("inf"), "lon": 138.6}, {"lat": float("nan"), "lon": 138.6},
                {"lat": 200.0, "lon": 138.6}, {"lat": -34.9, "lon": -181.0}):
        for body in ({"phone_ids": [1], "profile": "car", **ROUTE_START_END, "vias": [bad]},
                     {"phone_ids": [1], "profile": "car", "start": bad}):
            # json.dumps writes Infinity/NaN as a browser could send them; httpx's json= refuses to
            r = await client.post("/api/route", content=json.dumps(body), headers={"Content-Type": "application/json"})
            assert r.status_code == 422, body


async def test_route_stops_too_far_apart(client, mock_api):
    mock_phones_ok(mock_api)
    table = mock_osrm_table_sized(mock_api, "foot")
    far = {"lat": -31.95, "lon": 141.45}  # Broken Hill: 500 km from Adelaide in a straight line
    r = await client.post("/api/route", json={"phone_ids": [1], "profile": "foot", **ROUTE_START_END, "vias": [far]})
    assert r.status_code == 400 and "too far apart" in r.json()["detail"]
    assert not table.called


async def test_path_length_cap(client, mock_api):
    route = mock_osrm_path(mock_api)
    zigzag = ";".join(["-31.95,115.86", "-16.92,145.77"] * 5)  # Perth <-> Cairns, 9 hops
    r = await client.get("/api/path", params={"profile": "car", "points": zigzag})
    assert r.status_code == 400 and r.json()["detail"].startswith("That path is too long to preview")
    r = await client.get("/api/path", params={"profile": "foot", "points": "-34.93,138.60;-33.14,148.18"})
    assert r.status_code == 400
    assert not route.called


async def test_phone_photos_limit_serves_stale(client, mock_api):
    up = _mock_phone(mock_api, 7, PHONE_7)
    await client.get("/api/phone-photos/7")
    detail, _ = main._PHONE_CACHE[7]
    main._PHONE_CACHE[7] = (detail, time.monotonic() - main._PHOTOS_MAX_AGE - 1)
    main._PHOTO_FETCHES.extend([time.monotonic()] * main._PHOTO_FETCH_LIMIT)
    r = await client.get("/api/phone-photos/7")
    assert r.status_code == 200 and len(r.json()["photos"]) == 5
    assert up.call_count == 1  # the limit held: no second upstream call


async def test_capture_check_ignores_odd_photo_data(client, mock_api):
    mock_phones_ok(mock_api)
    for pid, photos in ((1, 5), (4, {"a": 1}), (6, ["x", None, {"type": "front"}])):
        _mock_phone(mock_api, pid, {"captured_by": 7, "photos": photos})
    r = await client.get("/api/capture-check", params={"username": "GhostScout", "ids": "1,4,6"})
    assert r.json() == {"mine": [1, 4, 6]}


# ── /api/report ─────────────────────────────────────────────────────

COLLECTOR = "https://collector.test/api/report"
REPORT = {"phone_id": 4, "verdict": "indoor", "agent": "GhostScout"}


def _relay(monkeypatch, mock_api):
    # Both set every time: load_dotenv reads the repo .env
    monkeypatch.setattr(main, "REPORTS_FILE", "")
    monkeypatch.setattr(main, "REPORTS_URL", COLLECTOR)
    mock_phones_ok(mock_api)
    return mock_api.post(COLLECTOR).mock(return_value=httpx.Response(200, json={"ok": True}))


def _collector(monkeypatch, tmp_path, mock_api):
    path = tmp_path / "r.jsonl"
    route = _relay(monkeypatch, mock_api)
    monkeypatch.setattr(main, "REPORTS_FILE", str(path))
    return path, route


def _lines(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def test_report_rejects_bad_input(client, mock_api, monkeypatch):
    fwd = _relay(monkeypatch, mock_api)
    bad = [{**REPORT, "verdict": "maybe"}, {**REPORT, "agent": ""}, {**REPORT, "agent": "x" * 41},
           {**REPORT, "phone_id": "abc"}, {**REPORT, "phone_id": 0},
           {"phone_id": 4, "verdict": "indoor"}, {**REPORT, "via": "Evil Host"}, {**REPORT, "note": "x" * 141}]
    for body in bad:
        r = await client.post("/api/report", json=body)
        assert r.status_code == 422, body
    r = await client.post("/api/report", json={**REPORT, "phone_id": 999})
    assert r.status_code == 404 and "#999" in r.json()["detail"]
    r = await client.post("/api/report", json={**REPORT, "agent": "Nobody"})
    assert r.status_code == 422 and "agent name" in r.json()["detail"]
    assert not fwd.called


async def test_report_relay_forwards(client, mock_api, monkeypatch):
    fwd = _relay(monkeypatch, mock_api)
    r = await client.post("/api/report", json={**REPORT, "agent": "ghostscout"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert json.loads(fwd.calls.last.request.content) == {
        "phone_id": 4, "verdict": "indoor", "agent": "GhostScout", "via": "test", "note": None}
    r = await client.post("/api/report", json={**REPORT, "verdict": "locked"},
                          headers={"host": "192.168.1.5:8000"})
    assert r.status_code == 200
    assert json.loads(fwd.calls.last.request.content)["via"] == "ip"


async def test_report_relay_loop_guard(client, mock_api, monkeypatch):
    fwd = _relay(monkeypatch, mock_api)
    r = await client.post("/api/report", json={**REPORT, "via": "pp.example.org"})
    assert r.status_code == 400
    assert not fwd.called


async def test_report_collector_stores(client, mock_api, monkeypatch, tmp_path):
    path, fwd = _collector(monkeypatch, tmp_path, mock_api)
    r = await client.post("/api/report", json=REPORT)
    assert r.status_code == 200
    (rec,) = _lines(path)
    assert set(rec) == {"ts", "phone", "verdict", "agent", "via", "note"} and rec["note"] is None
    assert rec["via"] == "test" and rec["phone"] == 4 and rec["agent"] == "GhostScout"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", rec["ts"])
    r = await client.post("/api/report", json={**REPORT, "verdict": "outdoor", "via": "pp.example.org"})
    assert r.status_code == 200
    assert [l["via"] for l in _lines(path)] == ["test", "pp.example.org"]
    assert not fwd.called  # a collector never forwards


async def test_report_dedupe(client, mock_api, monkeypatch, tmp_path):
    path, _ = _collector(monkeypatch, tmp_path, mock_api)
    for agent in ("GhostScout", "GHOSTSCOUT"):
        r = await client.post("/api/report", json={**REPORT, "agent": agent})
        assert r.status_code == 200 and r.json() == {"ok": True}
    assert len(_lines(path)) == 1
    await client.post("/api/report", json={**REPORT, "verdict": "outdoor"})
    assert len(_lines(path)) == 2
    await client.post("/api/report", json=REPORT)  # back to indoor: a correction, so it's stored
    assert [l["verdict"] for l in _lines(path)] == ["indoor", "outdoor", "indoor"]
    # Same verdict with a new note is stored (whitespace tidied); repeating that note isn't
    for _ in range(2):
        await client.post("/api/report", json={**REPORT, "note": "  open 24/7,\n hospital foyer "})
    assert [l["note"] for l in _lines(path)] == [None, None, None, "open 24/7, hospital foyer"]

    main._REPORTS_SEEN.clear()
    fwd = _relay(monkeypatch, mock_api)
    for _ in range(2):
        assert (await client.post("/api/report", json=REPORT)).status_code == 200
    assert fwd.call_count == 1


async def test_report_forward_failure_is_502(client, mock_api, monkeypatch):
    fwd = _relay(monkeypatch, mock_api)
    for effect in (httpx.Response(500), httpx.ConnectError("down")):
        fwd.mock(side_effect=[effect])
        r = await client.post("/api/report", json=REPORT)
        assert r.status_code == 502
        assert "Pathfinder" in r.json()["detail"] and "OSRM" not in r.json()["detail"]


async def test_report_failed_forward_not_deduped(client, mock_api, monkeypatch):
    fwd = _relay(monkeypatch, mock_api)
    fwd.mock(side_effect=[httpx.Response(500), httpx.Response(200)])
    assert (await client.post("/api/report", json=REPORT)).status_code == 502
    assert (await client.post("/api/report", json=REPORT)).status_code == 200
    assert fwd.call_count == 2
    assert (await client.post("/api/report", json=REPORT)).status_code == 200
    assert fwd.call_count == 2


async def test_report_global_cap(client, mock_api, monkeypatch, tmp_path):
    fwd = _relay(monkeypatch, mock_api)
    main._REPORT_TIMES.extend([time.monotonic()] * main._REPORT_LIMIT)
    assert (await client.post("/api/report", json=REPORT)).status_code == 429
    assert not fwd.called
    path, _ = _collector(monkeypatch, tmp_path, mock_api)
    assert (await client.post("/api/report", json=REPORT)).status_code == 429
    assert not path.exists()


async def test_report_store_full_or_unwritable(client, mock_api, monkeypatch, tmp_path):
    path, _ = _collector(monkeypatch, tmp_path, mock_api)
    monkeypatch.setattr(main, "_REPORTS_MAX_BYTES", 10)
    path.write_text("x" * 10)
    assert (await client.post("/api/report", json=REPORT)).status_code == 503
    assert path.read_text() == "x" * 10
    monkeypatch.setattr(main, "REPORTS_FILE", str(tmp_path / "missing" / "r.jsonl"))
    assert (await client.post("/api/report", json=REPORT)).status_code == 503


async def test_report_disabled(client, mock_api, monkeypatch, tmp_path):
    fwd = _relay(monkeypatch, mock_api)
    monkeypatch.setattr(main, "REPORTS_URL", "off")
    assert (await client.post("/api/report", json=REPORT)).status_code == 503
    assert not fwd.called
    assert '"reports": false' in (await client.get("/api/config.js")).text
    monkeypatch.setattr(main, "REPORTS_URL", COLLECTOR)
    assert '"reports": true' in (await client.get("/api/config.js")).text
    path = tmp_path / "r.jsonl"
    monkeypatch.setattr(main, "REPORTS_URL", "off")
    monkeypatch.setattr(main, "REPORTS_FILE", str(path))
    assert '"reports": true' in (await client.get("/api/config.js")).text
    assert (await client.post("/api/report", json=REPORT)).status_code == 200
    assert len(_lines(path)) == 1


async def test_report_odd_name_and_url(client, mock_api, monkeypatch, tmp_path):
    _relay(monkeypatch, mock_api)
    monkeypatch.setattr(main, "REPORTS_URL", "http://collector.test:abc/api/report")  # InvalidURL
    r = await client.post("/api/report", json={**REPORT, "verdict": "locked"})
    assert r.status_code == 502 and "Pathfinder" in r.json()["detail"]

    # A game name with line separators still lands as one ASCII line
    odd = "Odd Na\u0085me"
    main.reset_caches()
    path, _ = _collector(monkeypatch, tmp_path, mock_api)
    mock_api.get(main.PHONES_URL).mock(return_value=httpx.Response(
        200, content=json.dumps({**SAMPLE_PHONES, "players": {"7": {"name": odd}}})))
    r = await client.post("/api/report", content=json.dumps({**REPORT, "agent": odd.lower()}),
                          headers={"Content-Type": "application/json"})
    assert r.status_code == 200
    raw = path.read_bytes()
    assert raw.isascii() and raw.count(b"\n") == 1
    assert _lines(path)[0]["agent"] == odd
