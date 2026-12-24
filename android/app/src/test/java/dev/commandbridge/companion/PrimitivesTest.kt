package dev.commandbridge.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Spec 044 AC7: the app's half of the primitive protocol — parse, ignore the unknown, say what it can do. */
class PrimitivesTest {
    private fun j(s: String) = JSONObject(s)

    @Test fun theHelloListsTheProtocolAndOps() {
        val h = Primitives.hello("0.8.0")
        assertEquals(1, h.getInt("protocol"))
        assertEquals("0.8.0", h.getString("app"))
        val ops = (0 until h.getJSONArray("ops").length()).map { h.getJSONArray("ops").getString(it) }
        // Spec 047 `unread`, spec 049 `paths`: an older server never sends either.
        assertEquals(listOf("audio", "notify", "notify_cancel", "awake", "unread", "paths", "reply"), ops)
    }

    @Test fun aNotificationNamesItsAgentOnlyWhenTheServerSays() {
        assertEquals(Primitives.Directive.Notify("speak:vela", false, "Vela", "done", "vela"), Primitives.parse(
            j("""{"type":"native","op":"notify","key":"speak:vela","style":"alert","title":"Vela","text":"done","lane":"vela"}""")))
        assertEquals("", (Primitives.parse(j("""{"type":"native","op":"notify","key":"speak","title":"Vela","text":"done"}"""))
            as Primitives.Directive.Notify).lane)
        assertTrue(Primitives.spokenTag("vela") != Primitives.spokenTag("magnus"))
    }

    @Test fun anUnreadCountParses() {                                       // spec 047 AC3
        val d = Primitives.parse(j("""{"type":"native","op":"unread","lane":"magnus","count":2,
            "title":"Magnus · 2 waiting","text":"the build is green","color":"#4f9dff","alert":true}"""))
        assertEquals(Primitives.Directive.Unread("magnus", 2, "Magnus · 2 waiting", "the build is green",
            "#4f9dff", alert = true), d)
        // count 0 clears; a missing colour is none; no lane is no directive.
        assertEquals(Primitives.Directive.Unread("kepler", 0, "", "", null, alert = false),
            Primitives.parse(j("""{"type":"native","op":"unread","lane":"kepler","count":0,"color":null}""")))
        assertNull(Primitives.parse(j("""{"type":"native","op":"unread","count":3}""")))
    }

    @Test fun eachLaneHasItsOwnUnreadNotification() {                       // spec 047 AC3
        assertEquals("unread:magnus", Primitives.unreadTag("magnus"))
        assertTrue(Primitives.unreadTag("magnus") != Primitives.unreadTag("kepler"))
    }

    @Test fun thePathsDirectiveKeepsOnlyValidPaths() {                      // spec 049 AC3
        val pin = "ab".repeat(32)
        val d = Primitives.parse(j("""{"type":"native","op":"paths","paths":[
            {"kind":"tailscale","url":"https://pc.tail1.ts.net"},
            {"kind":"lan","url":"https://192.168.1.42:8765","pin":"$pin"},
            {"kind":"ngrok","url":"http://evil.example"},
            {"kind":"lan","url":"http://192.168.1.42:8765"},
            {"kind":"lan","url":"https://8.8.8.8:8765","pin":"$pin"}]}""")) as Primitives.Directive.PathsUpdate
        assertEquals(listOf(AppPath("lan", "https://192.168.1.42:8765", pin), AppPath("tailscale", "https://pc.tail1.ts.net")),
            d.paths)
    }

    @Test fun drivenOnlyWhenTheAckSaysSo() {
        assertTrue(Primitives.driven(j("""{"type":"hello_ack","native":{"protocol":1}}""")))
        assertFalse(Primitives.driven(j("""{"type":"hello_ack","server_sample_rate":16000}""")))
        assertFalse(Primitives.driven(j("""{"type":"hello_ack","native":{"protocol":0}}""")))
    }

