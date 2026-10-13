#!/usr/bin/env python3
"""Loopback-only simulator fixture; never connects to a home or production API."""
import argparse
import asyncio
import copy
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from uuid import UUID, uuid4

from aiohttp import web

CONNECTION = "abcdefab-cdef-4abc-8def-abcdefabcdef"
VALID_TOKEN = "fixture-valid-token"
APP_PASSWORD = "fixture-app-password"
CSRF_TOKEN = "fixture-csrf-token"
DEFAULTS = {"ha_mode": "ok", "backend_mode": "ok", "commands": [],
            "inventory_delay_seconds": 0, "state_read_mode": "ok", "service_mode": "ok"}
STATE = {"config": dict(DEFAULTS), "requests": [], "synced": None, "enabled": False,
         "sessions": {}, "controllers": {}, "mobile_sessions": {}, "connection_owner": None,
         "mobile_registrations": 0, "controller_auth_rejections": 0,
         "subscribers": set(), "ha_states": {}, "state_batches": {}}
AREAS = [{"area_id": "living", "name": "Living room"}, {"area_id": "hall", "name": "Hall"}]
DEVICES = [
    {"id": "device-bridge", "name": "Living room bridge", "area_id": "living", "manufacturer": "Fixture", "model": "Bridge"},
    {"id": "device-empty", "name": "Empty device", "area_id": None, "manufacturer": "Fixture", "model": "No entities"},
]
REGISTRY = [
    {"entity_id": "light.desk", "name": "Desk lamp", "device_id": "device-bridge", "disabled_by": None},
    {"entity_id": "sensor.disabled", "name": "Disabled sensor", "device_id": "device-bridge", "disabled_by": "user"},
]
STATES = [
    {"entity_id": "light.desk", "state": "off", "attributes": {"friendly_name": "Desk lamp", "brightness": 42, "supported_features": 1}},
    {"entity_id": "climate.unregistered", "state": "cool", "attributes": {"friendly_name": "Hall thermostat", "current_temperature": 23}},
]
SERVICES = {"light": {"turn_on": {"target": {}, "fields": {}}, "turn_off": {"target": {}, "fields": {}}}}


def record(kind, request, payload=None, **extra):
    # Record fixture data only; do not retain Authorization headers or tokens.
    row = {"kind": kind, "method": request.method, "path": request.path,
           "at": datetime.now(timezone.utc).isoformat(), **extra}
    if payload is not None:
        row["payload"] = payload
    STATE["requests"].append(row)


async def body(request):
    try:
        value = await request.json()
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


async def reset(request):
    STATE.update(config=dict(DEFAULTS), requests=[], synced=None, enabled=False,
                 sessions={}, controllers={}, mobile_sessions={}, connection_owner=None,
                 mobile_registrations=0, controller_auth_rejections=0,
                 ha_states={row["entity_id"]: copy.deepcopy(row) for row in STATES}, state_batches={})
    STATE["config"].update(await body(request))
    return web.json_response({"status": "reset", "config": STATE["config"]})


async def configure(request):
    value = await body(request)
    for key in DEFAULTS:
        if key in value:
            STATE["config"][key] = value[key]
    for state in value.get("emit_states", []):
        if isinstance(state, dict) and isinstance(state.get("entity_id"), str):
            await publish_state(state)
    if value.get("close_event_sockets"):
        for socket in list(STATE["subscribers"]):
            await socket.close()
    return web.json_response({"config": STATE["config"]})


async def status(request):
    snapshot = STATE["synced"] or {}
    return web.json_response({"config": STATE["config"], "enabled": STATE["enabled"],
                              "devices": len(snapshot.get("devices", [])),
                              "entities": len(snapshot.get("entities", [])),
                              "request_count": len(STATE["requests"]),
                              "mobile_registrations": STATE["mobile_registrations"],
                              "controller_auth_rejections": STATE["controller_auth_rejections"]})


async def requests(request):
    return web.json_response({"requests": STATE["requests"]})


def session_account(request):
    return STATE["sessions"].get(request.cookies.get("sessionid", ""))


def csrf_valid(request):
    return (request.cookies.get("csrftoken") == CSRF_TOKEN and
            request.headers.get("X-CSRFToken") == CSRF_TOKEN and
            request.headers.get("Origin") == f"{request.scheme}://{request.host}")


def csrf_response(response):
    response.set_cookie("csrftoken", CSRF_TOKEN, path="/", samesite="Lax")
    return response


