package app.taskhub

import android.app.Activity
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning
import java.util.concurrent.Executors

/**
 * Pairs the app with the hub: hub address, then a device token from the QR that `th device add` prints
 * (Google code scanner, no camera permission) or pasted by hand. The token goes straight to the Keystore store.
 */
class PairActivity : Activity() {
    private val prefs by lazy { getSharedPreferences("taskhub_prefs", MODE_PRIVATE) }
    private val store: TokenStore by lazy { KeystoreTokenStore(prefs) }
    private val io = Executors.newSingleThreadExecutor()

    private lateinit var url: EditText
    private lateinit var token: EditText
    private lateinit var status: TextView
    private lateinit var statusBox: LinearLayout
    private lateinit var saveBtn: Button
    private lateinit var checkBtn: Button
    private lateinit var unpairBtn: Button
    private lateinit var offlineBox: LinearLayout
    private lateinit var clearUrlBtn: Button
    private lateinit var toggleTokenBtn: Button
    private lateinit var pal: Palette
    private var tokenVisible = false

    private val version: String
        get() = try { packageManager.getPackageInfo(packageName, 0).versionName ?: "0" } catch (_: Exception) { "0" }

    private enum class StatusKind { NOT_PAIRED, CHECKING, PAIRED, UNAUTHORIZED, OFFLINE }

    private data class Palette(
        val surface: Int,
        val container: Int,
        val containerHigh: Int,
        val containerHighest: Int,
        val onSurface: Int,
        val onVariant: Int,
        val primary: Int,
        val onPrimary: Int,
        val secondaryC: Int,
        val onSecondaryC: Int,
        val outline: Int,
        val error: Int,
        val errorC: Int,
        val onErrorC: Int,
        val warnC: Int,
        val onWarnC: Int,
    )

