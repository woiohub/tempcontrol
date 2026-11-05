import QtQuick
import QtQuick.Controls

/*
 * 主题化扁平按钮。
 *
 * 为什么不用裸 `Button { flat: true }`：Qt Quick Controls 的 Basic 样式会用调色板的
 * 默认文字色（深灰），在深色主题下就是"深字压深底"，整排按钮几乎看不见（E-031）。
 * 这里显式指定 contentItem / background，保证两套主题下都有足够对比度。
 */
Button {
    id: btn

    // 注意：不能叫 theme —— 实例化处写 `theme: theme` 时，右侧会优先解析成
    // 组件自身的同名属性，形成自赋值 → "Binding loop detected"
    property var th                     // 传入 Main.qml 的 th 令牌对象
    property color normalColor: th ? th.text2 : "#8B98A5"
    property color hoverColor: th ? th.text : "#E6EDF3"
    // 默认无边框（纯文字按钮）。并排的动作按钮建议打开：禁用态只剩暗色文字时，
    // 没有边框就看不出这是按钮、也看不出有几个（E-039）。
    property bool bordered: false

    flat: true
    padding: 0
    leftPadding: 8
    rightPadding: 8
    implicitHeight: 26
    implicitWidth: Math.max(48, contentItem.implicitWidth + 16)

    contentItem: Text {
        text: btn.text
        color: !btn.enabled
               ? (btn.th ? btn.th.disabled : "#5B6673")
               : (btn.hovered || btn.down ? btn.hoverColor : btn.normalColor)
        font.family: btn.th ? btn.th.fontCN : "Microsoft YaHei"
        font.pixelSize: btn.th ? btn.th.fsAux : 12
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    background: Rectangle {
        radius: btn.th ? btn.th.radiusBtn : 8
        color: btn.hovered && btn.enabled
               ? (btn.th ? btn.th.cardHi : "#22303D")
               : "transparent"
        border.width: (btn.bordered || (btn.hovered && btn.enabled)) ? 1 : 0
        border.color: btn.th ? btn.th.border : "transparent"
    }
}
