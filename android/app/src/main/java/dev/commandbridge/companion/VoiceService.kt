package dev.commandbridge.companion

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.KeyguardManager
import android.app.PendingIntent
import android.app.RemoteInput
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Spec 030: the foreground service that OWNS the audio, so voice keeps working with another app in
 * front or the screen off. It is a second client of the page's socket (web/shell.html), speaking the
 * same messages: `hello`, the `muted`/`capturing`/`channel`/`speaking` controls, binary PCM16 frames
 * up, `audio_header` + bytes (or a streamed reply ending in `audio_end`) down, and a `played` receipt
 * per clip.
 */
class VoiceService : Service() {

    companion object {
        const val ACTION_START = "dev.commandbridge.companion.START"
        const val ACTION_STOP = "dev.commandbridge.companion.STOP"
        const val EXTRA_URL = "url"
        /** Paired: the device key. The paths themselves are read from storage (spec 049). */
        const val EXTRA_KEY = "device_key"
        private const val TAG = "CBVoice"
        private const val CH_SESSION = "session"
        private const val CH_SPEAK = "speak"
        private const val NOTIF_SESSION = 1
        private const val NOTIF_SPEAK = 2
        /** Spec 040: ONE notification for "heard you", updated per turn, so a burst never stacks. */
        private const val NOTIF_HEARD = 4
        private const val CH_HEARD = "heard"
        /** Spec 047: the per-lane unread counts the launcher badge is built from. */
        private const val CH_UNREAD = "unread"

        /** Read by the activity to paint status; written only by the service. */
        @Volatile var status: String = "stopped"
        @Volatile var running = false
        /** True while the activity is visible: a heads-up would only duplicate what is on screen. */
        @Volatile var appInFront = false
            set(v) {
                field = v
                // Spec 044: the server decides what to notify, so it has to know.
                instance?.let { s -> s.main.post { s.report() } }
            }
        /** The running service, so the activity's foreground changes reach its report. */
        @Volatile private var instance: VoiceService? = null
        /**
         * Spec 044: true once the server's `hello_ack` said it drives the primitive protocol. Then
         * every decision is the server's; until then (an older server) the frozen 0.7.1 fallback runs.
         */
        @Volatile var driven = false
        /** The server's `awake` directive: keep the screen on while the app is in front. */
        @Volatile var awakeWanted = false
        @Volatile var channelOpenNow = false
        /**
         * The page in the app's WebView paints from these (spec 032): `state` (running/channel) and
         * `clip` (start/end with the header). Set by the activity, called on the main thread.
         */
        @Volatile var listener: ((kind: String, json: String) -> Unit)? = null
        /** His taps in a notification: a reply to the agent it is from, and mute. Absolute, so an old one can't flip. */
        const val ACTION_REPLY = "dev.commandbridge.companion.REPLY"
        const val ACTION_MUTE = "dev.commandbridge.companion.MUTE"
        const val ACTION_UNMUTE = "dev.commandbridge.companion.UNMUTE"
        private const val EXTRA_REPLY_LANE = "reply_lane"
        private const val KEY_REPLY = "reply"
        const val ACTION_TOGGLE_CHANNEL = "dev.commandbridge.companion.TOGGLE_CHANNEL"
        /** Re-apply the output route after he picked one on the mic caret (spec 033 FR3). */
        const val ACTION_APPLY_ROUTE = "dev.commandbridge.companion.APPLY_ROUTE"
        /** SharedPreferences ("cb") key for the output he picked; absent = the automatic rule. */
        const val PREF_ROUTE = "route"
        /** The AudioDeviceInfo type the voice is routed to right now, or null when not running. */
        @Volatile var currentRoute: Int? = null

        fun stateJson(): String = JSONObject().put("running", running).put("channelOpen", running && channelOpenNow)
            .put("phase", if (!running) "idle" else "live").toString()
    }

    private val main = Handler(Looper.getMainLooper())
    private val http = Net.client(OkHttpClient.Builder().pingInterval(20, TimeUnit.SECONDS))
    // This service's own id, sent on every hello: the server closes this service's older socket when it comes back on
    // a new one after a dropped path, and never the app's WebView page or a laptop tab, which have their own.
    private val serviceId = "a" + java.util.UUID.randomUUID().toString().replace("-", "").take(16)
    private var endpoint: Protocol.Endpoint? = null
    private var socket: WebSocket? = null
    private val connected = AtomicBoolean(false)
    // Not `flags`: Service.onStartCommand has a `flags: Int` parameter that would shadow it there.
    private val session = SessionFlags()
    /** Per-lane hand counts, so a heads-up fires only when a count goes UP (review NICE 6). */
    private val handCounts = HashMap<String, Int>()
    @Volatile private var stopping = false
    private var backoff = 0L

    private val replies = Replies()
    /** What each agent's notification shows, so it can be posted again: its last words, and what became of his reply. */
    private class Spoken(val title: String, val text: String, val reply: String? = null)
    private val spoken = HashMap<String, Spoken>()          // main thread only
    /** He tapped Mute with no socket up: it goes out the moment one is. Never kept for an unmute. */
    @Volatile private var muteOwed = false

    private var record: AudioRecord? = null
    private var captureThread: Thread? = null
    private val speaking = SpeakingDetector()

    // --- playback: one clip at a time, in order (the page's drainClips) --------------------------
    private sealed class Item {
        abstract val header: JSONObject
        class Whole(override val header: JSONObject, val bytes: ByteArray) : Item()
        class Stream(override val header: JSONObject) : Item() {
            val parts = LinkedBlockingQueue<ByteArray>()
            @Volatile var done = false
            @Volatile var cut: String? = null
        }
    }
    private val queue = LinkedBlockingQueue<Item>()
    private var player: Thread? = null
    @Volatile private var currentTrack: AudioTrack? = null
    @Volatile private var currentCut: String? = null
    private var pendingHeader: JSONObject? = null
    private var streaming: Item.Stream? = null
    private val END = ByteArray(0)

