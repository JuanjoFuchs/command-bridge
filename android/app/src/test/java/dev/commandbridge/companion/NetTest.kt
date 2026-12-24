package dev.commandbridge.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.Socket
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.SSLEngine
import javax.net.ssl.X509ExtendedTrustManager
import javax.net.ssl.X509TrustManager

/** The home Wi-Fi is trusted by the pin of the PC's own certificate, never by an address (Net.kt). */
class NetTest {
    // Stand-ins for two certificates' DER bytes: the PC's own, and another device's.
    private val pcCert = "the PC's own certificate".toByteArray()
    private val otherDevice = "another device's certificate".toByteArray()
    private val pin = Net.sha256Hex(pcCert)

    @Test fun aPinIsTheCertificatesSha256InLowercaseHex() {
        assertEquals("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", Net.sha256Hex("abc".toByteArray()))
        assertTrue(Net.validPin(pin))
        assertFalse(Net.validPin(pin.uppercase()))
        assertFalse(Net.validPin(pin.drop(2)))
        assertFalse(Net.validPin(null))
    }

    @Test fun thePcsCertificateIsTrustedAtWhateverAddressItHas() {
        for (host in listOf("192.168.1.42", "192.168.1.43", "10.0.0.4", "172.16.5.9")) {
            assertTrue(host, Net.allowsPin(host))
        }
        assertTrue(Net.pinned(setOf(pin), pcCert))
    }

    @Test fun onlyThePinnedCertificateIsTaken() {
        assertFalse(Net.pinned(setOf(pin), otherDevice))
        Net.pins = setOf(pin)
        try {
            assertFalse(Net.webViewMayProceed("192.168.1.42", otherDevice))
            assertTrue(Net.webViewMayProceed("192.168.1.43", pcCert))
        } finally {
            Net.pins = emptySet()
        }
    }

    @Test fun aPinNeverStandsInForANameOnTheInternet() {
        for (host in listOf("evil.example", "8.8.8.8", "100.101.1.2", "pc.tail1.ts.net", null)) {
            assertFalse("$host", Net.allowsPin(host))
        }
        Net.pins = setOf(pin)
        try {
            assertFalse(Net.webViewMayProceed("evil.example", pcCert))
        } finally {
            Net.pins = emptySet()
        }
    }

    @Test fun noStoredPinTrustsNothing() {
        assertFalse(Net.pinned(emptySet(), pcCert))
        assertFalse(Net.webViewMayProceed("192.168.1.43", pcCert))
    }

    /**
     * Android's own trust manager in an app with a `domain-config`: asked without the connection it refuses every
     * certificate, whoever signed it. App 0.9.6 asked that way, so no tunnel ever passed and only his pin did.
     */
    private class AndroidLike(private val trusts: Boolean) : X509ExtendedTrustManager() {
        private fun judge() { if (!trusts) throw CertificateException("not signed by anyone the system knows") }
        private fun blind(): Nothing = throw CertificateException(
            "Domain specific configurations require that hostname aware checkServerTrusted is used")
        override fun checkServerTrusted(c: Array<out X509Certificate>?, a: String?, s: Socket?) =
            if (s == null) blind() else judge()
        override fun checkServerTrusted(c: Array<out X509Certificate>?, a: String?, e: SSLEngine?) =
            if (e == null) blind() else judge()
        override fun checkServerTrusted(c: Array<out X509Certificate>?, a: String?) = blind()
        override fun checkClientTrusted(c: Array<out X509Certificate>?, a: String?, s: Socket?) = judge()
        override fun checkClientTrusted(c: Array<out X509Certificate>?, a: String?, e: SSLEngine?) = judge()
        override fun checkClientTrusted(c: Array<out X509Certificate>?, a: String?) = judge()
        override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
    }

    /** What Android's TLS does with a trust manager: the connection goes along only to the extended kind. */
    private fun handshake(tm: X509TrustManager) {
        val chain = emptyArray<X509Certificate>()
        if (tm is X509ExtendedTrustManager) tm.checkServerTrusted(chain, "ECDHE_RSA", Socket())
        else tm.checkServerTrusted(chain, "ECDHE_RSA")
    }

    @Test fun aTunnelTheSystemTrustsIsTrustedWithADomainConfigInTheApp() {
        handshake(PinOrSystem(AndroidLike(trusts = true)) { emptySet() })
    }

    @Test fun aTunnelTheSystemRefusesIsStillRefused() {
        try {
            handshake(PinOrSystem(AndroidLike(trusts = false)) { setOf(pin) })
        } catch (_: CertificateException) {
            return
        }
        throw AssertionError("an unknown certificate passed")
    }
}
