import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: card
    property var theme
    signal startClicked()
    signal stopClicked()
    implicitHeight: content.implicitHeight + 24

    color: theme.card
    radius: theme.radiusCard
    border.width: 1
    border.color: backend.recording ? theme.danger : theme.border

    function moduleSummary(mask) {
        var parts = []
        if (mask & 1) parts.push("视频")
        if (mask & 2) parts.push("温度")
        if (mask & 4) parts.push("灶台状态")
        if (mask & 8) parts.push("帧率")
        return parts.length ? parts.join(" / ") : "未选择"
    }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        spacing: 10

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "录制"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsCardTitle
                Layout.fillWidth: true
            }
            Rectangle {
                width: recTxt.implicitWidth + 18
                height: 22
                radius: 11
                color: backend.recording ? Qt.rgba(1, 0.36, 0.36, 0.18) : "transparent"
                border.width: 1
                border.color: backend.recording ? theme.danger : theme.border
                Text {
                    id: recTxt
                    anchors.centerIn: parent
                    text: backend.recording ? "● 录制中" : "○ 空闲"
                    color: backend.recording ? theme.danger : theme.text2
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                }
            }
        }

        Button {
            Layout.fillWidth: true
            height: 40
            text: backend.recording ? "停止并保存" : "开始录制"
            highlighted: !backend.recording
            onClicked: backend.recording ? card.stopClicked() : card.startClicked()
        }

        Text {
            Layout.fillWidth: true
            text: "保存模块：" + card.moduleSummary(backend.recordModules)
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        Text {
            Layout.fillWidth: true
            visible: backend.recording || backend.recordDropped > 0
            text: {
                var s = "已录制 " + backend.recordElapsed + " 秒 · "
                        + (backend.recordSize / 1048576).toFixed(2) + " MB"
                if (backend.recordDropped > 0)
                    s += " · 丢帧 " + backend.recordDropped
                return s
            }
            color: backend.recordDropped > 0 ? theme.warning : theme.text
            font.family: theme.fontMono
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        RowLayout {
            Layout.fillWidth: true
            visible: !backend.recording && backend.lastSaveDir.length > 0
            Text {
                Layout.fillWidth: true
                text: backend.lastSaveDir
                color: theme.success
                font.family: theme.fontMono
                font.pixelSize: theme.fsAux
                elide: Text.ElideMiddle
            }
            FlatButton {
                th: theme
                text: "打开"
                onClicked: backend.openPath(backend.lastSaveDir)
            }
        }
    }
}
