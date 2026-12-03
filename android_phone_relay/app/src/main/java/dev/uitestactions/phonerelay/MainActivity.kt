package dev.uitestactions.phonerelay

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

/**
 * Minimal onboarding UI accepting `uita://connect?url=wss://...&token=...&code=...` deep links
 * or pasted invite links / manual entry, requiring explicit user tap on "Approve & Connect",
 * with live status & mDNS port display and a 1-tap Disconnect & Revoke kill switch.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var inviteInput: EditText
    private lateinit var urlInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var codeInput: EditText
    private lateinit var portInput: EditText
    private lateinit var statusView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        inviteInput = findViewById(R.id.input_deep_link)
        urlInput = findViewById(R.id.input_wss_url)
        tokenInput = findViewById(R.id.input_token)
        codeInput = findViewById(R.id.input_code)
        portInput = findViewById(R.id.input_port)
        statusView = findViewById(R.id.status_text)

        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1001)
        }

        applyDeepLink(intent?.data)

        findViewById<Button>(R.id.btn_parse_link).setOnClickListener {
            val raw = inviteInput.text.toString().trim()
            if (raw.startsWith("uita://connect")) {
                applyDeepLink(Uri.parse(raw))
            } else {
                statusView.text = "Paste a full uita://connect?... invite URL from the GitHub Actions log."
            }
        }

        findViewById<Button>(R.id.btn_connect).setOnClickListener {
            val url = urlInput.text.toString().trim()
            val token = tokenInput.text.toString().trim()
            if (!url.startsWith("wss://") || token.isEmpty()) {
                statusView.text = "Enter a valid wss:// runner URL and session token."
                return@setOnClickListener
            }
            val svc = Intent(this, RelayService::class.java).apply {
                action = RelayService.ACTION_START
                putExtra(RelayService.EXTRA_WSS_URL, url)
                putExtra(RelayService.EXTRA_TOKEN, token)
                putExtra(RelayService.EXTRA_CODE, codeInput.text.toString().trim())
                putExtra(RelayService.EXTRA_PORT, portInput.text.toString().trim().toIntOrNull() ?: 0)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(svc) else startService(svc)
            statusView.text = "Relay approved and running (see notification for instant Disconnect)."
        }

        findViewById<Button>(R.id.btn_revoke).setOnClickListener {
            startService(Intent(this, RelayService::class.java).setAction(RelayService.ACTION_REVOKE))
            statusView.text = "Session revoked and disconnected."
        }
    }

    override fun onStart() {
        super.onStart()
        RelayService.statusListener = { msg, port ->
            runOnUiThread {
                val portSuffix = if (port > 0) " [mDNS ADB port: $port]" else ""
                statusView.text = "$msg$portSuffix"
            }
        }
        val portSuffix = if (RelayService.lastDiscoveredPort > 0) " [mDNS ADB port: ${RelayService.lastDiscoveredPort}]" else ""
        statusView.text = "${RelayService.lastStatus}$portSuffix"
    }

    override fun onStop() {
        RelayService.statusListener = null
        super.onStop()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        applyDeepLink(intent.data)
    }

    private fun applyDeepLink(uri: Uri?) {
        if (uri == null || uri.scheme != "uita" || uri.host != "connect") return
        uri.getQueryParameter("url")?.let { urlInput.setText(it) }
        uri.getQueryParameter("token")?.let { tokenInput.setText(it) }
        uri.getQueryParameter("code")?.let { codeInput.setText(it) }
        statusView.text = "Loaded runner invite. Review URL and tap Approve & Connect."
    }
}
