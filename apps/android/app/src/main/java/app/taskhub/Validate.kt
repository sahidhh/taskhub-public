package app.taskhub

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import taskhub.schema.TaskhubSchema as S

/**
 * Validates a task record or the value of one `set` op.
 * Same rules as cli/validate.py and hub/src/logic/validate.ts in the taskhub repo; all three pass validation.json.
 * Values are plain Kotlin: null, String, Boolean, Int, Long, List, Map. Codes: "invalid", "too_large", "invalid_field".
 */
object Validate {
    private val ULID = Regex("^[0-9A-HJKMNP-TV-Z]{26}$")
    private val ISO_MS_Z = Regex("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}\\.\\d{3}Z$")
    private val DATE = Regex("^\\d{4}-\\d{2}-\\d{2}$")
    private val UTC_DATETIME = Regex("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d{1,3})?Z$")
    private val NAME = Regex(S.NAME_REGEX)
    private val NAME_KEY = Regex(S.KEY_LIKE_NAME_REGEX)
    private val BRANCH = Regex("^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
    private val RESERVED_BRANCHES = setOf("main", "master", "HEAD")
    private const val SEG = "[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
    private val BUNDLE_NAME = Regex("^$SEG(/$SEG){0,3}$")
    private val RESERVED_DEVICE = Regex("^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", RegexOption.IGNORE_CASE)

    /** Spec branch rule (REQ-SBP-002). Mirrors isValidSpecBranch / is_valid_spec_branch. */
    private fun isValidSpecBranch(v: Any?): Boolean = v is String && BRANCH.matches(v) &&
        listOf("..", "//", "/.", "@{").none { it in v } &&
        listOf(".", "/", ".lock").none { v.endsWith(it) } &&
        v !in RESERVED_BRANCHES && !v.startsWith("impl/")

    private fun isBundleName(v: String): Boolean = v.length <= S.PLAN_PATH_CHARS && BUNDLE_NAME.matches(v) &&
        v.split("/").all { !it.endsWith(".") && !RESERVED_DEVICE.matches(it.substringBefore('.')) }

    /** Mirrors isValidSpecPath / is_valid_spec_path. */
    private fun isValidSpecPath(v: Any?): Boolean = v is String && isBundleName(v) && !NAME_KEY.containsMatchIn(v)

    private val KINDS = mapOf(
        "id" to "ulid", "code" to "code", "name" to "name",
        "status" to "enum", "section" to "ref", "priority" to "enum", "size" to "enum", "profile" to "enum",
        "due" to "due", "remind" to "remind", "on_deck" to "bool",
        "done_when" to "text", "next_action" to "text", "last_worked" to "last_worked",
        "completed_on" to "date", "created" to "iso", "updated" to "iso", "notion_id" to "text",
        "project" to "ref", "inbox" to "bool", "private" to "bool", "deleted_at" to "iso_null",
        "delegate" to "delegate", "runner" to "ref", "agent" to "text", "model" to "text", "column" to "ref",
        "run_at" to "iso_null", "blocked_by" to "ulids", "checks" to "refs",
        "spec_branch" to "spec_branch", "spec_path" to "spec_path",
        "body" to "body", "body_rev" to "nonneg", "rev" to "pos",
    )

    init { check(KINDS.keys == S.FIELDS.toSet()) { "Validate.KINDS is out of step with Schema.kt" } }

    private fun isInt(v: Any?) = v is Int || v is Long
    private fun num(v: Any?) = (v as Number).toLong()
    private fun ok(r: Regex, v: Any?) = v is String && r.matches(v)
    private fun bytes(s: String) = s.toByteArray(Charsets.UTF_8).size

    private fun listOk(items: Any?, item: (Any?) -> Boolean) =
        items is List<*> && items.all(item) && items.toSet().size == items.size

    private fun canonical(items: List<*>): String =
        items.map { it as String }.toSortedSet().joinToString(",", "[", "]") { "\"$it\"" }

    /** Returns null, "invalid" or "too_large". asText: list fields arrive as canonical JSON text (set ops). */
    private fun check(field: String, kind: String, v: Any?, asText: Boolean): String? = when (kind) {
        "ulid" -> if (ok(ULID, v)) null else "invalid"
        "code" -> if (v == null || (isInt(v) && num(v) >= 1)) null else "invalid"
        "name" -> when {
            v !is String || v.isEmpty() -> "invalid"
            v.codePointCount(0, v.length) > S.NAME_CHARS -> "too_large"
            else -> null
        }
        "enum" -> if (v == null || (v is String && v in S.ENUMS.getValue(field))) null else "invalid"
        "ref" -> if (v == null || ok(NAME, v)) null else "invalid"
        "due" -> if (v == null || ok(DATE, v) || ok(UTC_DATETIME, v)) null else "invalid"
        "remind" -> if (v == null || ok(UTC_DATETIME, v)) null else "invalid"
        "last_worked" -> if (v == null || ok(ISO_MS_Z, v) || ok(DATE, v)) null else "invalid"
        "date" -> if (v == null || ok(DATE, v)) null else "invalid"
        "iso" -> if (ok(ISO_MS_Z, v)) null else "invalid"
        "iso_null" -> if (v == null || ok(ISO_MS_Z, v)) null else "invalid"
        "bool" -> if (v is Boolean) null else "invalid"
        "spec_branch" -> if (v == null || isValidSpecBranch(v)) null else "invalid"
        "spec_path" -> if (v == null || isValidSpecPath(v)) null else "invalid"
        "delegate" -> if (v == null || v == true) null else "invalid"
        "text" -> when {
            v == null -> null
            v !is String -> "invalid"
            bytes(v) > S.TEXT_BYTES -> "too_large"
            else -> null
        }
        "body" -> when {
            v !is String -> "invalid"
            bytes(v) > S.BODY_BYTES -> "too_large"
            else -> null
        }
        "nonneg" -> if (isInt(v) && num(v) >= 0) null else "invalid"
        "pos" -> if (isInt(v) && num(v) >= 1) null else "invalid"
        "ulids", "refs" -> {
            val item: (Any?) -> Boolean = if (kind == "ulids") { i -> ok(ULID, i) } else { i -> ok(NAME, i) }
            if (asText) {
                val items: List<Any?>? = if (v is String) parseArray(v) else null
                if (items == null || !listOk(items, item) || v != canonical(items)) "invalid" else null
            } else if (listOk(v, item)) null else "invalid"
        }
        else -> throw AssertionError(kind)
    }

    private fun parseArray(text: String): List<Any?>? = try {
        val a = JSONArray(text)
        (0 until a.length()).map { i -> a.get(i).let { x -> if (x == JSONObject.NULL) null else x } }
    } catch (e: JSONException) { null }

    fun validateTask(record: Any?): List<String> {
        if (record !is Map<*, *>) return listOf("invalid")
        val errors = sortedSetOf<String>()
        for (key in record.keys) if (key !in KINDS) errors += "invalid_field"
        for (key in S.REQUIRED_FIELDS) if (!record.containsKey(key)) errors += "invalid"
        for ((key, value) in record) {
            val kind = KINDS[key] ?: continue
            check(key as String, kind, value, asText = false)?.let { errors += it }
        }
        return errors.toList()
    }

    /** Validates the `new` (or `old`) value of a `set` op for [field]. */
    fun validateField(field: Any?, value: Any?): List<String> {
        if (field !is String || field !in S.SET_FIELDS) return listOf("invalid_field")
        return check(field, KINDS.getValue(field), value, asText = true)?.let { listOf(it) } ?: emptyList()
    }
}
