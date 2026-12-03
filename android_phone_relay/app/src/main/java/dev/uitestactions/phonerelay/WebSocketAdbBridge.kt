package dev.uitestactions.phonerelay

import android.os.Build
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.io.InputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/**
 * Outbound WSS client that bridges multiplexed streams from a remote GitHub Actions runner
 * (`remote_device.py` RemoteAdbRelayBroker) strictly to `127.0.0.1:<liveAdbdPort>`.
 *
 * Security & correctness invariants:
 * - Only accepts `wss://` URLs (TLS required; loopback `ws://127.0.0.1` permitted only when
 *   explicitly enabled by automated loopback tests).
 * - Only dials loopback `127.0.0.1` — never exposes LAN or arbitrary ports.
 * - Strict per-stream FIFO write ordering via dedicated queue per stream (prevents ADB framing corruption).
 * - Automatic exponential-backoff reconnect on transient network changes (Wi-Fi <-> 5G),
 *   halting immediately on user kill-switch, runner `FRAME_REVOKE`, or `FRAME_AUTH_DENY`.
 * - Inner ADB TLSv1.3 / RSA mutual auth remains intact end-to-end.
 */
class WebSocketAdbBridge(
    private val wssUrl: String,
    private val token: String,
    private val approvalCode: String?,
    private val adbdPortProvider: () -> Int,
    private val onStatus: (String) -> Unit,
    private val allowInsecureLoopbackWs: Boolean = false,
    private val deviceIdOverride: String? = null,
) {
    private class StreamSession(
        val socket: Socket,
        val writeQueue: LinkedBlockingQueue<ByteArray> = LinkedBlockingQueue(),
        val closed: AtomicBoolean = AtomicBoolean(false),
    )

    private val client = OkHttpClient.Builder()
        .pingInterval(15, TimeUnit.SECONDS)
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private val ioPool: ExecutorService = Executors.newCachedThreadPool()
    private val scheduler: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor()
    private val streams = ConcurrentHashMap<Int, StreamSession>()
    private val stopped = AtomicBoolean(false)
    private val reconnectAttempts = AtomicInteger(0)
    @Volatile private var ws: WebSocket? = null

    fun connect() {
        val validScheme = wssUrl.startsWith("wss://") ||
            (allowInsecureLoopbackWs && (wssUrl.startsWith("ws://127.0.0.1:") || wssUrl.startsWith("ws://localhost:")))
        require(validScheme) { "Only TLS wss:// relay URLs are permitted." }
        openWebSocket()
    }

    private fun openWebSocket() {
        if (stopped.get()) return
        val attempt = reconnectAttempts.get()
        onStatus(if (attempt == 0) "Connecting to remote runner..." else "Reconnecting (attempt $attempt)...")
        val request = Request.Builder().url(wssUrl).build()
        ws = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val model = runCatching { Build.MODEL }.getOrNull().orEmpty().ifBlank { "Android" }
                val mfg = runCatching { Build.MANUFACTURER }.getOrNull().orEmpty().ifBlank { "Android" }
                val release = runCatching { Build.VERSION.RELEASE }.getOrNull().orEmpty()
                val auth = JSONObject().apply {
                    put("token", token)
                    put("device_id", deviceIdOverride ?: "$mfg-$model")
                    put("model", model)
                    put("android_version", release)
                    put("adbd_port", adbdPortProvider())
                    put("app_version", "5.0.0")
                    if (!approvalCode.isNullOrBlank()) put("approval_code", approvalCode)
                }
                sendFrame(webSocket, RelayProtocol.FRAME_AUTH, 0, auth.toString().toByteArray(Charsets.UTF_8))
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                val frame = runCatching { RelayProtocol.decode(bytes.toByteArray()) }.getOrNull() ?: return
                when (frame.type) {
                    RelayProtocol.FRAME_AUTH_OK -> {
                        reconnectAttempts.set(0)
                        onStatus("Connected (ADB port ${adbdPortProvider()})")
                    }
                    RelayProtocol.FRAME_AUTH_DENY -> {
                        stopped.set(true)
                        onStatus("Authentication denied")
                        closeAllStreams()
                        webSocket.close(1008, "auth_denied")
                        ws = null
                    }
                    RelayProtocol.FRAME_PING -> sendFrame(webSocket, RelayProtocol.FRAME_PONG, 0, frame.payload)
                    RelayProtocol.FRAME_REVOKE -> {
                        stopped.set(true)
                        onStatus("Session revoked by runner")
                        closeAllStreams()
                        webSocket.close(1000, "revoked")
                        ws = null
                    }
                    RelayProtocol.FRAME_OPEN -> openLocalAdbStream(webSocket, frame.streamId)
                    RelayProtocol.FRAME_DATA -> {
                        val session = streams[frame.streamId] ?: return
                        if (!session.closed.get()) {
                            session.writeQueue.offer(frame.payload)
                        }
                    }
                    RelayProtocol.FRAME_CLOSE -> closeStream(webSocket, frame.streamId, notify = false)
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (ws === webSocket) ws = null
                closeAllStreams()
                if (!stopped.get()) {
                    onStatus("Disconnected: ${t.message ?: "network error"} — retrying")
                    scheduleReconnect()
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (ws === webSocket) ws = null
                closeAllStreams()
                if (!stopped.get() && code != 1000) {
                    onStatus("Closed ($code) — reconnecting")
                    scheduleReconnect()
                } else if (!stopped.get()) {
                    onStatus("Closed ($code)")
                }
            }
        })
    }

    private fun scheduleReconnect() {
        if (stopped.get()) return
        val attempt = reconnectAttempts.incrementAndGet()
        val delaySec = minOf(15L, 1L shl minOf(attempt - 1, 4))
        runCatching {
            scheduler.schedule({ openWebSocket() }, delaySec, TimeUnit.SECONDS)
        }
    }

    fun revokeAndDisconnect(reason: String = "user_kill_switch") {
        if (!stopped.compareAndSet(false, true)) return
        ws?.let { socket ->
            val payload = JSONObject().put("reason", reason).toString().toByteArray(Charsets.UTF_8)
            sendFrame(socket, RelayProtocol.FRAME_REVOKE, 0, payload)
            socket.close(1000, reason)
        }
        ws = null
        closeAllStreams()
        runCatching { scheduler.shutdownNow() }
        runCatching { ioPool.shutdownNow() }
        client.dispatcher.executorService.shutdown()
        client.connectionPool.evictAll()
        onStatus("Disconnected ($reason)")
    }

    private fun openLocalAdbStream(webSocket: WebSocket, streamId: Int) {
        ioPool.execute {
            val port = adbdPortProvider()
            if (port !in 1024..65535) {
                sendFrame(webSocket, RelayProtocol.FRAME_OPEN_ERR, streamId, "adbd_port_unavailable".toByteArray())
                return@execute
            }
            try {
                val sock = Socket()
                sock.tcpNoDelay = true
                sock.connect(InetSocketAddress("127.0.0.1", port), 4000)
                val session = StreamSession(sock)
                streams[streamId] = session
                sendFrame(webSocket, RelayProtocol.FRAME_OPEN_OK, streamId)
                // Dedicated FIFO writer preserves exact TCP byte ordering for ADB TLS/CNXN packets.
                ioPool.execute { pumpWsToSocket(webSocket, streamId, session) }
                pumpSocketToWs(webSocket, streamId, sock.getInputStream())
            } catch (e: Exception) {
                sendFrame(webSocket, RelayProtocol.FRAME_OPEN_ERR, streamId, (e.message ?: "connect_failed").toByteArray())
            }
        }
    }

    private fun pumpWsToSocket(webSocket: WebSocket, streamId: Int, session: StreamSession) {
        try {
            val out = session.socket.getOutputStream()
            while (!stopped.get() && !session.closed.get()) {
                val chunk = session.writeQueue.poll(250, TimeUnit.MILLISECONDS) ?: continue
                if (chunk.isEmpty()) break
                out.write(chunk)
                out.flush()
            }
        } catch (_: Exception) {
            closeStream(webSocket, streamId, notify = true)
        }
    }

    private fun pumpSocketToWs(webSocket: WebSocket, streamId: Int, input: InputStream) {
        val buf = ByteArray(65536)
        try {
            while (!stopped.get()) {
                val n = input.read(buf)
                if (n <= 0) break
                sendFrame(webSocket, RelayProtocol.FRAME_DATA, streamId, buf.copyOf(n))
            }
        } catch (_: Exception) {
        } finally {
            closeStream(webSocket, streamId, notify = true)
        }
    }

    private fun closeStream(webSocket: WebSocket, streamId: Int, notify: Boolean = true) {
        streams.remove(streamId)?.let { session ->
            if (session.closed.compareAndSet(false, true)) {
                session.writeQueue.offer(ByteArray(0))
                runCatching { session.socket.close() }
            }
        }
        if (notify && !stopped.get()) {
            sendFrame(webSocket, RelayProtocol.FRAME_CLOSE, streamId)
        }
    }

    private fun sendFrame(webSocket: WebSocket, type: Byte, streamId: Int, payload: ByteArray = ByteArray(0)) {
        val encoded = RelayProtocol.encode(type, streamId, payload)
        webSocket.send(encoded.toByteString(0, encoded.size))
    }

    private fun closeAllStreams() {
        for ((_, session) in streams) {
            session.closed.set(true)
            session.writeQueue.offer(ByteArray(0))
            runCatching { session.socket.close() }
        }
        streams.clear()
    }
}
