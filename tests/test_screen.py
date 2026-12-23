"""Screen capture decoding, zone mapping, and Entertainment stream lifecycle."""
import json
import math
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import hue_client as hue
import hue_screen as screen
import test_hue_client as fixtures

AREA = '11111111-2222-4333-8444-555555555555'


def resources():
    items = []
    for index, (light_id, key) in enumerate((('1', 'aaaa'), ('2', 'bbbb'))):
        device = f'{key}{index}' + '-' * 28
        items.append({
            'id': f'{key}{index}-1111-4111-8111-111111111111', 'id_v1': f'/lights/{light_id}',
            'type': 'light', 'owner': {'rid': device, 'rtype': 'device'},
            'metadata': {'name': f'Bulb {light_id}'}, 'on': {'on': True},
            'dimming': {'brightness': 100.0},
            'color': {'xy': {'x': 0.3, 'y': 0.4}, 'gamut': {
                'red': {'x': 0.7, 'y': 0.3}, 'green': {'x': 0.17, 'y': 0.7},
                'blue': {'x': 0.15, 'y': 0.06}}},
        })
        items.append({
            'id': f'{key}{index}-2222-4222-8222-222222222222', 'type': 'entertainment',
            'owner': {'rid': device, 'rtype': 'device'},
        })
    items.extend([
        {'id': '33333333-3333-4333-8333-333333333333', 'id_v1': '/groups/4',
         'type': 'room', 'metadata': {'name': 'Office'},
         'children': [{'rid': item['owner']['rid'], 'rtype': 'device'}
                      for item in items if item['type'] == 'light'],
         'services': [{'rid': '44444444-4444-4444-8444-444444444444', 'rtype': 'grouped_light'}]},
        {'id': '44444444-4444-4444-8444-444444444444', 'type': 'grouped_light',
         'on': {'on': True}},
        {'id': AREA, 'type': 'entertainment_configuration', 'status': 'inactive',
         'channels': [
             {'channel_id': 0, 'members': [{'service': {'rid': items[1]['id']}}]},
             {'channel_id': 1, 'members': [{'service': {'rid': items[3]['id']}}]},
         ]},
    ])
    return items


def ppm(width, height, pixels, header=b'P6'):
    return header + b'\n%d %d\n255\n' % (width, height) + bytes(pixels)


