// MainActivity.kt — CONTROLLER side (Android viewer).
//
// Mirrors the original app's room view: WebRTC receive-only video track rendered
// full-screen, with a touch overlay that normalizes events to [0,1] in VIDEO
// coordinate space (not screen space — that's the key trick from the original)
// and streams them over an ordered RTCDataChannel.
//
// Dependencies (app/build.gradle.kts):
//   implementation("org.webrtc:google-webrtc:1.0.32006")
//   implementation("com.squareup.okhttp3:okhttp:4.12.0")
// Permission: android.permission.INTERNET

package com.replica.remotecontroller

import android.os.Bundle
import android.view.Gravity
import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import androidx.appcompat.app.AppCompatActivity
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import org.webrtc.DataChannel
import org.webrtc.DefaultVideoDecoderFactory
import org.webrtc.DefaultVideoEncoderFactory
import org.webrtc.EglBase
import org.webrtc.IceCandidate
import org.webrtc.MediaConstraints
import org.webrtc.MediaStreamTrack
import org.webrtc.PeerConnection
import org.webrtc.PeerConnectionFactory
import org.webrtc.RendererCommon
import org.webrtc.RtpTransceiver
import org.webrtc.SdpObserver
import org.webrtc.SessionDescription
import org.webrtc.SurfaceViewRenderer
import org.webrtc.VideoTrack
import java.util.concurrent.atomic.AtomicInteger

class MainActivity : AppCompatActivity() {

    private lateinit var renderer: SurfaceViewRenderer
    private lateinit var overlay: TouchOverlay

    private var pcFactory: PeerConnectionFactory? = null
    private var peerConnection: PeerConnection? = null
    private var controlChannel: DataChannel? = null
    private var ws: WebSocket? = null

    private val seq = AtomicInteger(0)
    private val eglBase: EglBase by lazy { EglBase.create() }

    // ── lifecycle ─────────────────────────────────────────────────────────

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val root = FrameLayout(this)

