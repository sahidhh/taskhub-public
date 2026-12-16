package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Hub fake for the sheet tests: POST /v1/ops answers per op, POST /v1/tasks/:id/restore answers [restore]. */
private class Hub : HubSink {
    val sent = ArrayList<JSONObject>()
    val paths = ArrayList<String>()
    var restore: HubResult = HubResult.Ok(200, JSONObject())
    var answer: (JSONObject) -> Pair<String, JSONObject?> = { "ok" to null }

    override fun post(path: String, body: JSONObject): HubResult {
        paths += path
        if (path != "/v1/ops") return restore
        val a = body.getJSONArray("ops")
        val out = JSONArray()
        for (i in 0 until a.length()) {
            val op = a.getJSONObject(i)
            sent += op
            val (status, result) = answer(op)
            out.put(JSONObject().put("op_id", op.getString("op_id")).put("status", status).put("result", result ?: JSONObject.NULL))
        }
        return HubResult.Ok(200, JSONObject().put("answers", out))
    }
}

class ReviewTest {
    private val clock = FakeClock()
    private val hub = Hub()
    private val file = MemFile()
    private val ids = SeqIds()
    private val ob = Outbox(file, clock, ids, hub, { "hub" })

    private fun task(id: String, section: String = "working") = JSONObject().put("id", id).put("dir", id).put("code", "#176").put("name", "t $id")
        .put("status", "active").put("section", section).put("priority", JSONObject.NULL).put("due", JSONObject.NULL)
    private val base = JSONArray(listOf(task("H1")))
    private fun conflict(current: Any?) = "conflict" to JSONObject().put("current", current ?: JSONObject.NULL).put("rev", 4)
    private fun items(o: Outbox = ob) = o.review(base).let { a -> (0 until a.length()).map { a.getJSONObject(it) } }
    private fun labels(i: JSONObject) = (0 until i.getJSONArray("buttons").length()).map { i.getJSONArray("buttons").getJSONObject(it).getString("label") }

    /** Queue one section edit and let the hub answer it with a conflict (Hub = todo). */
    private fun parkOneConflict(): JSONObject {
        ob.save("H1", "section", "pending", base, true)
        hub.answer = { conflict("todo") }
        ob.flush()
        assertEquals(1, ob.parkedEntries().size)
        return items().single()
    }

    private fun entry(op: JSONObject, status: String, result: JSONObject? = null) =
        JSONObject().put("op", op).put("status", status).put("answer", JSONObject().put("op_id", op.getString("op_id")).put("status", status).put("result", result ?: JSONObject.NULL))

    private fun setOp(id: String, task: String, field: String = "section", old: Any? = "working", new: Any? = "pending") =
        JSONObject().put("op_id", id).put("kind", "set").put("task", task).put("field", field).put("old", old ?: JSONObject.NULL).put("new", new ?: JSONObject.NULL)
            .put("client_at", "2023-11-14T09:02:00.000Z").put("schema", 1)

    private fun createOp(id: String, task: String) =
        JSONObject().put("op_id", id).put("kind", "create").put("task", task).put("fields", JSONObject().put("name", "new thing"))
            .put("client_at", "2023-11-14T09:00:00.000Z").put("schema", 1)

    private fun boxWith(parked: List<JSONObject>, dropped: List<JSONObject> = emptyList(), queue: List<JSONObject> = emptyList(), sink: Hub = hub): Outbox {
        val f = MemFile(JSONObject().put("v", 1).put("queue", JSONArray(queue)).put("parked", JSONArray(parked)).put("dropped", JSONArray(dropped)).toString())
        return Outbox(f, clock, SeqIds("01HRESOLVE"), sink, { "hub" })
    }

    // ---- the three buttons

    @Test
    fun keepMineSendsANewOpWithOldEqualToTheHubValue() {
        val it = parkOneConflict()
        val firstOp = hub.sent.single()
        assertEquals("working", firstOp.getString("old"))
        hub.sent.clear()
        hub.answer = { "ok" to JSONObject().put("current", "pending").put("rev", 5) }

        assertTrue(ob.resolve(it.getString("id"), Review.KEEP_MINE).getBoolean("ok"))
        assertEquals(0, ob.parkedEntries().size)
        val q = ob.queued().single()
        assertEquals("set", q.getString("kind"))
        assertEquals("section", q.getString("field"))
        assertEquals("todo", q.getString("old"))      // the Hub value from the answer
        assertEquals("pending", q.getString("new"))   // mine
        assertNotEquals(firstOp.getString("op_id"), q.getString("op_id"))

        assertEquals(FlushStatus.OK, ob.flush().status)
        val s = hub.sent.single()
        assertEquals("todo", s.getString("old"))
        assertEquals("pending", s.getString("new"))
        assertEquals(0, ob.queued().size)
    }

