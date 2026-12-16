package app.taskhub

import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.security.KeyStore
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Where the device token lives. Tests use a fake; the app uses [KeystoreTokenStore]. */
interface TokenStore {
    fun load(): String?
    fun save(token: String)
    fun clear()
}

/**
 * AES-256-GCM with the key from [key]. Output = base64(iv + ciphertext + tag).
 * Split from the Keystore code so a JVM test can run it with a software key.
 */
class AesGcmBox(private val key: () -> SecretKey) {
    fun encrypt(plain: String): String {
        val c = Cipher.getInstance(ALGO)
        c.init(Cipher.ENCRYPT_MODE, key())
        val ct = c.doFinal(plain.toByteArray(Charsets.UTF_8))
        return Base64.getEncoder().encodeToString(c.iv + ct)
    }

    /** Null when the text is damaged or the key changed. */
    fun decrypt(boxed: String): String? = try {
        val raw = Base64.getDecoder().decode(boxed)
        val c = Cipher.getInstance(ALGO)
        c.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(TAG_BITS, raw, 0, IV_BYTES))
        String(c.doFinal(raw, IV_BYTES, raw.size - IV_BYTES), Charsets.UTF_8)
    } catch (e: Exception) { null }

    private companion object {
        const val ALGO = "AES/GCM/NoPadding"
        const val IV_BYTES = 12
        const val TAG_BITS = 128
    }
}

/** Token encrypted with a non-exportable Android Keystore AES key, stored in app prefs. */
class KeystoreTokenStore(private val prefs: SharedPreferences) : TokenStore {
    private val box = AesGcmBox(::keystoreKey)

    override fun load(): String? = prefs.getString(PREF_KEY, null)?.let(box::decrypt)

    override fun save(token: String) {
        prefs.edit().putString(PREF_KEY, box.encrypt(token)).apply()
    }

    override fun clear() {
        prefs.edit().remove(PREF_KEY).apply()
    }

    private fun keystoreKey(): SecretKey {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        gen.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
        )
        return gen.generateKey()
    }

    private companion object {
        const val ALIAS = "taskhub_token"
        const val PREF_KEY = "hub_token_enc"
    }
}
