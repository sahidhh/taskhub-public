package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import taskhub.schema.TaskhubSchema as S

/**
 * Pure Kotlin run operations over [HubSource] and [HubSink]. No Android imports, no logging.
 * Every public method validates inputs before network I/O and returns a standard JSON envelope:
 * - success: `{"ok":true, ...}`
 * - failure: `{"ok":false, "error":"<code>", "status":<int|0>, "message":<string|null>, "current":<object|null>, "reasons":<array|null>, "queued_reason":<string|null>}`
 */
class Runs(
    private val source: HubSource,
    private val sink: HubSink,
    private val ids: IdSource,
    private val paired: () -> Boolean,
) {
    private val cache = RunsCache()

    fun newOpId(): String = ids.newId()

    fun cachedRuns(): JSONObject = cache.snapshot()

    fun startRun(taskId: String, opId: String, runAtIso: String, runner: String): JSONObject {
        if (!ULID_RX.matches(taskId) || !ULID_RX.matches(opId)) return fail("invalid")
        if (runAtIso.isNotEmpty() && !ISO_RX.matches(runAtIso)) return fail("invalid")
        if (runner.isNotEmpty() && !NAME_RX.matches(runner)) return fail("invalid")
        if (!paired()) return fail("not_paired")

        val body = JSONObject().put("op_id", opId)
        if (runAtIso.isNotEmpty()) body.put("run_at", runAtIso)
        if (runner.isNotEmpty()) body.put("runner", runner)

        return when (val r = safePost("/v1/tasks/$taskId/runs", body)) {
            is HubResult.Ok -> {
                val run = r.body?.optJSONObject("run")
                if (run == null) fail("bad_reply", r.status)
                else JSONObject().put("ok", true).put("run", run)
            }
            else -> mapError(r)
        }
    }

    fun list(state: String): JSONObject {
        if (state.isNotEmpty() && state !in RUN_STATES) return fail("invalid")
        if (!paired()) return fail("not_paired")

        val path = "/v1/runs?limit=${S.PAGE_RUNS_MAX}" +
            (if (state.isNotEmpty()) "&state=${URLEncoder.encode(state, "UTF-8")}" else "")

        return when (val r = safeGet(path)) {
            is HubResult.Ok -> {
                val runs = r.body?.optJSONArray("runs") ?: JSONArray()
                val nextCursor = r.body?.opt("next_cursor") ?: JSONObject.NULL
                cache.put(state.ifEmpty { "all" }, runs)
                JSONObject().put("ok", true).put("runs", runs).put("next_cursor", nextCursor)
            }
            else -> mapError(r)
        }
    }

    fun detail(id: String): JSONObject {
        if (!ULID_RX.matches(id)) return fail("invalid")
        if (!paired()) return fail("not_paired")

        return when (val r = safeGet("/v1/runs/$id")) {
            is HubResult.Ok -> {
                val run = r.body?.optJSONObject("run") ?: return fail("bad_reply", r.status)
                val checkpoints = r.body.optJSONArray("checkpoints") ?: JSONArray()
                val events = r.body.optJSONArray("events") ?: JSONArray()
                JSONObject().put("ok", true).put("id", id).put("run", run)
                    .put("checkpoints", checkpoints).put("events", events)
            }
            else -> mapError(r)
        }
    }

    fun taskRuns(taskId: String): JSONObject {
        if (!ULID_RX.matches(taskId)) return fail("invalid")
        if (!paired()) return fail("not_paired")

        return when (val r = safeGet("/v1/tasks/$taskId")) {
            is HubResult.Ok -> {
                val runs = r.body?.optJSONArray("runs") ?: JSONArray()
                JSONObject().put("ok", true).put("task", taskId).put("runs", runs)
            }
            else -> mapError(r)
        }
    }

    fun action(id: String, action: String, text: String): JSONObject {
        if (!ULID_RX.matches(id)) return fail("invalid")
        val trimmed = text.trim()
        val route: String
        val payload: JSONObject
        when (action) {
            "answer" -> {
                if (trimmed.isEmpty() || text.toByteArray(Charsets.UTF_8).size > S.TEXT_BYTES) return fail("invalid")
                route = "/v1/runs/$id/answer"
                payload = JSONObject().put("text", text)
            }
            "approve" -> {
                if (!DIGITS_RX.matches(trimmed)) return fail("invalid")
                route = "/v1/runs/$id/answer"
                payload = JSONObject().put("text", "approve S$trimmed")
            }
            "stop" -> {
                if (trimmed.isEmpty() || APPROVE_RX.matches(trimmed) || text.toByteArray(Charsets.UTF_8).size > S.TEXT_BYTES) {
                    return fail("invalid")
                }
                route = "/v1/runs/$id/answer"
                payload = JSONObject().put("text", text)
            }
            "accept" -> {
                route = "/v1/runs/$id/accept"
                payload = JSONObject()
            }
            "reject" -> {
                if (trimmed.isEmpty() || text.length > REJECT_MAX_CHARS) return fail("invalid")
                route = "/v1/runs/$id/reject"
                payload = JSONObject().put("reason", text)
            }
            "cancel" -> {
                route = "/v1/runs/$id/cancel"
                payload = JSONObject()
            }
            else -> return fail("invalid")
        }
        if (!paired()) return fail("not_paired")

        return when (val r = safePost(route, payload)) {
            is HubResult.Ok -> okResult(r.body, "state", "phase")
            else -> mapError(r)
        }
    }

    fun merge(id: String, mode: String): JSONObject {
        if (!ULID_RX.matches(id) || mode !in MERGE_MODES) return fail("invalid")
        if (!paired()) return fail("not_paired")
        return when (val r = safePost("/v1/runs/$id/merge", JSONObject().put("mode", mode))) {
            is HubResult.Ok -> okResult(r.body, "state", "phase")
            else -> mapError(r)
        }
    }

    fun resume(id: String, answer: String): JSONObject {
        if (!ULID_RX.matches(id)) return fail("invalid")
        if (answer.isNotEmpty() && (answer.trim().isEmpty() || answer.toByteArray(Charsets.UTF_8).size > S.TEXT_BYTES)) {
            return fail("invalid")
        }
        if (!paired()) return fail("not_paired")
        val payload = JSONObject().apply { if (answer.isNotEmpty()) put("answer", answer) }
        return when (val r = safePost("/v1/runs/$id/resume", payload)) {
            is HubResult.Ok -> okResult(r.body, "state", "phase")
            else -> mapError(r)
        }
    }

    fun split(id: String, stepN: Int, mode: String, hint: String, partsJson: String): JSONObject {
        if (!ULID_RX.matches(id) || stepN !in 1..S.PLAN_MAX_STEPS || mode !in SPLIT_MODES) return fail("invalid")
        val payload = JSONObject().put("step_n", stepN).put("mode", mode)
        if (mode == "auto") {
            if (hint.isNotEmpty()) {
                if (hint.trim().isEmpty() || hint.toByteArray(Charsets.UTF_8).size > S.TEXT_BYTES) return fail("invalid")
                payload.put("hint", hint)
            }
        } else {
            val arr = try { JSONArray(partsJson) } catch (_: Exception) { return fail("invalid") }
            if (arr.length() !in 2..S.PLAN_MAX_STEPS) return fail("invalid")
            val parts = JSONArray()
            for (i in 0 until arr.length()) {
                val p = arr.optJSONObject(i) ?: return fail("invalid")
                val title = p.opt("title") as? String ?: return fail("invalid")
                val trimmed = title.trim()
                if (trimmed.isEmpty() || title.any { it == '\r' || it == '\n' || it == '\u2028' || it == '\u2029' } ||
                    trimmed.codePointCount(0, trimmed.length) !in 1..SPLIT_TITLE_MAX_CP
                ) {
                    return fail("invalid")
                }
                val rawBody = p.opt("body")
                val body: String? = when (rawBody) {
                    null, JSONObject.NULL -> null
                    is String -> rawBody
                    else -> return fail("invalid")
                }
                if (body != null && body.toByteArray(Charsets.UTF_8).size > S.DOC_BYTES) return fail("invalid")
                val partObj = JSONObject().put("title", title)
                if (body != null) partObj.put("body", body)
                parts.put(partObj)
            }
            payload.put("parts", parts)
        }
        if (!paired()) return fail("not_paired")
        return when (val r = safePost("/v1/runs/$id/split", payload)) {
            is HubResult.Ok -> okResult(r.body, "state", "phase", "rev", "checkpoints")
            else -> mapError(r)
        }
    }

    fun planBundle(taskId: String): JSONObject {
        if (!ULID_RX.matches(taskId)) return fail("invalid")
        if (!paired()) return fail("not_paired")
        return when (val r = safeGet("/v1/tasks/$taskId/plan-bundle")) {
            is HubResult.Ok -> {
                val bundle = r.body ?: return fail("bad_reply", r.status)
                JSONObject().put("ok", true).put("bundle", bundle)
            }
            else -> mapError(r)
        }
    }

    fun generatePlan(taskId: String, opId: String, tier: String, runner: String, hint: String): JSONObject {
        if (!ULID_RX.matches(taskId) || !ULID_RX.matches(opId) || tier !in S.PLAN_LAYOUTS) return fail("invalid")
        if (runner.isNotEmpty() && !NAME_RX.matches(runner)) return fail("invalid")
        if (hint.isNotEmpty() && (hint.trim().isEmpty() || hint.toByteArray(Charsets.UTF_8).size > S.TEXT_BYTES)) return fail("invalid")
        if (!paired()) return fail("not_paired")

        val body = JSONObject().put("op_id", opId).put("tier", tier)
        if (runner.isNotEmpty()) body.put("runner", runner)
        if (hint.isNotEmpty()) body.put("hint", hint)

        return when (val r = safePost("/v1/tasks/$taskId/plan-gen", body)) {
            is HubResult.Ok -> {
                val run = r.body?.optJSONObject("run") ?: return fail("bad_reply", r.status)
                JSONObject().put("ok", true).put("run", run)
            }
            is HubResult.HttpError -> mapError(r).also { out ->
                if (r.status == 422) {
                    val reason = r.body?.optJSONObject("current")?.opt("reason")
                    if (reason is String) out.put("reason", reason)
                }
            }
            else -> mapError(r)
        }
    }

    private fun okResult(body: JSONObject?, vararg keys: String): JSONObject {
        val out = JSONObject().put("ok", true)
        if (body != null) {
            for (k in keys) {
                if (body.has(k) && !body.isNull(k)) out.put(k, body.get(k))
            }
        }
        return out
    }

    private fun safeGet(path: String): HubResult =
        try { source.get(path) } catch (e: Exception) { HubResult.Network(e.javaClass.simpleName) }

    private fun safePost(path: String, body: JSONObject): HubResult =
        try { sink.post(path, body) } catch (e: Exception) { HubResult.Network(e.javaClass.simpleName) }

    private fun mapError(r: HubResult): JSONObject = when (r) {
        HubResult.Unauthorized -> fail("unauthorized", 401)
        HubResult.UpgradeRequired -> fail("upgrade_required", 426)
        is HubResult.Network -> fail("offline", 0)
        is HubResult.HttpError -> {
            val b = r.body
            val code = r.code ?: "http_${r.status}"
            JSONObject()
                .put("ok", false)
                .put("error", code)
                .put("status", r.status)
                .put("message", b?.opt("message")?.takeIf { it != JSONObject.NULL } ?: JSONObject.NULL)
                .put("current", b?.optJSONObject("current") ?: JSONObject.NULL)
                .put("reasons", b?.optJSONArray("reasons") ?: JSONObject.NULL)
                .put("queued_reason", b?.opt("queued_reason")?.takeIf { it != JSONObject.NULL } ?: JSONObject.NULL)
        }
        is HubResult.Ok -> fail("unknown", r.status)
    }

    private fun fail(code: String, status: Int = 0): JSONObject = JSONObject()
        .put("ok", false)
        .put("error", code)
        .put("status", status)
        .put("message", JSONObject.NULL)
        .put("current", JSONObject.NULL)
        .put("reasons", JSONObject.NULL)
        .put("queued_reason", JSONObject.NULL)

    companion object {
        private val ULID_RX = Regex("^[0-9A-HJKMNP-TV-Z]{26}$")
        private val ISO_RX = Regex("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(:\\d{2}(\\.\\d+)?)?(Z|[+-]\\d{2}:\\d{2})$")
        private val NAME_RX = Regex(S.NAME_REGEX)
        private val DIGITS_RX = Regex("^\\d+$")
        private val APPROVE_RX = Regex("^approve\\s+s\\d+$", RegexOption.IGNORE_CASE)
        private val RUN_STATES = setOf("queued", "running", "needs-input", "review", "done", "failed", "rejected", "cancelled")
        private val MERGE_MODES = setOf("close", "continue")
        private val SPLIT_MODES = setOf("auto", "manual")
        private const val REJECT_MAX_CHARS = 2000
        private const val SPLIT_TITLE_MAX_CP = 200
    }
}

/** In-memory last good run list per state key for instant paint on Agents open. */
class RunsCache {
    private val lock = Any()
    private val lists = LinkedHashMap<String, JSONArray>()

    fun put(key: String, runs: JSONArray) {
        synchronized(lock) {
            lists[key] = JSONArray(runs.toString())
        }
    }

    fun snapshot(): JSONObject = synchronized(lock) {
        JSONObject().also { o ->
            for ((k, v) in lists) o.put(k, JSONArray(v.toString()))
        }
    }
}
