#!/usr/bin/env python3
"""Shared Philips Hue local API v1/v2 client and normalization layer."""

from __future__ import annotations

import colorsys
import contextlib
import fcntl
import functools
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import stat
import time
import urllib.error
import urllib.request
from pathlib import Path

from hue_transport import DeadlineExceeded, no_redirect_opener, operation_deadline

PLUGIN_DIR = Path(__file__).resolve().parent
CACERT = PLUGIN_DIR / "hue_bridge_cacert.pem"
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
CREDS_FILE = STATE_HOME / "omarchy/settings/hue.json"
CREDENTIALS_LOCK = CREDS_FILE.parent / ".hue-credentials.lock"
CONFIG_FILE = CONFIG_HOME / "omarchy/settings/hue-theme.json"
COLORS_FILE = STATE_HOME / "omarchy/current/theme/colors.toml"
LOG_FILE = STATE_HOME / "omarchy/hue-theme-hook.log"

_MAX_LOCAL_READ = 1_048_576  # 1 MiB
_MAX_RESPONSE_BYTES = 16_777_216  # 16 MiB
# Keep the panel's model limits in HueApi.js in sync with these.
_MAX_SNAPSHOT_BYTES = 524_288  # 512 KiB, including the CLI newline
_MAX_LIGHTS = 192  # Above the Hue Bridge Pro's 186-light hard limit
_MAX_GROUPS = 64
_MAX_SCENES = 512
_MAX_GROUP_MEMBERS = 256
_MAX_TOTAL_MEMBERS = 512
_MAX_NAME_LENGTH = 128  # UTF-16 code units, as measured by QML/JavaScript
_MAX_V2_RESOURCES = 4096

_SAFE_ID = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,36}$")

PREBUILT_SCENES = {
    "relax": {"name": "Relax", "bri": 144, "ct": 447},
    "read": {"name": "Read", "bri": 240, "ct": 289},
    "natural light": {"name": "Natural Light", "bri": 254, "ct": 200},
    "tv mode": {"name": "Tv Mode", "bri": 96, "palette": ["4b2cff", "ff5a1f", "0c8184", "8a2be2"], "ct": 400},
}


class HueError(RuntimeError):
    def __init__(self, message: str, code: str = "request"):
        super().__init__(message)
        self.code = code


def _check_limit(count: int, limit: int, description: str) -> None:
    if count > limit:
        raise HueError("Bridge exceeded the %s limit" % description, "response")


def _bounded_name(name, fallback: str = "") -> str:
    if name is None or name == "":
        name = fallback
    if not isinstance(name, str):
        raise HueError("Bridge returned an invalid resource name", "response")
    _check_limit(len(name), _MAX_NAME_LENGTH, "resource name length")
    _check_limit(len(name.encode("utf-16-le", "surrogatepass")) // 2,
                 _MAX_NAME_LENGTH, "resource name length")
    return name


def _normalized_response(function):
    """Treat malformed resource shapes as response errors, without raw data."""
    @functools.wraps(function)
    def normalize(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
            raise HueError("Bridge returned malformed resource data", "response") from error
    return normalize


class _BridgeResolver:
    """Temporarily resolve the certificate hostname directly to the bridge IP."""

    def __init__(self, hostname: str, ip: str):
        self.hostname = hostname
        self.ip = ip
        self.original = None

    def __enter__(self):
        self.original = socket.getaddrinfo

        def patched(host, port, *args, **kwargs):
            if host == self.hostname:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (self.ip, port))]
            return self.original(host, port, *args, **kwargs)

        socket.getaddrinfo = patched
        return self

    def __exit__(self, *_args):
        socket.getaddrinfo = self.original


def _read_text_limited(path: Path, limit: int = _MAX_LOCAL_READ) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            data = os.read(fd, limit)
            return data.decode("utf-8", "replace")
        finally:
            os.close(fd)
    except OSError:
        return ""


