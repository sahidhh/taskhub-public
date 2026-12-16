package app.taskhub

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.net.URLEncoder
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs

/** Pure Kotlin on purpose: the cache and sync rules run on the JVM with fakes for the clock, the hub and the file. */
interface Clock {
    fun nowMs(): Long
    val zone: ZoneId get() = ZoneId.systemDefault()
}

object SystemClock : Clock {
    override fun nowMs() = System.currentTimeMillis()
}

/** One text file in app storage. */
interface CacheFile {
    fun read(): String?
    fun write(text: String)
}

/** Real file. Writes a temp copy first, then renames, so a crash keeps the old cache. */
class FileCacheFile(private val file: File) : CacheFile {
    override fun read(): String? = try { if (file.exists()) file.readText(Charsets.UTF_8) else null } catch (e: Exception) { null }
    override fun write(text: String) {
        val tmp = File(file.parentFile, file.name + ".tmp")
        tmp.writeText(text, Charsets.UTF_8)
        if (!tmp.renameTo(file)) { file.delete(); tmp.renameTo(file) }
    }
}

/** Authenticated GET on the hub. The app wires this to [HubClient.get]; tests use a fake. */
fun interface HubSource {
    fun get(path: String): HubResult
}

sealed class SyncResult {
    /** [initial] = this run paged the whole list. */
    data class Done(val initial: Boolean) : SyncResult()
    object NotPaired : SyncResult()
    object Unauthorized : SyncResult()
    object UpgradeRequired : SyncResult()
    data class Offline(val reason: String) : SyncResult()
    /** Another sync is still running. */
    object Busy : SyncResult()
}

/** Cache content: tasks without body, up to [cap] bodies in LRU order (oldest first), the change cursor and the last good sync. */
class TaskCacheState(val cap: Int) {
    var hub: String? = null
    var seq: Long = -1
    var syncedAt: Long = 0
    val tasks = LinkedHashMap<String, JSONObject>()
    private val bodies = LinkedHashMap<String, String>()

    fun bodyIds(): List<String> = bodies.keys.toList()
    fun body(id: String): String? = bodies[id]

    /** Mark as most recently used. */
    fun touch(id: String) { bodies.remove(id)?.let { bodies[id] = it } }

    /** Store a body as most recently used; drop the oldest above [cap]. */
    fun putBody(id: String, text: String) {
        bodies.remove(id)
        bodies[id] = text
        while (bodies.size > cap) bodies.remove(bodies.keys.first())
    }

    /** Refresh a cached body without changing its LRU place. Does nothing when the body is not cached. */
    fun refreshBody(id: String, text: String) { if (bodies.containsKey(id)) bodies[id] = text }

    fun dropBody(id: String) { bodies.remove(id) }
    fun retainBodies(ids: Set<String>) { bodies.keys.retainAll(ids) }

    fun toJson(): String {
        val o = JSONObject().put("v", 1).put("hub", hub ?: JSONObject.NULL).put("seq", seq).put("synced_at", syncedAt)
        o.put("tasks", JSONArray().also { a -> tasks.values.forEach { a.put(it) } })
        o.put("bodies", JSONArray().also { a -> bodies.forEach { (k, v) -> a.put(JSONArray().put(k).put(v)) } })
        return o.toString()
    }

    companion object {
        /** A missing, broken or foreign file gives an empty cache (the next sync rebuilds it). */
        fun parse(text: String?, cap: Int): TaskCacheState {
            val s = TaskCacheState(cap)
            if (text == null) return s
            try {
                val o = JSONObject(text)
                if (o.optInt("v") != 1) return s
                val tasks = o.getJSONArray("tasks")
                val loaded = LinkedHashMap<String, JSONObject>()
                for (i in 0 until tasks.length()) {
                    val t = tasks.getJSONObject(i)
                    loaded[t.getString("id")] = t
                }
                val bodies = o.optJSONArray("bodies") ?: JSONArray()
                for (i in 0 until bodies.length()) {
                    val p = bodies.getJSONArray(i)
                    s.putBody(p.getString(0), p.getString(1))
                }
                s.hub = if (o.isNull("hub")) null else o.getString("hub")
                s.seq = o.getLong("seq")
                s.syncedAt = o.getLong("synced_at")
                s.tasks.putAll(loaded)
            } catch (e: JSONException) {
                return TaskCacheState(cap)
            }
            return s
        }
    }
}

