"""Screen color sampling and Hue Entertainment rendering for Screen Sync."""
from __future__ import annotations

import math
import shutil
import subprocess
import time

import hue_client as hue
from hue_entertainment import entertainment_credentials
from hue_music import ColorSmoother, choose_area, starting_colors
from hue_stream import Dtls, encode_frame
from hue_transport import DeadlineExceeded, OutputLimitExceeded, operation_deadline, read_command_output

CAPTURE_SCALE = 0.05
CAPTURE_TIMEOUT = 2.0
FRAME_INTERVAL = 0.1
COLOR_SLEW = 1.0
SCREEN_MAX_ELAPSED = 0.6
DEFAULT_BRIGHTNESS = 0.7
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_SIDE = 4096
MAX_POSITIONED_LIGHTS = 64
# Normalized map rectangle occupied by the screen, shared with ScreenMap.qml.
SCREEN_X0 = 0.22
SCREEN_X1 = 0.78
SCREEN_Y0 = 0.18
SCREEN_Y1 = 0.62
# Room height span of the screen on the front wall (shared with ScreenMap.qml).
SCREEN_Z0 = 0.25
SCREEN_Z1 = 0.75
ZONE_HALF = 0.08
AMBIENT_BLEND = 0.5
AMBIENT_MAX = 0.85
DEPTH_BLEND = 0.7


def _tokens(data, count):
    """Read PPM header tokens, skipping comments and arbitrary whitespace."""
    offset = 0
    tokens = []
    while len(tokens) < count:
        while offset < len(data) and data[offset] in b" \t\r\n":
            offset += 1
        if offset < len(data) and data[offset] == ord("#"):
            while offset < len(data) and data[offset] not in b"\r\n":
                offset += 1
            continue
        start = offset
        while offset < len(data) and data[offset] not in b" \t\r\n#":
            offset += 1
        if start == offset:
            raise hue.HueError("Screen capture returned an invalid image")
        tokens.append(bytes(data[start:offset]))
    return tokens, offset


