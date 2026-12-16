package app.taskhub

import android.app.Activity
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.drawable.ColorDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.HapticFeedbackConstants
import android.view.View
import android.view.accessibility.AccessibilityNodeInfo
import android.webkit.JavascriptInterface
import android.webkit.WebView
import android.webkit.WebViewClient
import android.webkit.WebSettings
import org.json.JSONObject

class MainActivity : Activity() {
    private lateinit var web: WebView
    private val hubPrefs by lazy { getSharedPreferences("taskhub_prefs", MODE_PRIVATE) }
    private val store: TokenStore by lazy { KeystoreTokenStore(hubPrefs) }
    private val io = java.util.concurrent.Executors.newSingleThreadExecutor()
    private val runIo = java.util.concurrent.Executors.newSingleThreadExecutor()
    private val hubUrl get() = hubPrefs.getString("hub_url", null)
    private val version: String get() = try { packageManager.getPackageInfo(packageName, 0).versionName ?: "0" } catch (e: Exception) { "0" }
    private val sync by lazy {
        HubSync(
            source = { path -> hubUrl?.let { HubClient(it, { store.load() }, version).get(path, true) } ?: HubResult.Unauthorized },
            file = FileCacheFile(java.io.File(filesDir, "hub-cache.json")),
            clock = SystemClock,
            hubKey = { hubUrl?.takeIf { store.load() != null } },
        )
    }
    private val outbox by lazy {
        Outbox(
            file = FileCacheFile(java.io.File(filesDir, "hub-outbox.json")),
            clock = SystemClock,
            ids = UlidSource(SystemClock),
            sink = { path, body -> hubUrl?.let { HubClient(it, { store.load() }, version).post(path, body) } ?: HubResult.Unauthorized },
            hubKey = { hubUrl?.takeIf { store.load() != null } },
        )
    }
    private val records by lazy {
        HubRecords(
            source = { path -> hubUrl?.let { HubClient(it, { store.load() }, version).get(path, true) } ?: HubResult.Unauthorized },
            file = FileCacheFile(java.io.File(filesDir, "hub-sections.json")),
            hubKey = { hubUrl?.takeIf { store.load() != null } },
            projectsFile = FileCacheFile(java.io.File(filesDir, "hub-projects.json")),
        )
    }
    private val selfRevoke by lazy {
        SelfRevoke({ path -> hubUrl?.let { HubClient(it, { store.load() }, version).delete(path) } ?: HubResult.Unauthorized }, store)
    }
    private val runs by lazy {
        Runs(
            source = { path -> hubUrl?.let { HubClient(it, { store.load() }, version).get(path, true) } ?: HubResult.Unauthorized },
            sink = { path, body -> hubUrl?.let { HubClient(it, { store.load() }, version).post(path, body) } ?: HubResult.Unauthorized },
            ids = UlidSource(SystemClock),
            paired = ::paired,
        )
    }
    private fun paired() = hubUrl != null && store.load() != null
    private var sat = 0f
    private var sab = 0f

    private val night get() = resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK == Configuration.UI_MODE_NIGHT_YES

    /** Material You tonal palettes (Android 12+) as hex strings; the page maps them to M3 roles. */
    private fun palette(): JSONObject {
        val o = JSONObject().put("night", night).put("sat", sat.toDouble()).put("sab", sab.toDouble())
        if (Build.VERSION.SDK_INT >= 31) {
            val tones = intArrayOf(0, 10, 50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 1000)
            for ((key, res) in listOf("a1" to "accent1", "a2" to "accent2", "a3" to "accent3", "n1" to "neutral1", "n2" to "neutral2")) {
                val m = JSONObject()
                for (t in tones) {
                    val id = resources.getIdentifier("system_${res}_$t", "color", "android")
                    if (id != 0) m.put(t.toString(), "#%06X".format(getColor(id) and 0xFFFFFF))
                }
                o.put(key, m)
            }
        }
        return o
    }

    private inner class ThemeBridge {
        @JavascriptInterface fun palette(): String = palette().toString()
    }

    private fun pushInsets() = web.evaluateJavascript("window.setInsets&&setInsets($sat,$sab)", null)

    @Suppress("DEPRECATION")
    private fun edgeToEdge() {
        window.statusBarColor = Color.TRANSPARENT
        window.navigationBarColor = Color.TRANSPARENT
        var f = View.SYSTEM_UI_FLAG_LAYOUT_STABLE or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
        if (!night) {
            f = f or View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
            if (Build.VERSION.SDK_INT >= 26) f = f or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR
        }
        window.decorView.systemUiVisibility = f
        val bg = if (Build.VERSION.SDK_INT >= 31) {
            getColor(resources.getIdentifier(if (night) "system_neutral1_900" else "system_neutral1_10", "color", "android"))
        } else if (night) Color.parseColor("#141218") else Color.parseColor("#FEF7FF")
        window.setBackgroundDrawable(ColorDrawable(bg))
    }