        // 1. WebRTC renderer fills the screen
        renderer = SurfaceViewRenderer(this)
        root.addView(renderer, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        // 2. touch overlay above it — the input plane
        overlay = TouchOverlay(this)
        overlay.onEvent = { json -> sendControl(json) }
        root.addView(overlay, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        // 3. IME bar: typed text is committed to the remote machine as a TEXT msg
        val ime = EditText(this).apply {
            hint = "Type to send to PC…"
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.BOTTOM
            }
            setOnEditorActionListener { v, _ ->
                sendControl(JSONObject().apply {
                    put("type", "text"); put("seq", seq.incrementAndGet())
                    put("text", v.text.toString())
                })
                v.text.clear(); true
            }
        }
        root.addView(ime)

        // 4. nav-key strip (original's AirControlAndroidKeyCode: ESC/TAB/WIN/ENTER)
        val nav = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.TOP
            }
        }
        listOf("ESC" to 27, "TAB" to 9, "WIN" to 91, "ENTER" to 13).forEach { (label, vk) ->
            val b = Button(this).apply {
                text = label
                setOnClickListener { sendKeyTap(vk) }
            }
            nav.addView(b, LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }
        root.addView(nav)

        setContentView(root)
        initWebRtc()
        connectSignaling()
    }

    // ── WebRTC setup (data plane + input plane) ──────────────────────────

    private fun initWebRtc() {
        PeerConnectionFactory.initialize(
            PeerConnectionFactory.InitializationOptions.builder(this)
                .setEnableInternalTracer(false)
                .createInitializationOptions())

        pcFactory = PeerConnectionFactory.builder()
            .setVideoEncoderFactory(DefaultVideoEncoderFactory(eglBase.eglBaseContext, true, true))
            .setVideoDecoderFactory(DefaultVideoDecoderFactory(eglBase.eglBaseContext))
            .createPeerConnectionFactory()
    }

    // the signaling server announces its ICE config (incl. TURN credentials
    // with static-auth-secret) in the welcome message — docs/SETUP_TURN.md
    @Volatile private var welcomeIceServers: List<PeerConnection.IceServer> = emptyList()

    private fun iceServersFromWelcome(): List<PeerConnection.IceServer> =
        welcomeIceServers

    private fun parseWelcomeIceServers(msg: JSONObject) {
        val arr = msg.optJSONArray("ice_servers") ?: return
        val out = mutableListOf<PeerConnection.IceServer>()
        for (i in 0 until arr.length()) {
            val e = arr.optJSONObject(i) ?: continue
            val urls = e.optJSONArray("urls") ?: continue
            for (j in 0 until urls.length()) {
                val b = PeerConnection.IceServer.builder(urls.optString(j))
                if (e.has("username")) b.setUsername(e.optString("username"))
                if (e.has("credential")) b.setPassword(e.optString("credential"))
                out.add(b.createIceServer())
            }
        }
        if (out.isNotEmpty()) welcomeIceServers = out
    }

    private fun buildPeerConnection() {
        val rtcConfig = PeerConnection.RTCConfiguration(
            iceServersFromWelcome()
                .ifEmpty { listOf(PeerConnection.IceServer
                    .builder("stun:stun.l.google.com:19302").createIceServer()) }
        ).apply {
            sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN
        }

        peerConnection = pcFactory!!.createPeerConnection(rtcConfig, object : PcObserver() {
            override fun onIceCandidate(candidate: IceCandidate) {
                wsSignal(JSONObject().put("op", "ice").put("candidate", JSONObject().apply {
                    put("sdpMid", candidate.sdpMid)
                    put("sdpMLineIndex", candidate.sdpMLineIndex)
                    put("candidate", candidate.sdp)
                }))
            }
        })

        // receive-only video = the remote screen (the agent's ScreenTrack)
        peerConnection!!.addTransceiver(
            MediaStreamTrack.MediaType.MEDIA_TYPE_VIDEO,
            RtpTransceiver.RtpTransceiverInit(RtpTransceiver.RtpTransceiverDirection.RECV_ONLY))

        // ordered, reliable control channel — the input plane
        val dcInit = DataChannel.Init().apply { ordered = true }
        controlChannel = peerConnection!!.createDataChannel("control", dcInit)
        controlChannel!!.registerObserver(object : DataChannel.Observer {
            override fun onBufferedAmountChange(delta: Long) {}
            override fun onStateChange() {
                if (controlChannel!!.state() == DataChannel.State.OPEN) {
                    // HELLO only once the channel can actually carry it
                    sendControl(JSONObject().put("type", "hello").put("seq", 0))
                }
            }
            override fun onMessage(buffer: DataChannel.Buffer) {
                val bytes = ByteArray(buffer.data.remaining())
                buffer.data.get(bytes)
                val msg = JSONObject(String(bytes))
                if (msg.optString("type") == "screen_meta") {
                    overlay.setVideoSize(
                        msg.optDouble("w", 1920.0).toFloat(),
                        msg.optDouble("h", 1080.0).toFloat())
                }
            }
        })
    }

    private open class PcObserver : PeerConnection.Observer {
        override fun onTrack(transceiver: RtpTransceiver?) {
            val track = transceiver?.receiver?.track()
            if (track is VideoTrack) track.addSink(instanceRenderer!!)
        }
        override fun onIceCandidate(candidate: IceCandidate?) {}
        override fun onConnectionChange(newState: PeerConnection.PeerConnectionState?) {}
        override fun onSignalingChange(state: PeerConnection.SignalingState?) {}
        override fun onIceConnectionChange(state: PeerConnection.IceConnectionState?) {}
        override fun onIceConnectionReceivingChange(receiving: Boolean) {}
        override fun onIceGatheringChange(state: PeerConnection.IceGatheringState?) {}
        override fun onIceCandidatesRemoved(candidates: Array<out IceCandidate>?) {}
        override fun onDataChannel(dc: DataChannel?) {}
        override fun onRenegotiationNeeded() {}
    }

    // set once the renderer exists; PcObserver uses it for onTrack
    private var instanceRenderer: SurfaceViewRenderer? = null

    // ── signaling (control plane bootstrap) ───────────────────────────────

    private var started = false
    private var agentPid: String? = null

    private fun connectSignaling() {
        // CHANGE to your signaling server; 10.0.2.2 reaches the host machine
        // from the Android emulator.
        val url = "ws://10.0.2.2:8443"
        val room = "demo"
        val token = "changeme-dev-token"

        val client = OkHttpClient()
        val request = Request.Builder().url(url).build()
        ws = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                wsSignal(JSONObject().put("op", "join")
                    .put("role", "viewer").put("room", room).put("token", token))
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val msg = JSONObject(text)
                when (msg.optString("op")) {
                    "welcome" -> {
                        parseWelcomeIceServers(msg)
                        // agent may already be in the room before we joined
                        val peers = msg.optJSONArray("peers")
                        if (peers != null) for (i in 0 until peers.length()) {
                            val p = peers.optJSONObject(i) ?: continue
                            if (p.optString("role") == "agent") {
                                agentPid = p.optString("pid")
                                startSession()
                            }
                        }
                    }
                    "peer_joined" -> if (msg.optString("role") == "agent") {
                        agentPid = msg.optString("pid"); startSession()
                    }
                    "sdp" -> {
                        val sdp = msg.getJSONObject("sdp")
                        if (sdp.getString("type") == "answer") {
                            val sd = SessionDescription(SessionDescription.Type.ANSWER,
                                                        sdp.getString("sdp"))
                            peerConnection?.setRemoteDestination(sd)
                        }
                    }
                    "ice" -> {
                        val c = msg.getJSONObject("candidate")
                        peerConnection?.addIceCandidate(
                            IceCandidate(c.optString("sdpMid"),
                                         c.optInt("sdpMLineIndex"),
                                         c.optString("candidate")))
                    }
                }
            }
        })
    }

    private fun startSession() {
        if (started) return
        started = true
        runOnUiThread {
            renderer.init(eglBase.eglBaseContext, null)
            renderer.setScalingType(RendererCommon.ScalingType.SCALE_ASPECT_FIT)
            instanceRenderer = renderer
            buildPeerConnection()

            peerConnection?.createOffer(object : SdpObserver {
                override fun onCreateSuccess(desc: SessionDescription) {
                    peerConnection?.setLocalDescription(object : SdpObserver {
                        override fun onSetSuccess() {
                            val sdp = JSONObject().put("op", "sdp").apply {
                                agentPid?.let { put("to", it) }
                                put("sdp", JSONObject().apply {
                                    put("type", "offer"); put("sdp", desc.description)
                                })
                            }
                            wsSignal(sdp)
                        }
                        override fun onCreateSuccess(d: SessionDescription?) {}
                        override fun onSetFailure(error: String?) {}
                        override fun onCreateFailure(error: String?) {}
                    }, desc)
                }
                override fun onSetSuccess() {}
                override fun onCreateFailure(error: String?) {}
                override fun onSetFailure(error: String?) {}
            }, MediaConstraints().apply {
                mandatory.add(MediaConstraints.KeyValuePair("OfferToReceiveVideo", "true"))
            })
        }
    }

    private fun PeerConnection.setRemoteDestination(desc: SessionDescription) {
        setRemoteDescription(object : SdpObserver {
            override fun onCreateSuccess(d: SessionDescription?) {}
            override fun onSetSuccess() {}
            override fun onCreateFailure(error: String?) {}
            override fun onSetFailure(error: String?) {}
        }, desc)
    }

    // ── input plane helpers ───────────────────────────────────────────────

    private fun sendControl(json: JSONObject) {
        controlChannel?.let { dc ->
            val bytes = json.toString().toByteArray()
            dc.send(DataChannel.Buffer(java.nio.ByteBuffer.wrap(bytes), null))
        }
    }

    private fun sendKeyTap(vk: Int) {
        sendControl(JSONObject().apply {
            put("type", "key"); put("seq", seq.incrementAndGet())
            put("vk", vk); put("down", true)
        })
        sendControl(JSONObject().apply {
            put("type", "key"); put("seq", seq.incrementAndGet())
            put("vk", vk); put("down", false)
        })
    }

    private fun wsSignal(json: JSONObject) {
        ws?.send(json.toString())
    }

    // ── gamepad parity (task #16b, minimal JSON-plane path) ─────────────
    // A Bluetooth/USB pad connected to the phone surfaces as Android input
    // events; we translate them to the SAME XInput snapshot the web
    // controller sends ({"type":"pad"}) so the agent's GamepadMapper needs
    // zero changes. Sticks: AXIS_X/Y (left) and AXIS_Z/RZ (right), Android's
    // "up is negative" matches the browser convention, so the same -Y
    // negation applies. Triggers: LTRIGGER/RTRIGGER or GAS/BRAKE, whichever
    // the pad reports. Snapshots are quantized (sticks 1/32, triggers 16
    // steps) and sent ONLY on state change — an idle pad costs nothing.

    private var padBits = 0
    private var padLt = 0
    private var padRt = 0
    private var padAxes = FloatArray(4)      // lx, ly, rx, ry (-1..1)
    private var padDevice = 0
    private var padKey = ""

    private fun padBit(keyCode: Int): Int = when (keyCode) {
        KeyEvent.KEYCODE_BUTTON_A -> 0x1000
        KeyEvent.KEYCODE_BUTTON_B -> 0x2000
        KeyEvent.KEYCODE_BUTTON_X -> 0x4000
        KeyEvent.KEYCODE_BUTTON_Y -> 0x8000
        KeyEvent.KEYCODE_BUTTON_L1 -> 0x0100
        KeyEvent.KEYCODE_BUTTON_R1 -> 0x0200
        KeyEvent.KEYCODE_BUTTON_SELECT -> 0x0020
        KeyEvent.KEYCODE_BUTTON_START -> 0x0010
        KeyEvent.KEYCODE_BUTTON_THUMBL -> 0x0040
        KeyEvent.KEYCODE_BUTTON_THUMBR -> 0x0080
        KeyEvent.KEYCODE_DPAD_UP -> 0x0001
        KeyEvent.KEYCODE_DPAD_DOWN -> 0x0002
        KeyEvent.KEYCODE_DPAD_LEFT -> 0x0004
        KeyEvent.KEYCODE_DPAD_RIGHT -> 0x0008
        else -> 0
    }

    override fun dispatchKeyEvent(ev: KeyEvent): Boolean {
        val bit = padBit(ev.keyCode)
        val fromPad = (ev.source and InputDevice.SOURCE_GAMEPAD) != 0 ||
                      (ev.source and InputDevice.SOURCE_JOYSTICK) != 0
        // only consume real gamepad buttons — never touchscreen UI keys
        if (bit == 0 || !fromPad) return super.dispatchKeyEvent(ev)
        padDevice = ev.deviceId
        padBits = if (ev.action == KeyEvent.ACTION_DOWN) padBits or bit
                  else padBits and bit.inv()
        padEmit()
        return true
    }

    override fun onGenericMotionEvent(ev: MotionEvent): Boolean {
        if (ev.source and InputDevice.SOURCE_JOYSTICK == 0 &&
            ev.source and InputDevice.SOURCE_GAMEPAD == 0) {
            return super.onGenericMotionEvent(ev)
        }
        padDevice = ev.deviceId

        fun ax(axis: Int): Float = try {
            ev.getAxisValue(axis)
        } catch (e: Exception) { 0f }

        // left stick X/Y, right stick Z/RZ (Android: up is negative)
        padAxes[0] = ax(MotionEvent.AXIS_X)
        padAxes[1] = ax(MotionEvent.AXIS_Y)
        padAxes[2] = ax(MotionEvent.AXIS_Z)
        padAxes[3] = ax(MotionEvent.AXIS_RZ)
        // triggers: LTRIGGER/RTRIGGER or GAS/BRAKE, whichever the pad has
        val lt = maxOf(ax(MotionEvent.AXIS_LTRIGGER), ax(MotionEvent.AXIS_BRAKE))
        val rt = maxOf(ax(MotionEvent.AXIS_RTRIGGER), ax(MotionEvent.AXIS_GAS))
        padLt = ((lt.coerceIn(0f, 1f) * 255f).toInt() / 16) * 16     // 16 steps
        padRt = ((rt.coerceIn(0f, 1f) * 255f).toInt() / 16) * 16
        padEmit()
        return true
    }

    /** quantize + send on state change (device 0 semantics like the web) */
    private fun padEmit() {
        fun q(v: Float): Int =                     // 1/32 stick steps
            (v.coerceIn(-1f, 1f) * 32f).toInt().let { Math.round(it / 32f * 32767f) }
        val lx = q(padAxes[0]); val ly = q(-padAxes[1])   // XInput Y is up+
        val rx = q(padAxes[2]); val ry = q(-padAxes[3])
        val key = "$padBits,$padLt,$padRt,$lx,$ly,$rx,$ry,$padDevice"
        if (key == padKey) return                    // idle pad = zero traffic
        padKey = key
        sendControl(JSONObject().apply {
            put("type", "pad"); put("seq", seq.incrementAndGet())
            put("buttons", padBits); put("lt", padLt); put("rt", padRt)
            put("lx", lx); put("ly", ly); put("rx", rx); put("ry", ry)
            put("device", padDevice)
        })
    }

    /** release everything the pad held (activity paused / pad gone) */
    private fun padRelease() {
        padBits = 0; padLt = 0; padRt = 0; padAxes.fill(0f); padKey = ""
        sendControl(JSONObject().apply {
            put("type", "pad"); put("seq", seq.incrementAndGet())
            put("buttons", 0); put("lt", 0); put("rt", 0)
            put("lx", 0); put("ly", 0); put("rx", 0); put("ry", 0)
            put("device", padDevice)
        })
    }

    override fun onPause() {
        super.onPause()
        padRelease()   // a backgrounded phone must not leave pad keys stuck
    }

    override fun onDestroy() {
        peerConnection?.close()
        peerConnection = null
        ws?.close(1000, "bye")
        eglBase.release()
        super.onDestroy()
    }
}

