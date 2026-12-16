package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.math.BigInteger

/** In-memory hub for POST /v1/ops: records each request, answers per op, can fail in the ways a phone sees. */
private class FakeOps : HubSink {
    enum class Mode { OK, NETWORK, UNAUTHORIZED, HTTP_503, UPGRADE, NO_ANSWERS_FIELD }
    var mode = Mode.OK
    val requests = ArrayList<List<JSONObject>>()
    var statusFor: (JSONObject) -> String = { "ok" }
    var skip: (JSONObject) -> Boolean = { false }
    var hook: (() -> Unit)? = null

    fun ids(i: Int) = requests[i].map { it.getString("op_id") }

    override fun post(path: String, body: JSONObject): HubResult {
        assertEquals("/v1/ops", path)
        val a = body.getJSONArray("ops")
        requests += (0 until a.length()).map { a.getJSONObject(it) }
        hook?.let { h -> hook = null; h() }
        return when (mode) {
            Mode.NETWORK -> HubResult.Network("ConnectException")
            Mode.UNAUTHORIZED -> HubResult.Unauthorized
            Mode.HTTP_503 -> HubResult.HttpError(503, null)
            Mode.UPGRADE -> HubResult.UpgradeRequired
            Mode.NO_ANSWERS_FIELD -> HubResult.Ok(200, JSONObject().put("x", 1))
            Mode.OK -> {
                val out = JSONArray()
                for (op in requests.last()) if (!skip(op)) out.put(JSONObject().put("op_id", op.getString("op_id")).put("status", statusFor(op)).put("result", JSONObject.NULL))
                HubResult.Ok(200, JSONObject().put("answers", out))
            }
        }
    }
}

class OutboxTest {
    private val clock = FakeClock()
    private val file = MemFile()
    private val ids = SeqIds()
    private val hub = FakeOps()
    private var key: String? = "hub"
    private fun box(f: MemFile = file) = Outbox(f, clock, ids, hub, { key })
    private val ob = box()

    private fun task(id: String, section: String = "working") = JSONObject().put("id", id).put("dir", id).put("code", "#001").put("name", "t $id")
        .put("status", "active").put("section", section).put("priority", JSONObject.NULL).put("due", JSONObject.NULL)
    private val h1 = JSONArray(listOf(task("H1")))
    private fun ops(o: Outbox = ob) = o.queued()
    private fun opIds(o: Outbox = ob) = o.queued().map { it.getString("op_id") }
    private fun views(a: JSONArray) = (0 until a.length()).map { a.getJSONObject(it) }

    // ---- capture

    @Test
    fun createCarriesSectionAndPriorityWhenGiven() {
        assertTrue(ob.create("with fields", null, "idea", "high").getBoolean("ok"))
        val f = ops()[0].getJSONObject("fields")
        assertEquals("idea", f.getString("section"))
        assertEquals("high", f.getString("priority"))
    }

    @Test
    fun createLeavesOutBlankSectionAndPriority() {
        assertTrue(ob.create("no fields", null, "", " ").getBoolean("ok"))
        val f = ops()[0].getJSONObject("fields")
        assertFalse(f.has("section"))
        assertFalse(f.has("priority"))
    }

    @Test
    fun createRejectsBadPriorityAndQueuesNothing() {
        assertFalse(ob.create("bad", null, "todo", "urgent").getBoolean("ok"))
        assertEquals(0, ops().size)
    }

    @Test
    fun offlineCreateQueuesOneOpAndShowsPendingCodeCard() {
        hub.mode = FakeOps.Mode.NETWORK
        val r = ob.create("  look into cheaper VPS  ", "maybe hetzner arm")
        assertTrue(r.getBoolean("ok"))
        val q = ops()
        assertEquals(1, q.size)
        val op = q[0]
        assertEquals("create", op.getString("kind"))
        assertEquals("look into cheaper VPS", op.getJSONObject("fields").getString("name"))
        assertEquals("maybe hetzner arm", op.getJSONObject("fields").getString("body"))
        assertEquals("2023-11-14T22:13:20.000Z", op.getString("client_at"))
        assertEquals(1, op.getInt("schema"))
        // client ULIDs: op_id and task are two different, rising seeded ids
        assertEquals("01HTEST0000000000000000001", op.getString("op_id"))
        assertEquals("01HTEST0000000000000000002", op.getString("task"))
        // flush offline keeps it
        assertEquals(FlushStatus.OFFLINE, ob.flush().status)
        assertEquals(1, ops().size)
        // the card: Inbox (inbox true, no section), no code, pending
        val card = views(ob.overlay(JSONArray()))[0]
        assertEquals(op.getString("task"), card.getString("dir"))
        assertTrue(card.isNull("code"))
        assertTrue(card.getBoolean("pending"))
        assertTrue(card.getBoolean("inbox"))
        assertFalse(card.has("section"))
        assertEquals("look into cheaper VPS", card.getString("name"))
        assertEquals("maybe hetzner arm", card.getString("body"))
        // the create call answers with the same card
        assertEquals(op.getString("task"), r.getJSONObject("task").getString("dir"))
    }

