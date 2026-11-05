import QtQuick
import QtQuick.Controls

// 主题化复选框：Basic 样式的指示器与文字都用调色板默认色，
// 深色主题下就是"白方块 + 深色字压在深色底"，文字几乎看不见（同 E-031 的坑）。
// 属性名必须叫 th —— 叫 theme 会与实例化处的 `theme: theme` 自赋值形成绑定环路。
CheckBox {
    id: cb
    property var th

    spacing: 6
    font.family: th.fontCN
    font.pixelSize: th.fsAux

    contentItem: Text {
        text: cb.text
        color: cb.enabled ? (cb.checked ? th.text : th.text2) : th.text2
        font: cb.font
        leftPadding: cb.indicator.width + cb.spacing
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    indicator: Rectangle {
        x: cb.leftPadding
        y: cb.topPadding + (cb.availableHeight - height) / 2
        implicitWidth: 16
        implicitHeight: 16
        radius: 3
        color: cb.checked ? th.primary : "transparent"
        border.width: 1
        border.color: cb.checked ? th.primary : th.border

        Text {
            anchors.centerIn: parent
            visible: cb.checked
            text: "✓"
            color: "#FFFFFF"
            font.pixelSize: 11
            font.bold: true
        }
    }
}