@contextlib.contextmanager
def credentials_guard():
    """Serialize credential read-modify-write cycles between helper processes.

    Every writer of the credential file holds this lock across its final
    read-compare-write so a concurrent pairing or migration cannot be
    overwritten by a stale snapshot. If the lock file itself is unusable the
    caller proceeds without it rather than breaking credential management.
    """
    handle = None
    try:
        CREDENTIALS_LOCK.parent.mkdir(parents=True, exist_ok=True)
        handle = os.fdopen(os.open(CREDENTIALS_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")
        fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError:
        if handle:
            handle.close()
            handle = None
    try:
        yield
    finally:
        if handle:
            handle.close()


def read_json(path: Path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return default
            data = os.read(fd, _MAX_LOCAL_READ)
            if not data:
                return default
            return json.loads(data.decode("utf-8", "replace"))
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError):
        return default


def write_json_secure(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(value, indent=2) + "\n").encode()
    temporary = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _json_load_response(response, limit: int = _MAX_RESPONSE_BYTES):
    data = response.read(limit + 1)
    if len(data) > limit:
        raise HueError("Response exceeds maximum allowed size", "response")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HueError("Bridge returned invalid JSON", "response") from error


def configured_api_version(creds: dict) -> str:
    version = str(creds.get("apiVersion") or "v1").lower()
    return version if version in ("v1", "v2") else "v1"


def _logical_id(resource: dict, prefix: str) -> str:
    id_v1 = str(resource.get("id_v1") or "")
    marker = "/%s/" % prefix
    if id_v1.startswith(marker):
        suffix = id_v1[len(marker):]
        if _SAFE_ID.fullmatch(suffix):
            return suffix
    return str(resource.get("id") or "")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _xy_to_rgb(x: float, y: float) -> tuple[float, float, float]:
    if y <= 0:
        return 0.0, 0.0, 0.0
    z = 1.0 - x - y
    X = x / y
    Y = 1.0
    Z = max(0.0, z / y)
    red = X * 3.2404542 + Y * -1.5371385 + Z * -0.4985314
    green = X * -0.9692660 + Y * 1.8760108 + Z * 0.0415560
    blue = X * 0.0556434 + Y * -0.2040259 + Z * 1.0572252

    def srgb(component):
        component = _clamp(component, 0.0, 1.0)
        return 12.92 * component if component <= 0.0031308 else 1.055 * component ** (1 / 2.4) - 0.055

    return srgb(red), srgb(green), srgb(blue)


def _hsv_to_xy(hue: float, saturation: float, gamut=None) -> tuple[float, float]:
    red, green, blue = colorsys.hsv_to_rgb((hue % 65536) / 65535.0, _clamp(saturation / 254.0, 0, 1), 1.0)

    def linear(component):
        return component / 12.92 if component <= 0.04045 else ((component + 0.055) / 1.055) ** 2.4

    red, green, blue = linear(red), linear(green), linear(blue)
    X = red * 0.664511 + green * 0.154324 + blue * 0.162028
    Y = red * 0.283881 + green * 0.668433 + blue * 0.047685
    Z = red * 0.000088 + green * 0.072310 + blue * 0.986039
    total = X + Y + Z
    point = (0.3127, 0.3290) if total <= 0 else (X / total, Y / total)
    return _clip_to_gamut(point, gamut)


def _gamut_points(gamut):
    if not isinstance(gamut, dict):
        return None
    try:
        points = tuple((float(gamut[name]["x"]), float(gamut[name]["y"])) for name in ("red", "green", "blue"))
        if all(math.isfinite(value) and 0 <= value <= 1 for point in points for value in point):
            return points
        return None
    except (KeyError, TypeError, ValueError):
        return None


def _clip_to_gamut(point, gamut):
    triangle = _gamut_points(gamut)
    if not triangle:
        return point
    red, green, blue = triangle

    def sign(p1, p2, p3):
        return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])

    d1 = sign(point, red, green)
    d2 = sign(point, green, blue)
    d3 = sign(point, blue, red)
    has_neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
    has_pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
    if not (has_neg and has_pos):
        return point

    def closest(p, a, b):
        ab = (b[0] - a[0], b[1] - a[1])
        length = ab[0] ** 2 + ab[1] ** 2
        if length == 0:
            return a
        scale = _clamp(((p[0] - a[0]) * ab[0] + (p[1] - a[1]) * ab[1]) / length, 0, 1)
        return a[0] + scale * ab[0], a[1] + scale * ab[1]

    candidates = (closest(point, red, green), closest(point, green, blue), closest(point, blue, red))
    return min(candidates, key=lambda p: (p[0] - point[0]) ** 2 + (p[1] - point[1]) ** 2)


