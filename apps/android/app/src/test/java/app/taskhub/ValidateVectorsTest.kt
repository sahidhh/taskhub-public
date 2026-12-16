package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Runs schema/vectors/validation.json (copied from the taskhub repo into test resources) against [Validate]. */
class ValidateVectorsTest {
    private fun plain(x: Any?): Any? = when (x) {
        JSONObject.NULL, null -> null
        is JSONObject -> x.keySet().associateWith { plain(x.get(it)) }
        is JSONArray -> (0 until x.length()).map { plain(x.get(it)) }
        else -> x
    }

    private val cases: JSONArray by lazy {
        val text = javaClass.getResourceAsStream("/validation.json")!!.use { String(it.readBytes(), Charsets.UTF_8) }
        JSONObject(text).getJSONArray("cases")
    }
    @Test
    fun everyVectorMatches() {
        var task = 0
        var field = 0
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val name = c.getString("name")
            val input = plain(c.get("input"))
            val got = if (c.getString("kind") == "task") { task++; Validate.validateTask(input) }
            else { field++; (input as Map<*, *>).let { Validate.validateField(it["field"], it["value"]) } }
            val want = c.getJSONArray("errors").let { a -> (0 until a.length()).map { a.getString(it) } }
            assertEquals(name, want, got)
            assertEquals(name, c.getBoolean("valid"), got.isEmpty())
        }
        assertEquals(188, task + field)
        assertTrue(task > 0 && field > 0)
    }

    @Test
    fun everyErrorCodeIsExercised() {
        val seen = HashSet<String>()
        for (i in 0 until cases.length()) {
            val a = cases.getJSONObject(i).getJSONArray("errors")
            for (j in 0 until a.length()) seen += a.getString(j)
        }
        assertEquals(setOf("invalid", "too_large", "invalid_field"), seen)
    }

    @Test
    fun nonMapRecordIsInvalid() {
        assertEquals(listOf("invalid"), Validate.validateTask("x"))
        assertEquals(listOf("invalid"), Validate.validateTask(null))
    }
}
