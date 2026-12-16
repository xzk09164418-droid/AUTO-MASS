import QtQuick
import QtQuick.Controls.Basic as C
import QtQuick.Layouts
import "."

RhineDialog {
    id: box
    required property var picker
    code: "CSTD  /  RECOVERY"
    title: restart ? "重启清单" : "清理清单"
    note: "共 " + rows.length + " 项"
    serial: "X-002  ·  LIST"
    width: Math.min(860,parent.width-40); height: Math.min(760,parent.height-40)
    // 条目按页显示（刻度翻页），不滚动
    readonly property int perPage: Math.max(1, Math.min(restart ? 2 : 3, Math.floor((height-250)/(restart ? 210 : 132))))
    property var spec
    property var done
    property var rows: []
    property string error: ""
    property string scope: ""
    property var pendingRows: []
    readonly property bool restart: !!spec && spec.kind==="restart"
    function edit(field,callback,mode) {
        spec=field; rows=JSON.parse(JSON.stringify(field.v)); done=callback; error=""
        scope=({Tracked:"仅本轮",Session:"当前会话",Force:"跨会话强力"})[mode] || "跨会话强力"
        pendingRows=[]; pager.pageIndex=0; open()
    }
    function add() {
        rows=rows.concat(restart ? {Path:"",Arguments:"",WorkingDirectory:"",WaitSeconds:50,IsMain:!rows.length}
                                 : {Name:"",Path:"",NameMode:"Wildcard",Directory:false})
        pager.pageIndex=Math.floor((rows.length-1)/perPage)
    }
    function move(index,delta) {
        const list=rows.slice()
        list.splice(index+delta,0,list.splice(index,1)[0]); rows=list
    }
    function apply() {
        const normalized = rows.map(row => Object.assign({}, row))
        for (let i = 0; i < normalized.length; ++i) {
            const row = normalized[i]
            row.Path = fileLocations.pathText(row.Path || "")
            if (restart) {
                row.WorkingDirectory = fileLocations.pathText(row.WorkingDirectory || "")
                if (!row.Path) { error="请填写启动程序的绝对路径"; return }
            } else {
                row.Name = (row.Name || "").trim()
                row.NameMode = row.NameMode || "Wildcard"
                // 粘贴目录与点目录按钮具有相同语义，离线目录保留显式的目录选择。
                if (!row.Path) row.Directory = false
                else {
                    const info = fileLocations.locate(row.Path,"")
                    if (info.directory || /[\\/]$/.test(row.Path)) row.Directory = true
                    else if (info.file) row.Directory = false
                }
                const why = fileLocations.cleanupTargetError(row.Name, row.Path, row.NameMode, !!row.Directory)
                if (why) { error="第 " + (i + 1) + " 项 · " + why; pager.pageIndex=Math.floor(i/perPage); return }
            }
        }
        if (restart && normalized.length && normalized.filter(r=>r.IsMain).length!==1) {error="请指定一个主体程序";return}
        error=""
        if (!restart && normalized.some(row => !row.Path)) {
            pendingRows=normalized
            confirmNames.open()
            return
        }
        done(normalized); close()
    }
    onClosed: { confirmNames.close(); pendingRows=[] }
    RhineDialog {
        id: confirmNames
        objectName: "confirmPathlessCleanup"
        title: "应用无路径清理规则？"
        code: "CSTD  /  RECOVERY"; serial: "X-002  ·  CONFIRM"
        readonly property var rules: box.pendingRows.filter(row => !row.Path)
        note: "共 " + rules.length + " 条"
        width: Math.min(580,parent.width-40); height: Math.min(340,parent.height-40)
        onOpened: cancelRule.forceActiveFocus()
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            LabelText {
                Layout.fillWidth: true; wrapMode: Text.WordWrap
                text: "在「" + box.scope + "」范围内，任何目录中的匹配进程都可能被结束。"
            }
            ListView {
                Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                model: confirmNames.rules
                C.ScrollBar.vertical: C.ScrollBar {}
                delegate: LabelText {
                    required property var modelData
                    width: ListView.view.width - 16; wrapMode: Text.WrapAnywhere; color: Theme.warning
                    text: (modelData.NameMode === "Regex" ? "正则  " : "名称  ") + modelData.Name
                }
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                RhineButton { id: cancelRule; text:"返回修改"; onClicked:confirmNames.close() }
                RhineButton { text:"确认应用"; primary:true; onClicked:{
                    const accepted=box.pendingRows
                    confirmNames.close()
                    box.done(accepted); box.close()
                } }
            }
        }
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 12
        Item {
            Layout.fillWidth: true; Layout.fillHeight: true
            WheelHandler { onWheel: event => pager.turnWheel(event.pixelDelta.y, event.angleDelta.y) }
            Text { visible: !box.rows.length; text: "清单为空"; color: Theme.muted; font.family: Theme.font; font.pixelSize: 14 }
            Column {
                width: parent.width; spacing: 14
                Repeater {
                    model: box.rows.slice(pager.pageIndex*box.perPage, (pager.pageIndex+1)*box.perPage)
                    ColumnLayout {
                        id:entry
                        required property int index
                        required property var modelData
                        readonly property int at: pager.pageIndex*box.perPage+index
                        width:parent.width; spacing:4
                        RowLayout {
                            spacing: 10
                            Rectangle { width: 4; height: 18; color: Theme.accent }
                            Text { text:String(entry.at+1).padStart(2,"0"); color:Theme.accent; font.family:Theme.font; font.pixelSize:14; font.weight:Font.Bold }
                            RhineSwitch { visible:box.restart; text:"主体"; checked:!!entry.modelData.IsMain
                                onToggled:{box.rows.forEach((r,i)=>r.IsMain=i===entry.at);box.rows=box.rows.slice()} }
                            RhineSwitch { visible:!box.restart; text:"正则"; checked:entry.modelData.NameMode==="Regex"
                                onToggled:{box.rows[entry.at].NameMode=checked?"Regex":"Wildcard";box.rows=box.rows.slice()} }
                            Item {Layout.fillWidth:true}
                            RhineButton { small:true; text:"上移"; enabled:entry.at>0; onClicked:box.move(entry.at,-1) }
                            RhineButton { small:true; text:"下移"; enabled:entry.at+1<box.rows.length; onClicked:box.move(entry.at,1) }
                            RhineButton { small:true; danger:true; text:"移除"; onClicked:box.rows=box.rows.filter((_,i)=>i!==entry.at) }
                        }
                        Repeater {
                            model:box.restart?["Path","Arguments","WorkingDirectory","WaitSeconds"]:["Name","Path"]
                            RowLayout {
                                id:line
                                required property string modelData
                                Layout.fillWidth:true; spacing:12
                                LabelText { Layout.preferredWidth:84; color:Theme.muted; text:({Name:"进程名称",Path:entry.modelData.Directory?"目录（递归）":"程序路径",Arguments:"启动参数",WorkingDirectory:"工作目录",WaitSeconds:"等待秒数"})[line.modelData] }
                                RhineField { id:value; Layout.fillWidth:true; mono:line.modelData!=="Name"; text:String(entry.modelData[line.modelData]??"")
                                    pathInput: line.modelData==="Path" || line.modelData==="WorkingDirectory"
                                    objectName:"entry-" + entry.at + "-" + line.modelData
                                    placeholderText: line.modelData==="Name" ? (entry.modelData.NameMode==="Regex"?"如 MuMu.*\\.exe":"如 MuMu*.exe")
                                                   : !box.restart && line.modelData==="Path" ? "文件、父目录或留空" : ""
                                    onTextEdited: {
                                        const row=box.rows[entry.at]
                                        row[line.modelData]=line.modelData==="WaitSeconds"?Number(text):text
                                        if (!box.restart && line.modelData==="Path") row.Directory=false
                                    } }
                                RhineButton { small:true; visible:["Path","WorkingDirectory"].includes(line.modelData);text:!box.restart?"文件":"浏览";onClicked:box.picker.browse(value.text,"",line.modelData==="WorkingDirectory",p=>{
                                    const row=box.rows[entry.at]
                                    row[line.modelData]=p
                                    if (!box.restart) {
                                        row.Directory=false
                                        if (!row.Name) {
                                            const name=p.split(/[\\/]/).pop()
                                            row.Name=row.NameMode==="Regex" ? name.replace(/[.*+?^$(){}|[\]\\]/g,"\\$&") : name
                                        }
                                    }
                                    box.rows=box.rows.slice()
                                }) }
                                RhineButton { small:true; visible:!box.restart && line.modelData==="Path";text:"目录";onClicked:box.picker.browse(value.text,"",true,p=>{
                                    box.rows[entry.at].Path=p
                                    box.rows[entry.at].Directory=true
                                    box.rows=box.rows.slice()
                                }) }
                            }
                        }
                        Rectangle { Layout.fillWidth:true; height:1; color:Theme.hair; Layout.topMargin:4 }
                    }
                }
            }
        }
        PageScale { id: pager; Layout.preferredWidth: parent.width/3; Layout.preferredHeight: 40; pages: Math.max(1, Math.ceil(box.rows.length/box.perPage)) }
        RowLayout {
            Layout.fillWidth: true; spacing: 10
            RhineButton { text:"＋ 添加"; onClicked:box.add() }
            LabelText { Layout.fillWidth:true;text:box.error;color:Theme.error }
            RhineButton { text:"取消";onClicked:box.close() }
            RhineButton { text:"应用";primary:true;onClicked:box.apply() }
        }
    }
    component LabelText: Text {color:Theme.ink;font.family:Theme.font;font.pixelSize:14}
}