class HueClient:
    def __init__(self, creds: dict | None = None, api_version: str | None = None):
        self.creds = creds or read_json(CREDS_FILE)
        if not isinstance(self.creds, dict) or not self.creds.get("bridgeIp") or not self.creds.get("username"):
            raise HueError("Hue bridge is not paired")
        self.api_version = api_version or configured_api_version(self.creds)
        if self.api_version not in ("v1", "v2"):
            raise HueError("Unsupported Hue API version")
        self.bridge_ip = str(self.creds["bridgeIp"])
        self.bridge_id = str(self.creds.get("bridgeId") or "").strip().lower()
        self.username = str(self.creds["username"])
        try:
            ipaddress.IPv4Address(self.bridge_ip)
        except ValueError as error:
            raise HueError("Invalid bridge IPv4 address") from error
        if not _SAFE_ID.fullmatch(self.username):
            raise HueError("Invalid Hue application key")
        if self.bridge_id and not re.fullmatch(r"[0-9a-f]{16}", self.bridge_id):
            raise HueError("Invalid bridge ID")
        self._opener = None

    def _url(self, path: str) -> tuple[str, str | None]:
        hostname = self.bridge_id or self.bridge_ip
        if self.api_version == "v1":
            return "https://%s/api/%s%s" % (hostname, self.username, path), self.bridge_id or None
        return "https://%s/clip/v2/resource%s" % (hostname, path), self.bridge_id or None

    def _get_opener(self, verify_hostname: bool):
        key = verify_hostname
        if not self._opener or self._opener[0] != key:
            try:
                context = ssl.create_default_context(cafile=str(CACERT))
            except (OSError, ssl.SSLError) as error:
                raise HueError("Could not initialize bridge TLS verification", "tls") from error
            context.check_hostname = verify_hostname
            self._opener = (key, no_redirect_opener(context))
        return self._opener[1]

    def _request(self, method: str, path: str, body=None):
        url, certificate_hostname = self._url(path)
        headers = {"Accept": "application/json"}
        if self.api_version == "v2":
            headers["hue-application-key"] = self.username
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            opener = self._get_opener(bool(certificate_hostname))
            if certificate_hostname:
                with _BridgeResolver(certificate_hostname, self.bridge_ip):
                    with opener.open(request, timeout=5) as response:
                        result = _json_load_response(response)
            else:
                with opener.open(request, timeout=5) as response:
                    result = _json_load_response(response)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise HueError("Bridge authentication failed", "auth") from error
            raise HueError("Bridge returned an HTTP error", "response") from error
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, ssl.SSLError):
                raise HueError("Bridge TLS connection failed", "tls") from error
            if isinstance(reason, TimeoutError):
                raise HueError("Bridge request timed out", "timeout") from error
            raise HueError("Could not connect to the bridge", "connection") from error
        except ssl.SSLError as error:
            raise HueError("Bridge TLS connection failed", "tls") from error
        except TimeoutError as error:
            raise HueError("Bridge request timed out", "timeout") from error
        except OSError as error:
            raise HueError("Could not connect to the bridge", "connection") from error
        except (http.client.HTTPException, ValueError) as error:
            raise HueError("Bridge returned an invalid response", "response") from error
        self._check_response(result)
        return result

    def _check_response(self, result):
        if self.api_version == "v2":
            if not isinstance(result, dict) or not isinstance(result.get("errors"), list):
                raise HueError("Invalid Hue v2 response", "response")
            errors = result["errors"]
            if errors:
                # Authentication failures normally arrive as HTTP 401/403.
                description = str(errors[0].get("description", "")) if isinstance(errors[0], dict) else ""
                if description.strip().lower() in ("unauthorized", "unauthorized user", "invalid application key"):
                    raise HueError("Bridge authentication failed", "auth")
                raise HueError("Bridge rejected the request", "request")
            if not isinstance(result.get("data"), list):
                raise HueError("Invalid Hue v2 response", "response")
        elif isinstance(result, list):
            errors = [item.get("error") for item in result if isinstance(item, dict) and item.get("error")]
            if errors:
                if not isinstance(errors[0], dict):
                    raise HueError("Invalid Hue v1 error response", "response")
                if errors[0].get("type") == 1:
                    raise HueError("Bridge authentication failed", "auth")
                raise HueError("Bridge rejected the request", "request")

    def _v2_data(self, path="") -> list[dict]:
        result = self._request("GET", path)
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, list):
            raise HueError("Invalid Hue v2 response", "response")
        _check_limit(len(data), _MAX_V2_RESOURCES, "v2 resource count")
        return data

    def get_state(self) -> dict:
        if self.api_version == "v1":
            return self._get_v1_state()
        return self._normalize_v2(self._v2_data())

    @_normalized_response
    def _read_snapshot(self, *, include_screen_layout=False) -> dict:
        """Fetch lights, groups and scenes without repeating resource reads."""
        resources = None
        if self.api_version == "v1":
            state = self._get_v1_state()
            state["scenes"] = self._normalize_v1_scenes(
                self._request("GET", "/scenes"), state["groups"])
        else:
            resources = self._v2_data()
            state = self._normalize_v2(resources)
            state["scenes"] = self._normalize_v2_scenes(resources)
        if include_screen_layout and self.creds.get("entertainment"):
            self._add_screen_layouts(state, resources)
        return state

    def _add_screen_layouts(self, state, resources):
        from hue_entertainment import entertainment_credentials
        from hue_screen import bridge_room_layouts

        try:
            layout_state = state
            if resources is None:
                # Legacy control pairings still stream through the v2 Entertainment API.
                credentials, _ = entertainment_credentials(self.creds)
                with operation_deadline(2):
                    resources = HueClient(credentials, api_version="v2")._v2_data()
                layout_state = self._normalize_v2(resources)
            layouts = bridge_room_layouts(resources, layout_state)
        except (HueError, OSError, DeadlineExceeded):
            return
        for room_id, group in state["groups"].items():
            if room_id in layouts:
                group["screen_positions"] = {light_id: layouts[room_id][light_id]
                                             for light_id in group.get("lights", [])
                                             if light_id in layouts[room_id]}

    @_normalized_response
    def get_snapshot(self) -> dict:
        """Fetch a complete snapshot within the panel's model and wire budgets."""
        state = self._read_snapshot(include_screen_layout=True)
        total_members = sum(len(group.get("lights", [])) for group in state["groups"].values())
        _check_limit(total_members, _MAX_TOTAL_MEMBERS, "total group membership")
        # Match the CLI's ASCII JSON encoding and stop once the wire budget
        # is exhausted, including when v1 records carry extra fields.
        size = 1
        for chunk in json.JSONEncoder(allow_nan=False).iterencode(state):
            size += len(chunk)
            _check_limit(size, _MAX_SNAPSHOT_BYTES, "normalized snapshot size")
        return state

    def get_lights(self) -> dict:
        if self.api_version == "v1":
            return self._normalize_v1_lights(self._request("GET", "/lights"))
        # Connectivity is attached to the owning device, not the light.
        return self._normalize_v2(self._v2_data())["lights"]

    def get_groups(self) -> dict:
        if self.api_version == "v1":
            return self._normalize_v1_groups(self._request("GET", "/groups"))
        # Room membership is expressed through device owners, so group
        # normalization needs the related light resources as well.
        return self._normalize_v2(self._v2_data())["groups"]

    @_normalized_response
    def _normalize_v1_lights(self, lights: dict) -> dict:
        if not isinstance(lights, dict):
            raise HueError("Invalid Hue v1 lights response", "response")
        _check_limit(len(lights), _MAX_LIGHTS, "light count")
        normalized = {}
        for light_id, light in lights.items():
            item = dict(light)
            _bounded_name(item.get("name"))
            item["api_id"] = str(light_id)
            capabilities = item.get("capabilities") or {}
            control = capabilities.get("control") or {}
            ct_schema = control.get("ct") or {}
            state = item.get("state") or {}
            item["has_bri"] = isinstance(state.get("bri"), (int, float))
            item["has_ct"] = isinstance(state.get("ct"), (int, float))
            item["has_color"] = isinstance(state.get("hue"), (int, float)) and isinstance(state.get("sat"), (int, float))
            item["ct_min"] = int(ct_schema.get("min") or 153)
            item["ct_max"] = int(ct_schema.get("max") or 500)
            item["gamut"] = control.get("colorgamut") or {}
            normalized[str(light_id)] = item
        return normalized

    @_normalized_response
    def _normalize_v1_groups(self, groups: dict) -> dict:
        if not isinstance(groups, dict):
            raise HueError("Invalid Hue v1 groups response", "response")
        _check_limit(len(groups), _MAX_GROUPS, "group count")
        normalized = {}
        for group_id, group in groups.items():
            item = dict(group)
            _bounded_name(item.get("name"))
            members = item.get("lights", [])
            if not isinstance(members, list):
                raise HueError("Bridge returned invalid group members", "response")
            _check_limit(len(members), _MAX_GROUP_MEMBERS, "group membership")
            item["api_id"] = str(group_id)
            item["control_id"] = str(group_id)
            normalized[str(group_id)] = item
        return normalized

    def _get_v1_state(self) -> dict:
        lights = self._normalize_v1_lights(self._request("GET", "/lights"))
        groups = self._normalize_v1_groups(self._request("GET", "/groups"))
        return {"apiVersion": "v1", "lights": lights, "groups": groups, "allControlId": "0"}

    @_normalized_response
    def _normalize_v2(self, resources: list[dict]) -> dict:
        by_type: dict[str, list[dict]] = {}
        for resource in resources:
            if isinstance(resource, dict) and isinstance(resource.get("type"), str):
                by_type.setdefault(resource["type"], []).append(resource)
        _check_limit(len(by_type.get("light", [])), _MAX_LIGHTS, "light count")
        group_count = len(by_type.get("room", [])) + len(by_type.get("zone", []))
        _check_limit(group_count, _MAX_GROUPS, "group count")

        connectivity = {
            str((item.get("owner") or {}).get("rid")): item.get("status")
            for item in by_type.get("zigbee_connectivity", [])
            if (item.get("owner") or {}).get("rtype") == "device"
        }
        lights = {}
        device_lights: dict[str, list[str]] = {}
        for resource in by_type.get("light", []):
            logical_id = _logical_id(resource, "lights")
            if not logical_id:
                continue
            name = _bounded_name((resource.get("metadata") or {}).get("name"), "Light %s" % logical_id)
            on = bool((resource.get("on") or {}).get("on"))
            dimming = resource.get("dimming") or {}
            has_bri = isinstance(dimming.get("brightness"), (int, float))
            bri = round(_clamp(float(dimming.get("brightness") or 0), 0, 100) * 254 / 100) if has_bri else 0
            temperature = resource.get("color_temperature") or {}
            mirek = temperature.get("mirek")
            has_ct = "mirek" in temperature or "mirek_schema" in temperature
            schema = temperature.get("mirek_schema") or {}
            ct_min = int(schema.get("mirek_minimum") or 153)
            ct_max = int(schema.get("mirek_maximum") or 500)
            ct = int(_clamp(float(mirek if isinstance(mirek, (int, float)) else ct_min), ct_min, ct_max)) if has_ct else 0
            color = resource.get("color") or {}
            xy_value = color.get("xy") or {}
            has_color = isinstance(xy_value.get("x"), (int, float)) and isinstance(xy_value.get("y"), (int, float))
            xy = [float(xy_value["x"]), float(xy_value["y"])] if has_color else []
            hue, sat = 0, 0
            if has_color:
                red, green, blue = _xy_to_rgb(xy[0], xy[1])
                hue01, saturation, _value = colorsys.rgb_to_hsv(red, green, blue)
                hue, sat = round(hue01 * 65535), round(saturation * 254)
            owner = resource.get("owner") or {}
            device_id = str(owner.get("rid") or "") if owner.get("rtype") == "device" else ""
            lights[logical_id] = {
                "name": name,
                "api_id": str(resource.get("id") or logical_id),
                "device_id": device_id,
                "state": {
                    "on": on,
                    "reachable": connectivity.get(device_id) not in ("disconnected", "connectivity_issue"),
                    "bri": max(1, bri) if has_bri else 0,
                    "ct": ct, "hue": hue, "sat": sat,
                    "xy": xy, "colormode": "ct" if has_ct and temperature.get("mirek_valid") else ("xy" if has_color else ("ct" if has_ct else ""))
                },
                "has_bri": has_bri,
                "has_ct": has_ct,
                "has_color": has_color,
                "ct_min": ct_min,
                "ct_max": ct_max,
                "gamut": color.get("gamut") or {},
            }
            if device_id:
                device_lights.setdefault(device_id, []).append(logical_id)

        grouped = {str(item.get("id")): item for item in by_type.get("grouped_light", []) if item.get("id")}
        groups = {}
        for resource_type, label in (("room", "Room"), ("zone", "Zone")):
            for resource in by_type.get(resource_type, []):
                logical_id = _logical_id(resource, "groups")
                if not logical_id:
                    continue
                name = _bounded_name((resource.get("metadata") or {}).get("name"), "%s %s" % (label, logical_id))
                children = resource.get("children") or []
                if not isinstance(children, list):
                    raise HueError("Bridge returned invalid group members", "response")
                _check_limit(len(children), _MAX_GROUP_MEMBERS, "group membership")
                devices = dict.fromkeys(
                    str(child.get("rid") or "") for child in children
                    if isinstance(child, dict) and child.get("rtype") == "device"
                )
                light_ids = list(dict.fromkeys(
                    light_id for device in devices for light_id in device_lights.get(device, [])
                ))
                _check_limit(len(light_ids), _MAX_GROUP_MEMBERS, "group membership")
                services = resource.get("services") or []
                control_id = next((str(service.get("rid")) for service in services if isinstance(service, dict) and service.get("rtype") == "grouped_light"), "")
                states = [bool(lights[item]["state"]["on"]) for item in light_ids if item in lights]
                aggregate = grouped.get(control_id, {})
                any_on = any(states) if states else bool((aggregate.get("on") or {}).get("on"))
                all_on = all(states) if states else any_on
                groups[logical_id] = {
                    "name": name,
                    "type": label,
                    "api_id": str(resource.get("id") or logical_id),
                    "control_id": control_id,
                    "lights": light_ids,
                    "state": {"any_on": any_on, "all_on": all_on},
                }
        all_control_id = next((str(item["id"]) for item in by_type.get("grouped_light", [])
                               if item.get("id") and (item.get("owner") or {}).get("rtype") == "bridge_home"), "")
        return {"apiVersion": "v2", "lights": lights, "groups": groups, "allControlId": all_control_id}

    @staticmethod
    def _valid_resource_id(resource_id: str, v2=False) -> str:
        resource_id = str(resource_id)
        pattern = _UUID if v2 else re.compile(r"^[0-9]+$")
        if not pattern.fullmatch(resource_id):
            raise HueError("Invalid Hue resource ID")
        return resource_id

    def _v2_payload(self, body: dict, gamut=None) -> dict:
        payload = {}
        if "on" in body:
            payload["on"] = {"on": bool(body["on"])}
        if "bri" in body:
            payload["dimming"] = {"brightness": round(_clamp(float(body["bri"]), 1, 254) * 100 / 254, 2)}
        if "ct" in body:
            payload["color_temperature"] = {"mirek": int(body["ct"])}
        if "hue" in body or "sat" in body:
            x, y = _hsv_to_xy(float(body.get("hue", 0)), float(body.get("sat", 0)), gamut)
            payload["color"] = {"xy": {"x": round(x, 5), "y": round(y, 5)}}
        if "xy" in body:
            xy = body["xy"]
            if not isinstance(xy, (list, tuple)) or len(xy) != 2 or any(
                isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= 1 for value in xy
            ):
                raise HueError("Invalid light XY color")
            payload["color"] = {"xy": {"x": float(xy[0]), "y": float(xy[1])}}
        if "transitiontime" in body:
            payload["dynamics"] = {"duration": max(0, int(body["transitiontime"])) * 100}
        if not payload:
            raise HueError("No supported Hue state values")
        return payload

    def put_light(self, light_id: str, body: dict, resource: dict | None = None):
        light_id = self._valid_resource_id(light_id, self.api_version == "v2")
        if self.api_version == "v1":
            return self._request("PUT", "/lights/%s/state" % light_id, body)
        gamut = (resource or {}).get("gamut")
        if gamut and _gamut_points(gamut) is None:
            raise HueError("Invalid light color gamut")
        if ("hue" in body or "sat" in body) and not gamut:
            data = self._v2_data("/light/%s" % light_id)
            gamut = ((data[0].get("color") or {}).get("gamut") if data else None)
        return self._request("PUT", "/light/%s" % light_id, self._v2_payload(body, gamut))

    def put_group(self, control_id: str, body: dict):
        control_id = self._valid_resource_id(control_id, self.api_version == "v2")
        if self.api_version == "v1":
            return self._request("PUT", "/groups/%s/action" % control_id, body)
        return self._request("PUT", "/grouped_light/%s" % control_id, self._v2_payload(body))

    def get_scenes(self) -> dict:
        if self.api_version == "v1":
            scenes = self._request("GET", "/scenes")
            groups = self._request("GET", "/groups")
            return self._normalize_v1_scenes(scenes, groups)
        return self._normalize_v2_scenes(self._v2_data("/scene"))

    @staticmethod
    @_normalized_response
    def _normalize_v1_scenes(scenes, groups) -> dict:
        if not isinstance(scenes, dict) or not isinstance(groups, dict):
            raise HueError("Invalid Hue v1 scenes response", "response")
        _check_limit(len(scenes), _MAX_SCENES, "scene count")
        normalized = {}
        for scene_id, scene in scenes.items():
            group_id = str(scene.get("group") or "")
            if not group_id:
                continue
            name = _bounded_name(scene.get("name"), "Scene %s" % scene_id)
            active_scene = str(((groups.get(group_id) or {}).get("action") or {}).get("scene") or "")
            normalized[str(scene_id)] = {
                "id": str(scene_id), "api_id": str(scene_id),
                "name": name,
                "group": group_id, "group_api_id": group_id,
                "active": active_scene == str(scene_id),
            }
        return normalized

    @staticmethod
    @_normalized_response
    def _normalize_v2_scenes(resources) -> dict:
        normalized = {}
        scenes = [resource for resource in resources if resource.get("type") == "scene"]
        _check_limit(len(scenes), _MAX_SCENES, "scene count")
        for scene in scenes:
            metadata = scene.get("metadata") or {}
            group = scene.get("group") or {}
            scene_id = str(scene.get("id") or "")
            group_id = str(group.get("rid") or "") if group.get("rtype") in ("room", "zone") else ""
            if not scene_id or not group_id:
                continue
            name = _bounded_name(metadata.get("name"), "Scene %s" % scene_id)
            normalized[scene_id] = {
                "id": scene_id,
                "api_id": scene_id,
                "name": name,
                "group": group_id,
                "group_api_id": group_id,
                "active": str((scene.get("status") or {}).get("active") or "inactive") != "inactive",
            }
        return normalized

    def put_all(self, light_ids: list[str], body: dict):
        if not isinstance(light_ids, list) or not light_ids:
            raise HueError("Light IDs must be a nonempty list")
        ids = list(dict.fromkeys(self._valid_resource_id(item, self.api_version == "v2") for item in light_ids))
        # Continue after a failed light so one unreachable bulb cannot prevent
        # the rest of the bridge from responding to the master toggle.
        failures = 0
        failure_codes = set()
        for light_id in ids:
            try:
                self.put_light(light_id, body)
            except HueError as error:
                failures += 1
                failure_codes.add(error.code)
        if failures:
            code = next(iter(failure_codes)) if len(failure_codes) == 1 else "request"
            raise HueError("Could not update %d/%d lights" % (failures, len(ids)), code)

    @staticmethod
    def _scene_key(name: str) -> str:
        return re.sub(r"\s+", " ", str(name).strip()).lower()

    @staticmethod
    def prebuilt_scene_names() -> list[str]:
        return [PREBUILT_SCENES[key]["name"] for key in ("relax", "read", "natural light", "tv mode")]

    @staticmethod
    def _prebuilt_scene(name: str) -> dict:
        scene = PREBUILT_SCENES.get(HueClient._scene_key(name))
        if not scene:
            raise HueError("Unknown scene: %s" % name)
        return scene

    def _scene_body_for_light(self, recipe: dict, light: dict, index: int) -> dict:
        body = {"on": True, "bri": recipe.get("bri", 200), "transitiontime": 8}
        palette = recipe.get("palette") or []
        if palette and light.get("has_color"):
            hue, saturation = _hex_to_hs(str(palette[index % len(palette)]))
            body.update({"hue": hue, "sat": saturation})
        elif light.get("has_ct"):
            body["ct"] = int(_clamp(float(recipe.get("ct", 300)), light.get("ct_min", 153), light.get("ct_max", 500)))
        elif light.get("has_color"):
            # Color-only bulbs cannot use color temperature; use a low-saturation
            # warm/neutral hue so white scenes still apply visibly.
            body.update({"hue": 8500, "sat": 48})
        return body

    def _create_scene(self, name: str, group_id: str, group: dict, lights: dict) -> str:
        recipe = self._prebuilt_scene(name)
        light_ids = [light_id for light_id in group.get("lights", []) if light_id in lights]
        if not light_ids:
            raise HueError("Scene group has no lights")
        if self.api_version == "v1":
            lightstates = {}
            for index, light_id in enumerate(light_ids):
                body = self._scene_body_for_light(recipe, lights[light_id], index)
                body.pop("transitiontime", None)
                lightstates[str(light_id)] = body
            result = self._request("POST", "/scenes", {
                "name": recipe["name"],
                "type": "GroupScene",
                "group": str(group_id),
                "lights": [str(light_id) for light_id in light_ids],
                "lightstates": lightstates,
            })
            if isinstance(result, list):
                for item in result:
                    success = item.get("success") if isinstance(item, dict) else None
                    if isinstance(success, dict):
                        for key, value in success.items():
                            if key.endswith("/id"):
                                return str(value)
            raise HueError("Hue bridge did not return a scene ID")

        actions = []
        for index, light_id in enumerate(light_ids):
            light = lights[light_id]
            action = self._v2_payload(self._scene_body_for_light(recipe, light, index), light.get("gamut"))
            action.pop("dynamics", None)
            actions.append({
                "target": {"rid": light["api_id"], "rtype": "light"},
                "action": action,
            })
        group_type = str(group.get("type") or "Room").lower()
        result = self._request("POST", "/scene", {
            "metadata": {"name": recipe["name"]},
            "group": {"rid": group["api_id"], "rtype": "zone" if group_type == "zone" else "room"},
            "actions": actions,
        })
        data = result.get("data") if isinstance(result, dict) else None
        if isinstance(data, list) and data and data[0].get("rid"):
            return str(data[0]["rid"])
        raise HueError("Hue bridge did not return a scene ID")

    def recall_scene(self, scene_id: str, group_id: str | None = None):
        if self.api_version == "v1":
            if not group_id:
                raise HueError("Hue v1 scene recall requires a group")
            if not _SAFE_ID.fullmatch(str(scene_id)):
                raise HueError("Invalid Hue scene ID")
            group_id = self._valid_resource_id(group_id)
            return self._request("PUT", "/groups/%s/action" % group_id, {"scene": str(scene_id)})
        scene_id = self._valid_resource_id(scene_id, True)
        return self._request("PUT", "/scene/%s" % scene_id, {"recall": {"action": "active"}})

    def apply_prebuilt_scene(self, name: str, room_id: str | None = None) -> tuple[int, int]:
        recipe = self._prebuilt_scene(name)
        state = self._read_snapshot()
        scenes = state["scenes"]
        applied = 0
        targets = [(group_id, group) for group_id, group in state["groups"].items()
                   if group.get("type") in ("Room", "Zone") and group.get("lights")
                   and (room_id is None or str(group_id) == str(room_id))]
        if room_id is not None and not targets:
            raise HueError("Room not found or has no lights")
        wanted = self._scene_key(recipe["name"])
        for group_id, group in targets:
            group_api_id = str(group.get("api_id") or group_id)
            scene = next((item for item in scenes.values()
                          if self._scene_key(item.get("name", "")) == wanted
                          and str(item.get("group_api_id") or item.get("group")) == group_api_id), None)
            if scene is None and self.api_version == "v1":
                scene = next((item for item in scenes.values()
                              if self._scene_key(item.get("name", "")) == wanted
                              and str(item.get("group")) == str(group_id)), None)
            scene_id = scene["api_id"] if scene else self._create_scene(recipe["name"], group_id, group, state["lights"])
            self.recall_scene(scene_id, group.get("control_id") or group_id)
            applied += 1
        return applied, len(targets)

    def verify(self) -> int:
        return len(self.get_lights())


