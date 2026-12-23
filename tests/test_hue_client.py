import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hue_client


V2_RESOURCES = [
    {
        "id": "11111111-1111-4111-8111-111111111111",
        "id_v1": "/lights/7",
        "type": "light",
        "owner": {"rid": "22222222-2222-4222-8222-222222222222", "rtype": "device"},
        "metadata": {"name": "Desk"},
        "on": {"on": True},
        "dimming": {"brightness": 50.0},
        "color_temperature": {
            "mirek": 250,
            "mirek_schema": {"mirek_minimum": 153, "mirek_maximum": 454},
        },
        "color": {
            "xy": {"x": 0.3, "y": 0.4},
            "gamut": {
                "red": {"x": 0.7, "y": 0.3},
                "green": {"x": 0.17, "y": 0.7},
                "blue": {"x": 0.15, "y": 0.06},
            },
        },
    },
    {
        "id": "33333333-3333-4333-8333-333333333333",
        "id_v1": "/groups/4",
        "type": "room",
        "metadata": {"name": "Office"},
        "children": [{"rid": "22222222-2222-4222-8222-222222222222", "rtype": "device"}],
        "services": [{"rid": "44444444-4444-4444-8444-444444444444", "rtype": "grouped_light"}],
    },
    {
        "id": "44444444-4444-4444-8444-444444444444",
        "type": "grouped_light",
        "on": {"on": True},
    },
]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class FakeOpener:
    def __init__(self, result):
        self.result = result
        self.request = None

    def open(self, request, timeout=0):
        self.request = request
        return FakeResponse(json.dumps(self.result).encode())


