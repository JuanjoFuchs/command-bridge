package dev.commandbridge.companion

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** A reply typed into an agent's notification, and the notification's mute button. */
class RepliesTest {
    private fun ack(ref: String) = JSONObject().put("type", "typed_ack").put("ref", ref)
    private fun refused(ref: String, code: String) = JSONObject().put("type", "typed_refused").put("ref", ref).put("code", code)

    @Test fun theLineNamesTheAgentTheNotificationIsFrom() {
        val m = Replies.message(Replies().start("vela", "on it"), 5L)
        assertEquals(listOf("typed", "on it", "vela", "n1"), listOf("type", "text", "lane", "ref").map { m.getString(it) })
        assertEquals(5L, m.getLong("sent_at"))
    }

    @Test fun theServersAnswerSaysWhetherItWent() {
        val r = Replies()
        val one = r.start("vela", "on it")
        val two = r.start("magnus", "yes")
        assertEquals(Replies.Result(two, false, "Not sent: Magnus isn't here"), r.answer(refused(two.ref, "unknown_lane")))
        assertEquals(Replies.Result(one, true, "Sent to Vela"), r.answer(ack(one.ref)))
        assertNull("answered once", r.answer(ack(one.ref)))
        assertNull("not ours", r.answer(JSONObject().put("type", "turn").put("ref", two.ref)))
        assertEquals("Not sent", r.answer(refused(r.start("vela", "x").ref, "brand_new"))!!.words)
    }

    @Test fun theSameWordsUnansweredAreTheSameSendAndAnsweredOnesAreNot() {
        val r = Replies()
        val first = r.start("vela", "yes")
        assertFalse(r.unanswered(first.ref)!!.taken)
        assertEquals(first, r.start("vela", "yes"))
        assertNotEquals("another agent", first.ref, r.start("magnus", "yes").ref)
        r.answer(ack(first.ref))
        assertNull(r.unanswered(first.ref))
        assertNotEquals("he said yes again", first.ref, r.start("vela", "yes").ref)
    }

    @Test fun theButtonSaysWhatATapDoesAndIsGoneWithTheOrbOff() {
        assertEquals(MuteButton.Shown.MUTE, MuteButton.shown(channelOpen = true, muted = false))
        assertEquals(MuteButton.Shown.UNMUTE, MuteButton.shown(channelOpen = true, muted = true))
        for (muted in listOf(true, false)) assertEquals(MuteButton.Shown.NONE, MuteButton.shown(channelOpen = false, muted = muted))
    }

    @Test fun unmutingWantsTheOrbOnThePhoneUnlockedAndAConnection() {
        assertTrue(MuteButton.mayUnmute(channelOpen = true, locked = false, connected = true))
        assertFalse(MuteButton.mayUnmute(channelOpen = false, locked = false, connected = true))
        assertFalse(MuteButton.mayUnmute(channelOpen = true, locked = true, connected = true))
        assertFalse(MuteButton.mayUnmute(channelOpen = true, locked = false, connected = false))
    }
}