    @Test
    fun createWithoutTextHasNoBody() {
        ob.create("just a name", "")
        assertFalse(ops()[0].getJSONObject("fields").has("body"))
        ob.create("other", null)
        assertFalse(ops()[1].getJSONObject("fields").has("body"))
    }

    @Test
    fun createRejectsBadInputAndQueuesNothing() {
        assertFalse(ob.create("   ", "x").getBoolean("ok"))
        val long = ob.create("n".repeat(257), null)
        assertFalse(long.getBoolean("ok"))
        assertTrue(long.getString("error") in setOf("invalid", "too_large"))
        val big = ob.create("ok name", "é".repeat(32_769)) // 65538 bytes
        assertEquals("too_large", big.getString("error"))
        assertEquals(0, ops().size)
        assertTrue(ob.create("ok name", "é".repeat(32_768)).getBoolean("ok")) // exactly 65536 bytes
        assertEquals(1, ops().size)
    }

    @Test
    fun pendingCardIsReplacedWhenTheHubTaskIsCached() {
        val id = ob.create("a", null).getJSONObject("task").getString("dir")
        assertEquals(1, ob.overlay(JSONArray()).length())
        val v = views(ob.overlay(JSONArray(listOf(task(id).put("code", "#179")))))
        assertEquals(1, v.size)
        assertEquals("#179", v[0].getString("code"))
        assertFalse(v[0].has("pending"))
    }

    // ---- flush

    @Test
    fun flushSendsInOrderMaxOpsPerRequest() {
        val n = 2 * OutboxLogic.MAX_OPS + 10
        val b = JSONArray((1..n).map { task("H$it") })
        for (i in 1..n) assertTrue(ob.save("H$i", "section", "todo", b, true).getBoolean("ok"))
        val all = opIds()
        val r = ob.flush()
        assertEquals(FlushStatus.OK, r.status)
        assertEquals(n, r.sent)
        assertEquals(listOf(OutboxLogic.MAX_OPS, OutboxLogic.MAX_OPS, 10), hub.requests.map { it.size })
        assertEquals(all, (0 until 3).flatMap { hub.ids(it) })
        assertEquals(0, ops().size)
        assertEquals(0, ob.status().getInt("queued"))
    }
    @Test
    fun a401KeepsTheOutboxAndAsksForRepair() {
        ob.create("a", "text")
        ob.save("H1", "section", "todo", h1, true)
        val before = file.text
        hub.mode = FakeOps.Mode.UNAUTHORIZED
        val r = ob.flush()
        assertEquals(FlushStatus.UNAUTHORIZED, r.status)
        assertEquals(before, file.text) // byte-equal file
        assertEquals(2, ops().size)
        assertEquals("unauthorized", ob.status().getString("error"))
        assertEquals("unauthorized", ob.error())
        assertEquals(2, box().queued().size) // a restart still has both ops
        // after re-pairing the same ops go out
        hub.mode = FakeOps.Mode.OK
        val r2 = ob.flush()
        assertEquals(FlushStatus.OK, r2.status)
        assertEquals(2, r2.sent)
        assertEquals(0, ops().size)
        assertTrue(ob.status().isNull("error"))
    }
    @Test
    fun a401AfterOneBatchKeepsTheRest() {
        val b = JSONArray((1..(OutboxLogic.MAX_OPS + 5)).map { task("H$it") })
        for (i in 1..(OutboxLogic.MAX_OPS + 5)) ob.save("H$i", "section", "todo", b, true)
        val all = opIds()
        val sink = object : HubSink {
            var n = 0
            override fun post(path: String, body: JSONObject): HubResult = if (n++ == 0) hub.post(path, body) else HubResult.Unauthorized
        }
        val o = Outbox(file, clock, SeqIds("01HOTHER"), sink) { key }
        assertEquals(FlushStatus.UNAUTHORIZED, o.flush().status)
        assertEquals(all.drop(OutboxLogic.MAX_OPS), opIds(o))
    }

