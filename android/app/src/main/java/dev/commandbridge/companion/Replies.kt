package dev.commandbridge.companion

import org.json.JSONObject

/**
 * What he types into an agent's notification, from the send to the server's answer. Pure, so it is unit-tested on the
 * JVM: the service only shows what this says.
 */
class Replies {
    data class Sent(val ref: String, val lane: String, val text: String)

    /** One line's end: `taken` when it became a turn, and the words that say so. */
    data class Result(val sent: Sent, val taken: Boolean, val words: String)

    private val waiting = LinkedHashMap<String, Sent>()
    private var count = 0

    /** The same words to the same agent, still unanswered, are the same send: the server makes one turn of them. */
    @Synchronized fun start(lane: String, text: String): Sent {
        waiting.values.firstOrNull { it.lane == lane && it.text == text }?.let { return it }
        val s = Sent("n${++count}", lane, text)
        waiting[s.ref] = s
        while (waiting.size > KEPT) waiting.remove(waiting.keys.first())
        return s
    }

    /** The server's `typed_ack` or `typed_refused`, matched to its line; null for anything else. */
    @Synchronized fun answer(msg: JSONObject): Result? {
        val taken = when (msg.optString("type")) { "typed_ack" -> true; "typed_refused" -> false; else -> return null }
        val sent = waiting.remove(msg.optString("ref")) ?: return null
        return Result(sent, taken, if (taken) "Sent to ${title(sent.lane)}" else refusal(msg.optString("code"), sent.lane))
    }

    /** No answer came in [CONFIRM_MS]: say so and keep waiting, so sending it again is the same send. */
    @Synchronized fun unanswered(ref: String): Result? =
        waiting[ref]?.let { Result(it, false, "Not confirmed. Send it again?") }

    companion object {
        /** As long as the page waits for the same answer (TYPED_CONFIRM_MS). */
        const val CONFIRM_MS = 6_000L
        private const val KEPT = 20

        fun title(lane: String): String = lane.replaceFirstChar { it.uppercase() }

        /** `lane` is the agent the notification is from; the server puts the line there and moves him nowhere. */
        fun message(s: Sent, now: Long): JSONObject = JSONObject().put("type", "typed").put("text", s.text)
            .put("ref", s.ref).put("lane", s.lane).put("sent_at", now)

        fun refusal(code: String, lane: String): String = when (code) {
            "unknown_lane" -> "Not sent: ${title(lane)} isn't here"
            "too_long" -> "Not sent: that's too long"
            "muted" -> "Not sent: you're muted"
            "orb_off" -> "Not sent: the conversation is off"
            else -> "Not sent"
        }
    }
}

/** What a notification's mute button may say and do. */
object MuteButton {
    enum class Shown { MUTE, UNMUTE, NONE }

    /** None with the orb off: nothing in a notification ever opens the mic, and there is nothing to mute. */
    fun shown(channelOpen: Boolean, muted: Boolean): Shown =
        if (!channelOpen) Shown.NONE else if (muted) Shown.UNMUTE else Shown.MUTE

    /** A tap on a button that may be old. Mute is always taken; unmuting wants the orb on and the phone unlocked. */
    fun mayUnmute(channelOpen: Boolean, locked: Boolean, connected: Boolean): Boolean = channelOpen && !locked && connected
}
