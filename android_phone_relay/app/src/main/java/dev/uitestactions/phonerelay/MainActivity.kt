package dev.uitestactions.phonerelay

import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity

/**
 * Minimal onboarding UI accepting `uita://connect?url=wss://...&token=...&code=...` deep links
 * or manual entry, requiring explicit user tap on "Approve & Connect", with a 1-tap kill switch.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var urlInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var codeInput: EditText
    private lateinit var portInput: EditText
    private lateinit var statusView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        urlInput = findViewById(R.id.input_wss_url)
        tokenInput = findViewById(R.id.input_token)
        codeInput = findViewById(R.id.input_code)
        portInput = findViewById(R.id.input_port)
        statusView = findViewById(R.id.status_text)

        applyDeepLink(intent?.data)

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
