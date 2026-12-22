"""Screen capture decoding, zone mapping, and Entertainment stream lifecycle."""
import json
import struct
import sys
import tempfile
import unittest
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
    def test_vertical_zones_split_left_to_right_and_average_each_strip(self):
        image = ppm(4, 2, [255, 0, 0, 255, 0, 0, 0, 0, 255, 0, 0, 255] * 2)
        self.assertEqual(screen.zone_colors(image, 2), [(1.0, 0.0, 0.0), (0.0, 0.0, 1.0)])
        self.assertEqual(screen.zone_colors(image, 4),
                         [(1.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 0.0, 1.0)])

    def test_header_comments_whitespace_and_extra_whitespace_are_accepted(self):
        image = b'P6\n# grim fixture\n2 1\n# maxval\n255\r\n' + bytes([255, 0, 0, 0, 255, 0])
        self.assertEqual(screen.zone_colors(image, 1), [(0.5, 0.5, 0.0)])

    def test_invalid_images_are_rejected(self):
        for bad in (b'P3\n2 1\n255\n0 0 0', b'P6\n2 1\n65535\n' + b'\0' * 12,
                    b'P6\n2 1\n255\n\0\0', b'P6\n0 1\n255\n',
                    b'P6\n2000 2000\n255\n', b'', b'P6\n2 1\n255\n' + b'\0' * (screen.MAX_CAPTURE_BYTES + 1)):
            with self.subTest(bad=bad[:12]), self.assertRaises(hue.HueError):
                screen.parse_ppm(bad)
        with self.assertRaises(hue.HueError):
            screen.zone_colors(ppm(1, 1, [0, 0, 0]), 21)

    def test_channel_mapping_follows_saved_light_order_left_to_right(self):
        channels = [(0, ['1']), (1, ['2'])]
        self.assertEqual(screen.map_channels(channels, ['1', '2']), [(0, [0]), (1, [1])])
        self.assertEqual(screen.map_channels(channels, ['2', '1']), [(0, [1]), (1, [0])])
        self.assertEqual(screen.map_channels([(5, ['1', '2'])], ['2', '1']), [(5, [1, 0])])
        with self.assertRaises(hue.HueError):
            screen.map_channels([(0, ['missing'])], ['1'])


class CaptureTests(unittest.TestCase):
    def test_missing_grim_is_reported_before_starting_a_stream(self):
        with mock.patch.object(screen.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(hue.HueError, 'requires grim'):
                screen.ScreenCapture()

    def test_capture_reads_ppm_and_maps_process_failures(self):
        with mock.patch.object(screen.shutil, 'which', return_value='/usr/bin/grim'):
            capture = screen.ScreenCapture()
        result = mock.Mock(returncode=0, stdout=b'P6\n1 1\n255\n\0\0\0')
        with mock.patch.object(screen.subprocess, 'run', return_value=result) as run:
            self.assertEqual(capture.read(), result.stdout)
        self.assertIn('-t', run.call_args.args[0])
        self.assertIn('ppm', run.call_args.args[0])
        self.assertIn('-', run.call_args.args[0])
        for error, message in ((screen.subprocess.TimeoutExpired('grim', 1), 'timed out'),
                               (OSError('missing'), 'Could not start'),
                               (mock.Mock(returncode=1, stdout=b''), 'capture failed')):
            kwargs = {'side_effect': error} if isinstance(error, BaseException) else {'return_value': error}
            with self.subTest(message=message), mock.patch.object(screen.subprocess, 'run', **kwargs):
                with self.assertRaisesRegex(hue.HueError, message):
                    capture.read()
        with mock.patch.object(screen.subprocess, 'run',
                               return_value=mock.Mock(returncode=0, stdout=b'x' * (screen.MAX_CAPTURE_BYTES + 1))):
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
                cli.main(['hue-api.py', 'write-screen-options', 'room', json.dumps({'brightness': 0.45})])
                expected = {'scene': True, 'screenOptions': {'room': {'brightness': 0.45}}}
                self.assertEqual(hue.read_theme_config(), expected)
                for invalid in ({'brightness': 0.05}, {'brightness': 1.1}, {'brightness': True},
                                {'brightness': float('nan')}, {'brightness': 0.5, 'other': 1}, {'unknown': 1}):
                    with self.subTest(invalid=invalid), self.assertRaises(hue.HueError):
                        cli.main(['hue-api.py', 'write-screen-options', 'room', json.dumps(invalid)])
                    self.assertEqual(hue.read_theme_config(), expected)
                hue.write_json_secure(path, {'screenOptions': {'room': {'brightness': 2}}})
                with self.assertRaises(hue.HueError):
                    hue.read_theme_config()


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
        session = screen.ScreenSession('4')
        self.assertAlmostEqual(session.screen_colors(self.capture.read())[0][1], 0.5)
        session.lights['1']['state']['on'] = False
        self.assertEqual(session.screen_colors(self.capture.read())[0][1:], (0.0, 0.0, 0.0))
        session.close()

    def test_saved_light_order_remaps_zones_at_start_and_reload(self):
        self.settings = {'partyOrder': {'4': ['2', '1']},
                         'screenOptions': {'4': {'brightness': 0.5}}}
        session = screen.ScreenSession('4')
        targets = session.screen_colors(self.capture.read())
        self.assertAlmostEqual(targets[0][1], 0.0)  # Channel 0 now shows the right zone (blue).
        self.assertAlmostEqual(targets[0][3], 0.5)
        self.assertAlmostEqual(targets[1][1], 0.5)
        session.close()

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
