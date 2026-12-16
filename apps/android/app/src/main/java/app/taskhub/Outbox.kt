package app.taskhub

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import org.json.JSONTokener
import java.math.BigInteger
import java.security.SecureRandom
import java.time.Instant
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean
import taskhub.schema.TaskhubSchema as S

/** Authenticated POST on the hub. The app wires this to [HubClient.post]; tests use a fake. */
fun interface HubSink {
    fun post(path: String, body: JSONObject): HubResult
}

/** Makes ULIDs for task ids and op ids. Tests use a seeded, rising source. */
fun interface IdSource {
    fun newId(): String
}

/** 26 characters: 10 of time (ms), 16 of randomness. Same as make_ulid in cli/hubclient.py. */
class UlidSource(private val clock: Clock, private val random: () -> BigInteger = { BigInteger(80, SecureRandom()) }) : IdSource {
    override fun newId(): String = encode(clock.nowMs(), random())

    companion object {
        private const val CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
        fun encode(tsMs: Long, rand: BigInteger): String {
            val n = BigInteger.valueOf(tsMs).shiftLeft(80).or(rand)
            val sb = StringBuilder(26)
            for (i in 25 downTo 0) sb.append(CROCKFORD[n.shiftRight(5 * i).and(BigInteger.valueOf(31)).toInt()])
            return sb.toString()
        }
    }
}

enum class FlushStatus { OK, OFFLINE, UNAUTHORIZED, UPGRADE_REQUIRED, NOT_PAIRED, BUSY }

/** [sent] = ops the hub answered "ok". [heldOld] = ops kept back because they are older than 60 days (the user decides). */
data class FlushResult(val status: FlushStatus, val sent: Int = 0, val dropped: Int = 0, val parked: Int = 0, val heldOld: Int = 0, val reason: String? = null)

/**
 * The phone's outbox. Lives in its own file, apart from the task cache.
 *  - [create] and [save] queue ops and answer at once; [flush] sends them in order, at most OPS_PER_REQUEST (40) per request.
 *  - 401 or any network failure keeps every op. Nothing leaves the queue without a hub answer or a user choice.
 *  - Ops older than 60 days are held until the user calls [resolveOld].
 *  - [overlay] shows queued work over the cached tasks (pending-code cards, queued edits).
 * The lock is never held during a network call.
 */
