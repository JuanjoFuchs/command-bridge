package dev.commandbridge.companion

import org.json.JSONArray
import org.json.JSONObject

/**
 * Spec 044: the app as a dumb wrapper. These are the primitives the SERVER drives — what Android
 * forces to be native — and the wire format for them. No decision is made here: WHEN to hold the mic
 * or the call, which output to use, what to notify, all live in the server (command_bridge/native.py),
 * so changing them ships without an APK. Pure, so it is unit-tested on the JVM.
 */
object Primitives {
    /** The primitive protocol this app speaks. Bump only when an op's meaning changes. */
    const val PROTOCOL = 1

    /**
     * The ops this app can carry out. The server never sends one that is not listed. `reply` is no directive: it says a
     * `notify` may name the agent it is from (`lane`), and he can answer that agent from it.
     */
    val OPS = listOf("audio", "notify", "notify_cancel", "awake", "unread", "paths", "reply")

    sealed class Directive {
        /** Hold the mic or not, call mode or not, on this output type (null = leave the route). */
        data class Audio(val mic: Boolean, val call: Boolean, val device: Int?) : Directive()
        /** One notification per key; `quiet` peeks without sound, `alert` rings. */
        data class Notify(val key: String, val quiet: Boolean, val title: String, val text: String,
                          val lane: String = "") : Directive()
        data class NotifyCancel(val key: String) : Directive()
        /** Keep the screen on while the app is in front. */
        data class Awake(val on: Boolean) : Directive()
        /**
         * Spec 047: one lane's unread count — a notification carrying the number the launcher turns
         * into its badge; `count == 0` clears it. `alert` rings; otherwise it updates silently.
         */
        data class Unread(val lane: String, val count: Int, val title: String, val text: String,
                          val color: String?, val alert: Boolean) : Directive()
        /** Spec 049: every address the server can be reached on, already validated. */
        data class PathsUpdate(val paths: List<AppPath>) : Directive()
    }

    /** The `native` block of the app's `hello`. */
    fun hello(app: String): JSONObject =
        JSONObject().put("protocol", PROTOCOL).put("ops", JSONArray(OPS)).put("app", app)

    /** Does the server drive us? Only when its `hello_ack` answers with a protocol. */
    fun driven(ack: JSONObject): Boolean = (ack.optJSONObject("native")?.optInt("protocol", 0) ?: 0) >= 1

    /** A `{"type":"native","op":…}` message → a directive; null for anything else or an unknown op. */
    fun parse(msg: JSONObject): Directive? {
        if (msg.optString("type") != "native") return null
        return when (msg.optString("op")) {
            "audio" -> Directive.Audio(
                mic = msg.optBoolean("mic"), call = msg.optBoolean("call"),
                device = if (msg.has("device") && !msg.isNull("device")) msg.optInt("device") else null)
            "notify" -> {
                val key = msg.optString("key")
                if (key.isEmpty()) null
                else Directive.Notify(key, msg.optString("style") == "quiet",
                    msg.optString("title"), msg.optString("text"), msg.optString("lane"))
            }
            "notify_cancel" -> msg.optString("key").takeIf { it.isNotEmpty() }?.let { Directive.NotifyCancel(it) }
            "awake" -> Directive.Awake(msg.optBoolean("on"))
            "unread" -> {
                val lane = msg.optString("lane")
                if (lane.isEmpty()) null
                else Directive.Unread(lane, maxOf(0, msg.optInt("count", 0)), msg.optString("title"),
                    msg.optString("text"),
                    if (msg.isNull("color")) null else msg.optString("color").takeIf { it.isNotEmpty() },
                    msg.optBoolean("alert"))
            }
            "paths" -> Directive.PathsUpdate(PathSet.parse(msg.optJSONArray("paths")))
            else -> null
        }
    }

    /**
     * Spec 047: an unread notification is addressed by (tag, id) — the tag carries the lane, so no
     * lane can ever collide with another lane or with any other notification's numeric id.
     */
    const val UNREAD_ID = 5
    /** An agent's own notification, the same way: no two agents share one, so a reply can't reach the wrong agent. */
    const val SPOKEN_ID = 6
    fun spokenTag(lane: String): String = "spoken:$lane"
    fun unreadTag(lane: String): String = "unread:$lane"

    /**
     * A stable Android notification id per key, so a repeat replaces rather than stacks. The two
     * keys the server uses today keep the ids the app always used (2 spoken, 4 heard).
     */
    fun notificationId(key: String): Int = when (key) {
        "speak" -> 2
        "heard" -> 4
        else -> 3000 + (key.hashCode() and 0xfff)
    }

    /** What the app holds now (FR2). Sent only when it differs from the last one sent. */
    data class Report(
        val foreground: Boolean, val devices: List<Int>, val mic: Boolean, val call: Boolean,
        val device: Int?, val micError: String?,
        /** The default network's transport (heard_via, JJ: "Over the internet or the Wi-Fi"), or null. */
        val network: String? = null,
    ) {
        fun toJson(): JSONObject = JSONObject().put("type", "native_state").put("foreground", foreground)
            .put("devices", JSONArray(devices)).put("mic", mic).put("call", call)
            .put("device", device ?: JSONObject.NULL).put("mic_error", micError ?: JSONObject.NULL)
            .put("network", network ?: JSONObject.NULL)
    }

    /**
     * The default network's transport as the server's heard_via names it: "wifi", "cellular", "ethernet", or null when
     * Android reports none of those (a VPN alone, no network). Wi-Fi first: a phone on Wi-Fi with mobile data kept up
     * routes its default network over Wi-Fi, and that network's capabilities say so. Pure, so the JVM tests reach it.
     */
    fun transportName(wifi: Boolean, cellular: Boolean, ethernet: Boolean): String? = when {
        wifi -> "wifi"
        ethernet -> "ethernet"
        cellular -> "cellular"
        else -> null
    }
}
