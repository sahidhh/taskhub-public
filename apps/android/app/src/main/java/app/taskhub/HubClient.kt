package app.taskhub

import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL

/** Result of one hub call. Nothing here carries the token. */
sealed class HubResult {
    /** [dateMs] = the reply's `Date` header (hub time, 1 s resolution), or null. Used for the clock-skew banner. */
    data class Ok(val status: Int, val body: JSONObject?, val dateMs: Long? = null) : HubResult()
    /** 401: token missing, revoked or rotated out. The UI shows "re-pair this device". */
    object Unauthorized : HubResult()
    /** 426: the hub does not know this schema major. The UI shows "update the app". */
    object UpgradeRequired : HubResult()
    data class HttpError(val status: Int, val code: String?) : HubResult() {
        var body: JSONObject? = null
    }
    /** [reason] is an exception class name only, never a message (a message could echo a URL). */
    data class Network(val reason: String) : HubResult()
}

/** Pure helpers for the hub address and token the user enters. */
object HubConfig {
    /** Returns the base URL without a trailing slash, or null. https only; http only for loopback (tests). */
    fun normalizeUrl(raw: String): String? {
        var s = raw.trim().trimEnd('/')
        if (s.endsWith("/v1")) s = s.removeSuffix("/v1").trimEnd('/')
        val u = try { URI(s) } catch (e: Exception) { return null }
        val host = u.host ?: return null
        if (u.userInfo != null || u.query != null || u.fragment != null || !u.path.isNullOrEmpty()) return null
        val loopback = host == "localhost" || host == "127.0.0.1"
        return when {
            u.scheme == "https" -> s
            u.scheme == "http" && loopback -> s
            else -> null
        }
    }

    /** Returns the token with outer whitespace removed, or null when it is empty, too long or has inner whitespace. */
    fun cleanToken(raw: String): String? {
        val t = raw.trim()
        return if (t.isNotEmpty() && t.length <= 256 && t.none { it.isWhitespace() || it.isISOControl() }) t else null
    }
}

/**
 * Minimal hub client over HttpURLConnection (no HTTP library). The token is read per call from [token]
 * and goes only into the Authorization header. This class never logs; a test greps the source for that.
 */
class HubClient(
    baseUrl: String,
    private val token: () -> String?,
    private val version: String,
    private val timeoutMs: Int = 10_000,
) {
    private val base = baseUrl.trimEnd('/')

    /** GET /v1/health. No token is sent. */
    fun health(): HubResult = get("/v1/health", auth = false)

    /** GET /v1/schema with the token. Proves the token works (any scope may read it). */
    fun schema(): HubResult = get("/v1/schema", auth = true)

    internal fun get(path: String, auth: Boolean): HubResult = request("GET", path, auth, null)

    /** POST a JSON body with the token. A 401 gives [HubResult.Unauthorized]; the caller keeps its data. */
    fun post(path: String, body: JSONObject): HubResult = request("POST", path, true, body.toString())

    /** DELETE with the token. */
    fun delete(path: String): HubResult = request("DELETE", path, true, null)

    private fun request(method: String, path: String, auth: Boolean, payload: String?): HubResult {
        val t = if (auth) (token() ?: return HubResult.Unauthorized) else null
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(base + path).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                instanceFollowRedirects = false // a redirect would resend the Authorization header elsewhere
                setRequestProperty("Accept", "application/json")
                setRequestProperty("X-Client", "taskhub-mobile/$version")
                if (t != null) setRequestProperty("Authorization", "Bearer $t")
                if (payload != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                    outputStream.use { it.write(payload.toByteArray(Charsets.UTF_8)) }
                }
            }
            val status = conn.responseCode
            val stream = if (status in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.use { s ->
                val buf = ByteArray(MAX_BODY)
                var n = 0
                while (n < buf.size) {
                    val r = s.read(buf, n, buf.size - n)
                    if (r < 0) break
                    n += r
                }
                String(buf, 0, n, Charsets.UTF_8)
            }.orEmpty()
            val json = try { JSONObject(text) } catch (e: JSONException) { null }
            when {
                status in 200..299 -> HubResult.Ok(status, json, conn.getHeaderFieldDate("Date", -1L).takeIf { it > 0 })
                status == 401 -> HubResult.Unauthorized
                status == 426 -> HubResult.UpgradeRequired
                else -> HubResult.HttpError(status, json?.optString("error")?.ifEmpty { null }).apply { body = json }
            }
        } catch (e: IOException) {
            HubResult.Network(e.javaClass.simpleName)
        } catch (e: RuntimeException) {
            HubResult.Network(e.javaClass.simpleName)
        } finally {
            conn?.disconnect()
        }
    }

    private companion object {
        const val MAX_BODY = 1 shl 18
    }
}
