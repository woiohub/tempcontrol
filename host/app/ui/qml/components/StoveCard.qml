import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: card
    property var theme
    implicitHeight: content.implicitHeight + 24

    color: theme.card
    radius: theme.radiusCard
    border.width: 1
    border.color: theme.border

    function targetFor(name) {
        if (name === "大") return 14
        if (name === "中") return 9
        return 1
    }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        spacing: 10

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "灶台状态"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsCardTitle
                Layout.fillWidth: true
            }
            Rectangle {
                width: flameTxt.implicitWidth + 18
                height: 24
                radius: 12
                color: backend.flame === 1 ? Qt.rgba(1, 0.48, 0.27, 0.18)
                     : backend.flame === 0 ? Qt.rgba(0.36, 0.4, 0.45, 0.2)
                     : Qt.rgba(0.36, 0.4, 0.45, 0.2)
                border.width: 1
                border.color: backend.flame === 1 ? theme.high : theme.border
                Text {
                    id: flameTxt
                    anchors.centerIn: parent
                    text: backend.flame === 1 ? "● 开火中" : backend.flame === 0 ? "○ 已关火" : "○ 未知"
                    color: backend.flame === 1 ? theme.high : theme.text2
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Repeater {
                model: [
                    { "name": "大", "level": 14 },
                    { "name": "中", "level": 9 },
                    { "name": "小", "level": 1 }
                ]
                delegate: Rectangle {
                    Layout.fillWidth: true
                    height: 44
                    radius: theme.radiusBtn
                    readonly property bool active: backend.level === modelData.level
                    readonly property color tone: theme.levelColor(modelData.level)
                    color: active ? Qt.rgba(tone.r, tone.g, tone.b, 0.18) : "transparent"
                    border.width: active ? 2 : 1
                    border.color: active ? tone : theme.border
                    opacity: backend.pendingCmd === "level" ? 0.5 : 1.0

                    Text {
                        anchors.centerIn: parent
                        text: modelData.name
                        color: active ? tone : theme.text2
                        font.family: theme.fontCN
                        font.pixelSize: theme.fsCardTitle
                        font.weight: active ? Font.DemiBold : Font.Normal
                    }
                    MouseArea {
                        anchors.fill: parent
                        enabled: backend.pendingCmd !== "level"
                        cursorShape: Qt.PointingHandCursor
                        onClicked: backend.setLevel(card.targetFor(modelData.name))
                    }
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 6

            FlatButton {
                th: theme
                bordered: true
                Layout.fillWidth: true
                text: backend.pendingCmd === "flame" ? "下发中…" : "关左灶"
                enabled: backend.pendingCmd !== "flame" && backend.deviceStatus === "connected"
                onClicked: backend.flameOffLeft()
            }
            FlatButton {
                th: theme
                bordered: true
                Layout.fillWidth: true
                text: backend.pendingCmd === "flame" ? "下发中…" : "关右灶"
                enabled: backend.pendingCmd !== "flame" && backend.deviceStatus === "connected"
                onClicked: backend.flameOffRight()
            }
            FlatButton {
                th: theme
                bordered: true
                Layout.fillWidth: true
                text: backend.pendingCmd === "flame" ? "下发中…" : "全部关火"
                enabled: backend.pendingCmd !== "flame" && backend.deviceStatus === "connected"
                normalColor: theme.danger
                hoverColor: theme.danger
                onClicked: backend.flameOff()
            }
        }

        Text {
            Layout.fillWidth: true
            text: "设备只把档位与关火字节原样写进 0xCC 帧；"
                  + "「大/中/小」的映射与关哪一侧的判断都在本机。"
                  + "模块仅回报一个共用档位和一个检火位，无法区分左右灶各自状态。"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        Text {
            Layout.fillWidth: true
            text: "当前：" + backend.levelName
                  + " · 下发 0x" + ("0" + backend.level.toString(16).toUpperCase()).slice(-2)
                  + " · 回显 0x" + ("0" + backend.levelEcho.toString(16).toUpperCase()).slice(-2)
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        BusyIndicator {
            Layout.alignment: Qt.AlignHCenter
            running: backend.pendingCmd === "level" || backend.pendingCmd === "flame"
            visible: running
            implicitHeight: 24
        }
    }
}
