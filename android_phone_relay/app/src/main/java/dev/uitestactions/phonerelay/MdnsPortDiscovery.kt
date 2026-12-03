package dev.uitestactions.phonerelay

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Discovers the live Android 11+ Wireless Debugging port (`_adb-tls-connect._tcp`) on localhost
 * via Android's built-in `NsdManager`, eliminating manual port re-entry after Wi-Fi toggles.
 */
class MdnsPortDiscovery(context: Context) {
    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val running = AtomicBoolean(false)
    private var listener: NsdManager.DiscoveryListener? = null

    fun start(onPortDiscovered: (Int) -> Unit) {
        if (!running.compareAndSet(false, true)) return
        val dl = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}
            override fun onServiceFound(service: NsdServiceInfo) {
                if (service.serviceType.contains("_adb-tls-connect")) {
                    @Suppress("DEPRECATION")
                    nsd.resolveService(service, object : NsdManager.ResolveListener {
                        override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) {}
                        override fun onServiceResolved(info: NsdServiceInfo) {
                            val port = info.port
                            if (port in 1024..65535) {
                                onPortDiscovered(port)
                            }
                        }
                    })
                }
            }
            override fun onServiceLost(service: NsdServiceInfo) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) { stop() }
            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) { stop() }
        }
        listener = dl
        nsd.discoverServices("_adb-tls-connect._tcp.", NsdManager.PROTOCOL_DNS_SD, dl)
    }

    fun stop() {
        if (!running.compareAndSet(true, false)) return
        listener?.let { runCatching { nsd.stopServiceDiscovery(it) } }
        listener = null
    }
}
