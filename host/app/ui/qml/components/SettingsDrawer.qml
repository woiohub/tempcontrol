import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

Drawer {
    id: drawer
    property var theme
    signal apply(var form)
    signal requestRefresh()
    signal rebootRequested()

    edge: Qt.RightEdge
    width: Math.min(440, parent ? parent.width * 0.45 : 440)
    height: parent ? parent.height : 600

    property bool sniffing: false
    property var localIps: []
    property var usbList: []        // 本机摄像头（枚举在后台线程，结果由信号推回来，界面不卡）

    Connections {
        target: backend
        // refreshUsbCameras() 立即返回缓存、探测在后台做，完成后用这个信号刷新下拉框
        function onUsbCamerasChanged(list) { drawer.usbList = list }
    }

    background: Rectangle { color: theme.panel }

    function hydrate(cfg) {
        if (!cfg) return
        ssidField.text = cfg.ssid || ""
        passField.text = cfg.password || ""
        hostIpField.text = cfg.host_ip || ""
        ctrlPortField.text = cfg.ctrl_port || 8888
        videoPortField.text = cfg.video_port || 8889
        fpsField.text = cfg.fps || 15
        qualityField.text = cfg.jpeg_q || 10
    }

    onOpened: {
        // 本机监听：默认 0.0.0.0（所有网卡）+ 上次端口，用户可改
        listenBindField.text = backend.bindIp || "0.0.0.0"
        listenPortField.text = String(backend.lastPort || 8888)
        drawer.localIps = backend.localAddresses()
        outDirField.text = backend.outDir
        drawer.requestRefresh()
    }

    function applyListen() {
        var p = parseInt(listenPortField.text || "8888")
        if (!(p >= 1024 && p <= 65535)) {
            backend.showToast("error", "端口范围 1024~65535")
            return
        }
        backend.startServer(listenBindField.text, p)
        listenBindField.text = backend.bindIp
        listenPortField.text = String(backend.lastPort || 8888)
        // 抽屉盖住顶栏，看不到「本机监听」的变化，这里给个即时反馈；
        // 真绑定失败时 _on_listen_changed 会再弹一条 error 覆盖它
        backend.showToast("success", "已按 " + backend.bindIp + ":" + backend.lastPort + " 重新监听")
    }

    function applyOutDir() {
        backend.setOutDir(outDirField.text)
        outDirField.text = backend.outDir
    }

    Flickable {
        anchors.fill: parent
        contentHeight: form.implicitHeight + 40
        clip: true

        ColumnLayout {
            id: form
            x: 16
            y: 16
            width: drawer.width - 32
            spacing: 12

            Text {
                text: "设置"
                color: theme.text
                font.family: theme.fontCN
                font.pixelSize: theme.fsTitle
            }
            Text {
                Layout.fillWidth: true
                text: "上半部分是上位机自己的监听与保存设置；下半部分的设备参数会立即下发并写入设备 NVS。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            // ---- 本机监听（上位机是服务端，设备主动连过来）
            Text { text: "本机监听"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            Text {
                Layout.fillWidth: true
                text: "启动即按下面地址监听，设备上电后主动连过来。改端口会立即重启控制与视频两条监听；"
                      + "设备侧要有同样的端口才能连上（见下方「设备网络参数」）。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                TextField {
                    id: listenBindField
                    Layout.fillWidth: true
                    placeholderText: "0.0.0.0（所有网卡）"
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: listenBindField.activeFocus ? theme.primary : theme.border
                    }
                }
                TextField {
                    id: listenPortField
                    Layout.preferredWidth: 88
                    validator: IntValidator { bottom: 1024; top: 65535 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: listenPortField.activeFocus ? theme.primary : theme.border
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                text: {
                    var typed = parseInt(listenPortField.text)
                    var pending = typed > 0 && typed !== backend.lastPort
                    var vp = pending ? typed + 1 : backend.videoPort
                    return "视频端口固定 = 控制端口 + 1 → " + vp + (pending ? "（应用后生效）" : "")
                }
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            Text {
                Layout.fillWidth: true
                text: "本机可用地址：" + (drawer.localIps.length > 0
                      ? drawer.localIps.join("   ") : "未检测到（检查网卡是否联网）")
                color: theme.primary
                font.family: theme.fontMono
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                FlatButton {
                    th: theme
                    bordered: true
                    Layout.fillWidth: true
                    text: "应用并重启监听"
                    normalColor: theme.primary
                    hoverColor: theme.primary
                    onClicked: drawer.applyListen()
                }
                FlatButton {
                    th: theme
                    bordered: true
                    Layout.fillWidth: true
                    text: "停止监听"
                    enabled: backend.deviceStatus !== "disconnected"
                    onClicked: backend.stopServer()
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            // ---- 视频源：ESP32 摄像头节点 与 本机 USB 摄像头 二选一
            Text { text: "视频源"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            Text {
                Layout.fillWidth: true
                text: backend.camOnline
                      ? "摄像头设备在线 " + backend.camPeer + "（fw " + backend.camFw + "）"
                      : "摄像头设备未接入"
                color: backend.camOnline ? theme.success : theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 6
                FlatButton {
                    th: theme
                    bordered: true
                    Layout.fillWidth: true
                    text: "ESP32-CAM"
                    normalColor: backend.cameraSource === "esp32" ? theme.primary : theme.text2
                    hoverColor: theme.primary
                    onClicked: backend.setCameraSource("esp32")
                }
                FlatButton {
                    th: theme
                    bordered: true
                    Layout.fillWidth: true
                    text: "本机 USB"
                    normalColor: backend.cameraSource === "usb" ? theme.primary : theme.text2
                    hoverColor: theme.primary
                    onClicked: {
                        backend.setCameraSource("usb")
                        if (drawer.usbList.length === 0) drawer.usbList = backend.refreshUsbCameras()
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                visible: backend.cameraSource === "esp32" && !backend.camOnline
                text: "摄像头设备未接入：请给 ESP32-CAM 上电/联网；不接 ESP32-CAM 时请改选「本机 USB」。"
                color: theme.warning
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Text {
                    Layout.fillWidth: true
                    text: backend.usbActive
                          ? "本机摄像头 #" + backend.usbIndex + " 正在出图"
                          : "本机摄像头未启用"
                    color: backend.usbActive ? theme.success : theme.text2
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                }
                FlatButton {
                    th: theme
                    bordered: true
                    text: "检测本机摄像头"
                    onClicked: drawer.usbList = backend.refreshUsbCameras()
                }
            }

            ColumnLayout {
                Layout.fillWidth: true
                spacing: 6
                Repeater {
                    model: drawer.usbList
                    FlatButton {
                        th: theme
                        bordered: true
                        Layout.fillWidth: true
                        text: modelData.label
                              + (backend.usbActive && backend.usbIndex === modelData.index ? "  ✓ 使用中" : "")
                        normalColor: (backend.usbIndex === modelData.index) ? theme.primary : theme.text2
                        hoverColor: theme.primary
                        onClicked: {
                            backend.setCameraSource("usb")
                            backend.setUsbCamera(modelData.index)
                        }
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                visible: drawer.usbList.length === 0
                text: "点「检测本机摄像头」扫描电脑上已连接的 USB 摄像头。"
                      + "视频源不会自动切换：选了哪一路就只用哪一路，另一路即使在推流也不上屏。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            // ---- 设备侧参数（下发 NVS）
            Text { text: "设备网络参数"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            GridLayout {
                Layout.fillWidth: true
                columns: 2
                columnSpacing: 8
                rowSpacing: 8

                Text { text: "WiFi SSID"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: ssidField
                    Layout.fillWidth: true
                    placeholderText: "必填"
                    color: theme.text
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: ssidField.activeFocus ? theme.primary : theme.border
                    }
                }

                Text { text: "WiFi 密码"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                RowLayout {
                    Layout.fillWidth: true
                    TextField {
                        id: passField
                        Layout.fillWidth: true
                        echoMode: showPass.checked ? TextInput.Normal : TextInput.Password
                        color: theme.text
                        background: Rectangle {
                            color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                            border.color: passField.activeFocus ? theme.primary : theme.border
                        }
                    }
                    FlatCheckBox {
                        id: showPass
                        th: theme
                        text: "显示"
                    }
                }

                Text { text: "上位机 IP"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: hostIpField
                    Layout.fillWidth: true
                    placeholderText: "192.168.1.100"
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: hostIpField.activeFocus ? theme.primary : theme.border
                    }
                }

                Text { text: "控制端口"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: ctrlPortField
                    Layout.fillWidth: true
                    validator: IntValidator { bottom: 1024; top: 65535 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: ctrlPortField.activeFocus ? theme.primary : theme.border
                    }
                }

                Text { text: "视频端口"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: videoPortField
                    Layout.fillWidth: true
                    validator: IntValidator { bottom: 1024; top: 65535 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: videoPortField.activeFocus ? theme.primary : theme.border
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            // ---- 采集
            Text { text: "采集参数"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            GridLayout {
                Layout.fillWidth: true
                columns: 2
                columnSpacing: 8
                rowSpacing: 8

                Text { text: "采集帧率 FPS"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: fpsField
                    Layout.fillWidth: true
                    validator: IntValidator { bottom: 1; top: 30 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: fpsField.activeFocus ? theme.primary : theme.border
                    }
                }

                Text { text: "JPEG 质量"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: qualityField
                    Layout.fillWidth: true
                    validator: IntValidator { bottom: 6; top: 40 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: qualityField.activeFocus ? theme.primary : theme.border
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                text: "温度阈值与火力档位策略由上位机负责，不下发设备；设备只接收串口转发指令。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            // ---- 保存（纯上位机偏好，不下发设备）
            Text { text: "数据保存"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            Text {
                Layout.fillWidth: true
                text: "每次录制 / 截图都会在根目录下新建一个独立子目录，目录名 = 记录时间 + 模块，"
                      + "例如 20261103_003704_录制_视频+温度。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                TextField {
                    id: outDirField
                    Layout.fillWidth: true
                    placeholderText: "默认 " + backend.defaultOutDir()
                    color: theme.text
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1
                        border.color: outDirField.activeFocus ? theme.primary : theme.border
                    }
                }
                Button {
                    text: "浏览"
                    onClicked: outDirDialog.open()
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Button {
                    Layout.fillWidth: true
                    text: "应用目录"
                    highlighted: true
                    onClicked: drawer.applyOutDir()
                }
                Button {
                    Layout.fillWidth: true
                    text: "打开目录"
                    onClicked: backend.openPath(outDirField.text || backend.outDir)
                }
                Button {
                    Layout.fillWidth: true
                    text: "恢复默认"
                    onClicked: outDirField.text = backend.defaultOutDir()
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Button {
                    Layout.fillWidth: true
                    text: "重新读取"
                    onClicked: drawer.requestRefresh()
                }
                Button {
                    Layout.fillWidth: true
                    text: backend.pendingCmd === "config" ? "下发中…" : "保存并下发"
                    highlighted: true
                    enabled: backend.deviceStatus === "connected" && backend.pendingCmd !== "config"
                    onClicked: drawer.apply({
                        "ssid": ssidField.text,
                        "password": passField.text,
                        "hostIp": hostIpField.text,
                        "ctrlPort": parseInt(ctrlPortField.text || "0"),
                        "videoPort": parseInt(videoPortField.text || "0"),
                        "fps": parseInt(fpsField.text || "0"),
                        "jpegQ": parseInt(qualityField.text || "0")
                    })
                }
            }

            Button {
                Layout.fillWidth: true
                text: "关闭"
                onClicked: drawer.close()
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            Text {
                text: "调试"
                color: theme.primary
                font.family: theme.fontCN
                font.pixelSize: theme.fsBody
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Text {
                    Layout.fillWidth: true
                    text: "串口抓包：把温控模块的原始字节以 hex 转发到日志面板，用于确认帧长与校验算法。"
                    color: theme.text2
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                    wrapMode: Text.WordWrap
                }
                Button {
                    text: drawer.sniffing ? "停止抓包" : "开始抓包"
                    enabled: backend.deviceStatus === "connected"
                    onClicked: {
                        drawer.sniffing = !drawer.sniffing
                        drawer.sniffing ? backend.startSniff() : backend.stopSniff()
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            Text {
                text: "危险操作"
                color: theme.danger
                font.family: theme.fontCN
                font.pixelSize: theme.fsBody
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Text {
                    Layout.fillWidth: true
                    text: "重启会中断视频与温控链路约 3 秒，灶台当前火力状态保持不变。"
                    color: theme.text2
                    font.family: theme.fontCN
                    font.pixelSize: theme.fsAux
                    wrapMode: Text.WordWrap
                }
                Button {
                    text: "重启设备"
                    enabled: backend.deviceStatus === "connected"
                    onClicked: drawer.rebootRequested()
                }
            }

            Item { Layout.preferredHeight: 24 }
        }
    }

    // 放在 Flickable 之外：FolderDialog 是独立弹窗，不参与抽屉的滚动布局
    FolderDialog {
        id: outDirDialog
        title: "选择数据保存根目录"
        onAccepted: {
            outDirField.text = backend.toLocalPath(selectedFolder.toString())
            drawer.applyOutDir()
        }
    }
}
