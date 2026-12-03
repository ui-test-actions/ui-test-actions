package dev.uitestactions.phonerelay

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.ServerSocket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class RelayProtocolAndBridgeTest {
    @Test
    fun encodeAndDecodeMatchesPythonWireFormat() {
        val payload = "hello-adb".toByteArray(Charsets.UTF_8)
        val encoded = RelayProtocol.encode(RelayProtocol.FRAME_DATA, 42, payload)
        // Header: 0x07, streamId=42 (big-endian), len=9 (big-endian)
        assertEquals(RelayProtocol.HEADER_BYTES + payload.size, encoded.size)
        assertEquals(0x07.toByte(), encoded[0])
        assertEquals(42.toByte(), encoded[4])
        assertEquals(9.toByte(), encoded[8])

        val decoded = RelayProtocol.decode(encoded)
        assertEquals(RelayProtocol.FRAME_DATA, decoded.type)
        assertEquals(42, decoded.streamId)
        assertArrayEquals(payload, decoded.payload)
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsCleartextWsByDefault() {
        val bridge = WebSocketAdbBridge(
            wssUrl = "ws://example.com/uita-relay",
            token = "tok",
            approvalCode = null,
            adbdPortProvider = { 5555 },
            onStatus = {},
        )
        bridge.connect()
    }

    @Test
    fun livePythonBrokerInteropWhenEnvProvided() {
        val wsUrl = System.getenv("UITA_TEST_RELAY_WS_URL") ?: return
        val token = System.getenv("UITA_TEST_RELAY_TOKEN") ?: return
        val code = System.getenv("UITA_TEST_RELAY_CODE")

        // Start a local echo server simulating adbd on 127.0.0.1
        val echoServer = ServerSocket(0)
        val echoPort = echoServer.localPort
        val acceptThread = Thread {
            while (!echoServer.isClosed) {
                val sock = runCatching { echoServer.accept() }.getOrNull() ?: break
                Thread {
                    sock.use { s ->
                        val inp = s.getInputStream()
                        val out = s.getOutputStream()
                        val buf = ByteArray(4096)
                        while (true) {
                            val n = inp.read(buf)
                            if (n <= 0) break
                            out.write(buf, 0, n)
                            out.flush()
                        }
                    }
                }.start()
            }
        }.apply { isDaemon = true; start() }

        val connectedLatch = CountDownLatch(1)
        val bridge = WebSocketAdbBridge(
            wssUrl = wsUrl,
            token = token,
            approvalCode = code,
            adbdPortProvider = { echoPort },
            onStatus = { status ->
                if (status.startsWith("Connected")) connectedLatch.countDown()
            },
            allowInsecureLoopbackWs = true,
            deviceIdOverride = "kotlin-jvm-test",
        )
        try {
            bridge.connect()
            assertTrue("Kotlin bridge failed to authenticate with Python RemoteAdbRelayBroker", connectedLatch.await(8, TimeUnit.SECONDS))
            // Keep bridge open briefly while Python harness exercises multiplexed streams
            val holdMs = System.getenv("UITA_TEST_RELAY_HOLD_MS")?.toLongOrNull() ?: 1500L
            Thread.sleep(holdMs)
            bridge.revokeAndDisconnect("kotlin_test_complete")
        } finally {
            runCatching { echoServer.close() }
            acceptThread.interrupt()
        }
    }
}
