package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/**
 * The review words, in one place. The page reads them through TaskBridge.terms(),
 * so the sheet, the chips and the banners never carry their own copy.
 */
object Terms {
    const val CONFLICT = "conflict"                 // the red chip on a card
    const val SYNC_FAILED = "sync failed"           // the chip for a rejected op; only rejected ops and network errors
    const val YOURS = "Yours"
    const val HUB = "Hub"
    const val KEEP_HUB = "Keep Hub"                 // primary
    const val KEEP_MINE = "Keep mine"
    const val RETRY = "Retry"
    const val RESTORE = "Restore task"              // then Retry
    const val DISCARD = "Discard"
    const val DISCARD_ALL = "Discard all"
    const val RETRY_AFTER_UPDATE = "Retry after an app update"
    const val SYNC_FAILED_RETRYING = "sync failed, retrying"
    const val RETRY_NOW = "Retry now"
    const val UPDATE_APP = "Update the app"
    const val RE_PAIR = "re-pair this device"

    fun json(): JSONObject = JSONObject()
        .put("conflict", CONFLICT).put("syncFailed", SYNC_FAILED).put("yours", YOURS).put("hub", HUB)
        .put("keepHub", KEEP_HUB).put("keepMine", KEEP_MINE).put("retry", RETRY).put("restore", RESTORE)
        .put("discard", DISCARD).put("discardAll", DISCARD_ALL).put("retryAfterUpdate", RETRY_AFTER_UPDATE)
        .put("syncFailedRetrying", SYNC_FAILED_RETRYING).put("retryNow", RETRY_NOW).put("updateApp", UPDATE_APP)
}

/** What the sheet offers for each parked op (review table). Pure Kotlin. */
object Review {
    const val KEEP_HUB = "keep_hub"
    const val KEEP_MINE = "keep_mine"
    const val RETRY = "retry"
    const val RESTORE = "restore"
    const val DISCARD = "discard"

    const val K_CONFLICT = "conflict"
    const val K_DELETED = "deleted"
    const val K_CREATE_FAILED = "create_failed"
    const val K_REJECTED = "rejected"
    const val K_DEPENDENT = "dependent"

    fun kindOf(p: OutboxLogic.Parked): String {
        val kind = p.op.optString("kind")
        return when {
            p.status == "conflict" -> K_CONFLICT
            kind == "create" -> K_CREATE_FAILED
            p.status == "rejected:deleted" -> K_DELETED
            else -> K_REJECTED
        }
    }

    /** Actions offered, in button order. The first is the primary one. */
    fun actionsFor(kind: String): List<String> = when (kind) {
        K_CONFLICT -> listOf(KEEP_HUB, KEEP_MINE, RETRY)
        K_DELETED -> listOf(RESTORE, DISCARD)
        K_CREATE_FAILED -> listOf(RETRY, DISCARD)
        else -> listOf(DISCARD) // rejected:invalid and the rest, and dependents of a failed create
    }

    fun label(action: String, kind: String): String = when (action) {
        KEEP_HUB -> Terms.KEEP_HUB
        KEEP_MINE -> Terms.KEEP_MINE
        RETRY -> Terms.RETRY
        RESTORE -> Terms.RESTORE
        else -> if (kind == K_CREATE_FAILED || kind == K_DEPENDENT) Terms.DISCARD_ALL else Terms.DISCARD
    }

    private fun show(v: Any?): String = if (v == null || v == JSONObject.NULL) "none" else v.toString()

    private fun reasonText(status: String): String = when (status.removePrefix("rejected:")) {
        "deleted" -> "the task was deleted"
        "invalid" -> "bad value"
        "invalid_field" -> "field not allowed"
        "forbidden" -> "not allowed for this device"
        "too_large" -> "too large"
        "delegated" -> "a private task cannot be delegated"
        else -> status.removePrefix("rejected:")
    }

    private fun hhmm(iso: String, zone: ZoneId): String? {
        val ms = Outbox.parseIso(iso) ?: return null
        return DateTimeFormatter.ofPattern("HH:mm").format(Instant.ofEpochMilli(ms).atZone(zone))
    }

    private fun button(action: String, kind: String, primary: Boolean) =
        JSONObject().put("act", action).put("label", label(action, kind)).put("primary", primary)

    private fun buttons(kind: String): JSONArray {
        val a = JSONArray()
        actionsFor(kind).forEachIndexed { i, act -> a.put(button(act, kind, i == 0)) }
        return a
    }

    /**
     * One entry per parked op, plus one per group of dropped dependents with no parked create.
     * [tasks] = the overlay (task name and code). Each entry: {id, task, code, name, kind, chip, title, buttons, ...}.
     */
    fun items(parked: List<OutboxLogic.Parked>, dropped: List<JSONObject>, tasks: JSONArray, zone: ZoneId): JSONArray {
        val byDir = HashMap<String, JSONObject>()
        for (i in 0 until tasks.length()) tasks.getJSONObject(i).let { byDir[it.optString("dir")] = it }
        fun head(op: JSONObject, kind: String, chip: String, title: String): JSONObject {
            val t = byDir[op.optString("task")]
            val name = t?.optString("name")?.takeIf { it.isNotEmpty() } ?: op.optJSONObject("fields")?.optString("name").orEmpty()
            return JSONObject().put("id", op.getString("op_id")).put("task", op.optString("task"))
                .put("code", if (t == null || t.isNull("code")) JSONObject.NULL else t.get("code")).put("name", name)
                .put("kind", kind).put("chip", chip).put("title", title).put("buttons", buttons(kind))
        }
        fun dependents(task: String) = JSONArray().also { a ->
            dropped.filter { it.optString("task") == task }.forEach { d ->
                a.put(JSONObject().put("field", d.optString("field")).put("new", show(d.opt("new"))))
            }
        }
        val out = JSONArray()
        val createTasks = parked.filter { it.op.optString("kind") == "create" }.map { it.op.optString("task") }.toSet()
        for (p in parked) {
            val kind = kindOf(p)
            val op = p.op
            val field = op.optString("field")
            when (kind) {
                K_CONFLICT -> {
                    val at = hhmm(op.optString("client_at"), zone)
                    val hub = p.answer.optJSONObject("result")?.opt("current")
                    out.put(
                        head(op, kind, Terms.CONFLICT, "Conflict: $field")
                            .put("field", field).put("yours", show(op.opt("new"))).put("yours_note", at?.let { "edited $it" } ?: JSONObject.NULL)
                            .put("hub", show(hub)),
                    )
                }
                K_CREATE_FAILED -> out.put(
                    head(op, kind, Terms.SYNC_FAILED, "Could not create the task")
                        .put("reason", reasonText(p.status)).put("note", Terms.RETRY_AFTER_UPDATE)
                        .put("dependents", dependents(op.optString("task"))),
                )
                K_DELETED -> out.put(head(op, kind, Terms.SYNC_FAILED, "Could not change $field").put("field", field).put("reason", reasonText(p.status)))
                else -> out.put(head(op, kind, Terms.SYNC_FAILED, "Could not change $field").put("field", field).put("reason", reasonText(p.status)))
            }
        }
        val seen = HashSet<String>()
        for (d in dropped) {
            val task = d.optString("task")
            if (task in createTasks || !seen.add(task)) continue
            out.put(head(d, K_DEPENDENT, Terms.SYNC_FAILED, "Changes to a task that was never created").put("dependents", dependents(task)))
        }
        return out
    }
}
