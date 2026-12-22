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
from hue_transport import DeadlineExceeded, operation_deadline

CAPTURE_SCALE = 0.05
CAPTURE_TIMEOUT = 2.0
FRAME_INTERVAL = 0.1
COLOR_SLEW = 4.0
DEFAULT_BRIGHTNESS = 0.7
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_SIDE = 4096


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


def vertical_zones(width, height, pixels, count):
    """Average the image into left-to-right vertical strips normalized to 0-1."""
    if not isinstance(count, int) or not 1 <= count <= 20:
        raise hue.HueError("Screen Sync requires between 1 and 20 color lights")
    colors = []
    for zone in range(count):
        start = zone * width // count
        end = (zone + 1) * width // count
        if start == end:
            colors.append((0.0, 0.0, 0.0))
            continue
        red = green = blue = 0
        for y in range(height):
            row = y * width * 3
            for offset in range(row + start * 3, row + end * 3, 3):
                red += pixels[offset]
                green += pixels[offset + 1]
                blue += pixels[offset + 2]
        total = height * (end - start) * 255
        colors.append((red / total, green / total, blue / total))
    return colors


def zone_colors(data, count):
    width, height, pixels = parse_ppm(data)
    return vertical_zones(width, height, pixels, count)


def map_channels(channels, ordered_ids):
    """Map each Entertainment channel to the screen zone of the lights it drives."""
    positions = {light_id: index for index, light_id in enumerate(ordered_ids)}
    mapping = []
    for channel_id, light_ids in channels:
        zones = list(dict.fromkeys(positions[light_id] for light_id in light_ids
                                   if light_id in positions))
        if not zones:
            raise hue.HueError("Invalid Entertainment channel layout", "response")
        mapping.append((channel_id, zones))
    return mapping


class ScreenCapture:
    """Capture the whole desktop as a small PPM through grim (Wayland)."""

    def __init__(self, command=None):
        executable = shutil.which("grim")
        if not executable:
            raise hue.HueError("Screen Sync requires grim (Wayland screenshot tool)")
        self.command = command or [executable, "-s", str(CAPTURE_SCALE), "-t", "ppm", "-"]

    def read(self):
        try:
            result = subprocess.run(self.command, capture_output=True,
                                    timeout=CAPTURE_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            raise hue.HueError("Screen capture timed out") from None
        except OSError:
            raise hue.HueError("Could not start screen capture with grim") from None
        if result.returncode != 0:
            raise hue.HueError("Screen capture failed")
        if len(result.stdout) > MAX_CAPTURE_BYTES:
            raise hue.HueError("Screen capture exceeded the size limit")
        return result.stdout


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
        self.channel_zones = []
        self.last_settings = 0.0
        resources = self.client._v2_data()
        state = self.client._normalize_v2(resources)
        self.area, self.channels, self.lights = choose_area(resources, state, room_id)
        self.original_colors = starting_colors(self.channels, self.lights)
        self.smoother = ColorSmoother(self.original_colors, rate_limit=COLOR_SLEW)
        self.started = None
        self.group = dict(state["groups"][room_id], id=room_id)
        if any(item.get("type") == "entertainment_configuration" and item.get("status") == "active"
               for item in resources):
            raise hue.HueError("Another Hue Entertainment stream is active; stop it first")
        try:
            self.reload_settings()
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

    def reload_settings(self):
        from hue_party import ordered_ids
        self.settings = hue.read_theme_config()
        options = self.settings.get("screenOptions", {}).get(self.room_id, {})
        brightness = options.get("brightness", DEFAULT_BRIGHTNESS) if isinstance(options, dict) else DEFAULT_BRIGHTNESS
        if isinstance(brightness, bool) or not isinstance(brightness, (int, float)) or not math.isfinite(brightness):
            brightness = DEFAULT_BRIGHTNESS
        self.brightness = max(0.1, min(1.0, float(brightness)))
        self.settings_stamp = self.config_stamp()
        self.zone_ids = [key for key in ordered_ids(self.group, self.settings) if key in self.lights]
        self.zone_ids += [key for key in self.lights if key not in self.zone_ids]
        self.channel_zones = map_channels(self.channels, self.zone_ids)

    @staticmethod
    def config_stamp():
        try:
            return hue.CONFIG_FILE.stat().st_mtime_ns
        except OSError:
            return None

    def screen_colors(self, data):
        zones = zone_colors(data, len(self.zone_ids))
        targets = []
        for channel_id, indexes in self.channel_zones:
            red = green = blue = 0.0
            for index in indexes:
                light = self.lights[self.zone_ids[index]]
                state = light.get("state", {})
                if not state.get("on", True) or not state.get("reachable", True):
                    continue
                red += zones[index][0]
                green += zones[index][1]
                blue += zones[index][2]
            count = len(indexes) or 1
            targets.append((channel_id, red / count * self.brightness,
                            green / count * self.brightness, blue / count * self.brightness))
        return targets

    def frame(self):
        now = time.monotonic()
        if now - self.last_settings >= 1 or self.config_stamp() != self.settings_stamp:
            self.reload_settings()
            self.last_settings = now
        data = self.capture.read()
        colors = self.smoother.render(self.screen_colors(data), now)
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
