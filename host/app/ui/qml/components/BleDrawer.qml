import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Drawer {
    id: drawer
    property var theme
    property var devices: []
    property string connectedAddress: ""
    property bool busy: false

    signal scanRequested()
    signal connectRequested(string address)
    signal writeRequested(string ssid, string pass, string hostIp, int fps)
    signal disconnectRequested()
    signal readRequested()

    edge: Qt.RightEdge
    width: Math.min(420, parent ? parent.width * 0.45 : 420)
    height: parent ? parent.height : 600

    background: Rectangle { color: theme.panel }

    function setDevices(list) {
        devices = list
    }

    Connections {
        target: backend
        function onBleConfigText(text) { configArea.text = text }
        function onBleStatusText(text) { statusArea.text = text }
        function onBleBusyChanged(b) { drawer.busy = b }
        function onStateChanged() {
            drawer.connectedAddress = ""
        }
    }

    Flickable {
        anchors.fill: parent
        contentHeight: body.implicitHeight + 40
        clip: true

        ColumnLayout {
            id: body
            x: 16
            y: 16
            width: drawer.width - 32
            spacing: 12

            Text {
                text: "蓝牙配网"
                color: theme.text
                font.family: theme.fontCN
                font.pixelSize: theme.fsTitle
            }
            Text {
                Layout.fillWidth: true
                text: "WiFi 连续连接失败后设备会自动开启蓝牙。写入配置后设备将重连 WiFi 并自动关闭蓝牙。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                Button {
                    Layout.fillWidth: true
                    text: drawer.busy ? "扫描中…" : "扫描设备"
                    enabled: !drawer.busy
                    highlighted: true
                    onClicked: drawer.scanRequested()
                }
                Button {
                    Layout.fillWidth: true
                    text: "断开"
                    onClicked: drawer.disconnectRequested()
                }
            }

            ListView {
                id: deviceList
                objectName: "bleDeviceList"
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(160, Math.max(52, drawer.devices.length * 52))
                model: drawer.devices
                clip: true

                delegate: Rectangle {
                    width: ListView.view.width
                    height: 48
                    radius: theme.radiusBtn
                    color: theme.card
                    border.width: 1
                    border.color: theme.border

                    RowLayout {
                        anchors.fill: parent
                        anchors.margins: 8
                        ColumnLayout {
                            spacing: 0
                            Layout.fillWidth: true
                            Text {
                                text: modelData.name || "(未广播名称)"
                                color: theme.text
                                font.family: theme.fontCN
                                font.pixelSize: theme.fsBody
                                elide: Text.ElideRight
                                Layout.fillWidth: true
                            }
                            Text {
                                // RSSI 为 0 表示该平台没给信号强度，别显示成 "0 dBm" 误导用户
                                text: (modelData.matched === "unknown" ? "未识别 · " : "") + modelData.address
                                      + (modelData.rssi ? "   " + modelData.rssi + " dBm" : "   信号未知")
                                      + (modelData.matched === "service" ? "   ✓ 灶台服务" : "")
                                      + (modelData.matched === "unknown" ? "   （连接时校验）" : "")
                                color: theme.text2
                                font.family: theme.fontMono
                                font.pixelSize: theme.fsAux
                                elide: Text.ElideRight
                                Layout.fillWidth: true
                            }
                        }
                        Button {
                            text: "连接"
                            enabled: !drawer.busy
                            onClicked: drawer.connectRequested(modelData.address)
                        }
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                // 一台我方设备都没认出来时，列表里是「附近可见但未识别」的兜底卡，
                // 得说清楚它们是什么、连上去会怎样，否则用户会以为扫描坏了。
                visible: drawer.devices.length > 0 && drawer.devices[0].matched === "unknown"
                text: "未识别到灶台设备，下面列出附近可见的 BLE 设备。"
                      + "若其中有你的设备，可点「连接」尝试（连上会校验灶台服务）；"
                      + "常见原因是改过设备名或 WinRT 未上报 128 位服务 UUID。"
                color: theme.warning
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            Text {
                Layout.fillWidth: true
                visible: drawer.devices.length === 0
                text: drawer.busy
                      ? "正在扫描附近的灶台设备…"
                      : "未发现灶台设备。请确认设备串口日志出现「蓝牙就绪」且未被手机占用连接。"
                color: theme.text2
                font.family: theme.fontCN
                font.pixelSize: theme.fsAux
                wrapMode: Text.WordWrap
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            Text { text: "当前配置（设备回读）"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            ScrollView {
                Layout.fillWidth: true
                Layout.preferredHeight: 96
                TextArea {
                    id: configArea
                    readOnly: true
                    color: theme.text
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                    wrapMode: TextArea.Wrap
                    background: Rectangle {
                        color: theme.card; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
            }

            Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

            Text { text: "写入新配置"; color: theme.primary; font.family: theme.fontCN; font.pixelSize: theme.fsBody }

            GridLayout {
                Layout.fillWidth: true
                columns: 2
                columnSpacing: 8
                rowSpacing: 8

                Text { text: "SSID"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: bleSsid
                    Layout.fillWidth: true
                    color: theme.text
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
                Text { text: "密码"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: blePass
                    Layout.fillWidth: true
                    echoMode: TextInput.Password
                    color: theme.text
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
                Text { text: "上位机 IP"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: bleHostIp
                    Layout.fillWidth: true
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
                Text { text: "帧率"; color: theme.text2; font.family: theme.fontCN; font.pixelSize: theme.fsAux }
                TextField {
                    id: bleFps
                    Layout.fillWidth: true
                    text: "15"
                    validator: IntValidator { bottom: 1; top: 30 }
                    color: theme.text
                    font.family: theme.fontMono
                    background: Rectangle {
                        color: theme.cardHi; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
            }

            Button {
                Layout.fillWidth: true
                text: "写入配置并重启连接"
                highlighted: true
                onClicked: drawer.writeRequested(bleSsid.text, blePass.text, bleHostIp.text,
                                                 parseInt(bleFps.text || "15"))
            }

            ScrollView {
                Layout.fillWidth: true
                Layout.preferredHeight: 72
                TextArea {
                    id: statusArea
                    readOnly: true
                    color: theme.text2
                    font.family: theme.fontMono
                    font.pixelSize: theme.fsAux
                    wrapMode: TextArea.Wrap
                    background: Rectangle {
                        color: theme.card; radius: theme.radiusBtn; border.width: 1; border.color: theme.border
                    }
                }
            }

            Button {
                Layout.fillWidth: true
                text: "关闭"
                onClicked: drawer.close()
            }

            Item { Layout.preferredHeight: 24 }
        }
    }
}