    /** Open an https URL in the system browser. Anything else is ignored. */
    private fun openExternal(url: String) {
        try {
            val u = Uri.parse(url)
            if (u.scheme == "https" && !u.host.isNullOrEmpty()) startActivity(Intent(Intent.ACTION_VIEW, u))
        } catch (_: Exception) { /* ignore malformed URLs and missing browsers */ }
    }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        edgeToEdge()
        // Insets reach the page as CSS vars (--sat/--sab, dp). Listener sits on the decor view: the WebView itself never sees them in edge-to-edge.
        fun dimen(n: String) = resources.getIdentifier(n, "dimen", "android").let { if (it != 0) resources.getDimension(it) / resources.displayMetrics.density else 0f }
        sat = dimen("status_bar_height"); sab = dimen("navigation_bar_height")
        window.decorView.setOnApplyWindowInsetsListener { v, i ->
            val d = resources.displayMetrics.density
            @Suppress("DEPRECATION") run { sat = i.systemWindowInsetTop / d; sab = i.systemWindowInsetBottom / d }
            if (::web.isInitialized) pushInsets()
            v.onApplyWindowInsets(i)
        }
        if (applicationInfo.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE != 0) {
            WebView.setWebContentsDebuggingEnabled(true)
        }
        web = WebView(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            @Suppress("DEPRECATION") run {
                settings.allowFileAccessFromFileURLs = false
                settings.allowUniversalAccessFromFileURLs = false
            }
            settings.safeBrowsingEnabled = true
            settings.cacheMode = WebSettings.LOAD_NO_CACHE
            webViewClient = object : WebViewClient() {
                override fun onPageFinished(v: WebView, url: String) { pushInsets(); window.decorView.requestApplyInsets() }

                // The page holds the Android bridge: only bundled assets may load here. https links go to the system.
                override fun shouldOverrideUrlLoading(v: WebView, request: android.webkit.WebResourceRequest): Boolean =
                    navigate(request.url.toString())

                @Suppress("OVERRIDE_DEPRECATION", "DEPRECATION")
                override fun shouldOverrideUrlLoading(v: WebView, url: String): Boolean = navigate(url)

                // The renderer died: drop the dead view and start a fresh one.
                override fun onRenderProcessGone(v: WebView, detail: android.webkit.RenderProcessGoneDetail): Boolean {
                    runOnUiThread { recreate() }
                    return true
                }

                private fun navigate(url: String): Boolean {
                    when (val d = NavPolicy.decide(url)) {
                        is NavDecision.Allow -> return false
                        is NavDecision.OpenExternal -> openExternal(d.url)
                        is NavDecision.Block -> {}
                    }
                    return true
                }
            }
            addJavascriptInterface(
                TaskBridge(
                    sync = sync,
                    outbox = outbox,
                    records = records,
                    selfRevoke = selfRevoke,
                    runs = runs,
                    paired = ::paired,
                    openPair = { startActivity(Intent(this@MainActivity, PairActivity::class.java)) },
                    io = io,
                    runIo = runIo,
                    haptic = { web.post { web.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS) } },
                    openLink = ::openExternal,
                    post = { js -> runOnUiThread { evaluateJavascript(js, null) } },
                ),
                "Android",
            )
            addJavascriptInterface(ThemeBridge(), "Theme")
            accessibilityDelegate = object : View.AccessibilityDelegate() {
                override fun onInitializeAccessibilityNodeInfo(host: View, info: AccessibilityNodeInfo) {
                    super.onInitializeAccessibilityNodeInfo(host, info)
                    info.addAction(AccessibilityNodeInfo.AccessibilityAction(ACTION_SECTIONS_ID, "Sections and filter"))
                }

                override fun performAccessibilityAction(host: View, action: Int, args: Bundle?): Boolean {
                    if (action == ACTION_SECTIONS_ID) {
                        evaluateJavascript("window.openSections&&openSections()", null)
                        return true
                    }
                    return super.performAccessibilityAction(host, action, args)
                }
            }
            loadUrl("file:///android_asset/index.html")
        }
        setContentView(web)
    }

    /** Back from pairing or the home screen: the page reloads the list and syncs at once. No timers run while paused. */
    override fun onResume() {
        super.onResume()
        if (::web.isInitialized) { web.onResume(); web.evaluateJavascript("window.onResume&&onResume()", null) }
    }

    override fun onPause() {
        if (::web.isInitialized) web.onPause()
        super.onPause()
    }

    /** System Back closes the detail sheet (web history) before leaving the app. */
    @Deprecated("Deprecated in Java")
    override fun onBackPressed() = if (web.canGoBack()) web.goBack() else super.onBackPressed()

    companion object {
        private const val ACTION_SECTIONS_ID = 0x54460001
    }
}
