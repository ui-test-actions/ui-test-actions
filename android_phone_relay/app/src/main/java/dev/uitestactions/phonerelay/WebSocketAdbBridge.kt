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
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Outbound WSS client that bridges multiplexed streams from a remote GitHub Actions runner
 * (`remote_device.py` RemoteAdbRelayBroker) strictly to `127.0.0.1:<liveAdbdPort>`.
 *
 * Security invariants:
 * - Only accepts `wss://` URLs (TLS required).
 * - Only dials loopback `127.0.0.1` — never exposes LAN or arbitrary ports.
 * - Inner ADB TLSv1.3 / RSA mutual auth remains intact end-to-end.
 * - Supports instant user-initiated `FRAME_REVOKE` kill switch.
 */
class WebSocketAdbBridge(
    private val wssUrl: String,
    private val token: String,
    private val approvalCode: String?,
    private val adbdPortProvider: () -> Int,
    private val onStatus: (String) -> Unit,
) {
    private val client = OkHttpClient.Builder()
        .pingInterval(15, TimeUnit.SECONDS)
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private val ioPool = Executors.newCachedThreadPool()
    private val streams = ConcurrentHashMap<Int, Socket>()
    private val stopped = AtomicBoolean(false)
    @Volatile private var ws: WebSocket? = null

    fun connect() {
        require(wssUrl.startsWith("wss://")) { "Only TLS wss:// relay URLs are permitted." }
        onStatus("Connecting to remote runner...")
        val request = Request.Builder().url(wssUrl).build()
        ws = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val auth = JSONObject().apply {
                    put("token", token)
                    put("device_id", "${Build.MANUFACTURER}-${Build.MODEL}")
                    put("model", Build.MODEL)
                    put("android_version", Build.VERSION.RELEASE)
                    put("adbd_port", adbdPortProvider())
                    put("app_version", "5.0.0")
                    if (!approvalCode.isNullOrBlank()) put("approval_code", approvalCode)
                }
                sendFrame(webSocket, RelayProtocol.FRAME_AUTH, 0, auth.toString().toByteArray(Charsets.UTF_8))
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                val frame = runCatching { RelayProtocol.decode(bytes.toByteArray()) }.getOrNull() ?: return
                when (frame.type) {
                    RelayProtocol.FRAME_AUTH_OK -> onStatus("Connected (ADB port ${adbdPortProvider()})")
                    RelayProtocol.FRAME_AUTH_DENY -> {
                        onStatus("Authentication denied")
                        closeAll("auth_denied")
                    }
                    RelayProtocol.FRAME_PING -> sendFrame(webSocket, RelayProtocol.FRAME_PONG, 0, frame.payload)
                    RelayProtocol.FRAME_REVOKE -> {
                        onStatus("Session revoked by runner")
                        closeAll("revoked_by_runner")
                    }
                    RelayProtocol.FRAME_OPEN -> openLocalAdbStream(webSocket, frame.streamId)
                    RelayProtocol.FRAME_DATA -> {
                        val sock = streams[frame.streamId] ?: return
                        ioPool.execute {
                            runCatching {
                                sock.getOutputStream().write(frame.payload)
                                sock.getOutputStream().flush()
                            }.onFailure { closeStream(webSocket, frame.streamId) }
                        }
                    }
                    RelayProtocol.FRAME_CLOSE -> closeStream(webSocket, frame.streamId, notify = false)
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (!stopped.get()) onStatus("Disconnected: ${t.message ?: "network error"}")
                closeAll("network_failure")
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (!stopped.get()) onStatus("Closed ($code)")
                closeAll("ws_closed")
            }
        })
    }

    fun revokeAndDisconnect(reason: String = "user_kill_switch") {
        if (!stopped.compareAndSet(false, true)) return
        ws?.let { socket ->
            val payload = JSONObject().put("reason", reason).toString().toByteArray(Charsets.UTF_8)
            sendFrame(socket, RelayProtocol.FRAME_REVOKE, 0, payload)
            socket.close(1000, reason)
        }
        closeAll(reason)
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
                streams[streamId] = sock
                sendFrame(webSocket, RelayProtocol.FRAME_OPEN_OK, streamId)
                pumpSocketToWs(webSocket, streamId, sock.getInputStream())
            } catch (e: Exception) {
                sendFrame(webSocket, RelayProtocol.FRAME_OPEN_ERR, streamId, (e.message ?: "connect_failed").toByteArray())
            }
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
        streams.remove(streamId)?.let { runCatching { it.close() } }
        if (notify && !stopped.get()) {
            sendFrame(webSocket, RelayProtocol.FRAME_CLOSE, streamId)
        }
    }

    private fun sendFrame(webSocket: WebSocket, type: Byte, streamId: Int, payload: ByteArray = ByteArray(0)) {
        val encoded = RelayProtocol.encode(type, streamId, payload)
        webSocket.send(encoded.toByteString(0, encoded.size))
    }

    private fun closeAll(@Suppress("UNUSED_PARAMETER") reason: String) {
        for ((_, sock) in streams) runCatching { sock.close() }
        streams.clear()
        ws = null
    }
}
