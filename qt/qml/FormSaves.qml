import QtQuick
import "Live.js" as Live

// 每次编辑固定请求目标和新值。界面随时可以切页，网络回复按提交次序确认。
QtObject {
    id: saves
    required property var host
    required property var archive
    property var draft: null
    property var jobs: []
    property bool busy: false
    property int generation: 0
    property var backup: null
    property string error: ""
    property var waiters: []
    property bool batchFailed: false
    readonly property bool canUndo: !!host && !!backup && !busy && !draft && !host.runLockedFor(backup)

    function edit(record, spec, value, finished, valid) {
        if (!record || !spec) return
        if (draft && (draft.record !== record || !draft.fields.includes(spec))) flush()
        if (!Live.sameValue(spec.v,value) || spec.invalid) {
            spec.v = value
            spec.invalid = valid === false
            spec.dirty = !spec.key || !!spec.lastWrite || !Live.sameValue(spec.saved,value)
            if (spec.skipEmpty && value === "") spec.dirty = false
            archive.edits++
            if ((spec.key || spec.complete) && (record.live || !host.onlineHome)) {
                host.keepEditing(record)
                record.editSection = host.d?.key
                const fields = [spec]
                if (spec.clearOnChange) {
                    // 安装和实例一起保存及回退，切换后不能沿用上一个安装的编号。
                    Live.eachSpec(record, field => {
                        if (field.key !== spec.clearOnChange) return
                        field.v = ""
                        field.invalid = false
                        field.dirty = !!field.lastWrite || field.saved !== ""
                        fields.push(field)
                    })
                }
                draft = {record:record, fields:fields, generation:generation}
                error = ""
            }
        }
        if (finished) flush()
    }
    function flush(field) {
        const edit = draft
        if (!edit || (field && !edit.fields.includes(field))) return
        draft = null
        if (edit.fields[0].complete) {
            edit.fields[0].complete(edit.generation)
            return
        }
        if (edit.fields.some(s => s.invalid)) {
            error = "输入未完成，请检查格式或范围"
            return
        }
        submit(edit.record, edit.fields, edit.generation)
    }
    function leave() {
        ++generation
        backup = null
        for (const job of jobs) job.prior = []
        flush()
        error = ""
    }
    function submit(record, fields, version, undo) {
        const requests = Live.collect(record, fields, undo)
        if (!requests.length) return
        host.keepEditing(record)
        jobs.push({record:record, section:record.editSection || host.d?.key, requests:requests, generation:version, undo:undo, prior:[]})
        if (!busy) { busy = true; batchFailed = false; next() }
    }
    function afterWrites(callback) {
        if (!busy) callback(true)
        else waiters.push(callback)
    }
    function affects(section) {
        return jobs.some(job => job.section === section ||
            (["settings","localControls"].includes(section) && ["settings","localControls"].includes(job.section)))
    }
    function manualRelease(done) {
        afterWrites(ok => {
            if (!ok || (archive.saveRecord?.live && Live.dirtyCount(archive.saveRecord))) {
                host.toastText(error || "仍有未保存的编辑，请重试保存")
                done(false)
                return
            }
            done(true)
        })
    }
    function manual(then) {
        flush()
        const record = archive.saveRecord
        if (!record) return
        let invalid = false
        Live.eachSpec(record, s => { if (s.key && s.invalid) invalid = true })
        if (invalid) { host.toastText("请先完成有效的输入"); return }
        if (record.live && host.runLocked && record.lockAll) { host.toastText("任务运行中，配置已锁定"); return }
        submit(record, null, generation)
        afterWrites(ok => { if (ok) { if (then) then(); else host.toastText("已保存") } })
    }
    function next() {
        if (!jobs.length) {
            busy = false
            const callbacks = waiters
            const ok = !batchFailed
            waiters = []
            for (const fn of callbacks) fn(ok)
            return
        }
        const job = jobs[0]
        const request = job.requests.shift()
        if (!request) {
            if (generation === job.generation && job.prior.length) {
                // 后端只回显掩码的旧密钥无法还原；不能用掩码覆盖实际凭据。
                if (job.undo) {
                    const remaining = job.undo.fields.filter(f => !job.prior.some(p =>
                        p.key === f.key && JSON.stringify(p.target) === JSON.stringify(f.target)))
                    backup = remaining.length ? {record:job.record,fields:remaining} : null
                } else backup = job.prior.some(f => f.unknown) ? null : {record:job.record, fields:job.prior}
            }
            jobs.shift()
            Qt.callLater(next)
            return
        }
        const finish = result => {
            // 网络请求已结束。即使页面在刷新时被替换，下一次保存也要继续。
            Qt.callLater(next)
            const ok = result.code === 200 && result.ok !== false
            if (ok) {
                for (const f of request.fields) {
                    const spec = f.spec
                    if (!Live.sameValue(spec.saved, f.raw)) {
                        if (generation === job.generation) job.prior.push({
                            target:request.target, key:spec.key, value:spec.saved, wire:spec.savedWire,
                            lock:spec.lock, unknown:!!spec.unknownSaved
                        })
                        spec.saved = f.raw
                        if (spec.savedWire !== undefined) spec.savedWire = f.wire
                        spec.unknownSaved = false
                    }
                }
            } else {
                batchFailed = true
                const why = result.reason || result.message || "请求失败"
                if (generation === job.generation) error = why
                host.toastText((job.record.name || "配置") + "保存失败：" + why)
            }
            for (const f of request.fields) {
                if (f.spec.lastWrite === f.ticket) {
                    delete f.spec.lastWrite
                    f.spec.dirty = !Live.sameValue(f.spec.v,f.spec.saved)
                }
            }
            if (ok) {
                if (generation === job.generation) error = ""
                host.savedRequest(job.record,request,result)
            }
            archive.edits++
        }
        if (host.runLockedFor({record:job.record,fields:request.fields})) {
            finish({code:409,message:"任务运行中，配置已锁定"})
        } else if (request.target.local) {
            let response
            try { response = host.saveLocal(request) }
            catch (e) { response = {code:0,message:String(e)} }
            finish(response)
        } else if (!job.record.live && !host.onlineHome) {
            finish({code:200})
        } else {
            if (job.record.nativeFile) request.body.revision = job.record.revision
            if (job.record.prepareWrite) job.record.prepareWrite(request)
            host.call(request.path,request.body,finish)
        }
    }
    function undo() {
        if (!canUndo || !archive.saveRecord) return
        const fields = []
        const record = archive.saveRecord
        Live.eachSpec(record, (s,p) => {
            const target = s.save || p.save
            const old = backup.fields.find(f => f.key === s.key && JSON.stringify(f.target) === JSON.stringify(target))
            if (!old) return
            s.v = old.value
            s.invalid = false
            s.dirty = true
            if (old.wire !== undefined) s.restoreWire = old.wire
            fields.push(s)
            if (s.x) record.exclusive = s.v ? s.x : record.exclusive === s.x ? "" : record.exclusive
        })
        if (!fields.length) return
        submit(record,fields,generation,backup)
        archive.edits++
        if (record.restoreEditor) record.restoreEditor()
        else Qt.callLater(archive.rebuild)
    }
}