    @Test
    fun keepMineGoesBeforeLaterOpsOnTheSameField() {
        ob.save("H1", "section", "pending", base, true)
        hub.answer = { conflict("todo") }
        ob.flush()
        ob.save("H1", "section", "idea", base, true) // later op on the same field: stays queued behind the conflict
        assertEquals(listOf("idea"), ob.queued().map { it.getString("new") })
        ob.resolve(items().single().getString("id"), Review.KEEP_MINE)
        assertEquals(listOf("pending", "idea"), ob.queued().map { it.getString("new") })
        assertEquals("todo", ob.queued()[0].getString("old"))
    }

    @Test
    fun keepHubDropsTheOpAndSendsNothing() {
        val it = parkOneConflict()
        hub.sent.clear()
        assertTrue(ob.resolve(it.getString("id"), Review.KEEP_HUB).getBoolean("ok"))
        assertEquals(0, ob.parkedEntries().size)
        assertEquals(0, ob.queued().size)
        assertEquals(FlushStatus.OK, ob.flush().status)
        assertEquals(0, hub.sent.size)
        // the card shows the Hub value again and has no chip
        val card = ob.overlay(base).getJSONObject(0)
        assertEquals("working", card.getString("section"))
        assertFalse(card.has("conflict"))
        assertEquals(0, ob.status().getInt("parked"))
        // and it stays dropped after a restart
        assertEquals(0, Outbox(file, clock, ids, hub, { "hub" }).parkedEntries().size)
    }

    @Test
    fun retryResendsTheSameOpUnchanged() {
        val it = parkOneConflict()
        val first = hub.sent.single()
        hub.sent.clear()
        hub.answer = { "ok" to JSONObject().put("current", "pending").put("rev", 5) } // the Hub value was itself undone
        assertTrue(ob.resolve(it.getString("id"), Review.RETRY).getBoolean("ok"))
        assertEquals(0, ob.parkedEntries().size)
        ob.flush()
        val again = hub.sent.single()
        for (k in listOf("kind", "task", "field", "old", "new", "client_at", "schema")) assertEquals(k, first.get(k), again.get(k))
        assertNotEquals(first.getString("op_id"), again.getString("op_id")) // the hub replays an answer by op_id
        assertEquals(0, ob.queued().size)
    }

    @Test
    fun theActionsOfOneEntryAreTheOnesSpecOffers() {
        val inv = boxWith(listOf(entry(setOp("OP1", "H1"), "rejected:invalid")))
        val id = inv.review(base).getJSONObject(0).getString("id")
        for (a in listOf(Review.KEEP_HUB, Review.KEEP_MINE, Review.RETRY, Review.RESTORE)) assertEquals("not_offered", inv.resolve(id, a).getString("error"))
        assertEquals(1, inv.parkedEntries().size)
        assertEquals("not_found", inv.resolve("nope", Review.DISCARD).getString("error"))
        val c = boxWith(listOf(entry(setOp("OP2", "H1"), "conflict", JSONObject().put("current", "todo"))))
        for (a in listOf(Review.RESTORE, Review.DISCARD)) assertEquals("not_offered", c.resolve("OP2", a).getString("error"))
    }

    @Test
    fun keepMineNeedsTheHubValue() {
        val c = boxWith(listOf(entry(setOp("OP2", "H1"), "conflict", null)))
        assertEquals("no_hub_value", c.resolve("OP2", Review.KEEP_MINE).getString("error"))
        assertEquals(1, c.parkedEntries().size)
    }

    // ---- sheet entries and chips