async def login(request):
    if request.method == "GET":
        record("auth", request)
        return csrf_response(web.Response(text="Fixture sign-in", content_type="text/html"))
    payload = await request.post()
    email = payload.get("username", "")
    accepted = bool(email.endswith("@charm.invalid") and
                    payload.get("password") == APP_PASSWORD and csrf_valid(request))
    # Deliberately omit passwords, cookies and controller secrets from logs.
    record("auth", request, {"email": email}, accepted=accepted)
    if not accepted:
        return web.Response(text="Fixture sign-in rejected", status=403)
    session = "fixture-session-" + uuid4().hex
    STATE["sessions"][session] = email
    response = web.Response(status=302, headers={"Location": "/design-preview/charm/"})
    response.set_cookie("sessionid", session, path="/", httponly=True, samesite="Lax",
                        max_age=3600, expires=format_datetime(
                            datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True))
    return response


async def workspace(request):
    accepted = session_account(request) is not None
    record("auth", request, accepted=accepted)
    if not accepted:
        return web.json_response({"error": "Fixture account session required."}, status=401)
    return csrf_response(web.Response(text="Fixture workspace", content_type="text/html"))


async def usage(request):
    accepted = session_account(request) is not None
    record("auth", request, accepted=accepted)
    if not accepted:
        return web.json_response({"error": "Fixture account session required."}, status=401)
    return web.json_response({"allowance": {"allowed": True, "remaining_seconds": 3600}})


async def debug(request):
    email = session_account(request)
    if not email or request.method == "POST" and not csrf_valid(request):
        return web.json_response({"error": "Fixture account session required."}, status=403)
    owned = STATE.setdefault("debug", {}).setdefault(email, {"enabled": False, "events": []})
    endpoint = request.match_info["endpoint"]
    if request.method == "POST":
        payload = await body(request)
        if endpoint == "settings/":
            owned["enabled"] = payload.get("enabled") is True
            record("debug", request, {"enabled": owned["enabled"]})
            owned["events"].insert(0, {"component": "diagnostics", "stage": "enabled" if owned["enabled"] else "disabled",
                "created_at": datetime.now(timezone.utc).isoformat(), "code": "", "details": {"enabled": owned["enabled"]}})
        elif endpoint == "events/":
            mobile = STATE["mobile_sessions"].get(request.cookies.get("sessionid", ""))
            installation = payload.get("installation_id")
            expected = STATE["controllers"].get((email, installation))
            if mobile != (email, installation) or request.headers.get("X-Charm-Matter-Token") != expected:
                return web.json_response({"error": "Mobile controller authentication required."}, status=403)
            events = payload.get("events", []) if owned["enabled"] else []
            for event in events:
                owned["events"].insert(0, {**event, "created_at": datetime.now(timezone.utc).isoformat()})
            return web.json_response({"accepted": len(events), "enabled": owned["enabled"]})
    return web.json_response({"enabled": owned["enabled"], "expires_at": "2038-01-01T00:00:00Z",
        "events": owned["events"][:100], "retention_days": 7, "max_events": 5000, "event_count": len(owned["events"])})


async def register_mobile(request):
    payload = await body(request)
    email = session_account(request)
    installation = payload.get("matter_installation_id", "")
    controller = payload.get("matter_controller_token", "")
    try:
        UUID(installation)
        valid_installation = True
    except (ValueError, TypeError, AttributeError):
        valid_installation = False
    accepted = bool(email and csrf_valid(request) and valid_installation and
                    isinstance(controller, str) and
                    re.fullmatch(r"[A-Za-z0-9_-]{40,128}", controller))
    existing = STATE["controllers"].get((email, installation)) if accepted else None
    conflict = bool(existing and existing != controller)
    record("auth", request, {"matter_installation_id": installation,
                              "controller_token_present": bool(controller)},
           accepted=accepted and not conflict, conflict=conflict)
    if not accepted:
        return web.json_response({"error": "Fixture mobile registration rejected."}, status=403)
    if conflict:
        return web.json_response({"error": "Fixture existing controller secret does not match."}, status=409)
    STATE["controllers"][(email, installation)] = controller
    STATE["mobile_sessions"][request.cookies["sessionid"]] = (email, installation)
    STATE["mobile_registrations"] += 1
    return web.json_response({"refresh_token": "fixture-refresh-" + uuid4().hex,
                              "expires_at": "2038-01-01T00:00:00Z"}, status=201)


