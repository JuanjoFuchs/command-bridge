package dev.commandbridge.companion

import org.json.JSONObject

/**
 * What the app can see of whether a clip came out where he could hear it, carried on its `played` receipt.
 *
 * A track's playhead reaching its last frame proves the mixer took the audio, not that it was heard: it advances just
 * the same into a stream at volume 0, a muted stream, or the earpiece of a phone lying on a desk. The receipt used to
 * say `played` on the playhead alone, so a clip he never heard was counted heard and its agent built on it. Now each
 * receipt names what the app saw (the server stamps it), and a clip the app KNOWS could not be heard comes back cut
 * `inaudible`, so its agent is told he did not get it.
 *
 * Pure, so the rule is tested on the JVM; VoiceService reads the platform and hands the facts in.
 */
object Audible {
    data class Facts(
        /** AudioDeviceInfo type the track actually played to (AudioTrack.getRoutedDevice), null if Android named none. */
        val routed: Int?,
        /** The voice-call stream's volume, its minimum and maximum (USAGE_VOICE_COMMUNICATION plays on that stream). */
        val volume: Int,
        val volumeMin: Int,
        val volumeMax: Int,
        /** AudioManager.isStreamMute on that stream. */
        val streamMuted: Boolean,
        /** AudioManager.getMode(): 3 is MODE_IN_COMMUNICATION, the mode the call route needs. */
        val mode: Int,
        /** The communication device's type, null below API 31 or when none is set. */
        val commDevice: Int?,
        /** The output the server asked for (spec 044), null if it named none. */
        val wanted: Int?,
        /** AudioTrack.getUnderrunCount: each one is a gap of silence. */
        val underruns: Int,
        /** PowerManager.isInteractive. */
        val screenOn: Boolean,
    )

    /**
     * Why a clip could not have been heard, or null when nothing the app sees says so. Only what is certain: a muted
     * stream, a volume at zero, or an earpiece he never picked (the server routes to a headset or the loudspeaker,
     * never the earpiece by itself). No routed device is not certain (Android names none on some builds), so it only
     * rides in the facts.
     */
    fun inaudible(f: Facts): String? = when {
        f.streamMuted -> "muted"
        f.volume <= 0 -> "volume_0"
        f.routed == AudioRoute.TYPE_BUILTIN_EARPIECE && f.wanted != AudioRoute.TYPE_BUILTIN_EARPIECE -> "earpiece"
        else -> null
    }

    /** The receipt's `out` block, every field always present (null when unknown), so the server can stamp it as is. */
    fun json(f: Facts): JSONObject = JSONObject()
        .put("routed", f.routed ?: JSONObject.NULL)
        .put("volume", f.volume).put("volume_min", f.volumeMin).put("volume_max", f.volumeMax)
        .put("stream_muted", f.streamMuted)
        .put("mode", f.mode)
        .put("comm_device", f.commDevice ?: JSONObject.NULL)
        .put("wanted", f.wanted ?: JSONObject.NULL)
        .put("underruns", f.underruns)
        .put("screen_on", f.screenOn)
}
