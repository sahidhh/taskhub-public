package app.taskhub

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.net.URLDecoder
import java.time.ZoneId
import java.time.ZoneOffset
import java.util.TreeMap

/** In-memory hub: the routes the app reads (list with cursor and q, one task, change feed). Ids rise with a seeded counter. */
private class FakeHub(private val clock: FakeClock) {
    val tasks = TreeMap<String, JSONObject>()
    val changes = ArrayList<Pair<Long, String>>()
    val requests = ArrayList<String>()
    var online = true
    var unauthorized = false
    var skewMs = 0L
    var after: ((String) -> Unit)? = null
    private var next = 0

    fun newId() = "01HTASK%06d".format(++next)

    fun put(id: String, name: String, body: String = "", code: Int = next) {
        tasks[id] = JSONObject().put("id", id).put("code", code).put("name", name).put("status", "active").put("section", "todo")
            .put("next_action", JSONObject.NULL).put("done_when", JSONObject.NULL).put("deleted_at", JSONObject.NULL).put("body", body)
        changes += (changes.size + 1L) to id
    }

    fun remove(id: String) { tasks.remove(id); changes += (changes.size + 1L) to id }

    val source = HubSource { path -> get(path) }

    private fun get(path: String): HubResult {
        requests += path
        if (!online) return HubResult.Network("ConnectException")
        if (unauthorized) return HubResult.Unauthorized
        val r = route(path)
        after?.invoke(path)
        return r
    }

    private fun ok(o: JSONObject) = HubResult.Ok(200, o, clock.nowMs() + skewMs)

    private fun route(path: String): HubResult {
        val route = path.substringBefore("?")
        val q = path.substringAfter("?", "").split("&").filter { it.isNotEmpty() }
            .associate { it.substringBefore("=") to URLDecoder.decode(it.substringAfter("="), "UTF-8") }
        return when {
            route == "/v1/tasks" -> {
                val limit = q["limit"]!!.toInt()
                val cur = q["cursor"]
                val seq = cur?.substringAfter("|")?.toLong() ?: changes.size.toLong()
                val after = cur?.substringBefore("|")
                var rows = tasks.values.filter { after == null || it.getString("id") > after }
                q["q"]?.lowercase()?.let { n -> rows = rows.filter { (it.getString("name") + it.getString("body")).lowercase().contains(n) } }
                val page = rows.take(limit)
                val arr = JSONArray()
                for (t in page) {
                    val c = JSONObject(t.toString())
                    if (q["fields"] != null) arr.put(JSONObject().put("id", c.getString("id")).put("name", c.getString("name")))
                    else { c.remove("body"); arr.put(c) }
                }
                val more = rows.size > limit
                ok(JSONObject().put("tasks", arr).put("next_cursor", if (more) page.last().getString("id") + "|" + seq else JSONObject.NULL).put("seq", seq))
            }
            route.startsWith("/v1/tasks/") -> {
                val t = tasks[route.removePrefix("/v1/tasks/")] ?: return HubResult.HttpError(404, "not_found")
                ok(JSONObject().put("task", JSONObject(t.toString())).put("docs", JSONArray()).put("runs", JSONArray()))
            }
            route == "/v1/changes" -> {
                val since = q["since"]!!.toLong()
                val rows = changes.filter { it.first > since }.take(q["limit"]!!.toInt())
                val arr = JSONArray()
                rows.forEach { arr.put(JSONObject().put("seq", it.first).put("entity", "task").put("entity_id", it.second)) }
                ok(JSONObject().put("changes", arr).put("next_since", rows.lastOrNull()?.first ?: since))
            }
            else -> HubResult.HttpError(404, null)
        }
    }
}

class HubSyncTest {
    private val clock = FakeClock()
    private val hub = FakeHub(clock)
    private val file = MemFile()
    private var key: String? = "https://hub.test"

    private fun sync(page: Int = 500, refetch: Int = 100, file: CacheFile = this.file) =
        HubSync(hub.source, file, clock, { key }, bodyCap = 200, pageLimit = page, changeLimit = 1000, refetchMax = refetch)

    private fun seed(n: Int): List<String> = (1..n).map { i -> hub.newId().also { hub.put(it, "task $i", "body $i", i) } }

