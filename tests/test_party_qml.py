"""Load the plugin panel with a platform-window stub in an isolated QML session."""
import os
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = Path('/usr/share/omarchy/shell')


@unittest.skipUnless(shutil.which('quickshell') and (SHELL / 'Commons').is_dir(),
                     'Requires Quickshell and installed Omarchy UI modules')
class PartyQmlTests(unittest.TestCase):
    def test_full_panel_and_party_order_controls_load(self):
        with tempfile.TemporaryDirectory(prefix='hue-panel-') as directory:
            fixture = Path(directory)
            for module in ('Commons', 'Ui'):
                (fixture / module).symlink_to(SHELL / module)
            plugin = fixture / 'plugin'
            plugin.mkdir()
            for source in ROOT.iterdir():
                if source.suffix in ('.qml', '.js', '.png'):
                    shutil.copyfile(source, plugin / source.name)
            shutil.copytree(ROOT / 'theme-sync', plugin / 'theme-sync')
            # Offscreen Qt cannot create a Wayland layer-shell window. Keep the
            # real panel and controls, replacing only that platform host.
            (plugin / 'PartyTestWindow.qml').write_text('''import QtQuick
Item {
  property Item anchorItem
  property QtObject bar
  property var owner
  property bool open: false
  property bool centerOnBar: false
  property Item focusTarget
  property int widthCap: 0
  property int contentWidth: 380
  property int contentHeight: 600
  width: contentWidth
  height: contentHeight
  function fittedContentWidth(value) { return widthCap > 0 ? Math.min(widthCap, value) : value }
  function fittedContentHeight(value, cap) { return Math.min(value, cap || value) }
}
''')
            panel_path = plugin / 'Panel.qml'
            panel_path.write_text(panel_path.read_text().replace('  KeyboardPanel {', '  PartyTestWindow {'))
            (fixture / 'runtime').mkdir(mode=0o700)
            (fixture / 'shell.qml').write_text('''import QtQuick
import Quickshell
import "plugin" as Hue
ShellRoot {
  function findObject(item, name) {
    if (item.objectName === name) return item
    if (!item.children) return null
    for (var i = 0; i < item.children.length; i++) {
      var found = findObject(item.children[i], name)
      if (found) return found
    }
    return null
  }
  function findButton(item, text) {
    if (item.text !== undefined && item.text === text && item.clicked !== undefined) return item
    if (!item.children) return null
    for (var i = 0; i < item.children.length; i++) {
      var found = findButton(item.children[i], text)
      if (found) return found
    }
    return null
  }
  function findLabel(item, text) {
    if (item.text === text && item.truncated !== undefined) return item
    for (var i = 0; item.children && i < item.children.length; i++) {
      var found = findLabel(item.children[i], text)
      if (found) return found
    }
    return null
  }
  Item { id: anchor }
  QtObject {
    id: bar
    property color foreground: "#eeeeee"
    property color background: "#18202a"
    property color barForeground: foreground
    property string fontFamily: "DejaVu Sans"
    property string position: "top"
  }
  Hue.Panel { id: panel; bar: bar; anchorItem: anchor; manageIpc: false }
  Timer {
    interval: 100; running: true
    onTriggered: {
      panel.lightsById = {
        "1": {id:"1", apiId:"1", name:"Desk", on:true, hasColor:true, reachable:true, hasBri:true, bri:127,
              hasCt:true, ct:250, ctMin:153, ctMax:500, hue:0, sat:254, xy:[], colormode:"hs"},
        "2": {id:"2", apiId:"2", name:"Shelf", on:true, hasColor:true, reachable:true, hasBri:true, bri:127,
              hasCt:true, ct:250, ctMin:153, ctMax:500, hue:0, sat:254, xy:[], colormode:"hs"}}
      panel.rooms = [{id:"room", name:"Office", lightIds:["1","2"],
                      screenPositions: {"1": {x: 0.1, y: 0.9, z: 0.5}}}]
      panel.assembleRooms()
      panel.expandedRooms = ({room:true})
      panel.musicRooms = ({room:true})
      panel.screenRooms = ({room:true})
      panel.musicBeats = ({room:4})
      panel.musicTracking = ({room:{locked:true, bpm:120, confidence:1.2}})
    }
  }
  Timer {
    interval: 300; running: true
    onTriggered: {
      var title = findObject(panel, "huePanelTitle")
      if (!title || title.textFormat !== Text.PlainText || title.text !== "Hue Lights (<b>Blue</b>)") {
        Qt.exit(23); return
      }
      var host = findObject(panel, "huePanel")
      var partyToggle = findObject(panel, "partyMode-room")
      var screenMode = findObject(panel, "screenSync-room")
      if (!host || host.width < 550 || host.height > 680 || !partyToggle || !screenMode
          || partyToggle.y !== screenMode.y || partyToggle.x >= screenMode.x) { Qt.exit(32); return }
      var screenLabel = findLabel(screenMode, "Screen Sync (BETA)")
      if (!screenLabel || screenLabel.truncated) { Qt.exit(42); return }
      var lightToggle = findObject(panel, "individualLightsToggle-room")
      if (!lightToggle || lightToggle.expanded || findObject(panel, "individualLight-room-1")) { Qt.exit(33); return }
      lightToggle.clicked()
      var lightGrid = findObject(panel, "individualLights-room")
      if (!lightGrid.visible || lightGrid.columns !== 2 || !findObject(panel, "individualLight-room-1")) { Qt.exit(34); return }
      lightToggle.clicked()
      if (lightGrid.visible || findObject(panel, "individualLight-room-1")) { Qt.exit(35); return }
      var musicSettings = findObject(panel, "musicSettingsToggle-room")
      if (!musicSettings || musicSettings.expanded || findObject(panel, "musicOption-idle")) { Qt.exit(36); return }
      musicSettings.clicked()
      var arrange = findButton(panel, "Arrange party light order")
      if (!arrange || !arrange.focusable) { Qt.exit(2); return }
      arrange.clicked()
      var intensity = findObject(panel, "musicOption-idle")
      var sensitivity = findObject(panel, "musicOption-sensitivity")
      var pace = findObject(panel, "musicOption-pace")
      var count = findObject(panel, "musicBeatCount-room")
      if (!count || count.text !== "Tracked beats: 4") { Qt.exit(7); return }
      var tracking = findObject(panel, "musicTracking-room")
      if (!tracking || tracking.text.indexOf("120 BPM") < 0) { Qt.exit(9); return }
      var timing = findObject(panel, "musicOption-timing")
      if (!timing) { Qt.exit(10); return }
      if (!intensity || !sensitivity || !pace || intensity.width < 80 || sensitivity.width < 80 || pace.width < 80) { Qt.exit(5); return }
      // Actual QML slider signals must update while dragging, before release.
      intensity.moved(0.15)
      var peak = findObject(panel, "musicOption-peak")
      if (!peak) { Qt.exit(11); return }
      peak.moved(0.8)
      sensitivity.moved(0.25)
      pace.moved(1.5)
      timing.moved(-0.12)
      if (panel.musicOption("room", "idle") !== 0.15 || panel.musicOption("room", "sensitivity") !== 0.25) { Qt.exit(6); return }
      var screenToggle = findObject(panel, "screenSync-room")
      var screenBrightness = findObject(panel, "screenOption-brightness")
      if (!screenToggle || !screenToggle.visible || !screenBrightness) { Qt.exit(25); return }
      screenBrightness.moved(0.35)
      if (panel.screenOption("room", "brightness") !== 0.35) { Qt.exit(26); return }
      var arrangeScreen = findButton(panel, "Arrange lights in 3D room")
      if (!arrangeScreen || !arrangeScreen.focusable) { Qt.exit(27); return }
      arrangeScreen.clicked()
    }
  }
  Timer {
    interval: 450; running: true
    onTriggered: {
      var depth = findObject(panel, "musicOptionValue-idle")
      if (!depth || depth.text !== "15%") { Qt.exit(8); return }
      var later = findButton(panel, "↓")
      if (!later || !later.focusable) { Qt.exit(3); return }
      later.clicked()
      if (panel.partyOrder.room.join(",") !== "2,1") { Qt.exit(4); return }
      var musicSettings = findObject(panel, "musicSettingsToggle-room")
      musicSettings.clicked()
      if (findObject(panel, "musicOption-idle") || !findObject(panel, "screenSync-room").visible) { Qt.exit(37); return }
      panel.assembleRooms()
    }
  }
  Timer {
    property bool started: false
    property int phase: -6
    interval: 100; repeat: true; running: true
    onTriggered: {
      if (phase < 0) { phase++; return }
      var loader = findObject(panel, "sceneBrowser-room")
      if (!loader) { Qt.exit(12); return }
      if (phase === 0) {
        if (loader.item) { Qt.exit(13); return }
        panel.expandedSceneMenus = ({room:true})
        panel.sceneQueries = ({room:"Golden"})
      } else if (phase === 1) {
        // A remembered open menu must remain unloaded while the panel is closed.
        if (loader.item) { Qt.exit(14); return }
        panel.open()
      } else if (phase === 2) {
        if (!loader.item) { Qt.exit(15); return }
        var mapLoader = findObject(panel, "screenMap-room")
        if (!mapLoader || !mapLoader.item || mapLoader.item.lights.length !== 2) { Qt.exit(28); return }
        mapLoader.item.selectedId = "1"
        var height = findObject(panel, "screenAxis-z")
        if (!height || height.value !== 0.5) { Qt.exit(31); return }
        var surface = findObject(panel, "screenMapSurface")
        var details = findObject(panel, "screenMapDetails")
        if (!surface || !details || details.x <= surface.x || details.y !== surface.y || height.width < 60) {
          Qt.exit(38); return
        }
        height.moved(0.3)
        var deskMarker = findObject(panel, "screenMarker-1")
        var shelfMarker = findObject(panel, "screenMarker-2")
        if (!deskMarker || !shelfMarker) { Qt.exit(29); return }
        var deskCenterX = (deskMarker.x + deskMarker.width / 2) / deskMarker.parent.width
        var deskCenterY = (deskMarker.y + deskMarker.height / 2) / deskMarker.parent.height
        if (Math.abs(deskCenterX - 0.362) > 0.001 || Math.abs(deskCenterY - 0.432) > 0.001
            || shelfMarker.position.x !== 0.22 || shelfMarker.position.y !== 0
            || shelfMarker.position.z !== 0.5) {
          console.error("Unexpected screen marker positions", deskCenterX, deskCenterY,
                        shelfMarker.position.x, shelfMarker.position.y)
          Qt.exit(30); return
        }
        findObject(panel, "huePanel").widthCap = 400
      } else if (phase === 3) {
        var narrowSurface = findObject(panel, "screenMapSurface")
        var narrowDetails = findObject(panel, "screenMapDetails")
        var narrowParty = findObject(panel, "partyMode-room")
        var narrowScreen = findObject(panel, "screenSync-room")
        if (!narrowSurface || !narrowDetails || !narrowParty || !narrowScreen
            || narrowDetails.y <= narrowSurface.y || narrowScreen.y <= narrowParty.y) { Qt.exit(39); return }
        findObject(panel, "huePanel").widthCap = 0
        panel.close()
      } else if (phase === 4) {
        if (loader.item) { Qt.exit(16); return }
        panel.open()
      } else if (phase === 5) {
        if (!loader.item || panel.sceneQueries.room !== "Golden") { Qt.exit(17); return }
        var mapButton = findObject(panel, "screenMapToggle-room")
        if (!mapButton.expanded || !findObject(panel, "screenMap-room").item) { Qt.exit(40); return }
        mapButton.clicked()
        if (findObject(panel, "screenMap-room").item) { Qt.exit(41); return }
        panel.expandedRooms = ({})
      } else if (phase === 6) {
        if (loader.item) { Qt.exit(18); return }
        panel.expandedRooms = ({room:true})
      } else if (phase === 7) {
        if (!loader.item) { Qt.exit(19); return }
        panel.expandedSceneMenus = ({})
      } else if (phase === 8) {
        if (loader.item || panel.themeHookPresent) { Qt.exit(20); return }
        var setup = findButton(panel, "Set up Theme Sync")
        if (!setup) { Qt.exit(21); return }
        setup.clicked()
      } else if (phase < 45 && !panel.themeHookPresent) {
        // Allow the installer process and FileView reload to finish.
      } else {
        if (!panel.themeHookPresent || !panel.roomSyncOn("room")) { Qt.exit(22); return }
        if (!started) {
          started = true
          panel.toggleParty("room")
        } else if (panel.partyOn("room")) {
          Qt.quit()
        } else if (phase > 65) {
          console.error("Party switch failed to reflect worker status")
          Qt.exit(24)
        }
      }
      phase++
    }
  }
}
''')
            (plugin / 'hue_party.py').write_text('import sys; sys.stdin.read()')
            (plugin / 'hue-api.py').write_text(
                'import json, os, sys\nfrom pathlib import Path\n'
                'with Path(__file__).with_name("calls.jsonl").open("a") as output:\n'
                '    output.write(json.dumps(sys.argv[1:]) + "\\n")\n'
                '''
if sys.argv[1:4] == ["party", "start", "room"]:
    status = Path(os.environ["XDG_STATE_HOME"]) / "omarchy/hue-party/status.json"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"rooms": {"room": True}}))
''')
            current = fixture / 'state/omarchy/current'
            current.mkdir(parents=True)
            settings = current.parent / "settings"
            settings.mkdir()
            (settings / "hue.json").write_text(json.dumps({
                "bridgeIp": "127.0.0.1", "username": "fixture",
                "entertainment": {"username": "entertainment-key-0123456789012345",
                                  "clientKey": "0123456789abcdef" * 2}}))
            (current / 'theme.name').write_text('<b>Blue</b>')
            env = {**os.environ, 'HOME': directory, 'XDG_CONFIG_HOME': str(fixture / 'config'),
                   'XDG_STATE_HOME': str(fixture / 'state'), 'XDG_RUNTIME_DIR': str(fixture / 'runtime'),
                   'QT_QPA_PLATFORM': 'offscreen', 'QT_QUICK_BACKEND': 'software', 'GSETTINGS_BACKEND': 'memory'}
            env.pop('WAYLAND_DISPLAY', None)
            env.pop('HYPRLAND_INSTANCE_SIGNATURE', None)
            result = subprocess.run(['quickshell', '-p', str(fixture / 'shell.qml')], env=env,
                capture_output=True, text=True, timeout=10)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            calls = [json.loads(line) for line in (plugin / 'calls.jsonl').read_text().splitlines()]
            options = [json.loads(call[2]) for call in calls if call[0] == 'write-music-options']
            self.assertEqual(options, [{'idle': 0.15, 'peak': 0.8, 'sensitivity': 0.25, 'pace': 1.5, 'timing': -0.12}])
            screen_options = [json.loads(call[2]) for call in calls if call[0] == 'write-screen-options']
            self.assertEqual(screen_options, [
                {'brightness': 0.35},
                {'brightness': 0.35, 'positions': {'1': {'x': 0.1, 'y': 0.9, 'z': 0.3}}},
            ])
            for failure in ('TypeError', 'ReferenceError', 'Unable to assign', 'Binding loop',
                            'Failed to load configuration', 'Cannot assign to non-existent property'):
                self.assertNotIn(failure, output)
