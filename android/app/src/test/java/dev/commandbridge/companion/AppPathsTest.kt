package dev.commandbridge.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Spec 049 AC3/AC4 (every path from one pairing) and spec 048 AC3 (the cover's timing rule). */
class AppPathsTest {
    private val pin = "ab".repeat(32)
    private val lan = AppPath("lan", "https://192.168.1.42:8765", pin)
    private val ngrok = AppPath("ngrok", "https://abc.ngrok-free.app")
    private val ts = AppPath("tailscale", "https://pc.tail1.ts.net")
    private val other = AppPath("tunnel", "https://bridge.example.com")

    @Test fun theOrderIsHomeThenNgrokThenAnotherTunnelThenTailscale() {
        assertEquals(listOf(lan, ngrok, other, ts), PathSet.ordered(listOf(ts, other, ngrok, lan)))
    }

    @Test fun eachPathIsValidatedForItsKind() {
        assertEquals(lan, PathSet.validate("lan", "https://192.168.1.42:8765/", pin))
        assertNull(PathSet.validate("lan", "http://192.168.1.42:8765", pin))  // the home path is https only
        assertNull(PathSet.validate("lan", "https://192.168.1.42:8765"))      // and never without its pin
        assertNull(PathSet.validate("lan", "https://192.168.1.42:8765", "AB".repeat(32)))  // a pin is lowercase hex
        assertNull(PathSet.validate("lan", "https://8.8.8.8:8765", pin))       // and private only
        assertNull(PathSet.validate("lan", "https://192.168.1.42", pin))      // with a port
        assertNull(PathSet.validate("ngrok", "https://abc.ngrok-free.app", pin)?.pin)  // a pin rides the home path only
        assertNull(PathSet.validate("ngrok", "http://abc.ngrok-free.app"))     // a tunnel is https only
        assertNull(PathSet.validate("ftp", "https://x.app"))                    // an unknown kind
        assertEquals(ts, PathSet.validate("tailscale", "https://pc.tail1.ts.net/some/path"))
    }

    @Test fun theServerReplacesTheKindsItNamesAndKeepsTheRest() {
        val stored = listOf(lan, AppPath("ngrok", "https://old.ngrok-free.app"))
        // A new free-ngrok URL replaces the old one; the home address it didn't name stays.
        assertEquals(listOf(lan, ngrok, ts), PathSet.merge(stored, listOf(ngrok, ts)))
        assertEquals(stored, PathSet.merge(stored, emptyList()))
    }

    @Test fun aPairLinksBaseIsClassifiedByHost() {
        assertEquals("tailscale", PathSet.classify("https://pc.tail1.ts.net"))
        assertEquals("ngrok", PathSet.classify("https://abc.ngrok-free.app"))
        assertEquals("tunnel", PathSet.classify("https://bridge.example.com"))
        val link = Protocol.parsePairLink("commandbridge://pair?base=https%3A%2F%2Fpc.tail1.ts.net" +
            "&lan=https%3A%2F%2F192.168.1.42%3A8765&pin=$pin&code=c")!!
        assertEquals(listOf(lan, ts), PathSet.fromPairLink(link))
    }

    @Test fun the080PrefsKeepTheirTunnelAndDropThePlainHttpHome() {
        // A home address with no pin is dropped, and comes back with the next pairing.
        assertEquals(listOf(ngrok), PathSet.fromLegacy("https://abc.ngrok-free.app", "http://192.168.1.42:8765"))
        assertEquals(emptyList<AppPath>(), PathSet.fromLegacy(null, "http://192.168.1.42:8765"))
        assertEquals(emptyList<AppPath>(), PathSet.fromLegacy("http://not-https.example", null))
    }

    @Test fun theServersHomePathCarriesItsPinAndOneWithoutIsDropped() {
        val arr = org.json.JSONArray()
            .put(org.json.JSONObject().put("kind", "lan").put("url", "https://192.168.1.43:8765").put("pin", pin))
            .put(org.json.JSONObject().put("kind", "lan").put("url", "https://192.168.1.44:8765"))
            .put(org.json.JSONObject().put("kind", "tailscale").put("url", "https://pc.tail1.ts.net"))
        assertEquals(listOf(AppPath("lan", "https://192.168.1.43:8765", pin), ts), PathSet.parse(arr))
    }

    @Test fun storedPathsRoundTripAndBadStorageIsEmpty() {
        val all = listOf(lan, ngrok, ts)
        assertEquals(all, PathSet.fromJson(PathSet.toJson(all)))
        assertEquals(emptyList<AppPath>(), PathSet.fromJson("not json"))
        assertEquals(emptyList<AppPath>(), PathSet.fromJson(null))
    }

    @Test fun theFirstAnsweringPathInOrderWins() {                          // AC4
        val all = listOf(ts, ngrok, lan)
        assertEquals(lan, PathSet.choose(all, setOf(lan.url, ngrok.url, ts.url)))
        assertEquals(ngrok, PathSet.choose(all, setOf(ngrok.url, ts.url)))   // away from home
        assertEquals(ts, PathSet.choose(all, setOf(ts.url)))                 // ngrok down
    }

    @Test fun noneAnsweringFallsBackToTheFirstTunnelElseHome() {            // AC4
        assertEquals(ngrok, PathSet.choose(listOf(lan, ngrok, ts), emptySet()))
        assertEquals(lan, PathSet.choose(listOf(lan), emptySet()))
        assertNull(PathSet.choose(emptyList(), emptySet()))
    }

    @Test fun thePageIsToldHomeOrTheTunnelKind() {
        assertEquals("home", PathSet.label(lan))
        assertEquals("ngrok", PathSet.label(ngrok))
        assertEquals("tailscale", PathSet.label(ts))
    }

    // --- spec 048: the cover --------------------------------------------------------------------
    @Test fun theCoverDropsWhenThePageSaysItIsCurrent() {
        val c = CoverState()
        c.show(0, CoverState.ON_RETURN_MS)
        assertFalse(c.due(1000))
        c.fresh()
        assertFalse(c.shown)
        assertFalse(c.due(1_000_000))
    }

    @Test fun anOlderServerStillGetsItsPageShownAfterTheFallback() {
        val c = CoverState()
        c.show(0, CoverState.ON_RETURN_MS)
        assertTrue(c.due(CoverState.ON_RETURN_MS))
    }

    @Test fun aLoadInProgressNeverUncoversTheOldDocument() {
        val c = CoverState()
        c.show(0, CoverState.ON_RETURN_MS)
        c.pageStarted(2000)                                   // a stale page reloading itself
        assertFalse(c.due(CoverState.ON_RETURN_MS + 1))       // the return fallback no longer applies
        c.pageFinished(4000)
        assertFalse(c.due(4000 + CoverState.AFTER_LOAD_MS - 1))
        assertTrue(c.due(4000 + CoverState.AFTER_LOAD_MS))
        // ...and a hung load is capped.
        val h = CoverState(); h.show(0); h.pageStarted(0)
        assertTrue(h.due(CoverState.LOADING_MAX_MS))
    }

    @Test fun aHiddenCoverIgnoresPageEvents() {
        val c = CoverState()
        c.pageStarted(0); c.pageFinished(0)
        assertFalse(c.shown)
        assertFalse(c.due(1_000_000))
    }
}
