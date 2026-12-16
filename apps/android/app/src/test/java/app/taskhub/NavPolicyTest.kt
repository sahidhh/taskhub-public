package app.taskhub

import org.junit.Assert.assertEquals
import org.junit.Test

class NavPolicyTest {
    private fun d(u: String?) = NavPolicy.decide(u)

    @Test fun `bundled assets load in the WebView`() {
        assertEquals(NavDecision.Allow, d("file:///android_asset/index.html"))
        assertEquals(NavDecision.Allow, d("file:///android_asset/index.html#board"))
        assertEquals(NavDecision.Allow, d("file:///android_asset/app.js?v=2"))
    }

    @Test fun `https opens externally with the same url`() {
        assertEquals(NavDecision.OpenExternal("https://example.com/a?b=1#c"), d("https://example.com/a?b=1#c"))
        assertEquals(NavDecision.OpenExternal("https://example.com"), d("https://example.com"))
    }

    @Test fun `uppercase scheme is read as lowercase`() {
        assertEquals(NavDecision.Allow, d("FILE:///android_asset/index.html"))
        assertEquals(NavDecision.OpenExternal("https://Example.com/X"), d("HTTPS://Example.com/X"))
        assertEquals(NavDecision.Block, d("JAVASCRIPT:alert(1)"))
        assertEquals(NavDecision.Block, d("HtTp://example.com"))
    }

    @Test fun `other schemes are blocked`() {
        for (u in listOf(
            "http://example.com", "javascript:Android.x()", "intent://scan/#Intent;scheme=zxing;end",
            "content://com.android.providers.media/x", "data:text/html,<script>1</script>",
            "file:///data/data/app.taskhub.mobile/shared_prefs/x.xml", "file:///sdcard/x.html", "file://android_asset/index.html",
            "file:///android_asset", "file:///android_asset/", "ftp://example.com", "about:blank", "blob:https://example.com/x",
        )) assertEquals(u, NavDecision.Block, d(u))
    }

    @Test fun `asset path tricks are blocked`() {
        for (u in listOf(
            "FILE:///android_asset/../x", "file:///android_asset/../../data/x", "file:///android_asset/a/../index.html",
            "file:///android_asset@evil", "file:///android_asset@evil/index.html", "file:///android_asset/%2e%2e/x",
            "file:///android_asset/..%2fx", "file:///android_asset\\..\\x", "file:///android_assets/index.html",
            "file:///android_asset/x@evil.test/",
        )) assertEquals(u, NavDecision.Block, d(u))
    }

    @Test fun `whitespace and control characters are blocked`() {
        for (u in listOf(
            " https://example.com", "https://example.com ", "https://exa mple.com", "\thttps://example.com",
            "https://example.com\n", "java\nscript:alert(1)", " file:///android_asset/index.html", "file:///android_asset/in dex.html",
            "https://example.com/\u0000", "\u0001https://example.com",
        )) assertEquals(u.replace("\n", "\\n"), NavDecision.Block, d(u))
    }

    @Test fun `scheme-relative, relative, and empty urls are blocked`() {
        for (u in listOf("//example.com", "//example.com/x", "/android_asset/index.html", "index.html", "", "?x=1", "#x")) {
            assertEquals(u, NavDecision.Block, d(u))
        }
        assertEquals(NavDecision.Block, d(null))
    }

    @Test fun `https needs a plain host`() {
        for (u in listOf("https:", "https:/", "https://", "https:///x", "https://user@example.com", "https://example.com@evil.test", "https:example.com", "https:\\\\example.com")) {
            assertEquals(u, NavDecision.Block, d(u))
        }
    }
}
