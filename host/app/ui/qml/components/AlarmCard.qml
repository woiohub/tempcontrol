import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: card
    property var theme
    property real temp: 0
    property real threshold: 0
    property int level: 0
    property string action: ""
    property int target: 0
    property string failMsg: ""

    signal manualAcknowledge()

    visible: false
    width: 320
    height: content.implicitHeight + 28
    radius: theme.radiusCard
    color: theme.panel
    border.width: 2
    border.color: theme.danger
    z: 90

    function show(t, th, lv, act, tgt) {
        temp = t
        threshold = th
        level = lv
        action = act
        target = tgt
        failMsg = ""
        visible = true
    }
    function markFailed(msg) {
        failMsg = msg
        visible = true
    }
    function dismiss() {
        visible = false
    }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 14
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "⚠ 高温预警"
                color: theme.danger
                font.family: theme.fontCN
                font.pixelSize: theme.fsCardTitle
                font.weight: Font.DemiBold
                Layout.fillWidth: true
            }
            FlatButton {
                th: theme
                text: "✕"
                implicitWidth: 28
                implicitHeight: 24
                leftPadding: 0
                rightPadding: 0
                onClicked: card.dismiss()
            }
        }

        Text {
            Layout.fillWidth: true
            text: card.temp.toFixed(1) + "℃ 超过阈值 " + card.threshold.toFixed(0) + "℃"
            color: theme.text
            font.family: theme.fontMono
            font.pixelSize: theme.fsBody
            wrapMode: Text.WordWrap
        }

        Text {
            Layout.fillWidth: true
            text: "当前档位：" + (card.level === 1 ? "小火" : card.level === 9 ? "中火"
                  : card.level === 14 ? "大火" : "关火")
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
        }

        Rectangle {
            Layout.fillWidth: true
            height: actionText.implicitHeight + 16
            radius: theme.radiusBtn
            color: (card.action === "downgraded" && card.failMsg === "")
                   ? Qt.rgba(1, 0.36, 0.36, 0.12) : Qt.rgba(0.96, 0.65, 0.14, 0.12)
            border.width: 1
            border.color: (card.action === "downgraded" && card.failMsg === "")
                          ? theme.danger : theme.warning

            Text {
                id: actionText
                anchors.centerIn: parent
                width: parent.width - 20
                text: {
                    if (card.failMsg !== "")
                        return "自动降档失败：" + card.failMsg + "。请立即手动降档或关火！"
                    if (card.action === "downgraded")
                        return "系统动作：已自动下调至" + (card.target === 9 ? "中火" : card.target === 1 ? "小火" : "—") + "档"
                    if (card.action === "already_off")
                        return "灶台已处于关火状态，不下发任何指令。请检查测温是否异常或加强散热。"
                    return "当前已是小火，无法自动降档。请立即手动关火！"
                }
                color: (card.action === "downgraded" && card.failMsg === "")
                       ? theme.danger : theme.warning
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Button {
                Layout.fillWidth: true
                text: "我知道了"
                onClicked: {
                    card.manualAcknowledge()
                    card.dismiss()
                }
            }
            Button {
                Layout.fillWidth: true
                text: "查看日志"
                onClicked: card.dismiss()
            }
        }
    }
}