def fetch_bridge_id(ip: str) -> str:
    context = ssl.create_default_context(cafile=str(CACERT))
    context.check_hostname = False
    opener = no_redirect_opener(context)
    try:
        with opener.open("https://%s/api/config" % ip, timeout=5) as response:
            value = str(_json_load_response(response).get("bridgeid") or "").lower()
    except (OSError, ValueError, urllib.error.URLError) as error:
        raise HueError("Could not read bridge ID") from error
    if not re.fullmatch(r"[0-9a-f]{16}", value):
        raise HueError("Bridge returned an invalid ID")
    return value


def migrate_api(version: str) -> str:
    version = str(version).lower()
    if version not in ("v1", "v2"):
        raise HueError("API version must be v1 or v2")
    with credentials_guard():
        creds = read_json(CREDS_FILE)
        if not isinstance(creds, dict):
            raise HueError("Hue bridge is not paired")
        if not creds.get("bridgeId"):
            creds["bridgeId"] = fetch_bridge_id(str(creds.get("bridgeIp") or ""))
        HueClient(creds, version).verify()
        creds["apiVersion"] = version
        write_json_secure(CREDS_FILE, creds)
    return version


def _hex_to_hs(value: str) -> tuple[int, int]:
    value = value.lstrip("#")
    red, green, blue = (int(value[index:index + 2], 16) / 255 for index in (0, 2, 4))
    hue, saturation, _brightness = colorsys.rgb_to_hsv(red, green, blue)
    return round(hue * 65535) % 65536, round(saturation * 254)


