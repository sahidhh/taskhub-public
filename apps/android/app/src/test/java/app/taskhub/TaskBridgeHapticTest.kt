package app.taskhub

import org.junit.Assert.assertEquals
import org.junit.Test
import java.util.concurrent.Executors

class TaskBridgeHapticTest {
    @Test
    fun hapticCallsLambdaOnce() {
        var calls = 0
        val io = Executors.newSingleThreadExecutor()
        val runIo = Executors.newSingleThreadExecutor()
        try {
            val sync = HubSync({ HubResult.Unauthorized }, MemFile(), FakeClock(), { null })
            val outbox = Outbox(MemFile(), FakeClock(), SeqIds(), { _, _ -> HubResult.Unauthorized }, { null })
            val records = HubRecords({ HubResult.Unauthorized }, MemFile(), { null }, MemFile())
            val revoke = SelfRevoke({ HubResult.Unauthorized }, FakeTokenStore())
            val runs = Runs({ HubResult.Unauthorized }, { _, _ -> HubResult.Unauthorized }, SeqIds(), { false })
            val bridge = TaskBridge(
                sync = sync,
                outbox = outbox,
                records = records,
                selfRevoke = revoke,
                runs = runs,
                paired = { false },
                openPair = {},
                io = io,
                runIo = runIo,
                haptic = { calls++ },
                openLink = {},
                post = {},
            )
            bridge.haptic()
            assertEquals(1, calls)
        } finally {
            io.shutdownNow()
            runIo.shutdownNow()
        }
    }
}
