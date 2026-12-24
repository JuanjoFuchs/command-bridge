package dev.commandbridge.companion

import okhttp3.OkHttpClient
import okhttp3.internal.tls.OkHostnameVerifier
import java.security.KeyStore
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.net.Socket
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509ExtendedTrustManager

/**
 * How the app trusts the PC on the home Wi-Fi with no address built in (JJ: "never hard code an address").
 *
 * The server's home listener speaks https with a certificate it made itself and keeps. The app learns that
 * certificate's SHA-256 (the pin) at pairing, and from the server on every connect, stored with the home path. A
 * certificate is then trusted when the system trusts it (every tunnel) OR when it is one of his pins AND the host is
 * a private IPv4 literal. So the home path works at whatever address DHCP gives the PC, and the app sends its
 * device key to no other server.
 *
 * Pure parts ([sha256Hex], [pinned], [allowsPin]) are unit-tested on the JVM; [client] wires them into OkHttp.
 */
object Net {
    /** The pins of his stored home paths; set by [Paths] whenever they are loaded or learnt. */
    @Volatile var pins: Set<String> = emptySet()

    fun sha256Hex(der: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(der).joinToString("") { "%02x".format(it) }

    /** Is this certificate one of his pins? */
    fun pinned(pins: Set<String>, der: ByteArray): Boolean = pins.isNotEmpty() && sha256Hex(der) in pins

    /** A pin is honoured only for a private IPv4 literal: the home listener, never a name on the internet. */
    fun allowsPin(host: String?): Boolean = host != null && Protocol.isPrivateV4(host)

    /** A pin as the server sends it: 64 lowercase hex digits. */
    fun validPin(s: String?): Boolean = s != null && s.length == 64 && s.all { it in '0'..'9' || it in 'a'..'f' }

    private val system: X509ExtendedTrustManager by lazy {
        val tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
        tmf.init(null as KeyStore?)
        tmf.trustManagers.filterIsInstance<X509ExtendedTrustManager>().first()
    }

    /** The system's verdict, or his pin when the system refuses. The host is checked in [verifier]. */
    private val trust by lazy { PinOrSystem(system) { pins } }

    /** The usual name check; for a private IPv4 literal, his pin stands in for the name the certificate lacks. */
    private val verifier = HostnameVerifier { host, session ->
        if (OkHostnameVerifier.verify(host, session)) return@HostnameVerifier true
        val leaf = try { session.peerCertificates.firstOrNull() as? X509Certificate } catch (_: Exception) { null }
        allowsPin(host) && leaf != null && pinned(pins, leaf.encoded)
    }

    private val sslContext: SSLContext by lazy {
        SSLContext.getInstance("TLS").apply { init(null, arrayOf(trust), null) }
    }

    /** Every OkHttp client the app makes goes through here, so no call can reach the home path untrusted. */
    fun client(b: OkHttpClient.Builder = OkHttpClient.Builder()): OkHttpClient =
        b.sslSocketFactory(sslContext.socketFactory, trust).hostnameVerifier(verifier).build()

    /** The WebView's question on an SSL error: proceed only for his pin on a private IPv4 literal. */
    fun webViewMayProceed(host: String?, der: ByteArray?): Boolean =
        allowsPin(host) && der != null && pinned(pins, der)
}

/**
 * The system's trust, with his pins behind it.
 *
 * It must be the EXTENDED kind and hand the socket on. Android's own manager refuses the plain `checkServerTrusted`
 * for every certificate once the app has a `domain-config` ("Domain specific configurations require that hostname
 * aware checkServerTrusted ... is used"), and network_security_config.xml has one. Asked the plain way, only a pinned
 * certificate got through: the app reached the PC on the home Wi-Fi and on no tunnel at all, while its page, which
 * the WebView loads by its own check, came up through Tailscale.
 */
class PinOrSystem(private val system: X509ExtendedTrustManager, private val pins: () -> Set<String>) :
    X509ExtendedTrustManager() {

    private inline fun orPinned(chain: Array<out X509Certificate>, ask: () -> Unit) {
        try {
            ask()
        } catch (e: CertificateException) {
            if (chain.isEmpty() || !Net.pinned(pins(), chain[0].encoded)) throw e
        }
    }

    override fun checkServerTrusted(chain: Array<out X509Certificate>, authType: String, socket: Socket) =
        orPinned(chain) { system.checkServerTrusted(chain, authType, socket) }

    override fun checkServerTrusted(chain: Array<out X509Certificate>, authType: String, engine: SSLEngine) =
        orPinned(chain) { system.checkServerTrusted(chain, authType, engine) }

    override fun checkServerTrusted(chain: Array<out X509Certificate>, authType: String) =
        orPinned(chain) { system.checkServerTrusted(chain, authType) }

    override fun checkClientTrusted(chain: Array<out X509Certificate>, authType: String, socket: Socket) =
        system.checkClientTrusted(chain, authType, socket)

    override fun checkClientTrusted(chain: Array<out X509Certificate>, authType: String, engine: SSLEngine) =
        system.checkClientTrusted(chain, authType, engine)

    override fun checkClientTrusted(chain: Array<out X509Certificate>, authType: String) =
        system.checkClientTrusted(chain, authType)

    override fun getAcceptedIssuers(): Array<X509Certificate> = system.acceptedIssuers
}