class ImageTests(unittest.TestCase):
    def test_spatial_positions_sample_left_center_and_right_zones(self):
        row = [255, 0, 0] * 10 + [0, 0, 255] * 10
        image = ppm(20, 10, row * 10)
        left = {'x': screen.SCREEN_X0, 'y': 0.4}
        right = {'x': screen.SCREEN_X1, 'y': 0.4}
        center = {'x': 0.5, 'y': 0.4}
        self.assertEqual(screen.sample_colors(image, [left]), [(1.0, 0.0, 0.0)])
        self.assertEqual(screen.sample_colors(image, [right]), [(0.0, 0.0, 1.0)])
        self.assertEqual(screen.sample_colors(image, [center]), [(0.5, 0.0, 0.5)])

    def test_positions_pick_top_and_bottom_screen_regions(self):
        top = [255, 0, 0] * 20
        bottom = [0, 255, 0] * 20
        image = ppm(20, 10, (top * 5 + bottom * 5))
        upper = {'x': 0.5, 'y': screen.SCREEN_Y0}
        lower = {'x': 0.5, 'y': screen.SCREEN_Y1}
        self.assertEqual(screen.sample_colors(image, [upper]), [(1.0, 0.0, 0.0)])
        self.assertEqual(screen.sample_colors(image, [lower]), [(0.0, 1.0, 0.0)])

    def test_room_positions_sample_horizontal_vertical_and_depth(self):
        columns = [255, 0, 0] * 10 + [0, 0, 255] * 10
        image = ppm(20, 10, columns * 10)
        left = (screen.SCREEN_X0, 0.0, 0.5)
        right = (screen.SCREEN_X1, 0.0, 0.5)
        self.assertEqual(screen.spatial_colors_room(*screen.parse_ppm(image), [left]), [(1.0, 0.0, 0.0)])
        self.assertEqual(screen.spatial_colors_room(*screen.parse_ppm(image), [right]), [(0.0, 0.0, 1.0)])
        # Farther from the screen blends toward the whole-screen average.
        far = screen.spatial_colors_room(*screen.parse_ppm(image), [(screen.SCREEN_X0, 1.0, 0.5)])[0]
        self.assertAlmostEqual(far[0], 1.0 - screen.DEPTH_BLEND * 0.5)
        self.assertAlmostEqual(far[2], screen.DEPTH_BLEND * 0.5)
        near = screen.spatial_colors_room(*screen.parse_ppm(image), [(screen.SCREEN_X0, 0.0, 0.5)])[0]
        self.assertEqual(near, (1.0, 0.0, 0.0))
        # Height follows the screen drawn in ScreenMap.qml: z 0.75 is the top,
        # z 0.25 the bottom, and beyond those clamps to the edge rows.
        rows = [255, 0, 0] * 20
        image = ppm(20, 10, rows * 5 + [0, 255, 0] * 20 * 5)
        top = screen.spatial_colors_room(*screen.parse_ppm(image), [(0.5, 0.0, screen.SCREEN_Z1)])[0]
        bottom = screen.spatial_colors_room(*screen.parse_ppm(image), [(0.5, 0.0, screen.SCREEN_Z0)])[0]
        self.assertEqual(top, (1.0, 0.0, 0.0))
        self.assertEqual(bottom, (0.0, 1.0, 0.0))
        # Above or below the screen still picks the edge row, blended with ambient.
        above = screen.spatial_colors_room(*screen.parse_ppm(image), [(0.5, 0.0, 1.0)])[0]
        below = screen.spatial_colors_room(*screen.parse_ppm(image), [(0.5, 0.0, 0.0)])[0]
        self.assertGreater(above[0], above[1])
        self.assertGreater(below[1], below[0])
        middle = screen.spatial_colors_room(*screen.parse_ppm(image), [(0.5, 0.0, 0.5)])[0]
        self.assertAlmostEqual(middle[0], 0.5)
        self.assertAlmostEqual(middle[1], 0.5)

    def test_far_lights_blend_toward_the_whole_screen_average(self):
        row = [255, 0, 0] * 10 + [0, 0, 255] * 10
        image = ppm(20, 10, row * 10)
        position = {'x': 1.0, 'y': 0.95}
        screen_x = (position['x'] - screen.SCREEN_X0) / (screen.SCREEN_X1 - screen.SCREEN_X0)
        screen_y = (position['y'] - screen.SCREEN_Y0) / (screen.SCREEN_Y1 - screen.SCREEN_Y0)
        outside = math.hypot(max(0.0, -screen_x, screen_x - 1.0),
                             max(0.0, -screen_y, screen_y - 1.0))
        blend = min(screen.AMBIENT_MAX, outside * screen.AMBIENT_BLEND)
        red, green, blue = screen.sample_colors(image, [position])[0]
        self.assertAlmostEqual(red, 0.5 * blend)
        self.assertAlmostEqual(green, 0.0)
        self.assertAlmostEqual(blue, (1.0 - blend) + 0.5 * blend)
        self.assertGreater(blue, red)

    def test_default_positions_spread_lights_left_to_right_at_screen_center(self):
        self.assertEqual(screen.default_positions(['1']), {'1': (0.5, 0.4)})
        self.assertEqual(screen.default_positions(['1', '2', '3']),
                         {'1': (screen.SCREEN_X0, 0.4), '2': (0.5, 0.4), '3': (screen.SCREEN_X1, 0.4)})

    def test_header_comments_whitespace_and_extra_whitespace_are_accepted(self):
        image = b'P6\n# grim fixture\n2 1\n# maxval\n255\r\n' + bytes([255, 0, 0, 0, 255, 0])
        self.assertEqual(screen.sample_colors(image, [{'x': 0.5, 'y': 0.4}]), [(0.5, 0.5, 0.0)])

    def test_invalid_images_and_positions_are_rejected(self):
        for bad in (b'P3\n2 1\n255\n0 0 0', b'P6\n2 1\n65535\n' + b'\0' * 12,
                    b'P6\n2 1\n255\n\0\0', b'P6\n0 1\n255\n',
                    b'P6\n2000 2000\n255\n', b'', b'P6\n2 1\n255\n' + b'\0' * (screen.MAX_CAPTURE_BYTES + 1)):
            with self.subTest(bad=bad[:12]), self.assertRaises(hue.HueError):
                screen.parse_ppm(bad)
        image = ppm(1, 1, [0, 0, 0])
        for positions in ([], [{'x': 0.5, 'y': 0.4}] * (screen.MAX_POSITIONED_LIGHTS + 1),
                          [{'x': -0.1, 'y': 0.5}], [{'x': 0.5, 'y': 1.1}],
                          [{'x': True, 'y': 0.5}], [{'x': float('nan'), 'y': 0.5}],
                          [{'x': 0.5, 'y': 0.4, 'z': 0.0}], [(0.5,)]):
            with self.subTest(positions=positions), self.assertRaises(hue.HueError):
                screen.sample_colors(image, positions)


