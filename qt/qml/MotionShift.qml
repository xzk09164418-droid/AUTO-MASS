import QtQuick
import "."

// 挡位立即生效；扫线与铭牌叠在实时画面上，可以被下一次导航或挡位选择打断。
Item {
    id: shift
    required property var sectionView
    property string next: ""
    property real wipe: 0
    readonly property bool toEnhanced: next === "enhanced"
    visible: sweep.running
    enabled: false

    function run(m) {
        if (m === Theme.motion) return
        const visibleChange = sectionView.opened && (m === "enhanced" || Theme.motion === "enhanced") && m !== "reduced"
        const start = sweep.running ? wipe : 0
        sweep.stop()
        next = m
        Theme.motion = m
        if (visibleChange) {
            fade.stop(); opacity = 1
            sweep.from = start
            sweep.duration = Math.max(160,900 * (1 - start))
            sweep.start()
        }
    }

    NumberAnimation { id: sweep; target: shift; property: "wipe"; from: 0; to: 1; duration: 900; easing.type: Easing.InOutSine }
    NumberAnimation { id: fade; target: shift; property: "opacity"; to: 0; duration: 160 }
    Connections {
        target: shift.sectionView
        function onOpenedChanged() { if (sweep.running) fade.restart() }
        function onTargetChanged() { if (sweep.running) fade.restart() }
    }
    // 扫描线：墨色主线 + 橙色细线 + 斜纹带
    Item {
        x: (-0.2 + 1.4 * shift.wipe) * shift.width; y: shift.height / 2
        rotation: 14
        opacity: 0.75 * Math.sin(Math.PI * Math.min(1, shift.wipe * 1.15))
        Rectangle { x: -2; y: -shift.height * 1.5; width: 4; height: shift.height * 3; color: Theme.ink }
        Rectangle { x: -16; y: -shift.height * 1.5; width: 2; height: shift.height * 3; color: Theme.accent }
        Item {
            x: 6; y: -shift.height * 1.5; width: 18; height: shift.height * 3; clip: true
            Repeater {
                model: 140
                Rectangle { required property int index; x: 0; y: index * 24; width: 28; height: 6; rotation: -35; color: Theme.ink; opacity: 0.8 }
            }
        }
    }

    // 挡位铭牌随扫线淡出。
    Item {
        anchors.centerIn: parent
        width: 620; height: 220
        opacity: Math.max(0, 1 - shift.wipe * 2)
        Rectangle { anchors.fill: parent; color: Theme.paper; border.width: 1.5; border.color: Theme.ink }
        Rectangle { width: parent.width; height: 4; color: Theme.accent }
        Repeater {
            model: 4
            Item {
                required property int index
                readonly property bool isRight: index % 2 === 1
                readonly property bool isBottom: index > 1
                x: isRight ? 620 - 22 : 8; y: isBottom ? 220 - 22 : 12
                width: 14; height: 14
                Rectangle { x: parent.isRight ? 12 : 0; width: 2; height: 14; color: Theme.ink }
                Rectangle { y: parent.isBottom ? 12 : 0; width: 14; height: 2; color: Theme.ink }
            }
        }
        Text { x: 40; y: 34; text: "MOTION PROFILE  /  " + shift.next.toUpperCase(); color: Theme.accent; font.family: Theme.font; font.pixelSize: 13; font.weight: Font.Bold; font.letterSpacing: 3 }
        Text { x: 40; y: 62; text: shift.toEnhanced ? "增强" : "标准"; color: Theme.ink; font.family: Theme.font; font.pixelSize: 56; font.weight: Font.Bold; font.letterSpacing: 6 }
        Text {
            x: 40; y: 150
            text: shift.toEnhanced ? (shift.sectionView.arrayItem ? "3D ARCHIVE  READY" : "LOADING  3D  ARCHIVE") : "CASSETTE  CHAIN  READY"
            color: Theme.muted; font.family: Theme.font; font.pixelSize: 12; font.weight: Font.Bold; font.letterSpacing: 2.6
        }
        // 等待进度：斜纹带滚动
        Item {
            x: 40; y: 176; width: 540; height: 10; clip: true
            Rectangle { anchors.fill: parent; color: "transparent"; border.width: 1; border.color: Theme.hair }
            Repeater {
                model: 70
                Rectangle {
                    required property int index
                    x: index * 9 - 18 + hatchShift.offset; y: -6; width: 3; height: 22; rotation: 35
                    color: Theme.ink; opacity: 0.8
                }
            }
            QtObject { id: hatchShift; property real offset: 0 }
            NumberAnimation { target: hatchShift; property: "offset"; from: 0; to: 18; duration: 420; loops: Animation.Infinite; running: shift.visible }
        }
    }
}
