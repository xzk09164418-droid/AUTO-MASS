import QtQuick
import QtQuick.Window
import "."

// 重建窗口时按帧创建业务界面，启动画面由外层窗口独立绘制。
Item {
    id: page
    required property var shell
    readonly property var sections: sectionLoader.item
    readonly property bool sectionsFailed: sectionLoader.status === Loader.Error
    readonly property bool ownershipVisible: ownership.visible
    property alias introMs: departmentHub.introMs

    function prepareRelease(done) {
        if (sections) sections.prepareRelease(done)
        else done(true)
    }
    function createSections() { sectionLoader.active = true }
    function enterHome() {
        if (shell.initialSection >= 1 && shell.initialSection <= 10) {
            Qt.callLater(() => {
                departmentHub.open(shell.initialSection - 1)
                if (shell.returnAfter > 0) returnTimer.start()
            })
        } else if (!ownership.visible) {
            departmentHub.focusCurrent()
        }
    }
    // 网络回复先返回 Qt 事件循环，再更新页面，避免在 Python 的 QJSValue.call 栈内重建场景。
    QtObject {
        id: uiApi
        readonly property int port: shell.backend?.port || 0
        function deferred(callback) {
            const window = shell
            const generation = window.frontendGeneration
            return text => Qt.callLater(() => {
                if (window.frontendOpen && generation === window.frontendGeneration) callback(text)
            })
        }
        function get(path, callback) { shell.backend.get(path, deferred(callback)) }
        function request(path, body, callback) { shell.backend.request(path, body, deferred(callback)) }
        function exportBackup(callback) { shell.backend.exportBackup(deferred(callback)) }
        function ports() { return shell.backend.ports() }
        function savePorts(portNumber) { return shell.backend.savePorts(portNumber) }
    }

    Item {
        id: stage
        width: 1920
        height: 1080
        anchors.centerIn: parent
        scale: Math.min(shell.width / 1920, shell.height / 1080)
        clip: true

        DepartmentHub {
            id: departmentHub
            objectName: "hub"
            anchors.fill: parent
            focus: true
            active: shell.booted
            paused: !!sections && sections.opened
            enabled: active && !!sections && !sections.opened
            sectioned: !!sections && sections.opened
            backendStatus: shell.source ? shell.source.status : ""
            onOpenRequested: (i, r) => sections.open(i, r, departmentHub.tileItem(i))
        }

        // 各部门共享场景；首次加载后在索引背后短暂预渲染。
        Item {
            id: arrayHost
            anchors.fill: parent
            readonly property bool wanted: Theme.motion === "enhanced" && Theme.enhancedAvailable
            readonly property bool showing: !!sections && sections.arrayMode && sections.busy
            // 热启动的首屏只需要索引。完成入场后再预热 3D，提前打开部门时立即加载。
            readonly property bool canPrime: !shell.warmOpen || departmentHub.intro >= 1 || (!!sections && sections.opened)
            // 组件异步孵化。预过滤光照与预转换网格可直接上传，索引下预热的场景随后复用。
            readonly property bool ready: arrayLoader.status === Loader.Ready
            z: showing ? 0 : -1
            visible: ready && (showing || (wanted && warmup.running))
            Timer { id: warmup; interval: 500 }
            Loader {
                id: arrayLoader
                anchors.fill: parent
                asynchronous: true
                // 首次使用增强后，标准挡位停放同一场景；减少挡位释放它。
                property bool loadedOnce: false
                active: (arrayHost.canPrime || loadedOnce)
                        && (arrayHost.wanted || (loadedOnce && Theme.motion === "standard" && Theme.enhancedAvailable))
                source: "ArchiveArray3D.qml"
                onLoaded: {
                    loadedOnce = true
                    if (shell.enhanced) shell.enhanced.markLoaded()
                    item.viewportScale = Qt.binding(() => stage.scale)
                    item.enabled = Qt.binding(() => arrayHost.showing && sections.opened)
                    // 只在显示时逐帧推进；预渲染与停靠期间画面静止，不占用 CPU
                    item.active = Qt.binding(() => arrayHost.showing)
                    if (!arrayHost.showing) { warmup.restart(); item.prime() }
                }
            }
        }

        // 页面中的弹窗会替换默认控件。先异步编译，再在外层孵化结束后一次构造控件。
        Loader {
            id: sectionLoader
            anchors.fill: parent
            active: !shell.fromTray
            sourceComponent: Component {
                SectionView {
                    objectName: "sections"
                    departments: departmentHub.departments
                    hub: departmentHub
                    enhanced: shell.enhanced
                    arrayHostItem: arrayLoader.status === Loader.Ready ? arrayLoader.item : null
                    onlineHome: shell.backendEnabled
                    api: shell.backendEnabled && shell.backend?.status === "ready" ? uiApi : null
                    onUiSettings: patch => shell.uiOptions = Object.assign({},shell.uiOptions,patch)
                }
            }
        }

        // 挡位立即切换，扫线与实际界面并行绘制。
        MotionShift {
            id: motionShift
            anchors.fill: parent
            z: 50
            sectionView: sections
        }
    }

    Connections {
        target: Theme
        function onMotionRequested(next) { motionShift.run(next) }
        function onMotionChanged() { if (Theme.motion === "reduced") arrayLoader.loadedOnce = false }
        function onEnhancedAvailableChanged() { if (!Theme.enhancedAvailable) arrayLoader.loadedOnce = false }
    }

    Timer { id: returnTimer; interval: shell.returnAfter; onTriggered: if (sections) sections.close() }

    BackendPanel {
        anchors.fill: parent
        backend: shell.backendEnabled && shell.booted ? shell.backend : null
    }

    OwnershipPrompt {
        id: ownership
        api: (!shell.warmOpen || shell.pageReady) && shell.frontendOpen && shell.visible && shell.visibility !== Window.Minimized && shell.backendEnabled
             && shell.backend?.status === "ready" ? uiApi : null
    }

    // 电源操作倒计时：只在后端准备关机 / 睡眠等时出现，可取消
    PowerCountdown {
        api: shell.backendEnabled && shell.booted && shell.backend && shell.backend.status === "ready" ? uiApi : null
    }
}
