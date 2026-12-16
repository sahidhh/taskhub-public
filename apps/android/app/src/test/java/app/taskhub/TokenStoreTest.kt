package app.taskhub

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.UUID
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

/** In-memory [TokenStore] for tests. */
class FakeTokenStore : TokenStore {
    private var t: String? = null
    override fun load() = t
    override fun save(token: String) { t = token }
    override fun clear() { t = null }
}

class TokenStoreTest {
    private fun newKey(): SecretKey = KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()
    private fun throwaway() = "test-" + UUID.randomUUID().toString().replace("-", "")

    // TokenStore round-trips (interface fake)
    @Test
    fun fakeStoreRoundTrips() {
        val s: TokenStore = FakeTokenStore()
        assertNull(s.load())
        val t = throwaway()
        s.save(t)
        assertEquals(t, s.load())
        val t2 = throwaway()
        s.save(t2)
        assertEquals(t2, s.load())
        s.clear()
        assertNull(s.load())
    }

    // The real store's crypto, with a software key instead of the Keystore key.
    @Test
    fun aesBoxRoundTripsAndHidesPlaintext() {
        val key = newKey()
        val box = AesGcmBox { key }
        val t = throwaway()
        val boxed = box.encrypt(t)
        assertTrue(!boxed.contains(t))
        assertEquals(t, box.decrypt(boxed))
    }

    @Test
    fun aesBoxUsesFreshIvEachTime() {
        val box = AesGcmBox(newKey().let { k -> { k } })
        val t = throwaway()
        assertNotEquals(box.encrypt(t), box.encrypt(t))
    }

    @Test
    fun aesBoxRejectsTamperedWrongKeyAndJunk() {
        val box = AesGcmBox(newKey().let { k -> { k } })
        val boxed = box.encrypt(throwaway())
        val raw = java.util.Base64.getDecoder().decode(boxed)
        raw[raw.size - 1] = (raw[raw.size - 1].toInt() xor 1).toByte()
        assertNull(box.decrypt(java.util.Base64.getEncoder().encodeToString(raw)))
        assertNull(AesGcmBox(newKey().let { k -> { k } }).decrypt(boxed))
        assertNull(box.decrypt("not base64 !!"))
        assertNull(box.decrypt(""))
    }
}
