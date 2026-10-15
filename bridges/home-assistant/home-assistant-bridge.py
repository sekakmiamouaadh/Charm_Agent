#!/usr/bin/env python3
"""Outbound-only Home Assistant bridge. Secrets come from a private JSON file.

Requires Python 3.11+ and websockets==17.1. No web listener, inbound port, or HA
cloud exposure. Never retry a service call after an uncertain result.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import stat
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

ATTRIBUTES = {"supported_features", "device_class", "unit_of_measurement", "brightness",
              "color_mode", "supported_color_modes", "rgb_color", "color_temp_kelvin",
              "min_color_temp_kelvin", "max_color_temp_kelvin", "temperature", "current_temperature",
              "target_temp_high", "target_temp_low", "min_temp", "max_temp", "hvac_modes", "hvac_action",
              "fan_modes", "preset_modes", "percentage", "current_position", "volume_level",
              "is_volume_muted", "source_list", "options", "min", "max", "step", "battery_level",
              "fan_mode", "preset_mode", "source", "option"}


class BridgeError(Exception):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def origin(value, *, cloud=False):
    parts = urlsplit(value)
    if (parts.scheme not in ({"https"} if cloud else {"http", "https"}) or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise BridgeError("Invalid origin. Cloud must use HTTPS; URLs must not contain credentials or paths.")
    return value.rstrip("/")


def load_config(path):
    file = Path(path)
    if os.name == "posix" and stat.S_IMODE(file.stat().st_mode) & 0o077:
        raise BridgeError("Bridge configuration must be private: chmod 600 the file.")
    data = json.loads(file.read_text())
    data["charm_url"] = origin(data["charm_url"], cloud=True)
    data["home_assistant_url"] = origin(data["home_assistant_url"])
    data["connection_id"] = str(UUID(data["connection_id"]))
    for key in ("bridge_token", "home_assistant_token"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise BridgeError("Both access tokens are required in the private configuration.")
    return data


def request_json(url, token, data=None, *, timeout=15):
    request = Request(url, data=json.dumps(data, allow_nan=False).encode() if data is not None else None,
                      method="POST" if data is not None else "GET",
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
        raw = response.read(2000001)
        if len(raw) > 2000000:
            raise BridgeError("Response is too large.")
        return json.loads(raw)


def make_snapshot(areas, devices, registry, states, services, age=0):
    area_names = {row["area_id"]: row["name"] for row in areas}
    device_rows = [{"id": row["id"], "name": row.get("name_by_user") or row.get("name") or row["id"],
                    "area": area_names.get(row.get("area_id"), ""),
                    "manufacturer": row.get("manufacturer") or "", "model": row.get("model") or ""} for row in devices]
    device_areas = {row["id"]: row["area"] for row in device_rows}
    state_map = {row["entity_id"]: row for row in states}
    registry_map = {row["entity_id"]: row for row in registry}
    for eid in state_map:
        registry_map.setdefault(eid, {"entity_id": eid})
    entities = []
    for eid, entry in sorted(registry_map.items()):
        state = state_map.get(eid)
        attrs = state.get("attributes", {}) if state else {}
        entities.append({"entity_id": eid, "device_id": entry.get("device_id"),
            "name": entry.get("name") or attrs.get("friendly_name") or entry.get("original_name") or eid,
            "area": area_names.get(entry.get("area_id"), device_areas.get(entry.get("device_id"), "")),
            "disabled": entry.get("disabled_by") is not None,
            "state": state.get("state", "unknown") if state else "unknown",
            "attributes": {key: value for key, value in attrs.items() if key in ATTRIBUTES},
            "age_seconds": max(0, age) if state else None})
    return {"devices": device_rows, "entities": entities, "services": services}


class Bridge:
    def __init__(self, config):
        self.config = config
        self.base = config["charm_url"] + "/design-preview/charm/home-assistant/" + config["connection_id"] + "/"
        self.stop = threading.Event()
        self.inventory_ready = threading.Event()
        self.command_revision = 0
        self.revision_lock = threading.Lock()

    def cloud(self, path, data=None, *, timeout=15):
        return request_json(self.base + path, self.config["bridge_token"], data or {}, timeout=timeout)

    def report_receipt(self, endpoint, receipt):
        """Retry feedback, never the start grant or Home Assistant service."""
        deadline = time.monotonic() + 2
        for attempt in range(2):
            try:
                return self.cloud(endpoint, receipt, timeout=2)
            except HTTPError as exc:
                if 400 <= exc.code < 500:
                    raise
            except Exception:
                pass
            if attempt or self.stop.is_set() or time.monotonic() >= deadline:
                raise BridgeError("Command receipt could not be delivered; do not replay the service.")
            self.stop.wait(.1)

    def socket(self):
        from websockets.sync.client import reconnect

        class DirectConnection(reconnect):
            def process_redirect(self, exc):
                return exc
        base = self.config["home_assistant_url"]
        url = ("wss" if base.startswith("https:") else "ws") + base[base.index(":"):] + "/api/websocket"
        return DirectConnection(url, open_timeout=10, close_timeout=2, max_size=8000000,
                                max_queue=256, proxy=None)

    def authenticate(self, socket):
        if json.loads(socket.recv(timeout=10)).get("type") != "auth_required":
            raise BridgeError("Server is not Home Assistant.")
        socket.send(json.dumps({"type": "auth", "access_token": self.config["home_assistant_token"]}))
        if json.loads(socket.recv(timeout=10)).get("type") != "auth_ok":
            raise BridgeError("Home Assistant authentication failed.")

    def snapshot(self):
        commands = ["config/area_registry/list", "config/device_registry/list", "config/entity_registry/list",
                    "get_states", "get_services"]
        results = []
        fetched_at = time.monotonic()
        with self.socket() as socket:
            self.authenticate(socket)
            for index, command in enumerate(commands, 1):
                socket.send(json.dumps({"id": index, "type": command}))
                result = json.loads(socket.recv(timeout=10))
                if result.get("id") != index or result.get("success") is not True:
                    raise BridgeError("Complete Home Assistant registry access is required.")
                results.append(result["result"])
                if command == "get_states":
                    fetched_at = time.monotonic()
        return make_snapshot(*results, age=time.monotonic() - fetched_at)

    @staticmethod
    def observation(state, *, after_service=False):
        if (not isinstance(state, dict) or not isinstance(state.get("entity_id"), str)
                or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", state["entity_id"])
                or not isinstance(state.get("state"), str) or len(state["state"]) > 255
                or not isinstance(state.get("attributes", {}), dict)):
            raise BridgeError("Invalid Home Assistant state.")
        value = {"entity_id": state["entity_id"], "state": state["state"],
                 "attributes": {key: item for key, item in state.get("attributes", {}).items() if key in ATTRIBUTES},
                 "age_seconds": 0}
        if after_service:
            value["after_service"] = True
        return value

    def execute(self, command):
        command_id = str(UUID(command["id"]))
        entity, domain, service, data = (command[key] for key in ("entity_id", "domain", "service", "data"))
        if (not re.fullmatch(r"[a-z0-9_]+", domain) or not re.fullmatch(r"[a-z0-9_]+", service)
                or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", entity) or not entity.startswith(domain + ".")
                or not isinstance(data, dict)
                or set(data) & {"entity_id", "device_id", "area_id", "floor_id", "label_id", "target"}):
            raise BridgeError("Invalid queued command.")
        endpoint = "commands/" + command_id + "/"
        with self.revision_lock:
            self.command_revision += 1
        self.cloud(endpoint, {"status": "started"})
        if domain == "media_player" and service in {"turn_on", "turn_off", "volume_mute"}:
            try:
                state = request_json(self.config["home_assistant_url"] + "/api/states/" + entity,
                                     self.config["home_assistant_token"], timeout=2)
                if state.get("entity_id") != entity:
                    state = None
            except Exception:
                state = None
            if state is not None and self.preflight_satisfied(service, data, state):
                observation = self.observation(state)
                observation["before_service"] = True
                self.report_receipt(endpoint, {"status": "accepted", "observation": observation})
                return "accepted"
            if service != "turn_on" and (state is None or state.get("state") in {"unknown", "unavailable"}
                    or service == "volume_mute" and (state.get("state") == "off"
                        or type(state.get("attributes", {}).get("is_volume_muted")) is not bool)):
                self.report_receipt(endpoint, {"status": "failed", "failure_code": "preflight_unavailable"})
                return "failed"
        # Never retry the start grant or service. Sent IDs can be redelivered,
        # but their atomic start grant succeeds only once, even after restart.
        try:
            request_json(self.config["home_assistant_url"] + "/api/services/" + domain + "/" + service,
                         self.config["home_assistant_token"], {**data, "entity_id": entity})
            status = "accepted"
        except HTTPError as exc:
            status = "failed" if 400 <= exc.code < 500 else "uncertain"
        except Exception:
            status = "uncertain"
        receipt = {"status": status}
        if status == "accepted":
            # Persist API acceptance before a slow/missing target read. The
            # optional second receipt can only upgrade software-state evidence.
            self.report_receipt(endpoint, {"status": "accepted"})
            try:
                # A separate read failure never changes an acknowledged service
                # into a failure and never retries the state-changing request.
                state = request_json(self.config["home_assistant_url"] + "/api/states/" + entity,
                                     self.config["home_assistant_token"], timeout=2)
                if state.get("entity_id") == entity:
                    receipt["observation"] = self.observation(state, after_service=True)
            except Exception:
                pass
            if "observation" not in receipt:
                return status
        self.report_receipt(endpoint, receipt)
        return status

    @staticmethod
    def preflight_satisfied(service, data, state):
        if not data and service == "turn_off":
            return state.get("state") == "off"
        if not data and service == "turn_on":
            return state.get("state") in {"on", "idle", "playing", "paused", "buffering"}
        if service == "volume_mute" and set(data) == {"is_volume_muted"}:
            current = state.get("attributes", {}).get("is_volume_muted")
            return (state.get("state") not in {"off", "unknown", "unavailable"}
                    and type(current) is bool and type(data["is_volume_muted"]) is bool
                    and current == data["is_volume_muted"])
        return False

    def execute_pending(self, commands):
        for command in commands:
            if self.stop.is_set():
                break
            try:
                print("Command receipt: " + self.execute(command), flush=True)
            except Exception as exc:
                # A denied/lost start or receipt for one ID must not strand
                # the remaining unstarted IDs returned in the same poll.
                print(f"Command feedback unavailable ({type(exc).__name__}); no service replay.", flush=True)

    def sync_inventory(self, *, inventory_only=True):
        with self.revision_lock:
            revision = self.command_revision
        snapshot = self.snapshot()
        if inventory_only:
            snapshot["inventory_only"] = True
        with self.revision_lock:
            if revision != self.command_revision:
                return False  # A pre-command snapshot must not replace its result.
        self.cloud("sync/", snapshot)
        self.inventory_ready.set()
        return True

    def inventory_loop(self):
        while not self.stop.is_set():
            try:
                delay = 15 if self.sync_inventory() else 1
            except Exception as exc:
                print(f"Inventory refresh unavailable ({type(exc).__name__}).", flush=True)
                delay = 5
            self.stop.wait(delay)

    def upload_states(self, states, *, baseline=False):
        collected = time.monotonic()
        for offset in range(0, len(states), 100):
            payload = {"batch_id": str(uuid4()), "baseline": baseline,
                       "states": states[offset:offset + 100]}
            for attempt in range(3):
                if self.stop.is_set():
                    return
                try:
                    self.cloud("states/", {**payload, "batch_age_seconds": time.monotonic() - collected})
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    self.stop.wait(0.25)

    def state_stream(self):
        with self.socket() as socket:
            self.authenticate(socket)
            socket.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            result = json.loads(socket.recv(timeout=10))
            if result.get("id") != 1 or result.get("success") is not True:
                raise BridgeError("Home Assistant state subscription failed.")
            socket.send(json.dumps({"id": 2, "type": "get_states"}))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                result = json.loads(socket.recv(timeout=max(0.01, deadline - time.monotonic())))
                if result.get("id") == 2 and result.get("type") == "result":
                    if result.get("success") is not True or not isinstance(result.get("result"), list):
                        raise BridgeError("Home Assistant state baseline failed.")
                    baseline = [self.observation(row) for row in result["result"]]
                    break
                # Events received before the baseline result are represented
                # by that baseline; do not replay transitions during reconnect.
            else:
                raise BridgeError("Home Assistant state baseline timed out.")
            # Receive independently of uploads. Preserve every transition and
            # its original receipt time, including while the baseline uploads.
            # Overflow or a failed upload reconnects with a fresh baseline;
            # replaying an incomplete stream could fire an incorrect rule.
            pending = queue.Queue(maxsize=512)
            ended = threading.Event()
            failed = threading.Event()

            def receive():
                refresh_id = 2
                refresh_pending = False
                refresh_due = time.monotonic() + 15
                try:
                    while not self.stop.is_set() and not ended.is_set():
                        if time.monotonic() >= refresh_due:
                            if refresh_pending:
                                raise BridgeError("Home Assistant state refresh timed out.")
                            refresh_id += 1
                            socket.send(json.dumps({"id": refresh_id, "type": "get_states"}))
                            refresh_pending = True
                            refresh_due = time.monotonic() + 10
                        try:
                            event = json.loads(socket.recv(timeout=1))
                        except TimeoutError:
                            continue
                        if event.get("type") == "result" and event.get("id") == refresh_id and refresh_pending:
                            if event.get("success") is not True or not isinstance(event.get("result"), list):
                                raise BridgeError("Home Assistant state refresh failed.")
                            # Same-socket receive ordering is essential: every
                            # earlier live transition remains ahead of this
                            # no-fire refresh and later transitions follow it.
                            pending.put_nowait(([self.observation(row) for row in event["result"]],
                                                time.monotonic(), True))
                            refresh_pending = False
                            refresh_due = time.monotonic() + 15
                            continue
                        if event.get("type") != "event" or event.get("id") != 1:
                            continue
                        details = event.get("event", {}).get("data", {})
                        row = details.get("new_state")
                        if row is None and isinstance(details.get("entity_id"), str):
                            row = {"entity_id": details["entity_id"], "state": "unavailable", "attributes": {}}
                        pending.put_nowait(([self.observation(row)], time.monotonic(), False))
                except Exception:
                    failed.set()

            reader = threading.Thread(target=receive, daemon=True)
            reader.start()
            try:
                self.upload_states(baseline, baseline=True)
                deferred = None
                while not self.stop.is_set():
                    if failed.is_set():
                        raise BridgeError("Home Assistant state stream interrupted.")
                    try:
                        entry = deferred if deferred is not None else pending.get(timeout=0.25)
                        deferred = None
                    except queue.Empty:
                        continue
                    rows, received, is_baseline = entry
                    observations = [(row, received) for row in rows]
                    while not is_baseline and len(observations) < 100:
                        try:
                            following = pending.get_nowait()
                        except queue.Empty:
                            break
                        if following[2]:
                            deferred = following
                            break
                        observations.extend((row, following[1]) for row in following[0])
                    if failed.is_set():
                        raise BridgeError("Home Assistant state stream interrupted.")
                    now = time.monotonic()
                    self.upload_states([{**row, "age_seconds": max(0, now - received)}
                                        for row, received in observations], baseline=is_baseline)
            finally:
                ended.set()
                socket.close()
                reader.join(timeout=2)

    def state_loop(self):
        while not self.stop.is_set() and not self.inventory_ready.wait(1):
            pass
        while not self.stop.is_set():
            try:
                self.state_stream()
            except Exception as exc:
                print(f"State subscription reconnecting ({type(exc).__name__}).", flush=True)
                self.stop.wait(2)

    def run(self, *, once=False):
        if once:
            self.sync_inventory(inventory_only=False)
            self.execute_pending(self.cloud("poll/").get("commands", []))
            return
        workers = [threading.Thread(target=target, daemon=True)
                   for target in (self.inventory_loop, self.state_loop)]
        for worker in workers:
            worker.start()
        try:
            while not self.stop.is_set():
                started = time.monotonic()
                delay = 0.75
                try:
                    self.execute_pending(self.cloud("poll/").get("commands", []))
                except Exception as exc:
                    print(f"Bridge unavailable ({type(exc).__name__}); no service replay.", flush=True)
                    delay = 2
                self.stop.wait(max(0, delay - (time.monotonic() - started)))
        finally:
            self.stop.set()
            for worker in workers:
                worker.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="Private JSON configuration file (chmod 600)")
    parser.add_argument("--once", action="store_true", help="Sync and poll once, then exit")
    args = parser.parse_args()
    try:
        Bridge(load_config(args.config)).run(once=args.once)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print("Bridge stopped: " + (str(exc) if isinstance(exc, BridgeError) else type(exc).__name__))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