def accent_color() -> str | None:
    for line in _read_text_limited(COLORS_FILE).splitlines():
        match = re.match(r'^\s*accent\s*=\s*["\']?#([0-9a-fA-F]{6})["\']?\s*$', line)
        if match:
            return match.group(1).lower()
    return None


def build_scene_palette(anchor: str) -> list[str]:
    named = {"red", "green", "yellow", "blue", "magenta", "cyan", "bright_red", "bright_green", "bright_yellow", "bright_blue", "bright_magenta", "bright_cyan"}
    order, values = [], {}
    for line in _read_text_limited(COLORS_FILE).splitlines():
        match = re.match(r'^\s*([A-Za-z0-9_]+)\s*=\s*"#([0-9a-fA-F]{6})"\s*$', line)
        if match:
            order.append(match.group(1))
            values[match.group(1)] = match.group(2).lower()

    def skipped(key):
        return key in ("selection", "muted") or any(part in key for part in ("background", "foreground", "border", "tab"))

    keys = [key for key in order if key == "accent"] + [key for key in order if key in named] + [key for key in order if key not in named and not skipped(key)]
    palette = []
    for key in keys:
        value = values.get(key)
        if value and value not in palette:
            palette.append(value)
    if palette:
        palette[0] = anchor
    return palette