/**
 * Cache and sync over the hub API.
 *  - First sync: page GET /tasks, keep the first reply's `seq`, then read GET /changes?since=seq.
 *  - Later syncs: GET /changes?since=seq. Each changed task is read again by id (404 = deleted).
 *    More than [refetchMax] changed tasks: page the whole list again.
 *  - Bodies: kept for the last [bodyCap] tasks opened (LRU).
 * The state lock is never held during network calls, so reads stay fast while a sync runs.
 */
class HubSync(
    private val source: HubSource,
    private val file: CacheFile,
    private val clock: Clock,
    private val hubKey: () -> String?,
    private val bodyCap: Int = 200,
    private val pageLimit: Int = 500,
    private val changeLimit: Int = 1000,
    private val refetchMax: Int = 100,
) {
    private val lock = Any()
    private val running = AtomicBoolean(false)
    private var cache = TaskCacheState.parse(file.read(), bodyCap)
    private var lastOk = true
    private var lastError: String? = null
    private var skewMs = 0L

    private class Stop(val result: SyncResult) : Exception()

    fun sync(): SyncResult {
        if (!running.compareAndSet(false, true)) return SyncResult.Busy
        try {
            val key = hubKey() ?: return SyncResult.NotPaired
            val since = synchronized(lock) {
                if (cache.hub != key) cache = TaskCacheState(bodyCap).also { it.hub = key }
                cache.seq
            }
            val r = try {
                if (since < 0) { initial(); incremental(allowFull = false); SyncResult.Done(true) }
                else SyncResult.Done(incremental(allowFull = true))
            } catch (s: Stop) { s.result }
            synchronized(lock) {
                lastOk = r is SyncResult.Done
                lastError = when (r) {
                    is SyncResult.Unauthorized -> "unauthorized"
                    is SyncResult.UpgradeRequired -> "upgrade_required"
                    is SyncResult.Offline -> "offline"
                    else -> null
                }
            }
            return r
        } finally { running.set(false) }
    }

    private fun call(path: String): JSONObject {
        when (val r = source.get(path)) {
            is HubResult.Ok -> {
                r.dateMs?.let { d -> synchronized(lock) { skewMs = d - clock.nowMs() } }
                return r.body ?: throw Stop(SyncResult.Offline("bad_reply"))
            }
            HubResult.Unauthorized -> throw Stop(SyncResult.Unauthorized)
            HubResult.UpgradeRequired -> throw Stop(SyncResult.UpgradeRequired)
            is HubResult.HttpError -> throw Stop(SyncResult.Offline("http_${r.status}"))
            is HubResult.Network -> throw Stop(SyncResult.Offline("network"))
        }
    }

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    /** Page the whole list. Nothing changes in the cache unless every page arrives. */
    private fun initial() {
        val got = LinkedHashMap<String, JSONObject>()
        var cursor: String? = null
        var seq = -1L
        var pages = 0
        do {
            val b = call("/v1/tasks?limit=$pageLimit" + (cursor?.let { "&cursor=" + enc(it) } ?: ""))
            val a = b.optJSONArray("tasks") ?: throw Stop(SyncResult.Offline("bad_reply"))
            if (seq < 0) { seq = b.optLong("seq", -1); if (seq < 0) throw Stop(SyncResult.Offline("bad_reply")) }
            for (i in 0 until a.length()) {
                val t = a.optJSONObject(i) ?: continue
                val id = t.optString("id")
                if (id.isEmpty() || !t.isNull("deleted_at") && t.has("deleted_at")) continue
                t.remove("body")
                got[id] = t
            }
            cursor = if (b.isNull("next_cursor") || !b.has("next_cursor")) null else b.getString("next_cursor").ifEmpty { null }
            if (++pages > 10_000) throw Stop(SyncResult.Offline("too_many_pages"))
        } while (cursor != null)
        synchronized(lock) {
            cache.tasks.clear(); cache.tasks.putAll(got)
            cache.retainBodies(got.keys)
            cache.seq = seq
            cache.syncedAt = clock.nowMs()
            persist()
        }
    }

    /** Apply the change feed. Returns true when it fell back to a full re-page. */
    private fun incremental(allowFull: Boolean): Boolean {
        val start = synchronized(lock) { cache.seq }
        var cur = start
        val ids = LinkedHashSet<String>()
        while (true) {
            val b = call("/v1/changes?since=$cur&limit=$changeLimit")
            val a = b.optJSONArray("changes") ?: throw Stop(SyncResult.Offline("bad_reply"))
            for (i in 0 until a.length()) {
                val c = a.optJSONObject(i) ?: continue
                if (c.optString("entity") == "task") c.optString("entity_id").takeIf { it.isNotEmpty() }?.let { ids += it }
            }
            val next = b.optLong("next_since", cur)
            if (a.length() == 0 || next <= cur) break
            cur = next
            if (a.length() < changeLimit) break
        }
        if (ids.size > refetchMax && allowFull) { initial(); incremental(allowFull = false); return true }
        val updates = LinkedHashMap<String, JSONObject?>()
        for (id in ids) {
            when (val r = source.get("/v1/tasks/" + enc(id))) {
                is HubResult.Ok -> {
                    r.dateMs?.let { d -> synchronized(lock) { skewMs = d - clock.nowMs() } }
                    val t = r.body?.optJSONObject("task") ?: throw Stop(SyncResult.Offline("bad_reply"))
                    updates[id] = if (!t.isNull("deleted_at") && t.has("deleted_at")) null else t
                }
                is HubResult.HttpError -> if (r.status == 404) updates[id] = null else throw Stop(SyncResult.Offline("http_${r.status}"))
                HubResult.Unauthorized -> throw Stop(SyncResult.Unauthorized)
                HubResult.UpgradeRequired -> throw Stop(SyncResult.UpgradeRequired)
                is HubResult.Network -> throw Stop(SyncResult.Offline("network"))
            }
        }
        synchronized(lock) {
            for ((id, t) in updates) applyTask(id, t)
            cache.seq = cur
            cache.syncedAt = clock.nowMs()
            persist()
        }
        return false
    }

    /** Caller holds the lock. The body goes to the LRU only when it is already cached there. */
    private fun applyTask(id: String, t: JSONObject?) {
        if (t == null) { cache.tasks.remove(id); cache.dropBody(id); return }
        val body = if (t.has("body") && !t.isNull("body")) t.getString("body") else null
        t.remove("body")
        cache.tasks[id] = t
        if (body != null) cache.refreshBody(id, body)
    }

    private fun persist() { try { file.write(cache.toJson()) } catch (e: Exception) { /* cache is a copy: the next sync rewrites it */ } }

    /**
     * Body of a task the user opened. Online: read it from the hub and keep it as most recently used.
     * Offline: the cached body, or null. [fresh] tells which one it is.
     */
    fun openBody(id: String): BodyResult {
        if (hubKey() != null) {
            val r = try { source.get("/v1/tasks/" + enc(id)) } catch (e: Exception) { null }
            if (r is HubResult.Ok) {
                val t = r.body?.optJSONObject("task")
                if (t != null && t.optString("id") == id) {
                    val body = if (t.has("body") && !t.isNull("body")) t.getString("body") else ""
                    synchronized(lock) {
                        t.remove("body")
                        if (cache.tasks.containsKey(id)) cache.tasks[id] = t
                        cache.putBody(id, body)
                        persist()
                    }
                    return BodyResult(body, true)
                }
            }
        }
        return synchronized(lock) {
            val b = cache.body(id)
            if (b != null) { cache.touch(id); persist() }
            BodyResult(b, false)
        }
    }

    data class BodyResult(val body: String?, val fresh: Boolean)

    /** Cached tasks in the shape the JS UI already uses: task fields + `dir` (the id) + `code` as "#NNN" + `body` when cached. */
    fun tasks(): JSONArray = synchronized(lock) {
        val out = JSONArray()
        for ((id, t) in cache.tasks) out.put(view(id, t, cache.body(id)))
        out
    }

    private fun view(id: String, t: JSONObject, body: String?): JSONObject {
        val o = JSONObject(t.toString())
        o.put("dir", id)
        val code = t.opt("code")
        o.put("code", if (code is Number) "#%03d".format(code.toInt()) else if (code is String && code.isNotEmpty()) code else JSONObject.NULL)
        if (body != null) o.put("body", body)
        return o
    }

    /** Names, codes, next action, done-when and cached bodies. No network. Returns task ids. */
    fun searchCached(q: String): List<String> {
        val needle = q.trim().lowercase().removePrefix("#")
        if (needle.isEmpty()) return emptyList()
        return synchronized(lock) {
            cache.tasks.entries.filter { (id, t) ->
                val code = t.opt("code")
                val codeText = if (code is Number) "%03d".format(code.toInt()) else code?.toString().orEmpty()
                listOf(t.optString("name"), codeText, t.optString("next_action"), t.optString("done_when"), cache.body(id).orEmpty())
                    .joinToString("\n").lowercase().contains(needle)
            }.map { it.key }
        }
    }

    /** Online: the hub's full-text `q` (ids). Offline or on any error: [searchCached]. */
    fun search(q: String): SearchResult {
        if (q.isBlank()) return SearchResult(emptyList(), "cache")
        if (hubKey() != null) {
            val r = try { source.get("/v1/tasks?fields=name&limit=$pageLimit&q=" + enc(q.trim())) } catch (e: Exception) { null }
            val a = (r as? HubResult.Ok)?.body?.optJSONArray("tasks")
            if (a != null) return SearchResult((0 until a.length()).mapNotNull { a.optJSONObject(it)?.optString("id")?.ifEmpty { null } }, "hub")
        }
        return SearchResult(searchCached(q), "cache")
    }

    data class SearchResult(val ids: List<String>, val source: String)

    /** "stale since 09:02" (local time) while the last sync failed and a good sync exists. Else null. */
    fun staleLine(): String? = synchronized(lock) {
        if (lastOk || cache.syncedAt <= 0) null
        else "stale since " + DateTimeFormatter.ofPattern("HH:mm").format(Instant.ofEpochMilli(cache.syncedAt).atZone(clock.zone))
    }

    /** "phone clock is off by N min" when the hub `Date` differs from the phone clock by more than 2 min. */
    fun clockBanner(): String? = synchronized(lock) {
        if (abs(skewMs) <= SKEW_LIMIT_MS) null else "phone clock is off by ${(abs(skewMs) + 30_000) / 60_000} min"
    }

    fun status(): JSONObject = synchronized(lock) {
        JSONObject()
            .put("stale", staleLine() ?: JSONObject.NULL)
            .put("clock", clockBanner() ?: JSONObject.NULL)
            .put("error", lastError ?: JSONObject.NULL)
            .put("synced_at", cache.syncedAt)
            .put("count", cache.tasks.size)
    }

    fun cachedBodyIds(): List<String> = synchronized(lock) { cache.bodyIds() }

    companion object {
        const val SKEW_LIMIT_MS = 120_000L
    }
}
