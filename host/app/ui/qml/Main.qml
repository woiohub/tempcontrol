import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import "components"

ApplicationWindow {
    id: win
    visible: true
    width: 1440
    height: 900
    minimumWidth: 1280
    minimumHeight: 800
    title: "灶台视觉温控系统"
    color: th.bg

    // ---------------------------------------------------------------- 设计令牌
    QtObject {
        id: th
        readonly property bool dark: backend.theme !== "light"

        readonly property color bg:       dark ? "#0F141A" : "#F4F6FA"
        readonly property color panel:    dark ? "#171E26" : "#FFFFFF"
        readonly property color card:     dark ? "#1C2530" : "#FFFFFF"
        readonly property color cardHi:   dark ? "#22303D" : "#F2F5F9"
        readonly property color border:   dark ? "#2A3542" : "#DCE3EC"
        readonly property color primary:  dark ? "#2F81F7" : "#1D6FE0"
        readonly property color success:  "#2ECC71"
        readonly property color warning:  "#F5A623"
        readonly property color danger:   "#FF5C5C"
        readonly property color text:     dark ? "#E6EDF3" : "#1A1F27"
        readonly property color text2:    dark ? "#8B98A5" : "#5B6673"
        readonly property color disabled: "#5B6673"
        readonly property color high:     "#FF7A45"
        readonly property color mid:      "#F5A623"
        readonly property color low:      "#2ECC71"

        readonly property string fontCN: "Microsoft YaHei"
        readonly property string fontMono: "JetBrains Mono"
        readonly property int fsAux: 12
        readonly property int fsBody: 14
        readonly property int fsCardTitle: 16
        readonly property int fsTitle: 20
        readonly property int fsTemp: 48
        readonly property int radiusCard: 12
        readonly property int radiusBtn: 8
        readonly property int radiusDialog: 16
        readonly property int gap: 12
        readonly property int sideWidth: 360

        function levelColor(level) {
            if (level === 14) return high
            if (level === 9) return mid
            if (level === 1) return low
            return disabled
        }
        function levelName(level) {
            if (level === 14) return "大火"
            if (level === 9) return "中火"
            if (level === 1) return "小火"
            return "关火"
        }
        function tempColor(state) {
            if (state === "over") return danger
            if (state === "warn") return warning
            if (state === "unknown") return disabled
            return text
        }
        function statusLabel(s) {
            if (s === "connected") return "设备已接入"
            if (s === "connecting") return "等待设备"
            if (s === "reconnecting") return "等待重连"
            if (s === "ble") return "蓝牙配网中"
            if (s === "error") return "监听失败"
            return "未监听"
        }
        function statusColor(s) {
            if (s === "connected") return success
            if (s === "connecting" || s === "reconnecting" || s === "ble") return warning
            if (s === "error") return danger
            return disabled
        }
    }

    property bool compact: win.width < 1200
    property bool logCollapsed: false

    // ---------------------------------------------------------------- Toast
    //
    // **每条消息各自计时**，不共享"最后一次点击"的倒计时（E-048）。
    //
    // 老实现：一个 3.2 s 的**一次性** Timer，`toast()` 里 `restart()`，
    // 触发时只 `remove(0)` 一条，而且从不续期；再加"满 4 条就删最旧"。
    // 实测后果（tests/test_toast.py 复现）：
    //   - 3 条消息里只有最旧那条会消失，其余**永远留在屏幕上**；
    //   - 真正删哪条、什么时候删，取决于"最后一次点击"的时机——
    //     连着点几下档位，就会出现"刚看到，下一下点击就把前面几条顶掉了"，
    //     读起来就像"每隔一秒消失一条"。
    //
    // 新实现：条目自带 `born`，200 ms 的周期 Timer 扫一遍，过期逐条删除。
    // 这样每条消息都恰好活 `toastDwellMs`，与后续操作无关。
    readonly property int toastDwellMs: 4000   // 停留时长（原来是 3.2 s，窗口偏短）
    readonly property int toastMax: 4          // 同屏上限，超出只为防刷屏

    ListModel { id: toastModel; objectName: "toastModel" }

    function toast(level, text) {
        // 同文案去重：反复点同一档位不该堆出一摞一模一样的提示，
        // 只把它自己的计时重置（否则连点 5 次就会把别的消息挤掉）
        for (var i = 0; i < toastModel.count; ++i) {
            if (toastModel.get(i).text === text) {
                toastModel.setProperty(i, "born", Date.now())
                return
            }
        }
        toastModel.append({ "level": level, "text": text, "born": Date.now() })
        while (toastModel.count > win.toastMax) {
            toastModel.remove(0)
        }
    }

    Timer {
        id: toastTimer
        interval: 200
        repeat: true
        running: toastModel.count > 0      // 有消息才跑，空了自动停
        onTriggered: {
            var now = Date.now()
            // 从后往前删：按下标删除不会打乱还没处理到的条目
            for (var i = toastModel.count - 1; i >= 0; --i) {
                if (now - toastModel.get(i).born >= win.toastDwellMs) {
                    toastModel.remove(i)
                }
            }
        }
    }

    // ---------------------------------------------------------------- 快捷键
    Shortcut { sequences: ["F11"]; onActivated: win.visibility === Window.FullScreen ? win.showNormal() : win.showFullScreen() }
    Shortcut { sequences: ["Ctrl+R"]; onActivated: backend.recording ? backend.stopRecording() : recordDialog.open() }
    Shortcut { sequences: ["Ctrl+,"]; onActivated: settingsDrawer.open() }
    Shortcut { sequences: ["Esc"]; onActivated: { recordDialog.close(); settingsDrawer.close(); bleDrawer.close(); sourceSwitchDialog.close(); alarmCard.dismiss() } }

    // ---------------------------------------------------------------- 后端信号
    Connections {
        target: backend
        function onToastRequested(level, text) { win.toast(level, text) }
        function onLogAppended(time, level, module, message) {
            logModel.append({ "time": time, "level": level, "module": module, "message": message })
            if (logModel.count > 200) logModel.remove(0)
            if (!logPanel.paused) logPanel.scrollToEnd()
        }
        function onLogCleared() { logModel.clear() }
        function onConfigLoaded(cfg) { settingsDrawer.hydrate(cfg) }
        function onRecordStarted(mp4, csv) { win.toast("success", "开始录制") }
        function onRecordStopped(mp4, csv, frames, dropped) {
            win.toast("success", "录制完成：" + frames + " 帧" + (dropped > 0 ? "（丢帧 " + dropped + "）" : ""))
        }
        function onRecordFailed(msg) { win.toast("error", "录制失败：" + msg) }
        function onAlarmRaised(temp, threshold, level, action, target) {
            alarmCard.show(temp, threshold, level, action, target)
        }
        function onAlarmCleared() { alarmCard.dismiss() }
        function onAutoDowngradeFailed(msg) { alarmCard.markFailed(msg) }
        function onBleDevicesChanged(list) { bleDrawer.setDevices(list) }
        // 视频源与现实不匹配：弹确认框问用户，绝不自动换源（E-050）
        function onSourceSwitchSuggested(target, text) { sourceSwitchDialog.suggest(target, text) }
    }

    ListModel { id: logModel }

    // ---------------------------------------------------------------- 布局
    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        TopBar {
            Layout.fillWidth: true
            Layout.preferredHeight: 56
            theme: th
            onOpenSettings: settingsDrawer.open()
            onOpenBle: bleDrawer.open()
            onToggleTheme: backend.setTheme(th.dark ? "light" : "dark")
            onToggleFullscreen: win.visibility === Window.FullScreen ? win.showNormal() : win.showFullScreen()
            onReconnect: backend.reconnect()
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 0

            VideoPane {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 12
                theme: th
                onRecordClicked: backend.recording ? backend.stopRecording() : recordDialog.open()
                onScreenshotClicked: backend.screenshot()
                onFullscreenClicked: win.visibility === Window.FullScreen ? win.showNormal() : win.showFullScreen()
            }

            ScrollView {
                id: sidePanel
                visible: !win.compact
                Layout.preferredWidth: th.sideWidth
                Layout.fillHeight: true
                Layout.rightMargin: 12
                Layout.topMargin: 12
                Layout.bottomMargin: 12
                clip: true
                ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

                ColumnLayout {
                    width: sidePanel.availableWidth
                    spacing: 12

                    TempCard { theme: th; Layout.fillWidth: true }
                    StoveCard { theme: th; Layout.fillWidth: true }
                    SafetyCard { theme: th; Layout.fillWidth: true }
                    RecordCard {
                        theme: th
                        Layout.fillWidth: true
                        onStartClicked: recordDialog.open()
                        onStopClicked: backend.stopRecording()
                    }
                    QuickActions {
                theme: th
                Layout.fillWidth: true
                onExportClicked: exportLogDialog.open()
            }
                }
            }
        }

        LogPanel {
            id: logPanel
            Layout.fillWidth: true
            Layout.preferredHeight: logCollapsed ? 36 : 120
            theme: th
            model: logModel
            collapsed: logCollapsed
            onToggleCollapse: win.logCollapsed = !win.logCollapsed
            onExportClicked: exportLogDialog.open()
            onClearClicked: backend.clearLogs()
        }
    }

    // ---------------------------------------------------------------- 浮动层
    Button {
        visible: win.compact
        text: "控制面板"
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: 20
        anchors.bottomMargin: (win.logCollapsed ? 36 : 120) + 16
        onClicked: compactDrawer.open()
    }

    AlarmCard {
        id: alarmCard
        theme: th
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: 24
        anchors.bottomMargin: 24 + (logCollapsed ? 0 : 120)
        onManualAcknowledge: backend.acknowledgeAlarm()
    }

    Column {
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.rightMargin: 20
        anchors.topMargin: 68
        spacing: 8
        z: 100

        Repeater {
            model: toastModel
            delegate: Rectangle {
                width: Math.min(380, Math.max(220, toastText.implicitWidth + 32))
                height: Math.max(44, toastText.implicitHeight + 20)
                radius: th.radiusBtn
                // 提示条底色必须跟随主题：这里曾经固定用深色底，而文字用 th.text，
                // 浅色主题下就是"近黑字压深绿底"，几乎看不清（E-031）
                color: model.level === "error"
                       ? (th.dark ? "#3A1C1F" : "#FDECEC")
                       : model.level === "success"
                         ? (th.dark ? "#16301F" : "#E6F8EE")
                         : model.level === "warn"
                           ? (th.dark ? "#3A2E17" : "#FFF6E3")
                           : th.card
                border.width: 1
                border.color: model.level === "error" ? th.danger
                            : model.level === "success" ? th.success
                            : model.level === "warn" ? th.warning : th.border

                Text {
                    id: toastText
                    anchors.centerIn: parent
                    width: parent.width - 32
                    text: model.text
                    wrapMode: Text.WordWrap
                    color: th.text
                    font.family: th.fontCN
                    font.pixelSize: th.fsBody
                }
            }
        }
    }

    // 窄窗口（<1200px）时右侧面板折叠为抽屉
    Drawer {
        id: compactDrawer
        edge: Qt.RightEdge
        width: Math.min(420, win.width * 0.42)
        height: win.height
        background: Rectangle { color: th.panel }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 12
            spacing: 12
            TempCard { theme: th; Layout.fillWidth: true }
            StoveCard { theme: th; Layout.fillWidth: true }
            SafetyCard { theme: th; Layout.fillWidth: true }
            RecordCard {
                theme: th
                Layout.fillWidth: true
                onStartClicked: recordDialog.open()
                onStopClicked: backend.stopRecording()
            }
            QuickActions {
                theme: th
                Layout.fillWidth: true
                onExportClicked: exportLogDialog.open()
            }
            Item { Layout.fillHeight: true }
        }
    }

    // ---------------------------------------------------------------- 弹窗
    RecordDialog {
        id: recordDialog
        objectName: "recordDialog"     // 离屏冒烟用来真正打开它，逼出目录预览绑定错误
        theme: th
        onConfirmed: function(modules, dir) { backend.startRecording(modules, dir) }
    }

    SettingsDrawer {
        id: settingsDrawer
        objectName: "settingsDrawer"   // 同上：打开抽屉才会求值保存路径相关绑定
        theme: th
        onApply: function(form) {
            backend.applyConfig(form.ssid, form.password, form.hostIp,
                                form.ctrlPort, form.videoPort, form.fps,
                                form.jpegQ)
        }
        onRequestRefresh: backend.requestConfig()
        onRebootRequested: rebootDialog.open()
    }

    BleDrawer {
        id: bleDrawer
        theme: th
        onScanRequested: backend.bleScan()
        onConnectRequested: function(addr) { backend.bleConnect(addr) }
        onWriteRequested: function(ssid, pass, hostIp, fps) { backend.bleWrite(ssid, pass, hostIp, fps) }
        onDisconnectRequested: backend.bleDisconnect()
        onReadRequested: backend.bleRead()
    }

    FileDialog {
        id: exportLogDialog
        title: "导出日志"
        fileMode: FileDialog.SaveFile
        defaultSuffix: "csv"
        nameFilters: ["CSV 文件 (*.csv)", "全部文件 (*)"]
        onAccepted: backend.exportLogs(selectedFile.toString().replace("file:///", ""))
    }

    Dialog {
        id: rebootDialog
        title: "确认重启"
        modal: true
        anchors.centerIn: parent
        width: 380
        background: Rectangle {
            color: th.panel
            radius: th.radiusDialog
            border.width: 1
            border.color: th.danger
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 18
            spacing: 12

            Text {
                Layout.fillWidth: true
                text: "确认重启下位机？"
                color: th.text
                font.family: th.fontCN
                font.pixelSize: th.fsCardTitle
            }
            Text {
                Layout.fillWidth: true
                text: "重启期间视频与温控数据会中断约 3 秒，灶台当前火力不会被改变。"
                color: th.text2
                font.family: th.fontCN
                font.pixelSize: th.fsAux
                wrapMode: Text.WordWrap
            }
            RowLayout {
                Layout.fillWidth: true
                Item { Layout.fillWidth: true }
                Button {
                    text: "取消"
                    onClicked: rebootDialog.close()
                }
                Button {
                    text: "确认重启"
                    highlighted: true
                    onClicked: {
                        backend.rebootDevice()
                        rebootDialog.close()
                    }
                }
            }
        }
    }

    // 视频源不匹配时的确认框：用户选了 USB 但 USB 没接、而 ESP32-CAM 已接入，
    // 就问一句要不要换过去。**不自动切**——自动切会让画面在两路之间跳（E-050）。
    Dialog {
        id: sourceSwitchDialog
        modal: true
        anchors.centerIn: parent
        width: 440
        property string target: "esp32"
        property string body: ""

        function suggest(t, msg) {
            target = t
            body = msg
            open()
        }

        background: Rectangle {
            color: th.panel
            radius: th.radiusDialog
            border.width: 1
            border.color: th.warning
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 18
            spacing: 12

            Text {
                Layout.fillWidth: true
                text: "切换视频源？"
                color: th.text
                font.family: th.fontCN
                font.pixelSize: th.fsCardTitle
            }
            Text {
                Layout.fillWidth: true
                text: sourceSwitchDialog.body
                color: th.text2
                font.family: th.fontCN
                font.pixelSize: th.fsAux
                wrapMode: Text.WordWrap
            }
            RowLayout {
                Layout.fillWidth: true
                Item { Layout.fillWidth: true }
                Button {
                    text: "暂不切换"
                    onClicked: sourceSwitchDialog.close()
                }
                Button {
                    text: sourceSwitchDialog.target === "esp32" ? "切换到 ESP32-CAM" : "切换到本机 USB"
                    highlighted: true
                    onClicked: {
                        backend.setCameraSource(sourceSwitchDialog.target)
                        sourceSwitchDialog.close()
                    }
                }
            }
        }
    }

    // 供子组件调用的公共动作
    function openCompactPanel() { compactDrawer.open() }
}