def secure_log(message: str):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(
            LOG_FILE,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
    except OSError:
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        with os.fdopen(fd, "a", closefd=False) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write("[%s] %s\n" % (time.strftime("%F %T"), message))
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


_MUSIC_OPTION_BOUNDS = {
    "intensity": (0.0, 1.0),
    "idle": (0.0, 1.0),
    "peak": (0.0, 1.0),
    "sensitivity": (0.25, 2.0),
    "pace": (0.25, 2.0),
    "timing": (-0.3, 0.3),
}


def validate_music_options(options):
    if not isinstance(options, dict):
        raise HueError("Invalid Music Sync options")
    for key, value in options.items():
        bounds = _MUSIC_OPTION_BOUNDS.get(key)
        if (bounds is None or isinstance(value, bool) or
                not isinstance(value, (int, float)) or not bounds[0] <= value <= bounds[1]):
            raise HueError("Invalid Music Sync option")
    if options.get("idle", 0.10) > options.get("peak", 0.75):
        raise HueError("Between-beat brightness must not exceed on-beat brightness")


def validate_party_order(ids):
    if (not isinstance(ids, list) or len(ids) > _MAX_GROUP_MEMBERS or
            any(not isinstance(item, str) or not _SAFE_ID.fullmatch(item) for item in ids) or
            len(set(ids)) != len(ids)):
        raise HueError("Invalid party light order")


def validate_screen_options(options):
    if not isinstance(options, dict):
        raise HueError("Invalid Screen Sync options")
    for key, value in options.items():
        if key == "brightness":
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                    not math.isfinite(value) or not 0.1 <= value <= 1.0):
                raise HueError("Invalid Screen Sync option")
        elif key == "positions":
            if not isinstance(value, dict) or len(value) > 64:
                raise HueError("Invalid Screen Sync positions")
            for light_id, position in value.items():
                if (not isinstance(light_id, str) or not _SAFE_ID.fullmatch(light_id) or
                        not isinstance(position, dict) or
                        set(position) not in ({"x", "y"}, {"x", "y", "z"})):
                    raise HueError("Invalid Screen Sync position")
                for axis in position:
                    coordinate = position[axis]
                    if (isinstance(coordinate, bool) or
                            not isinstance(coordinate, (int, float)) or
                            not math.isfinite(coordinate) or not 0.0 <= coordinate <= 1.0):
                        raise HueError("Invalid Screen Sync position")
        else:
            raise HueError("Invalid Screen Sync option")