    @Test
    fun conflictEntryShowsYoursAndHubWithTheSpecButtons() {
        val it = parkOneConflict()
        assertEquals("conflict", it.getString("kind"))
        assertEquals("conflict", it.getString("chip"))
        assertEquals("Conflict: section", it.getString("title"))
        assertEquals("pending", it.getString("yours"))
        assertEquals("todo", it.getString("hub"))
        assertEquals("edited 22:13", it.getString("yours_note"))
        assertEquals("#176", it.getString("code"))
        assertEquals(listOf("Keep Hub", "Keep mine", "Retry"), labels(it))
        val b = it.getJSONArray("buttons")
        assertTrue(b.getJSONObject(0).getBoolean("primary"))   // Keep Hub is primary
        assertFalse(b.getJSONObject(1).getBoolean("primary"))
        assertFalse(b.getJSONObject(2).getBoolean("primary"))
        assertEquals(listOf("keep_hub", "keep_mine", "retry"), (0 until 3).map { b.getJSONObject(it).getString("act") })
        // the card carries the chip, and still shows the Hub value
        val card = ob.overlay(base).getJSONObject(0)
        assertTrue(card.getBoolean("conflict"))
        assertFalse(card.has("sync_failed"))
        assertEquals("working", card.getString("section"))
    }

    @Test
    fun anEmptyHubValueShowsAsNone() {
        val c = boxWith(listOf(entry(setOp("OP2", "H1", "priority", null, "high"), "conflict", JSONObject().put("current", JSONObject.NULL))))
        assertEquals("none", c.review(base).getJSONObject(0).getString("hub"))
        assertEquals("high", c.review(base).getJSONObject(0).getString("yours"))
    }

    @Test
    fun theWordsAreTheSpecWords() {
        val t = Terms.json()
        assertEquals("conflict", t.getString("conflict"))
        assertEquals("sync failed", t.getString("syncFailed"))
        assertEquals("Yours", t.getString("yours"))
        assertEquals("Hub", t.getString("hub"))
        assertEquals("Keep Hub", t.getString("keepHub"))
        assertEquals("Keep mine", t.getString("keepMine"))
        assertEquals("Retry", t.getString("retry"))
        assertEquals("Restore task", t.getString("restore"))
        assertEquals("Discard", t.getString("discard"))
        assertEquals("Discard all", t.getString("discardAll"))
        assertEquals("Retry after an app update", t.getString("retryAfterUpdate"))
        assertEquals("sync failed, retrying", t.getString("syncFailedRetrying"))
        assertEquals("Retry now", t.getString("retryNow"))
        assertEquals("Update the app", t.getString("updateApp"))
        // "theirs" never appears; "sync failed" is not used for a conflict
        assertFalse(t.toString().contains("theirs", ignoreCase = true))
        val c = boxWith(listOf(entry(setOp("OP2", "H1"), "conflict", JSONObject().put("current", "todo")))).review(base).getJSONObject(0)
        assertNotEquals("sync failed", c.getString("chip"))
    }

    @Test
    fun deletedTaskOffersRestoreAndDiscard() {
        val o = boxWith(listOf(entry(setOp("OP3", "H1"), "rejected:deleted")))
        val it = o.review(base).getJSONObject(0)
        assertEquals("deleted", it.getString("kind"))
        assertEquals("sync failed", it.getString("chip"))
        assertEquals(listOf("Restore task", "Discard"), labels(it))
        assertTrue(o.overlay(base).getJSONObject(0).getBoolean("sync_failed"))
        assertFalse(o.overlay(base).getJSONObject(0).has("conflict"))
    }

    @Test
    fun invalidValueOffersOnlyDiscard() {
        val o = boxWith(listOf(entry(setOp("OP4", "H1", new = "nowhere"), "rejected:invalid")))
        val it = o.review(base).getJSONObject(0)
        assertEquals("rejected", it.getString("kind"))
        assertEquals(listOf("Discard"), labels(it))
        assertTrue(o.resolve("OP4", Review.DISCARD).getBoolean("ok"))
        assertEquals(0, o.parkedEntries().size)
        assertEquals(0, o.review(base).length())
    }

    // ---- deleted: Restore task, then Retry

    @Test
    fun restoreCallsTheHubThenRetriesTheOp() {
        val op = setOp("OP3", "H1")
        val o = boxWith(listOf(entry(op, "rejected:deleted")))
        assertTrue(o.resolve("OP3", Review.RESTORE).getBoolean("ok"))
        assertEquals(listOf("/v1/tasks/H1/restore"), hub.paths)
        assertEquals(0, o.parkedEntries().size)
        val q = o.queued().single()
        assertEquals("H1", q.getString("task"))
        assertEquals("working", q.getString("old"))
        assertEquals("pending", q.getString("new"))
        assertNotEquals("OP3", q.getString("op_id"))
        o.flush()
        assertEquals("pending", hub.sent.single().getString("new"))
    }