async def backend(request):
    payload = await body(request)
    endpoint = request.match_info["endpoint"]
    email = session_account(request)
    owner = STATE["connection_owner"]
    installation = payload.get("installation_id") if endpoint == "setup/" else (
        owner["installation"] if owner else None)
    expected = STATE["controllers"].get((email, installation))
    mobile = STATE["mobile_sessions"].get(request.cookies.get("sessionid", ""))
    accepted = bool(email and csrf_valid(request) and expected and
                    mobile == (email, installation) and
                    request.headers.get("X-Charm-Matter-Token") == expected and
                    (endpoint == "setup/" or (owner and owner["email"] == email)))
    record("backend", request, payload, session_authenticated=bool(email),
           controller_authenticated=accepted)
    if not accepted:
        STATE["controller_auth_rejections"] += 1
        return web.json_response({"error": "Mobile controller authentication required."}, status=403)
    mode = STATE["config"]["backend_mode"]
    if endpoint == "setup/":
        if mode == "setup_failure":
            return web.json_response({"error": "fixture setup failure: registration unavailable. Please retry."}, status=503)
        STATE["enabled"] = True
        STATE["connection_owner"] = {"email": email, "installation": installation}
        return web.json_response({"connection_id": CONNECTION, "name": "Fixture Home"})
    if not STATE["enabled"]:
        return web.json_response({"error": "Fixture connection is disconnected."}, status=404)
    if endpoint == CONNECTION + "/sync/":
        if mode == "sync_failure":
            return web.json_response({"error": "fixture sync failure: inventory unavailable. Reconnect to retry."}, status=503)
        STATE["synced"] = payload
        return web.json_response({"status": "synced", "devices": len(payload.get("devices", [])),
                                  "entities": len(payload.get("entities", [])), "memory_saved": False})
    if endpoint == CONNECTION + "/settings/":
        if payload.get("action") == "disconnect":
            if mode == "disconnect_failure":
                return web.json_response({"error": "Fixture bridge revocation failed. Saved server was kept."}, status=503)
            STATE["enabled"] = False
            return web.json_response({"status": "disconnected"})
        if payload.get("action") == "rotate_bridge_token":
            return web.json_response({"bridge_token": "fixture-bridge-key-only-for-ui-tests"})
    if endpoint == CONNECTION + "/poll/":
        commands = STATE["config"].get("commands", [])
        STATE["config"]["commands"] = []
        return web.json_response({"commands": commands})
    if endpoint == CONNECTION + "/states/":
        batch_id = payload.get("batch_id")
        if not batch_id or len(payload.get("states", [])) > 100:
            return web.json_response({"error": "Invalid fixture state batch."}, status=400)
        prior = STATE["state_batches"].get(batch_id)
        content = {key: val for key, val in payload.items() if key != "batch_age_seconds"}
        if prior is not None and prior != content:
            return web.json_response({"error": "Fixture batch identity changed."}, status=400)
        STATE["state_batches"][batch_id] = content
        return web.json_response({"status": "synced", "states": len(payload.get("states", [])), "duplicate": prior is not None})
    if "/commands/" in endpoint:
        observation = payload.get("observation", {})
        observed = (payload.get("status") == "accepted" and observation.get("after_service") is True and
                    observation.get("entity_id") == "light.desk" and observation.get("state") == "on")
        return web.json_response({"status": "observed" if observed else payload.get("status", "uncertain"),
                                  "physical_completion_verified": False})
    return web.json_response({"error": "Unknown fixture endpoint."}, status=404)


async def websocket(request):
    record("ha", request)
    if STATE["config"]["ha_mode"] == "offline":
        return web.json_response({"error": "Fixture Home Assistant is offline."}, status=503)
    socket = web.WebSocketResponse()
    await socket.prepare(request)
    await socket.send_json({"type": "auth_required", "ha_version": "2026.10.0"})
    auth = await socket.receive_json()
    accepted = auth.get("access_token") == VALID_TOKEN and STATE["config"]["ha_mode"] != "bad_token"
    record("ha", request, {"type": "auth", "accepted": accepted})
    if not accepted:
        await socket.send_json({"type": "auth_invalid", "message": "Invalid access token"})
        await socket.close()
        return socket
    await socket.send_json({"type": "auth_ok", "ha_version": "2026.10.0"})
    commands = {"config/area_registry/list": AREAS, "config/device_registry/list": DEVICES,
                "config/entity_registry/list": REGISTRY, "get_services": SERVICES}
    async for message in socket:
        if message.type != web.WSMsgType.TEXT:
            continue
        value = message.json()
        record("ha", request, value)
        name = value.get("type")
        if name == "subscribe_events" and value.get("event_type") == "state_changed":
            STATE["subscribers"].add(socket)
            await socket.send_json({"id": value["id"], "type": "result", "success": True, "result": None})
        elif name == "get_states":
            await socket.send_json({"id": value["id"], "type": "result", "success": True,
                                    "result": list(STATE["ha_states"].values()) or STATES})
        elif name in commands:
            if name == "config/area_registry/list":
                await asyncio.sleep(float(STATE["config"]["inventory_delay_seconds"]))
            await socket.send_json({"id": value["id"], "type": "result", "success": True, "result": commands[name]})
        else:
            await socket.send_json({"id": value.get("id"), "type": "result", "success": False,
                                    "error": {"code": "unknown_command", "message": "Unknown fixture command"}})
    STATE["subscribers"].discard(socket)
    return socket