def read_theme_config() -> dict:
    missing = object()
    cfg = read_json(CONFIG_FILE, missing)
    if cfg is missing:
        if not CONFIG_FILE.exists() and not CONFIG_FILE.is_symlink():
            return {}
        raise HueError("Could not read theme settings")
    if not isinstance(cfg, dict):
        raise HueError("Theme settings must be an object")
    for key in ("themeSync", "sceneRooms", "favoriteRooms"):
        value = cfg.get(key, {})
        if not isinstance(value, dict) or any(
            not _SAFE_ID.fullmatch(str(item)) or not isinstance(enabled, bool)
            for item, enabled in value.items()
        ):
            raise HueError("Invalid %s settings" % key)
    for key in ("enabled", "scene", "turnOn"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise HueError("Invalid %s setting" % key)
    if "groups" in cfg and (not isinstance(cfg["groups"], list) or
                            any(not isinstance(item, str) for item in cfg["groups"])):
        raise HueError("Theme groups must be a list of names")
    if not isinstance(cfg.get("themes", {}), dict):
        raise HueError("Theme overrides must be an object")
    for key, low, high in (("transition", 0, 65535), ("bri", 1, 254)):
        value = cfg.get(key)
        if value is not None and (isinstance(value, bool) or
                                  not isinstance(value, (int, float)) or
                                  not low <= value <= high):
            raise HueError("Invalid %s setting" % key)
    music_options = cfg.get("musicOptions", {})
    if not isinstance(music_options, dict):
        raise HueError("Invalid musicOptions settings")
    for room, options in music_options.items():
        if not _SAFE_ID.fullmatch(str(room)) or not isinstance(options, dict):
            raise HueError("Invalid musicOptions settings")
        validate_music_options(options)
    screen_options = cfg.get("screenOptions", {})
    if not isinstance(screen_options, dict):
        raise HueError("Invalid screenOptions settings")
    for room, options in screen_options.items():
        if not _SAFE_ID.fullmatch(str(room)) or not isinstance(options, dict):
            raise HueError("Invalid screenOptions settings")
        validate_screen_options(options)
    order = cfg.get("partyOrder", {})
    if not isinstance(order, dict):
        raise HueError("Invalid partyOrder settings")
    for room, ids in order.items():
        if not _SAFE_ID.fullmatch(str(room)):
            raise HueError("Invalid partyOrder settings")
        try:
            validate_party_order(ids)
        except HueError:
            raise HueError("Invalid partyOrder settings") from None
    return cfg


def _theme_targets(state: dict, cfg: dict, room_id: str | None = None) -> list[tuple[str, dict]]:
    groups = state["groups"]
    if room_id is not None:
        group = groups.get(room_id)
        return [(room_id, group)] if group and group.get("type") in ("Room", "Zone") else []
    configured = cfg.get("groups")
    items = [(group_id, group) for group_id, group in groups.items() if group.get("type") in ("Room", "Zone")]
    if configured and "all" not in configured:
        names = [str(name).strip().lower() for name in configured if str(name).strip() and str(name).lower() != "all"]
        if names:
            items = [(group_id, group) for group_id, group in items if any(name in str(group.get("name", "")).lower() for name in names)]
    theme_sync = cfg.get("themeSync") or {}
    return [(group_id, group) for group_id, group in items if theme_sync.get(group_id, True)]


def theme_sync(theme_slug: str = "", room_id: str | None = None) -> tuple[int, int]:
    from hue_party import write_guard
    with write_guard():
        return _theme_sync(theme_slug, room_id)


def _theme_sync(theme_slug: str = "", room_id: str | None = None) -> tuple[int, int]:
    cfg = read_theme_config()
    if not cfg.get("enabled", True):
        return 0, 0
    anchor = accent_color()
    if not anchor:
        raise HueError("No theme accent color is available")
    color = str((cfg.get("themes") or {}).get(theme_slug) or anchor).lstrip("#").lower()
    if not re.fullmatch(r"[0-9a-f]{6}", color):
        raise HueError("Theme color is invalid")
    client = HueClient()
    state = client.get_state()
    targets = _theme_targets(state, cfg, room_id)
    hue, saturation = _hex_to_hs(color)
    transition = int(cfg.get("transition") if cfg.get("transition") is not None else 20)
    base_body = {"hue": hue, "sat": saturation, "transitiontime": transition}
    if cfg.get("bri") is not None:
        base_body["bri"] = int(_clamp(float(cfg["bri"]), 1, 254))
    if cfg.get("turnOn"):
        base_body["on"] = True
    scene_default = bool(cfg.get("scene", False))
    scene_rooms = cfg.get("sceneRooms") or {}
    palette = build_scene_palette(color)
    # Rooms own their lights before zones; stable IDs break ties. This keeps
    # palette assignment deterministic even when bridge response order changes.
    targets.sort(key=lambda item: (item[1].get("type") != "Room", str(item[0])))
    from hue_party import active_light_ids
    claimed = active_light_ids()
    if room_id is None:
        for group_id, group in state["groups"].items():
            if (cfg.get("themeSync") or {}).get(group_id) is False:
                claimed.update(group.get("lights", []))
    sent, total, failures = 0, 0, 0
    failure_codes = set()
    for group_id, group in targets:
        member_ids = list(dict.fromkeys(group.get("lights", [])))
        owned_ids = [light_id for light_id in member_ids if light_id not in claimed]
        claimed.update(member_ids)
        light_resources = [state["lights"][light_id] for light_id in owned_ids
                           if light_id in state["lights"]]
        color_count = sum(bool(light.get("has_color")) for light in light_resources)
        use_scene = scene_rooms.get(group_id, scene_default) and color_count >= 2 and palette
        updates = []
        color_index = 0
        for light in light_resources:
            body = {"transitiontime": transition}
            if light.get("has_color"):
                light_hue, light_sat = (_hex_to_hs(palette[color_index % len(palette)])
                                       if use_scene else (hue, saturation))
                body.update(hue=light_hue, sat=light_sat)
                color_index += 1
            if "bri" in base_body and light.get("has_bri"):
                body["bri"] = base_body["bri"]
            if "on" in base_body:
                body["on"] = base_body["on"]
            # Transition alone does not change a light's state.
            if len(body) > 1:
                updates.append((light, body))
        if not updates:
            continue
        total += 1
        room_failed = False
        # A grouped write would overwrite lights already owned by another room.
        individual = use_scene or len(owned_ids) != len(member_ids) or not group.get("control_id")
        if individual:
            for light, body in updates:
                try:
                    client.put_light(light["api_id"], body, light)
                except HueError as error:
                    failure_codes.add(error.code)
                    room_failed = True
                    secure_log("theme sync: light %s in group %s failed" % (light["api_id"], group_id))
        else:
            # Uniform values may share a grouped write. Include only fields
            # supported by at least one member; white-only groups get no color.
            group_body = {}
            for _light, body in updates:
                group_body.update(body)
            try:
                client.put_group(group["control_id"], group_body)
            except HueError as error:
                failure_codes.add(error.code)
                room_failed = True
                secure_log("theme sync: group %s failed" % group_id)
        if room_failed:
            failures += 1
        else:
            sent += 1
    secure_log("theme sync: %d/%d group(s) via %s -> #%s" % (sent, total, client.api_version, color))
    if failures:
        code = next(iter(failure_codes)) if len(failure_codes) == 1 else "request"
        raise HueError("Theme sync partially completed: %d/%d group(s) succeeded" % (sent, total), code)
    return sent, total
