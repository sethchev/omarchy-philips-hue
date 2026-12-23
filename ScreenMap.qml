import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Grid {
  id: root
  required property var room
  required property var controller
  required property var bar
  readonly property var lights: controller.partyLights(room)
  property string selectedId: ""
  readonly property var currentLight: {
    for (var i = 0; i < root.lights.length; i++) {
      if (root.lights[i].id === root.selectedId) return root.lights[i]
    }
    return root.lights.length > 0 ? root.lights[0] : null
  }
  readonly property bool wide: width >= Style.space(500)
  readonly property real detailsWidth: wide ? Math.max(Style.space(190), width * 0.36) : width
  columns: wide ? 2 : 1
  columnSpacing: Style.space(10)
  rowSpacing: Style.space(4)

  // Local room coordinates, only stored in hue-theme.json: x 0 left..1 right,
  // y 0 at the screen..1 far, z 0 floor..1 ceiling. The bridge Entertainment
  // Area layout (managed by the Hue app) is only read, never written.
  readonly property real roomWidth: mapSurface.width * 0.52
  readonly property real roomHeight: mapSurface.height * 0.46
  readonly property real depthX: mapSurface.width * 0.2
  readonly property real depthY: -mapSurface.height * 0.3
  readonly property real originX: mapSurface.width * 0.13
  readonly property real originY: mapSurface.height * 0.84

  readonly property var axisRows: [
    { key: "x", label: "Left / right", hint: "0% left, 100% right" },
    { key: "y", label: "Depth", hint: "0% at the screen, 100% far" },
    { key: "z", label: "Height", hint: "0% floor, 100% ceiling" }
  ]

  function project(x, y, z) {
    return {
      x: root.originX + x * root.roomWidth + y * root.depthX,
      y: root.originY - z * root.roomHeight + y * root.depthY
    }
  }

  // Floor-plane inverse of project() at a fixed height.
  function unproject(px, py, z) {
    var y = (py - (root.originY - z * root.roomHeight)) / root.depthY
    var x = (px - root.originX - y * root.depthX) / root.roomWidth
    return { x: Math.max(0, Math.min(1, x)), y: Math.max(0, Math.min(1, y)) }
  }

  function moveLight(light, dx, dy, dz) {
    var position = root.controller.screenPosition(root.room, light.id)
    root.controller.setScreenPosition(root.room.id, light.id,
      position.x + dx, position.y + dy, position.z + dz)
  }

  function setAxis(key, value) {
    var light = root.currentLight
    if (!light) return
    var position = root.controller.screenPosition(root.room, light.id)
    var x = position.x
    var y = position.y
    var z = position.z
    if (key === "x") x = value
    else if (key === "y") y = value
    else if (key === "z") z = value
    root.controller.setScreenPosition(root.room.id, light.id, x, y, z)
  }

  function selectedAxisValue(key) {
    var light = root.currentLight
    if (!light) return 0.5
    var position = root.controller.screenPosition(root.room, light.id)
    return position[key]
  }

  function lightNumber(light) {
    for (var i = 0; i < root.lights.length; i++) {
      if (root.lights[i].id === light.id) return i + 1
    }
    return 0
  }

  BorderSurface {
    id: mapSurface
    objectName: "screenMapSurface"
    width: root.wide ? root.width - root.detailsWidth - root.columnSpacing : root.width
    height: Style.space(236)
    radius: Style.cornerRadius
    clip: true
    color: Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.05)
    borderSpec: Border.controlSpec("normal", root.bar.foreground, Commons.Color.accent)

    Canvas {
      id: roomCanvas
      anchors.fill: parent
      property color foreground: root.bar.foreground
      onForegroundChanged: requestPaint()
      onWidthChanged: requestPaint()
      onHeightChanged: requestPaint()
      Component.onCompleted: requestPaint()

      onPaint: {
        var ctx = getContext("2d")
        ctx.clearRect(0, 0, width, height)
        var fg = roomCanvas.foreground
        function rgba(alpha) {
          return "rgba(" + Math.round(fg.r * 255) + "," + Math.round(fg.g * 255) + "," + Math.round(fg.b * 255) + "," + alpha + ")"
        }
        function quad(points, fill, stroke) {
          ctx.beginPath()
          ctx.moveTo(points[0].x, points[0].y)
          for (var i = 1; i < points.length; i++) ctx.lineTo(points[i].x, points[i].y)
          ctx.closePath()
          if (fill) { ctx.fillStyle = rgba(fill); ctx.fill() }
          if (stroke) { ctx.strokeStyle = rgba(stroke); ctx.lineWidth = 1; ctx.stroke() }
        }
        function p(x, y, z) { return root.project(x, y, z) }
        // Floor (z = 0).
        quad([p(0, 0, 0), p(1, 0, 0), p(1, 1, 0), p(0, 1, 0)], 0.06, 0.22)
        // Back wall (y = 1) and side walls.
        quad([p(0, 1, 0), p(1, 1, 0), p(1, 1, 1), p(0, 1, 1)], 0.05, 0.16)
        quad([p(0, 0, 0), p(0, 1, 0), p(0, 1, 1), p(0, 0, 1)], 0.035, 0.14)
        quad([p(1, 0, 0), p(1, 1, 0), p(1, 1, 1), p(1, 0, 1)], 0.035, 0.14)
        // Floor grid.
        ctx.strokeStyle = rgba(0.1)
        ctx.lineWidth = 1
        for (var i = 1; i <= 2; i++) {
          var t = i / 3
          ctx.beginPath()
          ctx.moveTo(p(t, 0, 0).x, p(t, 0, 0).y)
          ctx.lineTo(p(t, 1, 0).x, p(t, 1, 0).y)
          ctx.stroke()
          ctx.beginPath()
          ctx.moveTo(p(0, t, 0).x, p(0, t, 0).y)
          ctx.lineTo(p(1, t, 0).x, p(1, t, 0).y)
          ctx.stroke()
        }
        // Screen on the front wall (y = 0).
        quad([p(0.22, 0, 0.25), p(0.78, 0, 0.25), p(0.78, 0, 0.75), p(0.22, 0, 0.75)], 0.1, 0.4)
      }
    }

    Text {
      readonly property var center: root.project(0.5, 0, 0.5)
      x: center.x - width / 2
      y: center.y - height / 2
      text: "Screen"
      textFormat: Text.PlainText
      color: Qt.darker(root.bar.foreground, 1.35)
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.caption
      z: 1
    }

    Text {
      readonly property var corner: root.project(1, 1, 0)
      x: Math.min(mapSurface.width - width - Style.space(6), corner.x - width / 2)
      y: Math.min(mapSurface.height - height - Style.space(4), corner.y + Style.space(4))
      text: "far"
      textFormat: Text.PlainText
      color: Qt.darker(root.bar.foreground, 1.5)
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.caption
      z: 1
    }

    Repeater {
      model: root.lights

      Item {
        id: marker
        objectName: "screenMarker-" + modelData.id
        required property var modelData
        required property int index
        readonly property var position: root.controller.screenPosition(root.room, modelData.id)
        readonly property var point: root.project(position.x, position.y, position.z)
        readonly property bool active: modelData.on && modelData.reachable !== false
        readonly property bool selected: root.currentLight !== null && root.currentLight.id === modelData.id
        width: Style.space(40)
        height: width
        z: 2 + (1 - position.y)
        x: Math.max(0, Math.min(mapSurface.width - width, point.x - width / 2))
        y: Math.max(0, Math.min(mapSurface.height - height, point.y - height / 2))
        opacity: active ? 1 : 0.55
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Accessible.name: modelData.name + " position in the room"
        Accessible.description: "Click to select this light, drag to move it. Use the mouse wheel or up and down arrows for height, or the sliders below for exact values."
        Keys.onLeftPressed: root.moveLight(modelData, -0.04, 0, 0)
        Keys.onRightPressed: root.moveLight(modelData, 0.04, 0, 0)
        Keys.onUpPressed: root.moveLight(modelData, 0, 0, 0.05)
        Keys.onDownPressed: root.moveLight(modelData, 0, 0, -0.05)

        Rectangle {
          anchors.centerIn: parent
          width: Style.space(28)
          height: width
          radius: width / 2
          color: marker.activeFocus || markerMouse.pressed
            ? Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.55)
            : marker.selected
              ? Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.28)
              : Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.16)
          border.width: marker.activeFocus || markerMouse.pressed || marker.selected ? 2 : 1
          border.color: marker.activeFocus || markerMouse.pressed || marker.selected
            ? Commons.Color.accent
            : Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.45)

          Text {
            anchors.centerIn: parent
            text: marker.index + 1
            textFormat: Text.PlainText
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }

        MouseArea {
          id: markerMouse
          anchors.fill: parent
          hoverEnabled: true
          cursorShape: Qt.PointingHandCursor
          preventStealing: true
          // Keep the grabbed point under the cursor so the marker does not jump.
          property real grabX: 0
          property real grabY: 0
          onPressed: function(mouse) {
            marker.forceActiveFocus()
            root.selectedId = marker.modelData.id
            grabX = mouse.x - marker.width / 2
            grabY = mouse.y - marker.height / 2
          }
          onPositionChanged: function(mouse) {
            if (!pressed) return
            var point = markerMouse.mapToItem(mapSurface, mouse.x - grabX, mouse.y - grabY)
            var floor = root.unproject(point.x, point.y, marker.position.z)
            root.controller.setScreenPosition(root.room.id, marker.modelData.id,
              floor.x, floor.y, marker.position.z)
          }
          onWheel: function(wheel) {
            root.selectedId = marker.modelData.id
            var step = wheel.angleDelta.y > 0 ? 0.06 : -0.06
            root.moveLight(marker.modelData, 0, 0, step)
            wheel.accepted = true
          }
        }

        PanelToolTip {
          visible: markerMouse.containsMouse || marker.activeFocus
          text: marker.modelData.name + " · drag to move, wheel for height"
        }
      }
    }
  }

  Column {
    objectName: "screenMapDetails"
    width: root.detailsWidth
    spacing: Style.space(6)

    Flow {
      width: parent.width
      spacing: Style.space(8)

      Repeater {
        model: root.lights

        Text {
          id: legendItem
          required property var modelData
          required property int index
          readonly property bool selected: root.currentLight !== null && root.currentLight.id === modelData.id
          text: (index + 1) + " " + modelData.name + (modelData.on && modelData.reachable !== false ? "" : " (off)")
          textFormat: Text.PlainText
          color: selected ? Commons.Color.accent : root.bar.foreground
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: selected
          width: Math.min(implicitWidth, parent.width)
          elide: Text.ElideRight

          MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: root.selectedId = legendItem.modelData.id
          }
        }
      }
    }

    Column {
      visible: root.currentLight !== null
      width: parent.width
      spacing: Style.space(2)

      Text {
        width: parent.width
        text: root.currentLight === null ? ""
          : "Selected light: " + root.lightNumber(root.currentLight) + " " + root.currentLight.name
        textFormat: Text.PlainText
        elide: Text.ElideRight
        color: root.bar.foreground
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: true
      }

      Repeater {
        model: root.axisRows

        Row {
          id: axisRow
          required property var modelData
          width: parent.width
          spacing: Style.space(8)

          Text {
            width: Style.space(68)
            anchors.verticalCenter: parent.verticalCenter
            text: axisRow.modelData.label
            textFormat: Text.PlainText
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
          }

          PanelSlider {
            objectName: "screenAxis-" + axisRow.modelData.key
            width: Math.max(0, parent.width - x - axisValue.width - parent.spacing)
            Accessible.name: axisRow.modelData.label
            Accessible.description: axisRow.modelData.hint
            bar: root.bar
            minimum: 0
            maximum: 1
            step: 0.05
            value: root.selectedAxisValue(axisRow.modelData.key)
            onMoved: function(value) { root.setAxis(axisRow.modelData.key, value) }
            onReleased: function(value) { root.setAxis(axisRow.modelData.key, value) }
          }

          Text {
            id: axisValue
            width: Style.space(34)
            anchors.verticalCenter: parent.verticalCenter
            horizontalAlignment: Text.AlignRight
            text: Math.round(root.selectedAxisValue(axisRow.modelData.key) * 100) + "%"
            textFormat: Text.PlainText
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
          }
        }
      }
    }

    Text {
      width: parent.width
      text: "Drag to move. Scroll or use ↑/↓ for height."
      textFormat: Text.PlainText
      wrapMode: Text.WordWrap
      color: Qt.darker(root.bar.foreground, 1.35)
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.caption
    }
  }
}
