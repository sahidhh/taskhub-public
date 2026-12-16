package app.taskhub

import org.json.JSONObject
import org.json.JSONTokener
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

/** Pure task file logic. Checked against test/vectors.json. */
object TaskFile {
    private val ENUMS = mapOf(
        "status" to setOf("active", "done", "closed", "dropped"),
        "priority" to setOf("high", "med", "low"),
        "size" to setOf("15min", "1hr", "halfday"),
        "profile" to setOf("work", "personal"),
    )
    private val STRINGS = setOf("name", "due", "remind", "done_when", "next_action", "last_worked", "completed_on")
    private val SLUG = Regex("^[a-z][a-z0-9_-]*$") // sections are open-ended: the hub may add new ones
    private val KEY = Regex("^[a-z_]+$")
    private val STAMP = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(ZoneOffset.UTC)

    fun now(): String = STAMP.format(Instant.now())

    private fun scalar(v: String): Any? = JSONTokener(v).nextValue().also { require(it !is JSONObject && it !is org.json.JSONArray) { "scalar required" } }

    /** Index of the closing fence; throws when the file has no frontmatter. */
    private fun fence(lines: List<String>): Int {
        require(lines[0].trimEnd('\r') == "---") { "no frontmatter" }
        for (i in 1 until lines.size) if (lines[i].trimEnd('\r') == "---") return i
        throw IllegalArgumentException("unterminated frontmatter")
    }

    /** Frontmatter as JSON (one entry per `key: <json>` line, others skipped) plus body. */
    fun parse(text: String): Pair<JSONObject, String> {
        val lines = text.split("\n")
        val end = fence(lines)
        val fm = JSONObject()
        for (i in 1 until end) {
            val ln = lines[i].trimEnd('\r')
            val sep = ln.indexOf(": ")
            if (sep <= 0 || !KEY.matches(ln.substring(0, sep))) continue
            try { fm.put(ln.substring(0, sep), JSONTokener(ln.substring(sep + 2)).nextValue()) } catch (e: Exception) { /* skip bad line */ }
        }
        return fm to lines.drop(end + 1).joinToString("\n")
    }

    private fun check(key: String, v: Any?) {
        val isNull = v == null || v == JSONObject.NULL
        when {
            key == "section" -> require(isNull || (v is String && SLUG.matches(v))) { "$key: not allowed" }
            key in ENUMS -> require(isNull || v in ENUMS.getValue(key)) { "$key: not allowed" }
            key == "on_deck" -> require(v is Boolean) { "$key: bool required" }
            key in STRINGS -> require(v is String || (isNull && key != "name")) { "$key: string required" }
            else -> throw IllegalArgumentException("$key: not writable")
        }
    }

    private fun find(lines: List<String>, end: Int, key: String): Int {
        for (i in 1 until end) if (lines[i].startsWith("$key: ")) return i
        return -1
    }

    /** Replace or insert `key: value`, keeping a trailing \r. Returns the new fence index. */
    private fun put(lines: MutableList<String>, end: Int, key: String, value: String): Int {
        val i = find(lines, end, key)
        if (i < 0) {
            lines.add(end, "$key: $value" + if (lines[end].endsWith("\r")) "\r" else "")
            return end + 1
        }
        lines[i] = "$key: $value" + if (lines[i].endsWith("\r")) "\r" else ""
        return end
    }

    private fun stamp(at: String, key: String, now: String): String {
        val pair = "\"$key\":\"$now\""
        val m = Regex("\"$key\":\"[^\"]*\"").find(at)
        if (m != null) return at.substring(0, m.range.first) + pair + at.substring(m.range.last + 1)
        val body = at.trim().removePrefix("{").removeSuffix("}").trim()
        return "{" + (if (body.isEmpty()) "" else "$body,") + pair + "}"
    }

    /** New file text with exactly one field changed (key line, `at` line, `updated` line), or null when the value is unchanged. */
    fun setField(text: String, key: String, valueJson: String, now: String = now()): String? {
        require(KEY.matches(key) && '\n' !in valueJson && '\r' !in valueJson) { "bad key or value" }
        val v = scalar(valueJson)
        check(key, v)
        val lines = text.split("\n").toMutableList()
        var end = fence(lines)
        val i = find(lines, end, key)
        if (i >= 0) {
            val old = try { scalar(lines[i].trimEnd('\r').substring(key.length + 2)) } catch (e: Exception) { Unit }
            if (old == v || (old == JSONObject.NULL && v == JSONObject.NULL)) return null
        }
        end = put(lines, end, key, valueJson.trim())
        val j = find(lines, end, "at")
        val at = if (j >= 0) lines[j].trimEnd('\r').substring(4) else "{}"
        end = put(lines, end, "at", stamp(at, key, now))
        put(lines, end, "updated", "\"$now\"")
        return lines.joinToString("\n")
    }
}