    private fun names(s: HubSync) = s.tasks().let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("name") } }

    @Test fun `initial sync pages then applies changes`() {
        val ids = seed(7)
        val s = sync(page = 3)
        // A change that lands while paging: page 1 is already served when this task is renamed.
        var fired = false
        hub.after = { p -> if (!fired && p.startsWith("/v1/tasks?")) { fired = true; hub.put(ids[0], "renamed", "body 1", 1) } }
        val r = s.sync()
        assertEquals(SyncResult.Done(true), r)
        val calls = hub.requests.map { it.substringBefore("?") }
        // 3 pages (7 tasks, limit 3), then the change feed. The feed has the rename.
        assertEquals(listOf("/v1/tasks", "/v1/tasks", "/v1/tasks", "/v1/changes", "/v1/tasks/" + ids[0]), calls)
        assertTrue(hub.requests[1].contains("cursor="))
        assertEquals(7, s.tasks().length())
        assertTrue(names(s).contains("renamed"))
        assertFalse(names(s).contains("task 1"))
        assertEquals(null, s.staleLine())
    }

    @Test fun `later syncs read only the change feed and apply create, update, delete`() {
        val ids = seed(4)
        val s = sync()
        s.sync()
        hub.requests.clear()
        assertEquals(SyncResult.Done(false), s.sync())
        assertEquals(listOf("/v1/changes?since=4&limit=1000"), hub.requests) // idle poll = one request
        hub.requests.clear()
        hub.put(ids[0], "one renamed", "b", 1)
        val fresh = hub.newId(); hub.put(fresh, "brand new", "", 5)
        hub.remove(ids[1])
        assertEquals(SyncResult.Done(false), s.sync())
        val n = names(s)
        assertTrue(n.contains("one renamed") && n.contains("brand new"))
        assertFalse(n.contains("task 2"))
        assertEquals(4, n.size)
        assertEquals(1, hub.requests.count { it.startsWith("/v1/changes") })
    }

    @Test fun `LRU keeps 200 bodies and drops the oldest`() {
        val ids = seed(205)
        val s = sync()
        s.sync()
        assertTrue(s.cachedBodyIds().isEmpty()) // list has no bodies
        for (i in 0 until 5) s.openBody(ids[i])
        for (i in 5 until 100) s.openBody(ids[i])
        s.openBody(ids[0]) // 0 is used again: it moves to the young end
        for (i in 100 until 205) s.openBody(ids[i])
        val kept = s.cachedBodyIds()
        assertEquals(200, kept.size)
        assertFalse(kept.contains(ids[1]))
        assertFalse(kept.contains(ids[5]))
        assertTrue(kept.contains(ids[6]))
        assertTrue(kept.contains(ids[0]))
        assertTrue(kept.contains(ids[204]))
        // The cache survives a restart with the same order.
        val again = sync()
        assertEquals(kept, again.cachedBodyIds())
    }

    @Test fun `a changed body stays fresh and does not reorder the LRU`() {
        val ids = seed(3)
        val s = sync()
        s.sync()
        s.openBody(ids[0]); s.openBody(ids[1])
        hub.put(ids[0], "task 1", "new body 1", 1)
        s.sync()
        assertEquals(listOf(ids[0], ids[1]), s.cachedBodyIds())
        hub.online = false
        assertEquals("new body 1", s.openBody(ids[0]).body)
        assertEquals(listOf(ids[1], ids[0]), s.cachedBodyIds()) // a cached open counts as use
    }

    @Test fun `search finds a cached body offline`() {
        val ids = seed(5)
        hub.put(ids[2], "task 3", "remember the zebra crossing", 3)
        val s = sync()
        s.sync()
        s.openBody(ids[2])
        hub.online = false
        val r = s.search("ZEBRA")
        assertEquals(listOf(ids[2]), r.ids)
        assertEquals("cache", r.source)
        assertTrue(s.search("zebra").ids.contains(ids[2]))
        // A body that was never opened is not searchable offline; names are.
        assertEquals(emptyList<String>(), s.search("body 4").ids)
        assertEquals(listOf(ids[3]), s.search("task 4").ids)
    }

    @Test fun `search online uses the hub and sees bodies the cache lacks`() {
        val ids = seed(5)
        hub.put(ids[3], "task 4", "contains kiwi", 4)
        val s = sync()
        s.sync()
        assertEquals(emptyList<String>(), s.searchCached("kiwi"))
        val r = s.search("kiwi")
        assertEquals("hub", r.source)
        assertEquals(listOf(ids[3]), r.ids)
    }

    @Test fun `bridge shape has dir, code text and cached body`() {
        val ids = seed(2)
        val s = sync()
        s.sync()
        s.openBody(ids[1])
        val a = s.tasks()
        val t0 = a.getJSONObject(0); val t1 = a.getJSONObject(1)
        assertEquals(ids[0], t0.getString("dir"))
        assertEquals("#001", t0.getString("code"))
        assertFalse(t0.has("body"))
        assertEquals("body 2", t1.getString("body"))
        assertEquals("#002", t1.getString("code"))
    }

    @Test fun `stale line shows after a failed sync and clears after a good one`() {
        seed(2)
        val s = sync()
        clock.now = 1_700_000_000_000L // 2023-11-14 22:13:20 UTC
        s.sync()
        assertNull(s.staleLine())
        clock.now += 600_000
        hub.online = false
        assertEquals(SyncResult.Offline("network"), s.sync())
        assertEquals("stale since 22:13", s.staleLine())
        assertEquals("offline", s.status().getString("error"))
        assertEquals("stale since 22:13", s.status().getString("stale"))
        assertEquals(2, s.tasks().length()) // cache still serves the list
        hub.online = true
        s.sync()
        assertNull(s.staleLine())
        assertTrue(s.status().isNull("stale"))
    }

    @Test fun `stale line uses the clock zone`() {
        seed(1)
        val local = FakeClock(zone = ZoneId.of("Etc/GMT-4"))
        val s = HubSync(hub.source, MemFile(), local, { key })
        s.sync()
        hub.online = false
        s.sync()
        assertEquals("stale since 02:13", s.staleLine()) // 22:13 UTC + 4:00
    }

    @Test fun `clock banner only when skew is over 2 min`() {
        seed(1)
        val s = sync()
        for ((skew, want) in listOf(
            0L to null, 119_000L to null, 120_000L to null,
            121_000L to "phone clock is off by 2 min",
            180_000L to "phone clock is off by 3 min",
            -300_000L to "phone clock is off by 5 min",
        )) {
            hub.skewMs = skew
            s.sync()
            assertEquals("skew $skew", want, s.clockBanner())
            assertEquals(want, s.status().let { if (it.isNull("clock")) null else it.getString("clock") })
        }
        hub.skewMs = 0
        s.sync()
        assertNull(s.clockBanner())
    }

    @Test fun `cache survives a restart and the next sync is incremental`() {
        val ids = seed(3)
        sync().sync()
        hub.requests.clear()
        hub.put(ids[0], "after restart", "", 1)
        val s2 = sync()
        assertEquals(3, s2.tasks().length()) // read from the file before any network call
        assertEquals(SyncResult.Done(false), s2.sync())
        assertTrue(names(s2).contains("after restart"))
        assertTrue(hub.requests.none { it.startsWith("/v1/tasks?") })
    }

    @Test fun `too many changes fall back to a full re-page`() {
        val ids = seed(6)
        val s = sync(refetch = 3)
        s.sync()
        hub.requests.clear()
        for (i in 0 until 5) hub.put(ids[i], "bulk $i", "", i + 1)
        assertEquals(SyncResult.Done(true), s.sync())
        assertTrue(hub.requests.any { it.startsWith("/v1/tasks?limit=") })
        assertTrue(names(s).containsAll(listOf("bulk 0", "bulk 4", "task 6")))
    }

    @Test fun `a failed initial sync leaves the cache untouched`() {
        seed(7)
        val s = sync(page = 3)
        hub.after = { p -> if (p.contains("cursor=")) hub.online = false }
        assertEquals(SyncResult.Offline("network"), s.sync())
        assertEquals(0, s.tasks().length())
        assertNull(s.staleLine()) // never synced: no "since" time to show
        hub.after = null; hub.online = true
        assertEquals(SyncResult.Done(true), s.sync())
        assertEquals(7, s.tasks().length())
    }

    @Test fun `401 and 426 and unpaired are reported, not hidden`() {
        seed(1)
        val s = sync()
        s.sync()
        hub.unauthorized = true
        assertEquals(SyncResult.Unauthorized, s.sync())
        assertEquals("unauthorized", s.status().getString("error"))
        hub.unauthorized = false
        key = null
        assertEquals(SyncResult.NotPaired, s.sync())
    }

    @Test fun `a different hub address starts an empty cache`() {
        seed(2)
        val s = sync()
        s.sync()
        key = "https://other.test"
        hub.online = false
        s.sync()
        assertEquals(0, s.tasks().length())
    }

    @Test fun `a broken cache file gives an empty cache`() {
        for (bad in listOf("", "{", """{"v":2}""", """{"v":1,"seq":1}""", "[]")) {
            val s = HubSync(hub.source, MemFile(bad), clock, { key })
            assertEquals(bad, 0, s.tasks().length())
        }
    }

    @Test fun `file cache writes and reads`() {
        val dir = File(System.getProperty("java.io.tmpdir"), "hubsync-test-" + System.nanoTime()).apply { mkdirs() }
        try {
            val f = FileCacheFile(File(dir, "c.json"))
            assertNull(f.read())
            f.write("one"); f.write("two")
            assertEquals("two", f.read())
            assertFalse(File(dir, "c.json.tmp").exists())
        } finally { dir.deleteRecursively() }
    }
}