def parse_ppm(data):
    """Parse a binary P6 PPM image with 8-bit channels."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_CAPTURE_BYTES:
        raise hue.HueError("Screen capture exceeded the size limit")
    tokens, offset = _tokens(data, 4)
    if tokens[0] != b"P6":
        raise hue.HueError("Screen capture returned an unsupported image format")
    try:
        width, height, maximum = (int(token) for token in tokens[1:])
    except ValueError:
        raise hue.HueError("Screen capture returned an invalid image header") from None
    if not (1 <= width <= MAX_IMAGE_SIDE and 1 <= height <= MAX_IMAGE_SIDE and
            width * height <= MAX_CAPTURE_BYTES // 3 and maximum == 255):
        raise hue.HueError("Screen capture returned an invalid image size")
    if offset >= len(data) or data[offset] not in b" \t\r\n":
        raise hue.HueError("Screen capture returned an invalid image header")
    offset += 1
    if data[offset - 1] == ord("\r") and offset < len(data) and data[offset] == ord("\n"):
        offset += 1
    pixels = data[offset:]
    if len(pixels) != width * height * 3:
        raise hue.HueError("Screen capture returned an incomplete image")
    return width, height, pixels


def default_positions(light_ids):
    """Place unconfigured lights left-to-right across the screen center."""
    ids = list(light_ids)
    count = len(ids)
    middle = (SCREEN_Y0 + SCREEN_Y1) / 2
    if count == 1:
        return {ids[0]: (0.5, middle)}
    return {light_id: (SCREEN_X0 + index / (count - 1) * (SCREEN_X1 - SCREEN_X0), middle)
            for index, light_id in enumerate(ids)}


def _saved_position(value):
    if not isinstance(value, dict) or set(value) != {"x", "y"}:
        return None
    x, y = value["x"], value["y"]
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or
           not math.isfinite(item) or not 0.0 <= item <= 1.0 for item in (x, y)):
        return None
    return float(x), float(y)


def _legacy_room_position(x, y):
    """Convert a legacy 2D map position to local room coordinates."""
    if y <= SCREEN_Y1:
        depth = 0.0
        z = 1.0 - max(0.0, min(1.0, (y - SCREEN_Y0) / (SCREEN_Y1 - SCREEN_Y0)))
    else:
        z = 0.5
        depth = (y - SCREEN_Y1) / (1.0 - SCREEN_Y1)
    return x, max(0.0, min(1.0, depth)), max(0.0, min(1.0, z))


def _room_position(value):
    """Read a saved position: 3D room {x,y,z} or legacy 2D {x,y}."""
    if not isinstance(value, dict):
        return None
    keys = set(value)
    if keys == {"x", "y"}:
        parsed = _saved_position(value)
        return _legacy_room_position(*parsed) if parsed else None
    if keys != {"x", "y", "z"}:
        return None
    coords = value["x"], value["y"], value["z"]
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or
           not math.isfinite(item) or not 0.0 <= item <= 1.0 for item in coords):
        return None
    return tuple(float(item) for item in coords)


def bridge_room_position(x, y, z):
    """Convert Hue bridge entertainment coordinates to local room coordinates.

    Bridge: x left(-1)..right(+1), y rear(-1)..front screen(+1), z floor(-1)..ceiling(+1).
    Local room: x 0..1 left..right, y 0 at screen..1 far, z 0 floor..1 ceiling.
    """
    return ((float(x) + 1.0) / 2.0, (1.0 - float(y)) / 2.0, (float(z) + 1.0) / 2.0)


def _box_average(pixels, width, height, start_x, end_x, start_y, end_y):
    red = green = blue = 0
    for y in range(start_y, end_y):
        row = y * width * 3
        for offset in range(row + start_x * 3, row + end_x * 3, 3):
            red += pixels[offset]
            green += pixels[offset + 1]
            blue += pixels[offset + 2]
    total = (end_x - start_x) * (end_y - start_y) * 255
    return red / total, green / total, blue / total


def _zone_average(pixels, width, height, x, y):
    x = max(0.0, min(1.0, x))
    y = max(0.0, min(1.0, y))
    start_x = max(0, min(width - 1, math.floor((x - ZONE_HALF) * width)))
    end_x = max(start_x + 1, min(width, math.ceil((x + ZONE_HALF) * width)))
    start_y = max(0, min(height - 1, math.floor((y - ZONE_HALF) * height)))
    end_y = max(start_y + 1, min(height, math.ceil((y + ZONE_HALF) * height)))
    return _box_average(pixels, width, height, start_x, end_x, start_y, end_y)


def spatial_colors(width, height, pixels, positions):
    """Sample each light's screen-relative map position, blending distant lights."""
    if not isinstance(positions, (list, tuple)) or not 1 <= len(positions) <= MAX_POSITIONED_LIGHTS:
        raise hue.HueError("Screen Sync requires between 1 and 64 positioned color lights")
    whole = _box_average(pixels, width, height, 0, width, 0, height)
    colors = []
    for position in positions:
        if isinstance(position, dict):
            position = _saved_position(position)
        if not isinstance(position, (list, tuple)) or len(position) != 2:
            raise hue.HueError("Invalid Screen Sync light position")
        x, y = position
        if any(isinstance(item, bool) or not isinstance(item, (int, float)) or
               not math.isfinite(item) or not 0.0 <= item <= 1.0 for item in (x, y)):
            raise hue.HueError("Invalid Screen Sync light position")
        screen_x = (x - SCREEN_X0) / (SCREEN_X1 - SCREEN_X0)
        screen_y = (y - SCREEN_Y0) / (SCREEN_Y1 - SCREEN_Y0)
        local = _zone_average(pixels, width, height, screen_x, screen_y)
        outside = math.hypot(max(0.0, -screen_x, screen_x - 1.0),
                             max(0.0, -screen_y, screen_y - 1.0))
        blend = min(AMBIENT_MAX, outside * AMBIENT_BLEND)
        colors.append(tuple(local[channel] * (1 - blend) + whole[channel] * blend
                            for channel in range(3)))
    return colors


