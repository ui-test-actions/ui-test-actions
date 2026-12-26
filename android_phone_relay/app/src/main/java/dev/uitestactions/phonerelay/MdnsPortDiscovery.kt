package dev.uitestactions.phonerelay

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import java.net.InetAddress
import java.net.NetworkInterface
import java.util.ArrayDeque
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Discovers the live Android 11+ Wireless Debugging port (`_adb-tls-connect._tcp`) on this device
 * via Android's built-in `NsdManager`, filtering out other phones on the same Wi-Fi LAN.
 */
class MdnsPortDiscovery(context: Context) {
    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val running = AtomicBoolean(false)
    @Volatile private var listener: NsdManager.DiscoveryListener? = null
    private val resolveLock = Any()
    private val resolveQueue = ArrayDeque<NsdServiceInfo>()
    private var resolving = false

    private fun isLocalHostAddress(host: InetAddress?): Boolean {
        if (host == null) return false
        if (host.isLoopbackAddress) return true
        return runCatching {
            val ifaces = NetworkInterface.getNetworkInterfaces() ?: return@runCatching false
            while (ifaces.hasMoreElements()) {
                val addrs = ifaces.nextElement().inetAddresses
                while (addrs.hasMoreElements()) {
                    if (addrs.nextElement() == host) return@runCatching true
                }
            }
            false
        }.getOrDefault(false)
    }

    private fun drainResolveQueue(onPortDiscovered: (Int) -> Unit) {
        val next: NsdServiceInfo = synchronized(resolveLock) {
            if (!running.get() || resolving || resolveQueue.isEmpty()) return
            resolving = true
            resolveQueue.removeFirst()
        }
        try {
            @Suppress("DEPRECATION")
            nsd.resolveService(next, object : NsdManager.ResolveListener {
                override fun onResolveFailed(info: NsdServiceInfo, errorCode: Int) {
                    synchronized(resolveLock) { resolving = false }
                    drainResolveQueue(onPortDiscovered)
                }

                override fun onServiceResolved(info: NsdServiceInfo) {
                    val port = info.port
                    if (running.get() && port in 1024..65535 && isLocalHostAddress(info.host)) {
                        onPortDiscovered(port)
                    }
                    synchronized(resolveLock) { resolving = false }
                    drainResolveQueue(onPortDiscovered)
                }
            })
        } catch (_: Exception) {
            synchronized(resolveLock) { resolving = false }
            drainResolveQueue(onPortDiscovered)
        }
    }

    fun start(onPortDiscovered: (Int) -> Unit) {
        if (!running.compareAndSet(false, true)) return
        val dl = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}
            override fun onServiceFound(service: NsdServiceInfo) {
                if (service.serviceType.contains("_adb-tls-connect")) {
                    synchronized(resolveLock) {
                        resolveQueue.addLast(service)
                    }
                    drainResolveQueue(onPortDiscovered)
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
        synchronized(resolveLock) {
            resolveQueue.clear()
            resolving = false
        }
        listener?.let { runCatching { nsd.stopServiceDiscovery(it) } }
        listener = null
    }
}