    private var wakeLock: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            shutdown()
            return START_NOT_STICKY
        }
        // Before anything that can start the service: a tap on a notification it left behind must never open the mic.
        if (intent != null && intent.action in listOf(ACTION_REPLY, ACTION_MUTE, ACTION_UNMUTE)) {
            notificationTap(intent)
            if (!running) stopSelf()
            return START_NOT_STICKY
        }
        if (intent?.action == ACTION_TOGGLE_CHANNEL) {
            // The page's orb while the service runs: open/close the channel, the page's own semantics.
            // Spec 043: OFF also lets go of the call (mic, call mode, communication device), so the
            // phone and the car drop the call and his music resumes; ON takes it back. Main thread,
            // like every syncAudio, so two quick taps apply in order.
            if (running && driven) {
                // Spec 044: the page's socket was down, so its tap came here. Say it to the server on
                // ours; the server's `audio` directive does the rest. Nothing is decided here.
                val next = !session.channelOpen
                session.tapped(next, delivered = connected.get())
                if (!next) cutPlayback("channel_off")
                control("channel", next)
                publishState()
            } else if (running) {
                // The frozen 0.7.1 fallback for an older server (spec 044 FR8).
                val next = !session.channelOpen
                session.tapped(next, delivered = connected.get())
                if (!next) cutPlayback("channel_off")
                syncAudio()
                // The page's order on its own tap: the mic's state, then the channel.
                control("capturing", next && record != null)
                control("channel", next)
                if (!next && speaking.speaking) { speaking.reset(); control("speaking", false) }
                setStatus(when {
                    !next -> "channel off"
                    !connected.get() -> "reconnecting…"
                    micError != null -> "connected — $micError"
                    else -> "connected"
                })
            }
            return START_NOT_STICKY
        }
        if (intent?.action == ACTION_APPLY_ROUTE) {
            applyRoute()
            if (!running) stopSelf()
            return START_NOT_STICKY
        }
        // NOT sticky (review SHOULD 5): a system restart arrives with a null intent and no Start tap,
        // and Android 14 forbids a microphone service started from the background anyway.
        // Paired (spec 031): the device key, and every stored path (spec 049). Fallback (spec 030): a
        // pasted page URL with its token.
        val key = intent?.getStringExtra(EXTRA_KEY)
        val url = intent?.getStringExtra(EXTRA_URL)
        val stored = Paths.load(prefs)
        val paired = key != null && stored.isNotEmpty()
        val ep = when {
            // Paired: the path is picked on every connect (specs 034/049), so only a placeholder here.
            paired -> Protocol.pairedEndpoint(stored.first().url, key!!)
            url != null -> Protocol.parse(url)
            else -> { if (!running) stopSelf(); return START_NOT_STICKY }
        }
        if (ep == null) { status = "bad URL"; stopSelf(); return START_NOT_STICKY }
        if (running) return START_NOT_STICKY
        endpoint = ep
        deviceKey = if (paired) key else null
        createChannels()
        val notif = sessionNotification("connecting…")
        // Android 14+: a microphone FGS must be started while the app is visible (the Start tap).
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIF_SESSION, notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        } else {
            startForeground(NOTIF_SESSION, notif)
        }
        running = true
        stopping = false
        instance = this
        driven = false
        lastReport = null
        // Outputs coming and going are REPORTED (spec 044), with the orb off too, so the server's
        // route choice and the page's caret always see what the phone has.
        try { audioManager.registerAudioDeviceCallback(reportCallback, main) } catch (_: Exception) {}
        if (!transportRegistered) {
            try { connectivity.registerDefaultNetworkCallback(transportCallback); transportRegistered = true }
            catch (e: Exception) { Log.w(TAG, "transport", e) }
        }
        session.tapped(true, delivered = false)   // his Start tap opens the channel, as the page's first tap does
        wakeLock = (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "cb:voice").apply { acquire() }
        startPlayer()
        syncAudio()   // the channel is open: routing, then the mic (spec 043)
        if (record == null) {
            // Keep the service up for playback; the status already names why the mic is missing.
            Log.w(TAG, "capture unavailable: $status")
        }
        watchNetwork()
        connect()
        return START_NOT_STICKY
    }

    // --- the path: home Wi-Fi, ngrok, another tunnel, Tailscale (specs 034, 049) -----------------
    private val prefs by lazy { getSharedPreferences("cb", MODE_PRIVATE) }
    private var deviceKey: String? = null
    private var lastNetwork: android.net.Network? = null
    private var networkSeen = false
    private var networkRegistered = false
    private val connectivity by lazy { getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager }
    private val networkCallback = object : android.net.ConnectivityManager.NetworkCallback() {
        // Only a NEW default network acts. A lost one needs nothing: its socket fails on its own and
        // the reconnect re-picks; acting on both would start two reconnects.
        override fun onAvailable(network: android.net.Network) { main.post { networkChanged(network) } }
    }

    private fun watchNetwork() {
        // One path only: nothing to move between. A later `paths` directive calls this again.
        if (deviceKey == null || networkRegistered || Paths.load(prefs).size < 2) return
        try {
            connectivity.registerDefaultNetworkCallback(networkCallback)
            networkRegistered = true
        } catch (e: Exception) { Log.w(TAG, "network", e) }
    }

    /**
     * Wi-Fi ⇄ cellular (FR5): the socket on the old network is dead or on the wrong path, so drop it
     * and let the reconnect re-pick. The first callback after registering is the current network:
     * remembered, not acted on.
     */
    private fun networkChanged(network: android.net.Network) {
        if (!networkSeen) { networkSeen = true; lastNetwork = network; return }
        if (network == lastNetwork) return
        lastNetwork = network
        if (stopping || !running) return
        backoff = 0
        val s = socket
        if (s != null) s.cancel()   // its onFailure -> dropped -> connect(), which picks again
        else connect()
    }

    // --- the socket -------------------------------------------------------------------------------
    private fun connect() {
        val key = deviceKey
        if (key != null) {
            // Probing blocks (up to a tunnel's timeout), so pick off the main thread, then connect on it.
            setStatus("connecting…")
            Thread({
                val pick = Paths.pick(Paths.load(prefs), key)
                main.post {
                    if (stopping) return@post
                    if (pick == null) { dropped("no path"); return@post }
                    endpoint = Protocol.pairedEndpoint(pick.url, key)
                    open()
                }
            }, "cb-path").start()
            return
        }
        open()
    }

    private fun open() {
        val ep = endpoint ?: return
        setStatus("connecting…")
        val req = Request.Builder().url(ep.socketUrl).apply {
            ep.deviceKey?.let { header(Protocol.DEVICE_HEADER, it) }
        }.build()
        socket = http.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                connected.set(true)
                backoff = 0
                // Not driven until THIS server's ack says so (an old server never will), and the
                // first report after the ack goes out whatever was sent on the last socket.
                driven = false
                main.post { lastReport = null }
                // Spec 044: the primitives this app can carry out ride in the hello.
                send(Protocol.hello(serviceId, Primitives.hello(appVersion())))
                // Re-assert on every connect, as the page does (FR7) — but never `muted`: the app
                // adopts the session's mute, it does not undo one (review MUST 2).
                speaking.reset()
                for ((type, value) in session.onConnect()) control(type, value)
                // ...except his own tap on Mute while no socket was up.
                if (muteOwed) { muteOwed = false; control("muted", true) }
                setStatus(if (micError != null) "connected — $micError" else "connected")
            }
            override fun onMessage(webSocket: WebSocket, text: String) = onText(text)
            override fun onMessage(webSocket: WebSocket, bytes: ByteString) = onBytes(bytes.toByteArray())
            // Only the CURRENT socket's end counts: a socket dropped on a network change ends after
            // its replacement may already be connecting (spec 034).
            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (webSocket === socket) dropped("closed: $reason")
            }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (webSocket === socket) dropped(t.message ?: "failure")
            }
        })
    }

    private fun dropped(why: String) {
        connected.set(false)
        if (stopping) return
        backoff = Protocol.nextBackoff(backoff)
        setStatus("reconnecting… ($why)")
        main.postDelayed({ if (!stopping && !connected.get()) connect() }, backoff)
    }

    private fun send(o: JSONObject) { socket?.send(o.toString()) }
    private fun control(type: String, value: Boolean) = send(JSONObject().put("type", type).put("value", value))

    private fun onText(text: String) {
        val msg = try { JSONObject(text) } catch (e: Exception) { return }
        when (msg.optString("type")) {
            "hello_ack" -> {
                driven = Primitives.driven(msg)
                // ADOPT THE SERVER'S CHANNEL (the orb-off-but-listening fix): our own flag can be
                // stale if a close was broadcast while this socket was down. See SessionFlags.onAck.
                val wasOpen = session.channelOpen
                val serverChannel = if (msg.has("channel")) msg.optBoolean("channel") else null
                for ((type, value) in session.onAck(serverChannel)) control(type, value)
                if (session.channelOpen != wasOpen) {
                    if (!session.channelOpen) cutPlayback("channel_off")
                    if (!driven) main.post {
                        syncAudio()
                        if (!session.channelOpen && speaking.speaking) speaking.reset()
                    }
                    setStatus(if (session.channelOpen) "connected" else "channel off")
                }
                // His mute now, so the button says what a tap would do (a server before this sends none).
                if (msg.has("muted")) adoptMuted(msg.optBoolean("muted"))
                if (driven) main.post { report() }
            }
            "typed_ack", "typed_refused" -> replies.answer(msg)?.let { r -> main.post { showReply(r.sent, r.words) } }
            "native" -> {
                // Spec 044: a directive from the server. Applied on the main thread, in order, with
                // the taps; an op this build does not know is ignored.
                val d = Primitives.parse(msg) ?: return
                main.post { apply(d) }
            }
            "audio_header" -> {
                // THE ORB IS OFF: PLAY NOTHING (spec 036). The server holds clips while the channel is
                // closed; this is the second lock on the same door, after a reconnect flush once let a
                // held clip through (JJ: "I had the orb turned off and you still spoke to me"). No
                // receipt either, so the server still counts it unheard and holds it.
                if (!session.channelOpen) { pendingHeader = null; streaming = null; return }
                if (msg.optBoolean("streamed")) {
                    val s = Item.Stream(msg)
                    streaming = s
                    queue.put(s)
                } else {
                    pendingHeader = msg
                }
                notifySpeech(msg)
            }
            "audio_end" -> { streaming?.let { it.done = true; it.parts.put(END) }; streaming = null }
            "stop_playback" -> cutPlayback("barge_in")
            "channel" -> {
                session.apply("channel", msg.optBoolean("value", session.channelOpen))
                if (!session.channelOpen) cutPlayback("channel_off")
                // Spec 043: unlike the page (which keeps its mic on a broadcast close), the app lets
                // the call go however the channel closed — with the channel shut its mic sends
                // nothing anyway, so holding it only keeps the car on a call. No echo back to the
                // server: adopting a broadcast never replies to it. On the main thread with the taps.
                // Driven (spec 044), the server's `audio` directive does this instead.
                if (!driven) main.post {
                    syncAudio()
                    if (!session.channelOpen && speaking.speaking) speaking.reset()
                }
                setStatus(if (session.channelOpen) "connected" else "channel off")
                main.post { refreshSpoken() }
            }
            "muted" -> {
                adoptMuted(msg.optBoolean("value", session.muted))
            }
            "clip_played" -> {
                // Heard on another device (spec 032): drop our queued copy so it never plays twice.
                val id = msg.optString("id")
                queue.removeIf { it.header.optString("id") == id }
            }
            "turn" -> {
                // SPEC 040 (JJ: "whenever you do recognize me when I say something, I would like a
                // notification with what has been transcribed from me"). The server sends `turn`
                // only for a FINAL turn; partials are `partial` and never get here.
                val text = msg.optString("text", "")
                // Driven (spec 044), the server sends this as a `notify` directive instead.
                if (!driven && Notices.heardYou("turn", msg.optBoolean("addressed"), text, appInFront)) {
                    notifyHeard(msg.optString("lane", ""), text)
                }
            }
            "lane_waiting" -> {
                if (driven) return   // spec 044: the server's `notify` directive
                val lane = msg.optString("lane", "an agent")
                val now = msg.optInt("waiting", 0)
                val before = handCounts.put(lane, now) ?: 0
                if (now > before) notifyHand(lane)
            }
        }
    }

    private fun onBytes(bytes: ByteArray) {
        val s = streaming
        if (s != null) { if (s.cut == null) s.parts.put(bytes); return }
        val h = pendingHeader ?: return
        pendingHeader = null
        queue.put(Item.Whole(h, bytes))
    }

    // --- capture ----------------------------------------------------------------------------------
    @Volatile private var micError: String? = null

    private fun micFailed(why: String) {
        micError = why
        setStatus("mic error: $why")
    }

    /** Returns false (and says why on the notification) when the microphone cannot be opened. */
    private fun startCapture(): Boolean {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            micFailed("permission missing"); return false
        }
        val min = AudioRecord.getMinBufferSize(Protocol.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val rec = try {
            AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, Protocol.SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(min, Protocol.FRAME_SAMPLES * 4))
        } catch (e: Exception) { micFailed(e.message ?: "cannot open"); return false }
        // Review SHOULD 4: a mic held by another app yields an UNINITIALIZED recorder, and
        // startRecording() on it throws and kills the service.
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release(); micFailed("microphone busy or unavailable"); return false
        }
        try { rec.startRecording() } catch (e: Exception) {
            rec.release(); micFailed(e.message ?: "cannot start"); return false
        }
        record = rec
        micError = null
        // This recorder's own stop flag (spec 043): the orb going off ends THIS loop, and a later
        // reopen starts a new one, so an old thread can never read from a newer recorder.
        val released = AtomicBoolean(false)
        captureReleased = released
        captureThread = Thread({
            val buf = ShortArray(Protocol.FRAME_SAMPLES)
            loop@ while (!stopping && !released.get()) {
                var n = 0
                while (n < buf.size && !stopping && !released.get()) {
                    val r = rec.read(buf, n, buf.size - n)
                    // A negative read is an error code, not "no data yet": stop rather than spin
                    // forever on it while holding the wake lock (review SHOULD 4). A read cut short
                    // by our own release is not an error.
                    if (r < 0) { if (!released.get() && !stopping) micFailed("read error $r"); break@loop }
                    if (r == 0) break
                    n += r
                }
                if (n <= 0) continue
                // A closed channel sends nothing; the page's onChunk does the same, and its meter drops to
                // zero. MUTED sends the audio for "hey <lane> unmute" only (spec 064), with no level and
                // no speaking signal, exactly as the page does.
                if (!session.shouldSend(connected.get())) { showLevel(0.0); continue }
                if (session.muted) { showLevel(0.0); socket?.send(Protocol.shortsToBytes(buf, n).toByteString()); continue }
                val level = Protocol.rms(buf, n)
                speaking.update(level, SystemClock.elapsedRealtime())?.let { control("speaking", it) }
                showLevel(Protocol.pageLevel(level))
                socket?.send(Protocol.shortsToBytes(buf, n).toByteString())
            }
        }, "cb-capture").apply { start() }
        return true
    }

    @Volatile private var captureReleased: AtomicBoolean? = null

    /**
     * Spec 043: stop and RELEASE the recorder, so no VOICE_COMMUNICATION capture is left holding
     * the call open. stop() unblocks the read; the thread is joined before release() so the native
     * recorder is never freed under a read in progress. Idempotent.
     */
    private fun stopCapture() {
        val rec = record ?: return
        record = null
        captureReleased?.set(true)
        captureReleased = null
        try { rec.stop() } catch (_: Exception) {}
        captureThread?.let { try { it.join(500) } catch (_: InterruptedException) {} }
        captureThread = null
        try { rec.release() } catch (_: Exception) {}
        showLevel(0.0)
    }

    /**
     * Spec 043: bring the held call resources in line with the channel. MAIN THREAD ONLY — that is
     * what makes quick toggles safe: each call sees the effect of the one before and applies only
     * the difference (CallHold.plan), so a repeat is a no-op.
     */
    private fun syncAudio() {
        val want = CallHold.wanted(running && !stopping, session.channelOpen)
        applying = true
        try {
            for (step in CallHold.plan(want, micHeld = record != null, routed = routed)) when (step) {
                CallHold.Step.ROUTE -> startRouting()
                CallHold.Step.OPEN_MIC -> startCapture()
                CallHold.Step.RELEASE_MIC -> stopCapture()
                CallHold.Step.UNROUTE -> try { stopRouting() } catch (e: Exception) { Log.w(TAG, "unroute", e) }
            }
        } finally { applying = false }
        emit("routes", "{}")
        report()
    }

    /**
     * His level and speech state, for the page's meter and his lane's wave (spec 033 FR1). Only while
     * the app is in front (nobody is looking otherwise), and a run of zeros is sent once, not 25 times
     * a second.
     */
    private var lastLevelSent = -1.0
    private fun showLevel(level: Double) {
        if (!appInFront || listener == null) { lastLevelSent = -1.0; return }
        if (level == 0.0 && lastLevelSent == 0.0) return
        lastLevelSent = level
        emit("level", JSONObject().put("level", Math.round(level * 1000) / 1000.0)
            .put("speaking", level > 0.0 && speaking.speaking).toString())
    }

    // --- playback ---------------------------------------------------------------------------------
    private fun startPlayer() {
        player = Thread({
            while (!stopping) {
                val item = try { queue.take() } catch (e: InterruptedException) { break }
                currentCut = null
                val rate = item.header.optInt("sample_rate", 24000)
                val track = AudioTrack.Builder()
                    // VOICE_COMMUNICATION, matching the capture source, so the platform's echo canceller
                    // has the agent's voice as its reference and cancels it (review SHOULD 3).
                    .setAudioAttributes(AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                    .setAudioFormat(AudioFormat.Builder().setSampleRate(rate)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .setBufferSizeInBytes(maxOf(AudioTrack.getMinBufferSize(rate,
                        AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT), rate / 5))
                    .build()
                currentTrack = track
                var written = 0
                emit("clip", JSONObject().put("kind", "start").put("header", item.header).toString())
                try {
                    track.play()
                    when (item) {
                        is Item.Whole -> written += writeAll(track, item.bytes)
                        is Item.Stream -> while (currentCut == null) {
                            val part = item.parts.poll(30, TimeUnit.SECONDS) ?: break
                            if (part === END) break
                            written += writeAll(track, part)
                        }
                    }
                    // Let the buffered tail play out before the receipt says it was heard.
                    val frames = written / 2
                    val deadline = SystemClock.elapsedRealtime() + 5000
                    while (currentCut == null && track.playbackHeadPosition < frames &&
                        SystemClock.elapsedRealtime() < deadline) Thread.sleep(20)
                } catch (e: Exception) {
                    Log.w(TAG, "playback", e)
                    currentCut = currentCut ?: "error"
                } finally {
                    val heard = track.playbackHeadPosition.toDouble() / rate
                    // Read while the track is still alive: where it went and what the voice-call stream was set to.
                    val out = try { outputFacts(track) } catch (e: Exception) { Log.w(TAG, "output facts", e); null }
                    try { track.stop() } catch (_: Exception) {}
                    track.release()
                    currentTrack = null
                    receipt(item.header, currentCut, heard, written / 2.0 / rate, out)
                    emit("clip", JSONObject().put("kind", "end").put("header", item.header).toString())
                }
            }
        }, "cb-player").apply { start() }
    }

    private fun writeAll(track: AudioTrack, bytes: ByteArray): Int {
        var off = 0
        while (off < bytes.size && currentCut == null) {
            val w = track.write(bytes, off, bytes.size - off)
            if (w <= 0) break
            off += w
        }
        return off
    }

    /** What Android says of this track's output and the voice-call stream it plays on (Audible.Facts). */
    private fun outputFacts(track: AudioTrack): Audible.Facts {
        val stream = android.media.AudioManager.STREAM_VOICE_CALL
        return Audible.Facts(
            routed = track.routedDevice?.type,
            volume = audioManager.getStreamVolume(stream),
            volumeMin = if (Build.VERSION.SDK_INT >= 28) audioManager.getStreamMinVolume(stream) else 0,
            volumeMax = audioManager.getStreamMaxVolume(stream),
            streamMuted = audioManager.isStreamMute(stream),
            mode = audioManager.mode,
            commDevice = if (Build.VERSION.SDK_INT >= 31) audioManager.communicationDevice?.type else null,
            wanted = if (driven) drivenDevice else null,
            underruns = track.underrunCount,
            screenOn = (getSystemService(Context.POWER_SERVICE) as PowerManager).isInteractive,
        )
    }

    private fun receipt(header: JSONObject, cut: String?, heard: Double, duration: Double, out: Audible.Facts? = null) {
        val cue = header.optString("cue", "")
        // A cue gets no receipt except the shutdown notice, as on the page.
        if (cue.isNotEmpty() && cue != "shutdown") return
        val o = JSONObject().put("type", "played").put("id", header.optString("id"))
        // PLAYED TO ITS END IS NOT HEARD (Audible): a clip the app knows came out nowhere he could hear is a cut, so
        // its agent is told he did not get it, and what the app saw rides on every receipt for the server's log.
        val why = out?.let { Audible.inaudible(it) }
        val reason = cut ?: why?.let { "inaudible" }
        if (reason != null) {
            o.put("cut", reason).put("heard_s", Math.round((if (cut != null) heard else 0.0) * 10) / 10.0)
                .put("duration_s", Math.round(duration * 10) / 10.0)
        }
        if (why != null) o.put("inaudible", why)
        if (out != null) o.put("out", Audible.json(out))
        send(o)
    }

    private fun cutPlayback(why: String) {
        currentCut = why
        currentTrack?.let { try { it.pause(); it.flush() } catch (_: Exception) {} }
        streaming?.let { it.cut = why; it.parts.put(END) }
        // Anything still waiting was part of the same interruption (the page clears its queue too).
        // NO receipt for those, exactly like the page: the server hands unplayed clips back to their
        // lanes' holds, and a `played` here would retire replies he never heard (spec 032).
        val dropped = ArrayList<Item>()
        queue.drainTo(dropped)
        for (d in dropped) { if (d is Item.Stream) d.cut = why }
    }

    // --- notifications (local only, no FCM) ------------------------------------------------------
    private fun createChannels() {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CH_SESSION, "Voice session", NotificationManager.IMPORTANCE_LOW))
        nm.createNotificationChannel(NotificationChannel(CH_SPEAK, "Agent messages", NotificationManager.IMPORTANCE_HIGH))
        // Spec 040: what he said, heard. Its OWN channel, kept quiet: it peeks so he sees it from
        // another app, but makes no sound or buzz — he just spoke, and he will hear the answer.
        nm.createNotificationChannel(NotificationChannel(CH_HEARD, "What you said", NotificationManager.IMPORTANCE_HIGH)
            .apply { setSound(null, null); enableVibration(false) })
        // Spec 047: the per-lane unread counts. Silent (the ringing is CH_SPEAK's, when the server
        // says `alert`), and badged, so the launcher icon carries the number.
        nm.createNotificationChannel(NotificationChannel(CH_UNREAD, "Waiting messages", NotificationManager.IMPORTANCE_LOW)
            .apply { setShowBadge(true) })
    }

    private fun notifyHeard(lane: String, text: String) {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
        val to = lane.replaceFirstChar { it.uppercase() }
        val n = Notification.Builder(this, CH_HEARD)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setContentTitle(if (to.isNotEmpty()) "Heard you → $to" else "Heard you")
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .setContentIntent(openAppIntent())
            .build()
        getSystemService(NotificationManager::class.java).notify(NOTIF_HEARD, n)
    }

    private fun openAppIntent(): PendingIntent = PendingIntent.getActivity(this, 0,
        Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    private fun sessionNotification(text: String): Notification {
        val stop = PendingIntent.getService(this, 1,
            Intent(this, VoiceService::class.java).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE)
        // The lock screen's copy says nothing but holds the mute button: muting always works.
        val locked = Notification.Builder(this, CH_SESSION).setSmallIcon(R.drawable.ic_stat_bridge)
            .setContentTitle("Command Bridge").setOngoing(true)
        muteAction()?.let { locked.addAction(it) }
        val b = Notification.Builder(this, CH_SESSION)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setPublicVersion(locked.build())
            .setContentTitle("Command Bridge")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(openAppIntent())
        muteAction()?.let { b.addAction(it) }
        return b.addAction(Notification.Action.Builder(null, "Stop", stop).build()).build()
    }

    // --- replying and muting from a notification ----------------------------------------------------
    /** Its own intent per agent and action (the data Uri), so one agent's reply never carries another's name. */
    private fun tapIntent(action: String, lane: String) = Intent(this, VoiceService::class.java).setAction(action)
        .setData(Uri.fromParts("cb", lane, null)).putExtra(EXTRA_REPLY_LANE, lane)

    private fun muteAction(): Notification.Action? {
        val mute = when (MuteButton.shown(session.channelOpen, session.muted)) {
            MuteButton.Shown.NONE -> return null
            MuteButton.Shown.MUTE -> true
            MuteButton.Shown.UNMUTE -> false
        }
        val tap = PendingIntent.getService(this, 0, tapIntent(if (mute) ACTION_MUTE else ACTION_UNMUTE, ""),
            PendingIntent.FLAG_IMMUTABLE)
        val b = Notification.Action.Builder(null, if (mute) "Mute" else "Unmute", tap)
        if (!mute && Build.VERSION.SDK_INT >= 31) b.setAuthenticationRequired(true)
        return b.build()
    }

    private fun replyAction(lane: String): Notification.Action {
        // Mutable: Android writes his words into it. It names this service, so no other app can receive them.
        val tap = PendingIntent.getService(this, 0, tapIntent(ACTION_REPLY, lane),
            if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
        val b = Notification.Action.Builder(null, "Reply", tap)
            .addRemoteInput(RemoteInput.Builder(KEY_REPLY).setLabel("Reply to ${Replies.title(lane)}").build())
            .setAllowGeneratedReplies(false)
        if (Build.VERSION.SDK_INT >= 31) b.setAuthenticationRequired(true)
        return b.build()
    }

    private fun locked() = (getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager).isDeviceLocked

    /** Main thread. The service may not be running: then nothing is done but saying so. */
    private fun notificationTap(intent: Intent) {
        when (intent.action) {
            ACTION_MUTE -> if (running) {
                if (connected.get()) control("muted", true) else { muteOwed = true; setStatus("muting when reconnected…") }
            }
            ACTION_UNMUTE -> if (running && MuteButton.mayUnmute(session.channelOpen, locked(), connected.get())) {
                muteOwed = false
                control("muted", false)
            }
            ACTION_REPLY -> {
                val lane = intent.getStringExtra(EXTRA_REPLY_LANE) ?: return
                val text = RemoteInput.getResultsFromIntent(intent)?.getCharSequence(KEY_REPLY)?.toString()?.trim() ?: ""
                if (text.isEmpty()) { showSpoken(lane); return }          // posted again, or Android spins on it
                val sent = replies.start(lane, text)
                when {
                    locked() -> showReply(sent, "Not sent: unlock the phone first")
                    !running || !connected.get() -> showReply(sent, "Not sent: not connected. Open the app")
                    else -> {
                        showReply(sent, "Sending…")
                        send(Replies.message(sent, System.currentTimeMillis()))
                        main.postDelayed({ replies.unanswered(sent.ref)?.let { showReply(sent, it.words) } }, Replies.CONFIRM_MS)
                    }
                }
            }
        }
    }

    /** His own words stay in the notification with what became of them, so a line that didn't go isn't lost. */
    private fun showReply(sent: Replies.Sent, words: String) {
        val was = spoken[sent.lane]
        spoken[sent.lane] = Spoken(was?.title ?: Replies.title(sent.lane), was?.text ?: "", "${sent.text}  ($words)")
        createChannels()                                    // a tap can be the first thing a new process does
        showSpoken(sent.lane)
    }

    private fun showSpoken(lane: String, alert: Boolean = false) {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
        val s = spoken[lane] ?: Spoken(Replies.title(lane), "")
        val b = Notification.Builder(this, CH_SPEAK)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setContentTitle(s.title)
            .setContentText(s.text)
            .setStyle(Notification.BigTextStyle().bigText(s.text))
            .setOnlyAlertOnce(!alert)
            .setAutoCancel(true)
            .setContentIntent(openAppIntent())
            .addAction(replyAction(lane))
        muteAction()?.let { b.addAction(it) }
        s.reply?.let { b.setRemoteInputHistory(arrayOf<CharSequence>(it)) }
        getSystemService(NotificationManager::class.java).notify(Primitives.spokenTag(lane), Primitives.SPOKEN_ID, b.build())
    }

    /** The mute button on the ones still on his screen; one he swept away stays away. */
    private fun refreshSpoken() {
        val up = getSystemService(NotificationManager::class.java).activeNotifications.mapNotNull { it.tag }
        for (lane in spoken.keys.toList()) if (Primitives.spokenTag(lane) in up) showSpoken(lane)
    }

    private fun adoptMuted(value: Boolean) {
        val was = session.muted
        session.apply("muted", value)
        if (session.muted && speaking.speaking) { speaking.reset(); control("speaking", false) }
        if (session.muted == was) return                    // a connect that changes nothing keeps the status it has
        setStatus(if (session.muted) "muted" else if (session.channelOpen) "connected" else "channel off")
        main.post { refreshSpoken() }
    }

    private fun notifySpeech(header: JSONObject) {
        if (driven) return   // spec 044: the server's `notify` directive
        if (appInFront || header.optString("cue", "").isNotEmpty()) return
        val text = header.optString("text", "")
        if (text.isEmpty()) return
        val who = header.optString("lane", header.optString("agent", "Agent"))
        post(who.replaceFirstChar { it.uppercase() }, text)
    }

    private fun notifyHand(lane: String) {
        if (appInFront) return
        post("${lane.replaceFirstChar { it.uppercase() }} raised a hand", "Switch to that lane to hear it.")
    }

    private fun post(title: String, text: String) {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
        // PRIVATE (review NICE 6): what an agent said is his work; the lock screen shows only that
        // something arrived.
        val n = Notification.Builder(this, CH_SPEAK)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .setContentIntent(openAppIntent())
            .build()
        getSystemService(NotificationManager::class.java).notify(NOTIF_SPEAK, n)
    }

    private fun setStatus(s: String) {
        status = s
        if (running) getSystemService(NotificationManager::class.java).notify(NOTIF_SESSION, sessionNotification(s))
        publishState()
    }

    private fun publishState() {
        channelOpenNow = session.channelOpen
        emit("state", stateJson())
    }

    private fun emit(kind: String, json: String) {
        val l = listener ?: return
        main.post { l(kind, json) }
    }

    // --- the output route (spec 032 FR1) ---------------------------------------------------------
    private val audioManager by lazy { getSystemService(Context.AUDIO_SERVICE) as android.media.AudioManager }
    private val deviceCallback = object : android.media.AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out android.media.AudioDeviceInfo>) = applyRoute()
        override fun onAudioDevicesRemoved(removed: Array<out android.media.AudioDeviceInfo>) = applyRoute()
    }

    /** True while the service holds call mode + a communication device (spec 043). Main thread. */
    @Volatile private var routed = false

    private fun startRouting() {
        routed = true
        audioManager.mode = android.media.AudioManager.MODE_IN_COMMUNICATION
        applyRoute()
        audioManager.registerAudioDeviceCallback(deviceCallback, main)
    }

    private fun rememberedRoute(): Int? =
        getSharedPreferences("cb", MODE_PRIVATE).getInt(PREF_ROUTE, -1).takeIf { it >= 0 }

    private fun applyRoute() {
        // Not routed = the orb is off (spec 043): picking an output on the caret then must NOT set a
        // communication device, or the car is back on a call. The pick is remembered (PREF_ROUTE)
        // and applied when the channel reopens.
        if (!running || !routed) return
        val remembered = rememberedRoute()
        if (Build.VERSION.SDK_INT >= 31) {
            val devices = audioManager.availableCommunicationDevices
            // Driven (spec 044): the server named the output; null = it has not, leave the route.
            val want = if (driven) drivenDevice else AudioRoute.choose(devices.map { it.type }, remembered)
            val pick = devices.firstOrNull { it.type == want }
            if (pick != null && audioManager.setCommunicationDevice(pick)) currentRoute = pick.type
        } else {
            val types = audioManager.getDevices(android.media.AudioManager.GET_DEVICES_OUTPUTS).map { it.type }
            val speaker = if (driven) drivenDevice == null || drivenDevice == AudioRoute.TYPE_BUILTIN_SPEAKER
                else AudioRoute.speakerphone(types, remembered)
            @Suppress("DEPRECATION")
            audioManager.isSpeakerphoneOn = speaker
            currentRoute = if (speaker) AudioRoute.TYPE_BUILTIN_SPEAKER
                else if (driven) drivenDevice else AudioRoute.choose(types, remembered)
        }
        // The page's caret paints the route actually applied, not the one asked for.
        emit("routes", "{}")
        report()
    }

    // --- spec 044: the primitives the server drives ----------------------------------------------
    /** The output the server's last `audio` directive named. */
    @Volatile private var drivenDevice: Int? = null
    private var lastReport: Primitives.Report? = null
    private var applying = false

    private val reportCallback = object : android.media.AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out android.media.AudioDeviceInfo>) = report()
        override fun onAudioDevicesRemoved(removed: Array<out android.media.AudioDeviceInfo>) = report()
    }

    private fun appVersion(): String = try {
        packageManager.getPackageInfo(packageName, 0).versionName ?: ""
    } catch (_: Exception) { "" }

    /** The output types the phone has now, as the server's route rule needs them. */
    private fun deviceTypes(): List<Int> =
        if (Build.VERSION.SDK_INT >= 31) audioManager.availableCommunicationDevices.map { it.type }.distinct()
        else (listOf(AudioRoute.TYPE_BUILTIN_SPEAKER, AudioRoute.TYPE_BUILTIN_EARPIECE) +
            audioManager.getDevices(android.media.AudioManager.GET_DEVICES_OUTPUTS).map { it.type }).distinct()

    /** The default network's transport, as Android reports it now (heard_via); null when it reports none. */
    private fun transport(): String? = try {
        val caps = connectivity.getNetworkCapabilities(connectivity.activeNetwork)
        if (caps == null) null else Primitives.transportName(
            wifi = caps.hasTransport(android.net.NetworkCapabilities.TRANSPORT_WIFI),
            cellular = caps.hasTransport(android.net.NetworkCapabilities.TRANSPORT_CELLULAR),
            ethernet = caps.hasTransport(android.net.NetworkCapabilities.TRANSPORT_ETHERNET))
    } catch (_: Exception) { null }

    // A change of default network is REPORTED (heard_via), always, apart from the path watcher above, which
    // registers only when there are two paths to move between.
    private var transportRegistered = false
    private val transportCallback = object : android.net.ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: android.net.Network) { main.post { report() } }
        override fun onCapabilitiesChanged(network: android.net.Network, caps: android.net.NetworkCapabilities) {
            main.post { report() }
        }
        override fun onLost(network: android.net.Network) { main.post { report() } }
    }

    /** FR2: what the app holds now, to the server, only when it changed. Main thread. */
    private fun report() {
        // Mid-directive the state is half-applied (call up, mic not yet): report once, at the end.
        if (!driven || !connected.get() || !running || applying) return
        val device = if (!routed) null
            else if (Build.VERSION.SDK_INT >= 31) audioManager.communicationDevice?.type ?: currentRoute
            else currentRoute
        val r = Primitives.Report(appInFront, deviceTypes(), record != null, routed, device, micError, transport())
        if (r == lastReport) return
        lastReport = r
        send(r.toJson())
    }

    /** One directive from the server, carried out. Main thread. Decides nothing. */
    private fun apply(d: Primitives.Directive) {
        if (!running || stopping) return
        when (d) {
            is Primitives.Directive.Audio -> {
                drivenDevice = d.device
                applying = true
                try {
                    for (step in CallHold.plan(wantMic = d.mic, wantCall = d.call, micHeld = record != null, routed = routed)) when (step) {
                        CallHold.Step.ROUTE -> startRouting()
                        CallHold.Step.OPEN_MIC -> startCapture()
                        CallHold.Step.RELEASE_MIC -> stopCapture()
                        CallHold.Step.UNROUTE -> try { stopRouting() } catch (e: Exception) { Log.w(TAG, "unroute", e) }
                    }
                    if (routed) applyRoute()   // a new output on a call already held
                } finally { applying = false }
                if (record == null && speaking.speaking) { speaking.reset(); control("speaking", false) }
                emit("routes", "{}")
                report()
            }
            is Primitives.Directive.Notify -> {
                if (Build.VERSION.SDK_INT >= 33 &&
                    checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
                if (d.lane.isNotEmpty()) {
                    spoken[d.lane] = Spoken(d.title, d.text)
                    showSpoken(d.lane, alert = !d.quiet)
                    return
                }
                val n = Notification.Builder(this, if (d.quiet) CH_HEARD else CH_SPEAK)
                    .setSmallIcon(R.drawable.ic_stat_bridge)
                    .setVisibility(Notification.VISIBILITY_PRIVATE)
                    .setContentTitle(d.title)
                    .setContentText(d.text)
                    .setStyle(Notification.BigTextStyle().bigText(d.text))
                    .setAutoCancel(true)
                    .setContentIntent(openAppIntent())
                    .build()
                getSystemService(NotificationManager::class.java).notify(Primitives.notificationId(d.key), n)
            }
            is Primitives.Directive.NotifyCancel ->
                getSystemService(NotificationManager::class.java).cancel(Primitives.notificationId(d.key))
            is Primitives.Directive.Awake -> { awakeWanted = d.on; publishState() }
            is Primitives.Directive.Unread -> showUnread(d)
            is Primitives.Directive.PathsUpdate -> {
                // Spec 049: the server's current addresses, kept per kind. The next (re)connect and
                // the page pick from them; nothing else changes now.
                if (d.paths.isNotEmpty()) Paths.learn(prefs, d.paths)
                watchNetwork()
            }
        }
    }

    /**
     * Spec 047: one lane's unread count, as the server worded it. `setNumber` is what the launcher
     * badge shows; an update to the same lane replaces it (tag + id) and rings only when `alert`.
     */
    private fun showUnread(d: Primitives.Directive.Unread) {
        val nm = getSystemService(NotificationManager::class.java)
        val tag = Primitives.unreadTag(d.lane)
        if (d.count <= 0) { nm.cancel(tag, Primitives.UNREAD_ID); return }
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
        // Tapping it opens the app ON that lane (spec 036's hand-off), so turning the orb on plays it.
        val open = PendingIntent.getActivity(this, tag.hashCode(),
            Intent(this, MainActivity::class.java).putExtra(NotifyService.EXTRA_LANE, d.lane)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val b = Notification.Builder(this, if (d.alert) CH_SPEAK else CH_UNREAD)
            .setSmallIcon(R.drawable.ic_stat_bridge)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setContentTitle(d.title)
            .setContentText(d.text)
            .setStyle(Notification.BigTextStyle().bigText(d.text))
            .setNumber(d.count)
            .setOnlyAlertOnce(!d.alert)
            .setGroup("unread")
            .setAutoCancel(true)
            .setContentIntent(open)
        Notices.argb(d.color)?.let { b.setColor(it) }
        nm.notify(tag, Primitives.UNREAD_ID, b.build())
    }

    private fun stopRouting() {
        routed = false
        try { audioManager.unregisterAudioDeviceCallback(deviceCallback) } catch (_: Exception) {}
        if (Build.VERSION.SDK_INT >= 31) audioManager.clearCommunicationDevice()
        else @Suppress("DEPRECATION") { audioManager.isSpeakerphoneOn = false }
        audioManager.mode = android.media.AudioManager.MODE_NORMAL
        currentRoute = null
    }

    // --- shutdown ---------------------------------------------------------------------------------
    private fun shutdown() {
        stopping = true
        if (connected.get()) {
            control("capturing", false)
            control("channel", false)
            control("speaking", false)
        }
        cutPlayback("stopped")
        try { socket?.close(1000, "stopped") } catch (_: Exception) {}
        stopCapture()
        player?.interrupt()
        wakeLock?.let { if (it.isHeld) it.release() }
        try { stopRouting() } catch (_: Exception) {}
        try { audioManager.unregisterAudioDeviceCallback(reportCallback) } catch (_: Exception) {}
        if (transportRegistered) {
            try { connectivity.unregisterNetworkCallback(transportCallback) } catch (_: Exception) {}
            transportRegistered = false
        }
        instance = null
        driven = false
        awakeWanted = false
        if (networkRegistered) {
            try { connectivity.unregisterNetworkCallback(networkCallback) } catch (_: Exception) {}
            networkRegistered = false
        }
        networkSeen = false
        lastNetwork = null
        running = false
        status = "stopped"
        publishState()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (running) shutdown()
        super.onDestroy()
    }
}
