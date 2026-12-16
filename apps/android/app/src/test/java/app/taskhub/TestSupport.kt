package app.taskhub

import java.time.ZoneId
import java.time.ZoneOffset

/** Test helpers shared by HubSyncTest and the outbox tests (lifted from HubSyncTest). */
class FakeClock(var now: Long = 1_700_000_000_000L, override val zone: ZoneId = ZoneOffset.UTC) : Clock {
    override fun nowMs() = now
}

/** In-memory [CacheFile]. [writes] counts writes. */
class MemFile(var text: String? = null) : CacheFile {
    var writes = 0
    override fun read() = text
    override fun write(text: String) { this.text = text; writes++ }
}

/** Seeded ids that rise with each call: valid 26-character ULID shape, so Validate accepts them. */
class SeqIds(private val prefix: String = "01HTEST") : IdSource {
    private var n = 0
    override fun newId(): String = prefix + "%019d".format(++n)
}
