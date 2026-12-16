package app.taskhub

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.util.UUID

/** Hub sections cache, devices list, and "revoke this device". */
class RecordsTest {
    private val token = "test-" + UUID.randomUUID().toString().replace("-", "")
    private fun ok(json: String) = HubResult.Ok(200, JSONObject(json))
    private val sectionsJson = """{"sections":[{"id":"todo","label":"To-do","icon":"<circle cx=\"12\" cy=\"12\" r=\"9\"/>","color":"#336699","order":1,"archived":0},{"id":"fresh","label":"Fresh","icon":"<path d=\"M1 1\"/>","color":"#aa3366","order":2,"archived":0}]}"""
    private val projectsJson = """{"projects":[{"id":"demo","label":"Demo","repo":"/srv/demo","default_runner":"default","runner_config":{"default":{"a":1},"gemini":{"b":2}},"checks":["pytest","ruff"],"limits":{"runs_per_day":3}}]}"""

    // the hub list reaches the page as cached, and a foreign hub or an empty cache gives an empty list.
    @Test
    fun sectionsAreCachedPerHub() {
        val file = MemFile()
        var key: String? = "https://hub-a.example"
        var reply: HubResult = ok(sectionsJson)
        val rec = HubRecords({ reply }, file, { key })
        assertEquals(0, rec.sections().length())
        assertTrue(rec.refresh())
        val s = rec.sections()
        assertEquals(2, s.length())
        assertEquals("fresh", s.getJSONObject(1).getString("id"))
        assertEquals("#aa3366", s.getJSONObject(1).getString("color"))
        // A failed refresh keeps the cache.
        reply = HubResult.Network("ConnectException")
        assertFalse(rec.refresh())
        assertEquals(2, rec.sections().length())
        // Another hub or no pairing: nothing is served.
        key = "https://hub-b.example"
        assertEquals(0, rec.sections().length())
        key = null
        assertEquals(0, rec.sections().length())
        assertFalse(rec.refresh())
    }

    @Test
    fun damagedCacheGivesEmptyList() {
        val rec = HubRecords({ ok(sectionsJson) }, MemFile("{not json"), { "https://hub.example" })
        assertEquals(0, rec.sections().length())
    }

    @Test
    fun projectsAreCachedPerHubAndSanitised() {
        val secFile = MemFile()
        val projFile = MemFile()
        var key: String? = "https://hub-a.example"
        var reply: HubResult = ok(projectsJson)
        val rec = HubRecords({ reply }, secFile, { key }, projFile)
        assertEquals(0, rec.projects().length())
        assertTrue(rec.refreshProjects())
        val p = rec.projects()
        assertEquals(1, p.length())
        val demo = p.getJSONObject(0)
        assertEquals("demo", demo.getString("id"))
        assertEquals("Demo", demo.getString("label"))
        assertEquals("default", demo.getString("default_runner"))
        assertFalse(demo.has("checks"))
        assertFalse(demo.has("repo"))
        val runners = demo.getJSONArray("runners")
        assertEquals(setOf("default", "gemini"), (0 until runners.length()).map { runners.getString(it) }.toSet())
        assertEquals(3, demo.getJSONObject("limits").getInt("runs_per_day"))

        // Failed refresh keeps old cache.
        reply = HubResult.Network("ConnectException")
        assertFalse(rec.refreshProjects())
        assertEquals(1, rec.projects().length())

        // Foreign hub or unpaired returns [].
        key = "https://hub-b.example"
        assertEquals(0, rec.projects().length())
        key = null
        assertEquals(0, rec.projects().length())
        assertFalse(rec.refreshProjects())

        // Damaged cache returns [].
        val broken = HubRecords({ ok(projectsJson) }, MemFile(), { "https://hub-a.example" }, MemFile("{bad"))
        assertEquals(0, broken.projects().length())
    }