    @Test
    fun networkErrorAnd5xxKeepEveryOpInOrder() {
        ob.save("H1", "section", "todo", h1, true)
        ob.save("H1", "priority", "high", h1, true)
        ob.save("H1", "due", "2026-12-01", h1, true)
        val all = opIds()
        for ((mode, reason) in listOf(FakeOps.Mode.NETWORK to "network", FakeOps.Mode.HTTP_503 to "http_503", FakeOps.Mode.NO_ANSWERS_FIELD to "bad_reply")) {
            hub.mode = mode
            val r = ob.flush()
            assertEquals(FlushStatus.OFFLINE, r.status)
            assertEquals(reason, r.reason)
            assertEquals("offline", ob.error())
            assertEquals(all, opIds())
        }
        hub.mode = FakeOps.Mode.UPGRADE
        assertEquals(FlushStatus.UPGRADE_REQUIRED, ob.flush().status)
        assertEquals("upgrade_required", ob.error())
        assertEquals(all, opIds())
    }

    @Test
    fun unknownAnswerStatusKeepsTheQueue() {
        ob.save("H1", "section", "todo", h1, true)
        hub.statusFor = { "maybe" }
        val r = ob.flush()
        assertEquals(FlushStatus.OFFLINE, r.status)
        assertEquals("bad_reply", r.reason)
        assertEquals(1, ops().size)
    }

    @Test
    fun partialAnswersLeaveUnansweredOpsQueuedAndStopWithoutLooping() {
        val b = JSONArray(listOf(task("H1"), task("H2")))
        ob.save("H1", "section", "todo", b, true)
        ob.save("H2", "section", "todo", b, true)
        val second = opIds()[1]
        hub.skip = { it.getString("op_id") == second }
        val r = ob.flush()
        assertEquals(1, r.sent)
        assertEquals(listOf(second), opIds())
        assertEquals(2, hub.requests.size) // second try gets no answer: stop
    }

    @Test
    fun conflictParksOnlyThatOpAndHoldsSameTaskAndField() {
        val b = JSONArray(listOf(task("H1"), task("H2")))
        ob.save("H1", "section", "todo", b, true)
        hub.statusFor = { if (it.optString("task") == "H1") "conflict" else "ok" }
        val r = ob.flush()
        assertEquals(1, r.parked)
        assertEquals(0, ops().size)
        // later: same task+field stays queued behind the park, another task goes out
        ob.save("H1", "section", "idea", b, true)
        ob.save("H2", "section", "idea", b, true)
        val h2op = opIds()[1]
        val r2 = ob.flush()
        assertEquals(listOf(h2op), hub.ids(hub.requests.size - 1))
        assertEquals(1, r2.sent)
        assertEquals(listOf("H1"), ops().map { it.getString("task") })
        // state survives a restart
        val again = box()
        assertEquals(1, again.status().getInt("parked"))
        assertEquals(1, again.queued().size)
        assertEquals("conflict", again.parkedEntries()[0].status)
        // the parked op is not shown as applied; the queued one is
        assertEquals("idea", views(again.overlay(JSONArray(listOf(task("H1")))))[0].getString("section"))
    }

    @Test
    fun rejectedCreateIsParkedNotDropped() {
        ob.create("bad", null)
        hub.statusFor = { "rejected:invalid" }
        val r = ob.flush()
        assertEquals(FlushStatus.OK, r.status)
        assertEquals(0, ops().size)
        assertEquals(1, ob.status().getInt("parked"))
        assertEquals("rejected:invalid", ob.parkedEntries()[0].status)
    }

    @Test
    fun flushWithoutPairingSendsNothing() {
        ob.save("H1", "section", "todo", h1, true)
        key = null
        assertEquals(FlushStatus.NOT_PAIRED, ob.flush().status)
        assertEquals(0, hub.requests.size)
        assertEquals(1, ops().size)
    }

    @Test
    fun aSecondFlushDuringAFlushIsBusy() {
        ob.save("H1", "section", "todo", h1, true)
        var inner: FlushResult? = null
        hub.hook = { inner = ob.flush() }
        ob.flush()
        assertEquals(FlushStatus.BUSY, inner!!.status)
        assertEquals(1, hub.requests.size)
    }