class HueClientTests(unittest.TestCase):
    def creds(self, version="v2"):
        return {
            "bridgeIp": "192.0.2.10",
            "bridgeId": "001788fffe123456",
            "username": "a" * 40,
            "apiVersion": version,
        }

    def test_invalid_credentials_fail_before_any_network_access(self):
        for changes in ({"bridgeIp": "999.1.1.1"}, {"bridgeId": "other.example"},
                        {"username": "key/../config"}):
            with self.subTest(changes=changes):
                with self.assertRaises(hue_client.HueError):
                    hue_client.HueClient(dict(self.creds(), **changes))

    def test_missing_api_version_remains_v1(self):
        self.assertEqual(hue_client.configured_api_version({}), "v1")

    def test_v2_snapshot_reads_resources_once_including_scenes_and_connectivity(self):
        client = hue_client.HueClient(self.creds())
        scene = {
            "type": "scene", "id": "55555555-5555-4555-8555-555555555555",
            "metadata": {"name": "Read"},
            "group": {"rid": V2_RESOURCES[1]["id"], "rtype": "room"},
            "status": {"active": "static"},
        }
        connectivity = {
            "type": "zigbee_connectivity", "status": "disconnected",
            "owner": V2_RESOURCES[0]["owner"],
        }
        client._v2_data = mock.Mock(return_value=V2_RESOURCES + [scene, connectivity])
        state = client.get_snapshot()
        client._v2_data.assert_called_once_with()
        self.assertFalse(state["lights"]["7"]["state"]["reachable"])
        self.assertEqual(state["groups"]["4"]["lights"], ["7"])
        self.assertTrue(state["scenes"][scene["id"]]["active"])

    def test_v2_light_fetch_joins_device_connectivity(self):
        client = hue_client.HueClient(self.creds())
        for status, reachable in (("connected", True), ("disconnected", False), ("connectivity_issue", False)):
            with self.subTest(status=status):
                client._v2_data = mock.Mock(return_value=V2_RESOURCES + [{
                    "type": "zigbee_connectivity", "status": status,
                    "owner": V2_RESOURCES[0]["owner"],
                }])
                self.assertEqual(client.get_lights()["7"]["state"]["reachable"], reachable)
                client._v2_data.assert_called_once_with()

    def test_paired_snapshot_includes_screen_layout_for_both_control_apis(self):
        service = {
            "id": "55555555-5555-4555-8555-555555555555",
            "type": "entertainment",
            "owner": V2_RESOURCES[0]["owner"],
        }
        area = {
            "id": "66666666-6666-4666-8666-666666666666",
            "type": "entertainment_configuration",
            "status": "active",
            "channels": [{
                "channel_id": 0,
                "members": [{"service": {"rid": service["id"]}}],
                "position": {"x": 0.5, "y": 0.5, "z": 0.0},
            }],
        }
        v1 = {
            "/lights": {"7": {"state": {"on": True, "hue": 0, "sat": 0}}},
            "/groups": {"4": {"type": "Room", "lights": ["7"]}},
            "/scenes": {},
        }
        for version in ("v1", "v2"):
            credentials = self.creds(version)
            credentials["entertainment"] = {"username": "b" * 40, "clientKey": "c" * 32,
                                            "bridgeId": credentials["bridgeId"]}
            client = hue_client.HueClient(credentials)
            client._request = mock.Mock(side_effect=lambda _method, path: v1[path])
            with self.subTest(version=version), mock.patch.object(
                hue_client.HueClient, "_v2_data", return_value=V2_RESOURCES + [service, area],
            ) as read:
                group = client.get_snapshot()["groups"]["4"]
                self.assertEqual(group["screen_positions"], {"7": {"x": 0.75, "y": 0.25, "z": 0.5}})
                read.assert_called_once_with()

    def test_v1_snapshot_does_not_repeat_group_reads(self):
        client = hue_client.HueClient(self.creds("v1"))
        responses = {
            "/lights": {"7": {"state": {"on": True}}},
            "/groups": {"4": {"type": "Room", "lights": ["7"], "state": {"any_on": True}, "action": {"scene": "abc"}}},
            "/scenes": {"abc": {"group": "4", "name": "Read"}},
        }
        client._request = mock.Mock(side_effect=lambda _method, path: responses[path])
        state = client.get_snapshot()
        self.assertEqual(client._request.call_args_list, [mock.call("GET", path) for path in responses])
        self.assertTrue(state["scenes"]["abc"]["active"])
        self.assertEqual(state["allControlId"], "0")

    def test_v2_snapshot_exposes_bridge_wide_group_service(self):
        client = hue_client.HueClient(self.creds())
        control_id = "66666666-6666-4666-8666-666666666666"
        client._v2_data = mock.Mock(return_value=V2_RESOURCES + [{
            "type": "grouped_light", "id": control_id,
            "owner": {"rid": "77777777-7777-4777-8777-777777777777", "rtype": "bridge_home"},
        }])
        self.assertEqual(client.get_snapshot()["allControlId"], control_id)

    def test_snapshot_failure_does_not_return_partial_results(self):
        client = hue_client.HueClient(self.creds("v1"))
        client._request = mock.Mock(side_effect=[{}, {}, hue_client.HueError("Unauthorized")])
        with self.assertRaises(hue_client.HueError):
            client.get_snapshot()

    def test_v2_snapshot_rejects_excess_resources_and_memberships(self):
        light, room, _grouped = V2_RESOURCES
        scene = {"type": "scene", "id": "scene", "group": {"rtype": "room", "rid": room["id"]}}
        lights = [dict(light, id_v1=f"/lights/{i}") for i in range(1, 193)]
        overlapping = [dict(room, id_v1=f"/groups/{i}") for i in range(1, 4)]
        for resources, limit in (
            ([{"type": "device"}] * 4097, "v2 resource count"),
            ([light] * 193, "light count"),
            ([room] * 32 + [dict(room, type="zone")] * 33, "group count"),
            ([scene] * 513, "scene count"),
            ([light, dict(room, children=room["children"] * 257)], "group membership"),
            (lights + overlapping, "total group membership"),
            ([dict(light, metadata={"name": "🌈" * 65})], "resource name length"),
        ):
            with self.subTest(limit=limit):
                client = hue_client.HueClient(self.creds())
                client._request = mock.Mock(return_value={"data": resources})
                with self.assertRaisesRegex(hue_client.HueError, limit) as raised:
                    client.get_snapshot()
                self.assertEqual(raised.exception.code, "response")

        client = hue_client.HueClient(self.creds())
        client._request = mock.Mock(return_value={"data": lights + overlapping[:2]})
        state = client.get_snapshot()
        self.assertEqual(len(state["lights"]), 192)
        self.assertEqual([len(room["lights"]) for room in state["groups"].values()], [192, 192])

        client._request.return_value = {"data": lights + overlapping}
        self.assertEqual(len(client.get_state()["groups"]), 3)
        client._create_scene = mock.Mock(return_value="scene")
        client.recall_scene = mock.Mock()
        self.assertEqual(client.apply_prebuilt_scene("Read", "1"), (1, 1))

    def test_master_write_deduplicates_ids_and_continues_after_failure(self):
        client = hue_client.HueClient(self.creds("v1"))
        client.put_light = mock.Mock(side_effect=[hue_client.HueError("Unreachable"), None])
        with self.assertRaisesRegex(hue_client.HueError, "1/2 lights"):
            client.put_all(["7", "7", "8"], {"on": False})
        self.assertEqual(client.put_light.call_args_list, [
            mock.call("7", {"on": False}), mock.call("8", {"on": False})])

    def test_master_write_validates_all_ids_before_writing(self):
        client = hue_client.HueClient(self.creds("v1"))
        client.put_light = mock.Mock()
        with self.assertRaises(hue_client.HueError):
            client.put_all(["7", "../../invalid"], {"on": True})
        client.put_light.assert_not_called()

    def test_v1_normalization_exposes_capabilities_for_shared_model(self):
        client = hue_client.HueClient(self.creds("v1"))
        lights = client._normalize_v1_lights({
            "7": {
                "state": {"on": True, "bri": 127, "hue": 100, "sat": 200, "ct": 250},
                "capabilities": {"control": {"ct": {"min": 160, "max": 450}}},
            }
        })
        self.assertTrue(lights["7"]["has_color"])
        self.assertTrue(lights["7"]["has_ct"])
        self.assertEqual(lights["7"]["ct_min"], 160)
        self.assertEqual(lights["7"]["api_id"], "7")

    def test_v2_normalization_preserves_v1_ids_and_v2_control_ids(self):
        client = hue_client.HueClient(self.creds())
        state = client._normalize_v2(V2_RESOURCES)
        light = state["lights"]["7"]
        room = state["groups"]["4"]
        self.assertEqual(light["api_id"], V2_RESOURCES[0]["id"])
        self.assertEqual(light["state"]["bri"], 127)
        self.assertTrue(light["state"]["reachable"])
        self.assertEqual(light["ct_max"], 454)
        self.assertEqual(room["lights"], ["7"])
        self.assertEqual(room["control_id"], V2_RESOURCES[2]["id"])
        self.assertTrue(room["state"]["all_on"])

    def test_v2_semantic_payload_conversion(self):
        client = hue_client.HueClient(self.creds())
        payload = client._v2_payload({"on": True, "bri": 127, "ct": 250, "transitiontime": 20})
        self.assertEqual(payload["on"], {"on": True})
        self.assertAlmostEqual(payload["dimming"]["brightness"], 50.0, delta=0.1)
        self.assertEqual(payload["color_temperature"], {"mirek": 250})
        self.assertEqual(payload["dynamics"], {"duration": 2000})

    def test_v2_color_is_xy_inside_gamut(self):
        client = hue_client.HueClient(self.creds())
        gamut = V2_RESOURCES[0]["color"]["gamut"]
        payload = client._v2_payload({"hue": 50000, "sat": 254}, gamut)
        xy = payload["color"]["xy"]
        self.assertGreaterEqual(xy["x"], 0)
        self.assertLessEqual(xy["x"], 1)
        self.assertGreaterEqual(xy["y"], 0)
        self.assertLessEqual(xy["y"], 1)

    def test_v2_request_uses_application_key_header_not_url(self):
        client = hue_client.HueClient(self.creds())
        opener = FakeOpener({"errors": [], "data": []})
        client._get_opener = lambda _verify: opener
        with mock.patch.object(hue_client, "_BridgeResolver", mock.MagicMock()):
            client._request("GET", "/bridge")
        self.assertIn("/clip/v2/resource/bridge", opener.request.full_url)
        self.assertNotIn(client.username, opener.request.full_url)
        self.assertEqual(opener.request.get_header("Hue-application-key"), client.username)

    def test_v2_write_uses_uuid_resource_routes(self):
        client = hue_client.HueClient(self.creds())
        calls = []
        client._request = lambda method, path, body=None: calls.append((method, path, body)) or {}
        client.put_light(V2_RESOURCES[0]["id"], {"on": True})
        client.put_group(V2_RESOURCES[2]["id"], {"bri": 127})
        self.assertEqual(calls[0][1], "/light/" + V2_RESOURCES[0]["id"])
        self.assertEqual(calls[1][1], "/grouped_light/" + V2_RESOURCES[2]["id"])
        self.assertAlmostEqual(calls[1][2]["dimming"]["brightness"], 50.0, delta=0.1)

    def test_color_write_reuses_snapshot_gamut_without_an_extra_read(self):
        client = hue_client.HueClient(self.creds())
        client._v2_data = mock.Mock(side_effect=AssertionError("Unexpected gamut read"))
        client._request = mock.Mock(return_value={})
        client.put_light(V2_RESOURCES[0]["id"], {"hue": 50000, "sat": 254},
                         {"gamut": V2_RESOURCES[0]["color"]["gamut"]})
        client._v2_data.assert_not_called()
        self.assertEqual(client._request.call_count, 1)
        self.assertEqual(client._request.call_args.args[0], "PUT")

    def test_invalid_supplied_gamut_is_rejected(self):
        client = hue_client.HueClient(self.creds())
        with self.assertRaisesRegex(hue_client.HueError, "Invalid light color gamut"):
            client.put_light(V2_RESOURCES[0]["id"], {"hue": 0, "sat": 254},
                             {"gamut": {"red": {"x": float('nan'), "y": 0}}})

    def test_v2_response_errors_are_not_ignored(self):
        client = hue_client.HueClient(self.creds())
        with self.assertRaises(hue_client.HueError):
            client._check_response({"errors": [{"description": "unauthorized"}], "data": []})

    def test_migration_reuses_existing_application_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hue.json"
            original = self.creds("v1")
            hue_client.write_json_secure(path, original)
            verified = []

            class Verifier:
                def __init__(self, creds, version):
                    self.creds = creds
                    self.version = version

                def verify(self):
                    verified.append((self.creds["username"], self.version))
                    return 1

            with mock.patch.object(hue_client, "CREDS_FILE", path), mock.patch.object(hue_client, "HueClient", Verifier):
                self.assertEqual(hue_client.migrate_api("v2"), "v2")
            migrated = json.loads(path.read_text())
            self.assertEqual(migrated["username"], original["username"])
            self.assertEqual(migrated["apiVersion"], "v2")
            self.assertEqual(verified, [(original["username"], "v2")])

    def test_v2_scene_listing_normalizes_room_group(self):
        client = hue_client.HueClient(self.creds())
        scene_id = "55555555-5555-4555-8555-555555555555"
        room_id = V2_RESOURCES[1]["id"]
        client._v2_data = lambda path="": [{
            "id": scene_id,
            "type": "scene",
            "metadata": {"name": "Relax"},
            "group": {"rid": room_id, "rtype": "room"},
            "status": {"active": "static"},
        }]
        scenes = client.get_scenes()
        self.assertEqual(scenes[scene_id]["name"], "Relax")
        self.assertEqual(scenes[scene_id]["group_api_id"], room_id)
        self.assertTrue(scenes[scene_id]["active"])

    def test_prebuilt_scene_recipe_uses_capabilities(self):
        client = hue_client.HueClient(self.creds())
        light = {
            "has_color": False,
            "has_ct": True,
            "ct_min": 153,
            "ct_max": 454,
        }
        body = client._scene_body_for_light(hue_client.PREBUILT_SCENES["natural light"], light, 0)
        self.assertEqual(body["on"], True)
        self.assertEqual(body["bri"], 254)
        self.assertEqual(body["ct"], 200)

    def test_apply_prebuilt_scene_reuses_existing_scene(self):
        client = hue_client.HueClient(self.creds())
        client.get_state = lambda: client._normalize_v2(V2_RESOURCES)
        scene_id = "55555555-5555-4555-8555-555555555555"
        client.get_scenes = lambda: {
            scene_id: {
                "api_id": scene_id,
                "name": "Relax",
                "group": V2_RESOURCES[1]["id"],
                "group_api_id": V2_RESOURCES[1]["id"],
            }
        }
        client._read_snapshot = lambda: dict(client.get_state(), scenes=client.get_scenes())
        recalled = []
        client.recall_scene = lambda sid, group_id=None: recalled.append((sid, group_id))
        client._create_scene = mock.Mock()
        self.assertEqual(client.apply_prebuilt_scene("Relax"), (1, 1))
        self.assertEqual(recalled, [(scene_id, V2_RESOURCES[2]["id"])])
        client._create_scene.assert_not_called()

    def test_apply_prebuilt_scene_creates_missing_scene(self):
        client = hue_client.HueClient(self.creds())
        client.get_state = lambda: client._normalize_v2(V2_RESOURCES)
        client.get_scenes = lambda: {}
        client._read_snapshot = lambda: dict(client.get_state(), scenes=client.get_scenes())
        created_id = "55555555-5555-4555-8555-555555555555"
        client._create_scene = mock.Mock(return_value=created_id)
        recalled = []
        client.recall_scene = lambda sid, group_id=None: recalled.append((sid, group_id))
        self.assertEqual(client.apply_prebuilt_scene("Natural Light"), (1, 1))
        client._create_scene.assert_called_once()
        self.assertEqual(client._create_scene.call_args.args[0], "Natural Light")
        self.assertEqual(recalled, [(created_id, V2_RESOURCES[2]["id"])])

    def test_apply_prebuilt_scene_targets_selected_room_only(self):
        client = hue_client.HueClient(self.creds())
        state = client._normalize_v2(V2_RESOURCES)
        other_room = dict(state["groups"]["4"], api_id="66666666-6666-4666-8666-666666666666")
        state["groups"]["5"] = other_room
        client.get_state = lambda: state
        client.get_scenes = lambda: {}
        client._read_snapshot = lambda: dict(client.get_state(), scenes=client.get_scenes())
        client._create_scene = mock.Mock(return_value="55555555-5555-4555-8555-555555555555")
        client.recall_scene = mock.Mock()
        self.assertEqual(client.apply_prebuilt_scene("Read", "4"), (1, 1))
        self.assertEqual(client._create_scene.call_args.args[1], "4")
        client.recall_scene.assert_called_once()

    def test_scene_application_read_counts(self):
        from benchmark_hue import scene_requests
        self.assertEqual(scene_requests("v1"), {"reads": 3, "writes": 1})
        self.assertEqual(scene_requests("v2"), {"reads": 1, "writes": 1})

    def test_secure_json_write_is_private_and_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hue.json"
            hue_client.write_json_secure(path, {"apiVersion": "v2"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["apiVersion"], "v2")
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_secure_log_closes_open_descriptor_once_on_error(self):
        close = os.close
        closed = []

        def close_and_record(fd):
            close(fd)
            closed.append(fd)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hue.log"
            with (
                mock.patch.object(hue_client, "LOG_FILE", path),
                mock.patch.object(os, "fchmod", side_effect=OSError("fchmod failed")),
                mock.patch.object(os, "close", side_effect=close_and_record) as close_mock,
            ):
                hue_client.secure_log("test message")

        close_mock.assert_called_once()
        self.assertEqual(closed, [close_mock.call_args.args[0]])


if __name__ == "__main__":
    unittest.main()