def spatial_colors_room(width, height, pixels, positions):
    """Sample each light from local room coordinates (x, depth, height) in [0,1]^3."""
    if not isinstance(positions, (list, tuple)) or not 1 <= len(positions) <= MAX_POSITIONED_LIGHTS:
        raise hue.HueError("Screen Sync requires between 1 and 64 positioned color lights")
    whole = _box_average(pixels, width, height, 0, width, 0, height)
    colors = []
    for position in positions:
        if not isinstance(position, (list, tuple)) or len(position) != 3:
            raise hue.HueError("Invalid Screen Sync light position")
        x, depth, z = position
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or
               not math.isfinite(v) or not 0.0 <= v <= 1.0 for v in (x, depth, z)):
            raise hue.HueError("Invalid Screen Sync light position")
        # x picks the screen column, z the screen row (top of the room is the
        # top of the screen), so what the light shows follows its placement.
        # Depth does not pick a screen area: a light at the front wall mirrors
        # its spot, and farther back it fades toward the whole-room color.
        screen_x = (x - SCREEN_X0) / (SCREEN_X1 - SCREEN_X0)
        screen_y = (SCREEN_Z1 - z) / (SCREEN_Z1 - SCREEN_Z0)
        local = _zone_average(pixels, width, height, screen_x, screen_y)
        outside = max(0.0, -screen_x, screen_x - 1.0, -screen_y, screen_y - 1.0)
        blend = min(AMBIENT_MAX, outside * AMBIENT_BLEND + depth * DEPTH_BLEND)
        colors.append(tuple(local[c] * (1 - blend) + whole[c] * blend for c in range(3)))
    return colors


def sample_colors(data, positions):
    width, height, pixels = parse_ppm(data)
    return spatial_colors(width, height, pixels, positions)


INTENSITY_PRESETS = {
    # (saturation_boost, gamma, smoothing_sec, max_brightness_cap)
    "subtle":   (1.15, 1.0, 0.80, 0.55),
    "moderate": (1.35, 1.0, 0.60, 0.70),
    "intense":  (1.65, 0.95, 0.40, 0.85),
    "ultra":    (2.00, 0.90, 0.05, 1.00),
}


class ScreenCapture:
    """Capture the whole desktop as a small PPM through grim (Wayland)."""

    def __init__(self, command=None):
        executable = shutil.which("grim")
        if not executable:
            raise hue.HueError("Screen Sync requires grim (Wayland screenshot tool)")
        self.command = command or [executable, "-s", str(CAPTURE_SCALE), "-t", "ppm", "-"]

    def read(self):
        try:
            return read_command_output(self.command, timeout=CAPTURE_TIMEOUT,
                                       stdout_limit=MAX_CAPTURE_BYTES)
        except subprocess.TimeoutExpired:
            raise hue.HueError("Screen capture timed out") from None
        except OutputLimitExceeded:
            raise hue.HueError("Screen capture exceeded the size limit") from None
        except subprocess.CalledProcessError:
            raise hue.HueError("Screen capture failed") from None
        except OSError:
            raise hue.HueError("Could not start screen capture with grim") from None


