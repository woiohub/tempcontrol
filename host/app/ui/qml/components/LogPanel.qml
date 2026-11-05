import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: panel
    property var theme
    property var model
    property bool collapsed: false
    property bool paused: false
    signal toggleCollapse()
    signal exportClicked()
    signal clearClicked()

    color: theme.panel
    border.width: 0

    Rectangle {
        anchors.top: parent.top
        width: parent.width
        height: 1
        color: theme.border
    }

    function scrollToEnd() {
        if (!paused) logList.positionViewAtEnd()
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        // ---------------- 标题栏
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 36
            color: "transparent"

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 16
                spacing: 12

                Text {
                    text: "运行日志"
                    color: theme.text
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsBody
                }
                Text {
                    text: (panel.model ? panel.model.count : 0) + " / 200"
                    color: theme.text2
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                }

                Item { Layout.fillWidth: true }

                FlatButton {
                    th: theme
                    text: panel.paused ? "继续滚动" : "暂停滚动"
                    onClicked: panel.paused = !panel.paused
                }
                FlatButton {
                    th: theme
                    text: "清空"
                    onClicked: panel.clearClicked()
                }
                FlatButton {
                    th: theme
                    text: "导出"
                    onClicked: panel.exportClicked()
                }
                FlatButton {
                    th: theme
                    text: panel.collapsed ? "展开 ▲" : "收起 ▼"
                    onClicked: panel.toggleCollapse()
                }
            }
        }

        // ---------------- 日志列表
        ListView {
            id: logList
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: !panel.collapsed
            clip: true
            model: panel.model
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }
            leftMargin: 16
            rightMargin: 16

            delegate: RowLayout {
                width: logList.width - 32
                spacing: 10
                height: Math.max(18, msgText.implicitHeight)
                Text {
                    text: model.time
                    color: theme.text2
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                }
                Text {
                    text: model.level
                    color: model.level === "ERROR" ? theme.danger
                         : model.level === "WARN" ? theme.warning
                         : model.level === "DEBUG" ? theme.disabled : theme.success
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                    Layout.preferredWidth: 48
                }
                Text {
                    text: "[" + model.module + "]"
                    color: theme.text2
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                    Layout.preferredWidth: 96
                    elide: Text.ElideRight
                }
                Text {
                    id: msgText
                    Layout.fillWidth: true
                    text: model.message
                    color: theme.text
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                    wrapMode: Text.WordWrap
                }
            }
        }

        Text {
            Layout.fillWidth: true
            Layout.topMargin: 10
            visible: !panel.collapsed && panel.model && panel.model.count === 0
            text: "暂无日志。连接设备后，设备侧日志会实时汇聚到这里。"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            horizontalAlignment: Text.AlignHCenter
        }

        Text {
            Layout.fillWidth: true
            Layout.leftMargin: 16
            Layout.bottomMargin: 6
            visible: panel.collapsed && panel.model && panel.model.count > 0
            text: panel.model.count > 0 ? ("[" + panel.model.get(panel.model.count - 1).module + "] "
                  + panel.model.get(panel.model.count - 1).message) : ""
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            elide: Text.ElideRight
        }
    }
}