// ─────────────────────────────────────────────────────────────────────────
// TouchOverlay — the core trick, lifted straight from the original app:
// touches are normalized against the RENDERED VIDEO RECT, not the screen,
// so letterboxing never shifts the coordinate space. Each event sends the
// FULL active pointer set with a monotonic seq (loss detection on the agent),
// exactly like MultiTouchReq in the original protocol.
// ─────────────────────────────────────────────────────────────────────────

class TouchOverlay(context: android.content.Context) : View(context) {

    @Volatile private var videoW = 1920f
    @Volatile private var videoH = 1080f

    var onEvent: ((JSONObject) -> Unit)? = null
    private val seq = AtomicInteger(0)
    private val pointers = HashMap<Int, JSONObject>()

    fun setVideoSize(w: Float, h: Float) {
        videoW = w; videoH = h
    }

    /** letterboxed rect the video actually occupies inside this view */
    private fun videoRect(): android.graphics.RectF {
        val vw = videoW; val vh = videoH
        if (vw <= 0f || vh <= 0f) {
            return android.graphics.RectF(0f, 0f, width.toFloat(), height.toFloat())
        }
        val scale = minOf(width / vw, height / vh)
        val w = vw * scale
        val h = vh * scale
        return android.graphics.RectF((width - w) / 2f, (height - h) / 2f,
                                      (width + w) / 2f, (height + h) / 2f)
    }

