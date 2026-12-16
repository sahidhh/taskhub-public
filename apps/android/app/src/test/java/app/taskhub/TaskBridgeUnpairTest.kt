package app.taskhub

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class TaskBridgeUnpairTest {
    @Test
    fun selfRevokeLocalClearsStoreWithoutNetwork() {
        val store = FakeTokenStore().apply { save("tok-123") }
        var deleteCalls = 0
        val revoke = SelfRevoke({ deleteCalls++; HubResult.Network("Offline") }, store)
        val res = revoke.revokeLocal()
        assertTrue(res.optBoolean("ok"))
        assertTrue(res.optBoolean("local"))
        assertNull(store.load())
        assertEquals(0, deleteCalls)
    }

    @Test
    fun unpairLocalClearsTokenAndPostsOnRevoked() {
        val io = Executors.newSingleThreadExecutor()
        val runIo = Executors.newSingleThreadExecutor()
        try {
            val store = FakeTokenStore().apply { save("tok-456") }
            val sync = HubSync({ HubResult.Unauthorized }, MemFile(), FakeClock(), { null })
            val outbox = Outbox(MemFile(), FakeClock(), SeqIds(), { _, _ -> HubResult.Unauthorized }, { null })
            val records = HubRecords({ HubResult.Unauthorized }, MemFile(), { null }, MemFile())
            val revoke = SelfRevoke({ HubResult.Network("Offline") }, store)
            val runs = Runs({ HubResult.Unauthorized }, { _, _ -> HubResult.Unauthorized }, SeqIds(), { false })
            val posted = ArrayList<String>()
            val latch = CountDownLatch(1)
            var openedPair = 0
            val bridge = TaskBridge(
                sync = sync,
                outbox = outbox,
                records = records,
                selfRevoke = revoke,
                runs = runs,
                paired = { store.load() != null },
                openPair = { openedPair++ },
                io = io,
                runIo = runIo,
                post = { js -> posted.add(js); latch.countDown() },
            )

            bridge.unpairLocal()
            assertTrue(latch.await(2, TimeUnit.SECONDS))
            assertNull(store.load())
            assertEquals(1, posted.size)
            assertTrue(posted[0].startsWith("window.onRevoked&&onRevoked("))
            val json = JSONObject(posted[0].removePrefix("window.onRevoked&&onRevoked(").removeSuffix(")"))
            assertTrue(json.optBoolean("ok"))
            assertTrue(json.optBoolean("local"))

            bridge.openPair()
            assertEquals(1, openedPair)
        } finally {
            io.shutdownNow()
            runIo.shutdownNow()
        }
    }
}
