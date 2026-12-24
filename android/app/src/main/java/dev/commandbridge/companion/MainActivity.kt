package dev.commandbridge.companion

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject

/**
 * Spec 030/031/032/033. Paired: the WHOLE Command Bridge page in a WebView (`?native=1`), filling the
 * app below the status bar with the page's own title only, authenticated by the device key as a
 * cookie, while the native service owns every sound. The page's orb and output caret are forwarded
 * here over `CBNative`; the service tells the page what is playing, his level and the route through
 * `cbNative`. There is no native settings UI (spec 033 FR6): the only native screen is the one shown
 * when there is no pairing or the paired page cannot be loaded.
 */
class MainActivity : Activity() {
    private val prefs by lazy { getSharedPreferences("cb", MODE_PRIVATE) }
    private val main = Handler(Looper.getMainLooper())
    private val audio by lazy { getSystemService(Context.AUDIO_SERVICE) as AudioManager }
    private lateinit var web: WebView
    private lateinit var panel: ScrollView
    private lateinit var url: EditText
    private lateinit var status: TextView
    private var loadedBase: String? = null
    private val devices = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>) = pushRoutes()
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) = pushRoutes()
    }

    private val night get() =
        (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES

    private val pageColor get() = if (night) Color.parseColor("#080b11") else Color.parseColor("#e7e9e7")

    // SPEC 048: a neutral cover (the page colour and the icon) over the WebView until the CURRENT page
    // is up, so he never sees an old one: JJ, "we should no longer see the old version anywhere."
    private lateinit var cover: FrameLayout
    private val coverState = CoverState()
    private val coverCheck = Runnable { if (coverState.due(android.os.SystemClock.elapsedRealtime())) hideCover() }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Spec 048 FR1: no screenshot of an old page in recents, and so none as the starting window
        // when he comes back; the theme's splash (page colour + icon) shows instead.
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false)
        val root = FrameLayout(this)
        web = WebView(this).apply {
            // The page's own background, so nothing flashes the other colour while it loads (FR2).
            setBackgroundColor(pageColor)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean =
                    route(req.url)
                // THE HOME LISTENER'S OWN CERTIFICATE: the page proceeds only when it is his pin and the host a
                // private IPv4 literal ([Net]); every other certificate error is refused, as before.
                override fun onReceivedSslError(view: WebView, handler: android.webkit.SslErrorHandler,
                                                error: android.net.http.SslError) {
                    val host = try { Uri.parse(error.url).host } catch (_: Exception) { null }
                    val der = try { error.certificate.x509Certificate?.encoded } catch (_: Exception) { null }
                    if (Net.webViewMayProceed(host, der)) handler.proceed() else handler.cancel()
                }
                override fun onPageStarted(view: WebView, u: String, favicon: android.graphics.Bitmap?) {
                    coverState.pageStarted(android.os.SystemClock.elapsedRealtime()); scheduleCoverCheck()
                }
                override fun onPageFinished(view: WebView, u: String) {
                    pushState(); pushRoutes()
                    failedBases.clear()
                    coverState.pageFinished(android.os.SystemClock.elapsedRealtime()); scheduleCoverCheck()
                }
                override fun onReceivedError(view: WebView, req: WebResourceRequest, err: WebResourceError) {
                    // The paired page did not load (a new tunnel address, the server down): say so,
                    // with the way back, instead of a blank app.
                    if (req.isForMainFrame) pageFailed(err.description.toString())
                }
            }
            // VISION SLICE 2: the page asks for the camera to take ONE photo the server asked for (it checked his
            // "look through my camera" grant). Granted to his paired origins only, and only the camera: the
            // page never takes the microphone in the app (the service owns it), so anything else is denied.
            webChromeClient = object : WebChromeClient() {
                override fun onPermissionRequest(request: PermissionRequest) {
                    main.post { decideWebPermission(request) }
                }
                override fun onPermissionRequestCanceled(request: PermissionRequest) {
                    if (pendingCamera === request) pendingCamera = null
                }
            }
        }
        root.addView(web, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        cover = FrameLayout(this).apply {
            setBackgroundColor(pageColor)
            val size = (96 * resources.displayMetrics.density).toInt()
            addView(android.widget.ImageView(this@MainActivity).apply { setImageResource(R.mipmap.ic_launcher) },
                FrameLayout.LayoutParams(size, size, android.view.Gravity.CENTER))
            // It only hides; a tap on it must not fall through to an old page underneath.
            isClickable = true
        }
        root.addView(cover, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        panel = ScrollView(this).apply {
            setBackgroundColor(pageColor)
            addView(buildPanel())
        }
        root.addView(panel, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        setContentView(root)

        VoiceService.listener = { kind, json -> deliver(kind, json) }
        askPermissions()
        if (paired()) showCover(CoverState.LOADING_MAX_MS) else hideCover()
        showPageOrSetup()
        handlePairIntent(intent)
        openOnLane(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handlePairIntent(intent)
        openOnLane(intent)
    }

    /**
     * A tapped heads-up opens the app ON THAT LANE (spec 036 FR4): the server's live lane moves there,
     * so turning the orb on plays that agent's held clip.
     */
    private fun openOnLane(intent: Intent?) {
        val lane = intent?.getStringExtra(NotifyService.EXTRA_LANE) ?: return
        intent.removeExtra(NotifyService.EXTRA_LANE)
        val key = key() ?: return
        val paths = paths()
        Thread({
            val pick = Paths.pick(paths, key) ?: return@Thread
            try {
                val body = JSONObject().put("action", "switch").put("name", lane).toString()
                    .toRequestBody("application/json".toMediaType())
                Net.client().newCall(Request.Builder().url("${pick.url}/lane")
                    .header(Protocol.DEVICE_HEADER, key).post(body).build()).execute().close()
            } catch (_: Exception) {}
        }, "cb-open-lane").start()
    }

    /** The light orb-off connection (spec 036): on whenever the app is paired and has been opened. */
    private fun startNotices() {
        if (!paired() || NotifyService.running) return
        try { startForegroundService(Intent(this, NotifyService::class.java)) } catch (_: Exception) {}
    }

    /**
     * Back after being stopped (spec 048 FR2/FR3): the WebView still holds the page it loaded before,
     * which may be older than what the server serves now. Cover it and ask the page to check itself;
     * it reloads what is stale and says `fresh` when it is current, which lifts the cover.
     */
    override fun onRestart() {
        super.onRestart()
        if (panel.visibility == View.VISIBLE || loadedBase == null) return
        showCover(CoverState.ON_RETURN_MS)
        web.evaluateJavascript("window.cbShell && window.cbShell.checkFresh && window.cbShell.checkFresh()", null)
    }

    private fun showCover(ms: Long) {
        coverState.show(android.os.SystemClock.elapsedRealtime(), ms)
        cover.visibility = View.VISIBLE
        scheduleCoverCheck()
    }

    private fun hideCover() {
        coverState.fresh()
        main.removeCallbacks(coverCheck)
        cover.visibility = View.GONE
    }

    private fun scheduleCoverCheck() {
        val d = coverState.deadline ?: return
        main.removeCallbacks(coverCheck)
        main.postDelayed(coverCheck, maxOf(0L, d - android.os.SystemClock.elapsedRealtime()))
    }

    override fun onResume() {
        super.onResume()
        VoiceService.appInFront = true
        audio.registerAudioDeviceCallback(devices, main)
        lastNetwork = null
        try { connectivity.registerDefaultNetworkCallback(networkCallback) } catch (_: Exception) {}
        startNotices()
        pushState(); pushRoutes()
    }

    override fun onPause() {
        super.onPause()
        VoiceService.appInFront = false
        try { audio.unregisterAudioDeviceCallback(devices) } catch (_: Exception) {}
        try { connectivity.unregisterNetworkCallback(networkCallback) } catch (_: Exception) {}
    }

    override fun onDestroy() {
        // Leaving the app does NOT stop voice: the service keeps running (spec 032 FR4).
        if (VoiceService.listener != null) VoiceService.listener = null
        super.onDestroy()
    }

    @Deprecated("Back goes back in the page first")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else @Suppress("DEPRECATION") super.onBackPressed()
    }

    // --- the page ---------------------------------------------------------------------------------
    private fun appVersion(): String = try {
        packageManager.getPackageInfo(packageName, 0).versionName ?: ""
    } catch (_: Exception) { "" }

    // EVERY PATH (specs 034, 049): home Wi-Fi, ngrok, another tunnel, Tailscale — from one pairing,
    // kept current by the server. The service and the orb-off poll write them; this reads them.
    private fun paths(): List<AppPath> = Paths.load(prefs)
    private fun key() = prefs.getString("device_key", null)
    private fun paired() = key() != null && paths().isNotEmpty()

    /** Bases whose page failed to load since the last good load: the next pick skips them. */
    private val failedBases = HashSet<String>()

    /** Probe every path, pick one off the main thread, then load the page on it (spec 049 FR5). */
    private fun showPageOrSetup(force: Boolean = false) {
        if (!paired()) { hideCover(); panel.visibility = View.VISIBLE; return }
        val key = key()!!
        val candidates = paths().filter { it.url !in failedBases }
        Thread({
            val pick = Paths.pick(candidates, key)
            if (pick != null) learnPaths(pick, key)
            main.post { if (pick != null) load(pick.url, PathSet.label(pick), key, force) else unreachable("No way to reach the PC") }
        }, "cb-page-path").start()
    }

    /**
     * Spec 049: ask the server we reached for its current paths, so a tunnel that came up (or a new
     * ngrok URL) is known before he leaves this network. An older server has no `/paths`: harmless.
     */
    private fun learnPaths(via: AppPath, key: String) {
        try {
            Net.client().newCall(Request.Builder().url("${via.url}/paths")
                .header(Protocol.DEVICE_HEADER, key).build()).execute().use { r ->
                if (r.code == 200) {
                    val got = PathSet.parse(JSONObject(r.body?.string() ?: "{}").optJSONArray("paths"))
                    if (got.isNotEmpty()) Paths.learn(prefs, got)
                }
            }
        } catch (_: Exception) {}
    }

    private fun load(base: String, path: String, key: String, force: Boolean) {
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        // The key as a cookie: every request the page makes (the UI frame, the canvas, the socket)
        // carries it, which a header cannot (spec 032 FR3). Not `Secure` on the LAN's http origin,
        // where a Secure cookie would never be sent (spec 034).
        val secure = if (base.startsWith("https://")) "Secure; " else ""
        cm.setCookie(base, "cb_device=$key; ${secure}HttpOnly; SameSite=Lax; Path=/")
        cm.flush()
        if (force || loadedBase != base) {
            listen(paths().map { it.url }.toSet())
            loadedBase = base
            loadedPath = path
            // `app=` is the version the page shows beside its title (spec 033 FR8), `path=` which way
            // it came (spec 034 FR7).
            // `prims=` (spec 044): this app is driven by the server's directives, so the page sends the
            // orb and the caret to the server. A server that predates it ignores the parameter.
            web.loadUrl("$base/?native=1&app=${Uri.encode(appVersion())}&path=$path&prims=${Primitives.PROTOCOL}")
        }
        panel.visibility = View.GONE
        keepAwake()
    }

    private var loadedPath: String? = null

    /** A page that fails to load tries the next path; with none left, say so (spec 049 FR5). */
    private fun pageFailed(why: String) {
        loadedBase?.let { failedBases += it }
        if (paths().any { it.url !in failedBases }) { showPageOrSetup(force = true); return }
        failedBases.clear()
        unreachable("Can't reach ${loadedBase ?: "the server"}: $why")
    }

    // Wi-Fi ⇄ cellular while the app is open: pick again, and move the page if the path changed.
    private var lastNetwork: android.net.Network? = null
    private val connectivity by lazy { getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager }
    private val networkCallback = object : android.net.ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: android.net.Network) {
            main.post {
                val had = lastNetwork
                lastNetwork = network
                if (had != null && had != network && paths().size > 1) { failedBases.clear(); showPageOrSetup() }
            }
        }
    }

    private fun unreachable(why: String) {
        status.text = why + "\n\nNone of the stored addresses answered. Start the tunnel or join the " +
            "home Wi-Fi, then Try again; pairing again is only needed for an address this phone has never been told."
        hideCover()
        panel.visibility = View.VISIBLE
        keepAwake()
    }

    /** Same origin stays in the page; pairing links pair; everything else opens in the browser. */
    private fun route(u: Uri): Boolean {
        val s = u.toString()
        if (u.scheme == "commandbridge" || s.startsWith("intent://pair")) {
            val link = if (u.scheme == "intent") s.replaceFirst("intent://", "commandbridge://").substringBefore("#Intent") else s
            handlePairLink(link); return true
        }
        // Any of his paths is the bridge itself (specs 034, 049); anything else is the browser's.
        val ours = paths().map { Uri.parse(it.url) }
        if (ours.any { it.scheme == u.scheme && it.host == u.host && it.port == u.port }) return false
        try { startActivity(Intent(Intent.ACTION_VIEW, u)) } catch (_: Exception) {}
        return true
    }

    private fun deliver(kind: String, json: String) {
        if (!::web.isInitialized) return
        val js = when (kind) {
            "state" -> { keepAwake(); "window.cbNative && window.cbNative.state($json)" }
            "clip" -> "(function(j){window.cbNative && window.cbNative.clip(j.kind, j.header)})($json)"
            "level" -> "(function(j){window.cbNative && window.cbNative.level(j.level, j.speaking)})($json)"
            "routes" -> "window.cbNative && window.cbNative.routes(${routesJson()})"
            else -> return
        }
        web.evaluateJavascript(js, null)
    }

    private fun pushState() = deliver("state", VoiceService.stateJson())
    private fun pushRoutes() = deliver("routes", "{}")

    /**
     * The screen stays on while the conversation is on, and sleeps normally once he turns the orb
     * off (spec 033 FR7, JJ: "keep the screen awake. Unless I turn the orb off").
     */
    private fun keepAwake() {
        // Only with the page on screen: it has the orb that turns this off. The fallback screen has
        // no orb, so voice started there never pins the screen on (spec 033 review).
        // Driven (spec 044), the server's `awake` directive decides; else the 0.7.x rule.
        val wanted = if (VoiceService.driven) VoiceService.awakeWanted else VoiceService.channelOpenNow
        val on = VoiceService.running && wanted && panel.visibility != View.VISIBLE
        if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    /** The pickable output types the phone has now. */
    private fun availableTypes(): List<Int> {
        val types = if (Build.VERSION.SDK_INT >= 31) audio.availableCommunicationDevices.map { it.type }
            // Android < 12 can only switch the loudspeaker on or off (spec 033 scope); a plugged-in
            // headset is listed so the caret can show it while it is the route.
            else listOf(AudioRoute.TYPE_BUILTIN_SPEAKER, AudioRoute.TYPE_BUILTIN_EARPIECE) +
                audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS).map { it.type }.filter {
                    it == AudioRoute.TYPE_WIRED_HEADSET || it == AudioRoute.TYPE_WIRED_HEADPHONES ||
                        it == AudioRoute.TYPE_USB_HEADSET
                }
        return AudioRoute.choices(types).map { it.first }
    }

    /** The outputs the phone has now, and the one in use (or that would be), for the mic caret. */
    private fun routesJson(): String {
        val types = availableTypes()
        val remembered = prefs.getInt(VoiceService.PREF_ROUTE, -1).takeIf { it >= 0 }
        val current = VoiceService.currentRoute ?: AudioRoute.choose(types, remembered)
        val list = JSONArray()
        for ((type, label) in AudioRoute.choices(types)) list.put(JSONObject().put("type", type).put("label", label))
        return JSONObject().put("available", list).put("current", current ?: JSONObject.NULL).toString()
    }

    /**
     * The page's orb and output caret (spec 032 FR2, spec 033 FR3), as `CBNative.postMessage(json)`.
     * Not a JavaScript interface: that is injected into EVERY frame, and the canvas frames render
     * agent-authored HTML on the same origin, so one could start his mic or move his audio to the
     * loudspeaker (spec 033 review). A web message listener says which frame posted; only the top
     * frame (the shell) is obeyed, and only from his paired origins (the tunnel and the home Wi-Fi).
     */
    private fun listen(origins: Set<String>) {
        if (origins.isEmpty() || !WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        try { WebViewCompat.removeWebMessageListener(web, "CBNative") } catch (_: Exception) {}
        WebViewCompat.addWebMessageListener(web, "CBNative", origins) { _, message, _, isMainFrame, _ ->
            if (!isMainFrame) return@addWebMessageListener
            val j = try { JSONObject(message.data ?: return@addWebMessageListener) } catch (_: Exception) { return@addWebMessageListener }
            when (j.optString("op")) {
                "orbTapped" -> orbTapped()
                "setRoute" -> setRoute(j.optInt("type", -1))
                // Spec 048: the page checked itself and is the current one; nothing to decide here.
                "fresh" -> hideCover()
                // Vision slice 2: the shell opens the camera gate for one photo, and shuts it after.
                "cameraWanted" -> cameraGate.open(android.os.SystemClock.elapsedRealtime())
                "cameraDone" -> cameraGate.close()
            }
        }
    }

    private fun orbTapped() {
        if (!VoiceService.running) start()
        else startService(Intent(this, VoiceService::class.java).setAction(VoiceService.ACTION_TOGGLE_CHANNEL))
    }

    private fun setRoute(type: Int) {
        // Only an output the phone has now: the caret lists exactly these.
        if (!availableTypes().contains(type)) return
        prefs.edit().putInt(VoiceService.PREF_ROUTE, type).apply()
        if (VoiceService.running) {
            startService(Intent(this, VoiceService::class.java).setAction(VoiceService.ACTION_APPLY_ROUTE))
        } else pushRoutes()
    }

    // --- the screen shown with no pairing, or when the page can't be reached ----------------------
    private fun buildPanel(): View {
        val pad = (16 * resources.displayMetrics.density).toInt()
        val fg = if (night) Color.WHITE else Color.BLACK
        val col = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(pad, pad * 3, pad, pad) }
        fun label(t: String, size: Float = 15f) = TextView(this).apply { text = t; textSize = size; setTextColor(fg) }
        col.addView(label("Command Bridge ${appVersion()}", 22f))
        status = label("", 16f)
        col.addView(status)
        col.addView(Button(this).apply { text = "Try again"; setOnClickListener { showPageOrSetup(force = true) } })
        col.addView(label("\nTo pair: open the pairing link (…/pair?token=…, ask for it) in this phone's " +
            "browser, then tap \"Open in Command Bridge app\". A new pairing replaces the old one.\n\n" +
            "Use voice in the app OR the browser, not both: a browser page with its orb on is a second " +
            "microphone.\n\nFallback, voice only: paste the page URL (with ?token=):"))
        url = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setTextColor(fg)
            setText(prefs.getString("url", ""))
        }
        col.addView(url)
        col.addView(Button(this).apply { text = "Start voice"; setOnClickListener { start() } })
        col.addView(Button(this).apply {
            text = "Stop voice"
            setOnClickListener { startService(Intent(this@MainActivity, VoiceService::class.java).setAction(VoiceService.ACTION_STOP)) }
        })
        return col
    }

    private fun handlePairIntent(intent: Intent?) {
        val data = intent?.data?.toString() ?: return
        handlePairLink(data)
        // A consumed link must not be replayed by a rotation or relaunch.
        setIntent(Intent(this, MainActivity::class.java))
    }

    /** The one-time handshake (spec 031 FR7): trade the link's code for this phone's device key. */
    private fun handlePairLink(data: String) {
        val link = Protocol.parsePairLink(data)
        if (link == null) { status.text = "That pairing link isn't valid"; panel.visibility = View.VISIBLE; return }
        status.text = "Pairing…"
        Thread {
            val result = try {
                val body = JSONObject().put("code", link.code).put("name", Build.MODEL).toString()
                    .toRequestBody("application/json".toMediaType())
                // At the home address when the link has one: it works with the tunnel down (spec 034). The link's
                // pin is trusted for this one exchange; it is stored with the home path only if the exchange works.
                link.pin?.let { Net.pins = Net.pins + it }
                Net.client().newCall(Request.Builder().url("${link.exchangeBase}/pair/exchange").post(body).build())
                    .execute().use { r ->
                        val j = JSONObject(r.body?.string() ?: "{}")
                        if (r.isSuccessful && j.has("device_key")) {
                            prefs.edit().putString("device_key", j.getString("device_key"))
                                .putString("device_id", j.optString("device_id")).apply()
                            // Merged by kind (spec 049): a link without a tunnel keeps the tunnels
                            // already stored, and vice versa. The server adds the rest on connect.
                            Paths.learn(prefs, PathSet.fromPairLink(link))
                            null
                        } else "Pairing failed: ${j.optString("error", "HTTP ${r.code}")}"
                    }
            } catch (e: Exception) { "Pairing failed: ${e.message}" }
            main.post {
                if (result == null) { loadedBase = null; showPageOrSetup() }
                // A failed exchange leaves only the stored pins trusted, not the link's.
                else { Paths.load(prefs); status.text = result; panel.visibility = View.VISIBLE }
            }
        }.start()
    }

    // --- vision slice 2: the camera, for the page, for one photo -------------------------------------
    private var pendingCamera: PermissionRequest? = null
    private val CAMERA_REQUEST = 2          // 1 is askPermissions' (the mic, notifications)
    private val cameraGate = Protocol.CameraGate()

    private fun decideWebPermission(request: PermissionRequest) {
        val onlyCamera = request.resources.isNotEmpty() &&
            request.resources.all { it == PermissionRequest.RESOURCE_VIDEO_CAPTURE }
        val ours = paths().any { Protocol.sameOrigin(it.url, request.origin.toString()) }
        // vela 14:23: only while the shell says a photo is in flight (the header is the first lock, this the second)
        val wanted = cameraGate.allows(android.os.SystemClock.elapsedRealtime())
        if (!onlyCamera || !ours || !wanted) { request.deny(); return }
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            request.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE)); return
        }
        // The first photo: Android asks him. The page waits; the server's timeout covers a slow answer.
        pendingCamera?.deny()
        pendingCamera = request
        requestPermissions(arrayOf(Manifest.permission.CAMERA), CAMERA_REQUEST)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != CAMERA_REQUEST) return
        val req = pendingCamera ?: return
        pendingCamera = null
        if (grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED &&
            cameraGate.allows(android.os.SystemClock.elapsedRealtime())) {
            req.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE))
        } else req.deny()          // the page answers camera_denied; the server tells the agent to ask him
    }

    private fun askPermissions() {
        val want = mutableListOf(Manifest.permission.RECORD_AUDIO)
        // Notifications are asked for ONCE (spec 036 FR5): a "no" is respected, not nagged.
        if (Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("asked_notifications", false)) {
            want += Manifest.permission.POST_NOTIFICATIONS
            prefs.edit().putBoolean("asked_notifications", true).apply()
        }
        val missing = want.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isNotEmpty()) requestPermissions(missing.toTypedArray(), 1)
    }

    private fun start() {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            askPermissions(); status.text = "Allow the microphone, then tap again"; return
        }
        val svc = Intent(this, VoiceService::class.java).setAction(VoiceService.ACTION_START)
        if (paired()) {
            // The key; the service reads every stored path and picks on each (re)connect (spec 049).
            svc.putExtra(VoiceService.EXTRA_KEY, key())
        } else {
            val text = url.text.toString()
            if (Protocol.parse(text) == null) { status.text = "Pair first, or paste https://…/?token=…"; panel.visibility = View.VISIBLE; return }
            prefs.edit().putString("url", text).apply()
            svc.putExtra(VoiceService.EXTRA_URL, text)
        }
        // Started from his tap while visible: the Android 14 rule for a microphone FGS.
        startForegroundService(svc)
    }
}
