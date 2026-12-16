package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class RunsTest {
    private val taskId = "01HTEST0000000000000000001"
    private val runId = "01HTEST0000000000000000002"
    private val opId = "01HTEST0000000000000000003"

    private data class PostCall(val path: String, val body: JSONObject)

    private fun ok(json: String) = HubResult.Ok(200, JSONObject(json))

    private fun err(status: Int, code: String?, json: String?): HubResult.HttpError =
        HubResult.HttpError(status, code).apply {
            body = json?.let { try { JSONObject(it) } catch (_: Exception) { null } }
        }

    @Test
    fun newOpIdMatchesUlidRegex() {
        val runs = Runs({ HubResult.Unauthorized }, { _, _ -> HubResult.Unauthorized }, SeqIds(), { true })
        val id = runs.newOpId()
        assertTrue(Regex("^[0-9A-HJKMNP-TV-Z]{26}$").matches(id))
    }

    @Test
    fun startRunSendsMinimalBodyAndOptionalFieldsOnlyWhenSet() {
        val posts = ArrayList<PostCall>()
        val runs = Runs(
            source = { HubResult.Unauthorized },
            sink = { path, body ->
                posts += PostCall(path, body)
                ok("""{"run":{"id":"$runId","task_id":"$taskId","op_id":"${body.getString("op_id")}","state":"queued"}}""")
            },
            ids = SeqIds(),
            paired = { true },
        )

        val r1 = runs.startRun(taskId, opId, "", "")
        assertTrue(r1.getBoolean("ok"))
        assertEquals(runId, r1.getJSONObject("run").getString("id"))
        assertEquals("/v1/tasks/$taskId/runs", posts[0].path)
        assertEquals(opId, posts[0].body.getString("op_id"))
        assertFalse(posts[0].body.has("run_at"))
        assertFalse(posts[0].body.has("runner"))
        assertFalse(posts[0].body.has("agent"))
        assertFalse(posts[0].body.has("model"))

        val r2 = runs.startRun(taskId, opId, "2026-11-23T02:00:00.000Z", "default")
        assertTrue(r2.getBoolean("ok"))
        assertEquals("2026-11-23T02:00:00.000Z", posts[1].body.getString("run_at"))
        assertEquals("default", posts[1].body.getString("runner"))
        assertFalse(posts[1].body.has("agent"))
        assertFalse(posts[1].body.has("model"))
    }

    @Test
    fun startRunReplaySameOpIdReturnsSameRunId() {
        var sends = 0
        val runs = Runs(
            source = { HubResult.Unauthorized },
            sink = { _, body ->
                sends++
                ok("""{"run":{"id":"$runId","op_id":"${body.getString("op_id")}","state":"queued"}}""")
            },
            ids = SeqIds(),
            paired = { true },
        )
        val a = runs.startRun(taskId, opId, "", "")
        val b = runs.startRun(taskId, opId, "", "")
        assertEquals(2, sends)
        assertEquals(a.getJSONObject("run").getString("id"), b.getJSONObject("run").getString("id"))
    }

    @Test
    fun startRunValidationRejectsBadInputsWithoutSending() {
        var sends = 0
        val runs = Runs(
            source = { HubResult.Unauthorized },
            sink = { _, _ -> sends++; HubResult.Unauthorized },
            ids = SeqIds(),
            paired = { true },
        )
        val cases = listOf(
            arrayOf("bad-id", opId, "", ""),
            arrayOf(taskId, "bad-op", "", ""),
            arrayOf(taskId, opId, "tomorrow 2am", ""),
            arrayOf(taskId, opId, "2026-11-23T02:00:00", ""),
            arrayOf(taskId, opId, "", "-bad-runner"),
        )
        for (c in cases) {
            val res = runs.startRun(c[0], c[1], c[2], c[3])
            assertFalse(res.getBoolean("ok"))
            assertEquals("invalid", res.getString("error"))
        }
        assertEquals(0, sends)
    }

    @Test
    fun startRunMapsErrorsAndPreservesBodyFields() {
        var reply: HubResult = err(422, "not_ready", """{"error":"not_ready","message":"Ready check failed","reasons":["no_done_when","no_plan"],"queued_reason":"cap"}""")
        val runs = Runs({ HubResult.Unauthorized }, { _, _ -> reply }, SeqIds(), { true })

        val r422 = runs.startRun(taskId, opId, "", "")
        assertFalse(r422.getBoolean("ok"))
        assertEquals("not_ready", r422.getString("error"))
        assertEquals(422, r422.getInt("status"))
        assertEquals("Ready check failed", r422.getString("message"))
        assertEquals(listOf("no_done_when", "no_plan"), (0 until r422.getJSONArray("reasons").length()).map { r422.getJSONArray("reasons").getString(it) })
        assertEquals("cap", r422.getString("queued_reason"))

        reply = err(409, "conflict", """{"error":"conflict","message":"Active run exists","current":{"state":"running"}}""")
        val r409 = runs.startRun(taskId, opId, "", "")
        assertEquals("conflict", r409.getString("error"))
        assertEquals("running", r409.getJSONObject("current").getString("state"))

        reply = HubResult.Unauthorized
        assertEquals("unauthorized", runs.startRun(taskId, opId, "", "").getString("error"))

        reply = HubResult.UpgradeRequired
        assertEquals("upgrade_required", runs.startRun(taskId, opId, "", "").getString("error"))

        reply = HubResult.Network("ConnectException")
        assertEquals("offline", runs.startRun(taskId, opId, "", "").getString("error"))

        reply = err(502, null, "bad gateway")
        assertEquals("http_502", runs.startRun(taskId, opId, "", "").getString("error"))

        val unpaired = Runs({ HubResult.Unauthorized }, { _, _ -> HubResult.Unauthorized }, SeqIds(), { false })
        assertEquals("not_paired", unpaired.startRun(taskId, opId, "", "").getString("error"))
    }

    @Test
    fun listRunsValidatesStateAndCachesResults() {
        val gets = ArrayList<String>()
        val runs = Runs(
            source = { path ->
                gets += path
                ok("""{"runs":[{"id":"$runId","state":"review"}],"next_cursor":null}""")
            },
            sink = { _, _ -> HubResult.Unauthorized },
            ids = SeqIds(),
            paired = { true },
        )

        val bad = runs.list("bogus")
        assertFalse(bad.getBoolean("ok"))
        assertEquals("invalid", bad.getString("error"))
        assertEquals(0, gets.size)

        val rev = runs.list("review")
        assertTrue(rev.getBoolean("ok"))
        assertEquals(1, rev.getJSONArray("runs").length())
        assertTrue(rev.isNull("next_cursor"))
        assertEquals("/v1/runs?limit=100&state=review", gets[0])

        val all = runs.list("")
        assertTrue(all.getBoolean("ok"))
        assertEquals("/v1/runs?limit=100", gets[1])

        val cached = runs.cachedRuns()
        assertEquals(1, cached.getJSONArray("review").length())
        assertEquals(1, cached.getJSONArray("all").length())
    }

    @Test
    fun detailAndTaskRunsValidateAndReturnFields() {
        val gets = ArrayList<String>()
        val runs = Runs(
            source = { path ->
                gets += path
                when {
                    path.startsWith("/v1/runs/") -> ok("""{"run":{"id":"$runId","state":"running"},"checkpoints":[{"n":1,"title":"step","state":"working"}],"events":[{"seq":1,"kind":"state","text":"running"}]}""")
                    path.startsWith("/v1/tasks/") -> ok("""{"task":{"id":"$taskId"},"runs":[{"id":"$runId","state":"queued"}]}""")
                    else -> err(404, "not_found", """{"error":"not_found"}""")
                }
            },
            sink = { _, _ -> HubResult.Unauthorized },
            ids = SeqIds(),
            paired = { true },
        )

        assertEquals("invalid", runs.detail("nope").getString("error"))
        assertEquals("invalid", runs.taskRuns("nope").getString("error"))
        assertEquals(0, gets.size)

        val d = runs.detail(runId)
        assertTrue(d.getBoolean("ok"))
        assertEquals(runId, d.getString("id"))
        assertEquals("running", d.getJSONObject("run").getString("state"))
        assertEquals(1, d.getJSONArray("checkpoints").length())
        assertEquals(1, d.getJSONArray("events").length())

        val tr = runs.taskRuns(taskId)
        assertTrue(tr.getBoolean("ok"))
        assertEquals(taskId, tr.getString("task"))
        assertEquals(1, tr.getJSONArray("runs").length())
    }

    @Test
    fun runActionsValidateAndPostExpectedBodies() {
        val posts = ArrayList<PostCall>()
        var nextReply: HubResult = ok("""{"state":"queued"}""")
        val runs = Runs(
            source = { HubResult.Unauthorized },
            sink = { path, body ->
                posts += PostCall(path, body)
                nextReply
            },
            ids = SeqIds(),
            paired = { true },
        )

        // approve
        assertEquals("invalid", runs.action(runId, "approve", "2x").getString("error"))
        assertEquals("invalid", runs.action(runId, "approve", "").getString("error"))
        assertTrue(runs.action(runId, "approve", "2").getBoolean("ok"))
        assertEquals("/v1/runs/$runId/answer", posts.last().path)
        assertEquals("approve S2", posts.last().body.getString("text"))

        // stop
        assertEquals("invalid", runs.action(runId, "stop", "approve s2").getString("error"))
        assertEquals("invalid", runs.action(runId, "stop", "  APPROVE  S12 ").getString("error"))
        assertEquals("invalid", runs.action(runId, "stop", "   ").getString("error"))
        assertTrue(runs.action(runId, "stop", "wrong migration").getBoolean("ok"))
        assertEquals("/v1/runs/$runId/answer", posts.last().path)
        assertEquals("wrong migration", posts.last().body.getString("text"))

        // answer: 2048 UTF-8 bytes passes, 2049 fails (2-byte char 'é')
        assertEquals("invalid", runs.action(runId, "answer", "   ").getString("error"))
        val ok2048 = "é".repeat(1024) // 2048 bytes
        assertTrue(runs.action(runId, "answer", ok2048).getBoolean("ok"))
        val bad2049 = ok2048 + "a" // 2049 bytes
        assertEquals("invalid", runs.action(runId, "answer", bad2049).getString("error"))

        // reject: 2000 chars passes, 2001 fails
        assertEquals("invalid", runs.action(runId, "reject", "  ").getString("error"))
        val rej2000 = "x".repeat(2000)
        assertTrue(runs.action(runId, "reject", rej2000).getBoolean("ok"))
        assertEquals("/v1/runs/$runId/reject", posts.last().path)
        assertEquals(rej2000, posts.last().body.getString("reason"))
        assertEquals("invalid", runs.action(runId, "reject", "x".repeat(2001)).getString("error"))

        // accept
        nextReply = ok("""{"state":"done"}""")
        val acc = runs.action(runId, "accept", "ignored")
        assertTrue(acc.getBoolean("ok"))
        assertEquals("done", acc.getString("state"))
        assertEquals("/v1/runs/$runId/accept", posts.last().path)
        assertEquals(0, posts.last().body.length())

        // cancel + 409 conflict
        nextReply = err(409, "conflict", """{"error":"conflict","message":"The run is review, not queued.","current":{"state":"review"}}""")
        val can = runs.action(runId, "cancel", "")
        assertFalse(can.getBoolean("ok"))
        assertEquals("conflict", can.getString("error"))
        assertEquals("review", can.getJSONObject("current").getString("state"))
        assertEquals("/v1/runs/$runId/cancel", posts.last().path)

        // cancel during recovery copies phase from response body
        nextReply = ok("""{"state":"review","phase":"run"}""")
        val recCan = runs.action(runId, "cancel", "")
        assertTrue(recCan.getBoolean("ok"))
        assertEquals("review", recCan.getString("state"))
        assertEquals("run", recCan.getString("phase"))
    }

    @Test
    fun mergeValidatesInputsAndPostsExactBody() {
        val posts = ArrayList<PostCall>()
        var nextReply: HubResult = ok("""{"state":"queued","phase":"merge_close"}""")
        val runs = Runs({ HubResult.Unauthorized }, { path, body -> posts += PostCall(path, body); nextReply }, SeqIds(), { true })

        for (bad in listOf(runs.merge("bad-id", "close"), runs.merge(runId, "rebase"), runs.merge(runId, ""))) {
            assertEquals("invalid", bad.getString("error"))
        }
        assertEquals(0, posts.size)

        val unpaired = Runs({ HubResult.Unauthorized }, { _, _ -> HubResult.Unauthorized }, SeqIds(), { false })
        assertEquals("not_paired", unpaired.merge(runId, "close").getString("error"))

        val closeRes = runs.merge(runId, "close")
        assertTrue(closeRes.getBoolean("ok"))
        assertEquals("queued", closeRes.getString("state"))
        assertEquals("merge_close", closeRes.getString("phase"))
        assertEquals("/v1/runs/$runId/merge", posts.last().path)
        assertEquals("close", posts.last().body.getString("mode"))

        nextReply = ok("""{"state":"queued","phase":"merge_continue"}""")
        val contRes = runs.merge(runId, "continue")
        assertTrue(contRes.getBoolean("ok"))
        assertEquals("merge_continue", contRes.getString("phase"))
        assertEquals("continue", posts.last().body.getString("mode"))

        nextReply = err(422, "rejected", """{"error":"rejected","message":"No completed checkpoints"}""")
        val errRes = runs.merge(runId, "close")
        assertFalse(errRes.getBoolean("ok"))
        assertEquals("rejected", errRes.getString("error"))
        assertEquals(422, errRes.getInt("status"))
    }

    @Test
    fun resumeValidatesInputsAndPostsExactBody() {
        val posts = ArrayList<PostCall>()
        val runs = Runs({ HubResult.Unauthorized }, { path, body -> posts += PostCall(path, body); ok("""{"state":"queued","phase":"run"}""") }, SeqIds(), { true })
        val ok2048 = "é".repeat(1024)

        for (bad in listOf(runs.resume("bad-id", ""), runs.resume(runId, "   "), runs.resume(runId, "\t\n"), runs.resume(runId, ok2048 + "a"))) {
            assertEquals("invalid", bad.getString("error"))
        }
        assertEquals(0, posts.size)

        val emptyRes = runs.resume(runId, "")
        assertTrue(emptyRes.getBoolean("ok"))
        assertEquals("queued", emptyRes.getString("state"))
        assertEquals("run", emptyRes.getString("phase"))
        assertEquals("/v1/runs/$runId/resume", posts.last().path)
        assertEquals(0, posts.last().body.length())

        val ansRes = runs.resume(runId, ok2048)
        assertTrue(ansRes.getBoolean("ok"))
        assertEquals(ok2048, posts.last().body.getString("answer"))
    }

    @Test
    fun splitValidatesInputsAndPostsExactBody() {
        val posts = ArrayList<PostCall>()
        var nextReply: HubResult = ok("""{"state":"queued","phase":"split"}""")
        val runs = Runs(
            source = { HubResult.Unauthorized },
            sink = { path, body ->
                posts += PostCall(path, body)
                nextReply
            },
            ids = SeqIds(),
            paired = { true },
        )

        // Bad ULID, stepN, mode, auto hint
        for (c in listOf(
            runs.split("bad-id", 1, "auto", "", "[]"),
            runs.split(runId, 0, "auto", "", "[]"),
            runs.split(runId, 13, "auto", "", "[]"),
            runs.split(runId, 1, "bogus", "", "[]"),
            runs.split(runId, 2, "auto", "   ", "[]"),
            runs.split(runId, 2, "auto", "é".repeat(1024) + "a", "[]"),
        )) assertEquals("invalid", c.getString("error"))

        // Manual mode validation: bad JSON, <2 parts, >12 parts, non-object, bad title/body
        val thirteen = JSONArray().apply { repeat(13) { put(JSONObject().put("title", "p$it")) } }.toString()
        val bigBody = "a".repeat(65537)
        for (badJson in listOf(
            "{bad",
            """[{"title":"only one"}]""",
            thirteen,
            """["str",{"title":"b"}]""",
            """[{"title":123},{"title":"b"}]""",
            """[{"title":"  "},{"title":"b"}]""",
            """[{"title":"a\nb"},{"title":"b"}]""",
            """[{"title":"a\u2028b"},{"title":"b"}]""",
            """[{"title":"${"a".repeat(201)}"},{"title":"b"}]""",
            """[{"title":"a","body":123},{"title":"b"}]""",
            """[{"title":"a","body":"$bigBody"},{"title":"b"}]""",
        )) assertEquals("invalid", runs.split(runId, 2, "manual", "", badJson).getString("error"))
        assertEquals(0, posts.size)

        // Valid auto without hint
        val auto1 = runs.split(runId, 2, "auto", "", "[]")
        assertTrue(auto1.getBoolean("ok"))
        assertEquals("split", auto1.getString("phase"))
        assertEquals("/v1/runs/$runId/split", posts.last().path)
        assertEquals(2, posts.last().body.getInt("step_n"))
        assertEquals("auto", posts.last().body.getString("mode"))
        assertFalse(posts.last().body.has("hint"))

        // Valid auto with hint
        val auto2 = runs.split(runId, 2, "auto", "split tests", "[]")
        assertTrue(auto2.getBoolean("ok"))
        assertEquals("split tests", posts.last().body.getString("hint"))

        // Valid manual with 200-codepoint emoji title & optional body
        nextReply = ok("""{"state":"queued","phase":"run","rev":4,"checkpoints":[{"n":1,"state":"pending"}]}""")
        val emoji200 = "\uD83D\uDE00".repeat(200)
        val manParts = JSONArray()
            .put(JSONObject().put("title", emoji200).put("body", JSONObject.NULL))
            .put(JSONObject().put("title", "Part B").put("body", "details"))
            .toString()
        val manRes = runs.split(runId, 3, "manual", "", manParts)
        assertTrue(manRes.getBoolean("ok"))
        assertEquals("run", manRes.getString("phase"))
        assertEquals(4, manRes.getInt("rev"))
        assertEquals(1, manRes.getJSONArray("checkpoints").length())
        assertEquals("manual", posts.last().body.getString("mode"))
        assertEquals(2, posts.last().body.getJSONArray("parts").length())
    }

    @Test
    fun taskBridgeDispatchesRecoveryActionsOnRunIo() {
        val io = java.util.concurrent.Executors.newSingleThreadExecutor()
        val runIo = java.util.concurrent.Executors.newSingleThreadExecutor()
        val posted = java.util.Collections.synchronizedList(ArrayList<String>())
        val latch = java.util.concurrent.CountDownLatch(3)
        try {
            val runs = Runs(
                source = { HubResult.Unauthorized },
                sink = { path, _ ->
                    when {
                        path.endsWith("/merge") -> ok("""{"state":"queued","phase":"merge_close"}""")
                        path.endsWith("/resume") -> ok("""{"state":"queued","phase":"run"}""")
                        path.endsWith("/split") -> ok("""{"state":"queued","phase":"split"}""")
                        else -> HubResult.Unauthorized
                    }
                },
                ids = SeqIds(),
                paired = { true },
            )
            val bridge = TaskBridge(
                HubSync({ HubResult.Unauthorized }, MemFile(), FakeClock(), { null }),
                Outbox(MemFile(), FakeClock(), SeqIds(), { _, _ -> HubResult.Unauthorized }, { null }),
                HubRecords({ HubResult.Unauthorized }, MemFile(), { null }, MemFile()),
                SelfRevoke({ HubResult.Unauthorized }, FakeTokenStore()),
                runs, { true }, {}, io, runIo, {}, {}, { js -> posted += js; latch.countDown() },
            )
            bridge.mergeRun(runId, "close")
            bridge.resumeRun(runId, "continue")
            bridge.splitRun(runId, 2, "auto", "hint", "[]")
            assertTrue(latch.await(5, java.util.concurrent.TimeUnit.SECONDS))
            assertEquals(3, posted.size)
            assertTrue(posted.any { it.contains("window.onRunAction&&onRunAction(") && it.contains("\"action\":\"merge_close\"") && it.contains("\"id\":\"$runId\"") })
            assertTrue(posted.any { it.contains("window.onRunAction&&onRunAction(") && it.contains("\"action\":\"resume\"") && it.contains("\"id\":\"$runId\"") })
            assertTrue(posted.any { it.contains("window.onRunAction&&onRunAction(") && it.contains("\"action\":\"split_auto\"") && it.contains("\"id\":\"$runId\"") })
        } finally {
            io.shutdownNow()
            runIo.shutdownNow()
        }
    }
}