class ScreenSession:
    """Stream the colors of the screen to one room's Entertainment Area."""

    def __init__(self, room_id):
        credentials, key = entertainment_credentials(hue.read_json(hue.CREDS_FILE, {}))
        self.client = hue.HueClient(credentials, api_version="v2")
        self.connection = self.capture = None
        self.activated = False
        # The start request may reach the bridge and still fail with a timeout,
        # so cleanup must attempt the matching stop even without a confirmation.
        self.start_attempted = False
        self.sequence = 0
        self.room_id = room_id
        self.settings = {}
        self.brightness = DEFAULT_BRIGHTNESS
        self.zone_ids = []
        self.positions_3d = {}      # bridge 3D positions {light_id: (x,y,z)}
        self.room_positions = {}    # local room positions {light_id: (x, depth, height)}
        self.bridge_resources = None
        self.last_settings = 0.0
        resources = self.client._v2_data()
        state = self.client._normalize_v2(resources)
        self.area, self.channels, self.lights = choose_area(resources, state, room_id)
        active_lights = {key for key, light in self.lights.items()
                         if light["state"].get("on") and light["state"].get("reachable", True)}
        # A stream frame sends one color for the entire channel, including
        # during the entry fade. Keep it dark if a member starts off or unreachable.
        self.dark_channels = {channel for channel, members in self.channels
                              if not active_lights.issuperset(members)}
        self.original_colors = [
            (channel, 0.0, 0.0, 0.0) if channel in self.dark_channels else (channel, red, green, blue)
            for channel, red, green, blue in starting_colors(self.channels, self.lights)
        ]
        self.smoother = ColorSmoother(self.original_colors, rate_limit=COLOR_SLEW,
                                      smooth_sec=0.5, max_elapsed=SCREEN_MAX_ELAPSED)
        self.started = None
        self.group = dict(state["groups"][room_id], id=room_id)
        if any(item.get("type") == "entertainment_configuration" and item.get("status") == "active"
               for item in resources):
            raise hue.HueError("Another Hue Entertainment stream is active; stop it first")
        try:
            self.reload_settings(resources)
            self.capture = ScreenCapture()
            self.start_attempted = True
            self.client._request("PUT", self.path, {"action": "start"})
            self.activated = True
            self.connection = Dtls(self.client.bridge_ip, credentials["username"], key)
            self.started = time.monotonic()
            self.last_settings = self.started
        except BaseException:
            self.close()
            raise

    @property
    def path(self):
        return "/entertainment_configuration/" + self.area["id"]

    def reload_settings(self, resources=None):
        from hue_party import ordered_ids
        if resources is not None:
            self.bridge_resources = resources
        self.settings = hue.read_theme_config()
        options = self.settings.get("screenOptions", {}).get(self.room_id, {})
        brightness = options.get("brightness", DEFAULT_BRIGHTNESS) if isinstance(options, dict) else DEFAULT_BRIGHTNESS
        if isinstance(brightness, bool) or not isinstance(brightness, (int, float)) or not math.isfinite(brightness):
            brightness = DEFAULT_BRIGHTNESS
        self.brightness = max(0.1, min(1.0, float(brightness)))
        self.settings_stamp = self.config_stamp()
        self.zone_ids = [key for key in ordered_ids(self.group, self.settings) if key in self.lights]
        self.zone_ids += [key for key in self.lights if key not in self.zone_ids]
        # Load 3D positions from Entertainment Area (bridge v2) once; the
        # bridge layout is only updated when the session restarts.
        self.positions_3d = self._load_bridge_positions(self.bridge_resources)
        
        # Local room positions (3D room view in ScreenMap.qml) win over the
        # read-only bridge layout from the Hue app. The bridge is never written.
        saved_positions = options.get("positions", {}) if isinstance(options, dict) else {}
        if not isinstance(saved_positions, dict):
            saved_positions = {}
        self.room_positions = {}
        for light_id in self.zone_ids:
            pos = _room_position(saved_positions.get(light_id))
            if pos is None and light_id in self.positions_3d:
                pos = bridge_room_position(*self.positions_3d[light_id])
            if pos is not None:
                self.room_positions[light_id] = pos
        
        # Apply intensity preset if set
        intensity = options.get("intensity", "moderate")
        preset = INTENSITY_PRESETS.get(intensity, INTENSITY_PRESETS["moderate"])
        self.saturation, self.gamma, self.smoothing, self.max_brightness = preset
        # Smooth screen changes over the preset time constant instead of the
        # short Music Sync one, so 4-5 captures per second blend into ramps.
        self.smoother.smooth_sec = self.smoothing
        self.smoother.rate_limit = COLOR_SLEW

    def _load_bridge_positions(self, resources=None):
        """Extract light 3D positions from bridge Entertainment Area channels.

        Channel members reference entertainment services; each service belongs to
        a device, and the device owns the light. Map both to the local light id.
        """
        positions = {}
        if resources is None:
            resources = self.client._v2_data()
        service_devices = {}
        lights_by_device = {}
        for item in resources:
            owner = item.get("owner") or {}
            device = str(owner.get("rid") or "") if owner.get("rtype") == "device" else ""
            if not device:
                continue
            if item.get("type") == "entertainment":
                service_devices[str(item.get("id") or "")] = device
            elif item.get("type") == "light":
                logical_id = hue._logical_id(item, "lights")
                if logical_id:
                    lights_by_device[device] = logical_id
        for item in resources:
            if item.get("type") != "entertainment_configuration":
                continue
            if item.get("id") != self.area["id"]:
                continue
            for ch in item.get("channels", []):
                members = ch.get("members") or []
                if not members:
                    continue
                service_rid = str((members[0].get("service") or {}).get("rid") or "")
                if not service_rid:
                    continue
                device = service_devices.get(service_rid)
                light_id = lights_by_device.get(device) if device else None
                if not light_id:
                    light_id = service_rid.split("/")[-1] if "/" in service_rid else service_rid
                if light_id not in self.lights:
                    continue
                pos = ch.get("position")
                if not isinstance(pos, dict) or not all(key in pos for key in ("x", "y", "z")):
                    continue
                x, y, z = pos["x"], pos["y"], pos["z"]
                if all(isinstance(v, (int, float)) and not isinstance(v, bool) and
                       math.isfinite(v) and -1.0 <= v <= 1.0 for v in (x, y, z)):
                    positions[light_id] = (float(x), float(y), float(z))
        return positions

    @staticmethod
    def config_stamp():
        try:
            return hue.CONFIG_FILE.stat().st_mtime_ns
        except OSError:
            return None

    def screen_colors(self, data):
        """Sample screen for each channel, averaging member lights."""
        defaults = default_positions(self.zone_ids)
        positions = []
        for light_id in self.zone_ids:
            if light_id in self.room_positions:
                positions.append(self.room_positions[light_id])
            else:
                x, y = defaults.get(light_id, (0.5, 0.4))
                positions.append(_legacy_room_position(x, y))
        sampled = spatial_colors_room(*parse_ppm(data), positions)
        by_light = dict(zip(self.zone_ids, sampled))
        targets = []
        for channel_id, light_ids in self.channels:
            if channel_id in self.dark_channels:
                targets.append((channel_id, 0.0, 0.0, 0.0))
                continue
            colors = [by_light[light_id] for light_id in light_ids]
            red = sum(color[0] for color in colors) / len(colors)
            green = sum(color[1] for color in colors) / len(colors)
            blue = sum(color[2] for color in colors) / len(colors)
            targets.append((channel_id, red * self.brightness,
                            green * self.brightness, blue * self.brightness))
        return targets

    def frame(self):
        now = time.monotonic()
        if now - self.last_settings >= 1 or self.config_stamp() != self.settings_stamp:
            self.reload_settings()
            self.last_settings = now
        data = self.capture.read()
        # Apply intensity preset color processing
        raw_colors = self.screen_colors(data)
        processed = []
        for ch, r, g, b in raw_colors:
            # Saturation boost: keep the brightest channel (the value) so the
            # brightness slider still scales the streamed color.
            if self.saturation != 1.0:
                maxc = max(r, g, b)
                if maxc > 0:
                    r = max(0.0, maxc - (maxc - r) * self.saturation)
                    g = max(0.0, maxc - (maxc - g) * self.saturation)
                    b = max(0.0, maxc - (maxc - b) * self.saturation)
            # Gamma
            if self.gamma != 1.0:
                r, g, b = r ** self.gamma, g ** self.gamma, b ** self.gamma
            processed.append((ch, r, g, b))
        colors = self.smoother.render(processed, now)
        entry = max(0, min(1, (now - self.started) / 0.4))
        entry = entry * entry * (3 - 2 * entry)
        original = {channel: (red, green, blue) for channel, red, green, blue in self.original_colors}
        colors = [(channel, *(old + (new - old) * entry for old, new in
                              zip(original[channel], (red, green, blue))))
                  for channel, red, green, blue in colors]
        self.connection.send(encode_frame(self.area["id"], self.sequence, colors))
        self.sequence = (self.sequence + 1) % 256

    def close(self):
        try:
            if self.connection:
                self.connection.close()
        finally:
            self.connection = None
            try:
                if self.activated or self.start_attempted:
                    try:
                        with operation_deadline(5):
                            self.client._request("PUT", self.path, {"action": "stop"})
                    except (hue.HueError, OSError, DeadlineExceeded):
                        pass  # The bridge may be gone; the area times out on its own.
                    finally:
                        self.activated = False
                        self.start_attempted = False
            finally:
                self.capture = None