    @Test
    fun aFailedRestoreKeepsTheEntry() {
        val o = boxWith(listOf(entry(setOp("OP3", "H1"), "rejected:deleted")))
        hub.restore = HubResult.Network("ConnectException")
        assertEquals("offline", o.resolve("OP3", Review.RESTORE).getString("error"))
        hub.restore = HubResult.HttpError(404, null)
        assertEquals("restore_failed", o.resolve("OP3", Review.RESTORE).getString("error"))
        hub.restore = HubResult.Unauthorized
        assertEquals("unauthorized", o.resolve("OP3", Review.RESTORE).getString("error"))
        assertEquals(1, o.parkedEntries().size)
        assertEquals(0, o.queued().size)
    }

    @Test
    fun discardOfADeletedTaskOpDropsIt() {
        val o = boxWith(listOf(entry(setOp("OP3", "H1"), "rejected:deleted")))
        assertTrue(o.resolve("OP3", Review.DISCARD).getBoolean("ok"))
        assertEquals(0, o.parkedEntries().size)
        assertEquals(0, hub.paths.size)
    }

    // ---- failed create: dependents under it, Discard all

    private fun failedCreate(): Outbox = boxWith(
        listOf(entry(createOp("C1", "T1"), "rejected:invalid")),
        dropped = listOf(setOp("D1", "T1", "priority", null, "high"), setOp("D2", "T1", "due", null, "2026-12-01")),
    )

    @Test
    fun failedCreateShowsItsDependentsAndDiscardAll() {
        val o = failedCreate()
        val a = o.review(JSONArray())
        assertEquals(1, a.length())
        val it = a.getJSONObject(0)
        assertEquals("create_failed", it.getString("kind"))
        assertEquals("sync failed", it.getString("chip"))
        assertEquals("new thing", it.getString("name"))
        assertEquals(listOf("Retry", "Discard all"), labels(it))
        assertEquals("Retry after an app update", it.getString("note"))
        val deps = it.getJSONArray("dependents")
        assertEquals(listOf("priority", "due"), (0 until deps.length()).map { deps.getJSONObject(it).getString("field") })
        // the failed create is a card with the chip
        val card = o.overlay(JSONArray()).getJSONObject(0)
        assertTrue(card.getBoolean("sync_failed"))
        assertEquals("T1", card.getString("dir"))

        assertTrue(o.resolve("C1", Review.DISCARD).getBoolean("ok"))
        assertEquals(0, o.parkedEntries().size)
        assertEquals(0, o.droppedOps().size)
        assertEquals(0, o.review(JSONArray()).length())
        assertEquals(0, o.overlay(JSONArray()).length())
    }

    @Test
    fun retryOfAFailedCreateSendsItAgainWithItsDependentsInOrder() {
        val o = failedCreate()
        assertTrue(o.resolve("C1", Review.RETRY).getBoolean("ok"))
        assertEquals(0, o.droppedOps().size)
        assertEquals(listOf("create", "set", "set"), o.queued().map { it.getString("kind") })
        assertTrue(o.queued().none { it.getString("op_id") in setOf("C1", "D1", "D2") })
        o.flush()
        assertEquals(listOf("create", "set", "set"), hub.sent.map { it.getString("kind") })
        assertEquals("new thing", hub.sent[0].getJSONObject("fields").getString("name"))
        assertEquals("T1", hub.sent[0].getString("task"))
        assertEquals(0, o.queued().size)
    }

    @Test
    fun dependentsWithoutAParkedCreateCanBeDiscarded() {
        val o = boxWith(emptyList(), dropped = listOf(setOp("D1", "T9"), setOp("D2", "T9", "due", null, "2026-12-01")))
        val a = o.review(JSONArray())
        assertEquals(1, a.length())
        assertEquals("dependent", a.getJSONObject(0).getString("kind"))
        assertEquals(listOf("Discard all"), labels(a.getJSONObject(0)))
        assertEquals("not_offered", o.resolve("D1", Review.RETRY).getString("error"))
        assertTrue(o.resolve("D1", Review.DISCARD).getBoolean("ok"))
        assertEquals(0, o.droppedOps().size)
    }

    // ---- file: resolved state survives a restart

    @Test
    fun resolvedStateIsWrittenToTheFile() {
        val it = parkOneConflict()
        ob.resolve(it.getString("id"), Review.KEEP_MINE)
        val again = Outbox(file, clock, ids, hub, { "hub" })
        assertEquals(0, again.parkedEntries().size)
        assertEquals("todo", again.queued().single().getString("old"))
    }
}
