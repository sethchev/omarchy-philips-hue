import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Column {
  id: root
  required property var room
  required property var controller
  required property var bar
  readonly property var lights: controller.partyLights(room)
  spacing: Style.space(4)

  function moveLight(light, dx, dy) {
    var position = root.controller.screenPosition(root.room, light.id)
    root.controller.setScreenPosition(root.room.id, light.id, position.x + dx, position.y + dy)
  }

  BorderSurface {
    id: mapSurface
    width: parent.width
    height: Style.space(210)
    radius: Style.cornerRadius
    clip: true
    color: Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.05)
    borderSpec: Border.controlSpec("normal", root.bar.foreground, Commons.Color.accent)

    Rectangle {
      id: screenRect
      x: mapSurface.width * 0.22
      y: mapSurface.height * 0.18
      width: mapSurface.width * 0.56
      height: mapSurface.height * 0.44
      radius: Style.space(4)
      color: Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.08)
      border.width: 1
      border.color: Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.35)

      Text {
        anchors.centerIn: parent
        text: "Screen"
        textFormat: Text.PlainText
        color: Qt.darker(root.bar.foreground, 1.35)
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
      }
    }

    Text {
      anchors.horizontalCenter: parent.horizontalCenter
      anchors.bottom: parent.bottom
      anchors.bottomMargin: Style.space(3)
      text: "behind / far"
      textFormat: Text.PlainText
      color: Qt.darker(root.bar.foreground, 1.5)
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.caption
    }

    Repeater {
      model: root.lights

      Rectangle {
        id: marker
        objectName: "screenMarker-" + modelData.id
        required property var modelData
        required property int index
        readonly property var position: root.controller.screenPosition(root.room, modelData.id)
        readonly property bool active: modelData.on && modelData.reachable !== false
        width: Style.space(26)
        height: width
        radius: width / 2
        z: 2
        x: Math.max(0, Math.min(mapSurface.width - width, position.x * mapSurface.width - width / 2))
        y: Math.max(0, Math.min(mapSurface.height - height, position.y * mapSurface.height - height / 2))
        opacity: active ? 1 : 0.55
        color: activeFocus || markerMouse.pressed
          ? Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.55)
          : Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.16)
        border.width: activeFocus || markerMouse.pressed ? 2 : 1
        border.color: activeFocus || markerMouse.pressed
          ? Commons.Color.accent
          : Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.45)
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Accessible.name: modelData.name + " position around the screen"
        Accessible.description: "Drag with the mouse or use the arrow keys to move this light"
        Keys.onLeftPressed: root.moveLight(modelData, -0.04, 0)
        Keys.onRightPressed: root.moveLight(modelData, 0.04, 0)
        Keys.onUpPressed: root.moveLight(modelData, 0, -0.04)
        Keys.onDownPressed: root.moveLight(modelData, 0, 0.04)

        Text {
          anchors.centerIn: parent
          text: marker.index + 1
          textFormat: Text.PlainText
          color: root.bar.foreground
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: true
        }

        MouseArea {
          id: markerMouse
          anchors.fill: parent
          hoverEnabled: true
          cursorShape: Qt.PointingHandCursor
          preventStealing: true
          onPressed: marker.forceActiveFocus()
          onPositionChanged: function(mouse) {
            if (!pressed) return
            var point = markerMouse.mapToItem(mapSurface, mouse.x, mouse.y)
            root.controller.setScreenPosition(root.room.id, marker.modelData.id,
              point.x / mapSurface.width, point.y / mapSurface.height)
          }
        }

        PanelToolTip {
          visible: markerMouse.containsMouse || marker.activeFocus
          text: marker.modelData.name + " · drag or use arrow keys"
        }
      }
    }
  }

  Flow {
    width: parent.width
    spacing: Style.space(8)

    Repeater {
      model: root.lights

      Text {
        required property var modelData
        required property int index
        text: (index + 1) + " " + modelData.name + (modelData.on && modelData.reachable !== false ? "" : " (off)")
        textFormat: Text.PlainText
        color: root.bar.foreground
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
        elide: Text.ElideRight
      }
    }
  }

  Text {
    width: parent.width
    text: "Drag each light around the screen. Lights further from the screen blend in the screen's overall color."
    textFormat: Text.PlainText
    wrapMode: Text.WordWrap
    color: Qt.darker(root.bar.foreground, 1.35)
    font.family: root.bar.fontFamily
    font.pixelSize: Style.font.caption
  }
}
