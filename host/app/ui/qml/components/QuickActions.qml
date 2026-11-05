import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: card
    property var theme
    signal exportClicked()
    implicitHeight: content.implicitHeight + 24

    color: theme.card
    radius: theme.radiusCard
    border.width: 1
    border.color: theme.border

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        Text {
            text: "快捷操作"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsCardTitle
        }

        GridLayout {
            Layout.fillWidth: true
            columns: 2
            columnSpacing: 8
            rowSpacing: 8

            Button {
                Layout.fillWidth: true
                text: "打开保存目录"
                onClicked: backend.openPath(backend.outDir)
            }
            Button {
                Layout.fillWidth: true
                text: "导出日志"
                onClicked: card.exportClicked()
            }
            Button {
                Layout.fillWidth: true
                text: "立即重连"
                onClicked: backend.reconnect()
            }
            Button {
                Layout.fillWidth: true
                text: "同步时间"
                onClicked: backend.syncTime()
            }
        }

        Text {
            Layout.fillWidth: true
            text: "设备 " + (backend.devId || "—") + " · 固件 " + (backend.firmware || "—")
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            elide: Text.ElideRight
        }
    }
}
