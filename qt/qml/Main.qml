import QtQuick
import QtQuick.Window
import QtCore as Core
import "."

// 外壳：1920×1080 参考舞台按窗口等比缩放；启动动画 → 部门索引 → 二级界面。
// 冷启动沿用后端驱动的启动动画，加载业务页面时分帧处理。
Window {
    id: root

    property var backend: null
    property var client: null
    property bool skipBoot: false
    property bool backendEnabled: true
    property int initialSection: 0
    property int returnAfter: 0             // 自检：进入二级界面 N 毫秒后自动返回
    property string themeMode: ""
    Core.Settings { id: appearance; category: "Appearance"; property string theme: "system" }
    function setTheme(mode) { Theme.mode = mode; appearance.theme = mode }
    readonly property bool trayDark: Theme.dark
    readonly property string currentTheme: Theme.mode
    readonly property string currentMotion: Theme.motion
    property string motionMode: "standard"
    property var enhanced: null             // EnhancedComponent：3D 增强组件（可选安装）
    property real simulateLoad: 0           // >0：按真实阶段模拟一次耗时 N 秒的后端启动
    property bool booted: false
    property bool frontendOpen: false
    property bool standby: false            // 后端已就绪时预备托盘外壳，保持隐藏
    property bool warmOpen: false
    // 静默启动时，唤起请求可能比后端的就绪回调更早到达。
    readonly property bool fromTray: standby || warmOpen
    property double warmStarted: 0
    property int warmExitMs: 160
    property bool bootHold: false
    property int frontendGeneration: 0
    readonly property bool pageReady: frontend.status === Loader.Ready
    readonly property var desktopPrompt: backendEnabled && backend ? backend.desktopPrompt : null
    readonly property bool askingForDesktop: desktopPrompt?.mode === "ask"
    readonly property bool loadFailed: frontend.status === Loader.Error || !!frontend.item?.sectionsFailed
    signal frontendReleaseFinished(int token, bool ok)
    property var uiOptions: ({})
    function prepareFrontendRelease(token) {
        if (frontend.item)
            frontend.item.prepareRelease(ok => frontendReleaseFinished(token, ok))
        else
            frontendReleaseFinished(token, true)
    }

    flags: Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint | Qt.WindowMinMaxButtonsHint
        | (uiOptions.IfHideCloseButton ? Qt.CustomizeWindowHint : Qt.WindowCloseButtonHint)
        | (askingForDesktop ? Qt.WindowStaysOnTopHint : 0)
    onVisibilityChanged: {
        if (visibility === Window.Minimized && askingForDesktop) desktopPrompt.answer(true)
    }
    onClosing: event => {
        if (client) { event.accepted = false; client.release_frontend() }
    }

    width: 1600
    height: 900
    // 1080p 屏 200% 缩放时逻辑分辨率只有 960×540，最小尺寸不能超过它
    minimumWidth: 960
    minimumHeight: 540
    visible: false
    title: "AUTO-MASS"
    color: Theme.bg

    // 启动进度的数据源：真实后端 / 模拟后端 / 无（离线预览）
    readonly property var source: simulateLoad > 0 ? sim : (backendEnabled ? backend : null)

    QtObject {
        id: sim
        property string status: "starting"
        property real progress: 0.03
        property string stage: "连接后端"
        property real t: 0
        // [时间占比, 进度, 阶段]：与 BackendSupervisor 的真实阶段一致
        readonly property var plan: [
            [0.00, 0.03, "连接后端"], [0.04, 0.08, "启动后端进程"], [0.12, 0.15, "加载配置"],
            [0.25, 0.40, "核心服务就绪"], [0.36, 0.479, "初始化：本地远程桌面分身"],
            [0.48, 0.557, "初始化：桌面显示输出守卫"], [0.55, 0.636, "初始化：全局热键服务"],
            [0.66, 0.714, "初始化：通知渠道"], [0.80, 0.793, "初始化：主业务定时器"],
            [0.88, 0.871, "初始化：启动参数直接运行任务"], [0.96, 0.95, "初始化：MCP 服务挂载"],
            [1.00, 1.0, "就绪"]
        ]
    }
    Timer {
        interval: 100
        repeat: true
        running: root.frontendOpen && root.simulateLoad > 0 && sim.status !== "ready"
        onTriggered: {
            sim.t += 0.1
            const f = sim.t / root.simulateLoad
            let cur = sim.plan[0]
            for (const p of sim.plan) if (f >= p[0]) cur = p
            sim.progress = cur[1]
            sim.stage = cur[2]
            if (f >= 1) sim.status = "ready"
        }
    }

    Component.onCompleted: {
        Theme.mode = themeMode || appearance.theme
        Theme.enhancedAvailable = !!enhanced && enhanced.installed
        Theme.motion = motionMode === "enhanced" && !Theme.enhancedAvailable ? "standard" : motionMode
        Theme.motionHandled = true
        if (!standby) openFrontend(false)
    }

    function openFrontend(warm) {
        if (frontendOpen) return
        warmOpen = warm
        if (fromTray) warmStarted = Date.now()
        bootHold = false
        bootSeq.replay()
        frontendOpen = true
        if (warmOpen) {
            // 托盘首帧直接显示启动动画中的标志。
            bootSeq.frame = 14
            // 静默启动后首次显示时仍可能在编译页面，和图形设备初始化并行。
            if (frontendGeneration === 0) startLoading()
        } else {
            startLoading()
            if (source?.status === "error") finishBoot()
            else if (skipBoot) {
                if (!source || source.status === "ready") finishBoot()
                else { bootHold = true; bootSeq.clockBase = 0; bootSeq.frame = bootSeq.holdFrame }
            }
        }
        show()
    }

    function startLoading() {
        if (!frontendOpen || frontend.active) return
        frontend.setSource("FrontendContent.qml", {shell: root})
        frontend.active = true
    }

    function loadAfterFrame(generation) {
        if (generation === frontendGeneration && warmOpen) startLoading()
    }

    function releaseFrontend() {
        hide()
        ++frontendGeneration
        frontendOpen = false
        frontend.active = false
        frontend.source = ""
        booted = false
        bootSeq.replay()
    }

    function finishBoot() {
        if (booted || !frontendOpen || !frontend.item) return
        if (fromTray) {
            // 页面创建较慢时缩短剩余过场。交互仍等页面与控件全部就绪。
            const remaining = (warmOpen ? 1250 : 1100) - (Date.now() - warmStarted)
            frontend.item.introMs = Math.min(380, Math.max(90, remaining))
        } else if (bootSeq.exiting || skipBoot) frontend.item.introMs = 700
        booted = true
        frontend.item.enterHome()
    }

    function revealWhenReady() {
        if (!warmOpen || !frontendOpen || !frontend.item || booted) return
        frontend.item.createSections()
        if (frontend.item.sections) {
            warmExitMs = Date.now() - warmStarted > 850 ? 70 : 160
            bootSeq.quickExit()
        }
    }

    // 再次打开时先给出首帧。窗口已关闭时不再创建页面。
    Connections {
        target: root.warmOpen && root.frontendOpen && !frontend.active ? root : null
        function onFrameSwapped() { Qt.callLater(root.loadAfterFrame, root.frontendGeneration) }
    }
    Loader {
        id: frontend
        objectName: "frontendLoader"
        anchors.fill: parent
        active: false
        // 冷启动也按帧创建业务页，加载期间保留启动画面的输入与绘制。
        asynchronous: root.warmOpen || (root.backendEnabled && !root.skipBoot)
        visible: !root.warmOpen || root.booted
        onLoaded: {
            if (root.warmOpen) Qt.callLater(root.revealWhenReady)
            else {
                if (root.standby) frontend.item.createSections()
                if (bootSeq.done || root.source?.status === "error") root.finishBoot()
                else if (root.source?.status === "ready" && !root.skipBoot) bootSeq.quickExit()
            }
        }
    }

    Item {
        // 按参考画面等比缩放，启动层在缩放后的坐标系内铺满窗口。
        scale: Math.min(root.width / bootSeq.implicitWidth, root.height / bootSeq.implicitHeight)
        width: root.width / scale
        height: root.height / scale
        transformOrigin: Item.TopLeft
        visible: root.frontendOpen && !root.booted && !root.loadFailed
        BootSequence {
            id: bootSeq
            objectName: "bootSequence"
            anchors.fill: parent
            running: parent.visible && (root.warmOpen || !root.skipBoot || root.bootHold)
            quickExitOnReady: !root.warmOpen && root.source !== null
            exitMs: root.warmOpen ? root.warmExitMs : root.fromTray ? 70 : 380
            backendReady: frontend.status === Loader.Ready && (root.warmOpen || !root.source
                                      || root.source.status === "ready" || root.source.status === "error")
            backendProgress: root.warmOpen ? frontend.progress : (root.source ? root.source.progress : 1)
            backendStage: root.warmOpen ? "载入界面" : (root.source ? root.source.stage : "OFFLINE PREVIEW")
            canSkip: !root.warmOpen
            onFinished: root.finishBoot()
        }
    }
    Column {
        anchors.centerIn: parent
        spacing: 16
        visible: root.loadFailed
        Text { text: "前端加载失败"; color: Theme.ink; font.family: Theme.font; font.pixelSize: 24 }
        RhineButton {
            text: "重新加载"; primary: true
            onClicked: {
                frontend.active = false
                frontend.source = ""
                bootSeq.replay()
                if (!root.warmOpen) root.startLoading()
            }
        }
    }
    Shortcut {
        sequences: ["Esc", "Space"]
        enabled: root.frontendOpen && !root.booted && bootSeq.canSkip && !frontend.item?.ownershipVisible
        onActivated: bootSeq.skip()
    }
    Connections {
        target: root.enhanced
        function onChanged() { Theme.enhancedAvailable = root.enhanced.installed }
    }

    // 上次运行离开了增强挡位：本次启动加载完毕、空闲 8 秒后在后台删除 3D 组件文件（本次未加载 3D 才执行）
    Timer {
        interval: 8000
        running: root.booted && !!root.enhanced && root.enhanced.state === "pending-remove" && Theme.motion !== "enhanced"
        onTriggered: root.enhanced.cleanupPending()
    }
}
