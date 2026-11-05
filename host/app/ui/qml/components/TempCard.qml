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

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "灶台温度"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsCardTitle
                Layout.fillWidth: true
            }
            Rectangle {
                width: stateTxt.implicitWidth + 16
                height: 22
                radius: 11
                color: Qt.rgba(theme.tempColor(backend.tempState).r,
                               theme.tempColor(backend.tempState).g,
                               theme.tempColor(backend.tempState).b, 0.16)
                Text {
                    id: stateTxt
                    anchors.centerIn: parent
                    text: backend.tempState === "over" ? "超限"
                        : backend.tempState === "warn" ? "预警"
                        : backend.tempState === "unknown" ? "未知" : "正常"
                    color: theme.tempColor(backend.tempState)
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                }
            }
        }

        RowLayout {
            spacing: 6
            Layout.fillWidth: true
            Text {
                text: backend.tempValid ? backend.tempC.toFixed(1) : "--"
                color: theme.tempColor(backend.tempState)
                font.family: theme.fontMono
                font.pixelSize: theme.fsTemp
                font.weight: Font.DemiBold
            }
            Text {
                text: "℃"
                color: theme.text2
                font.family: theme.fontMono
                font.pixelSize: theme.fsCardTitle
                Layout.alignment: Qt.AlignBottom
                Layout.bottomMargin: 10
            }
            // 模块温度是 1 字节（0~255℃），烧到顶会回绕；上位机保持在 255 并在此标注，
            // 否则用户会以为「温度突然变 0」是传感器坏了（E-036）
            Text {
                visible: backend.tempCapped
                text: "量程上限"
                color: theme.warning
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                Layout.alignment: Qt.AlignBottom
                Layout.bottomMargin: 12
            }
            Item { Layout.fillWidth: true }
            ColumnLayout {
                spacing: 0
                Text {
                    text: "阈值 " + backend.threshold.toFixed(0) + "℃"
                    color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux
                    Layout.alignment: Qt.AlignRight
                }
                Text {
                    text: "原始值 " + backend.tempRaw
                    color: theme.text2; font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    Layout.alignment: Qt.AlignRight
                }
            }
        }

        // 60 秒温度曲线
        Item {
            Layout.fillWidth: true
            Layout.preferredHeight: 92

            Canvas {
                id: chart
                anchors.fill: parent
                onPaint: {
                    var ctx = getContext("2d")
                    ctx.reset()
                    var w = width, h = height
                    if (w <= 0 || h <= 0) return

                    ctx.lineWidth = 1
                    ctx.strokeStyle = Qt.rgba(1, 1, 1, 0.06)
                    for (var i = 0; i <= 3; ++i) {
                        var gy = (h - 8) * i / 3 + 4
                        ctx.beginPath(); ctx.moveTo(0, gy); ctx.lineTo(w, gy); ctx.stroke()
                    }

                    var vals = backend.tempValues
                    var rng = backend.tempRange
                    var lo = rng[0], hi = rng[1]
                    var thr = backend.threshold
                    lo = Math.min(lo, thr - 5)
                    hi = Math.max(hi, thr + 5)
                    if (hi - lo < 10) hi = lo + 10

                    // 阈值虚线
                    var ty = h - 4 - (thr - lo) / (hi - lo) * (h - 8)
                    ctx.setLineDash([4, 4])
                    ctx.strokeStyle = Qt.rgba(1, 0.36, 0.36, 0.7)
                    ctx.beginPath(); ctx.moveTo(0, ty); ctx.lineTo(w, ty); ctx.stroke()
                    ctx.setLineDash([])

                    if (vals.length < 2) return

                    var step = w / Math.max(1, backend.historySeconds - 1)
                    var startX = w - (vals.length - 1) * step
                    ctx.strokeStyle = backend.tempState === "over" ? "#FF5C5C"
                                   : backend.tempState === "warn" ? "#F5A623" : "#2ECC71"
                    ctx.lineWidth = 2
                    ctx.beginPath()
                    for (var k = 0; k < vals.length; ++k) {
                        var x = startX + k * step
                        var y = h - 4 - (Math.min(Math.max(vals[k], lo), hi) - lo) / (hi - lo) * (h - 8)
                        if (k === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y)
                    }
                    ctx.stroke()

                    // 末端点
                    var lx = startX + (vals.length - 1) * step
                    var ly = h - 4 - (Math.min(Math.max(vals[vals.length - 1], lo), hi) - lo) / (hi - lo) * (h - 8)
                    ctx.fillStyle = ctx.strokeStyle
                    ctx.beginPath(); ctx.arc(lx, ly, 3, 0, Math.PI * 2); ctx.fill()
                }
            }

            Connections {
                target: backend
                function onStateChanged() { chart.requestPaint() }
            }
        }

        Text {
            Layout.fillWidth: true
            text: "最近 " + backend.historySeconds + " 秒 · 红线为预警阈值"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
        }
    }
}
