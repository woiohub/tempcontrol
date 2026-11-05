import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: pane
    property var theme
    property bool statsOn: true
    signal recordClicked()
    signal screenshotClicked()
    signal fullscreenClicked()

    color: theme.card
    radius: theme.radiusCard
    border.width: 1
    border.color: backend.tempState === "over" ? theme.danger : theme.border

    // 高温时的呼吸描边（频率 0.5Hz，不超过 1Hz 以免视觉疲劳）
    Rectangle {
        anchors.fill: parent
        anchors.margins: -1
        radius: pane.radius + 1
        color: "transparent"
        border.width: 2
        border.color: theme.danger
        visible: backend.tempState === "over"
        SequentialAnimation on opacity {
            running: backend.tempState === "over"
            loops: Animation.Infinite
            NumberAnimation { to: 0.15; duration: 1000; easing.type: Easing.InOutQuad }
            NumberAnimation { to: 0.9; duration: 1000; easing.type: Easing.InOutQuad }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 10
        spacing: 8

        // ---------------- 画面区
        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true

            Image {
                id: video
                anchors.fill: parent
                fillMode: Image.PreserveAspectFit
                cache: false
                asynchronous: false
                smooth: true
                source: backend.frameVersion > 0 ? "image://video/frame?v=" + backend.frameVersion : ""
            }

            // 无画面遮罩：判据是"有没有新帧在进来"（backend.videoLive），
            // **不是**视频 socket 是否连着。USB 摄像头出图时 socket 本来就不在；
            // ESP32 视频通道闪断时画面也常常还在出——按 socket 判会一边出图
            // 一边盖"信号中断"，还压暗画面（E-046）。
            Rectangle {
                anchors.fill: parent
                visible: !backend.videoLive
                color: Qt.rgba(0, 0, 0, backend.frameVersion > 0 ? 0.55 : 0.85)
                radius: 6

                ColumnLayout {
                    anchors.centerIn: parent
                    spacing: 10
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: "◍"
                        color: "#4A5560"
                        font.pixelSize: 42
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: backend.videoSourceActive ? "等待画面…" : "没有视频源"
                        // 视频区底色恒为黑（画面/占位都是深色），这里不能用主题文字色：
                        // 浅色主题的深灰字压在黑底上几乎不可读（E-039）
                        color: "#E6EDF3"
                        font.family: theme.fontCN
                        font.pixelSize: theme.fsCardTitle
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: backend.videoSourceActive
                              ? "视频源在线，正在等新帧"
                              : "请确认摄像头上电 / 网络连通，或在「设置 → 视频源」换一路"
                        color: "#8B98A5"
                        font.family: theme.fontCN
                        font.pixelSize: theme.fsAux
                    }
                }
            }

            // 左上：画面参数
            Rectangle {
                anchors.left: parent.left
                anchors.top: parent.top
                anchors.margins: 10
                width: infoRow.implicitWidth + 20
                height: 26
                radius: 6
                color: Qt.rgba(0, 0, 0, 0.55)
                visible: pane.statsOn && backend.frameVersion > 0

                RowLayout {
                    id: infoRow
                    anchors.centerIn: parent
                    spacing: 12
                    Text {
                        text: "FPS " + backend.fpsActual.toFixed(1)
                        color: "#E6EDF3"; font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                    Text {
                        // 分辨率从真实帧算，别写死：USB 摄像头是 640×480，
                        // 写死 320×240 会让人以为画面被降采样了
                        text: video.implicitWidth > 0
                              ? Math.round(video.implicitWidth) + "×" + Math.round(video.implicitHeight)
                              : "—"
                        color: "#B4B2A9"; font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                    Text {
                        // 画面来自哪一路：ESP32-CAM 走网络，本机 USB 延迟必然接近 0
                        visible: backend.videoSource !== ""
                        text: backend.videoSource
                        color: "#B4B2A9"; font.family: theme.fontCN; font.pixelSize: theme.fsAux
                    }
                    Text {
                        text: backend.bitrateKbps + " kb/s"
                        color: "#B4B2A9"; font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                    Text {
                        text: "延迟 " + backend.latencyMs + "ms"
                        color: backend.latencyMs > 300 ? "#EF9F27" : "#B4B2A9"
                        font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                    Text {
                        text: "丢帧 " + backend.dropCount
                        color: backend.dropCount > 0 ? "#EF9F27" : "#B4B2A9"
                        font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                }
            }

            // 右上：录制指示 / 高温角标
            Rectangle {
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: 10
                width: recRow.implicitWidth + 20
                height: 26
                radius: 6
                color: Qt.rgba(0, 0, 0, 0.55)
                visible: backend.recording

                RowLayout {
                    id: recRow
                    anchors.centerIn: parent
                    spacing: 8
                    Rectangle {
                        width: 9; height: 9; radius: 5
                        color: theme.danger
                        SequentialAnimation on opacity {
                            running: backend.recording
                            loops: Animation.Infinite
                            NumberAnimation { to: 0.2; duration: 700 }
                            NumberAnimation { to: 1.0; duration: 700 }
                        }
                    }
                    Text {
                        text: "REC " + formatTime(backend.recordElapsed) + "  " + (backend.recordSize / 1048576).toFixed(1) + " MB"
                        color: "#E6EDF3"; font.family: theme.fontMono; font.pixelSize: theme.fsAux
                    }
                }
            }

            Rectangle {
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.topMargin: backend.recording ? 44 : 10
                anchors.rightMargin: 10
                width: 86
                height: 26
                radius: 6
                color: theme.danger
                visible: backend.tempState === "over"
                Text {
                    anchors.centerIn: parent
                    text: "高温预警"
                    color: "#fff"
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                    font.weight: Font.DemiBold
                }
            }
        }

        // ---------------- 底部工具栏
        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            FlatButton {
                th: theme
                bordered: true
                text: backend.recording ? "停止录制" : "开始录制"
                normalColor: backend.recording ? theme.danger : theme.primary
                hoverColor: backend.recording ? theme.danger : theme.primary
                onClicked: pane.recordClicked()
            }
            FlatButton {
                th: theme
                bordered: true
                text: "截图"
                onClicked: pane.screenshotClicked()
            }
            FlatButton {
                th: theme
                bordered: true
                text: pane.statsOn ? "隐藏统计" : "显示统计"
                onClicked: pane.statsOn = !pane.statsOn
            }
            FlatButton {
                th: theme
                bordered: true
                text: "全屏"
                onClicked: pane.fullscreenClicked()
            }
            Item { Layout.fillWidth: true }
            Text {
                text: "Ctrl+R 录制 · F11 全屏 · Ctrl+, 设置"
                color: "#8B98A5"        /* 压在视频画面上，固定浅色，不跟随主题 */
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
            }
        }
    }

    function formatTime(sec) {
        var m = Math.floor(sec / 60)
        var s = sec % 60
        return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s
    }
}