    // ---- edits

    @Test
    fun offlineEditsAreLimitedToSectionPriorityDue() {
        for ((k, v) in listOf("section" to "todo", "priority" to "high", "due" to "2026-12-01")) {
            assertTrue(k, ob.save("H1", k, v, h1, false).getBoolean("ok"))
        }
        assertEquals(3, ops().size)
        val op = ops()[0]
        assertEquals("set", op.getString("kind"))
        assertEquals("working", op.getString("old"))
        assertEquals("todo", op.getString("new"))
        for ((k, v) in listOf("size" to "15min", "profile" to "work", "status" to "done")) {
            assertEquals(k, "needs_network", ob.save("H1", k, v, h1, false).getString("error"))
        }
        assertEquals(3, ops().size)
        assertTrue(ob.save("H1", "size", "15min", h1, true).getBoolean("ok")) // online: any set field
        assertEquals(4, ops().size)
        assertEquals("invalid_field", ob.save("H1", "nope", "x", h1, true).getString("error"))
        assertEquals("invalid", ob.save("H1", "priority", "urgent", h1, true).getString("error"))
        assertEquals("not_found", ob.save("ZZ", "section", "todo", h1, true).getString("error"))
        assertEquals(4, ops().size)
    }

    @Test
    fun queuedEditsShowOverCachedTasksAndChainOldValues() {
        val r = ob.save("H1", "section", "todo", h1, false)
        assertEquals("todo", r.getJSONObject("task").getString("section"))
        ob.save("H1", "section", "idea", h1, false)
        val q = ops()
        assertEquals("working", q[0].getString("old"))
        assertEquals("todo", q[1].getString("old")) // old = what the user saw, so the in-order CAS holds on the hub
        assertEquals("idea", views(ob.overlay(h1))[0].getString("section"))
        assertEquals("working", h1.getJSONObject(0).getString("section")) // the input is not changed
        ob.save("H1", "section", "idea", h1, false) // same value again: no new op
        assertEquals(2, ops().size)
    }

    @Test
    fun editOfAPendingCardFoldsIntoItsCreate() {
        val id = ob.create("idea", null).getJSONObject("task").getString("dir")
        val r = ob.save(id, "section", "idea", JSONArray(), false)
        assertTrue(r.getBoolean("ok"))
        assertEquals("idea", r.getJSONObject("task").getString("section"))
        ob.save(id, "priority", "high", JSONArray(), false)
        assertEquals(1, ops().size) // no set op, no compare-and-set
        val f = ops()[0].getJSONObject("fields")
        assertEquals("idea", f.getString("section"))
        assertEquals("high", f.getString("priority"))
        ob.save(id, "priority", JSONObject.NULL, JSONArray(), false) // clearing removes the key
        assertFalse(ops()[0].getJSONObject("fields").has("priority"))
        assertEquals("idea", views(ob.overlay(JSONArray()))[0].getString("section"))
        assertEquals(1, box().queued().size)
        assertEquals("idea", box().queued()[0].getJSONObject("fields").getString("section")) // folded value is persisted
    }

    @Test
    fun editDuringTheSendOfItsCreateBecomesASetOp() {
        val id = ob.create("idea", null).getJSONObject("task").getString("dir")
        var saved: JSONObject? = null
        hub.hook = { saved = ob.save(id, "priority", "high", JSONArray(), false) }
        val r = ob.flush()
        assertTrue(saved!!.getBoolean("ok"))
        assertEquals(2, hub.requests.size)
        assertEquals("create", hub.requests[0][0].getString("kind"))
        val set = hub.requests[1][0]
        assertEquals("set", set.getString("kind"))
        assertEquals(id, set.getString("task"))
        assertTrue(set.isNull("old"))
        assertEquals("high", set.getString("new"))
        assertEquals(2, r.sent)
        assertEquals(0, ops().size)
    }

    // ---- old ops

    private val day = 86_400_000L

    /** Op 0: priority on H1, 61 days old. Op 1: due on H1 (same task, new). Op 2: section on H2 (new). */
    private fun oldFixture(): List<String> {
        val b = JSONArray(listOf(task("H1"), task("H2")))
        ob.save("H1", "priority", "high", b, false)
        clock.now += 61 * day
        ob.save("H1", "due", "2026-12-01", b, false)
        ob.save("H2", "section", "todo", b, false)
        return opIds()
    }

