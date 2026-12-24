package dev.commandbridge.companion

import android.content.SharedPreferences
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit

/**
 * Specs 034 and 049: which of his paths is usable right now, and the paths themselves.
 *
 * Every stored path is probed AT ONCE with one authenticated `/status` (the device key, never a
 * token), and the first in order that answers wins: home Wi-Fi, then ngrok, then another tunnel, then
 * Tailscale. On another network the private address simply doesn't answer, and a dead tunnel URL
 * fails at its own timeout, so the wait is the slowest probe, not their sum. Blocking: call it off
 * the main thread.
 */
object Paths {
    private const val LAN_TIMEOUT_MS = 1500L
    /** A tunnel crosses the internet (and a TLS handshake); give it longer than the LAN. */
    private const val TUNNEL_TIMEOUT_MS = 3000L
    private const val PREF_PATHS = "paths"

    private fun client(ms: Long) = Net.client(OkHttpClient.Builder()
        .connectTimeout(ms, TimeUnit.MILLISECONDS)
        .readTimeout(ms, TimeUnit.MILLISECONDS)
        .callTimeout(ms * 2, TimeUnit.MILLISECONDS))
    private val lanProbe = client(LAN_TIMEOUT_MS)
    private val tunnelProbe = client(TUNNEL_TIMEOUT_MS)
    private val pool = Executors.newCachedThreadPool { r -> Thread(r, "cb-probe").apply { isDaemon = true } }

    fun answers(p: AppPath, deviceKey: String): Boolean = try {
        (if (p.kind == "lan") lanProbe else tunnelProbe)
            .newCall(Request.Builder().url("${p.url}/status").header(Protocol.DEVICE_HEADER, deviceKey).build())
            .execute().use { it.code == 200 }
    } catch (_: Exception) { false }

    /** The path to use for this moment (FR5), or null with nothing stored. */
    fun pick(paths: List<AppPath>, deviceKey: String?): AppPath? {
        val ordered = PathSet.ordered(paths)
        if (ordered.isEmpty() || deviceKey == null) return null
        val probes: List<Pair<AppPath, Future<Boolean>>> = ordered.map { p -> p to pool.submit<Boolean> { answers(p, deviceKey) } }
        // In order: a reachable home Wi-Fi returns at once, without waiting for a tunnel's timeout.
        for ((p, f) in probes) {
            val ok = try { f.get(TUNNEL_TIMEOUT_MS * 2 + 500, TimeUnit.MILLISECONDS) } catch (_: Exception) { false }
            if (ok) return p
        }
        return PathSet.choose(ordered, emptySet())
    }

    // --- storage (SharedPreferences "cb") ---------------------------------------------------------
    /** Every stored path, in order. The 0.8.0 `base`/`lan` are read once as the initial set (FR3). */
    @Synchronized fun load(prefs: SharedPreferences): List<AppPath> {
        val stored = prefs.getString(PREF_PATHS, null)
        if (stored != null) return trusted(PathSet.fromJson(stored))
        val legacy = PathSet.fromLegacy(prefs.getString("base", null), prefs.getString("lan", null))
        if (legacy.isNotEmpty()) prefs.edit().putString(PREF_PATHS, PathSet.toJson(legacy)).apply()
        return trusted(legacy)
    }

    /** Learn paths from the server or a pairing link: merged by kind, then stored. */
    @Synchronized fun learn(prefs: SharedPreferences, incoming: List<AppPath>): List<AppPath> {
        val merged = PathSet.merge(load(prefs), incoming)
        prefs.edit().putString(PREF_PATHS, PathSet.toJson(merged)).apply()
        return trusted(merged)
    }

    /** The home path's pin is what [Net] trusts, so it follows every load and every learn. */
    private fun trusted(paths: List<AppPath>): List<AppPath> {
        Net.pins = paths.mapNotNull { it.pin }.toSet()
        return paths
    }
}
