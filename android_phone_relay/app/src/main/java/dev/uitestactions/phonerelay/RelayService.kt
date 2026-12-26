package dev.uitestactions.phonerelay

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import java.util.concurrent.atomic.AtomicInteger

class RelayService : Service() {
    companion object {
        const val ACTION_START = "dev.uitestactions.phonerelay.START"
        const val ACTION_REVOKE = "dev.uitestactions.phonerelay.REVOKE"
        const val EXTRA_WSS_URL = "wss_url"
        const val EXTRA_TOKEN = "token"
        const val EXTRA_CODE = "approval_code"
        const val EXTRA_PORT = "adbd_port"
        private const val CHANNEL_ID = "uita_relay_channel"
        private const val NOTIF_ID = 5001

        @Volatile var lastStatus: String = "Idle — tap Approve & Connect after loading runner invite."
        @Volatile var lastDiscoveredPort: Int = 0
        @Volatile var statusListener: ((String, Int) -> Unit)? = null

        private fun publishStatus(text: String, port: Int) {
            lastStatus = text
            lastDiscoveredPort = port
            statusListener?.invoke(text, port)
        }
    }

    private val discoveredPort = AtomicInteger(0)
    @Volatile private var mdns: MdnsPortDiscovery? = null
    @Volatile private var bridge: WebSocketAdbBridge? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_REVOKE) {
            bridge?.revokeAndDisconnect("notification_kill_switch")
            publishStatus("Revoked and disconnected.", discoveredPort.get())
            stopSelf()
            return START_NOT_STICKY
        }
        val wssUrl = intent?.getStringExtra(EXTRA_WSS_URL).orEmpty()
        val token = intent?.getStringExtra(EXTRA_TOKEN).orEmpty()
        val code = intent?.getStringExtra(EXTRA_CODE)
        val initialPort = intent?.getIntExtra(EXTRA_PORT, 0) ?: 0
        if (initialPort in 1024..65535) {
            discoveredPort.set(initialPort)
        }

        ensureChannel()
        startForeground(NOTIF_ID, buildNotification("Starting secure relay..."))

        mdns?.stop()
        mdns = MdnsPortDiscovery(this).also {
            it.start { p ->
                discoveredPort.set(p)
                publishStatus("Discovered Wireless Debugging port $p · $lastStatus", p)
            }
        }
        bridge?.revokeAndDisconnect("replaced")
        lateinit var createdBridge: WebSocketAdbBridge
        createdBridge = WebSocketAdbBridge(
            wssUrl = wssUrl,
            token = token,
            approvalCode = code,
            adbdPortProvider = { discoveredPort.get() },
            onStatus = { msg ->
                publishStatus(msg, discoveredPort.get())
                updateNotification(msg)
            },
            onTerminated = {
                if (bridge === createdBridge) {
                    mdns?.stop()
                    stopSelf()
                }
            },
        )
        bridge = createdBridge
        createdBridge.connect()

        return START_NOT_STICKY
    }

    override fun onDestroy() {
        mdns?.stop()
        bridge?.revokeAndDisconnect("service_destroyed")
        super.onDestroy()
    }

    private fun ensureChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "UITA Remote Relay", NotificationManager.IMPORTANCE_LOW)
            )
        }
    }

    private fun buildNotification(text: String): Notification {
        val revokeIntent = PendingIntent.getService(
            this,
            0,
            Intent(this, RelayService::class.java).setAction(ACTION_REVOKE),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setContentTitle("UITA Phone Relay Active")
            .setContentText(text)
            .setOngoing(true)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Disconnect & Revoke", revokeIntent)
            .build()
    }

    private fun updateNotification(text: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(NOTIF_ID, buildNotification(text))
    }
}