class CaptureTests(unittest.TestCase):
    def capture_command(self, command):
        with mock.patch.object(screen.shutil, 'which', return_value='/usr/bin/grim'):
            return screen.ScreenCapture(command)

    def test_missing_grim_is_reported_before_starting_a_stream(self):
        with mock.patch.object(screen.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(hue.HueError, 'requires grim'):
                screen.ScreenCapture()

    def test_capture_reads_ppm_and_maps_process_failures(self):
        default_capture = self.capture_command(None)
        self.assertEqual(default_capture.command,
                         ['/usr/bin/grim', '-s', str(screen.CAPTURE_SCALE), '-t', 'ppm', '-'])
        image = ppm(1, 1, [0, 0, 0])
        capture = self.capture_command([sys.executable, '-c',
                                       f'import sys; sys.stdout.buffer.write({image!r})'])
        self.assertEqual(capture.read(), image)
        with tempfile.TemporaryDirectory() as directory:
            for command, message in (
                ([str(Path(directory) / 'missing')], 'Could not start'),
                ([sys.executable, '-c', 'raise SystemExit(1)'], 'capture failed'),
                ([sys.executable, '-c', 'import time; time.sleep(10)'], 'timed out'),
            ):
                capture = self.capture_command(command)
                with self.subTest(message=message), mock.patch.object(screen, 'CAPTURE_TIMEOUT', 0.5):
                    with self.assertRaisesRegex(hue.HueError, message):
                        capture.read()

    def test_capture_rejects_excess_output_while_process_is_running(self):
        capture = self.capture_command([
            sys.executable, '-c',
            'import sys, time; sys.stdout.write("x" * 65); sys.stdout.flush(); time.sleep(10)',
        ])
        with mock.patch.object(screen, 'MAX_CAPTURE_BYTES', 64):
            with self.assertRaisesRegex(hue.HueError, 'size limit'):
                capture.read()


class ScreenOptionsTests(unittest.TestCase):
    def test_brightness_options_validate_and_clamp(self):
        from test_party import cli
        import hue_party as party
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            with mock.patch.object(hue, 'CONFIG_FILE', path), \
                 mock.patch.object(cli, 'CONFIG_FILE', path), \
                 mock.patch.object(party, 'DIRECTORY', Path(directory)):
                hue.write_json_secure(path, {'scene': True, 'screenOptions': {}})
                options = {'brightness': 0.45, 'positions': {'1': {'x': 0.25, 'y': 0.8}}}
                cli.main(['hue-api.py', 'write-screen-options', 'room', json.dumps(options)])
                expected = {'scene': True, 'screenOptions': {'room': options}}
                self.assertEqual(hue.read_theme_config(), expected)
                room_options = {'brightness': 0.45,
                                'positions': {'1': {'x': 0.25, 'y': 0.8, 'z': 0.6}}}
                cli.main(['hue-api.py', 'write-screen-options', 'room', json.dumps(room_options)])
                expected = {'scene': True, 'screenOptions': {'room': room_options}}
                self.assertEqual(hue.read_theme_config(), expected)
                too_many = {str(index): {'x': 0.5, 'y': 0.5} for index in range(65)}
                for invalid in ({'brightness': 0.05}, {'brightness': 1.1}, {'brightness': True},
                                {'brightness': float('nan')}, {'brightness': 0.5, 'other': 1}, {'unknown': 1},
                                {'positions': []}, {'positions': {'bad/id': {'x': 0.5, 'y': 0.5}}},
                                {'positions': {'1': {'x': 1.1, 'y': 0.5}}},
                                {'positions': {'1': {'x': 0.5, 'y': -0.1}}},
                                {'positions': {'1': {'x': True, 'y': 0.5}}},
                                {'positions': {'1': {'x': float('nan'), 'y': 0.5}}},
                                {'positions': {'1': {'x': 0.5}}},
                                {'positions': {'1': {'x': 0.5, 'y': 0.5, 'z': 1.1}}},
                                {'positions': {'1': {'x': 0.5, 'y': 0.5, 'z': True}}},
                                {'positions': {'1': {'x': 0.5, 'z': 0.5}}},
                                {'positions': too_many}):
                    with self.subTest(invalid=invalid), self.assertRaises(hue.HueError):
                        cli.main(['hue-api.py', 'write-screen-options', 'room', json.dumps(invalid)])
                    self.assertEqual(hue.read_theme_config(), expected)
                hue.write_json_secure(path, {'screenOptions': {'room': {'brightness': 2}}})
                with self.assertRaises(hue.HueError):
                    hue.read_theme_config()


class BridgeLayoutTests(unittest.TestCase):
    class TrackedList(list):
        reads = 0

        def __iter__(self):
            self.reads += 1
            return super().__iter__()

    def setUp(self):
        self.resources = resources()
        self.area = self.resources[-1]
        self.first, self.second = self.area['channels']
        self.first['position'] = {'x': 0.5, 'y': 1.0, 'z': 0.0}
        self.state = hue.HueClient(fixtures.HueClientTests().creds())._normalize_v2(self.resources)

    def test_preview_checks_array_limits_before_reading_entries(self):
        channels = self.TrackedList([self.first] * 21)
        members = self.TrackedList(self.first['members'] * (hue._MAX_GROUP_MEMBERS + 1))
        cases = [('channels', channels, channels),
                 ('members', [dict(self.first, members=members), self.second], members)]
        for name, oversized, tracked in cases:
            with self.subTest(oversized=name):
                candidate = dict(self.area, id='other-area', channels=oversized)
                layouts = screen.bridge_room_layouts(
                    [*self.resources[:-1], candidate, self.area], self.state)
                self.assertEqual(layouts, {'4': {'1': {'x': 0.75, 'y': 0.0, 'z': 0.5}}})
                self.assertEqual(tracked.reads, 0)

    def test_room_and_zone_previews_read_shared_area_members_only_once(self):
        self.first['members'] = members = self.TrackedList(self.first['members'])
        self.state['groups']['5'] = dict(self.state['groups']['4'], type='Zone')
        layouts = screen.bridge_room_layouts(self.resources, self.state)
        expected = {'1': {'x': 0.75, 'y': 0.0, 'z': 0.5}}
        self.assertEqual(layouts, {'4': expected, '5': expected})
        self.assertEqual(members.reads, 1)


class ScreenLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.bridge_ip = '192.0.2.10'
        self.client._v2_data.return_value = resources()
        normalized = hue.HueClient(fixtures.HueClientTests().creds())._normalize_v2(resources())
        self.client._normalize_v2.return_value = normalized
        self.capture = mock.Mock()
        self.capture.read.return_value = ppm(4, 1, [255, 0, 0, 255, 0, 0, 0, 0, 255, 0, 0, 255])
        self.transport = mock.Mock()
        self.settings = {'screenOptions': {'4': {'brightness': 0.5}}}
        patches = [mock.patch.object(hue, 'read_json', return_value={}),
                   mock.patch.object(hue, 'HueClient', return_value=self.client),
                   mock.patch.object(hue, 'read_theme_config', side_effect=lambda: self.settings),
                   mock.patch.object(screen, 'entertainment_credentials',
                       return_value=(fixtures.HueClientTests().creds(), '0123456789abcdef' * 2)),
                   mock.patch.object(screen, 'ScreenCapture', return_value=self.capture),
                   mock.patch.object(screen, 'Dtls', return_value=self.transport)]
        self.patches = patches
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_start_frame_and_idempotent_stop_stream_zone_colors(self):
        session = screen.ScreenSession('4')
        self.client._request.assert_called_once_with('PUT', session.path, {'action': 'start'})
        self.client.reset_mock()
        base = screen.time.monotonic()
        session.started = base - 1
        packets = []
        for tick in range(1, 20):
            with mock.patch.object(screen.time, 'monotonic', return_value=base + tick * 0.2):
                session.frame()
            packets.append(self.transport.send.call_args.args[0])
        self.client._request.assert_not_called()
        self.client._v2_data.assert_not_called()
        last = packets[-1]
        self.assertEqual(last[:9], b'HueStream')
        first = struct.unpack('!BHHH', last[52:59])
        second = struct.unpack('!BHHH', last[59:66])
        self.assertEqual(first[0], 0)
        self.assertEqual(second[0], 1)
        self.assertAlmostEqual(first[1] / 65535, 0.5, delta=0.02)
        self.assertAlmostEqual(first[2], 0, delta=100)
        self.assertAlmostEqual(first[3], 0, delta=100)
        self.assertAlmostEqual(second[3] / 65535, 0.5, delta=0.02)
        session.close()
        session.close()
        self.transport.close.assert_called_once()
        self.client._request.assert_called_once_with('PUT', session.path, {'action': 'stop'})

    def test_off_and_unreachable_bulbs_stay_dark_in_their_zones(self):
        state = self.client._normalize_v2.return_value['lights']['1']['state']
        for property_name in ('on', 'reachable'):
            with self.subTest(property_name=property_name), mock.patch.dict(state, {property_name: False}):
                with closing(screen.ScreenSession('4')) as session:
                    targets = session.screen_colors(self.capture.read())
                    self.assertEqual(targets, [(0, 0.0, 0.0, 0.0), (1, 0.0, 0.0, 0.5)])

    def test_shared_channel_stays_dark_from_first_frame_when_any_light_is_unavailable(self):
        resources = self.client._v2_data.return_value
        area = next(item for item in resources if item.get('type') == 'entertainment_configuration')
        first, second = area['channels']
        first['members'].extend(second['members'])
        area['channels'] = [first]
        state = self.client._normalize_v2.return_value['lights']['2']['state']

        with closing(screen.ScreenSession('4')) as session:
            self.assertEqual(session.screen_colors(self.capture.read()), [(0, 0.25, 0.0, 0.25)])

        for property_name in ('on', 'reachable'):
            with self.subTest(property_name=property_name), mock.patch.dict(state, {property_name: False}):
                with closing(screen.ScreenSession('4')) as session:
                    for elapsed in (0.01, 1.0):
                        with mock.patch.object(screen.time, 'monotonic', return_value=session.started + elapsed):
                            session.frame()
                        packet = self.transport.send.call_args.args[0]
                        self.assertEqual(struct.unpack('!BHHH', packet[52:]), (0, 0, 0, 0))

    def test_saved_light_order_remaps_zones_at_start_and_reload(self):
        self.settings = {'partyOrder': {'4': ['2', '1']},
                         'screenOptions': {'4': {'brightness': 0.5}}}
        session = screen.ScreenSession('4')
        targets = session.screen_colors(self.capture.read())
        self.assertAlmostEqual(targets[0][1], 0.0)  # Channel 0 now shows the right zone (blue).
        self.assertAlmostEqual(targets[0][3], 0.5)
        self.assertAlmostEqual(targets[1][1], 0.5)
        session.close()

    def test_saved_positions_override_party_order_and_reload_live(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text('{}')
            with mock.patch.object(hue, 'CONFIG_FILE', path):
                self.settings = {'screenOptions': {'4': {
                    'brightness': 0.5,
                    'positions': {'1': {'x': 0.78, 'y': 0.4},
                                  '2': {'x': 0.22, 'y': 0.4}}}}}
                session = screen.ScreenSession('4')
                targets = session.screen_colors(self.capture.read())
                self.assertAlmostEqual(targets[0][3], 0.5)  # Channel 0 now uses the right zone (blue).
                self.assertAlmostEqual(targets[0][1], 0.0)
                self.assertAlmostEqual(targets[1][1], 0.5)
                session.last_settings = screen.time.monotonic()
                session.started = session.last_settings - 1
                self.settings = {'screenOptions': {'4': {
                    'brightness': 0.5,
                    'positions': {'1': {'x': 0.22, 'y': 0.4},
                                  '2': {'x': 0.78, 'y': 0.4}}}}}
                path.write_text('{"changed":true}')
                session.frame()
                targets = session.screen_colors(self.capture.read())
                self.assertAlmostEqual(targets[0][1], 0.5)
                self.assertAlmostEqual(targets[0][3], 0.0)
                session.close()

    def test_bridge_3d_layout_maps_to_light_ids_and_saved_room_positions_win(self):
        items = self.client._v2_data.return_value
        for item in items:
            if item.get('type') == 'entertainment_configuration':
                item['channels'][0]['position'] = {'x': 0.56, 'y': 1.0, 'z': 0.0}
                item['channels'][1]['position'] = {'x': -0.56, 'y': 1.0, 'z': 1.0}
        session = screen.ScreenSession('4')
        layouts = screen.bridge_room_layouts(items, self.client._normalize_v2.return_value)
        self.assertEqual(session.bridge_positions, layouts['4'])
        self.assertEqual(layouts['4']['1'], {'x': 0.78, 'y': 0.0, 'z': 0.5})
        self.assertEqual(session.screen_colors(self.capture.read())[0], (0, 0.0, 0.0, 0.5))
        self.assertEqual(screen.bridge_room_position(1.0, 1.0, 0.0), (1.0, 0.0, 0.5))
        self.assertEqual(screen.bridge_room_position(-1.0, -1.0, 1.0), (0.0, 1.0, 1.0))
        session.close()
        self.settings = {'screenOptions': {'4': {
            'brightness': 0.5,
            'positions': {'1': {'x': 0.22, 'y': 0.0, 'z': 0.5},
                          '2': {'x': 0.78, 'y': 0.0, 'z': 0.5}}}}}
        session = screen.ScreenSession('4')
        targets = session.screen_colors(self.capture.read())
        self.assertEqual(targets, [(0, 0.5, 0.0, 0.0), (1, 0.0, 0.0, 0.5)])
        session.close()

    def test_shared_channel_bridge_position_applies_to_every_member(self):
        items = self.client._v2_data.return_value
        area = next(item for item in items if item['type'] == 'entertainment_configuration')
        first, second = area['channels']
        first['position'] = {'x': -0.56, 'y': 1.0, 'z': 0.0}
        first['members'].extend(second['members'])
        area['channels'] = [first]
        for members in (first['members'], list(reversed(first['members']))):
            first['members'] = members
            with closing(screen.ScreenSession('4')) as session:
                self.assertEqual(session.bridge_positions['1'], session.bridge_positions['2'])
                _, red, green, blue = session.screen_colors(self.capture.read())[0]
                self.assertAlmostEqual(red, 0.5)
                self.assertAlmostEqual(green, 0)
                self.assertAlmostEqual(blue, 0)

    def test_unedited_legacy_positions_keep_sampling_the_same_screen_region(self):
        rows = [255, 0, 0] * 1600 + [0, 255, 0] * 1600 + [0, 0, 255] * 1600
        image = ppm(40, 120, rows)
        for y in (0.62, 0.621):
            self.settings['screenOptions']['4']['positions'] = {
                '1': {'x': 0.5, 'y': y},
                '2': {'x': 0.5, 'y': 0.0, 'z': 0.5},
            }
            with self.subTest(y=y), closing(screen.ScreenSession('4')) as session:
                _, red, green, blue = session.screen_colors(image)[0]
                self.assertLess(red, 0.001)
                self.assertLess(green, 0.001)
                self.assertGreater(blue, 0.499)

    def test_handshake_failure_stops_area_and_invalid_brightness_falls_back(self):
        self.settings = {'screenOptions': {'4': {'brightness': 9}}}
        with mock.patch.object(screen, 'Dtls', side_effect=hue.HueError('DTLS failed')):
            with self.assertRaises(hue.HueError):
                screen.ScreenSession('4')
        self.assertEqual([call.args[2]['action'] for call in self.client._request.call_args_list],
                         ['start', 'stop'])
        session = screen.ScreenSession('4')
        self.assertEqual(session.brightness, 1.0)
        session.close()

    def test_capture_setup_failure_does_not_start_or_stop_the_area(self):
        with mock.patch.object(screen, 'ScreenCapture', side_effect=hue.HueError('requires grim')):
            with self.assertRaisesRegex(hue.HueError, 'requires grim'):
                screen.ScreenSession('4')
        self.client._request.assert_not_called()

    def test_stream_failure_during_frame_close_releases_area_and_connection(self):
        session = screen.ScreenSession('4')
        self.client.reset_mock()
        self.capture.read.side_effect = hue.HueError('capture failed')
        with self.assertRaisesRegex(hue.HueError, 'capture failed'):
            session.frame()
        self.transport.send.assert_not_called()
        session.close()
        self.transport.close.assert_called_once()
        self.client._request.assert_called_once_with('PUT', session.path, {'action': 'stop'})

    def test_option_write_is_loaded_on_next_frame_without_waiting_one_second(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text('{}')
            with mock.patch.object(hue, 'CONFIG_FILE', path):
                session = screen.ScreenSession('4')
                session.last_settings = screen.time.monotonic()
                session.started = session.last_settings - 1
                self.settings = {'screenOptions': {'4': {'brightness': 0.25}}}
                path.write_text('{"changed":true}')
                session.frame()
                self.assertEqual(session.brightness, 0.25)
                session.close()
