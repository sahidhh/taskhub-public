package app.taskhub

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.util.UUID

/** HubClient.post against a one-thread local HTTP server: method, headers, body, and the 401 answer. */
class HubPostTest {
    private val token = "test-" + UUID.randomUUID().toString().replace("-", "")
    private class Req(val line: String, val headers: Map<String, String>, val body: String)
    private val seen = java.util.Collections.synchronizedList(ArrayList<Req>())
    private var status = 200
    private var reply = """{"answers":[]}"""
    private val socket = ServerSocket(0, 10, InetAddress.getByName("127.0.0.1"))
    private val thread = Thread {
        try {
            while (true) {
                socket.accept().use { c ->
                    val input = c.getInputStream()
                    fun line(): String { val sb = StringBuilder(); while (true) { val b = input.read(); if (b < 0 || b == '\n'.code) break; if (b != '\r'.code) sb.append(b.toChar()) }; return sb.toString() }
                    val first = line()
                    val h = HashMap<String, String>()
                    while (true) { val l = line(); if (l.isEmpty()) break; h[l.substringBefore(":").lowercase()] = l.substringAfter(":").trim() }
                    val n = h["content-length"]?.toInt() ?: 0
                    val body = String(input.readNBytes(n), Charsets.UTF_8)
                    seen.add(Req(first, h, body))
                    val bytes = reply.toByteArray()
                    c.getOutputStream().apply { write("HTTP/1.1 $status X\r\nContent-Length: ${bytes.size}\r\nConnection: close\r\n\r\n".toByteArray()); write(bytes); flush() }
                }
            }
        } catch (e: Exception) { /* socket closed */ }
    }.also { it.isDaemon = true; it.start() }

    @After fun stop() { socket.close() }

    private fun client(t: String? = token) = HubClient("http://127.0.0.1:${socket.localPort}", { t }, "9.9")

    @Test
    fun postSendsJsonWithTokenAndClientHeader() {
        val r = client().post("/v1/ops", JSONObject().put("ops", org.json.JSONArray().put(JSONObject().put("op_id", "x"))))
        assertTrue(r is HubResult.Ok)
        assertEquals(200, (r as HubResult.Ok).status)
        val q = seen.single()
        assertEquals("POST /v1/ops HTTP/1.1", q.line)
        assertEquals("application/json", q.headers["content-type"])
        assertEquals("Bearer $token", q.headers["authorization"])
        assertEquals("taskhub-mobile/9.9", q.headers["x-client"])
        assertEquals("x", JSONObject(q.body).getJSONArray("ops").getJSONObject(0).getString("op_id"))
    }

    @Test
    fun post401IsUnauthorized() {
        status = 401; reply = """{"error":"unauthorized"}"""
        assertTrue(client().post("/v1/ops", JSONObject()) === HubResult.Unauthorized)
    }

    @Test
    fun postWithoutTokenSendsNothing() {
        assertTrue(client(null).post("/v1/ops", JSONObject()) === HubResult.Unauthorized)
        assertEquals(0, seen.size)
    }

    @Test
    fun post5xxIsAnHttpError() {
        status = 503; reply = """{"error":"busy"}"""
        val r = client().post("/v1/ops", JSONObject())
        assertEquals(HubResult.HttpError(503, "busy"), r)
    }
}