async def publish_state(value):
    state = copy.deepcopy(value)
    entity = state["entity_id"]
    old = STATE["ha_states"].get(entity)
    STATE["ha_states"][entity] = state
    for socket in list(STATE["subscribers"]):
        if socket.closed:
            STATE["subscribers"].discard(socket)
            continue
        await socket.send_json({"id": 1, "type": "event", "event": {"event_type": "state_changed",
                               "data": {"entity_id": entity, "old_state": old, "new_state": state}}})


async def read_state(request):
    record("ha", request)
    if request.headers.get("Authorization") != "Bearer " + VALID_TOKEN:
        return web.json_response({"error": "Invalid token"}, status=401)
    mode = STATE["config"]["state_read_mode"]
    if mode == "failure":
        return web.json_response({"error": "Fixture feedback unavailable."}, status=503)
    if mode == "wrong_target":
        return web.json_response({"entity_id": "light.other", "state": "on", "attributes": {}})
    state = STATE["ha_states"].get(request.match_info["entity"])
    if state is None:
        return web.json_response({"error": "Unknown fixture entity."}, status=404)
    return web.json_response(state)


async def service(request):
    payload = await body(request)
    record("ha", request, payload)
    if request.headers.get("Authorization") != "Bearer " + VALID_TOKEN:
        return web.json_response({"error": "Invalid token"}, status=401)
    mode = STATE["config"]["service_mode"]
    if mode == "rejected":
        return web.json_response({"error": "Fixture service rejected."}, status=400)
    if mode == "uncertain":
        return web.json_response({"error": "Fixture service outcome uncertain."}, status=503)
    entity = payload.get("entity_id")
    prior = STATE["ha_states"].get(entity)
    if prior and request.match_info["service"] in {"turn_on", "turn_off"}:
        state = copy.deepcopy(prior)
        state["state"] = "on" if request.match_info["service"] == "turn_on" else "off"
        state["attributes"].update({key: val for key, val in payload.items() if key != "entity_id"})
        await publish_state(state)
    return web.json_response([])


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend-port", type=int, default=19084)
    parser.add_argument("--ha-port", type=int, default=19085)
    args = parser.parse_args()
    backend_app = web.Application()
    backend_app.router.add_post("/__fixture/reset", reset)
    backend_app.router.add_post("/__fixture/configure", configure)
    backend_app.router.add_get("/__fixture/status", status)
    backend_app.router.add_get("/__fixture/requests", requests)
    backend_app.router.add_get("/account/login/", login)
    backend_app.router.add_post("/account/login/", login)
    backend_app.router.add_post("/account/mobile-session/", register_mobile)
    backend_app.router.add_get("/design-preview/charm/", workspace)
    backend_app.router.add_get("/design-preview/charm/voice/usage/", usage)
    backend_app.router.add_route("*", "/design-preview/charm/debug/{endpoint:.*}", debug)
    backend_app.router.add_post("/design-preview/charm/home-assistant/{endpoint:.*}", backend)
    home_app = web.Application()
    home_app.router.add_get("/api/websocket", websocket)
    home_app.router.add_post("/api/services/{domain}/{service}", service)
    home_app.router.add_get("/api/states/{entity}", read_state)
    runners = []
    for app, port in ((backend_app, args.backend_port), (home_app, args.ha_port)):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        runners.append(runner)
    print(f"Backend fixture http://127.0.0.1:{args.backend_port}; HA fixture http://127.0.0.1:{args.ha_port}", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        for runner in runners:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
