import QtQuick
import QtQuick.Controls.Basic as C
import "."

RhineDialog {
    id: prompt
    objectName: "ownershipPrompt"
    property var api: null
    property var current: null
    property bool fetching: false
    property bool submitting: false
    property int revision: 0
    property string errorMessage: ""
    readonly property bool scheduled: current?.automated === true

    width: Math.min(640, parent ? parent.width - 32 : 640)
    height: 180 + messageBlock.height + actions.height
    z: 1000
    code: "SCHD  /  TASK CONTROL"
    serial: "X-005"
    title: scheduled ? "托管已自动跳过" : "运行前确认"
    closePolicy: C.Popup.NoAutoClose

    onApiChanged: {
        ++revision
        fetching = false
        submitting = false
        current = null
        errorMessage = ""
        close()
        if (api) refresh()
    }

    function refresh() {
        if (!api || fetching || submitting) return
        const version = revision
        fetching = true
        api.get("/api/scripts/ownership/prompts", text => {
            if (version !== revision) return
            fetching = false
            const result = JSON.parse(text)
            if (result.code !== 200 || !Array.isArray(result.data)) return
            const items = result.data
            const next = items.find(item => !item.automated) || items[0] || null
            if (current?.requestId !== next?.requestId) errorMessage = ""
            current = next
            if (next && !visible) open()
            else if (!next && visible) close()
        })
    }

    function answer(skip) {
        if (!api || !current || submitting) return
        const version = ++revision
        fetching = false
        submitting = true
        errorMessage = ""
        api.request("/api/scripts/ownership/answer",
                    JSON.stringify({requestId: current.requestId, edit: skip}), text => {
            if (version !== revision) return
            submitting = false
            const result = JSON.parse(text)
            if (result.code === 200 || result.code === 409) {
                current = null
                close()
            } else {
                errorMessage = result.message || "提交失败，请重试。"
            }
            refresh()
        })
    }

    Timer {
        interval: 2000
        running: !!prompt.api
        repeat: true
        onTriggered: prompt.refresh()
    }
    Column {
        id: messageBlock
        width: parent.width
        spacing: 8
        Text {
            width: parent.width
            text: prompt.current?.scriptName || ""
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: Theme.ink
            font { family: Theme.font; pixelSize: 20; bold: true }
        }
        Text {
            width: parent.width
            text: prompt.current?.reason || ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: Theme.ink
            font { family: Theme.font; pixelSize: 16 }
        }
        Text {
            width: parent.width
            text: prompt.scheduled ? "定时队列已跳过这项托管。可在托管管理中检查进程追踪设置。"
                                   : "队列正在等待你的选择。跳过后会继续调度下一项。"
            wrapMode: Text.Wrap
            color: Theme.ink
            font { family: Theme.font; pixelSize: 15 }
        }
        Text {
            width: parent.width
            visible: !!text
            text: prompt.errorMessage
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: Theme.error
            font { family: Theme.font; pixelSize: 14 }
        }
    }
    Row {
        id: actions
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        spacing: 12
        enabled: !!prompt.api && !!prompt.current && !prompt.submitting
        RhineButton {
            objectName: "skipOwnership"
            visible: !prompt.scheduled
            text: "跳过本次"
            onClicked: prompt.answer(true)
        }
        RhineButton {
            objectName: "acceptOwnership"
            primary: true
            text: prompt.submitting ? "提交中…" : prompt.scheduled ? "知道了" : "按原配置继续"
            onClicked: prompt.answer(false)
        }
    }
}
