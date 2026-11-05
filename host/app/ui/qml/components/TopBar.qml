import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: bar
    property var theme
    signal openSettings()
    signal openBle()
    signal toggleTheme()
    signal toggleFullscreen()
    signal reconnect()

    height: 56
    color: theme.panel
    border.width: 0

    Rectangle {
        anchors.bottom: parent.bottom
        width: parent.width
        height: 1
        color: theme.border
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 16
        anchors.rightMargin: 16
        spacing: 16

        // ---- 左：产品名 + 两条链路各自的在线状态
        Text {
            text: "灶台视觉温控系统"
            color: theme.text
            font.family: theme.fontCN
            font.pixelSize: theme.fsTitle
            font.weight: Font.DemiBold
        }

        // 曾经是一个"设备已接入 / 等待设备"的总状态灯，但它只看温控通道：
        // 摄像头在线、温控没上电时，整个界面看着像"什么都没连上"；
        // 反过来温控在线、视频源是本机 USB 时，又显示得像"设备只接了一半"。
        // 温控和视频是两条独立链路，各自有数据就该各自显示（E-046）。
        RowLayout {
            spacing: 8

            StatusChip {
                theme: bar.theme
                label: "温控"
                online: backend.heaterOnline
            }
            StatusChip {
                theme: bar.theme
                label: "视频"
                online: backend.videoSourceActive
            }
            StatusChip {
                theme: bar.theme
                visible: backend.deviceStatus === "error"
                label: "监听失败"
                online: false
                danger: true
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: bar.reconnect()
                }
            }
        }

        Item { Layout.fillWidth: true }

        // ---- 中：链路信息
        RowLayout {
            spacing: 18
            visible: bar.width > 1100

            ColumnLayout {
                spacing: 1
                Text { text: "WiFi / 信号"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                Text {
                    text: (backend.ssid ? backend.ssid : "—")
                          + (backend.rssi ? "  " + backend.rssi + "dBm" : "")
                    color: backend.rssi !== 0 && backend.rssi < -75 ? theme.warning : theme.text
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsBody
                }
            }
            ColumnLayout {
                spacing: 1
                Text { text: "设备 IP"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                Text {
                    // 优先用设备遥测里自报的地址，未上报时退回到"谁连进来的"
                    text: backend.deviceIp ? backend.deviceIp
                                           : (backend.peerIp ? backend.peerIp : "—")
                    color: theme.text; font.family: theme.fontMono; font.pixelSize: theme.fsBody
                }
            }
            ColumnLayout {
                spacing: 1
                Text { text: "本机监听"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                Text {
                    text: backend.bindIp + ":" + backend.lastPort
                    color: theme.text; font.family: theme.fontMono; font.pixelSize: theme.fsBody
                }
            }
            ColumnLayout {
                spacing: 1
                Text { text: "FPS 实际 / 配置"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                Text {
                    text: backend.fpsActual.toFixed(1) + " / " + backend.fpsConfigured
                    color: backend.fpsActual < backend.fpsConfigured * 0.7 && backend.fpsConfigured > 0
                           ? theme.warning : theme.text
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsBody
                }
            }
        }

        Item { Layout.fillWidth: true }

        // ---- 右：操作
        IconButton { theme: bar.theme; label: "蓝牙配网"; glyph: "◉"; onClicked: bar.openBle() }
        IconButton { theme: bar.theme; label: "设置"; glyph: "⚙"; onClicked: bar.openSettings() }
        IconButton { theme: bar.theme; label: theme.dark ? "浅色" : "深色"; glyph: "◐"; onClicked: bar.toggleTheme() }
        IconButton { theme: bar.theme; label: "全屏"; glyph: "⛶"; onClicked: bar.toggleFullscreen() }
    }

    // 单条链路的状态小药丸：温控 / 视频 各一个，互不影响
    component StatusChip: Rectangle {
        id: chip
        property var theme
        property string label: ""
        property bool online: false
        property bool danger: false

        readonly property color tone: chip.danger ? chip.theme.danger
                                    : chip.online ? chip.theme.success
                                                  : chip.theme.text2

        width: chipRow.implicitWidth + 18
        height: 26
        radius: 13
        color: Qt.rgba(chip.tone.r, chip.tone.g, chip.tone.b,
                       (chip.online || chip.danger) ? 0.16 : 0.0)
        border.width: 1
        border.color: (chip.online || chip.danger) ? chip.tone : chip.theme.border

        RowLayout {
            id: chipRow
            anchors.centerIn: parent
            spacing: 6
            Rectangle { width: 8; height: 8; radius: 4; color: chip.tone }
            Text {
                text: chip.label
                color: (chip.online || chip.danger) ? chip.tone : chip.theme.text2
                font.family: chip.theme.fontCN
                font.pixelSize: chip.theme.fsAux
            }
            Text {
                visible: !chip.danger
                text: chip.online ? "在线" : "离线"
                color: chip.tone
                font.family: chip.theme.fontCN
                font.pixelSize: chip.theme.fsAux
            }
        }
    }

    component IconButton: Rectangle {
        id: btn
        property var theme
        property string label: ""
        property string glyph: ""
        signal clicked()

        width: Math.max(36, txt.implicitWidth + 20)
        height: 36
        radius: theme.radiusBtn
        color: hover.containsMouse ? theme.cardHi : "transparent"
        border.width: 1
        border.color: hover.containsMouse ? theme.border : "transparent"

        Text {
            id: txt
            anchors.centerIn: parent
            text: btn.label
            color: theme.text
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
        }
        MouseArea {
            id: hover
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: btn.clicked()
        }
    }
}
