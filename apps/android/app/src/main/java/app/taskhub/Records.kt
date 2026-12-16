package app.taskhub

import org.json.JSONArray
import org.json.JSONObject

/**
 * Sections from the hub and the read-only devices list. Sections are cached in [file] under the hub key,
 * so the page keeps its icons and colors offline; an empty or foreign cache gives an empty list (the page then uses KNOWN).
 */
class HubRecords(
    private val source: HubSource,
    private val file: CacheFile,
    private val hubKey: () -> String?,
    private val projectsFile: CacheFile? = null,
) {
    private val lock = Any()

    /** GET /v1/sections into the cache. Returns true when the cache now holds a hub list. A failed call keeps the old cache. */
    fun refresh(): Boolean {
        val key = hubKey() ?: return false
        val r = source.get("/v1/sections")
        val list = (r as? HubResult.Ok)?.body?.optJSONArray("sections") ?: return false
        synchronized(lock) {
            try { file.write(JSONObject().put("hub", key).put("sections", list).toString()) } catch (e: Exception) { /* cache is a copy */ }
        }
        return true
    }

    /** The cached hub sections (hub order), or an empty array when none are cached for this hub. */
    fun sections(): JSONArray = synchronized(lock) {
        val key = hubKey() ?: return JSONArray()
        try {
            val o = JSONObject(file.read() ?: return JSONArray())
            if (o.optString("hub") == key) o.optJSONArray("sections") ?: JSONArray() else JSONArray()
        } catch (e: Exception) { JSONArray() }
    }

    /** GET /v1/projects into [projectsFile], keeping only id, label, default_runner, runners, limits.runs_per_day. */
    fun refreshProjects(): Boolean {
        val pf = projectsFile ?: return false
        val key = hubKey() ?: return false
        val r = source.get("/v1/projects")
        val list = (r as? HubResult.Ok)?.body?.optJSONArray("projects") ?: return false
        val out = JSONArray()
        for (i in 0 until list.length()) {
            val src = list.optJSONObject(i) ?: continue
            val id = src.optString("id")
            if (id.isEmpty()) continue
            val p = JSONObject().put("id", id)
            if (src.has("label") && !src.isNull("label")) p.put("label", src.optString("label"))
            if (src.has("default_runner") && !src.isNull("default_runner")) p.put("default_runner", src.optString("default_runner"))
            val rc = src.optJSONObject("runner_config")
            val runners = JSONArray()
            if (rc != null) {
                val keys = rc.keys()
                val sorted = ArrayList<String>()
                while (keys.hasNext()) sorted.add(keys.next())
                sorted.sort()
                for (k in sorted) runners.put(k)
            }
            p.put("runners", runners)
            val lim = src.optJSONObject("limits")
            if (lim != null && lim.has("runs_per_day") && !lim.isNull("runs_per_day")) {
                p.put("limits", JSONObject().put("runs_per_day", lim.optInt("runs_per_day")))
            }
            out.put(p)
        }
        synchronized(lock) {
            try { pf.write(JSONObject().put("hub", key).put("projects", out).toString()) } catch (e: Exception) { /* cache is a copy */ }
        }
        return true
    }

    /** The cached hub projects (sanitised), or an empty array when none are cached for this hub. */
    fun projects(): JSONArray = synchronized(lock) {
        val pf = projectsFile ?: return JSONArray()
        val key = hubKey() ?: return JSONArray()
        try {
            val o = JSONObject(pf.read() ?: return JSONArray())
            if (o.optString("hub") == key) o.optJSONArray("projects") ?: JSONArray() else JSONArray()
        } catch (e: Exception) { JSONArray() }
    }

    /** Live GET /v1/devices. {ok:true, devices:[...]} or {ok:false, error}. Not cached: it needs the network. */
    fun devices(): JSONObject {
        if (hubKey() == null) return JSONObject().put("ok", false).put("error", "not_paired")
        return when (val r = source.get("/v1/devices")) {
            is HubResult.Ok -> JSONObject().put("ok", true).put("devices", r.body?.optJSONArray("devices") ?: JSONArray())
            is HubResult.Unauthorized -> JSONObject().put("ok", false).put("error", "unauthorized")
            is HubResult.UpgradeRequired -> JSONObject().put("ok", false).put("error", "upgrade_required")
            is HubResult.HttpError -> JSONObject().put("ok", false).put("error", r.code ?: "http_${r.status}")
            is HubResult.Network -> JSONObject().put("ok", false).put("error", "offline")
        }
    }
}

/** "Revoke this device": DELETE /v1/devices/self, then the token is cleared so the app shows pairing. */
class SelfRevoke(
    private val delete: (String) -> HubResult,
    private val store: TokenStore,
) {
    /** {ok:true} once the token is gone. A 401 means the hub already rejects it, so it is cleared too. Any other failure keeps the token. */
    fun revoke(): JSONObject = when (val r = delete("/v1/devices/self")) {
        is HubResult.Ok, is HubResult.Unauthorized -> { store.clear(); JSONObject().put("ok", true) }
        is HubResult.UpgradeRequired -> JSONObject().put("ok", false).put("error", "upgrade_required")
        is HubResult.HttpError -> JSONObject().put("ok", false).put("error", r.code ?: "http_${r.status}")
        is HubResult.Network -> JSONObject().put("ok", false).put("error", "offline")
    }

    /** Clear the local token without calling the hub (offline unpair fallback). */
    fun revokeLocal(): JSONObject {
        store.clear()
        return JSONObject().put("ok", true).put("local", true)
    }
}