    private fun palette(dark: Boolean): Palette = if (dark) {
        Palette(
            surface = Color.parseColor("#141218"),
            container = Color.parseColor("#211F26"),
            containerHigh = Color.parseColor("#2B2930"),
            containerHighest = Color.parseColor("#36343B"),
            onSurface = Color.parseColor("#E6E0E9"),
            onVariant = Color.parseColor("#CAC4D0"),
            primary = Color.parseColor("#D0BCFF"),
            onPrimary = Color.parseColor("#381E72"),
            secondaryC = Color.parseColor("#4A4458"),
            onSecondaryC = Color.parseColor("#E8DEF8"),
            outline = Color.parseColor("#938F99"),
            error = Color.parseColor("#F2B8B5"),
            errorC = Color.parseColor("#8C1D18"),
            onErrorC = Color.parseColor("#F9DEDC"),
            warnC = Color.parseColor("#5C4100"),
            onWarnC = Color.parseColor("#FFDDB3"),
        )
    } else {
        Palette(
            surface = Color.parseColor("#FEF7FF"),
            container = Color.parseColor("#F3EDF7"),
            containerHigh = Color.parseColor("#ECE6F0"),
            containerHighest = Color.parseColor("#E6E0E9"),
            onSurface = Color.parseColor("#1D1B20"),
            onVariant = Color.parseColor("#49454F"),
            primary = Color.parseColor("#6750A4"),
            onPrimary = Color.parseColor("#FFFFFF"),
            secondaryC = Color.parseColor("#E8DEF8"),
            onSecondaryC = Color.parseColor("#1D192B"),
            outline = Color.parseColor("#79747E"),
            error = Color.parseColor("#B3261E"),
            errorC = Color.parseColor("#F9DEDC"),
            onErrorC = Color.parseColor("#410E0B"),
            warnC = Color.parseColor("#FFDDB3"),
            onWarnC = Color.parseColor("#2A1800"),
        )
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private fun pillBg(fill: Int, strokeColor: Int = Color.TRANSPARENT, strokeDp: Int = 0, radiusDp: Int = 24) =
        GradientDrawable().apply {
            setColor(fill)
            cornerRadius = dp(radiusDp).toFloat()
            if (strokeDp > 0) setStroke(dp(strokeDp), strokeColor)
        }

    @Suppress("DEPRECATION")
    private fun applyWindowColors(dark: Boolean) {
        window.statusBarColor = pal.surface
        window.navigationBarColor = pal.surface
        window.setBackgroundDrawable(ColorDrawable(pal.surface))
        if (!dark) {
            var flags = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
            if (Build.VERSION.SDK_INT >= 26) flags = flags or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR
            window.decorView.systemUiVisibility = flags
        }
    }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        val isDark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES
        pal = palette(isDark)
        applyWindowColors(isDark)

        val sansMedium = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        val existingUrl = prefs.getString(PREF_URL, "").orEmpty()
        val isPairedOrHasUrl = store.load() != null || existingUrl.isNotEmpty()

        val backBtn = Button(this).apply {
            text = "←"
            contentDescription = "Back"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            setTextColor(pal.onSurface)
            background = pillBg(Color.TRANSPARENT, radiusDp = 24)
            isAllCaps = false
            minimumWidth = dp(48)
            minimumHeight = dp(48)
            visibility = if (isPairedOrHasUrl) View.VISIBLE else View.GONE
            setOnClickListener { finish() }
        }

        val titleBlock = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(context).apply {
                text = "Pair with hub"
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f)
                setTextColor(pal.onSurface)
                typeface = Typeface.DEFAULT
            })
            addView(TextView(context).apply {
                text = "Connect this phone to your taskhub server."
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setTextColor(pal.onVariant)
                setPadding(0, dp(2), 0, 0)
            })
        }

        val headerRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            minimumHeight = dp(56)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(16)
            }
            addView(backBtn, LinearLayout.LayoutParams(dp(48), dp(48)).apply { marginEnd = dp(4) })
            addView(titleBlock, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }

        status = TextView(this).apply {
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setLineSpacing(dp(2).toFloat(), 1f)
        }
        statusBox = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(14))
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(16)
            }
            addView(status)
        }

        fun fieldLabel(t: String, topDp: Int) = TextView(this).apply {
            text = t
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onVariant)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                topMargin = dp(topDp)
                bottomMargin = dp(6)
            }
        }

        url = EditText(this).apply {
            hint = "https://hub.example.workers.dev"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_NEXT
            isSingleLine = true
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTextColor(pal.onSurface)
            setHintTextColor(pal.onVariant)
            background = null
            setPadding(dp(16), dp(12), dp(8), dp(12))
            setText(existingUrl)
        }
        clearUrlBtn = Button(this).apply {
            text = "✕"
            contentDescription = "Clear hub address"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTextColor(pal.onVariant)
            background = null
            isAllCaps = false
            visibility = if (url.text.isNotEmpty()) View.VISIBLE else View.GONE
            setOnClickListener {
                url.setText("")
                url.requestFocus()
            }
        }
        url.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                clearUrlBtn.visibility = if (s.isNullOrEmpty()) View.GONE else View.VISIBLE
            }
        })
        val urlRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            minimumHeight = dp(48)
            background = pillBg(pal.surface, pal.outline, strokeDp = 1, radiusDp = 8)
            addView(url, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(clearUrlBtn, LinearLayout.LayoutParams(dp(48), dp(48)))
        }

        val httpsChip = Button(this).apply {
            text = "https://"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onSurface)
            background = pillBg(pal.containerHighest, radiusDp = 8)
            isAllCaps = false
            minimumHeight = dp(48)
            setPadding(dp(14), 0, dp(14), 0)
            setOnClickListener {
                val cur = url.text.toString().trim()
                val next = when {
                    cur.isEmpty() -> "https://"
                    cur.startsWith("http://") -> "https://" + cur.removePrefix("http://")
                    cur.startsWith("https://") -> cur
                    else -> "https://$cur"
                }
                url.setText(next)
                url.setSelection(next.length)
                url.requestFocus()
            }
        }
        val chipsRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                topMargin = dp(8)
            }
            addView(httpsChip, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(48)))
        }

        token = EditText(this).apply {
            hint = "Paste device token"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            imeOptions = EditorInfo.IME_ACTION_DONE
            isSingleLine = true
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            setTextColor(pal.onSurface)
            setHintTextColor(pal.onVariant)
            background = null
            setPadding(dp(16), dp(12), dp(8), dp(12))
        }
        toggleTokenBtn = Button(this).apply {
            text = "Show"
            contentDescription = "Show token"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            typeface = sansMedium
            setTextColor(pal.primary)
            background = null
            isAllCaps = false
            minimumWidth = dp(48)
            minimumHeight = dp(48)
            setPadding(dp(8), 0, dp(8), 0)
            setOnClickListener {
                tokenVisible = !tokenVisible
                val selStart = token.selectionStart
                val selEnd = token.selectionEnd
                token.inputType = InputType.TYPE_CLASS_TEXT or if (tokenVisible) {
                    InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
                } else {
                    InputType.TYPE_TEXT_VARIATION_PASSWORD
                }
                if (selStart >= 0 && selEnd >= 0) token.setSelection(selStart, selEnd)
                text = if (tokenVisible) "Hide" else "Show"
                contentDescription = if (tokenVisible) "Hide token" else "Show token"
            }
        }
        val tokenRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            minimumHeight = dp(48)
            background = pillBg(pal.surface, pal.outline, strokeDp = 1, radiusDp = 8)
            addView(token, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(toggleTokenBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(48)))
        }

        val scanBtn = Button(this).apply {
            text = "Scan QR code"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onSecondaryC)
            background = pillBg(pal.secondaryC, radiusDp = 24)
            isAllCaps = false
            minimumHeight = dp(48)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)).apply {
                topMargin = dp(12)
            }
            setOnClickListener { scan() }
        }

        saveBtn = Button(this).apply {
            text = "Save and check"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onPrimary)
            background = pillBg(pal.primary, radiusDp = 24)
            isAllCaps = false
            minimumHeight = dp(48)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)).apply {
                topMargin = dp(12)
            }
            setOnClickListener { save() }
        }

        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = pillBg(pal.container, radiusDp = 16)
            setPadding(dp(16), dp(16), dp(16), dp(16))
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(16)
            }
            addView(fieldLabel("Hub address", 0))
            addView(urlRow)
            addView(chipsRow)
            addView(fieldLabel("Device token", 16))
            addView(tokenRow)
            addView(scanBtn)
            addView(saveBtn)
        }

        checkBtn = Button(this).apply {
            text = "Check connection"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onSurface)
            background = pillBg(Color.TRANSPARENT, pal.outline, strokeDp = 1, radiusDp = 24)
            isAllCaps = false
            minimumHeight = dp(48)
            setOnClickListener { check() }
        }

        unpairBtn = Button(this).apply {
            text = "Unpair"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.error)
            background = pillBg(Color.TRANSPARENT, pal.error, strokeDp = 1, radiusDp = 24)
            isAllCaps = false
            minimumHeight = dp(48)
            visibility = if (store.load() != null) View.VISIBLE else View.GONE
            setOnClickListener { unpair() }
        }

        val secondaryRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                bottomMargin = dp(12)
            }
            addView(checkBtn, LinearLayout.LayoutParams(0, dp(48), 1f))
            addView(unpairBtn, LinearLayout.LayoutParams(0, dp(48), 1f).apply { marginStart = dp(8) })
        }

        val unpairLocalBtn = Button(this).apply {
            text = "Unpair locally"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            typeface = sansMedium
            setTextColor(pal.onErrorC)
            background = pillBg(pal.errorC, radiusDp = 24)
            isAllCaps = false
            minimumHeight = dp(48)
            setPadding(dp(20), 0, dp(20), 0)
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(48)).apply {
                topMargin = dp(8)
            }
            setOnClickListener { clearLocalPairing() }
        }

        offlineBox = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = pillBg(pal.warnC, radiusDp = 16)
            setPadding(dp(16), dp(14), dp(16), dp(14))
            visibility = View.GONE
            addView(TextView(context).apply {
                text = "Hub unreachable. Remove pairing from this phone anyway?"
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setTextColor(pal.onWarnC)
            })
            addView(unpairLocalBtn)
        }

        val colWidth = minOf(resources.displayMetrics.widthPixels, dp(560))
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(16), dp(16), dp(24))
            addView(headerRow)
            addView(statusBox)
            addView(card)
            addView(secondaryRow)
            addView(offlineBox)
        }

        val wrapper = FrameLayout(this).apply {
            addView(col, FrameLayout.LayoutParams(colWidth, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER_HORIZONTAL))
        }
        val scroll = ScrollView(this).apply {
            isFillViewport = true
            setBackgroundColor(pal.surface)
            layoutParams = ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            addView(wrapper)
        }
        scroll.setOnApplyWindowInsetsListener { v, insets ->
            @Suppress("DEPRECATION")
            val top = insets.systemWindowInsetTop
            @Suppress("DEPRECATION")
            val bottom = insets.systemWindowInsetBottom
            col.setPadding(dp(16), top + dp(8), dp(16), bottom + dp(24))
            insets
        }
        setContentView(scroll)

        if (store.load() != null) {
            check()
        } else {
            say(StatusKind.NOT_PAIRED, "Not paired · Enter hub address and device token.")
        }
    }

    override fun onDestroy() {
        io.shutdown()
        super.onDestroy()
    }

    private fun say(kind: StatusKind, message: String) = runOnUiThread {
        val (bg, fg) = when (kind) {
            StatusKind.NOT_PAIRED -> pal.containerHigh to pal.onVariant
            StatusKind.CHECKING -> pal.containerHigh to pal.onSurface
            StatusKind.PAIRED -> pal.secondaryC to pal.onSecondaryC
            StatusKind.UNAUTHORIZED -> pal.errorC to pal.onErrorC
            StatusKind.OFFLINE -> pal.warnC to pal.onWarnC
        }
        statusBox.background = pillBg(bg, radiusDp = 16)
        status.setTextColor(fg)
        status.text = message
    }

    private fun setBusy(busy: Boolean) = runOnUiThread {
        saveBtn.isEnabled = !busy
        saveBtn.alpha = if (busy) 0.38f else 1f
        checkBtn.isEnabled = !busy
        unpairBtn.isEnabled = !busy
        unpairBtn.alpha = if (busy) 0.38f else 1f
    }

    private fun scan() {
        try {
            val opts = GmsBarcodeScannerOptions.Builder().setBarcodeFormats(Barcode.FORMAT_QR_CODE).build()
            GmsBarcodeScanning.getClient(this, opts).startScan()
                .addOnSuccessListener { code ->
                    val t = code.rawValue?.let(HubConfig::cleanToken)
                    if (t == null) say(StatusKind.OFFLINE, "QR code is not a token. Paste the token instead.")
                    else {
                        token.setText(t)
                        say(StatusKind.NOT_PAIRED, "QR scanned. Tap Save and check.")
                    }
                }
                .addOnCanceledListener { say(StatusKind.NOT_PAIRED, "Scan cancelled.") }
                .addOnFailureListener { say(StatusKind.OFFLINE, "Scanner unavailable. Paste the token instead.") }
        } catch (_: Throwable) {
            say(StatusKind.OFFLINE, "Scanner unavailable. Paste the token instead.")
        }
    }

    private fun save() {
        offlineBox.visibility = View.GONE
        val u = HubConfig.normalizeUrl(url.text.toString())
        val t = HubConfig.cleanToken(token.text.toString())
        when {
            u == null -> say(StatusKind.OFFLINE, "Hub address must be https://host (http only for localhost).")
            t == null -> say(StatusKind.UNAUTHORIZED, "Token is empty or has spaces.")
            else -> {
                prefs.edit().putString(PREF_URL, u).apply()
                store.save(t)
                token.setText("") // the token is not kept in the field
                unpairBtn.visibility = View.VISIBLE
                check()
            }
        }
    }

    private fun clearLocalPairing() {
        store.clear()
        token.setText("")
        offlineBox.visibility = View.GONE
        unpairBtn.visibility = View.GONE
        say(StatusKind.NOT_PAIRED, "Not paired · Enter hub address and device token.")
    }

    private fun unpair() {
        offlineBox.visibility = View.GONE
        val u = HubConfig.normalizeUrl(prefs.getString(PREF_URL, "").orEmpty())
        if (u == null || store.load() == null) {
            clearLocalPairing()
            return
        }
        setBusy(true)
        say(StatusKind.CHECKING, "Unpairing…")
        io.execute {
            val r = HubClient(u, store::load, version).delete("/v1/devices/self")
            runOnUiThread {
                setBusy(false)
                when (r) {
                    is HubResult.Ok, HubResult.Unauthorized -> clearLocalPairing()
                    is HubResult.Network, is HubResult.HttpError, HubResult.UpgradeRequired -> {
                        offlineBox.visibility = View.VISIBLE
                        say(StatusKind.OFFLINE, "Hub unreachable (${describeShort(r)}) · You can unpair locally below.")
                    }
                }
            }
        }
    }

    private fun check() {
        offlineBox.visibility = View.GONE
        val u = HubConfig.normalizeUrl(prefs.getString(PREF_URL, "").orEmpty())
            ?: return say(StatusKind.NOT_PAIRED, "Not paired · Enter hub address and device token.")
        setBusy(true)
        say(StatusKind.CHECKING, "Checking connection…")
        io.execute {
            val client = HubClient(u, store::load, version)
            val h = client.health()
            if (h !is HubResult.Ok) {
                setBusy(false)
                val kind = if (h is HubResult.Unauthorized) StatusKind.UNAUTHORIZED else StatusKind.OFFLINE
                say(kind, "Hub unreachable (${describeShort(h)}) · Check address or network.")
                return@execute
            }
            val meta = describeHealthMeta(h)
            if (store.load() == null) {
                setBusy(false)
                say(StatusKind.NOT_PAIRED, "Hub reachable ($meta) · Enter device token to pair.")
                return@execute
            }
            val s = client.schema()
            setBusy(false)
            when (s) {
                is HubResult.Ok -> say(StatusKind.PAIRED, "Paired · token accepted ($meta)")
                HubResult.Unauthorized -> say(StatusKind.UNAUTHORIZED, "401 token rejected · Re-pair this device with a new token.")
                HubResult.UpgradeRequired -> say(StatusKind.OFFLINE, "426 update the app.")
                is HubResult.HttpError -> say(StatusKind.OFFLINE, "Hub error (${describeShort(s)}) · Check address or network.")
                is HubResult.Network -> say(StatusKind.OFFLINE, "Hub unreachable (${s.reason}) · Check address or network.")
            }
        }
    }

    private fun describeHealthMeta(r: HubResult.Ok): String = r.body?.let { b ->
        if (b.has("mode")) "schema v${b.optInt("schema_version")}, mode ${b.optString("mode")}"
        else "schema v${b.optInt("schema_version")}"
    } ?: "ok"

    private fun describeShort(r: HubResult): String = when (r) {
        is HubResult.Ok -> "ok"
        HubResult.Unauthorized -> "401 token rejected"
        HubResult.UpgradeRequired -> "426 update the app"
        is HubResult.HttpError -> "http ${r.status}${r.code?.let { " $it" }.orEmpty()}"
        is HubResult.Network -> r.reason
    }

    private companion object {
        const val PREF_URL = "hub_url"
    }
}
