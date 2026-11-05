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

    property int draftThreshold: Math.round(backend.threshold)

    onDraftThresholdChanged: thresholdField.text = draftThreshold

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        spacing: 10

        Text {
            text: "安全设置"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsCardTitle
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            TextField {
                id: thresholdField
                Layout.fillWidth: true
                text: card.draftThreshold
                placeholderText: "预警阈值 0~1000"
                font.family: theme.fontMono
                font.pixelSize: theme.fsBody
                validator: IntValidator { bottom: 0; top: 1000 }
                color: theme.text
                background: Rectangle {
                    color: theme.cardHi
                    radius: theme.radiusBtn
                    border.width: 1
                    border.color: thresholdField.activeFocus ? theme.primary : theme.border
                }
            }
            Text {
                text: "℃"
                color: theme.text2
                font.family: theme.fontMono
                font.pixelSize: theme.fsBody
            }
            Button {
                text: "保存"
                enabled: thresholdField.acceptableInput
                highlighted: true
                onClicked: backend.applyThreshold(parseFloat(thresholdField.text))
            }
        }

        Rectangle {
            Layout.fillWidth: true
            height: 1
            color: theme.border
        }

        Text {
            Layout.fillWidth: true
            text: "超限自动降一档（大→中→小）；当前已是小火时不会自动关火，仅提醒手动处理。阈值判断与降档指令均由本机完成，下位机只负责串口转发。"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "高温提示音"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                Layout.fillWidth: true
            }
            Switch {
                checked: backend.alarmSound
                onToggled: backend.setAlarmSound(checked)
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "安全判断位置"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                Layout.fillWidth: true
            }
            Text {
                text: "上位机"
                color: theme.success
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "串口错误"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                Layout.fillWidth: true
            }
            Text {
                text: backend.uartErr
                color: backend.uartErr > 0 ? theme.warning : theme.text2
                font.family: theme.fontMono
                font.pixelSize: theme.fsAux
            }
        }
    }
}
