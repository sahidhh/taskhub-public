package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Runs schema/vectors/outbox.json (copied from the taskhub repo into test resources) against [OutboxLogic]. Same steps as cli/tests/test_outbox_logic.py. */
class OutboxLogicVectorsTest {
    private val doc: JSONObject by lazy {
        JSONObject(javaClass.getResourceAsStream("/outbox.json")!!.use { String(it.readBytes(), Charsets.UTF_8) })
    }

    private fun ops(a: JSONArray) = (0 until a.length()).map { a.getJSONObject(it) }
    private fun ids(l: List<JSONObject>) = l.map { it.getString("op_id") }

    private fun parked(a: JSONArray) = ops(a).map { OutboxLogic.Parked(it.getJSONObject("op"), it.getString("status"), it.getJSONObject("answer")) }

    private fun answers(o: JSONObject) = o.keys().asSequence().associateWith { o.getJSONObject(it) }
    @Test
    fun everyVectorMatches() {
        val cases = doc.getJSONArray("cases")
        assertEquals(1, doc.getInt("version"))
        assertEquals(OutboxLogic.MAX_OPS, doc.getInt("max_default"))
        assertTrue(cases.length() >= 15)
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val name = c.getString("name")
            val queue = ops(c.getJSONArray("queue"))
            val before = parked(c.getJSONArray("parked_before"))
            val sent = if (c.has("max")) OutboxLogic.nextBatch(queue, before, c.getInt("max")) else OutboxLogic.nextBatch(queue, before)
            val got = OutboxLogic.applyAnswers(queue, before, sent, answers(c.getJSONObject("answers")))
            val want = c.getJSONObject("expected")
            fun list(key: String) = want.getJSONArray(key).let { a -> (0 until a.length()).map { a.getString(it) } }
            assertEquals(name, list("sent"), ids(sent))
            assertEquals(name, list("queue_after"), ids(got.queue))
            assertEquals(name, list("dropped_dependents"), ids(got.dropped))
            val wantParked = want.getJSONArray("parked").let { a -> ops(a).map { it.getString("op_id") to it.getString("status") } }
            assertEquals(name, wantParked, got.parked.map { it.op.getString("op_id") to it.status })
        }
    }

    @Test
    fun inputsAreNotChanged() {
        val cases = doc.getJSONArray("cases")
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val queue = ops(c.getJSONArray("queue"))
            val before = parked(c.getJSONArray("parked_before"))
            val queueText = queue.map { it.toString() }
            val parkedCount = before.size
            val sent = OutboxLogic.nextBatch(queue, before)
            OutboxLogic.applyAnswers(queue, before, sent, answers(c.getJSONObject("answers")))
            assertEquals(c.getString("name"), queueText, queue.map { it.toString() })
            assertEquals(c.getString("name"), parkedCount, before.size)
        }
    }

    @Test
    fun unknownAnswerStatusIsRefused() {
        val op = JSONObject("""{"op_id":"op1","kind":"set","task":"T1","field":"section","old":"a","new":"b"}""")
        val a = mapOf("op1" to JSONObject("""{"op_id":"op1","status":"maybe","result":null}"""))
        try { OutboxLogic.applyAnswers(listOf(op), emptyList(), listOf(op), a); throw AssertionError("no error") } catch (e: IllegalArgumentException) { /* expected */ }
    }
}