    private fun norm(x: Float, y: Float): Pair<Double, Double> {
        val r = videoRect()
        val nx = ((x - r.left) / r.width()).coerceIn(0.0, 1.0)
        val ny = ((y - r.top) / r.height()).coerceIn(0.0, 1.0)
        return nx to ny
    }

    override fun onTouchEvent(e: MotionEvent): Boolean {
        when (e.actionMasked) {
            MotionEvent.ACTION_DOWN, MotionEvent.ACTION_POINTER_DOWN -> {
                val idx = e.actionIndex
                val (x, y) = norm(e.getX(idx), e.getY(idx))
                pointers[e.getPointerId(idx)] = JSONObject().apply {
                    put("id", e.getPointerId(idx)); put("x", x); put("y", y)
                    put("phase", "down")
                }
                emit()
            }
            MotionEvent.ACTION_MOVE -> {
                for (i in 0 until e.pointerCount) {
                    val (x, y) = norm(e.getX(i), e.getY(i))
                    pointers[e.getPointerId(i)] = JSONObject().apply {
                        put("id", e.getPointerId(i)); put("x", x); put("y", y)
                        put("phase", "move")
                    }
                }
                emit()
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_POINTER_UP, MotionEvent.ACTION_CANCEL -> {
                val idx = e.actionIndex
                val (x, y) = norm(e.getX(idx), e.getY(idx))
                pointers[e.getPointerId(idx)] = JSONObject().apply {
                    put("id", e.getPointerId(idx)); put("x", x); put("y", y)
                    put("phase",
                        if (e.actionMasked == MotionEvent.ACTION_CANCEL) "cancel" else "up")
                }
                emit()
                if (e.actionMasked == MotionEvent.ACTION_POINTER_UP) {
                    pointers.remove(e.getPointerId(idx))
                } else {
                    pointers.clear()
                }
            }
        }
        return true
    }

    private fun emit() {
        val arr = JSONArray()
        pointers.values.forEach { arr.put(it) }
        onEvent?.invoke(JSONObject().apply {
            put("type", "touch")
            put("seq", seq.incrementAndGet())
            put("pointers", arr)
        })
    }
}
