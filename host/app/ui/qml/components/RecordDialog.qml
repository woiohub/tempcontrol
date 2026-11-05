import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

Dialog {
    id: dlg
    property var theme
    property string dir: backend.outDir
    signal confirmed(int modules, string dir)

    title: "选择保存内容"
    modal: true
    anchors.centerIn: parent
    width: 520
    padding: 0
    // contentItem 用 anchors.fill 时隐式高度传不上去，加 header 后总高会少算 44px，
    // 底部按钮就压到背景外面了。这里显式给：内容 + 上下边距 + 标题栏。
    implicitHeight: body.implicitHeight + 40 + 44

    function currentMask() {
        var m = 0
        if (cbVideo.checked) m |= 1
        if (cbTemp.checked) m |= 2
        if (cbStove.checked) m |= 4
        if (cbFps.checked) m |= 8
        return m
    }

    background: Rectangle {
        color: theme.panel
        radius: theme.radiusDialog
        border.width: 1
        border.color: theme.border
    }

    // 默认标题栏是 Basic 样式的浅灰条，深色主题下像贴了张白纸；显式跟主题走。
    // 必须给 implicitHeight：Dialog 用它累加总高，只写 height 会让内容溢出对话框背景。
    header: Rectangle {
        implicitHeight: 44
        color: theme.panel
        topLeftRadius: theme.radiusDialog
        topRightRadius: theme.radiusDialog

        Text {
            anchors.left: parent.left
            anchors.leftMargin: 20
            anchors.verticalCenter: parent.verticalCenter
            text: dlg.title
            color: theme.text
            font.family: theme.fontCN
            font.pixelSize: theme.fsCardTitle
        }
        Rectangle {
            anchors.bottom: parent.bottom
            anchors.left: parent.left
            anchors.right: parent.right
            height: 1
            color: theme.border
        }
    }

    FolderDialog {
        id: folderDialog
        title: "选择保存目录"
        // 交给 Python 走 QUrl.toLocalFile()：QML 里 substring/replace 会把
        // 中文与空格留成 %E4%B8%AD 百分号编码，目录名就真的建错了
        onAccepted: dlg.dir = backend.toLocalPath(selectedFolder.toString())
    }

    ColumnLayout {
        id: body
        anchors.fill: parent
        anchors.margins: 20
        spacing: 12

        Text {
            text: "选择需要保存的模块"
            color: theme.text
            font.family: theme.fontCN
            font.pixelSize: theme.fsCardTitle
        }
        Text {
            Layout.fillWidth: true
            text: "视频保存为 MP4，温控与状态保存为 CSV。默认全选，取消勾选可减小文件体积。"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 6
            FlatCheckBox { id: cbVideo; th: theme; checked: true; text: "摄像头视频（MP4）" }
            FlatCheckBox { id: cbTemp;  th: theme; checked: true; text: "温度数据（CSV）" }
            FlatCheckBox { id: cbStove; th: theme; checked: true; text: "灶台状态与火力档位（CSV）" }
            FlatCheckBox { id: cbFps;   th: theme; checked: true; text: "帧率统计（CSV）" }
        }

        Rectangle { Layout.fillWidth: true; height: 1; color: theme.border }

        Text {
            text: "保存根目录"
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
        }
        RowLayout {
            Layout.fillWidth: true
            Text {
                Layout.fillWidth: true
                text: dlg.dir
                color: theme.text2
                font.family: theme.fontMono
                font.pixelSize: theme.fsAux
                elide: Text.ElideMiddle
            }
            Button {
                text: "选择目录"
                onClicked: folderDialog.open()
            }
        }

        Text {
            Layout.fillWidth: true
            text: "本次将新建目录：" + backend.previewRecordDir(dlg.dir, dlg.currentMask())
            color: theme.text
            font.family: theme.fontMono
            font.pixelSize: theme.fsAux
            wrapMode: Text.WrapAnywhere
        }

        Text {
            Layout.fillWidth: true
            text: "目录内文件：video.mp4 / telemetry.csv    预计大小：" + estimate()
            color: theme.text2
            font.family: theme.fontCN
            font.pixelSize: theme.fsAux
            wrapMode: Text.WordWrap
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Item { Layout.fillWidth: true }
            Button {
                text: "取消"
                onClicked: dlg.close()
            }
            Button {
                text: "开始录制"
                highlighted: true
                enabled: dlg.currentMask() !== 0
                onClicked: {
                    dlg.confirmed(dlg.currentMask(), dlg.dir)
                    dlg.close()
                }
            }
        }
    }

    function estimate() {
        var mbPerMin = 0
        if (cbVideo.checked) mbPerMin += 10
        if (cbTemp.checked || cbStove.checked || cbFps.checked) mbPerMin += 0.2
        return mbPerMin > 0 ? ("约 " + mbPerMin.toFixed(1) + " MB/分钟") : "0 MB"
    }

    onOpened: {
        // 每次打开都以「设置 → 数据保存」里的当前值为准：
        // dir 一旦被赋值就脱离 backend.outDir 的绑定，不重新同步会拿着旧路径
        dlg.dir = backend.outDir
        cbVideo.checked = true
        cbTemp.checked = true
        cbStove.checked = true
        cbFps.checked = true
    }
}
