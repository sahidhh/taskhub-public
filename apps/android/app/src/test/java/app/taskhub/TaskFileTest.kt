package app.taskhub

import org.json.JSONArray
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.fail
import org.junit.Test
import java.io.File

/** Runs the shared vectors (test/vectors.json) that other implementations also run. */
class TaskFileTest {
    @Test
    fun vectors() {
        val v = JSONArray(File("../test/vectors.json").readText(Charsets.UTF_8))
        for (i in 0 until v.length()) {
            val c = v.getJSONObject(i)
            val name = c.getString("name")
            val run = { TaskFile.setField(c.getString("input"), c.getString("key"), c.getString("value"), c.getString("now")) }
            when {
                c.optBoolean("error") -> try { run(); fail("$name: expected error") } catch (e: IllegalArgumentException) { }
                c.optBoolean("noop") -> assertNull(name, run())
                else -> assertEquals(name, c.getString("expect"), run())
            }
        }
    }

    // spec_branch and spec_path are hub-only (offline: false). A local edit of another field keeps them byte for byte.
    private fun file(vararg extra: String) =
        (listOf("---", "name: \"x\"", "priority: \"low\"") + extra + listOf("---", "body")).joinToString("\n")

    @Test
    fun specKeysSurviveLocalEdits() {
        val now = "2026-11-27T00:00:00.000Z"
        val cases = listOf(
            listOf("spec_branch: \"feat/x\"", "spec_path: \"docs/spec.md\""), // set
            listOf("spec_branch: null", "spec_path: null"), // null
            emptyList(), // absent
        )
        for (extra in cases) {
            val out = TaskFile.setField(file(*extra.toTypedArray()), "priority", "\"high\"", now)!!
            val (fm, _) = TaskFile.parse(out)
            for (line in extra) assertEquals(line, true, out.split("\n").contains(line))
            for (k in listOf("spec_branch", "spec_path")) assertEquals(k, extra.any { it.startsWith("$k: ") }, fm.has(k))
            assertEquals("high", fm.getString("priority"))
        }
        val (fm, _) = TaskFile.parse(file("spec_branch: \"feat/x\"", "spec_path: null"))
        assertEquals("feat/x", fm.getString("spec_branch"))
        assertEquals(true, fm.isNull("spec_path"))
    }

    @Test
    fun specKeysAreNotWritableLocally() {
        for (k in listOf("spec_branch", "spec_path", "spec_other")) {
            try { TaskFile.setField(file(), k, "\"feat/x\"", "2026-11-27T00:00:00.000Z"); fail("$k: expected error") } catch (e: IllegalArgumentException) { }
        }
    }
}
