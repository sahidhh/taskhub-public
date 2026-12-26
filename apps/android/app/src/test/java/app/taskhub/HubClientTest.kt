package app.taskhub

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.util.UUID

class HubClientTest {
    private val goodToken = "test-" + UUID.randomUUID().toString().replace("-", "")
    private val seen = java.util.Collections.synchronizedList(ArrayList<Map<String, String?>>())
    /** Tiny one-thread HTTP server (com.sun.net.httpserver is not visible to the Kotlin compiler here). */
    private class Server(val handler: (path: String, headers: Map<String, String>) -> Triple<Int, String, String?>) {
        val socket = ServerSocket(0, 10, InetAddress.getByName("127.0.0.1"))
        val port: Int get() = socket.localPort
        private val thread = Thread {
            try {
                while (true) {
                    val c = socket.accept()
                    c.use {
                        val r = it.getInputStream().bufferedReader(Charsets.ISO_8859_1)
                        val path = r.readLine().split(" ")[1]
                        val h = HashMap<String, String>()
                        while (true) {
                            val line = r.readLine()
                            if (line.isNullOrEmpty()) break
                            h[line.substringBefore(":").lowercase()] = line.substringAfter(":").trim()
                        }
                        val (code, body, location) = handler(path, h)
                        val bytes = body.toByteArray()
                        val head = "HTTP/1.1 $code X\r\nContent-Length: ${bytes.size}\r\nConnection: close\r\n" +
                            (location?.let { l -> "Location: $l\r\n" } ?: "") + "\r\n"
                        it.getOutputStream().apply { write(head.toByteArray()); write(bytes); flush() }
                    }
                }
            } catch (e: Exception) { /* socket closed */ }
        }.apply { isDaemon = true; start() }
        /** Waits for the accept thread: on Linux a blocked accept() can still take one connection right after close(). */
        fun stop() {
            socket.close()
            thread.join(5_000)
        }
    }

    private val server: Server = Server { path, h ->
        when (path) {
            "/v1/health" -> {
                seen += mapOf("path" to "health", "auth" to h["authorization"], "client" to h["x-client"])
                Triple(200, """{"ok":true,"schema_version":1,"mode":"shadow"}""", null)
            }
            "/v1/schema" -> {
                seen += mapOf("path" to "schema", "auth" to h["authorization"], "client" to h["x-client"])
                if (h["authorization"] == "Bearer $goodToken") Triple(200, """{"schema_version":1}""", null)
                else Triple(401, """{"error":"unauthorized","message":"no"}""", null)
            }
            "/v1/old" -> Triple(426, """{"error":"upgrade_required","message":"x"}""", null)
            "/v1/not_ready" -> Triple(422, """{"error":"not_ready","message":"Ready check failed: no_done_when.","reasons":["no_done_when"],"queued_reason":"cap"}""", null)
            "/v1/conflict" -> Triple(409, """{"error":"conflict","message":"The run is running, not review.","current":{"state":"running"}}""", null)
            "/v1/boom" -> Triple(500, "not json", null)
            "/v1/redirect" -> Triple(302, "", "http://127.0.0.1:1/v1/steal")
            else -> Triple(404, "{}", null)
        }
    }
    private val base = "http://127.0.0.1:${server.port}"

    @After fun stop() = server.stop()

    @Test
    fun healthSendsClientHeaderAndNoToken() {
        val r = HubClient(base, { goodToken }, "9.9").health()
        assertEquals(200, (r as HubResult.Ok).status)
        assertEquals(1, r.body!!.getInt("schema_version"))
        assertEquals("shadow", r.body!!.getString("mode"))
        assertEquals("taskhub-mobile/9.9", seen.single()["client"])
        assertNull(seen.single()["auth"])
    }

    @Test
    fun schemaSendsBearerToken() {
        val r = HubClient(base, { goodToken }, "1").schema()
        assertTrue(r is HubResult.Ok)
        assertEquals("Bearer $goodToken", seen.single()["auth"])
        assertEquals("taskhub-mobile/1", seen.single()["client"])
    }

    @Test
    fun wrongTokenIs401AndMissingTokenSendsNothing() {
        assertEquals(HubResult.Unauthorized, HubClient(base, { "test-wrong" }, "1").schema())
        seen.clear()
        assertEquals(HubResult.Unauthorized, HubClient(base, { null }, "1").schema())
        assertTrue(seen.isEmpty())
    }

