package app.taskhub

import android.webkit.JavascriptInterface
import org.json.JSONObject
import java.util.concurrent.ExecutorService
import taskhub.schema.TaskhubSchema as S

/**
 * JS-facing API over the hub cache. The list has today's task shape (fields + `dir` + `body`), so the UI keeps its shape.
 * Slow calls (sync, body, search) run on [io] and answer through [post], which runs a JS snippet on the page.
 * Writes (capture and edits) go into the [outbox] and answer at once; a background flush then sends them.
 */
class TaskBridge(
    private val sync: HubSync,
    private val outbox: Outbox,
    private val records: HubRecords,
    private val selfRevoke: SelfRevoke,
    private val runs: Runs,
    private val paired: () -> Boolean,
    private val openPair: () -> Unit,
    private val io: ExecutorService,
    private val runIo: ExecutorService,
    private val haptic: () -> Unit = {},
    private val openLink: (String) -> Unit = {},
    private val post: (String) -> Unit,
) {
    private fun err(msg: String) = JSONObject().put("error", msg).toString()

    @JavascriptInterface
    fun listTasks(): String = if (!paired()) err("not_paired") else outbox.overlay(sync.tasks()).toString()

    /** Sync status + outbox counts. `error` is the sync error, else the outbox error (a 401 on either shows "re-pair this device"). */
    @JavascriptInterface
    fun status(): String = statusJson().toString()

    private fun statusJson(): JSONObject {
        val s = sync.status().put("paired", paired())
        val o = outbox.status()
        if (s.isNull("error") && !o.isNull("error")) s.put("error", o.get("error"))
        else if (o.optString("error") == "unauthorized") s.put("error", "unauthorized")
        s.put("outbox", o)
        s.put("online", s.isNull("error"))
        return s
    }

    private fun flushAndSync() {
        if (!paired()) return
        outbox.flush()
        sync.sync()
        records.refresh()
        records.refreshProjects()
        post("window.onSync&&onSync(${statusJson()})")
    }

    /** Starts a sync; the page gets `onSync(status)` when it ends. */
    @JavascriptInterface
    fun syncNow() {
        io.execute { flushAndSync(); if (!paired()) post("window.onSync&&onSync(${statusJson()})") }
    }

    /** The page gets `onBody({id, body, fresh})`. */
    @JavascriptInterface
    fun fetchBody(id: String) {
        io.execute {
            val r = sync.openBody(id)
            post("window.onBody&&onBody(${JSONObject().put("id", id).put("body", r.body ?: JSONObject.NULL).put("fresh", r.fresh)})")
        }
    }

    /** The page gets `onHubSearch({q, ids, source})`. */
    @JavascriptInterface
    fun search(q: String) {
        io.execute {
            val r = sync.search(q)
            post("window.onHubSearch&&onHubSearch(${JSONObject().put("q", q).put("ids", org.json.JSONArray(r.ids)).put("source", r.source)})")
        }
    }

    @JavascriptInterface
    fun openPair() = openPair.invoke()

    /** The + button: name, optional text, section id and priority ("" = none). Answers {ok, task} with the pending card, or {ok:false, error}. Sends in the background. */
    @JavascriptInterface
    fun createTask(name: String, text: String, section: String, priority: String): String {
        if (!paired()) return JSONObject().put("ok", false).put("error", "not_paired").toString()
        val r = outbox.create(name, text, section, priority)
        if (r.optBoolean("ok")) io.execute { flushAndSync() }
        return r.toString()
    }

    /** One field edit. Answers {ok, task} with the edit shown, or {ok:false, error}. Sends in the background. */
    @JavascriptInterface
    fun saveField(dir: String, key: String, valueJson: String): String {
        val r = outbox.save(dir, key, Outbox.parseValue(valueJson), sync.tasks(), statusJson().optBoolean("online", true))
        if (r.optBoolean("ok")) io.execute { flushAndSync() }
        return r.toString()
    }

    /** Hub sections (cached) as a JSON array of {id, label, icon, color, order, archived, ...}; empty until the first sync. */
    @JavascriptInterface
    fun sections(): String = if (!paired()) "[]" else records.sections().toString()

    /** Read-only devices list. The page gets `onDevices({ok, devices | error})`. */
    @JavascriptInterface
    fun devices() {
        io.execute { post("window.onDevices&&onDevices(${records.devices()})") }
    }

    /** "Revoke this device". The page gets `onRevoked({ok, error})`; on ok the token is gone and the page opens pairing. */
    @JavascriptInterface
    fun revokeSelf() {
        io.execute { post("window.onRevoked&&onRevoked(${selfRevoke.revoke()})") }
    }

    /** Clear local pairing without contacting the hub (offline fallback). */
    @JavascriptInterface
    fun unpairLocal() {
        io.execute { post("window.onRevoked&&onRevoked(${selfRevoke.revokeLocal()})") }
    }

    /** The review words (chip, sheet, buttons, banners) as JSON. The page has no copy of them. */
    @JavascriptInterface
    fun terms(): String = Terms.json().toString()

    /** Sheet entries for the parked and dropped ops (see [Review.items]). */
    @JavascriptInterface
    fun reviewItems(): String = outbox.review(sync.tasks()).toString()

    /**
     * Keep Hub, Keep mine, Retry, Restore task or Discard for one sheet entry ([action] = keep_hub, keep_mine, retry, restore, discard).
     * Runs in the background (restore calls the hub). The page gets `onResolve({id, action, ok, error})`, then `onSync`.
     */
    @JavascriptInterface
    fun resolve(opId: String, action: String) {
        io.execute {
            val r = outbox.resolve(opId, action)
            post("window.onResolve&&onResolve(${JSONObject(r.toString()).put("id", opId).put("action", action)})")
            if (r.optBoolean("ok")) flushAndSync() else post("window.onSync&&onSync(${statusJson()})")
        }
    }

    /** "send" or "discard" for the ops older than 60 days. The page gets onSync when done. */
    @JavascriptInterface
    fun resolveOld(decision: String) {
        io.execute { outbox.resolveOld(decision); if (paired()) sync.sync(); post("window.onSync&&onSync(${statusJson()})") }
    }

    /** Fresh ULID for idempotent run start. */
    @JavascriptInterface
    fun newOpId(): String = runs.newOpId()

    /** Start a run on [taskId] with [opId]. Answers via `onRunStart({task, op_id, ok, ...})`. */
    @JavascriptInterface
    fun startRun(taskId: String, opId: String, runAtIso: String, runner: String) {
        runIo.execute {
            val r = runs.startRun(taskId, opId, runAtIso, runner)
                .put("task", taskId)
                .put("op_id", opId)
            post("window.onRunStart&&onRunStart($r)")
        }
    }

    /** List runs filtered by [state] (empty = all). Answers via `onRuns({state, ok, runs?, next_cursor?, ...})`. */
    @JavascriptInterface
    fun listRuns(state: String) {
        runIo.execute {
            val r = runs.list(state).put("state", state)
            post("window.onRuns&&onRuns($r)")
        }
    }

    /** In-memory last good run lists keyed by state ("all" when empty). */
    @JavascriptInterface
    fun cachedRuns(): String = if (!paired()) "{}" else runs.cachedRuns().toString()

    /** Fetch one run detail + checkpoints + events. Answers via `onRunDetail({id, ok, ...})`. */
    @JavascriptInterface
    fun runDetail(id: String) {
        runIo.execute {
            val r = runs.detail(id).put("id", id)
            post("window.onRunDetail&&onRunDetail($r)")
        }
    }

    /** Fetch runs for one task from GET /v1/tasks/:id. Answers via `onTaskRuns({task, ok, runs?, ...})`. */
    @JavascriptInterface
    fun taskRuns(taskId: String) {
        runIo.execute {
            val r = runs.taskRuns(taskId).put("task", taskId)
            post("window.onTaskRuns&&onTaskRuns($r)")
        }
    }

    /** Perform run action (answer, approve, stop, accept, reject, cancel). Answers via `onRunAction({id, action, ok, ...})`. */
    @JavascriptInterface
    fun runAction(id: String, action: String, text: String) {
        runIo.execute {
            val r = runs.action(id, action, text).put("id", id).put("action", action)
            post("window.onRunAction&&onRunAction($r)")
        }
    }

    /** Queue a recovery merge (`close` or `continue`). Answers via `onRunAction({id, action, ok, ...})`. */
    @JavascriptInterface
    fun mergeRun(id: String, mode: String) {
        runIo.execute {
            val r = runs.merge(id, mode).put("id", id).put("action", "merge_$mode")
            post("window.onRunAction&&onRunAction($r)")
        }
    }

    /** Resume a review or failed run with an optional answer/hint. Answers via `onRunAction({id, action, ok, ...})`. */
    @JavascriptInterface
    fun resumeRun(id: String, answer: String) {
        runIo.execute {
            val r = runs.resume(id, answer).put("id", id).put("action", "resume")
            post("window.onRunAction&&onRunAction($r)")
        }
    }

    /** Split a blocked step (`auto` or `manual`). Answers via `onRunAction({id, action, ok, ...})`. */
    @JavascriptInterface
    fun splitRun(id: String, stepN: Int, mode: String, hint: String, partsJson: String) {
        runIo.execute {
            val r = runs.split(id, stepN, mode, hint, partsJson).put("id", id).put("action", "split_$mode")
            post("window.onRunAction&&onRunAction($r)")
        }
    }

    /** Fetch the plan bundle of one task. Answers via `onPlanBundle({task, ok, bundle?, error?, ...})`; `error` is `not_found` when none exists. */
    @JavascriptInterface
    fun planBundle(taskId: String) {
        runIo.execute {
            val r = runs.planBundle(taskId).put("task", taskId)
            post("window.onPlanBundle&&onPlanBundle($r)")
        }
    }

    /** Start plan generation on [taskId]. Answers via `onPlanGenStart({task, op_id, ok, run? | error, reason?})`. */
    @JavascriptInterface
    fun generatePlan(taskId: String, opId: String, tier: String, runner: String, hint: String) {
        runIo.execute {
            val r = runs.generatePlan(taskId, opId, tier, runner, hint)
                .put("task", taskId)
                .put("op_id", opId)
            post("window.onPlanGenStart&&onPlanGenStart($r)")
        }
    }

    /** Plan layouts the hub accepts (from the schema), as a JSON array. */
    @JavascriptInterface
    fun planLayouts(): String = org.json.JSONArray(S.PLAN_LAYOUTS).toString()

    /** Cached hub projects (sanitised). */
    @JavascriptInterface
    fun projects(): String = if (!paired()) "[]" else records.projects().toString()

    /** Trigger a light long-press haptic tick on the WebView. */
    @JavascriptInterface
    fun haptic() {
        haptic.invoke()
    }

    /** Open an https:// URL in the system browser. */
    @JavascriptInterface
    fun openLink(url: String) {
        openLink.invoke(url)
    }
}
