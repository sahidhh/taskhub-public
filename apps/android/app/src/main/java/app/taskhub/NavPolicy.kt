package app.taskhub

/** What the WebView does with a navigation request. */
sealed class NavDecision {
    /** Load it inside the WebView (bundled assets only). */
    object Allow : NavDecision()

    /** Do not load it. Pass the `https:` URL to the system (external browser). */
    data class OpenExternal(val url: String) : NavDecision()

    /** Drop it. */
    object Block : NavDecision()
}

/**
 * Navigation policy for the WebView. The page holds the `Android` JS bridge, so it must never show remote content.
 * Pure Kotlin: no Android runtime needed.
 *
 * - `file:///android_asset/...` loads in the WebView. Any `..`, `%`, backslash, or `@` in it is blocked.
 * - `https://host/...` goes to the external browser.
 * - Everything else is blocked: `http:`, `javascript:`, `intent:`, `content:`, `data:`, other `file:` paths,
 *   scheme-relative `//host`, relative URLs, and any URL with whitespace or control characters.
 * - The scheme is case-insensitive (`FILE:` equals `file:`). The rest of the URL is checked as written.
 */
object NavPolicy {
    private const val ASSET_PREFIX = "file:///android_asset/"
    private val SCHEME = Regex("^([A-Za-z][A-Za-z0-9+.-]*):")

    fun decide(raw: String?): NavDecision {
        if (raw.isNullOrEmpty()) return NavDecision.Block
        if (raw.any { it <= ' ' || it == '\u007f' }) return NavDecision.Block
        val scheme = SCHEME.find(raw)?.groupValues?.get(1)?.lowercase() ?: return NavDecision.Block
        val rest = raw.substring(scheme.length + 1)
        return when (scheme) {
            "file" -> if (isAsset(rest)) NavDecision.Allow else NavDecision.Block
            "https" -> {
                val authority = rest.removePrefix("//").takeIf { rest.startsWith("//") }
                    ?.substringBefore('/')?.substringBefore('?')?.substringBefore('#')
                if (authority.isNullOrEmpty() || '@' in authority || '\\' in raw) NavDecision.Block
                else NavDecision.OpenExternal("https:$rest")
            }
            else -> NavDecision.Block
        }
    }

    private fun isAsset(rest: String): Boolean {
        val url = "file:$rest"
        if (!url.startsWith(ASSET_PREFIX) || url.length == ASSET_PREFIX.length) return false
        val tail = url.substring(ASSET_PREFIX.length)
        return !tail.contains("..") && !tail.contains('%') && !tail.contains('\\') && !tail.contains('@')
    }
}