    @Test fun theOrbOffDirectiveParses() {                       // the spec 043 fix, server-side
        assertEquals(Primitives.Directive.Audio(mic = false, call = false, device = null),
            Primitives.parse(j("""{"type":"native","op":"audio","mic":false,"call":false,"device":null}""")))
        assertEquals(Primitives.Directive.Audio(mic = true, call = true, device = 7),
            Primitives.parse(j("""{"type":"native","op":"audio","mic":true,"call":true,"device":7}""")))
    }

    @Test fun heardYouParsesAsAQuietNotification() {             // the spec 040 feature, server-side
        val d = Primitives.parse(j("""{"type":"native","op":"notify","key":"heard","style":"quiet",
            "title":"Heard you → Magnus","text":"turn the oven off"}"""))
        assertEquals(Primitives.Directive.Notify("heard", true, "Heard you → Magnus", "turn the oven off"), d)
        assertEquals(4, Primitives.notificationId("heard"))       // the id 0.7.0 used: replaces, never stacks
        assertEquals(2, Primitives.notificationId("speak"))
    }

    @Test fun anUnknownOpOrANonNativeMessageIsIgnored() {
        assertNull(Primitives.parse(j("""{"type":"native","op":"vibrate"}""")))
        assertNull(Primitives.parse(j("""{"type":"turn","text":"x"}""")))
        assertNull(Primitives.parse(j("""{"type":"native","op":"notify","key":""}""")))
    }

    @Test fun awakeAndCancelParse() {
        assertEquals(Primitives.Directive.Awake(true), Primitives.parse(j("""{"type":"native","op":"awake","on":true}""")))
        assertEquals(Primitives.Directive.NotifyCancel("speak"),
            Primitives.parse(j("""{"type":"native","op":"notify_cancel","key":"speak"}""")))
    }

    @Test fun theReportIsWhatTheServerReads() {
        val r = Primitives.Report(false, listOf(2, 7), mic = true, call = true, device = 7, micError = null).toJson()
        assertEquals("native_state", r.getString("type"))
        assertEquals(7, r.getInt("device"))
        assertTrue(r.isNull("mic_error"))
        // Equal reports compare equal: the service sends only on a change.
        assertEquals(Primitives.Report(true, listOf(2), false, false, null, null),
            Primitives.Report(true, listOf(2), false, false, null, null))
    }

    @Test fun theReportCarriesTheNetworkTransportOrNull() {
        // heard_via (JJ: "Over the internet or the Wi-Fi"): the server reads `network`.
        val on = Primitives.Report(false, listOf(2), true, true, 2, null, network = "wifi").toJson()
        assertEquals("wifi", on.getString("network"))
        val off = Primitives.Report(false, listOf(2), true, true, 2, null).toJson()
        assertTrue("no transport known is sent as null, never guessed", off.isNull("network"))
        // A transport change alone is a change, so it is sent.
        assertTrue(Primitives.Report(false, listOf(2), true, true, 2, null, "wifi") !=
            Primitives.Report(false, listOf(2), true, true, 2, null, "cellular"))
    }

    @Test fun theTransportIsNamedOnlyFromWhatAndroidReports() {
        assertEquals("wifi", Primitives.transportName(wifi = true, cellular = true, ethernet = false))
        assertEquals("cellular", Primitives.transportName(wifi = false, cellular = true, ethernet = false))
        assertEquals("ethernet", Primitives.transportName(wifi = false, cellular = false, ethernet = true))
        assertEquals(null, Primitives.transportName(wifi = false, cellular = false, ethernet = false))
    }

    @Test fun aSplitDirectiveReleasesBeforeItAcquires() {
        // Mic off but call kept: only the mic goes.
        assertEquals(listOf(CallHold.Step.RELEASE_MIC),
            CallHold.plan(wantMic = false, wantCall = true, micHeld = true, routed = true))
        assertEquals(listOf(CallHold.Step.ROUTE, CallHold.Step.OPEN_MIC),
            CallHold.plan(wantMic = true, wantCall = true, micHeld = false, routed = false))
    }
}
