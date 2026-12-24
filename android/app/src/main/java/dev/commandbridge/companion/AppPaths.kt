package dev.commandbridge.companion

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI

/**
 * Spec 049: every address the app can reach the bridge on, from ONE pairing. The server hands the app
 * its current paths on every connect (and whenever they change), so a new tunnel URL needs no re-pair.
 * JJ: *"Wi-Fi, and ngrok is the fallback, and then Tailscale ... I just open the app and it
 * works."* Pure, so it is unit-tested on the JVM; storage and probing live in [Paths].
 */
/** `pin` is the SHA-256 of the home listener's certificate, on the `lan` path only ([Net]). */
data class AppPath(val kind: String, val url: String, val pin: String? = null)

object PathSet {
    /** The order the app tries them. `tunnel` is any other https front (cloudflared, a proxy). */
    val ORDER = listOf("lan", "ngrok", "tunnel", "tailscale")

    /**
     * One path, validated (FR4): `lan` only as `https://<RFC 1918 IPv4>:<port>` WITH the pin of the certificate
     * it answers with (no address is ever built into the app; the pin is how it trusts the PC), every other kind
     * only as an https origin, without a pin. Null for anything else.
     */
    fun validate(kind: String, url: String, pin: String? = null): AppPath? {
        if (kind !in ORDER) return null
        if (kind == "lan") {
            if (!Net.validPin(pin)) return null
            return Protocol.lanOrigin(url)?.let { AppPath(kind, it, pin) }
        }
        return Protocol.httpsOrigin(url)?.let { AppPath(kind, it) }
    }

    /** Which kind an https front is, by its host. */
    fun classify(httpsUrl: String): String {
        val host = try { URI(httpsUrl).host?.lowercase() } catch (_: Exception) { null } ?: return "tunnel"
        return when {
            host.endsWith(".ts.net") -> "tailscale"
            NGROK_SUFFIXES.any { host.endsWith(it) } -> "ngrok"
            else -> "tunnel"
        }
    }
    private val NGROK_SUFFIXES = listOf(".ngrok-free.app", ".ngrok.app", ".ngrok.io", ".ngrok-free.dev", ".ngrok.dev")

    /** One per kind, in [ORDER]. */
    fun ordered(paths: List<AppPath>): List<AppPath> =
        ORDER.mapNotNull { k -> paths.firstOrNull { it.kind == k } }

    /**
     * The server's (or a pairing link's) paths REPLACE the stored entries of the kinds they name and
     * KEEP the others (FR3): a tunnel that is down right now may come back at the same address.
     */
    fun merge(stored: List<AppPath>, incoming: List<AppPath>): List<AppPath> {
        val named = incoming.map { it.kind }.toSet()
        return ordered(incoming + stored.filter { it.kind !in named })
    }

    /** What a pairing link carries: its `lan`, and its `base` classified by host. */
    fun fromPairLink(link: Protocol.PairLink): List<AppPath> = ordered(listOfNotNull(
        link.lan?.let { validate("lan", it, link.pin) },
        link.base?.let { validate(classify(it), it) },
    ))

    /**
     * The 0.8.0 prefs (`base` tunnel, `lan` home), read once so an update in place needs no re-pair. A home
     * address with no pin is dropped: the home path comes back with the next pairing.
     */
    fun fromLegacy(base: String?, lan: String?): List<AppPath> = ordered(listOfNotNull(
        lan?.let { validate("lan", it) },
        base?.let { validate(classify(it), it) },
    ))

    /** `[{kind, url, pin?}, …]` from the server; invalid entries are dropped, never trusted. */
    fun parse(arr: JSONArray?): List<AppPath> {
        if (arr == null) return emptyList()
        val out = ArrayList<AppPath>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            val pin = if (o.has("pin")) o.optString("pin") else null
            validate(o.optString("kind"), o.optString("url"), pin)?.let { out += it }
        }
        return ordered(out)
    }

    fun toJson(paths: List<AppPath>): String =
        JSONArray(paths.map { p ->
            JSONObject().put("kind", p.kind).put("url", p.url).also { o -> p.pin?.let { o.put("pin", it) } }
        }).toString()

    fun fromJson(s: String?): List<AppPath> =
        if (s.isNullOrEmpty()) emptyList() else try { parse(JSONArray(s)) } catch (_: Exception) { emptyList() }

    /**
     * Which path to use now (FR5): the first in order that answered; if none did, the first tunnel
     * (else home), so the page shows its error and the service backs off and retries as before.
     */
    fun choose(paths: List<AppPath>, answered: Set<String>): AppPath? {
        val o = ordered(paths)
        return o.firstOrNull { it.url in answered } ?: o.firstOrNull { it.kind != "lan" } ?: o.firstOrNull()
    }

    /** The word the page shows beside the version (FR6). */
    fun label(p: AppPath): String = if (p.kind == "lan") "home" else p.kind
}

/**
 * Spec 048: the neutral cover over the WebView until the CURRENT page is up. It drops when the page
 * says it is current (`fresh`), or at a deadline so a server too old to say so still shows its page.
 * While a page is loading the deadline is pushed out, so a fallback never uncovers the old document
 * mid-navigation. Pure, with an injected clock.
 */
class CoverState {
    companion object {
        /** After he comes back: a current page says `fresh` within a round trip. */
        const val ON_RETURN_MS = 3000L
        /** After a main-frame load finished, for an older server whose page never says `fresh`. */
        const val AFTER_LOAD_MS = 2500L
        /** The longest a load may keep the cover up, so a hung load never leaves him on a splash. */
        const val LOADING_MAX_MS = 10000L
    }

    var shown = false
        private set
    var deadline: Long? = null
        private set

    fun show(now: Long, ms: Long = ON_RETURN_MS) { shown = true; deadline = now + ms }
    fun pageStarted(now: Long) { if (shown) deadline = now + LOADING_MAX_MS }
    fun pageFinished(now: Long) { if (shown) deadline = now + AFTER_LOAD_MS }
    fun fresh() { shown = false; deadline = null }
    fun due(now: Long): Boolean = shown && deadline.let { it != null && now >= it }
}