    @Test
    fun opsOlderThan60DaysWaitForTheUserAndHoldLaterOpsOnTheSameTask() {
        val q = oldFixture()
        val info = ob.oldInfo()!!
        assertEquals(1, info.getInt("count"))
        assertEquals("14 Nov", info.getString("since"))
        val r = ob.flush()
        assertEquals(1, r.heldOld)
        assertEquals(listOf(q[2]), hub.ids(0)) // only the op on H2 went out
        assertEquals(listOf(q[0], q[1]), opIds())
        assertEquals(1, ob.status().getJSONObject("old").getInt("count"))
    }

    @Test
    fun opsExactly60DaysOldAreNotOld() {
        ob.save("H1", "priority", "high", h1, false)
        clock.now += 60 * day
        assertNull(ob.oldInfo())
        clock.now += 1
        assertEquals(1, ob.oldInfo()!!.getInt("count"))
    }

    @Test
    fun sendApprovesTheOldOps() {
        val q = oldFixture()
        val r = ob.resolveOld("send")!!
        assertEquals(3, r.sent)
        assertEquals(q, hub.ids(0))
        assertEquals(0, ops().size)
        assertNull(ob.oldInfo())
    }

    @Test
    fun discardDropsOnlyTheOldOpsThenSendsTheRest() {
        val q = oldFixture()
        val r = ob.resolveOld("discard")!!
        assertEquals(2, r.sent)
        assertEquals(listOf(q[1], q[2]), hub.ids(0))
        assertEquals(0, ops().size)
        assertNull(ob.resolveOld("later"))
    }

    @Test
    fun discardOfAnOldCreateAlsoDropsLaterOpsOnThatTask() {
        val oldAt = Outbox.iso(clock.now - 61 * day)
        val newAt = Outbox.iso(clock.now)
        val create = JSONObject().put("op_id", "c1").put("kind", "create").put("task", "P1").put("fields", JSONObject().put("name", "x")).put("client_at", oldAt).put("schema", 1)
        val set = JSONObject().put("op_id", "s1").put("kind", "set").put("task", "P1").put("field", "section").put("old", JSONObject.NULL).put("new", "todo").put("client_at", newAt).put("schema", 1)
        val other = JSONObject().put("op_id", "s2").put("kind", "set").put("task", "H1").put("field", "section").put("old", "working").put("new", "todo").put("client_at", newAt).put("schema", 1)
        val f = MemFile(JSONObject().put("v", 1).put("queue", JSONArray(listOf(create, set, other))).put("parked", JSONArray()).put("dropped", JSONArray()).toString())
        val o = box(f)
        assertEquals(1, o.oldInfo()!!.getInt("count"))
        o.resolveOld("discard")
        assertEquals(listOf("s2"), hub.ids(0))
        assertEquals(0, o.queued().size)
    }

    // ---- file and ids

    @Test
    fun brokenOrForeignFileStartsEmptyAndTheNextChangeRewritesIt() {
        for (text in listOf("not json", """{"v":2,"queue":[],"parked":[],"dropped":[]}""", """{"v":1}""")) {
            assertEquals(text, 0, box(MemFile(text)).queued().size)
        }
        val f = MemFile("not json")
        box(f).create("a", null)
        assertEquals(1, JSONObject(f.text!!).getJSONArray("queue").length())
    }

    @Test
    fun everyChangeIsWrittenToItsOwnFile() {
        assertEquals(0, file.writes)
        ob.create("a", null)
        assertEquals(1, file.writes)
        ob.save("H1", "section", "todo", h1, false)
        assertEquals(2, file.writes)
        assertEquals(2, box().queued().size)
    }

    @Test
    fun ulidMatchesTheCliMaker() {
        assertEquals("01HF7YAT0028T5CY4TQKFF04HM", UlidSource.encode(1_700_000_000_000L, BigInteger("123456789abcdef01234", 16)))
        assertEquals("00000000000000000000000000", UlidSource.encode(0, BigInteger.ZERO))
        assertEquals("01HF7YAT00ZZZZZZZZZZZZZZZZ", UlidSource.encode(1_700_000_000_000L, BigInteger.ONE.shiftLeft(80).subtract(BigInteger.ONE)))
        assertEquals("01HF7YAT0028T5CY4TQKFF04HM", UlidSource(clock) { BigInteger("123456789abcdef01234", 16) }.newId())
        assertTrue(Regex("^[0-9A-HJKMNP-TV-Z]{26}$").matches(UlidSource(clock).newId()))
    }
}