class Outbox(
    private val file: CacheFile,
    private val clock: Clock,
    private val ids: IdSource,
    private val sink: HubSink,
    private val hubKey: () -> String?,
) {
    private val lock = Any()
    private val running = AtomicBoolean(false)
    private val queue = ArrayList<JSONObject>()
    private val parked = ArrayList<OutboxLogic.Parked>()
    private val dropped = ArrayList<JSONObject>()
    private val inFlight = HashSet<String>()
    private var lastError: String? = null

    init { load(file.read()) }

    // ---------------- writes ----------------

    /**
     * Queue a create op (name + optional text, section, priority). Works offline. Returns {ok, task} (the pending card) or {ok:false, error}.
     * A blank [section] or [priority] is left out: the task then lands in Inbox, or has no priority.
     */
    fun create(name: String, text: String?, section: String? = null, priority: String? = null): JSONObject = synchronized(lock) {
        val n = name.trim()
        if (n.isEmpty()) return fail("invalid")
        Validate.validateField("name", n).firstOrNull()?.let { return fail(it) }
        val fields = JSONObject().put("name", n)
        for ((key, raw) in listOf("section" to section, "priority" to priority)) {
            val v = raw?.trim().orEmpty()
            if (v.isEmpty()) continue
            Validate.validateField(key, v).firstOrNull()?.let { return fail(it) }
            fields.put(key, v)
        }
        val t = text?.trim().orEmpty()
        if (t.isNotEmpty()) {
            if (t.toByteArray(Charsets.UTF_8).size > S.BODY_BYTES) return fail("too_large")
            fields.put("body", t)
        }
        val op = JSONObject().put("op_id", ids.newId()).put("kind", "create").put("task", ids.newId())
            .put("fields", fields).put("client_at", iso(clock.nowMs())).put("schema", S.SCHEMA_VERSION)
        queue.add(op)
        persist()
        JSONObject().put("ok", true).put("task", pendingView(op))
    }

    /**
     * Queue an edit of [key] on task [dir]. [base] = the cached tasks (HubSync.tasks()). [online] = the last hub call worked.
     * Only section, priority and due may be queued offline; other fields need [online].
     * A task whose create is still queued gets the value inside the create op (no compare-and-set needed).
     * Returns {ok, task} (the task with the edit shown) or {ok:false, error}.
     */
    fun save(dir: String, key: String, value: Any?, base: JSONArray, online: Boolean): JSONObject = synchronized(lock) {
        val view = overlay(base).let { a -> (0 until a.length()).map { a.getJSONObject(it) }.firstOrNull { it.optString("dir") == dir } }
            ?: return fail("not_found")
        val new = if (value == JSONObject.NULL) null else value
        val old = view.opt(key).let { if (it == JSONObject.NULL) null else it }
        if (key !in S.SET_FIELDS) return fail("invalid_field")
        if (key !in OFFLINE_SET && !online) return fail("needs_network")
        for (v in listOf(old, new)) Validate.validateField(key, v).firstOrNull()?.let { return fail(it) }
        if (old == new) return JSONObject().put("ok", true).put("task", view)
        val create = queue.firstOrNull { it.optString("kind") == "create" && it.optString("task") == dir && it.getString("op_id") !in inFlight }
        if (create != null) {
            val f = create.getJSONObject("fields")
            if (new == null) f.remove(key) else f.put(key, new)
        } else {
            queue.add(
                JSONObject().put("op_id", ids.newId()).put("kind", "set").put("task", dir).put("field", key)
                    .put("old", old ?: JSONObject.NULL).put("new", new ?: JSONObject.NULL)
                    .put("client_at", iso(clock.nowMs())).put("schema", S.SCHEMA_VERSION),
            )
        }
        persist()
        val after = overlay(base).let { a -> (0 until a.length()).map { a.getJSONObject(it) }.first { it.optString("dir") == dir } }
        JSONObject().put("ok", true).put("task", after)
    }

    // ---------------- flush ----------------

    /**
     * Send queued ops in order, at most OPS_PER_REQUEST (40) per request. [approveOld] sends ops older than 60 days too.
     * 401, 426, a network error or an HTTP error stop the loop and keep every op in the queue.
     */
    fun flush(approveOld: Boolean = false): FlushResult {
        if (hubKey() == null) return FlushResult(FlushStatus.NOT_PAIRED)
        if (!running.compareAndSet(false, true)) return FlushResult(FlushStatus.BUSY)
        try {
            val heldIds: Set<String>
            val heldTasks: Set<String>
            synchronized(lock) {
                val old = if (approveOld) emptyList() else oldOpsLocked()
                heldIds = old.map { it.getString("op_id") }.toSet()
                heldTasks = old.map { it.optString("task") }.toSet()
            }
            var sent = 0
            var droppedN = 0
            var status = FlushStatus.OK
            var reason: String? = null
            while (true) {
                val batch = synchronized(lock) {
                    val sendable = queue.filter { it.getString("op_id") !in heldIds && it.optString("task") !in heldTasks }
                    OutboxLogic.nextBatch(sendable, parked).also { b -> inFlight.clear(); b.forEach { inFlight.add(it.getString("op_id")) } }
                }
                if (batch.isEmpty()) break
                val r = try { sink.post("/v1/ops", JSONObject().put("ops", JSONArray(batch))) } catch (e: Exception) { HubResult.Network(e.javaClass.simpleName) }
                synchronized(lock) { inFlight.clear() }
                when (r) {
                    is HubResult.Ok -> {
                        val answers = parseAnswers(r.body)
                        if (answers == null) { status = FlushStatus.OFFLINE; reason = "bad_reply"; break }
                        val step: Int? = try {
                            synchronized(lock) {
                                val before = queue.size
                                val a = OutboxLogic.applyAnswers(queue, parked, batch, answers)
                                queue.clear(); queue.addAll(a.queue)
                                parked.clear(); parked.addAll(a.parked)
                                dropped.addAll(a.dropped)
                                persist()
                                droppedN += a.dropped.size
                                sent += answers.values.count { it.optString("status") == "ok" }
                                if (queue.size == before && a.dropped.isEmpty()) 0 else 1
                            }
                        } catch (e: IllegalArgumentException) { null }
                        if (step == null) { status = FlushStatus.OFFLINE; reason = "bad_reply"; break }
                        if (step == 0) break // the hub answered nothing for this batch: stop instead of looping
                    }
                    HubResult.Unauthorized -> { status = FlushStatus.UNAUTHORIZED; break }
                    HubResult.UpgradeRequired -> { status = FlushStatus.UPGRADE_REQUIRED; break }
                    is HubResult.HttpError -> { status = FlushStatus.OFFLINE; reason = "http_${r.status}"; break }
                    is HubResult.Network -> { status = FlushStatus.OFFLINE; reason = "network"; break }
                }
            }
            return synchronized(lock) {
                lastError = when (status) {
                    FlushStatus.UNAUTHORIZED -> "unauthorized"
                    FlushStatus.UPGRADE_REQUIRED -> "upgrade_required"
                    FlushStatus.OFFLINE -> "offline"
                    else -> null
                }
                FlushResult(status, sent, droppedN, parked.size, heldIds.size, reason)
            }
        } finally { running.set(false) }
    }

    private fun parseAnswers(body: JSONObject?): Map<String, JSONObject>? {
        val a = body?.optJSONArray("answers") ?: return null
        val out = HashMap<String, JSONObject>()
        for (i in 0 until a.length()) {
            val x = a.optJSONObject(i) ?: return null
            if (!x.has("op_id") || !x.has("status")) return null
            out[x.getString("op_id")] = x
        }
        return out
    }

    // ---------------- old ops (older than 60 days) ----------------

    /** Caller holds the lock. An op with no readable client_at counts as new. */
    private fun oldOpsLocked(): List<JSONObject> {
        val cutoff = clock.nowMs() - S.OUTBOX_MAX_AGE_DAYS * 86_400_000L
        return queue.filter { (parseIso(it.optString("client_at")) ?: Long.MAX_VALUE) < cutoff }
    }

    /** Ops waiting for the user's choice, and the oldest date as "12 Sep" (local zone). */
    fun oldInfo(): JSONObject? = synchronized(lock) {
        val old = oldOpsLocked()
        if (old.isEmpty()) return null
        val first = old.minOf { parseIso(it.optString("client_at")) ?: Long.MAX_VALUE }
        val label = DateTimeFormatter.ofPattern("d MMM", Locale.ENGLISH).format(Instant.ofEpochMilli(first).atZone(clock.zone))
        JSONObject().put("count", old.size).put("since", label)
    }

    /** "discard": drop the old ops, and the later ops on a discarded create. "send": flush including the old ops. Returns the flush result, or null for any other value. */
    fun resolveOld(decision: String): FlushResult? {
        if (decision == "discard") {
            synchronized(lock) {
                val old = oldOpsLocked()
                val gone = old.map { it.getString("op_id") }.toSet()
                val orphan = old.filter { it.optString("kind") == "create" }.map { it.optString("task") }.toSet() // later ops on a discarded create have no task to edit
                queue.removeAll { it.getString("op_id") in gone || it.optString("task") in orphan }
                persist()
            }
            return flush()
        }
        if (decision == "send") return flush(approveOld = true)
        return null
    }

    // ---------------- view ----------------

    /** The cached tasks with queued work shown: pending-code cards for queued creates, queued set values applied. Parked ops are not applied. */
    fun overlay(base: JSONArray): JSONArray = synchronized(lock) {
        val have = HashSet<String>()
        val out = ArrayList<JSONObject>()
        for (i in 0 until base.length()) {
            val t = JSONObject(base.getJSONObject(i).toString())
            have.add(t.optString("dir"))
            out.add(t)
        }
        for (op in queue) {
            if (op.optString("kind") == "create" && op.getString("task") !in have) out.add(pendingView(op))
        }
        val byDir = out.associateBy { it.optString("dir") }
        for (op in queue) {
            if (op.optString("kind") != "set") continue
            byDir[op.optString("task")]?.put(op.getString("field"), op.opt("new") ?: JSONObject.NULL)
        }
        // Chips: "conflict" for a parked conflict; "sync failed" for a rejected op. A rejected create shows as a card too.
        for (p in parked) {
            val task = p.op.optString("task")
            val flag = if (p.status == "conflict") "conflict" else "sync_failed"
            val card = byDir[task]
            if (card != null) card.put(flag, true)
            else if (p.op.optString("kind") == "create") out.add(pendingView(p.op).put(flag, true))
        }
        JSONArray(out)
    }

    // ---------------- resolve (review) ----------------

    /** The sheet entries (see [Review.items]) over the shown tasks. */
    fun review(base: JSONArray): JSONArray = synchronized(lock) { Review.items(parked, dropped, overlay(base), clock.zone) }

    /**
     * Resolve one sheet entry by its op id. [action] is one of [Review] KEEP_HUB, KEEP_MINE, RETRY, RESTORE, DISCARD.
     * Only the actions the spec offers for that entry work (else error not_offered). Returns {ok} or {ok:false, error}.
     *  - KEEP_HUB drops the op. The shown value is the Hub value already (parked ops are not applied).
     *  - KEEP_MINE queues a new op {old: the Hub value from the answer, new: your value}.
     *  - RETRY queues the op again with the same task, field, old and new (a new op_id: the hub replays an answer by op_id).
     *  - RESTORE calls POST /v1/tasks/:id/restore, then does RETRY.
     *  - DISCARD drops the op; for a failed create it drops the dependents too (Discard all).
     * The caller flushes afterwards.
     */
    fun resolve(opId: String, action: String): JSONObject {
        val restoreTask: String = synchronized(lock) {
            val p = parked.firstOrNull { it.op.optString("op_id") == opId }
            if (p == null) {
                val d = dropped.firstOrNull { it.optString("op_id") == opId } ?: return fail("not_found")
                if (action != Review.DISCARD) return fail("not_offered")
                discardTaskLocked(d.optString("task"))
                persist()
                return ok()
            }
            val kind = Review.kindOf(p)
            if (action !in Review.actionsFor(kind)) return fail("not_offered")
            when (action) {
                Review.KEEP_HUB -> { parked.remove(p); persist(); return ok() }
                Review.KEEP_MINE -> {
                    val result = p.answer.optJSONObject("result")
                    if (result == null || !result.has("current")) return fail("no_hub_value")
                    val hub = result.get("current")
                    parked.remove(p)
                    val fresh = JSONObject().put("op_id", ids.newId()).put("kind", "set").put("task", p.op.optString("task")).put("field", p.op.getString("field"))
                        .put("old", hub).put("new", p.op.opt("new") ?: JSONObject.NULL)
                        .put("client_at", iso(clock.nowMs())).put("schema", S.SCHEMA_VERSION)
                    insertQueued(fresh)
                    persist(); return ok()
                }
                Review.RETRY -> { requeueLocked(p); persist(); return ok() }
                Review.DISCARD -> { discardTaskLocked(if (kind == Review.K_CREATE_FAILED) p.op.optString("task") else null, p); persist(); return ok() }
                else -> p.op.optString("task") // RESTORE
            }
        }
        val r = try { sink.post("/v1/tasks/$restoreTask/restore", JSONObject()) } catch (e: Exception) { HubResult.Network(e.javaClass.simpleName) }
        return when (r) {
            is HubResult.Ok -> synchronized(lock) {
                val p = parked.firstOrNull { it.op.optString("op_id") == opId } ?: return fail("not_found")
                requeueLocked(p); persist(); ok()
            }
            HubResult.Unauthorized -> fail("unauthorized")
            HubResult.UpgradeRequired -> fail("upgrade_required")
            is HubResult.HttpError -> fail("restore_failed")
            is HubResult.Network -> fail("offline")
        }
    }

    private fun ok() = JSONObject().put("ok", true)

    /** Caller holds the lock. Puts [op] before the first queued op on the same task and field (so the chain of old values holds), else last. */
    private fun insertQueued(op: JSONObject) {
        val i = queue.indexOfFirst { it.optString("task") == op.optString("task") && it.optString("field") == op.optString("field") }
        if (i < 0) queue.add(op) else queue.add(i, op)
    }

    /** Caller holds the lock. The op goes back to the queue with a new op_id. A failed create takes its dependents back too. */
    private fun requeueLocked(p: OutboxLogic.Parked) {
        parked.remove(p)
        val fresh = JSONObject(p.op.toString()).put("op_id", ids.newId())
        if (p.op.optString("kind") == "create") {
            val task = p.op.optString("task")
            val deps = dropped.filter { it.optString("task") == task }
            dropped.removeAll(deps.toSet())
            queue.add(fresh)
            deps.forEach { queue.add(JSONObject(it.toString()).put("op_id", ids.newId())) }
        } else insertQueued(fresh)
    }

    /** Caller holds the lock. Drops [parkedOp] and, when [task] is given, every parked and dropped op of that task. */
    private fun discardTaskLocked(task: String?, parkedOp: OutboxLogic.Parked? = null) {
        if (parkedOp != null) parked.remove(parkedOp)
        if (task != null) {
            dropped.removeAll { it.optString("task") == task }
            parked.removeAll { it.op.optString("task") == task && it.op.optString("kind") == "create" }
        }
    }

    /** A queued create as a card: no code yet ("pending"), in Inbox (inbox = true, no section). */
    private fun pendingView(op: JSONObject): JSONObject {
        val f = op.getJSONObject("fields")
        val t = JSONObject(f.toString())
        val at = op.optString("client_at")
        t.put("id", op.getString("task")).put("dir", op.getString("task")).put("code", JSONObject.NULL).put("pending", true)
        if (!t.has("status")) t.put("status", "active")
        t.put("inbox", true).put("created", at).put("updated", at)
        return t
    }

    /** Counts for the banners. [error] is the last flush failure: unauthorized, upgrade_required, offline, or null. */
    fun status(): JSONObject = synchronized(lock) {
        JSONObject()
            .put("queued", queue.size).put("parked", parked.size).put("dropped", dropped.size)
            .put("error", lastError ?: JSONObject.NULL)
            .put("old", oldInfo() ?: JSONObject.NULL)
    }

    fun error(): String? = synchronized(lock) { lastError }
    fun queued(): List<JSONObject> = synchronized(lock) { queue.map { JSONObject(it.toString()) } }
    fun parkedEntries(): List<OutboxLogic.Parked> = synchronized(lock) { ArrayList(parked) }
    fun droppedOps(): List<JSONObject> = synchronized(lock) { dropped.map { JSONObject(it.toString()) } }

    // ---------------- file ----------------

    private fun fail(code: String) = JSONObject().put("ok", false).put("error", code)

    /** Caller holds the lock. A failed write keeps the in-memory queue; the next change writes the whole file again. */
    private fun persist() {
        val o = JSONObject().put("v", 1)
        o.put("queue", JSONArray(queue))
        o.put("parked", JSONArray().also { a -> parked.forEach { a.put(JSONObject().put("op", it.op).put("status", it.status).put("answer", it.answer)) } })
        o.put("dropped", JSONArray(dropped))
        try { file.write(o.toString()) } catch (e: Exception) { /* see above */ }
    }

    private fun load(text: String?) {
        if (text == null) return
        try {
            val o = JSONObject(text)
            if (o.optInt("v") != 1) return
            val q = o.getJSONArray("queue")
            val p = o.getJSONArray("parked")
            val d = o.getJSONArray("dropped")
            val lq = (0 until q.length()).map { q.getJSONObject(it) }
            val lp = (0 until p.length()).map { p.getJSONObject(it).let { e -> OutboxLogic.Parked(e.getJSONObject("op"), e.getString("status"), e.getJSONObject("answer")) } }
            val ld = (0 until d.length()).map { d.getJSONObject(it) }
            queue.addAll(lq); parked.addAll(lp); dropped.addAll(ld)
        } catch (e: JSONException) { /* a broken file starts empty */ }
    }

    companion object {
        /** Fields that may sit in the outbox while offline. */
        val OFFLINE_SET = setOf("section", "priority", "due")

        fun iso(ms: Long): String = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(java.time.ZoneOffset.UTC).format(Instant.ofEpochMilli(ms))
        fun parseIso(s: String): Long? = try { Instant.parse(s).toEpochMilli() } catch (e: Exception) { null }

        /** JS sends the value as JSON text. Returns null/String/Number/Boolean, or JSONObject.NULL for null. */
        fun parseValue(valueJson: String): Any? = try { JSONTokener(valueJson).nextValue() } catch (e: JSONException) { null }
    }
}