    @Test
    fun devicesListIsReadOnlyPassThrough() {
        val paths = ArrayList<String>()
        var reply: HubResult = ok("""{"devices":[{"id":"d_aa","name":"phone","scope":"device","created":1,"last_seen":2,"client_version":"x","revoked_at":null}]}""")
        val rec = HubRecords({ paths += it; reply }, MemFile(), { "https://hub.example" })
        val r = rec.devices()
        assertTrue(r.getBoolean("ok"))
        assertEquals("phone", r.getJSONArray("devices").getJSONObject(0).getString("name"))
        assertEquals(listOf("/v1/devices"), paths)
        reply = HubResult.Network("ConnectException")
        assertEquals("offline", rec.devices().getString("error"))
        reply = HubResult.Unauthorized
        assertEquals("unauthorized", rec.devices().getString("error"))
        assertEquals("not_paired", HubRecords({ reply }, MemFile(), { null }).devices().getString("error"))
    }

    // revoke self clears the token. Failure keeps it so the user can retry.
    @Test
    fun revokeSelfClearsToken() {
        val store = FakeTokenStore().also { it.save(token) }
        val paths = ArrayList<String>()
        val r = SelfRevoke({ paths += it; ok("""{"ok":true,"id":"d_aa"}""") }, store).revoke()
        assertTrue(r.getBoolean("ok"))
        assertNull(store.load())
        assertEquals(listOf("/v1/devices/self"), paths)
    }

    @Test
    fun revokeSelfClearsTokenWhenHubAlreadyRejectsIt() {
        val store = FakeTokenStore().also { it.save(token) }
        assertTrue(SelfRevoke({ HubResult.Unauthorized }, store).revoke().getBoolean("ok"))
        assertNull(store.load())
    }

    @Test
    fun revokeSelfKeepsTokenOnFailure() {
        for (fail in listOf(HubResult.Network("ConnectException"), HubResult.HttpError(500, null), HubResult.HttpError(409, "conflict"), HubResult.UpgradeRequired)) {
            val store = FakeTokenStore().also { it.save(token) }
            val r = SelfRevoke({ fail }, store).revoke()
            assertFalse(r.getBoolean("ok"))
            assertNotNull(r.getString("error"))
            assertEquals(token, store.load())
        }
    }

    // HubClient.delete sends DELETE /v1/devices/self with the bearer token and no body.
    @Test
    fun clientDeleteSendsMethodPathAndToken() {
        val socket = ServerSocket(0, 10, InetAddress.getByName("127.0.0.1"))
        val seen = java.util.Collections.synchronizedList(ArrayList<Pair<String, Map<String, String>>>())
        val t = Thread {
            try {
                socket.accept().use { c ->
                    val input = c.getInputStream()
                    fun line(): String { val sb = StringBuilder(); while (true) { val b = input.read(); if (b < 0 || b == '\n'.code) break; if (b != '\r'.code) sb.append(b.toChar()) }; return sb.toString() }
                    val first = line()
                    val h = HashMap<String, String>()
                    while (true) { val l = line(); if (l.isEmpty()) break; h[l.substringBefore(":").lowercase()] = l.substringAfter(":").trim() }
                    seen.add(first to h)
                    val body = """{"ok":true,"id":"d_aa"}""".toByteArray()
                    c.getOutputStream().apply { write("HTTP/1.1 200 OK\r\nContent-Length: ${body.size}\r\nConnection: close\r\n\r\n".toByteArray()); write(body); flush() }
                }
            } catch (e: Exception) { /* closed */ }
        }.also { it.isDaemon = true; it.start() }
        try {
            val client = HubClient("http://127.0.0.1:${socket.localPort}", { token }, "1.0")
            val r = client.delete("/v1/devices/self")
            t.join(5000)
            assertTrue(r is HubResult.Ok)
            assertEquals("DELETE /v1/devices/self HTTP/1.1", seen[0].first)
            assertEquals("Bearer $token", seen[0].second["authorization"])
        } finally { socket.close() }
    }
}