    @Test
    fun maps426And500AndRedirect() {
        val c = HubClient(base, { goodToken }, "1")
        assertEquals(HubResult.UpgradeRequired, HubClient(base, { goodToken }, "1").let { it.get("/v1/old", true) })
        assertEquals(HubResult.HttpError(500, null), c.get("/v1/boom", true))
        assertEquals(HubResult.HttpError(302, null), c.get("/v1/redirect", true))
    }

    @Test
    fun httpErrorPreservesBodyAndEquality() {
        val c = HubClient(base, { goodToken }, "1")
        val r422 = c.get("/v1/not_ready", true) as HubResult.HttpError
        assertEquals(HubResult.HttpError(422, "not_ready"), r422)
        assertEquals("Ready check failed: no_done_when.", r422.body!!.getString("message"))
        assertEquals("no_done_when", r422.body!!.getJSONArray("reasons").getString(0))
        assertEquals("cap", r422.body!!.getString("queued_reason"))

        val r409 = c.get("/v1/conflict", true) as HubResult.HttpError
        assertEquals(HubResult.HttpError(409, "conflict"), r409)
        assertEquals("running", r409.body!!.getJSONObject("current").getString("state"))
        assertEquals("The run is running, not review.", r409.body!!.getString("message"))
    }

    @Test
    fun unreachableHostIsNetworkErrorWithoutToken() {
        server.stop()
        val r = HubClient(base, { goodToken }, "1", timeoutMs = 1000).schema()
        assertTrue(r is HubResult.Network)
        assertFalse(r.toString().contains(goodToken))
    }

    @Test
    fun resultsNeverContainTheToken() {
        val c = HubClient(base, { goodToken }, "1")
        for (r in listOf(c.health(), c.schema(), c.get("/v1/boom", true), HubClient(base, { "test-x" }, "1").schema())) {
            assertFalse(r.toString().contains(goodToken))
        }
    }

    @Test
    fun urlNormalizing() {
        assertEquals("https://hub.example.com", HubConfig.normalizeUrl(" https://hub.example.com/ "))
        assertEquals("https://hub.example.com", HubConfig.normalizeUrl("https://hub.example.com/v1"))
        assertEquals("http://127.0.0.1:8787", HubConfig.normalizeUrl("http://127.0.0.1:8787"))
        assertNull(HubConfig.normalizeUrl("http://hub.example.com"))
        assertNull(HubConfig.normalizeUrl("https://u:p@hub.example.com"))
        assertNull(HubConfig.normalizeUrl("https://hub.example.com/x?y=1"))
        assertNull(HubConfig.normalizeUrl("ftp://hub.example.com"))
        assertNull(HubConfig.normalizeUrl("hub.example.com"))
        assertNull(HubConfig.normalizeUrl(""))
    }

    @Test
    fun tokenCleaning() {
        assertEquals("abc_DEF-123", HubConfig.cleanToken("  abc_DEF-123\n"))
        assertNull(HubConfig.cleanToken(""))
        assertNull(HubConfig.cleanToken("a b"))
        assertNull(HubConfig.cleanToken("x".repeat(257)))
    }

    // no token in logcat. The three files that touch the token contain no logging call at all.
    @Test
    fun sourcesNeverLog() {
        val dir = listOf(File("src/main/java/app/taskhub"), File("app/src/main/java/app/taskhub")).first { it.isDirectory }
        val logCall = Regex("""\b(Log\.[a-z]\w*\s*\(|println\s*\(|print\s*\(|printStackTrace|Timber\.|System\.(out|err)|Logger)""")
        for (name in listOf("HubClient.kt", "TokenStore.kt", "PairActivity.kt")) {
            val src = File(dir, name).readText()
            assertTrue("$name must exist", src.isNotEmpty())
            val hits = src.lines().withIndex().filter { logCall.containsMatchIn(it.value) }
            assertTrue("$name logs: ${hits.map { it.index + 1 }}", hits.isEmpty())
        }
        // Any Log call anywhere in main must not mention a token.
        dir.walkTopDown().filter { it.extension == "kt" }.forEach { f ->
            f.readLines().forEachIndexed { i, line ->
                if (Regex("""Log\.\w+\(""").containsMatchIn(line)) {
                    assertFalse("${f.name}:${i + 1} logs a token", line.contains("token", ignoreCase = true))
                }
            }
        }
    }
}
