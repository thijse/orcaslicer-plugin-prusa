"""Client for the self-hosted Prusa Connect REST API."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..jsonview import flag, integer, number, obj, objs, text
from ..model import JobState, PrinterTelemetry, RawPrinterState, ToolState
from ..phase import interpret_phase
from ..printers import MODELS
from .connect import ConnectBackend, TokenStore

LOG = logging.getLogger("prusa_orca")
MATERIALS_PATH = "/api/v1/modules/com.github.aux.prusa3d.materials"

COMMANDS = {
    "SET_NOZZLE_TEMPERATURE": "set_nozzle_temperature",
    "SET_HEATBED_TEMPERATURE": "set_bed_temperature",
    "SET_SPEED": "set_speed",
    "SET_FLOW": "set_flow",
    "SET_CHAMBER_TEMPERATURE": "set_chamber_target_temp",
    "SET_CHAMBER_FAN": "set_chamber_fan_target",
    "SET_ENCLOSURE_ENABLED": "set_enclosure_enabled",
    "SET_ENCLOSURE_PRINTING_FILTRATION": "set_enclosure_printing_filtration",
    "SET_ENCLOSURE_POSTPRINT": "set_enclosure_postprint",
    "SET_ENCLOSURE_POSTPRINT_FILTRATION_TIME": "set_enclosure_postprint_filtration_time",
    "MOVE": "move",
    "MOVE_Z": "move_z",
    "MOVE_E": "move_e",
    "HOME": "home",
    "DISABLE_STEPPERS": "disable_steppers",
    "SET_PRINTER_READY": "set_printer_ready",
    "CANCEL_PRINTER_READY": "cancel_printer_ready",
    "SET_TOOL_NOZZLE_DIAMETER": "set_tool_nozzle_diameter",
    "SET_TOOL_HARDENED": "set_tool_hardened",
    "UNLOAD_FILAMENT": "unload_filament",
    "PAUSE_PRINT": "pause_print",
    "RESUME_PRINT": "resume_print",
    "STOP_PRINT": "stop_print",
}
IDLE_STATES = ["IDLE", "READY", "FINISHED", "STOPPED"]
ACTIVE_STATES = [*IDLE_STATES, "PRINTING", "PAUSED"]


def _printer_type(device: object) -> str:
    code = text(device, "model").upper().replace(" ", "").replace("-", "").replace("_", "")
    return next((key for key, model in MODELS.items() if model.code.replace("-", "") == code), "")


def server_url(value: str) -> str:
    parts = urllib.parse.urlsplit(value.strip())
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Enter the server's HTTP or HTTPS address, without a path or credentials.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Invalid server port.") from exc
    if port == 0:
        raise ValueError("Invalid server port.")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", ""))


class LocalTokenStore(TokenStore):
    """A paired credential bound to the server that issued it."""

    def __init__(self, path: str) -> None:
        self.server = ""
        super().__init__(path)

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = obj(json.load(f))
        except (OSError, ValueError):
            return
        self.server = text(data, "server")
        self.access_token = text(data, "token")

    def save_pairing(self, server: str, token: str) -> None:
        if not token:
            raise ValueError("The server did not return a pairing credential.")
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".local-connect-", dir=os.path.dirname(self.path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"server": server, "token": token}, f)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            self.server, self.access_token = server, token

    def bearer(self) -> str:
        with self._lock:
            if not self.access_token:
                raise RuntimeError("Pair with the local Prusa Connect server first.")
            return self.access_token

    def bearer_for(self, server: str) -> str:
        with self._lock:
            if not self.access_token or self.server != server:
                raise RuntimeError("Pair with this local Prusa Connect server first.")
            return self.access_token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class LocalConnectBackend(ConnectBackend):
    """Local Connect adapter with the interface used by the cloud backend."""

    def __init__(self, tokens: LocalTokenStore, printer_uuid: str, timeout: float = 15.0, *, server: str = "") -> None:
        super().__init__(tokens, printer_uuid, timeout)
        self.local_tokens = tokens
        self.base = server_url(server or tokens.server)
        self._slot_heads: dict[int, int] = {}
        self._materials_retry = 0.0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(
        self, path: str, body: dict[str, Any] | None = None, *, authenticated: bool = True, method: str | None = None
    ) -> object:
        headers = {"Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.local_tokens.bearer_for(self.base)
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with self._opener.open(request, timeout=self.timeout) as response:
            return json.load(response)

    def _materials_request(self, path: str, body: dict[str, Any] | None = None, *, method: str | None = None) -> object:
        try:
            if body is None and method is None:
                return self.request(MATERIALS_PATH + path)
            return self.request(MATERIALS_PATH + path, body, method=method)
        except urllib.error.HTTPError as exc:
            try:
                problem = obj(json.load(exc))
            except (ValueError, UnicodeDecodeError):
                problem = {}
            code = text(problem, "code")
            if exc.code == 404 and code in ("", "core.validation/ROUTE_NOT_FOUND"):
                raise RuntimeError("The Materials extension is not available on local Connect.") from exc
            detail = text(problem, "detail") or text(problem, "title") or f"HTTP {exc.code}"
            reason = text(obj(problem, "params"), "reason")
            raise RuntimeError(f"Local Connect Materials: {detail}" + (f" ({reason})" if reason else "")) from exc

    def _device_path(self) -> str:
        return "/api/v1/devices/" + urllib.parse.quote(self.printer_uuid, safe="")

    def list_printers(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = obj(self.request(f"/api/v1/devices?limit=100&offset={offset}"))
            items = objs(page, "items")
            result.extend(
                {"uuid": text(d, "id"), "name": text(d, "name") or text(d, "id"), "model": text(d, "model")}
                for d in items
                if text(d, "id") and text(d, "kind") == "printer"
            )
            offset += len(items)
            if not items or offset >= integer(page, "total", offset):
                return result

    def fetch_printer(self) -> dict[str, Any]:
        device = obj(self.request(self._device_path()))
        state = obj(device, "state")
        self.printer_detail = {
            "uuid": text(device, "id"),
            "name": text(device, "name"),
            "printer_type": _printer_type(device),
            "network_info": {"lan_ipv4": text(state, "/network/lan_ipv4") or text(state, "/network/wifi_ipv4")},
        }
        return self.printer_detail

    def fetch_telemetry(self) -> PrinterTelemetry:
        device = obj(self.request(self._device_path()))
        state = obj(device, "state")
        raw = text(state, "/state", "UNKNOWN").upper()
        try:
            raw_state = RawPrinterState(raw)
        except ValueError:
            raw_state = RawPrinterState.UNKNOWN
        tools: list[ToolState] = []
        raw_tools = obj(device, "tools", "tools")
        slot_keys = [key for key in raw_tools if len(key.split(".")) == 2 and all(part.isdigit() for part in key.split("."))]
        if len({key.split(".")[0] for key in slot_keys}) > 1:
            raise RuntimeError("Local Connect reported feeders on multiple heads, which this plugin cannot represent safely.")
        self._slot_heads = {int(key.split(".")[1]) + 1: int(key.split(".")[0]) for key in slot_keys}
        for key in raw_tools:
            if not isinstance(raw_tools[key], dict) or (key not in slot_keys if slot_keys else not key.isdigit()):
                continue
            data = obj(raw_tools, key)
            head = obj(raw_tools, key.split(".")[0]) if slot_keys else data
            features = obj(head, "features")
            material = obj(data, "material_package_instance", "package", "material")
            index = int(key.split(".")[-1])
            prefix = "/tools/" + key + "/material_package_instance/package/material/"
            abbreviation = text(material, "abbreviation") or text(state, prefix + "abbreviation")
            tools.append(
                ToolState(
                    index=index,
                    tool_number=index + 1,
                    connect_id=key,
                    kind="slot" if slot_keys else "head",
                    material=abbreviation,
                    is_loaded=bool(abbreviation),
                    is_active=flag(data, "active"),
                    nozzle_diameter=number(features, "nozzle_diameter", 0.4),
                    hardened=flag(features, "nozzle_hardened"),
                    high_flow=flag(features, "nozzle_high_flow"),
                    temperature=number(head, "nozzle_temp"),
                    target_temperature=number(head, "nozzle_target_temp"),
                    color=(
                        text(obj(material, "primary_color"), "color_rgba") or text(state, prefix + "primary_color/color_rgba")
                    )[:7],
                )
            )
        tools.sort(key=lambda tool: tool.index)
        self._add_material_assignments(tools)
        active = next((tool for tool in tools if tool.is_active), tools[0] if tools else None)
        job_id = state.get("/job/id")
        job = JobState(
            job_id=job_id if isinstance(job_id, int) and not isinstance(job_id, bool) else None,
            state=raw_state,
            file_name=text(state, "/job/path").rsplit("/", 1)[-1],
            display_name=text(obj(device, "job"), "display_name"),
            progress_percent=number(state, "/job/progress"),
            time_remaining_seconds=integer(state, "/job/time_remaining"),
            time_printing_seconds=integer(state, "/job/time_printing"),
        )
        telemetry = PrinterTelemetry(
            connected=flag(device, "connected"),
            raw_state=raw_state,
            model=text(device, "model"),
            printer_type=_printer_type(device),
            mmu_enabled=bool(slot_keys),
            uuid=text(device, "id"),
            serial_number=text(device, "serial"),
            firmware_version=text(device, "firmware"),
            ip_address=text(state, "/network/lan_ipv4") or text(state, "/network/wifi_ipv4"),
            hostname=text(state, "/network/hostname"),
            bed_temperature=number(state, "/temperature/bed"),
            bed_target_temperature=number(state, "/temperature/bed_target"),
            nozzle_temperature=active.temperature if active else 0,
            nozzle_target_temperature=active.target_temperature if active else 0,
            speed_percent=integer(state, "/speed", 100),
            flow_percent=integer(state, "/flow", 100),
            axis_x=number(state, "/axis/x") if "/axis/x" in state else None,
            axis_y=number(state, "/axis/y") if "/axis/y" in state else None,
            axis_z=number(state, "/axis/z") if "/axis/z" in state else None,
            fan_print_rpm=integer(obj(raw_tools, active.connect_id.split(".")[0]), "print_fan_rpm") if active else 0,
            fan_hotend_rpm=integer(obj(raw_tools, active.connect_id.split(".")[0]), "heatbreak_fan_rpm") if active else 0,
            tools=tools,
            active_tool=active.index if active else 0,
            job=job,
            last_updated=time.time(),
            source="connect",
        )
        self.printer_detail["enclosure"] = {"present": flag(state, "/enclosure/present")}
        telemetry.interpreted_phase = interpret_phase(telemetry)
        return telemetry

    def snapshot_url(self) -> str:
        query = urllib.parse.urlencode({"device": self.printer_uuid})
        cameras = objs(self.request("/api/v1/cameras?" + query), "items")
        name = next((text(cam, "name") for cam in cameras if flag(cam, "snapshot") and text(cam, "name")), "")
        return self.base + "/api/v1/cameras/" + urllib.parse.quote(name, safe="") + "/snapshot" if name else ""

    def fetch_snapshot(self, url: str) -> bytes:
        if not url.startswith(self.base + "/api/v1/cameras/"):
            raise ValueError("Invalid local camera URL.")
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.local_tokens.bearer_for(self.base)})
        with self._opener.open(req, timeout=self.timeout) as response:
            return response.read()

    def supported_commands(self) -> dict[str, list[str]]:
        capabilities = objs(self.request(self._device_path() + "/capabilities"), "capabilities")
        supported = {text(item, "key"): item for item in capabilities}
        self.command_args = {}
        result: dict[str, list[str]] = {}
        for name, verb in COMMANDS.items():
            if "core.command." + verb not in supported:
                continue
            self.command_args[name] = objs(supported["core.command." + verb], "arguments")
            if name == "SET_PRINTER_READY":
                states = ["IDLE", "FINISHED", "STOPPED"]
            elif name == "CANCEL_PRINTER_READY":
                states = ["READY"]
            elif name == "PAUSE_PRINT":
                states = ["PRINTING"]
            elif name == "RESUME_PRINT":
                states = ["PAUSED"]
            elif name == "STOP_PRINT":
                states = ["PRINTING", "PAUSED", "ATTENTION"]
            elif name in {
                "SET_NOZZLE_TEMPERATURE",
                "SET_HEATBED_TEMPERATURE",
                "SET_SPEED",
                "SET_FLOW",
                "SET_CHAMBER_TEMPERATURE",
                "SET_CHAMBER_FAN",
            }:
                states = ACTIVE_STATES
            else:
                states = IDLE_STATES
            result[name] = states
        return result

    def command(self, name: str, **kwargs: Any) -> object:
        verb = COMMANDS.get(name)
        if not verb:
            raise ValueError(f"Local Connect does not support command {name}.")
        if "tool_number" in kwargs:
            number_value = kwargs.pop("tool_number")
            if not isinstance(number_value, int) or isinstance(number_value, bool) or number_value < 1:
                raise ValueError("Invalid tool number.")
            kwargs["tool"] = self._slot_heads.get(number_value, number_value - 1)
        elif name == "UNLOAD_FILAMENT" and "tool" in kwargs:
            number_value = kwargs["tool"]
            if not isinstance(number_value, int) or isinstance(number_value, bool) or number_value < 1:
                raise ValueError("Invalid tool number.")
            kwargs["tool"] = number_value - 1
        args = {key: str(value).lower() if isinstance(value, bool) else str(value) for key, value in kwargs.items()}
        result = obj(self.request(self._device_path() + "/commands", {"verb": "core.command." + verb, "args": args}))
        if result.get("ok") is not True:
            raise RuntimeError(text(result, "machine_reason") or text(result, "fault_code") or "Printer refused the command.")
        if result.get("ignored") or result.get("substituted"):
            raise RuntimeError("The printer changed or ignored command arguments.")
        if result.get("pending"):
            raise RuntimeError("The printer accepted the command but has not finished it yet.")
        return result

    def list_cameras(self) -> list[dict[str, Any]]:
        return objs(self.request("/api/v1/cameras?" + urllib.parse.urlencode({"device": self.printer_uuid})), "items")

    def _add_material_assignments(self, tools: list[ToolState]) -> None:
        if not tools or time.monotonic() < self._materials_retry:
            return
        path = "/printers/" + urllib.parse.quote(self.printer_uuid, safe="") + "/tools"
        try:
            rows = objs(self._materials_request(path), "tools")
        except (RuntimeError, OSError, ValueError) as exc:
            self._materials_retry = time.monotonic() + 60
            LOG.warning("Could not read local Connect material assignments: %s", exc)
            return
        by_id = {text(row, "id"): obj(row, "assignment") for row in rows}
        for tool in tools:
            if not tool.is_loaded:
                continue
            assignment = by_id.get(tool.connect_id, {})
            tool.name = text(assignment, "material_name")
            tool.vendor = text(assignment, "brand_name")
            color = text(assignment, "color_rgba")
            if re.fullmatch(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", color):
                tool.color = color[:7]

    def _material_search(self, query: str, material_type: str, first: int) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {"q": query, "class": "FFF", "limit": min(max(first, 1), 100)}
        if material_type:
            params["type"] = material_type
        rows = objs(self._materials_request("/materials?" + urllib.parse.urlencode(params)), "rows")
        return [
            {
                "uuid": uuid,
                "isCustom": flag(row, "is_custom"),
                "material": {
                    "uuid": uuid,
                    "name": text(row, "name"),
                    "class": text(row, "class"),
                    "type": text(row, "type"),
                    "abbreviation": text(row, "type"),
                    "brand": {"name": text(row, "brand_name")},
                    "primaryColor": {"colorRgba": text(row, "color_rgba")},
                },
            }
            for row in rows
            if (uuid := text(row, "uuid"))
        ]

    def catalog_materials(self, text: str, first: int = 60) -> list[dict[str, Any]]:
        return self._material_search(text, "", first)

    def search_materials(self, text: str, material_type: str = "", first: int = 20) -> list[dict[str, Any]]:
        return self._material_search(text, material_type, first)

    def assign_material(self, tool_id: str, item: dict[str, Any]) -> None:
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", tool_id):
            raise ValueError("Invalid local Connect tool ID.")
        uuid = text(item, "uuid")
        if not uuid:
            raise ValueError("The local Connect material has no ID.")
        path = "/printers/" + urllib.parse.quote(self.printer_uuid, safe="") + "/tools/" + urllib.parse.quote(tool_id, safe="")
        result = obj(self._materials_request(path, {"material_uuid": uuid}, method="PUT"))
        if (
            text(result, "device_id") != self.printer_uuid
            or text(result, "tool_id") != tool_id
            or text(result, "material_uuid") != uuid
        ):
            raise RuntimeError("Local Connect did not confirm the requested material assignment.")
        self._materials_retry = 0.0
