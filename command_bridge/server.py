"""command_bridge.server — the tunnel. Serves the client page and carries audio both ways.

Endpoints
    GET  /              the phone client (single self-contained page)
    GET  /health        liveness and which server process (a random id), no auth, no information leak
    GET  /status        session state (token required)
    POST /say           synthesize text and push it to the connected client (token required)
    WS   /ws            the audio channel (token required, checked BEFORE the first frame)

The server holds **no LLM and makes no decisions**. It turns audio into turns in a log, and
turns text into audio. Everything else belongs to the agent driving it.
"""
from __future__ import annotations

import asyncio
import bisect
import contextlib
import datetime as _dt
import functools
import heapq
import itertools
import json
import math
import mimetypes
import os
import pickle
import re
import secrets
import shutil
import signal
import threading
import time
import uuid
import wave
import weakref
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
import numpy as np
from aiohttp import WSCloseCode, WSMsgType, web
from yarl import URL

from . import alerts as alerts_mod
from . import asr as asr_mod
from . import (
    brackets,
    clip_news,
    config,
    corrections,
    cues,
    degraded,
    final_asr,
    fleet_digest,
    gpustat,
    guest,
    heartbeat,
    hostnames,
    lan_tls,
    lane_delta,
    notices,
    pairing,
    requestlog,
    second_pass,
    security,
    speech,
    spoken_ids,
    store,
    timing,
    tts,
    turn_join,
    turndetect,
    voice_mute,
    voicecheck,
    voiceprint,
)
from . import camera as camera_mod
from . import colors as colors_mod
from . import heard_via as heard_via_mod
from . import lanes as lanes_mod
from . import liaison as liaison_mod
from . import live as live_mod
from . import mics as mics_mod
from . import native as native_mod
from . import owed as owed_mod
from . import paths as paths_mod
from . import vision as vision_mod
from .wake import WakeGate

# Per-process counter that makes every clip id unique even within one millisecond (see `_speak`).
_CLIP_SEQ = itertools.count(1)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# The static routes take a file's type from aiohttp's OWN `MimeTypes` table (web_fileresponse.CONTENT_TYPES),
# seeded on Windows from the registry, which need not know WebP: an image came back
# `application/octet-stream`. Registered on both tables.
mimetypes.add_type("image/webp", ".webp")
try:
    from aiohttp import web_fileresponse as _wfr
    _wfr.CONTENT_TYPES.add_type("image/webp", ".webp")
except Exception:   # an aiohttp without that table falls back to `mimetypes`, registered above
    pass
"""The client page ships INSIDE the package, not beside it.

This used to resolve to the parent of the package — correct in a checkout, and in an installed
wheel it points at `site-packages/web`, which does not exist. The failure would have been the
entire user interface returning 500 while every test on a developer's machine passed, because a
checkout always has the directory in both places."""


class _Pieces:
    """One turn's pieces, transcribed at his pauses while he is still talking.

    Parakeet is offline: a whole-turn decode costs ~0.1 s per second of speech and all of it lands
    AFTER he stops (2026-10-06: 11-20 s on minute-long turns). Committing a piece at each pause
    leaves only the tail for after he stops. Indices are in the segmenter's buffer samples, valid
    only while its `utterance_id` equals `base`."""

    def __init__(self, base: int | None = None) -> None:
        self.base = base
        self.upto: int | None = None
        """Buffer index the committed pieces cover up to; None until the first piece."""
        self.texts: list[str] = []
        self.task: asyncio.Task | None = None
        self.failed = False
        """A piece raised: the turn falls back to one whole decode rather than lose words."""
        self.cut = 0
        """The segmenter's front trim for the finished utterance, set at the close."""
        self.empties: list[tuple[int, int]] = []
        """(buffer start, samples) of each piece at least config.ASR_EMPTY_PIECE_STAMP_S long that decoded to
        nothing, the tail included; stamped with the turn as `asr_piece_empty` (`_stamp_empty_pieces`)."""

    def note_empty(self, text: str, start: int, samples: int, sr: int) -> None:
        """Remember a long piece that came back blank. Its audio is not kept here."""
        if not (text or "").strip() and samples >= sr * config.ASR_EMPTY_PIECE_STAMP_S:
            self.empties.append((start, samples))

    def usable(self, utterance_id: int) -> bool:
        return self.base == utterance_id and self.upto is not None and not self.failed


class AudioHub:
    """WHAT THERE IS ONE OF IN A PROCESS, whichever session the page shows (spec 059).

    The microphone, the page's sockets, speech recognition, turn detection, the voiceprint, the
    voice and the GPU belong to the room, not to a conversation. JJ: *"the agents do not
    belong to a particular session."* Every `TunnelState` in the process shares ONE of these, so a
    second session adds no model load and no GPU memory (NFR1); it also holds the session registry
    and which one is active. A `TunnelState` reads and writes these fields as if they were its own —
    see `TunnelState.__getattr__` — so none of the ~800 `state.<field>` reads had to change."""

    def __init__(self, session: str, token: str | None, gate_enabled: bool = True) -> None:
        # THE REGISTRY. `default` is where a request with no `session` goes; `active` is the one the
        # page shows, the only one that gets his turns and plays clips (FR2). One server-wide fact
        # (TC1): one microphone, one page holding it.
        self.sessions: dict[str, TunnelState] = {}
        self.default: str = session
        self.active: str = session
        # Pairing devices and the app's route pick were stored under the session the server started
        # with; they are the room's, so they stay keyed to it whichever session is active.
        self.home: str = session
        # The last switch, `seq` monotonic so a watch can tell A→B→A from nothing (FR6).
        self.switch: dict[str, Any] = {"seq": 0, "left": None, "active": session}
        # The second pass in shadow (second_pass.py), once a serve started one.
        self.second_pass: Any = None
        self.final_2b: Any = None      # COMMAND_BRIDGE_FINAL_ASR=cohere-2b: the 2B worker (final_asr.FinalReader)
        # Set when a page of his comes on screen: the live schedule looks at once, not at its next tick.
        self.live_wake = asyncio.Event()
        # {host, port, token, lan} once serving, so a session created later gets its runtime file.
        self.runtime: dict[str, Any] | None = None
        # Each session's one-line purpose (FR3), mirrored from `sessions/sessions.json`.
        self.purposes: dict[str, str] = store.read_session_purposes()
        self.token = token
        self.started_at = time.time()
        self.clients: set[web.WebSocketResponse] = set()
        # THE FLOOR: the socket whose frame opened the utterance in flight, and that utterance's id (`_floor_admits`).
        # With two pages capturing, the other's frames are dropped until it closes, and counted here per socket.
        self.floor_ws: Any = None
        self.floor_uid: Any = None
        self.floor_drops: dict[Any, int] = {}
        self.floor_idle_ws: Any = None                    # the one socket feeding the quiet while nobody holds it
        self.floor_rings: dict[Any, deque] = {}           # each other socket's own recent audio (`_ring_keep`)
        # WHICH SOCKET, ON A STAMP (vela, for mizar's two-page rerun): two pages on one machine share
        # `client` and `peer`, so each socket gets a short tag (`s1`, `s2`, ...) on first sight (`_socket_tag`), and the
        # utterance's opening socket's tag rides to utterance_end and turn_logged beside `utterance_via`.
        self.socket_tags: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.socket_seq = 0
        self.utterance_socket: dict | None = None
        # When the last clip sent to his page could have finished playing: the next clip's receipt deadline counts
        # from here (`_mark_due`). The HUB's, not a session's (mizar's F2, vela 09:57): one page plays every
        # session's clips one at a time, so a per-session clock let a clip's deadline pass before the clips ahead
        # of it in another session had played, and a clip he was about to hear came back unheard.
        self.air_until: float = 0.0
        # Each new socket whose connect flush has not run yet, with its no-hello fallback task (`_connect_flush`).
        self.awaiting_hello: dict[Any, asyncio.Task] = {}
        # The pages that said in their `hello` they can play a STREAMED clip (2026-10-07). Weak, so
        # a closed socket drops out on its own without a second cleanup path to keep in step.
        self.stream_clients: weakref.WeakSet = weakref.WeakSet()
        # SPEC 044: the apps that declared the primitive protocol in their `hello`, each with what it
        # last reported. Only these get `native` directives; a browser or an older app never does.
        self.native_clients: dict[Any, native_mod.NativeClient] = {}
        # His output pick on the app's caret, kept in the session dir so a restart keeps it.
        self.native_pick: int | None = native_mod.load_pick(config.session_dir())
        # SPEC 049: every address the app can reach this server on, in the order it tries them.
        # Seeded with the home Wi-Fi in build_app, refreshed by `_refresh_paths` while serving.
        self.paths: list[dict[str, str]] = []
        self.wake = WakeGate(enabled=gate_enabled)
        # When (epoch) the last agent clip to him PLAYED THROUGH on his device, or None. His reply to it reopens the
        # wake gate's window from that moment (`_reopen_on_reply`). Wall clock, because the receipt is: the gate's own
        # clock is audio time.
        self.reply_window_from: float | None = None
        self.recognizer = asr_mod.Recognizer()
        # THE RECOGNIZER A DECODE HUNG ON (`_transcribe_turn`'s watchdog): while set, `recognizer` is the CPU recovery,
        # and this one comes back the moment its hung call returns (`asr_recovered`). None when nothing is stalled.
        self.asr_stalled_from: Any = None
        # The ONE CPU recognizer a stall recovers on, and the task building it (the pre-read, vela: five turns
        # queued behind one hung call must not each load another model). Dropped once the GPU one is back.
        self.asr_recovery: Any = None
        self.asr_recovery_task: asyncio.Task | None = None
        self.asr_recovery_failed = False          # (its failure told once per stall)
        self.asr_stall_event: asyncio.Event | None = None   # set while a stall is on (`_stall_event`)
        # What status shows while stalled (`asr_stall`): the turn, since when, the engine that hung. None otherwise.
        self.asr_stall: dict[str, Any] | None = None
        # Spec 053: when the GPU is lent (speech-to-text and the voice on the CPU), the epoch the
        # lease runs out; None while held. The lock serializes release / restore / the lease check.
        self.gpu_lent_until: float | None = None
        # The recognizer recycle (gpu_recycle.py): the GPU's used MB once the models were loaded, re-measured after
        # each recycle, and when the last one ran.
        self.gpu_base_mib: int | None = None
        # Whose GPU memory the base is: "own" (this server, gpu_own.py) or "whole" (nvidia-smi). Compared like with
        # like only, so a switch starts a new base.
        self.gpu_base_source: str | None = None
        self.gpu_last_recycle: float = float("-inf")
        # When his last utterance closed (epoch), for the recycle's quiet window; None until he first speaks.
        self.last_heard_at: float | None = None
        self.gpu_lock = threading.Lock()
        # Spec 057: the event that asks the status pump to re-check now, made on the server's loop at
        # startup. ONE pump serves every session's subscribers (each session keeps its own set).
        self.status_dirty: asyncio.Event | None = None
        # The one place the model meets the pure segmenter. Injected rather than imported
        # so UtteranceBuffer stays testable without an 8 MB download — see its docstring.
        self.turn = turn = turndetect.TurnDetector() if config.turn_detect_enabled() else None
        self.buffer = asr_mod.UtteranceBuffer(
            turn_detector=(turn.complete if turn else None),
            turn_prob=((lambda: turn.last_prob) if turn else None),
            # the hold rule reads the words he has said so far, from the preview of THIS utterance only
            latest_words=lambda: _latest_preview(self),
        )
        # Is there a voice in the utterance in flight (voicecheck.py)? Reads `buffer`, so there is one of
        # each. Not loaded until `serve` warms it: until then, and on any failure, the energy rule decides.
        self.voice_model = voicecheck.VoiceModel() if config.voice_check_enabled() else None
        self.voice_check = voicecheck.VoiceCheck(self.voice_model)
        # While muted, the ONLY audio path: its own segmenter, listening for "hey <lane> unmute" (spec 064)
        self.mute_buffer: asr_mod.UtteranceBuffer | None = None
        # Each open UI page's reported signature (POST /page/seen), so `status` can say which run the code on disk
        self.page_seen: dict[str, dict[str, Any]] = {}
        self.frames_received = 0
        self.samples_received = 0
        self.last_played: str | None = None
        self.last_error: str | None = None
        """The most recent error from ANY subsystem. Kept for compatibility, and it is the field
        that misleads: see `errors` below."""

        self.errors: dict[str, str] = {}
        """The most recent error PER SUBSYSTEM — tts, asr, voiceprint, transport, client, turn.

        Twelve places write `last_error` and they share one slot, so the last one to fail wins.
        On 2026-08-10 that meant a `voiceprint: No module named 'sherpa_onnx'` — an optional
        subsystem nobody was asking about — sat in the field while the TTS failure being actively
        diagnosed had already been overwritten. The person debugging was reading a true statement
        about the wrong component.

        Keyed by subsystem so an unrelated failure can never hide the one you are chasing."""
        self.client_sr: int = config.TARGET_SR
        """The rate from the most recent `hello`, kept for `status`. NOT used to resample: see
        `client_srs`."""
        self.client_srs: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        # Each socket's microphone profile (spec 066), and the one the latest audio frame came through
        self.client_profiles: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.voice_profile: str = "other"
        # ...and each socket's microphone LABEL as the page reported it, and the latest one's, for the
        # `voice_scored` stamp (vela, 2026-11-14: the review of the voiceprint window needs the device).
        self.client_devices: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.voice_device: str | None = None
        """Each socket's own announced rate (spec 030 review). One session-wide rate let whichever
        client said `hello` last decide how EVERY client's frames were resampled — the Android app's
        16 kHz audio reached ASR at a third of its speed the moment a 48 kHz canvas page opened."""
        self.client_seen: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        """Each socket's peer address and when it connected, for the `channel` stamp: which client
        opened or closed his conversation, and whether it was a reconnect re-assert or a tap."""
        self.vision_grants: dict[str, dict] = {}
        """His consent to screen captures, PER LANE, for THIS server run only (vision.py): lane -> {at, turn, text}.
        Granted only by his own words caught here ('hey <lane>, look at my screen'), never by an agent (mizar, on
        214ece5); consent each session, as he ruled for the phone screen 11-14 12:57:08; never persisted."""
        self.camera_grants: dict[str, dict] = {}
        """His consent to PHONE CAMERA stills, per lane, apart from the screen's (vela 2026-11-18 14:04: the camera sees
        his room): 'hey <lane>, look through my camera'. Same rules: his voice only, revoked by the orb off, lapses."""
        self.vision_watches: dict[tuple[str, str], dict] = {}
        """Keep an eye (JJ; vela): (lane, source) -> {every, interval, last_hash,
        wakes, started, last_change, task}. Each needs a live grant for its source and ends with it."""
        self.camera_clients: dict[Any, bool] = {}
        """The pages whose hello said they have a camera -> whether that page is the shell inside the app's WebView
        (`in_app`). camera.py asks one of them, the app's first. The app's own service socket has no camera."""
        # WHERE HE IS SPEAKING FROM (JJ): per socket, what the server saw of its path (`net`), what
        # the page or app reported of itself (`report`: mobile, connection, visible, mic + output labels, the app's
        # network), and the paired device key it came with (only to pair the app with its own WebView, never shown).
        # `via` caches the built `heard_via`, dropped on every change, because every audio frame reads it.
        self.client_net: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.client_report: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.client_key: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.client_via: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        # The last line each socket typed (`_on_typed`): the same line again inside TYPED_DUPLICATE_S is a resend.
        self.typed_last: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        # Each socket's page or app instance (its hello's `instance`), and the typed sends each instance has logged by
        # ref: a send repeated on its new socket after a reconnect is answered with the first turn, never logged twice.
        self.client_instance: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.typed_refs: dict[str, dict[str, dict[str, Any]]] = {}
        self.utterance_via: dict | None = None
        """The `heard_via` of the socket whose frame OPENED the utterance in flight: what its turn is stamped with."""
        self.utterance_via_for: int | None = None
        """The buffer's `utterance_id` that `utterance_via` was taken for: a later edge in the same utterance keeps it."""
        self.pairing = pairing.Pairing(session)
        """Live one-time pairing codes and the bad-code lockout (spec 031); devices live on disk."""
        self.client_mic: dict = {}
        """The page mic's actual processing settings, from its `hello` (see handle of "hello")."""
        self.cues_enabled: bool = config.cues_enabled()
        self.speech_speed: float = config.speech_speed()
        """Live speech speed, in the SPEED unit (higher is faster). Held in server state rather
        than read from env per call, so "talk faster" can be honoured mid-conversation instead of
        requiring a restart — and seeded from the settings file, so the value tuned by ear last
        session is the value this session starts with."""
        self.sentence_pause: float = config.sentence_pause()
        """Live too, and persisted for the same reason: this is a pacing preference tuned by ear,
        and re-setting it on every server start meant the right value lived only in a running
        process."""
        self.undelivered: list = []
        """Clips synthesized while nobody was connected, waiting for the phone to come back.

        Android suspends a backgrounded tab, so the socket drops every time the phone locks — and
        `/say` used to answer 409 and throw the reply away. Over one session that silently ate
        several answers, and from the owner's side he had simply asked a question and never been told
        anything. Live, 2026-08-01: "whenever the client is disconnected or you detect that my
        phone is locked or whatever, you should queue up your reply back to me. So whenever I
        reconnect, they all send down to me."

        Bounded by BOTH count and age, because the failure mode of an unbounded queue is worse
        than the one it fixes: reconnecting after a long break and being read a stack of stale
        answers to questions you have stopped caring about.

        Shared by every session (spec 059): it is the PAGE's queue. Each clip records its session,
        and the flush parks one whose session is no longer active on that session's hold."""
        self._clip_lock = asyncio.Lock()
        """Held across a clip's header AND its bytes, so the pair cannot be split.

        The protocol is "JSON header, then the binary frame it describes", and the client pairs
        bytes with the most recent header. Concurrent `_speak` tasks broke that invariant: with
        two replies in flight the wire could carry header1, header2, bytes1, bytes2, and the
        second header overwrote the first before any audio arrived — so one reply played under
        the other's identity and the other was dropped.

        This is the SAME defect the owner heard on the move ("those two play together, overlapping one
        on top of the other") surviving one layer deeper than the first fix. Queuing playback on
        the client made the audio serial; it could not restore a pairing the server had already
        scrambled. An invariant the client depends on has to be guaranteed by the sender.
        """
        # NO `verbose` HERE ANY MORE (JJ: "This mode should be the only mode"). It was a
        # flag the server stored and published for the agent, defaulting OFF on a fresh install;
        # narrating is now the only mode, so there is nothing to carry.
        self.mics = mics_mod.Mics()
        """Who has a microphone on (mics.py); `capturing` below reads it.

        Has the client actually started its microphone, or is it just *connected*?

        These look identical from the agent's side and are not the same thing at all. A page that
        has loaded but never been tapped holds an open WebSocket, reports `clients: 1`, and sends
        no audio — so an agent sits in `watch` believing someone is listening to it. Live
        2026-08-03: "I just refreshed the UI and I didn't hit tap to start, you should have a way
        to be aware of that."

        Reported by each client for itself rather than guessed, and backed up by its audio, so a wedged
        page that claims to be capturing is still detectable, and so is one that sends without saying.
        """
        self.frames_refused_closed: int = 0
        """Audio frames that arrived with the conversation closed, each dropped unread."""
        self.last_audio_at: float = 0.0
        """`time.monotonic()` of the most recent audio frame. 0 means none ever arrived."""
        self.utt_frame_gap_max: float = 0.0
        """The largest gap between two of the page's frames inside the utterance now open (`_note_frame_gap`), taken
        with the turn by `_closed_turn` and reset there: a capture that stalls mid-sentence shows here."""
        self.utt_closed_by: dict | None = None
        """Set by a flush (`_close_utterance`: a stale close, a mute, a switch, a dropped socket) with how long the
        frames had been quiet; None when the segmenter closed it. Taken by `_closed_turn`."""
        self.last_speech_at: float = 0.0
        """`time.monotonic()` of the last frame the segmenter called speech (or an open utterance).
        0 means never. The pre-speech grace measures his silence from here instead of starting a
        fresh 0.8 s wait every time."""
        self.muted: bool = store.read_muted(session)
        """Whether he has muted his microphone. ENFORCED HERE, in `_on_audio`, and RESTORED from disk at
        start: a restart that came back unmuted would log what is said in a room he had muted. Every
        change goes through `_apply_mute`, which persists it.

        **Mute is one direction only.** He cannot be heard; he can still hear. That is the whole
        difference from `channel_open` below, and separating them is what lets him silence his
        own microphone in a meeting without also losing the reply he is waiting for."""
        self.channel_open: bool = False
        """Is the conversation live AT ALL — the orb.

        Off means neither direction carries: no audio up, and **nothing plays down**. Replies
        synthesized while it is closed go to `undelivered` and arrive when he reopens it.

        Live, 2026-08-06: *"the orb should control whether or not this interaction is live...
        if I turn off the orb, that means that you cannot talk to me either. And your responses
        get queued up server side until I turn the orb back on."*

        **Why this is not the same flag as `capturing`.** `capturing` answers "is the microphone
        running", which is a fact about hardware and permissions. This answers "is he in the
        conversation", which is a decision he made. They coincided while the orb did both jobs,
        and that is exactly why the orb could not express "listen to me but do not talk yet"."""
        self.barge_buf: np.ndarray | None = None
        """Audio accumulated WHILE THE AGENT IS SPEAKING, for the barge-in identity check.

        Separate from the utterance buffer on purpose: that one is segmenting a turn, this one is
        answering a different question — "is the person talking over me actually him". Discarded
        the moment the agent stops speaking, so it never grows without bound."""
        self.speaking_lane: str | None = None
        """WHOSE CLIP IS CURRENTLY IN THE AIR (spec 016 FR3).

        The `played` receipt arrives from the client carrying a clip id and nothing else, and it is
        the only party that knows when audio actually STOPPED — the server knows only when it
        finished sending. So the receipt is what returns a lane to rest, and by the time it lands
        the conversation may have moved to somebody else. Recording the owner when the clip goes
        out is what stops that receipt releasing the wrong agent."""
        # clip id -> the text spoken, so a `played` receipt (which carries only the id) can report
        # WHAT was heard. Popped on the receipt.
        self.clip_text: dict[str, str] = {}
        # The echo guard's memory (echo.py): recent clips as {id, text, sent_at, played_at}. Kept
        # apart from `clip_text`, which is popped on the receipt — the echo can still be arriving
        # after it.
        self.recent_spoken: list[dict] = []
        # Clips between `say` and being stored (synthesizing, or holding for his speech), for the
        # graceful-shutdown drain; and the moment the page confirmed the shutdown notice played.
        self.synth_inflight: int = 0
        # Clips handed over but not yet whole and out, by id; and the `say --now` ones, whose agent was already told
        # "queued" (`_made_whole`, `_persist_held`).
        self.half_made: set[str] = set()
        self.saying_now: dict[str, dict[str, str]] = {}
        self.shutdown_notice_played: asyncio.Event | None = None
        # The lane that was live when he opened his mouth, or None between utterances. Routing
        # reads THIS rather than `lanes.current`, so a switch made while he is still being
        # transcribed does not redirect what he already said (spec 023).
        self.utterance_lane: str | None = None
        # 🔴 WHICH LANE EACH IN-FLIGHT CLIP BELONGS TO (spec 024). `speaking_lane` is ONE slot for
        # N agents, so a second clip going out overwrites the first, and the first `played`
        # receipt then releases the wrong lane and nulls the slot — leaving the real speaker on
        # "speaking" with nothing left that can clear it. JJ: *"I see an agent lane
        # that has its hand raised. And when I switch to it, it doesn't start playing. And another
        # lane says speaking."* The receipt has always carried a clip id; this is what lets it
        # name a lane.
        self.clip_owner: dict[str, str] = {}
        # The sockets each clip may be sounding on: the ones it was sent to, and any that came back still playing it
        # (`_sounds_on`). Never on the clip's own record, which a restart pickles.
        self.clip_on: dict[str, weakref.WeakSet] = {}
        # Pages whose hello said `sound: false`: not started, read-only, or the phone app's own page, whose service plays.
        self.silent_clients: weakref.WeakSet = weakref.WeakSet()
        # A monotonic ticket per clip handed to the browser, in send order. The browser plays them
        # in the order it received them, so the OLDEST ticket still in flight is the one on the
        # speaker — which is what `playing_clip` derives from. A counter rather than a timestamp
        # because a flush sends clips that were composed minutes ago, and when they were WRITTEN
        # says nothing about when they were SENT.
        self._sent_seq: int = 0
        self.barges: int = 0
        self.last_barge_score: float = 0.0
        # THE CLIP A SAME-LANE BARGE CUT, until his utterance says whether he really spoke (`_settle_barge_cut`):
        # {"lane", "rec" (its in-flight record, the same dict a stream still fills), "at" (monotonic)}, or None.
        self.barge_cut: dict | None = None
        # A wordless barge's replay goes out under a new id (`_return_barge_cut`): its count, and each replay's first
        # play {replay id: original id}, so the replay's full receipt resolves the original's phone notice. Capped.
        self.replays: int = 0
        self.replay_of: dict[str, str] = {}
        self.user_speaking: bool = False
        """The CLIENT's own report that he is talking right now.

        The server already infers this from `buffer.speech_active`, and that inference is what let
        the agent cut across him: it is derived from audio that has already crossed the network
        and been segmented, so it lags the actual sound by a buffer plus a hop. The client knows
        from the microphone level, immediately.

        Used ADDITIVELY with the server-side signal — hold if either says he is talking. A false
        positive costs a moment of delay; a false negative costs interrupting him, which is the
        failure this exists to prevent. Live, 2026-08-06, having just been interrupted: *"the
        client needs to send a signal back to the server whenever it's detecting me speaking so
        that you don't interrupt me."*"""
        self.speech_pending: int = 0
        """Utterances that have CLOSED and are not yet in the log — transcription in flight.

        THE INVARIANT MADE OBSERVABLE. He stated it himself, 2026-08-17: *"the gist is making sure
        that there's any speech drained before you speak."* A count of pending speech is that
        sentence as a field.

        It exists because there is a window in which both speech signals read false and he has
        nevertheless just spoken: the segmenter has closed the utterance and the recognizer has not
        finished. Measured 2026-08-05 at ~1-2 s, and ~13 s on long dictation. A wait that returned
        in that window would hand back nothing while he sat waiting for an answer — the same
        failure as interrupting him, wearing different clothes.

        Incremented synchronously at the close, before any await, so no `/status` can be served
        between the buffer emptying and this rising."""
        self.noise_pending: int = 0
        """How many of `speech_pending` closed with no voice in them. Still counted there, so a restart's
        drain waits for them like any turn in transcription; not published as him speaking."""
        self.utt_seq: int = 0
        """The last turn id `_closed_turn` gave out; every timing stamp of that turn carries it (`utt`)."""
        self.closed_buf_utt: int | None = None
        """The segmenter's id (`buffer.utterance_id`) of the utterance that just closed, set at the close and taken by
        `_closed_turn`. A turn's `utt` exists only from its close, so the previews and pieces stamped while he spoke
        carry this id (`buf_utt`), and `utterance_end` carries both: that is how they join their turn."""
        self.turn_queue: asyncio.Queue | None = None
        self.turn_worker: asyncio.Task | None = None
        """Closed turns waiting for `_emit`, and the ONE task that logs them in close order (`_queue_turn`): no socket
        reader waits on a transcription. Made on the first close, on the loop that serves the sockets."""
        self.held_turn: _HeldTurn | None = None
        """A turn ready for the log, held because he is already speaking again (turn_join.py). Counted in
        `speech_pending` while held, so a say, a restart and a session switch all wait for it."""
        self.embedder = voiceprint.Embedder()
        self.voice_samples: int = 0
        self.partial_busy: bool = False
        self.last_partial_at: float = 0.0
        self.partial_text: str = ""
        self.partial_utt: int | None = None
        """The utterance (buffer.utterance_id) `partial_text` was decoded from."""
        self.pieces = _Pieces()
        """The in-flight turn's pieces, transcribed at his pauses while he is still talking. See
        `_maybe_commit`."""

    @property
    def capturing(self) -> bool:
        """Is a microphone on, on ANY connected client (mics.py)? Setting it speaks for the whole room: every answer
        is forgotten, and True stands for one client that says so."""
        return bool(self.mics.holders(time.monotonic()))

    @capturing.setter
    def capturing(self, value: bool) -> None:
        self.mics.said.clear()
        self.mics.heard.clear()
        if value:
            self.mics.says(None, True, time.monotonic())


class TunnelState:
    """One CONVERSATION's state — its log, lanes, cursors, holds, liaisons (spec 059).

    Deliberately small — state that grows is state that lies. What there is one of per process
    (the microphone, recognizer, voice, sockets) is the shared `AudioHub`, reached through the same
    attribute names: `state.clients` IS `state.hub.clients` for every session in the process."""

    hub: AudioHub
    last_error: str | None        # the hub's (spec 059); annotated so `fail()` does not narrow it

    def __init__(self, session: str, token: str | None, gate_enabled: bool = True,
                 hub: AudioHub | None = None) -> None:
        # The hub first: every shared name assigned below would otherwise land on this instance.
        object.__setattr__(self, "hub", hub if hub is not None else AudioHub(session, token, gate_enabled))
        self.hub.sessions.setdefault(session, self)
        self.session = session

        # WHERE THE LOG STOOD WHEN THIS PROCESS STARTED — the debt line for `unanswered_s`.
        #
        # A restart meets a log it did not live through. Measured on the first one after FR8
        # shipped: with no baseline the scan reached the top of a 2,442-turn history and reported
        # `unanswered_s: 1035657` — twelve days, which is the age of the LOG rather than the length
        # of his wait, and it would have read as an alarm on every restart forever.
        # **An agent cannot owe a reply to a turn it was never given.**
        try:
            self.baseline_turn_id = store.last_turn_id(session)
        except OSError:
            self.baseline_turn_id = -1
        # Failsafe capture: everything the server actually received, at 16 kHz. Borrowed from
        # a sibling project, where it repeatedly turned "the ASR is bad" into a question you can
        # answer by listening — is the audio quiet, clipped, or fine and the model just wrong?
        # EACH SESSION HAS ITS OWN, open until nobody records: shared, what was said after a switch went into the file of
        # the session left; closed at the switch, going back would start that session's file again from nothing.
        self._wav: wave.Wave_write | None = None
        self.last_lane_activity: dict | None = None
        """The last `lane_activity` message computed for this session (the broadcast, or a page's first push), so a
        `ready` can carry it without waiting for a fresh one. None until the first is computed (`_ready_frame`)."""
        self.lane_activity = lane_delta.Sent()
        """Which full `lane_activity` each socket holds, so a socket that asked for deltas gets only the lanes that
        changed since (lane_delta)."""
        self.lanes = lanes_mod.LaneRegistry(lanes_mod.lane_name_for_wake(config.wake_name()))
        """Who is in the meeting, and who is being talked to (spec 012 FR1).

        The server's own `--wake` name is the DEFAULT lane, and it is the lane every turn already
        on disk belongs to — those turns carry no `lane` key, and a live session has thousands of
        them. Until a second lane is registered this is a one-element registry that can neither
        switch nor refuse, which is what makes NFR3 true by construction rather than by care."""
        # 🔴 THE ROOM SURVIVES A RESTART (spec 019 FR1). The registry itself is pure state with no
        # I/O — deliberately, so the routing rules stay unit-testable without a session directory —
        # so the RESTORE lives here, at the one place that has both a session name and a registry.
        #
        # ⚠ **The DEFAULT is not restored, only the guests.** `--wake` is what he typed on THIS
        # start; a persisted default silently overriding it would make the flag a suggestion. A
        # name that is already the default is skipped rather than re-added.
        _persisted = store.read_lanes(session)
        for _name in _persisted:
            if _name != self.lanes.default:
                try:
                    self.lanes.add(_name)
                except lanes_mod.LaneError:
                    pass       # a stale or now-invalid name must not stop the server starting
        # AND THEIR ORDER (spec 029 FR3). The default is always re-created first, so without this a
        # `lane order` that moved it was undone by every restart.
        try:
            self.lanes.reorder([n for n in _persisted if n in self.lanes.names])
        except lanes_mod.LaneError:
            pass
        # Hues assigned to lanes the roster does not colour, by name (spec 029 FR5).
        self.lane_colors_assigned: dict[str, str] = store.read_lane_colors(session)
        # AND THE LANE HE WAS ON (JJ: *"I want the lane that I am on to be remembered across
        # restarts. So that this way you can just restart."*). Every restart used to drop him on the
        # default lane, so his next sentence to dexter was delivered to magnus — twice that afternoon.
        # Restored only if that lane is still in the room.
        _live = store.read_live_lane(session)
        if _live and _live in self.lanes.names:
            self.lanes.current = _live
        # Spec 057: subscribers to `/status/stream` (one queue each) — per session, because each
        # session's snapshot is its own. The pump and its wake event are the hub's.
        self.status_subs: set[asyncio.Queue] = set()
        # What each of his open pages says it shows (`canvas_view`). In memory on purpose: after a restart
        # nothing is known until a page says so again, never a value from before.
        self.page_views: dict[str, dict[str, Any]] = {}
        # Set by a page's view report when it comes on screen: the board push waits on it (board_period), so a page
        # back on screen gets the board at once rather than after the unseen period.
        self.board_wake = asyncio.Event()
        self.turns_logged = 0
        self.consumed_cursor: int = store.read_consumed_cursor(session)
        """Seeded from disk, not from -1: the turn log survives a restart, so the read position
        must too, or a bounced server reports the whole log as pending (the 307-of-306 bug,
        2026-08-14). -1 still means "never consumed" — a fresh session has no file."""
        self.guest_lanes: set[str] = guest.load(session)
        """Spec 042: lanes where a voice that is not his is still addressed (tagged `guest`)."""
        self.liaisons: dict[str, list[str]] = liaison_mod.load(session)
        self.back_at = 0.0
        """When he last came back with the orb on: he turned it on, or a page of his connected (`_flush_undelivered`)."""
        # `say --intent --answers`: per lane, the ids an "about to" clip named, carried by that lane's next result clip.
        self.held_answers: dict[str, list[str]] = {}
        """Specs 037/038: each liaison lane → the workers it manages explicitly; empty = mode off.
        Persisted. See `liaison.py` for the rules."""
        self.teams: dict[str, list[str]] = liaison_mod.load_teams(session)
        """A worker that leads workers of its own → those workers (2026-10-27: Phoenix controls Mira).
        Not liaisons — they never speak to him. Persisted in the same file; empty without liaisons."""
        self.watch_open: bool = False
        """Is an agent sitting in `watch` RIGHT NOW.

        Unambiguous on purpose. `agent_state == "idle"` almost means this, and cannot be used for
        it: idle is also what a freshly started server reports before any agent has ever called, so
        a caller that read idle as "someone is listening" would stay silent on exactly the session
        where nobody ever arrived.

        It is what the concurrent-watch refusal reads: a watch run DETACHED leaves the harness
        idle, so without a positive "an agent is in `watch`" signal the tool cannot tell a detached
        listener from an absent one, and would let a second watch start and race the first.

        **Session-wide, and it stays that way**: it means literally "some agent is waiting here".
        With lanes that is no longer the question a second agent needs answered, so it is joined
        by `watching_lanes` rather than redefined. Redefining it would have silently changed the
        answer given to every existing caller (spec 012 TC7)."""

        self.lane_states: dict[str, str] = {}
        """What EACH agent is doing (FR8), keyed by lane.

        `agent_state` above stays the LIVE lane's state and keeps its original meaning, because it
        is what the orb paints and the orb must not flicker with a background agent's work. This
        is the fan-out that lets the lane strip show all of them at once — which is what he asked
        for: *"I would like to be able to keep track of, still, see if one agent is thinking,
        transcribing, or synthesizing."*"""

        self.lane_spoke_at: dict[str, float] = {}
        """When each lane last SPOKE, as a wall clock, for `unanswered_s` (spec 013 FR8).

        **The half of the bound the log cannot supply.** The turn log says when he spoke; only the
        server knows when an agent answered. Together they say how long he has been waiting, which
        is what turns *"fold the turns in and wait again"* from an instruction with no exit into a
        number an agent can compare — the livelock he named on 2026-08-24: *"you get blocked in
        watch instead of responding."*

        ⚠ **Keyed by lane and not session-wide.** With three agents, Codex answering says nothing
        about how long Claude has kept him waiting, and a session-wide stamp would report the most
        responsive lane's clock to every other one."""

        self.barge_open_at: float = 0.0       # monotonic, when `barge_open` was last set (`_barge_holds`'s bound)
        self.barge_open: bool = False
        """A barge fired and his turn has not closed yet. The barge can fire on his voiceprint before the server's own
        speech detector opens (the fourth verifier, 2026-11-17), so `reply_held` can read False while he is talking;
        while this is set only his turn closing may release the live hold."""
        self.lane_heard_at: dict[str, float] = {}
        """Per lane, when the newest clip he heard through was said (its `at`). One said before it with no receipt is not
        played after it (`_overtaken`)."""
        self.lane_awaiting_read: dict[str, int] = {}
        """Per lane, the id of his latest turn addressed to it, until that lane's OWN cursor reads past it.
        While set, the lane's held clips stay held (`_release_live_hold`; magnus, 2026-11-17 16:44): a clip
        older than his words must not answer them before the agent has read them. Keyed by the lane's own
        cursor, never the session one, because any lane's read moves that."""
        self.lane_consumed: dict[str, int] = store.read_lane_consumed(session)
        """How far EACH lane has actually read (spec 015 FR1). Seeded from disk like
        `consumed_cursor`, so a restart does not bring every lane back having "read nothing" and
        light up every old turn as unread on the cards (2026-09-30).

        🔴 **`consumed_cursor` is one integer for the whole session, and with N lanes that is a
        lie.** Whichever lane's `watch` reported last overwrites it, so a turn addressed to Claude
        renders as read the moment Atlas reads something later — a turn Claude's own
        `watch --lane claude` never delivered and never will.

        Spotted by JJ on the page: *"whenever one lane reads, I think we're marking
        everything as read."* 🎯 **It is the same seam as the unread-refusal bug caught that
        morning, and the half that was left:** `012` made delivery per-lane, `013` built the
        receipt on the session-wide cursor, and nothing connected them.

        ⚠ **Monotonic per lane.** A cursor only ever moves forward here, because a `watch` resuming
        from an older `--since` is re-reading, not un-reading, and a receipt that flickered back to
        grey would be worse than one that was never drawn."""

        self._unanswered_scan: dict[str, Any] = {}
        """`lane_unanswered`'s memory: per lane, the cursor it measured from, how far into the log it has
        weighed, and the oldest debt found so far. Lets a snapshot weigh only new turns (2026-11-13)."""
        self.lane_read_through: dict[str, int] = {}
        """Per lane, the highest turn id that lane had in hand when it last SPOKE (013 FR7).

        **The blue-tick half of the receipt, and the only one of the three states that is real
        evidence.** He asked for WhatsApp's semantics: *"once it's sent, it's one check. Once it
        arrives to the destination, it's two checks. And once the recipient has read the message,
        the two checks turn blue."*

        ⚠ **In this tool "delivered" and "read" are the SAME event** — a `watch` both hands a turn
        over and advances the cursor — so a naive mapping would have two of the three states rise
        together and the third never appear. What actually separates them is ANSWERING: the cursor
        moving proves an agent was given the turn, and a clip spoken afterwards proves something
        was done with it. That is the distinction he cares about, and it is the one a machine can
        honestly make."""

        self.lane_held: dict[str, list] = {}
        """Clips an off-lane agent produced while he was talking to somebody else (FR7).

        ⚠ **DELIBERATELY NOT `undelivered`.** That queue plays as soon as somebody can hear it, and a
        barge empties it onto the holds (`_undelivered_to_holds`). A lane he is NOT on waits for him to
        come to it: he has not interrupted it and cannot even hear it.

        ⚠ **THIS DOCSTRING SPENT FIVE SPECS ATTACHED TO THE WRONG FIELD.** Specs 021 through 025
        each inserted a new attribute between `lane_held` and the string documenting it, so by
        2026-08-26 it was thirty lines below and reading as `playing_clip`'s. Keep new fields
        BELOW this closing quote."""

        # Replies that aged out before he came back to that lane, waiting to be handed to the
        # agent that wrote them the next time it opens a watch. Cleared on delivery, so each
        # expiry is reported exactly once and a re-armed watch does not keep re-announcing it.
        self.lane_expired: dict[str, list] = {}
        # 🔴 THE OTHER HALF OF `lane_expired`: clips the PAGE CONFIRMED it played, per lane, handed to
        # the agent that wrote them on its next watch-open (JJ: *"the client should have
        # a way of telling you that, right?"*). The page has always sent a `played` receipt; the
        # server used it only to free its copy, so an agent could never tell a clip he HEARD from one
        # still held — which is what sent agents re-saying clips he had already heard. Bounded by the
        # same count cap, cleared on delivery.
        self.lane_played: dict[str, list] = {}
        # When each lane's clips ended, kept after `lane_played` is handed over: a watch holds his turns against it
        # (`clip_news`, `handle_clips_take`). In memory only: after a restart a turn says less, never something wrong.
        self.lane_clip_ends: dict[str, list] = {}
        # The ids whose agent WAS told they played (insertion-ordered, capped like `clip_text`), because `lane_played`
        # is emptied by the watch that takes it: an `already` receipt tells the agent only if its id is not here, so
        # it is never told twice. In memory only: after a restart a restored clip reads as untold,
        # which it almost always is (it was held or in flight, unreceipted).
        self.told_played: dict[str, None] = {}
        # Clips a CROSS-LANE barge put back on their hold (spec 014 FR5 / 026 FR3): the stop's own receipt,
        # cut, is on its way and must neither retire the clip nor record a cut (2026-11-13 audit).
        # Keyed by clip id, valued by when it went back (monotonic), so the cap drops the OLDEST.
        self.cross_lane_returned: dict[str, float] = {}
        # THE IDLE ANCHOR (spec 024). Each lane's newest played receipt — {clip, played_at} — kept
        # beside `lane_played` because that list is cleared when a watch takes it, while the anchor
        # must survive every re-arm: `watch --idle` measures his silence from it. A cut clip counts
        # (KD6): its receipt marks the moment the sound stopped. In memory only, so a restart has no
        # anchor until a clip plays again, and therefore cannot produce a spurious idle (NFR3).
        self.lane_last_played: dict[str, dict] = {}
        # The anchor clip whose silence was already reported to that lane (spec 024 FR4): one idle
        # wake per silence, shared by every watch on the lane so a re-arm cannot report it twice.
        self.lane_idle_fired: dict[str, str] = {}
        # lane -> the id of the ONE watch that owns it (the newest). See handle_watching.
        self.lane_watch_ids: dict[str, str] = {}
        # 🔴 SENT TO THE CLIENT, NOT YET CONFIRMED PLAYED (spec 022). The flush used to POP from
        # `lane_held` and push straight to the browser — which walked the clips out of the one
        # store barge-in is documented never to touch, and into the playback queue it empties
        # wholesale. JJ lost three of Kepler's replies that way. Holding a copy here
        # until the `played` receipt arrives is what makes the client queue disposable again.
        self.lane_inflight: dict[str, list] = {}
        # The clip a barge took as playing, by id: {"lane", "clip"} until its receipt, or its fate past its deadline
        # (`_barged_unheard`). Kept OUT of `lane_inflight`, so nothing reads it as still on the air: not
        # `playing_clip`, not one-at-a-time, not the release of a hold at his turn's end.
        self.barged_inflight: dict[str, dict] = {}
        # Clips handed back before they were sent, until their sender has put them on their hold (`_parking`).
        self.parking: list[dict] = []

        self.ambiguous: int = 0
        """How many summons this session could not route (TC2). Monotonic, never reset.

        A COUNTER rather than a flag, because the wait compares snapshots and a flag that goes up
        and down can be missed entirely between two polls — the agent would see the same `false`
        twice and conclude nothing happened. A number that only ever increases cannot hide an
        event that occurred between two reads of it."""

        self.last_ambiguous: list[str] = []
        """Which lanes the last unroutable summons was torn between, so the agent asking "did you
        mean Claude or Codex?" can name them instead of asking him to start over."""

        self.watching_lanes: set[str] = set()
        """WHICH lanes have a wait open. The single-waiter guard is per lane, not per session.

        The guard itself is right and stays: two waits on one log race for the same turns, so one
        cursor silently falls behind. But N agents watching N lanes is the NORMAL case here, and a
        session-wide flag would refuse every agent after the first — the feature would not work at
        all for its second user."""
        self.agent_holds_turns: bool = False
        """Has the agent been handed turns it has not yet answered?

        **THE ONE FACT THAT SEPARATES "CHECKING BEFORE I SPEAK" FROM "LISTENING", and it is
        DERIVED, never declared.** Both calls are the same command with the same arguments against
        the same tunnel state, so nothing else can tell them apart — and they want opposite
        things. Before speaking, the agent needs an answer in milliseconds. While listening, it
        needs to block, because an immediate empty return would make the loop it is required to
        sit in (`RULE_1`) a hot spin.

        Reported live 2026-08-17, on the first version that got this wrong: *"I don't like that
        this wait. If I say nothing, this waits for 30 seconds. That's slow."* Removing the rungs
        from the speaking path while leaving them on the silent path made the pre-reply pause
        WORSE than the drain it replaced — 30 s against 10.5 s.

        Set when turns are handed over (`/consumed`), cleared when the agent speaks (`/say`) and
        when a wait comes back with nothing — the check happened and the answer was "nothing new".
        That is exactly the drain loop: while turns keep arriving the next check stays instant,
        and the first empty one ends the batch.

        Same principle as `agent_state` itself: *"a status the agent announces is a claim, and a
        claim is wrong exactly when it matters."* Nothing here is a flag the caller passes, which
        is the point — an option is a decision an agent makes wrong under time pressure."""
        self.lane_holds_turns: dict[str, bool] = {}
        """The same question as `agent_holds_turns`, asked PER LANE (spec 018 FR1).

        🔴 **The single boolean above is set by ANY lane taking a turn and cleared by ANY lane's
        empty watch**, and those are different agents. So an agent about to answer him could have
        its pre-reply check downgraded to a listen by a completely unrelated lane going quiet —
        and then wait a full backoff rung before speaking.

        Reported 2026-08-25, timed on his phone: *"that watch resolves immediately because I am
        silent. But on the other lanes, it doesn't... and it goes the full sixty seconds before
        resolving. What that costs me is time. Time I'm waiting for an answer should have arrived
        sixty seconds earlier."*

        ⚠ **`agent_holds_turns` KEEPS ITS MEANING** — "some agent here is holding turns" — because
        it is published and read by callers that predate lanes (TC1, and the same ruling spec 012
        made for `watch_open`). This is the fan-out beside it, not a redefinition of it."""

        self.last_refusal: dict[str, tuple[int, int]] = {}
        """The identity `(since, last_turn_id)` of each lane's most recently built refusal.

        🔴 **KEYED BY LANE (spec 018 FR4).** It was one pair for the whole session, so one agent's
        refusal made a DIFFERENT agent's first refusal render as a repeat — ids instead of the turn
        text, on the one occasion the text is the thing that agent needs to recover. The saving
        below is per agent, so the memo has to be too.

        **THE MEMO THAT MAKES A REFUSED BATCH COST ONE COPY OF THE TURN INSTEAD OF N** (spec 011,
        FR1). Measured 2026-08-19: four `say --now` clips fired back to back, all four refused, and
        each refusal carried the full text of the same ~700-character turn — 6,268 characters to
        report one event. **The longer the thought the agent was trying to deliver, the more clips
        it takes, and the more it is charged for being interrupted.** That is exactly backwards.

        The pair is the whole identity, and both halves are load-bearing: `since` is where the
        agent has read to, `last_turn_id` is the head of the log. **A new turn moves the head; a
        successful read moves the cursor.** So either of the two things that could make the omitted
        text newly relevant changes the identity by itself, and the next refusal is full again —
        without this needing a hook on `/consumed` or on the append path, where it would rot.

        Kept HERE rather than in a module global because a global is shared by every session in a
        process and cannot be driven by a test, and because the refusal builder must be reproducible
        in-process: two calls with the same state and the same unread set produce first-then-repeat
        with no server and no HTTP."""
        self.refusal_repeat: dict[str, int] = {}
        """How many refusals each lane has already been answered on its current identity.

        Keyed by lane for the same reason as `last_refusal` above (spec 018 FR4): the count is a
        statement about one agent's retries, and sharing it charged the wrong agent for them.

        0 on the first (which carries the turn text in full), then 1, 2, 3 … on the repeats (which
        carry the ids alone). Published as `refusal_repeat` so the agent can see how many times it
        has now tried to speak over the same unread turn — a number that is itself a signal, since
        a rising count means the recovery `watch` is not being run."""
        # Spec 058: alerts about the workers under a lead, queued for that lead's watch, and the
        # episodes they report (so a stale one is dropped at take and none fires twice).
        self.lane_alerts: dict[str, list[dict[str, Any]]] = {}
        self.alert_tracker = alerts_mod.Tracker()
        # Spec 068: when this session's last fleet digest was built, and the flags each lead's last digest carried
        # ({lead: {(lane, flag): digests in a row}}), which decide whether the next one wakes. In memory: a restart
        # starts the clock, so the first digest comes one period after the start (058's episodes restart with it, and
        # a digest of them at once would read every lane as just begun), and makes every flag new again.
        self.digest_at = time.time()
        self.digest_running = False
        self.digest_prev: dict[str, dict] = {}
        # For the heartbeat: the wait each lane stated ({lane: {kind, what, at}}), the lanes whose watch has handed them something
        # since, the heartbeat's clock, and each child process's CPU at the last one. A graceful restart keeps the
        # waits (`_persist_held`); the rest starts again.
        self.stated_waits: dict[str, dict[str, Any]] = {}
        self.wait_handed: set[str] = set()
        self.heartbeat_at = time.time()
        self.heartbeat_running = False
        self.heartbeat_cpu: dict = {}
        # When each lane was last reminded of the clips it has waiting for him (`_clip_reminder`), and WHICH clips:
        # the episode. One reminder per episode (magnus: the same held clip re-alerted every ~10
        # min, 10m to 1h02m, each one a full-context turn for the agent); a new clip, or his coming back, is new.
        self.clip_reminded: dict[str, float] = {}
        self.clip_reminded_ids: dict[str, frozenset[str]] = {}
        self.deaf_tracker: Any = None       # deaf.Tracker, made by the first deaf check (_deaf_check)
        self.lane_briefs: dict[str, list[dict[str, Any]]] = {}
        # lane -> ids of his turns a BACKGROUND watch took that the agent has not been shown to have read. A background
        # watch prints to a file, and the lead once re-armed without reading it, so his turn 28389 was consumed with
        # nobody reading it and the next watch came back quiet. Cleared when a foreground watch hands the turn over
        # again, a say carries `--seen` at or past it, or a say is refused with its text. Turn ids only, never his
        # words: the refusal reads the text from the turn log. Kept across a graceful restart with the briefs.
        self.lane_bg_unseen: dict[str, list[int]] = {}
        """Context posted for a lane's VOICE agent by the agent thinking behind it (2026-10-06).

        JJ's split: a fast agent holds the conversation and a slow one does the thinking, feeding
        it context. Claude Code delivers a message to a busy agent only between tool calls, and a
        voice agent is always inside a blocking `watch` — so the context sat queued until he spoke.
        `listen` is `watch` that ALSO returns when context lands here; `brief` posts it. Taken
        (and cleared) on delivery, like `expired` and `played`. In memory: a restart drops it."""

    # --- the shared half (spec 059) -------------------------------------------------------------
    # A name the hub holds is READ from and WRITTEN to the hub, so `state.clients`, `state.buffer`,
    # `state.muted` … mean the same object in every session of the process. Only names the hub
    # actually has are routed; everything else is this session's own.

    def __getattr__(self, name: str) -> Any:
        hub = self.__dict__.get("hub")
        if hub is None:
            raise AttributeError(name)
        return getattr(hub, name)

    def __setattr__(self, name: str, value: Any) -> None:
        hub = self.__dict__.get("hub")
        if hub is not None and (name in hub.__dict__ or isinstance(getattr(type(hub), name, None), property)):
            setattr(hub, name, value)
        else:
            object.__setattr__(self, name, value)

    @property
    def is_active(self) -> bool:
        """Is this the session the page shows — the one that gets his turns and plays clips (FR2)?"""
        return self.hub.active == self.session

    def active_state(self) -> TunnelState:
        """The active session's state (this one when the registry does not know the active name)."""
        return self.hub.sessions.get(self.hub.active, self)

    def session_state(self, name: str) -> TunnelState:
        """The state for session `name`, created on first use and kept for the life of the process
        (FR1). A new session gets its runtime file at once, so `--session <name>` reaches it."""
        name = store.resolve_session(name)
        found = self.hub.sessions.get(name)
        if found is not None:
            return found
        made = TunnelState(name, self.hub.token, hub=self.hub)
        _write_session_runtime(made)
        return made

    def hand_to_client(self, clip: dict) -> dict:
        """Stamp a clip with its place in the send order and return it (spec 026 F6).

        Every clip that goes on the wire gets one, from both senders — `_speak` for a live lane and
        `_flush_lane_held` for a lane he has come back to."""
        self._sent_seq += 1
        clip["seq"] = self._sent_seq
        return clip

    @property
    def playing_clip(self) -> str | None:
        """THE CLIP ON THE SPEAKER RIGHT NOW, or None — derived from the send order (spec 025).

        Barge-in must not return this one: he heard it, at least in part, and stopping it is
        exactly what makes the browser fire `onended` and send its receipt, so the receipt always
        lands a few milliseconds BEHIND the barge. Measured 2026-08-26: returned at 16:09:56.121,
        receipt at 16:09:56.129, and the clip played again five minutes later. JJ: *"you read back
        a turn that you have said a while ago... So something's up with the fix you did."*

        🔴 **THIS WAS A STORED FIELD FOR ONE DAY AND IT NAMED THE WRONG CLIP.** `_speak` assigned it
        on every send, so with two replies out it pointed at the SECOND — the one still queued —
        while the browser was playing the first. A barge would then have handed back the reply he
        had just heard and dropped the one he had not: the exact inversion of the fix. Derived from
        the send order it cannot be wrong, and it needs no clearing: a `played` receipt removes the
        clip from `lane_inflight`, which advances this to the next one on its own.
        """
        oldest = None
        for clips in self.lane_inflight.values():
            for c in clips:
                if c.get("sent") is False:       # still waiting for the clip lock: not on any speaker
                    continue
                if oldest is None or c.get("seq", 0) < oldest.get("seq", 0):
                    oldest = c
        return (oldest.get("header") or {}).get("id") if oldest else None

    @property
    def agent_state(self) -> str:
        """What the agent he is TALKING TO is doing — derived, never stored (spec 026 FR1).

        🔴 **THIS WAS A CACHE WITH ONE WRITER AND NO INVALIDATION, AND IT COST HIM A REPLY.**
        `_set_agent_state` wrote it only when the lane it was told about was the live one, and
        `_set_lane` never recomputed it. So from the instant he switched lanes it described **the
        lane he had left**, and went on describing it until that new lane happened to change state
        on its own.

        The barge gate read it. He switched to Atlas while Magnus was mid-reply, said something to
        Atlas, and the gate — still holding Magnus's `speaking` — fired and killed Magnus's clip.
        *"But I didn't barge in. I just switched the lane and was listening. I didn't interrupt
        you."* (2026-08-26)

        🎯 The meaning never changed; only the mechanism was wrong. `lane_states` is the truth and
        has been since spec 016, and this is the live lane's entry in it. A derived value cannot go
        stale, which is the only durable answer to a class of bug that has now been fixed nine
        times one instance at a time.
        """
        return self.lane_states.get(self.lanes.current, "idle")

    @agent_state.setter
    def agent_state(self, value: str) -> None:
        """Assigning it means "the live lane is doing this" — the meaning it always had (TC1)."""
        self.lane_states[self.lanes.current] = value

    def pending_turns(self, last_turn_id: int | None = None) -> int:
        """How many turns he has said that nobody has read — from the LOG, never from a counter.

        This was `turns_logged - 1 - consumed_cursor`, and `turns_logged` is the field this file's
        own snapshot calls its impostor and no cursor should ever resume from: it counts what
        THIS process has written since it started, so on any server that has been restarted it is
        far below the real last id. Live on 2026-08-14, mid-conversation: `last_turn_id` 209,
        `turns_logged` 133, so the arithmetic clamped to zero and `pending_turns` read 0 no matter
        how far behind the reader actually was.

        THE FIELD IS WORSE THAN MISSING WHEN IT LIES. The obvious way to mechanise "drain until
        there is nothing left" is to loop until pending is zero, and a field that is already zero
        turns that loop into a single pass — the exact "he must have finished" mistake the drain
        discipline exists to stop. It also drives the page's own "read to here — N more below"
        divider, so the person on the phone was being told he was caught up while he was not.

        `last_turn_id` is passed in by callers that have already paid for the disk read, so
        publishing both in one snapshot costs one read rather than two.
        """
        if last_turn_id is None:
            last_turn_id = store.last_turn_id(self.session)
        return max(0, last_turn_id - self.consumed_cursor)

    def lane_cursor(self, lane: str | None) -> int:
        """WHERE HAS **THIS LANE** READ TO — the one place that answers it (spec 017 FR1).

        🔴 **`consumed_cursor` is a single number for the whole session, and every lane's `watch`
        overwrites it.** Spec 015 gave each lane its own cursor for the transcript's tick marks and
        stopped there, so everything ELSE that asks "where have you read to" still asks the session
        — and gets whichever lane read most recently.

        Measured live 2026-08-25 with three lanes on his phone: `consumed_cursor` 2604 while
        `lane_consumed` held `{magnus: 2604, atlas: 2597, kepler: 2589}`. **A kepler agent asking
        where to resume was told 2604 and would have skipped fifteen turns**, with the unread count
        reading zero the whole way, because the count was measured against the session number too.

        ⚠ **The session cursor is the FALLBACK, not the rival.** A lane that has never reported has
        no cursor of its own, and thousands of turns predate lanes entirely — for both, the session
        number is the honest answer, and in a solo session it is the same number anyway (NFR1).
        """
        if lane is None:
            return self.consumed_cursor
        return self.lane_consumed.get(lane, self.consumed_cursor)

    def frames_stale(self) -> bool:
        """Has audio stopped arriving for longer than it would have taken to end an utterance?

        **THE HALF OF THE MUTED-FLAG FIX THAT COVERS THE CASES NOBODY REPORTS.** Every event that
        stops frames also flushes the buffer, so the words are never lost — but events only cover
        what the client tells us about. This covers what it does not: frames still in flight when a
        mute lands and re-opening the buffer after the flush, an Android tab suspended in the
        background with its socket alive, a wedged page holding a live connection and sending
        nothing. Each of those leaves an utterance open forever.

        Under the old drain that was a wrong narration — the agent announcing it was waiting for
        someone whose microphone is off. Live, 2026-08-01: *"whenever I mute, you say that you're
        listening and you're waiting for me to finish, but I'm muted."* Under a speaking-gated wait
        (spec 005) the same lie HANGS THE TUNNEL, because the wait never observes him stopping.

        **The window is not a new constant, and that is deliberate.** It is END_OF_UTTERANCE_MS —
        exactly the silence that would have closed the utterance had frames kept coming. So the
        rule is not a guess about staleness, it is the segmenter's own rule applied to the case
        where the audio simply stopped: *frames stopping means speech stopped.*
        """
        if not self.clients or not self.capturing or self.muted:
            return True
        if not self.last_audio_at:
            return True
        # Plus the margin by which `_close_stale_utterances` closes an open utterance FIRST, so his words go
        # from open to pending with no snapshot in between that reads him as finished (2026-11-07).
        return (time.monotonic() - self.last_audio_at) > (config.END_OF_UTTERANCE_MS / 1000.0
                                                          + config.STALE_CLOSE_MARGIN_S)

    def frames_stopped_mid_sentence(self) -> bool:
        """His page is connected and capturing, an utterance is open, and no frame has come for
        END_OF_UTTERANCE_MS: the silence that would have closed it had frames kept coming. Nothing else
        will ever close it (2026-11-07)."""
        if not self.clients or not self.capturing or self.muted or not self.channel_open:
            return False
        if not self.last_audio_at or not getattr(self.buffer, "utterance_open", False):
            return False
        return (time.monotonic() - self.last_audio_at) >= config.END_OF_UTTERANCE_MS / 1000.0

    def speaking_now(self) -> dict[str, Any]:
        """The three facts a wait gates on, decided in ONE place.

        Published by `snapshot` and read by `_speak`'s hold loop, so the agent and the server can
        never disagree about whether he is talking. They used to compute it separately — `_speak`
        with a muted exception, `status` without one — which is how the CLI ended up carrying a
        "a MUTED microphone leaves speech_active stuck true, check muted first" caveat that every
        reader had to remember to apply.

        `speech_active` is the SERVER's segmenter and lags by a buffer plus a hop; `user_speaking`
        is the CLIENT reading its own microphone level and leads by ~120 ms. Spec 005 states the
        asymmetry that matters: the lagging one may END a wait, the leading one may only EXTEND it.
        """
        stale = self.frames_stale()
        # A CLICK IS NOT HIM SPEAKING (2026-10-28). One 20 ms window over the threshold opens an
        # utterance; until it holds SPEECH_CONFIRM_MS of voiced audio neither segmenter signal is
        # published, so a blip the buffer will discard cannot refuse or hold a reply. The amplitude
        # lead (`user_speaking`) is untouched and still extends a wait on the paths that read it.
        heard = not stale and bool(getattr(self.buffer, "speech_confirmed", True))
        return {
            "speech_active": heard and bool(self.buffer.speech_active),
            "user_speaking": False if stale else bool(self.user_speaking),
            "speech_pending": max(0, int(self.speech_pending)),
            # An utterance not yet closed, even through a pause the turn model is waiting out.
            "utterance_open": heard and bool(getattr(self.buffer, "utterance_open", False)),
        }

    def talking(self, *, amplitude: bool = True) -> bool:
        """Is he mid-sentence right now — EITHER signal, additively.

        A false positive costs a moment of delay; a false negative costs interrupting him, and the
        two are not worth the same. `speech_pending` counts too: an utterance already closed and
        still being transcribed is speech that has not reached anyone yet.

        `amplitude=False` DROPS `user_speaking` and trusts the segmenter alone (`speech_active` +
        `speech_pending`). `user_speaking` is the client reading its own microphone LEVEL, which
        rises on any room sound — a fan, a door, another voice — while `speech_active` is energy
        above an ADAPTIVE noise floor and absorbs steady noise instead of firing on it. What keeps his
        words passes this: a restart's wait, a session switch, a mute. A clip does not read this at all
        unless the voice check has no opinion; it reads `reply_held`. Left ON (the default) for the
        lane-latch and everywhere else, where the amplitude lead is the earliest warning and a moment's
        over-hold costs nothing.
        """
        s = self.speaking_now()
        speech = s["speech_active"] or s["speech_pending"] or s.get("utterance_open")
        return bool(speech or s["user_speaking"]) if amplitude else bool(speech)

    def reply_held(self) -> bool:
        """Must a clip wait for him? The `say` refusal, the clip hold and a `--reply` watch read this and
        nothing else does: `talking` keeps his words (a restart's wait, a session switch, a mute), and it
        reads only energy, so nothing the voice check answers can lose a turn. Noise may be let through
        here because the worst it costs is a clip he hears over a tool.

        JJ, soldering: *"I don't know why Command Bridge keeps refusing your speak. This is
        just noise."* An utterance that held a voice is pending until it's transcribed, however it ended; one
        that never did isn't. `verdict` None is no opinion, and that is the energy rule."""
        if int(self.speech_pending) - int(self.noise_pending) > 0:
            return True
        voice = self.voice_check.verdict(self.buffer)
        if voice is not None:
            return voice and not self.frames_stale()
        if self.noise_pending:          # `talking` counts it, and a noise close has nothing to wait for
            s = self.speaking_now()
            return bool(s["speech_active"] or s["utterance_open"])
        return self.talking(amplitude=False)

    def capture(self, samples) -> None:
        """Append to the failsafe WAV, opening it on first audio."""
        if self._wav is None:
            path = os.path.join(config.session_dir(), f"{self.session}.wav")
            os.makedirs(config.session_dir(), exist_ok=True)
            self._wav = wave.open(path, "wb")
            self._wav.setnchannels(1)
            self._wav.setsampwidth(2)
            self._wav.setframerate(config.TARGET_SR)
        clipped = np.clip(samples, -1.0, 1.0)
        self._wav.writeframes((clipped * 32767).astype("<i2").tobytes())

    def close_capture(self) -> None:
        if self._wav is not None:
            try:
                self._wav.close()
            finally:
                self._wav = None

    def fail(self, subsystem: str, message: str) -> None:
        """Record a failure against the subsystem it came from, and as the most recent overall.

        Both, deliberately. `last_error` stays for anything already reading it, and `errors[...]`
        is what survives a later failure elsewhere — which is the whole point. An optional
        subsystem failing is not a reason to lose the error you were chasing.
        """
        text = str(message)[:300]
        self.errors[subsystem] = text
        self.last_error = text

    def clear_error(self, subsystem: str) -> None:
        """Drop a subsystem's error once it succeeds, so a stale one cannot be re-diagnosed."""
        self.errors.pop(subsystem, None)

    @staticmethod
    def _turn_wall_seconds(turn: dict[str, Any]) -> float | None:
        """A turn's `wall` stamp as epoch seconds, or None if it cannot be read.

        The log's own timestamp is used rather than an arrival time the server would have to keep,
        so this survives a restart: an agent that comes back to a session mid-conversation still
        learns how long he has been waiting.
        """
        raw = turn.get("wall")
        if not isinstance(raw, str):
            return None
        try:
            return _dt.datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return None

    def lane_split_for(self, lane: str | None) -> dict[str, int]:
        """One lane's held-clip count split into `intent` vs `regular` (2026-09-22 idea #2).

        A single number ("3 waiting") can't tell him whether switching lanes is worth it: an
        intent clip is a supersedable *"on it…"* promise (spec 012) that the real reply will
        replace, so a lane whose whole backlog is intent is one he does NOT need to interrupt his
        current lane for. Splitting it lets the orb badge de-emphasise intent and make the regular
        count the thing that pulls his attention.

        `intent` is carried on each held clip's `header` (set where the clip is enqueued, and the
        same flag the supersede sweep reads).
        """
        clips = self.lane_held.get(str(lane), [])
        intent = sum(1 for c in clips if (c.get("header") or {}).get("intent"))
        return {"intent": intent, "regular": len(clips) - intent}

    def lane_waiting_split(self) -> dict[str, dict[str, int]]:
        """Every held lane's `intent`/`regular` split — sparse, absent means nothing held."""
        return {name: self.lane_split_for(name)
                for name, clips in self.lane_held.items() if clips}

    def lane_unanswered(self) -> dict[str, float]:
        """Per lane, how long he has been waiting for that lane to say something (spec 013 FR8).

        **The bound for the fold loop.** `watch` tells an agent to fold returned turns in and wait
        again; while he keeps talking that instruction never terminates, and he ends up saying
        *"respond"* to an agent that is following the rule exactly. This is the number that makes
        the exit observable: it RISES while he talks and RESETS when the lane answers.

        ⚠ **A lane that has never spoken is measured from THIS SERVER'S START**, not from the top
        of the log — a fresh agent that has been listening for two minutes without replying is
        worth reporting, and a twelve-day-old turn it was never given is not. See the comment on
        the baseline below for what that read before it was bounded.

        Absent from the result means the lane owes nothing, which is the common case and is why
        this is a sparse dict rather than one entry per registered lane.
        """
        now = time.time()
        out: dict[str, float] = {}
        try:
            turns = store.read_turns_shared(self.session)    # read only here: no copy of a day's log per status
        except OSError:
            return out
        # 🔴 **WEIGH EACH TURN ONCE, NOT ONCE PER LANE PER SNAPSHOT (2026-11-13).** This walked the whole
        # log for every lane on every snapshot: 22,303 turns x 15 lanes, ~70 ms, and the status pump takes
        # a snapshot every second (five a second while he talks) plus one per `/status`. py-spy found the
        # server's event loop here in 6 of 10 dumps while JJ watched the machine sit near 100% CPU. Each
        # lane now keeps (cursor it measured from, turns weighed, oldest debt) and weighs only what was
        # appended since; a moved cursor restarts from the cursor by bisect (ids are in log order), never
        # from the top. A rewritten log or a new default lane starts the memory over.
        memo = self._unanswered_scan
        head = turns[0] if turns else None
        if (memo.get("head") is not head or memo.get("n", 0) > len(turns)
                or memo.get("default") != self.lanes.default):
            memo.clear()
            memo.update(head=head, default=self.lanes.default, lanes={})
        memo["n"] = len(turns)
        for lane in self.lanes.names:
            # WHICH turns are outstanding is decided by ID, and only HOW LONG is decided by a
            # clock. The first version compared the turn's `wall` against a float baseline and
            # could not do it reliably: `wall` is written to the SECOND, so a turn logged in the
            # same second as the baseline lands up to a second on the wrong side of it. Measured
            # both ways within one test run — a turn at 16:56:40 against a baseline of
            # 16:56:40.45 read as older than the server, and a one-second tolerance then stopped
            # an answer from ever clearing the debt inside the same second.
            #
            # 🎯 **Ids are exact and monotonic; timestamps at this resolution are neither.** Use
            # the precise instrument for the question that needs precision, and keep the clock for
            # the one place only a clock can answer — how many seconds have passed.
            since_id = self.lane_read_through.get(lane)
            if since_id is None:
                since_id = self.baseline_turn_id
            # 🔴 **A LANE THAT HAS NEVER SPOKEN IS MEASURED FROM THIS SERVER'S START, not from
            # zero.** Measured on the first restart after this shipped: with no baseline the scan
            # reached the oldest turn in a 2,442-turn log and reported `unanswered_s: 1035657` —
            # twelve days. It was the age of the LOG, not of his wait, and it would have read as
            # an alarm on every restart forever.
            #
            # 🎯 **An agent cannot owe a reply to a turn it was never given.** The log outlives the
            # process; a lane's debt cannot. The docstring above said "measured from its oldest
            # unanswered turn" and was right about a lane joining a live session and wrong about a
            # process meeting a history — the same sentence, two situations, one of them absurd.
            oldest: float | None = None
            prev = memo["lanes"].get(lane)
            if prev is not None and prev[0] == since_id:
                start, oldest = prev[1], prev[2]
            else:
                start = bisect.bisect_right(turns, since_id, key=lambda t: int(t.get("id", -1)))
            for i in range(start, len(turns)):
                turn = turns[i]
                if not turn.get("addressed"):
                    continue
                if int(turn.get("id", -1)) <= since_id:
                    continue
                if not store.turn_is_for(turn, lane, self.lanes.default):
                    continue
                at = self._turn_wall_seconds(turn)
                if at is None:
                    continue
                oldest = at if oldest is None else min(oldest, at)
            memo["lanes"][lane] = (since_id, len(turns), oldest)
            if oldest is not None:
                out[lane] = round(max(0.0, now - oldest), 1)
        return out

    def snapshot(self, caller: str = "other") -> dict[str, Any]:
        # ONE disk read, two fields. `last_turn_id` and `pending_turns` are the same question
        # asked twice, and reading the log twice per status call is how a hot path acquires a
        # cost nobody chose.
        _note_snapshot(caller)
        last_id = store.last_turn_id(self.session)
        from . import companion
        return {
            "session": self.session,
            # Which code this serve runs, and what its companion watch last saw (vela).
            "code": SERVE_CODE,
            "server_id": SERVER_ID,     # the same one `/health` gives, with no token (SERVER_ID)
            "companion_watch": companion.status_view(),
            # SPEC 059: which session the page shows, whether it is this one, and the last switch —
            # Read-only facts: a switch wakes no `watch` (FR6, revised 2026-10-21).
            "session_active": self.is_active,
            "active_session": self.hub.active,
            "session_switch": dict(self.hub.switch),
            "purpose": self.hub.purposes.get(self.session),
            "uptime_s": round(time.time() - self.started_at, 1),
            "canvas_view": canvas_view_now(self, time.time()),   # what `say` and `watch` carry
            # THE LIVE WAKE NAME. `command-bridge wake` reads this to show what the running gate
            # actually accepts, as distinct from what is persisted — the two differ for the whole
            # life of a server started before the name was changed. `wake_phrases` was here from
            # the start and the NAME was not, so that comparison reported `live: {"name": null}`
            # beside a correct list of phrases containing it: the server visibly knew the name and
            # would not say it.
            "wake": config.wake_name(),
            "clients": len(self.clients),
            "frames_received": self.frames_received,
            "audio_seconds": round(self.samples_received / float(config.TARGET_SR), 2),
            # THE CURSOR TO WATCH FROM. Read from the LOG, not from this process.
            #
            # `turns_logged` below counts turns THIS SERVER has written since it started, and a
            # re-arming caller once took it for the cursor: 26 against a real last id of 367, which
            # would have replayed three hundred old turns as if they had just been spoken. The two are only
            # equal on a server that has never restarted, which is the case every author tests in
            # and no long-running session is ever in.
            #
            # Named for what it is and published beside its impostor, because the trap was never
            # that the number was hard to find — it was that a plausible wrong one was closer to
            # hand.
            "last_turn_id": last_id,
            "turns_logged": self.turns_logged,
            "consumed_cursor": self.consumed_cursor,
            # COMPUTED FROM THE LOG, like `last_turn_id` and for the same reason. It used to be
            # `turns_logged - 1 - consumed_cursor`, which read 0 on every restarted server no
            # matter how far behind the reader was — a field whose obvious use ("drain until it
            # is zero") was a one-pass no-op. See `pending_turns`.
            "pending_turns": self.pending_turns(last_id),
            "agent_state": self.agent_state,
            # WHO is being talked to (spec 012 FR1). Published even when there is only one lane:
            # a field that appears once a feature is in use is a field nothing can rely on, and
            # `watch` has to be able to tell "no lanes here" from "an old server that never had
            # them" — the same absent-versus-false distinction `watch_open` was bitten by.
            "lane": self.lanes.current,
            "lanes": list(self.lanes.names),
            "default_lane": self.lanes.default,
            # THE THREE SPEECH FACTS COME FROM ONE PLACE. `speech_active` used to be published
            # straight off the buffer, which is true and misleading the moment frames stop: a
            # muted or backgrounded page leaves an utterance open forever and the flag sticks
            # true. See `frames_stale`. `user_speaking` had the same hole from the other side —
            # nothing server-side ever reset it, so a socket that died mid-word left it true.
            **self.speaking_now(),
            "reply_held": self.reply_held(),
            # The open utterance has held no voice, so a listening watch doesn't wait on it (2026-11-08).
            "noise_only": self.voice_check.never_voiced(self.buffer),
            "last_played": self.last_played,
            "voice_engine": tts.engine_state(),
            "last_error": self.last_error,
            # Read THIS when diagnosing: `last_error` is whichever subsystem failed most
            # recently, which is not the same question as "what is wrong with the thing I am
            # debugging".
            "errors": dict(self.errors),
            "muted": self.muted,
            "capturing": self.capturing,
            "mic_held_by": _mic_held_by(self),
            "frames_refused_closed": self.frames_refused_closed or None,
            "channel_open": self.channel_open,
            # Spec 053: "lent" while speech-to-text and the voice run on the CPU so another process
            # can have the GPU; the lease restores them at `gpu_lent_until` if nobody does sooner.
            "gpu": "lent" if self.gpu_lent_until is not None else "held",
            "gpu_lent_until": self.gpu_lent_until,
            # Spec 044: each connected app driven by the primitive protocol — its version, the ops it
            # supports and what it last reported (mic, call, route, in front or not).
            "native_clients": [c.as_status() for c in self.native_clients.values()],
            # herdr processes started since the server did, by subcommand (each is a process Defender scans)
            "herdr_calls": _herdr_calls(),
            # git processes started since the server did, by subcommand, and in the last minute (gitruns)
            "git_calls": _git_calls(),
            # the board's gatherer fetches since start: whole (read and parsed), unchanged (a 304) and failed (fleet)
            "gatherer_fetches": _gatherer_fetches(),
            # CPU by the executor function that spent it, and the uncharged rest, since start (loopcost)
            "loop_cost": _loop_cost(),
            # Status snapshots built in the last minute and since start, by who asked (_note_snapshot)
            "snapshot_calls": _snapshot_calls(),
            # Where he can be heard from, one per connected socket (heard_via; JJ).
            "heard_via": _clients_via(self),
            "native_route_pick": self.native_pick,
            # His screen-capture consent for this server run (vision.py): never on by default.
            # live grants only, each with its seconds left (a lapsed one is revoked on the next touch; never shown)
            "vision": {"granted": sorted(k for k, v in self.vision_grants.items() if _vision_left(v, time.time()) > 0),
                       "grants": {k: {**v, "left_s": round(_vision_left(v, time.time()))}
                                  for k, v in self.vision_grants.items() if _vision_left(v, time.time()) > 0},
                       # the phone camera's own grant (vision slice 2), and whether a page with a camera is connected
                       "camera": {"granted": sorted(k for k, v in self.camera_grants.items()
                                                    if _vision_left(v, time.time()) > 0),
                                  "grants": {k: {**v, "left_s": round(_vision_left(v, time.time()))}
                                             for k, v in self.camera_grants.items()
                                             if _vision_left(v, time.time()) > 0},
                                  "pages": len(self.camera_clients)},
                       # the watches running now (keep an eye): each wakes its lane on a change, never speaks
                       "watches": [{"lane": w["lane"], "source": w["source"], "every": w["every"],
                                    "interval": w["interval"], "wakes": len(w["wakes"]),
                                    "last_change": w["last_change"]} for w in self.vision_watches.values()]},
            # Spec 049: the addresses handed to the app (home Wi-Fi, ngrok, Tailscale), in its order.
            "paths": [dict(p) for p in self.paths],
            # Specs 037/038: who speaks for the fleet. `liaison` is the first (back-compat); `liaisons`
            # the whole map, liaison → its explicit workers ({} when every lane speaks for itself).
            "liaison": next(iter(self.liaisons), None),
            "liaisons": {k: list(v) for k, v in self.liaisons.items()},
            # Team lead → its workers: a worker leading workers, not a liaison (2026-10-27).
            "teams": {k: list(v) for k, v in self.teams.items()},
            # Spec 042: lanes where someone else's voice is addressed too (tagged speaker: guest).
            "guest_lanes": sorted(self.guest_lanes),
            "watch_open": self.watch_open,
            "watching_lanes": sorted(self.watching_lanes),
            "lane_watch_ids": dict(self.lane_watch_ids),
            # Context posted for a lane's voice agent and not yet collected (`brief` / `listen`).
            # (An item handed to the lane's live watch and not yet acked is with that watch, so not counted: it
            # would wake the very watch holding it. Handed to a watch that is gone, it counts again.)
            "lane_briefs_pending": {name: n for name, b in self.lane_briefs.items()
                                    if (n := len(_still_waiting(b, self, name)))},
            # Spec 058: alerts about a lead's workers waiting for its watch.
            "lane_alerts_pending": {name: n for name, a in self.lane_alerts.items()
                                    if (n := len(_still_waiting(a, self, name)))},
            # …and how many of those wake the lead's watch on their own (blocked / stalled, 2026-11-11).
            "lane_alerts_urgent": {name: n for name, n in (
                (lane, sum(1 for a in _still_waiting(q, self, lane) if alerts_mod.wakes(a)))
                for lane, q in self.lane_alerts.items()) if n},
            "lane_say_failed": {name: n for name, n in (
                (lane, sum(1 for e in _still_waiting(notices, self, lane) if e.get("why") == "synthesis_failed"))
                for lane, notices in self.lane_expired.items()) if n},
            "lane_waiting": {name: len(clips) for name, clips in self.lane_held.items() if clips},
            # The same backlog split intent vs regular (2026-09-22 idea #2), alongside the total so
            # every existing count-consumer is untouched; the orb badge reads this to de-emphasise
            # intent and make the regular count the thing that pulls his attention.
            "lane_waiting_split": self.lane_waiting_split(),
            # The ids behind `lane_waiting`, oldest first — what `say --replaces` / `retract` take.
            # which code each open UI page runs (POST /page/seen): `current` false = it has not reloaded yet
            "pages": _pages_seen(self),
            # canvas streams that took a camera move and never answered it: open, but nobody is behind them
            "canvas_silent": _canvas_silent(self.session),
            "lane_held_ids": {name: [str((c.get("header") or {}).get("id")) for c in clips]
                              for name, clips in self.lane_held.items() if clips},
            # The clips said while no page was connected, by lane, oldest first: they raise no hand, so without this
            # an agent could not tell its clip survived a restart (procyon, 2026-11-14 19:15).
            "undelivered_ids": _undelivered_ids(self.undelivered, self.lanes.default),
            # The server's last live check of an asserted public front ({url, ok, at}), None before one: what
            # `status.phone` reads, so the CLI never waits on the front itself (mizar, 2026-11-14).
            "front_check": dict(FRONT_CHECK) if FRONT_CHECK else None,
            "lane_states": dict(self.lane_states),
            "lane_unanswered": self.lane_unanswered(),
            "lane_read_through": dict(self.lane_read_through),
            "lane_consumed": dict(self.lane_consumed),
            "client_mic": dict(self.client_mic),
            "voice_profile": self.voice_profile,
            "ambiguous": self.ambiguous,
            "last_ambiguous": list(self.last_ambiguous),
            "agent_holds_turns": self.agent_holds_turns,
            # THE SAME QUESTION PER LANE (spec 018 FR1). `agent_holds_turns` above still answers
            # "is any agent here holding turns", unchanged for every caller that predates lanes;
            # this is the fan-out a lane reads to decide whether ITS next wait is a pre-reply
            # check. Published rather than inferred — the CLI cannot see the other lanes.
            "lane_holds_turns": dict(self.lane_holds_turns),
            # spec 024: the idle anchor per lane, and which anchor's silence was already reported.
            "lane_last_played": {k: dict(v) for k, v in self.lane_last_played.items()},
            "lane_idle_fired": dict(self.lane_idle_fired),
            "barges": self.barges,
            "last_barge_score": self.last_barge_score,
            "turn_detection": (self.turn.describe() if self.turn else {"enabled": False}),
            "voice_check": (self.voice_model.describe() if self.voice_model else {"enabled": False}),
            "last_end_reason": self.buffer.last_end_reason,
            # `user_speaking` is published above, from `speaking_now`, alongside the two facts it
            # is only meaningful next to. It used to sit here on its own reporting the client's
            # last message verbatim — which is why a dead socket could leave it true forever.
            "seconds_since_audio": (
                None if self.mics.audio_at is None
                else round(time.monotonic() - self.mics.audio_at, 1)
            ),
            "undelivered": len(self.undelivered),
            "wake_enabled": self.wake.enabled,
            "voice_enrolled_samples": self.voice_samples,
            "voiceprint_available": self.embedder.available,
            # Engines on a fallback this start (degraded.py), each also said once to his liaison as `engine_degraded`.
            "engines_degraded": degraded.view(),
            # A speech-recognizer stall in progress (`_transcribe_turn`'s watchdog): the turn, since when, the engine that
            # hung, and that he is on the CPU recovery meanwhile; None once the GPU one is back (`asr_recovered`). A
            # hung call that never returns leaves this up until a restart, which is how a lead sees it (vela).
            "asr_stall": dict(self.asr_stall) if self.asr_stall else None,
            # WHO ELSE IS ON HIS GPU, and how much is left (gpustat.py): the last nvidia-smi
            # reading with its age, never waited on here (one refresh a minute at most, on its own thread); `low` under
            # config.gpu_headroom_mib(). Another team's upscale left 316 MiB and one decode hung nine minutes.
            # (`gpu_memory`, not `gpu`: that key is spec 053's lend state, held or lent)
            "gpu_memory": gpustat.report(gpustat.cached(config.GPU_STATUS_MAX_AGE_S), {os.getpid()},
                                         config.gpu_headroom_mib()),
            "wake_phrases": list(self.wake.phrases),
            "tts_backend": tts.available(),
            "speech_speed": round(self.speech_speed, 2),
            "sentence_pause": self.sentence_pause,
            "asr_model": self.recognizer.model_name,
            # COMMAND_BRIDGE_FINAL_ASR: what writes his turns, and with cohere-2b its worker (ready, pid, load, last
            # decode, fallbacks to parakeet by reason) and the preview he picked
            "asr_final": ({"engine": "parakeet"} if not config.cohere_final() else
                          {**(self.hub.final_2b.status() if self.hub.final_2b is not None else
                              {"engine": final_asr.ENGINE_LABELS[config.final_asr()], "ready": False,
                               "off": "not started"}),
                           "preview": config.preview_asr()}),
            # `log` and `capture_wav` (the session jsonl + failsafe wav paths) were dropped here
            # 2026-09-15: informational-only — the agent never opens them, and `command-bridge
            # doctor` carries the paths when they are actually needed. (Server-side; landed on the
            # restart that followed.)
        }


def _peer_ip(request: web.Request) -> str:
    return (request.remote or "").strip() or "0.0.0.0"


def _request_token(request: web.Request) -> str | None:
    """Accept the token from a query param (the phone opens a URL) or a Bearer header
    (scripts). Both are equivalent; neither is more trusted than the other."""
    tok = request.query.get("token")
    if tok:
        return tok
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    cookies = getattr(request, "cookies", None) or {}
    # The colony tab's frame: its page is another app's and fetches relative URLs with no token, on the
    # tunnel too. Read only under /tni/, the only path the cookie is ever sent to.
    if str(getattr(request, "path", "")).startswith(TNI_PREFIX):
        return cookies.get(TNI_TOKEN_COOKIE) or None
    return None


TNI_PREFIX = "/tni/"
_TNI_VALIDATORS_UP = ("If-None-Match", "If-Modified-Since")
_TNI_VALIDATORS_DOWN = ("ETag", "Last-Modified")
TNI_TOKEN_COOKIE = "cb_tni"


def _on_lan(request: web.Request) -> bool:
    """Did this request arrive on the home-Wi-Fi listener (spec 034)? Decided by the LOCAL address
    the socket was accepted on, which a client cannot forge, not by anything in the request."""
    lan = request.app.get("lan") if hasattr(request, "app") else None
    if not lan:
        return False
    transport = getattr(request, "transport", None)
    sock = transport.get_extra_info("sockname") if transport is not None else None
    return bool(sock) and str(sock[0]) == lan["ip"]


def _check(request: web.Request, state: TunnelState) -> tuple[bool, str]:
    # On the LAN listener the allowlist is the Wi-Fi subnet and nothing else (spec 034 FR2); the
    # loopback listener keeps the configured allowlist exactly as before.
    gate = (security.Gate(state.token, cidrs=(request.app["lan"]["subnet"],)) if _on_lan(request)
            else security.Gate(state.token))
    token = _request_token(request)
    # A PAIRED DEVICE KEY STANDS IN FOR THE TOKEN (spec 031 FR4). The phone app cannot do the
    # tunnel's browser sign-in, so it carries its own credential; the peer allowlist still applies.
    # The app's WebView carries the same key as a COOKIE (spec 032 FR3): a WebView cannot add a header
    # to its page's sub-requests or its WebSocket, but it does send a cookie with every one of them.
    device = (request.headers.get(pairing.DEVICE_HEADER)
              or (getattr(request, "cookies", None) or {}).get(pairing.DEVICE_COOKIE))
    # The devices were paired against the session the server started with — the room's, not a
    # conversation's — so a request for any session checks them there (spec 059).
    home = getattr(getattr(state, "hub", None), "home", None) or state.session
    if device and pairing.device_ok(home, device):
        token = state.token
    return gate.check(
        _peer_ip(request),
        token,
        request.headers.get("X-Forwarded-For"),
    )


# --- sessions side by side (spec 059) ---------------------------------------------------------------
# One process holds a TunnelState per session; exactly one is active (the page shows it, it gets his
# turns, its clips play). A request names its session with `?session=`; absent means the DEFAULT
# session, never the active one — so an agent that passes no flag acts exactly as before (FR5).


def _active(state: Any) -> Any:
    """The active session's state. A stand-in state with no registry is its own."""
    fn = getattr(state, "active_state", None)
    return fn() if callable(fn) else state


def _session_of(request: web.Request) -> TunnelState:
    """THE ONE PLACE A ROUTE RESOLVES ITS SESSION: the `session` query parameter, else the default.

    An unknown name is created on first use (FR1) — but only for a caller that passes the auth gate,
    since creating one writes a runtime file holding the token. An unauthenticated caller gets the
    default session, whose handler then refuses it as before."""
    base = request.app["state"]
    hub = getattr(base, "hub", None)
    if hub is None:
        return base
    name = request.query.get("session")
    if not name:
        return hub.sessions.get(hub.default, base)
    name = store.canonical_session(name)               # `dev` is `main` (spec 059 FR8)
    found = hub.sessions.get(name)
    if found is not None:
        return found
    if not store.SESSION_NAME_RE.match(name):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": f"invalid session name {name!r}", "code": "invalid_input",
                             "remedy": "a session name is lowercase letters, digits and dashes"}),
            content_type="application/json")
    ok, _reason = _check(request, base)
    if not ok:
        return hub.sessions.get(hub.default, base)
    return base.session_state(name)


def _runtime_record(host: str, port: int, token: str | None, lan: dict[str, Any] | None,
                    serve_flags: list[str] | None) -> dict[str, Any]:
    """What `_write_session_runtime` writes for every hosted session. `serve_flags` rides along, or each rewrite
    would record none and the next bare serve keep nothing. PURE."""
    return {"host": host, "port": port, "token": token, "lan": lan, "serve_flags": list(serve_flags or [])}


def _write_session_runtime(state: TunnelState) -> None:
    """`sessions/<name>.server.json` for a session this server hosts (spec 059 TC2), pointing at THIS
    server, so `--session <name>` reaches it with no per-command change. Inert until serving.

    ⚠ NOT CONTRACT: a file already pointing at a DIFFERENT live server is left alone and the skip is
    recorded — a second server started on another port must not have its sessions taken from it."""
    rt = state.hub.runtime
    if not rt:
        return
    from . import cli as _cli
    existing = _cli.read_runtime(state.session)
    if (existing and existing.get("port") != rt["port"] and existing.get("pid") != os.getpid()
            and _cli._server_alive(existing)):
        state.fail("transport", f"left {state.session}{_cli.RUNTIME_SUFFIX} alone: it points at "
                                f"another live server on port {existing.get('port')}")
        return
    try:
        _cli.write_runtime(state.session, rt["host"], rt["port"], rt["token"], rt.get("lan"), rt.get("serve_flags"))
    except OSError as exc:
        state.fail("transport", f"writing the runtime file for {state.session!r} failed: {exc}")


def _session_list(hub: AudioHub) -> list[dict[str, Any]]:
    """Every hosted session — the default first — with its purpose, lanes, turn count and whether it
    is the active one (FR3)."""
    out = []
    for name in sorted(hub.sessions, key=lambda n: (n != hub.default, n)):
        st = hub.sessions[name]
        try:
            turns = len(store.read_turns(name))
        except OSError:
            turns = 0
        out.append({"name": name, "purpose": hub.purposes.get(name), "lanes": list(st.lanes.names),
                    "turns": turns, "active": name == hub.active})
    return out


def _session_reply(hub: AudioHub) -> dict[str, Any]:
    """The `GET /session` shape (spec 059 contract). `home` is the session `serve` was started for, which may not be
    the default (`serve --session e2e` keeps `main` as the default): `stop --session <s>` shuts the server down only
    for its home or its default, so it reads both."""
    return {"default": hub.default, "home": hub.home, "active": hub.active, "sessions": _session_list(hub)}


def _canvas_follow_session(state: TunnelState) -> None:
    """THE CANVAS SEAM (spec 059). Every session keeps its own canvas (FR7) and the page re-points to
    the entered one itself, so nothing moves here; this only makes sure the entered session's canvas
    agrees with its voice live lane and liaison map (it may never have been touched before)."""
    from .canvas import server as _canvas
    _canvas.set_live(state.lanes.current, session=state.session)
    _canvas.set_liaisons(state.liaisons, session=state.session)


async def switch_session(state: TunnelState, name: str) -> TunnelState:
    """Make `name` the active session (created if new) and tell everyone (FR2, FR6).

    No turn is consumed and no cursor moves: the page is told over `/ws`, every watch learns it from
    `session_switch` on its session's `/status`, and the entered session's held clips for the lane
    he is on play now — exactly what a lane switch does for a lane's hold."""
    hub = state.hub
    new = state.session_state(name)
    left = hub.active
    if left == name:
        return new
    hub.active = name
    hub.switch = {"seq": int(hub.switch.get("seq") or 0) + 1, "left": left, "active": name,
                  "purpose": hub.purposes.get(name)}
    timing.stamp(name, "session_switch", left=left, active=name)
    # WHAT THE SESSION HE LEFT STILL HAD ON THE PAGE STOPS NOW (059-B review): a main clip must not
    # finish playing into a public demo. The server keeps every one — the clip on the speaker too,
    # since he did not finish hearing it — back on its lane's hold, so it replays when he returns.
    old = hub.sessions.get(left or "")
    if old is not None and any(old.lane_inflight.values()):
        ids = [str((c.get("header") or {}).get("id")) for cs in old.lane_inflight.values() for c in cs]
        await _return_inflight(old, keep_playing=False)
        for cid in ids:
            hub.clip_owner.pop(cid, None)
        hub.speaking_lane = None
        await _broadcast_json(new, {"type": "stop_playback", "reason": "session_switch"})
    for st in list(hub.sessions.values()):
        notify_status(st)
    await _broadcast_json(new, {"type": "session", "active": name, "left": left,
                                "sessions": _session_list(hub)})
    # THE NEW SESSION'S AGENTS, not the old one's. The page builds its agent cards from the lane
    # list, and only a `ready` or a `lane` message replaces it, so after a switch it kept the
    # session it left. JJ, in tinkerers (only magnus there): "I see you, Rigel, Sirius,
    # Dexter, Polaris, Orion. On the tinkerers' session." A demo session must not show private agents.
    # Its hierarchy FIRST, so the cards never paint ungrouped: JJ, switching back to main, "briefly at
    # the beginning I saw all the agents at the same level as you … but then they switched to under you."
    await _broadcast_json(new, {"type": "liaison",
                                "liaisons": {k: list(v) for k, v in new.liaisons.items()},
                                "teams": {k: list(v) for k, v in new.teams.items()}})
    await _broadcast_json(new, {"type": "lane", "lane": new.lanes.current, "lanes": list(new.lanes.names),
                                "why": "session_switch", "default_lane": new.lanes.default,
                                "lane_colors": _lane_colors(new), "lane_roles": config.lane_roles(),
                                "waiting": {n: len(c) for n, c in new.lane_held.items() if c},
                                "waiting_split": new.lane_waiting_split()})
    try:
        _canvas_follow_session(new)
    except Exception as exc:                          # the canvas must never block a switch
        new.fail("canvas", f"canvas follow on session switch failed: {exc}")
    try:
        await _flush_lane_held(new, new.lanes.current)
    except Exception as exc:
        new.fail("transport", f"flush lane hold on session switch failed: {exc}")
    return new


async def handle_session_get(request: web.Request) -> web.Response:
    """`GET /session` — every session, its purpose, lanes and turns, and which is active (FR3)."""
    state: TunnelState = request.app["state"]
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    return web.json_response(_session_reply(state.hub))


async def handle_session_post(request: web.Request) -> web.Response:
    """`POST /session {name, purpose?}` — create if new, set the purpose if given, make it active.
    Refused while he is speaking, switching nothing (contract; the same wait a graceful stop has)."""
    state: TunnelState = request.app["state"]
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    name, purpose = body.get("name"), body.get("purpose")
    if isinstance(name, str) and name:
        name = store.canonical_session(name)           # `dev` is `main` (spec 059 FR8)
    hub = state.hub
    if not isinstance(name, str) or not (name in hub.sessions or store.SESSION_NAME_RE.match(name)):
        return web.json_response({"error": f"invalid session name {name!r}", "code": "invalid_input",
                                  "remedy": "command-bridge session <name>  (lowercase letters, "
                                            "digits and dashes)"}, status=400)
    if purpose is not None and not isinstance(purpose, str):
        return web.json_response({"error": "purpose must be text", "code": "invalid_input",
                                  "remedy": f'command-bridge session {name} --purpose "<one line>"'},
                                 status=400)
    # `end: true`: ARCHIVE a finished session, never delete it. JJ: "there should
    # only be one session, because the tinkerers one should be done." Its files move under
    # `sessions/archive/`, its purpose goes (so the next serve does not host it again), and open pages
    # are told, so the picker hides itself when one session is left. Never the one the page shows nor
    # the default, where requests with no session land.
    if body.get("end"):
        if name in (hub.active, hub.default):
            other = hub.default if name != hub.default else None
            return web.json_response(
                {"error": f"refusing to end {name!r}: it is the "
                          + ("session the page shows" if name == hub.active else "default session")
                          + ". Nothing was ended.",
                 "code": "session_in_use",
                 "remedy": (f"command-bridge session {other}  (switch the page away first), then "
                            f"command-bridge session {name} --end") if other else
                           "the default session cannot be ended"}, status=409)
        st = hub.sessions.get(name)
        on_disk = any(e.startswith(name + ".") for e in os.listdir(config.session_dir()))
        if st is None and not on_disk:
            return web.json_response({"error": f"no session named {name!r}", "code": "no_such_session",
                                      "remedy": "command-bridge session  (lists them)"}, status=404)
        if st is not None:
            try:
                st.close_capture()                     # Windows will not move a file held open
            except Exception:
                pass
        try:
            dest, moved = store.archive_session(name)
        except OSError as exc:
            return web.json_response({"error": f"archiving {name!r} failed part-way: {exc}",
                                      "code": "archive_failed",
                                      "remedy": f"check sessions/archive/ and sessions/{name}.*, then "
                                                f"command-bridge session {name} --end again"},
                                     status=500)
        store.drop_session_purpose(name)
        hub.purposes.pop(name, None)
        hub.sessions.pop(name, None)
        timing.stamp(hub.default, "session_ended", name=name, archived_to=dest, moved=len(moved))
        await _broadcast_json(hub.sessions[hub.active], {"type": "session", "active": hub.active,
                                                         "left": None, "sessions": _session_list(hub)})
        return web.json_response({**_session_reply(hub),
                                  "ended": {"name": name, "archived_to": dest, "moved": moved}})
    # `switch: false` (059-B review): create it and set its purpose — runtime file included, so
    # `--session <name>` reaches it — WITHOUT moving the page. Nothing is switched, so his speaking
    # does not refuse it.
    if body.get("switch") is False:
        if purpose is not None:
            text = " ".join(purpose.split())
            store.write_session_purpose(name, text)
            hub.purposes[name] = text
        state.session_state(name)
        return web.json_response(_session_reply(hub))
    if state.talking(amplitude=False):
        return web.json_response({"error": "refusing to switch sessions: he is speaking. Nothing "
                                           "was switched.",
                                  "code": "user_speaking", "waiting_for_him": True,
                                  "remedy": f"command-bridge session {name}  (again, once he has "
                                            f"stopped speaking)"}, status=409)
    # 🔴 HIS OPEN SENTENCE IS LOGGED WHERE HE SAID IT, BEFORE THE SWITCH (2026-11-07; magnus, 17:29: "his open
    # sentence must follow him"). Past the refusal, an open utterance means his frames stopped
    # (`frames_stale`). The segmenter is the hub's, one for every session, and a turn is logged in the
    # session active when it CLOSES, so left open it was carried into the session he switched to and
    # joined by the first thing he said there. Closed here, as the mute and the shutdown close it, and
    # logged in the session he said it in, not carried: the verifier of 2026-11-06 counted "his words
    # moved to the session he hadn't spoken in" as the failure, and a session is the boundary a public
    # demo relies on (`switch_session` stops the old session's clips for that reason). The lane rule
    # (your words follow you, `_emit`) is inside one session and still applies there.
    here = _active(state)
    closed = (_close_open_utterances([here]) if name != hub.active and here.frames_stale() else [])
    flushed = _flushed(closed)
    for entry in flushed:
        timing.stamp(entry["session"], "switch_flushed", to=name, audio_s=entry["audio_s"])
    if closed:
        asyncio.ensure_future(_log_closed(closed))
    if purpose is not None:
        text = " ".join(purpose.split())
        store.write_session_purpose(name, text)
        hub.purposes[name] = text
    await switch_session(state, name)
    return web.json_response({**_session_reply(hub), **({"flushed": flushed} if flushed else {})})


async def _set_agent_state(state: TunnelState, value: str, lane: str) -> None:
    """Publish what the agent is doing: idle | thinking | waiting | speaking.

    The point is that silence is ambiguous. Without this the user cannot tell "it did not hear
    me" from "it heard me and is working" from "it is holding back so as not to interrupt" —
    and all three look like a broken tool.

    With several agents in the room the same question is asked N times, so the state is ALSO
    recorded per lane (FR8). `agent_state` keeps meaning what it always meant — what the agent he
    is TALKING TO is doing — because that is what the orb shows and the orb must not start
    flickering with a background agent's work. `lane_states` is the fan-out.

    🔴 **`lane` IS REQUIRED, AND THAT IS THE WHOLE OF SPEC 016 FR4.** It used to default to the
    live lane, which made every stage a pair of independent lookups — one when the stage opened,
    one when it closed — with real work in between. The live lane moves during that work: he says
    "hey magnus" while atlas is live, `transcribing` is attributed to atlas because the words have
    not been recognised yet, the gate then moves the conversation, and the `idle` that would end
    the stage resolves to magnus. **Atlas is left reading `transcribing` until the page reloads.**
    Reported 2026-08-25: *"if I am talking to you, I do see that the Atlas lane says
    transcribing."*

    So the owner is now an input rather than a lookup: whoever opens a stage names the lane and
    passes the same name to the close. A caller that genuinely means "the live lane" says
    `state.lanes.current` at the top of its flow and holds it — which is the fix, spelled at the
    only place that knows how long the flow is.
    """
    who = lane
    # ONE WRITE, and `agent_state` reads through to it (spec 026 FR1). This used to be followed by
    # a second, conditional assignment into a session-wide cache — which is the assignment that
    # never happened again when he switched lanes, leaving the cache describing the lane he left.
    state.lane_states[who] = value
    await _broadcast_json(state, {"type": "agent_state", "state": value, "lane": who,
                                  "live": who == state.lanes.current,
                                  # WHO IS ACTUALLY SITTING IN A WAIT, sent with every state change
                                  # so the page can tell "listening" from "working" (015 FR2).
                                  # The server only learns a REPORTED state, and an agent
                                  # heads-down in a long task reports nothing — which is why every
                                  # busy background lane read "idle". This is the fact that
                                  # separates them, and the server already had it.
                                  "watching_lanes": sorted(state.watching_lanes),
                                  "lane_consumed": dict(state.lane_consumed)})


async def _set_lane(state: TunnelState, lane: str, why: str = "wake") -> None:
    """Make `lane` the one being talked to, and tell everybody (spec 012 FR1).

    Idempotent, so the two callers that reach it — the wake gate and an explicit switch — do not
    have to agree about who moved the registry first.

    **`why` is carried because the two reasons are not interchangeable to a reader.** A switch he
    spoke and a switch he tapped look identical in the state and mean different things when a
    transcript is read back later, or when he asks why the conversation moved.
    """
    # (The wait-mode tap-refusal toggle that briefly lived here was removed with specs 023/027 —
    # routing now follows the current lane, so there is no mid-transcription window to guard, and the
    # toggle's friction — a tap to hear an agent's held clip was refused too — is gone with it.)
    # 🔴 A DELIBERATE SWITCH OUTRANKS A LATCH MADE BEFORE IT (spec 027).
    #
    # `utterance_lane` is latched on the silence→speech edge and cleared in exactly one place —
    # when a turn is routed. So a speech edge that never produces a turn (a cough, a false start,
    # a blip under the turn model's threshold) leaves it set, and the `is None` guard that holds it
    # across an utterance then stops it ever being re-latched. It survives every switch after that
    # and delivers his next real sentence to the lane he was standing on when the noise happened.
    #
    # Measured 2026-08-27: he tapped to atlas at 12:24:46 and began speaking SIXTEEN SECONDS later,
    # and the turn was still delivered to magnus. He had to re-say it with the name on the front.
    # JJ: *"I had switched lanes before I started speaking, yet my previous turn was attributed to
    # you."* · *"That is critical, is currently blocking me interacting with the other agents."*
    #
    # ⚠ **ONLY WHEN NO UTTERANCE IS IN FLIGHT, AND `talking()` IS THE ONLY HONEST TEST OF THAT.**
    #
    # 🔴 The first draft of this asked `buffer.speech_active`, and that would have REINTRODUCED
    # spec 023. The window that spec exists for is not while he is talking — measured above, ASR
    # takes 3.3 s AFTER the buffer closes, and `speech_active` reads false for every millisecond
    # of it. Switching lanes inside that window is not a corner case, it is the exact gesture he
    # asked for: *"I would like to finish speaking and be able to switch to a different lane while
    # that thing that I just said just finishes transcribing."*
    #
    # `talking()` already composes the three signals — speech active, his client's own report, and
    # `speech_pending` for an utterance closed and still in transcription — and exists precisely
    # because "both speech signals read false while he has in fact just spoken."
    # 🔬 EVIDENCE: did this switch CLEAR the latch (he was between utterances — the next one re-latches
    # to `lane`) or KEEP it (he is mid-transcription, so the in-flight turn stays with the lane it was
    # spoken to)? A kept latch that then blocks the NEXT utterance's re-latch is the reported bug.
    if not state.talking():
        state.utterance_lane = None
        timing.stamp(state.session, "latch_cleared_on_switch", to=lane)
    else:
        timing.stamp(state.session, "latch_kept_talking", held=state.utterance_lane, to=lane)
    state.lanes.current = lane
    store.write_live_lane(state.session, lane)   # remembered across restarts (2026-09-30)
    # Spec 004 — the voice lane IS the canvas lane. This is the ONE place the live lane moves (the
    # wake gate, the tap, and an explicit switch all reach it), so driving the canvas here, in
    # process, is what lets it follow with no `/status` poll. `set_live` is a quick lock + fan-out
    # and no-ops when the lane is unchanged, so it is safe on this hot path and harmless before the
    # canvas is initialised (a bare set on an inert store).
    # Spec 059 FR7: each session has its own canvas, so this session's lane moves THIS session's
    # canvas — whether or not it is the one the page shows.
    from .canvas import server as _canvas
    _canvas.set_live(lane, session=state.session)
    timing.stamp(state.session, "lane", lane=lane, why=why)
    await _broadcast_json(
        state,
        {"type": "lane", "lane": lane, "lanes": list(state.lanes.names), "why": why,
         # The page needs it to render a turn that carries NO lane key (013 FR3): absent means the
         # default lane, and thousands of turns predate lanes. Sent on every lane message rather
         # than only at handshake, so a page that connected late is never the one that gets it wrong.
         "default_lane": state.lanes.default,
         # EVERY lane's colour by NAME (2026-10-01; spec 029 FR5: unrostered lanes too, assigned once).
         "lane_colors": _lane_colors(state),
         "lane_roles": config.lane_roles(),     # each agent's role, shown on its card (2026-10-05)
         "waiting": {name: len(clips) for name, clips in state.lane_held.items() if clips},
         "waiting_split": state.lane_waiting_split()},
    )
    # HIS ATTENTION IS BACK HERE, so what this lane said while he was away stops being an
    # interruption and becomes an answer. Best-effort: a failure to play a held clip must never
    # be able to prevent the switch itself, or a broken clip would trap the conversation.
    try:
        await _flush_lane_held(state, lane)
    except Exception as exc:
        state.fail("transport", f"flush lane hold failed: {exc}")


def _native_routes(state: TunnelState) -> dict[str, Any]:
    """The output caret's picture (spec 044 FR5), from the first driven app that reported outputs."""
    client = next((c for c in state.native_clients.values() if c.devices), None)
    return native_mod.routes_payload(client, state.native_pick)


async def _broadcast_routes(state: TunnelState) -> None:
    await _broadcast_json(state, _native_routes(state))


def _listening(state: TunnelState) -> list:
    """The sockets that may be sent AUDIO: every client but one still awaiting its `hello` (`_connect_flush`).

    🔴 mizar's N4 (vela 2026-11-18 10:11): a socket joins `clients` at connect, so a live clip said between connect
    and hello went to the app before the `hello_ack` whose channel it adopts (dropped while its channel read closed)
    and played AHEAD of the older replies its flush was about to send. Until its hello it gets the page's events but
    no audio, and a clip with no other listener waits in `undelivered`, to go out in order with the flush.

    Accepted by design (mizar, vela 10:17): with a ready laptop page AND a phone in its connect-to-hello window (a few
    ms), a live clip plays only on the laptop, and the laptop's receipt counts it heard."""
    waiting = getattr(state, "awaiting_hello", None) or {}   # absent on the tests' minimal states
    return [ws for ws in list(state.clients) if ws not in waiting]


async def _broadcast_json(state: TunnelState, payload: dict[str, Any], to: list | None = None) -> None:
    """Every client, or only `to` (a clip's sockets, `_listening`)."""
    # Anything the pages are told is something a waiting `watch` may care about (spec 057).
    notify_status(state)
    # THE PAGE SHOWS ONE SESSION (spec 059). An event from a session it is not showing — a lane
    # registered, an agent thinking, a hand raised — would paint that session's state over this one;
    # the page re-reads a session's whole picture when it switches to it. A clip's header always
    # passes: its bytes follow on the same sockets and the pair must never be split.
    if not getattr(state, "is_active", True) and payload.get("type") != "audio_header":
        return
    dead = []
    # Spec 047: a hold changed, so a driven app's unread counts are rebuilt from the whole hold.
    held = colours = None
    if payload.get("type") == "lane_waiting" and state.native_clients:
        held, colours = state.lane_held, _lane_colors(state)
    for ws in (list(state.clients) if to is None else to):
        try:
            # SPEC 044: a driven app gets its directives for this event first (a notification for
            # a turn, the call released on a channel close). The policy is native_mod's; this is
            # the one place every broadcast passes, so no event can be missed by a new sender.
            client = state.native_clients.get(ws)
            if client is not None:
                for d in native_mod.on_broadcast(payload, client, channel_open=state.channel_open,
                                                 picked=state.native_pick, held=held,
                                                 colours=colours):
                    await ws.send_json(d)
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.clients.discard(ws)


# --- objective fleet activity (spec 021) -------------------------------------
# The page's live state rides THIS socket, so the objective per-lane activity (files read/edited/
# written, git status, last commit — derived from git + the harness session logs, never self-reported)
# rides it too: on the `ready` frame for an immediate render, and on a paced `lane_activity` broadcast
# to keep the fleet home view live. Derivation is git + file IO, so it always runs in a thread.

FLEET_REFRESH_S = 2.0
"""How often the server recomputes and broadcasts objective per-lane activity. Paced, not instant:
the derivation tails the session logs and shells git, and the fleet view reads as live at this
cadence. `fleet.cached_board`'s 1s TTL collapses a burst of readers (the ready frame + this loop)."""

FLEET_UNSEEN_REFRESH_S = 30.0
"""The same push while no page is on screen (a hidden tab, his phone locked or the app behind another): nobody sees
the board, and each build runs git per repository and reads panes (measured: one build after another while a
phone app sat connected with its screen off). A page coming back on screen gets it at once
(`board_wake`), so slowing it costs him nothing he could see."""


def _pages_unreported(state: Any) -> int:
    """How many connected pages have never sent a view report: page sockets (not the app's native socket) beyond the
    views that ever reported and have not said goodbye. A report gone stale still counts as reported: a hidden page
    stops beating, and reading it as one that never reports would put the push back to 2 s for a locked phone."""
    clients = getattr(state, "clients", None) or ()
    native = getattr(state, "native_clients", None) or {}
    pages = sum(1 for ws in clients if ws not in native)
    reported = sum(1 for v in (getattr(state, "page_views", None) or {}).values() if not v.get("gone"))
    return max(0, pages - reported)


def board_period(views: dict[str, dict[str, Any]], now: float, unreported: int = 0) -> float:
    """PURE. How long the board push waits now: FLEET_REFRESH_S while any page counts as on screen (visible, not gone,
    reported within PAGE_VIEW_STALE_S, the test `canvas_view` uses), FLEET_UNSEEN_REFRESH_S while none does. With no
    report at all, or `unreported` pages connected that have never sent one (a page too old to, beside a newer one:
    his phone app and laptop page can run different versions), FLEET_REFRESH_S, as before: a page that cannot say
    whether it is on screen is taken to be."""
    if not views or unreported > 0:
        return FLEET_REFRESH_S
    seen = any(v.get("visible") and not v.get("gone") and now - v.get("at", 0) <= config.PAGE_VIEW_STALE_S
               for v in views.values())
    return FLEET_REFRESH_S if seen else FLEET_UNSEEN_REFRESH_S


def _canvas_frame_lanes(session: str | None = None) -> set:
    """Which lanes currently hold at least one canvas frame — the 'has something to point at' gate for
    the on-demand canvas (spec 021 FR6). Read from `session`'s canvas (spec 059 FR7); best-effort
    (never fail the activity payload over it).

    ANY FRAME NOT HIDDEN, WITH NO DOCUMENT PARSED. `_rendered` also leaves out the images a document draws inside itself,
    which means regex-parsing every document's text, and this ran on every fleet build: 51 ms a call, a fifth of the
    board's cost with his page polling every 2.5 s. An image is left out that way only when a document that is NOT
    hidden, on the same lane, embeds it; that document is itself a frame of the lane. So a lane holds a rendered frame
    exactly when it holds any frame not hidden (tests/test_frame_lanes_fast.py holds the two equal)."""
    try:
        from .canvas import server as canvas_server
        return {ln for ln, frames in canvas_server.state(session).lanes.items()
                if any(not f.get("hidden") for f in frames.values())}
    except Exception:
        return set()


def _lane_logs() -> tuple[list, dict]:
    """The fleet registry and each Claude Code lane's freshest entry in it, read ONCE for a board build: the context
    bars and the documents each read them, and a build used to load the registry and stat every lane's logs twice."""
    from . import context_fill, fleet
    try:
        registry = fleet._load_registry()
        return registry, context_fill._freshest(registry)
    except Exception:
        return [], {}


def _lane_context(logs: tuple[list, dict] | None = None) -> dict:
    """`{lane: {used, limit?, pct?, level?}}`, how full each Claude Code lane's context window is
    (`context_fill`). Best-effort: a failure means no bar on the cards, never a broken push.

    Only the panes herdr lists live have their footer read: the pane list the server keeps fresh, trusted up to
    PANES_STALE_S as the rest of the server trusts it. Older, or never read, every registered pane is read as before.
    `logs`: `_lane_logs()` when the caller already has it."""
    from . import context_fill, fleet
    try:
        registry, fresh = _lane_logs() if logs is None else logs
        ids, age = fleet.cached_live_pane_ids()
        live = ids if age is not None and age <= config.PANES_STALE_S else None
        return context_fill.for_lanes(registry, lambda pane: fleet.herdr_pane_tail(pane, lines=8), live, fresh=fresh)
    except Exception:
        return {}


def _live_lane_labels() -> frozenset[str] | None:
    """The labels of the agent panes herdr lists live now, for the fleet digest's RUNNING (spec 068 FR2): the pane
    list the server keeps fresh, trusted up to PANES_STALE_S as the rest of the server trusts it. None when it is
    older or was never read, so the digest says it can't tell rather than count every lane ever named. Lowercased, as the
    server reads every herdr label against its lane names, so a pane labelled with a capital still counts its lane."""
    from . import fleet
    panes, age = fleet.cached_agent_panes()
    return frozenset(str(p).lower() for p in panes) if age is not None and age <= config.PANES_STALE_S else None


def _lane_attention(session: str | None, names: list) -> dict:
    """`{lane: {last_at, idle_s, level}}`, how long since his last word with each lane he can address
    (`attention`). Best-effort: a failure means no cue on the cards, never a broken push."""
    from . import attention
    try:
        return attention.for_session(session or config.DEFAULT_SESSION, names, time.time())
    except Exception:
        return {}


def _lane_docs(logs: tuple[list, dict] | None = None) -> dict:
    """`{lane: [doc, ...]}`, the documents read into each Claude Code lane's window since its last
    compaction (`context_fill.docs_for_lanes`), capped for the push. Best-effort, like `_lane_context`."""
    from . import context_fill
    try:
        registry, fresh = _lane_logs() if logs is None else logs
        per = context_fill.docs_for_lanes(registry, fresh=fresh)
    except Exception:
        return {}
    return {lane: docs[:context_fill.DOCS_PER_LANE_MAX] for lane, docs in per.items()}


def _fleet_activity(session: str | None = None, period_s: float = 0.0) -> dict:
    """Objective per-lane activity shaped for the page: {server_epoch, lanes:{name: activity},
    retain_since}. Each lane also carries `has_frame` — whether it has a pointable canvas frame — so a
    card can mark an openable canvas (FR6). `retain_since` (spec 051) is the epoch before which the
    page drops a repo file dot: his last FLEET_RETAIN_TURNS addressed turns or FLEET_RETAIN_MIN_S,
    whichever reaches further back. SYNCHRONOUS (git + file IO) — always call it through an executor.
    `period_s`: how often this caller asks (the alert tick passes its own; fleet._gatherer_doc)."""
    from . import fleet, loopcost
    # EACH PIECE OF THE BUILD IS CHARGED BY NAME (`board.*` parts): with no page open the alert tick builds this board
    # itself every tick, and only context_fill had a name of its own, so most of its cost could not be placed.
    # wait=False: the push never waits on the gatherer (a slow one froze it); it draws the last good
    # document, or fleet.py's parser, while a bounded fetch runs in a thread of its own.
    with loopcost.part("board.source"):
        # (the period only when the caller reads on one: the push calls exactly as before)
        board = fleet.cached_board(wait=False, period_s=period_s) if period_s else fleet.cached_board(wait=False)
    with loopcost.part("board.frames"):
        framed = _canvas_frame_lanes(session)
    lanes = {}
    for row in board.get("lanes", []):
        name = row.get("lane")
        if not name:
            continue
        act = row.get("activity") or {}
        # THE FRESHEST ROW WINS, not the last one (JJ: "other agents are also editing
        # files, but I don't see them drawn … I only see your edits"). The registry keeps one file per
        # PANE, and a lane relaunched into a new pane leaves its old pane files behind — 26 rows for 6
        # lanes. Plain last-write-wins let a dead duplicate (an old session, zero files in the window)
        # overwrite the live row: kepler's 29 edited files came through as none.
        prev = lanes.get(name)
        if prev is not None and (prev.get("last_activity_epoch") or 0) >= (act.get("last_activity_epoch") or 0):
            continue
        lanes[name] = {**act, "has_frame": name in framed}
    # HOW FULL EACH AGENT'S CONTEXT WINDOW IS (JJ: "I need to see in each agent's context
    # window"), for its card. Read from its own session log and status bar, whichever board source is on.
    with loopcost.part("board.context_fill"):           # its footer reads were most of the server's herdr processes
        logs = _lane_logs()
        context = _lane_context(logs)
    for name, ctx in context.items():
        if name in lanes:
            lanes[name]["context"] = ctx
    # ...and which documents are in it since its last compaction (view 2; the card hover lists them).
    with loopcost.part("board.docs"):
        docs_by_lane = _lane_docs(logs)
    for name, docs in docs_by_lane.items():
        if name in lanes and docs:
            lanes[name].setdefault("context", {})["docs"] = docs
    # HOW LONG SINCE HIS LAST WORD WITH EACH AGENT (JJ: "an indicator ... that shows when I
    # haven't given attention to an agent in quite a while"), for the card's starvation cue.
    with loopcost.part("board.attention"):
        attention = _lane_attention(session, list(lanes))
    for name, att in attention.items():
        if name in lanes:
            lanes[name]["attention"] = att
    # Repos he asked to hide (spec 045) never reach the page: read from disk on every call, so a
    # `fleet hide` lands on the next broadcast (FLEET_REFRESH_S) with no restart and no refresh.
    with loopcost.part("board.hidden"):
        lanes = fleet.filter_hidden(lanes, fleet.load_hidden())
    now = board.get("server_epoch") or time.time()
    try:
        with loopcost.part("board.retain_since"):
            since: float | None = fleet.retain_since(session, now)
    except Exception:
        since = None   # best-effort: the page falls back to its 24h rule, never loses the payload
    # Which reader's totals these are (TNI spec 005 stage 2): `gatherer`, or `fleet` (set so, or the gatherer down,
    # with `fallback` saying why).
    with loopcost.part("board.pins"):
        pins = fleet.load_pins()
    out = {"server_epoch": board.get("server_epoch"), "lanes": lanes, "retain_since": since,
           "source": board.get("source"),
           # Boxes he dragged (backlog 09-22 a): read from disk on every call like `hidden`, so a pin
           # made on one device lands on the others at the next broadcast.
           "pins": pins}
    for key in ("fallback", "error"):
        if board.get(key):
            out["fallback" if key == "fallback" else "board_error"] = board[key]
    return out


def _with_fleet_state(state: TunnelState, payload: dict) -> dict:
    """`payload` plus `fleet_state`, each lane's state from the agent-state file
    (`agent_state.snapshot`, TNI spec 002 FR11). `/fleet/state` returns the same answer and the page's
    cards read it, so the two views cannot disagree. Unavailable: `fleet_state` is None and
    `agent_state_error` says why; the page shows that rather than a state of its own."""
    from . import agent_state
    snap = agent_state.snapshot(list(state.lanes.names))
    if "error" in snap:
        return {**payload, "fleet_state": None, "agent_state_error": snap["error"]}
    return {**payload, "fleet_state": snap["lanes"], "agent_state_t": snap.get("t")}


_ACTIVITY_PUSHES: set = set()
"""The per-socket first activity pushes in flight, held so a task is not collected before it runs."""


async def _push_lane_activity(state: TunnelState, ws: Any) -> None:
    """Compute the fleet activity now and send it to this one page as a `lane_activity` message, after its `ready`.

    🔴 THE READY NEVER WAITS FOR THIS (vela, the measurement): `_ready_frame` used to await
    `_fleet_activity` before sending anything, and on a cold server that took 24.3 s, so a fresh page had no lanes, no
    card and a 0 px fleet graph for that long (layout.py's solo cases, red). The page already handles a
    `lane_activity` message at any time (index.html), so the ready goes first and this follows."""
    try:
        payload = await asyncio.get_running_loop().run_in_executor(None, _fleet_activity, state.session)
        msg = state.lane_activity.stamp({"type": "lane_activity", **_with_fleet_state(state, payload)})
        state.last_lane_activity = msg
        if not ws.closed:
            await ws.send_json(msg)
            state.lane_activity.sent_full(ws, msg)
    except Exception as exc:  # noqa: BLE001 -- best-effort: the paced broadcast brings it within FLEET_REFRESH_S
        state.fail("transport", f"first activity push failed: {exc}")


def _start_activity_push(state: TunnelState, ws: Any) -> None:
    task = asyncio.create_task(_push_lane_activity(state, ws))
    _ACTIVITY_PUSHES.add(task)
    task.add_done_callback(_ACTIVITY_PUSHES.discard)


async def _broadcast_fleet_activity(app: web.Application) -> None:
    """Push the objective activity map to every client on a fixed cadence, so the fleet home view
    updates without the page polling. A failure logs and the loop continues rather than taking the
    server down; it stays quiet while nobody is connected."""
    loop = asyncio.get_running_loop()
    while True:
        state = _active(app["state"])                 # spec 059: the page shows the active session
        # EVERY FLEET_REFRESH_S WHILE A PAGE IS ON SCREEN, FLEET_UNSEEN_REFRESH_S WHILE NONE IS (board_period); a page
        # coming back on screen wakes it at once (`board_wake`, set by its view report).
        wake = getattr(state, "board_wake", None)
        period = board_period(getattr(state, "page_views", None) or {}, time.time(), _pages_unreported(state))
        if wake is None:
            await asyncio.sleep(period)
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout=period)
            except asyncio.TimeoutError:
                pass
            wake.clear()
        state = _active(app["state"])
        if not state.clients:
            continue
        try:
            # ON ITS OWN PERIOD, as the alert tick reads on its 15 s: git's answer and the gatherer's document may be
            # up to one push older, so a root whose files keep moving runs `git status` every 7 s, not every 5 s.
            # (the period as of now: a page that just came on screen gets git's answer at the on-screen age)
            now_period = board_period(getattr(state, "page_views", None) or {}, time.time(), _pages_unreported(state))
            payload = await loop.run_in_executor(None, functools.partial(_fleet_activity, state.session,
                                                                         period_s=now_period))
            msg = state.lane_activity.stamp({"type": "lane_activity", **_with_fleet_state(state, payload)})
            state.last_lane_activity = msg
            await _send_lane_activity(state, msg)
            if payload.get("source") == "gatherer":
                # The main board's command ends and their real durations come from the gatherer's stream too
                # (JJ): the one follower runs while the board reads the gatherer.
                _gatherer_messages(app, None)
                # TNI spec 005 AC8: fleet.py's parser read beside the gatherer, compared per lane and logged, once
                # per FLEET_COMPARE_EVERY_S. Not awaited: a fresh read of every log must not hold up the push.
                from . import board_compare
                loop.run_in_executor(None, board_compare.maybe_run)
        except Exception as exc:
            state.fail("fleet", f"activity broadcast failed: {exc}")


async def _send_lane_activity(state: TunnelState, msg: dict) -> None:
    """The broadcast of a stamped full `lane_activity`: each socket that asked for deltas and holds a kept board gets
    only the lanes that changed (lane_delta); the rest get `msg` whole. One encode per distinct message, as before."""
    groups: dict[int, tuple[dict, list]] = {}
    for ws in list(state.clients):
        out = state.lane_activity.for_socket(ws, msg)
        groups.setdefault(id(out), (out, []))[1].append(ws)
    for out, sockets in groups.values():
        await _broadcast_json(state, out, to=sockets)


async def _start_fleet_broadcaster(app: web.Application) -> None:
    app["fleet_task"] = asyncio.create_task(_broadcast_fleet_activity(app))


async def _stop_fleet_broadcaster(app: web.Application) -> None:
    task = app.get("fleet_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _serve_page(name: str) -> web.Response:
    """One page document, stamped with its own signature (spec 023) so a pushed `reload` can tell
    the open page whether ITS file changed.

    The page itself is not secret — the token is. Serving it unauthenticated keeps the phone flow
    to a single URL, and it can do nothing without a valid token on the socket."""
    from .canvas import aio as canvas_aio
    stamped = canvas_aio.stamp_page(name)
    if stamped is None:
        return web.Response(status=500, text=f"command_bridge/web/{name} missing")
    # Never cache the client. The page is edited constantly during development and a stale copy
    # is the worst kind of bug to chase: the server has the fix, the user reloads, and nothing
    # changes — so you conclude the fix did not work and go break something else.
    return web.Response(
        text=stamped[0],
        content_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


async def handle_index(request: web.Request) -> web.Response:
    """`/` is the AUDIO SHELL (spec 023): the microphone, playback and the voice socket, with the
    whole visible UI loaded inside it as a frame — so a UI change reloads the frame and never the
    audio."""
    return _serve_page("shell.html")


async def handle_ui(request: web.Request) -> web.Response:
    """`/ui` is everything he sees (spec 023), loaded by the shell as a same-origin frame. Opened on
    its own it renders but holds no audio and no socket — which is what the mock and the
    single-page harnesses want."""
    return _serve_page("index.html")


async def handle_meeting(request: web.Request) -> web.Response:
    """The meeting page (spec 006) — the adaptive combined view: participant orbs, the shared canvas,
    and the transcript on ONE page, arranged by (agent count) × (canvas shared?) × (wants to see?).
    From elsewhere it asks for a key (`_key_gate`). Never cached, so
    an edit during development is never chased through a stale copy."""
    from . import meeting
    state: TunnelState = _session_of(request)
    return web.Response(
        text=meeting.render(state),
        content_type="text/html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


def _public_base(request: web.Request, offered: Any) -> str:
    """The https origin the page was opened on: the one the page offers if it is https, else what the
    tunnel forwarded (ngrok sets X-Forwarded-Proto/Host), else this request's own origin."""
    if isinstance(offered, str) and offered.startswith("https://"):
        return offered.rstrip("/")
    proto = request.headers.get("X-Forwarded-Proto") or request.scheme
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{proto}://{host}"


async def handle_guest(request: web.Request) -> web.Response:
    """`POST /guest {lane, on}` — guest mode on or off for one lane (spec 042). Token-gated."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lane = (body or {}).get("lane")
    if not isinstance(lane, str) or not state.lanes.knows(lane):
        return web.json_response({"error": f"no lane named {lane!r}", "code": "unknown_lane",
                                  "remedy": "command-bridge guest on --lane <lane>",
                                  "lanes": list(state.lanes.names)}, status=400)
    if (body or {}).get("on"):
        state.guest_lanes.add(lane)
    else:
        state.guest_lanes.discard(lane)
    guest.save(state.session, state.guest_lanes)
    timing.stamp(state.session, "guest", lanes=sorted(state.guest_lanes))
    return web.json_response({"guest_lanes": sorted(state.guest_lanes)})


async def _publish_liaisons(state: TunnelState) -> None:
    """Persist the liaison map and tell the canvas and every page. One path for `liaison on|off` and
    for a `lane remove` that changed the map, so the page never keeps a column for a gone lead."""
    if not state.liaisons:
        state.teams = {}                                 # a team only exists under a liaison
    liaison_mod.save(state.session, state.liaisons, state.teams)
    from .canvas import server as _canvas  # spec 059 FR7: this session's own canvas
    _canvas.set_liaisons(state.liaisons, session=state.session)
    await _broadcast_json(state, {"type": "liaison", "liaisons": state.liaisons, "teams": state.teams})
    timing.stamp(state.session, "liaison", liaisons=list(state.liaisons), teams=list(state.teams))


async def handle_liaison(request: web.Request) -> web.Response:
    """`POST /liaison {on, liaisons: {lead: [workers]}, teams?: {team lead: [workers]}}` (or `{on,
    lane}` for one) — turn liaison mode on with that map, or off (specs 037/038). Token-gated."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    before = set(state.liaisons)
    if body.get("on"):
        raw = body.get("liaisons")
        if raw is None and isinstance(body.get("lane"), str):
            raw = {body["lane"]: []}
        if not isinstance(raw, dict) or not raw:
            return web.json_response({"error": "liaison on needs at least one liaison lane",
                                      "code": "bad_request",
                                      "remedy": "command-bridge liaison on magnus phoenix=atlas,vega"},
                                     status=400)
        raw_teams = body.get("teams") or {}
        try:
            if not isinstance(raw_teams, dict):
                raise TypeError("teams must be {team lead: [workers]}")
            new, new_teams = liaison_mod.parse_all(
                [k + ("=" + ",".join(v) if v else "") for k, v in raw.items()]
                + [k + ":" + ",".join(v or []) for k, v in raw_teams.items()])
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc), "code": "bad_request",
                                      "remedy": "command-bridge liaison on magnus phoenix:mira,nova"},
                                     status=400)
        unknown = [n for lead, ws in [*new.items(), *new_teams.items()] for n in [lead, *ws]
                   if not state.lanes.knows(n)]
        if unknown:
            return web.json_response({"error": f"no lane named {unknown[0]!r}", "code": "unknown_lane",
                                      "remedy": "command-bridge lane list",
                                      "lanes": list(state.lanes.names)}, status=400)
        state.liaisons = new
        state.teams = new_teams
    else:
        state.liaisons = {}
        state.teams = {}
        # No lead is left to take a worker alert (spec 058), and a queued blocked one still counted as
        # urgent and could wake an ex-lead's watch for an alert dropped as stale at take (mizar's gap
        # on 3d3ebaa, 2026-11-13). The episodes go with the mode, as the alert loop forgets them.
        if state.lane_alerts:
            # ...but his frame edits stay: they are for the lane that owns the frame, lead or not.
            state.lane_alerts = {ln: kept for ln, q in state.lane_alerts.items()
                                 if (kept := [a for a in q if a.get("kind") in alerts_mod.OWN_LANE_KINDS])}
            notify_status(state)
    await _publish_liaisons(state)
    # A LEAD DEMOTED WITH CLIPS HELD (JJ: "Have them dropped, but first understand what Kepler
    # was trying to say ... a normal part of normal operation when demoting an agent"): its words come
    # back here, so the lead reads them before dropping them. As a worker it never speaks to him again.
    demoted = {lane: _held_list(state, lane) for lane in sorted(before - set(state.liaisons))}
    demoted = {lane: held for lane, held in demoted.items() if held}
    extra = ({"demoted_held": demoted,
              "demoted_remedy": "read them, relay what matters, then drop them: "
                                + " ; ".join(f"command-bridge retract --lane {lane_} all" for lane_ in demoted)}
             if demoted else {})
    return web.json_response({
        **extra,
        "liaison": next(iter(state.liaisons), None),
        "liaisons": state.liaisons,
        "teams": state.teams,
        "groups": liaison_mod.groups(state.liaisons, list(state.lanes.names), state.teams),
        "camera": ("only a liaison's explicit point --look moves it; edits never do" if state.liaisons
                   else "the live lane's explicit point --look moves it; edits never do")})


_NOTICE_WAKE: dict[str, asyncio.Event] = {}
"""Per session, set when a notice is added or resolved, so a waiting `/notify/wait` returns at once."""

NOTICE_WAIT_MAX_S = 50
"""How long one long poll may wait. Under typical proxy and carrier idle timeouts (60 s), so the phone's
request ends cleanly with an empty answer instead of being cut."""


def _notices_changed(state: TunnelState) -> None:
    ev = _NOTICE_WAKE.pop(state.session, None)
    if ev is not None:
        ev.set()


async def handle_notify_wait(request: web.Request) -> web.Response:
    """`GET /notify/wait?since=<seq>&wait=<s>` — the phone's light connection while the orb is off
    (spec 036). Returns every notice added or resolved after `since`, oldest change first, as soon as
    there is one, or an empty list after `wait` seconds. Token or device key, like everything."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        since = max(0, int(request.query.get("since", "0")))
        wait = max(0.0, min(float(request.query.get("wait", "0")), NOTICE_WAIT_MAX_S))
    except ValueError:
        return web.json_response({"error": "since and wait must be numbers", "code": "bad_query",
                                  "remedy": "GET /notify/wait?since=0&wait=50"}, status=400)
    # The event is taken BEFORE reading, so a notice landing between the read and the wait still
    # wakes this request instead of waiting out the full poll.
    ev = _NOTICE_WAKE.setdefault(state.session, asyncio.Event())
    items, latest = notices.since(state.session, since)
    if not items and wait > 0:
        try:
            await asyncio.wait_for(ev.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
        items, latest = notices.since(state.session, since)
    colours = _lane_colors(state)
    # `paths` (spec 049): the orb-off connection learns a new tunnel address without voice running.
    return web.json_response({"items": [{**i, "color": colours.get(i.get("lane", ""))} for i in items],
                              "seq": latest, "paths": [dict(p) for p in state.paths]})


async def handle_paths(request: web.Request) -> web.Response:
    """`GET /paths` — every address the app can reach this server on, in the order it tries them
    (spec 049). Key or token, like `/status`."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    return web.json_response({"paths": [dict(p) for p in state.paths]},
                             headers={"Cache-Control": "no-store"})


async def handle_page_sigs(request: web.Request) -> web.Response:
    """`GET /page/sigs` — the signatures of the two page documents on disk now (spec 048), so a page
    that comes back from the background can tell whether it is the current one without waiting for a
    `reload` event it may have missed. The same stamp the pages are served with; nothing secret, so
    open like the pages (the LAN gate still applies on the home Wi-Fi)."""
    from .canvas import aio as canvas_aio
    return web.json_response({"shell_sig": canvas_aio.page_signature(canvas_aio.SHELL_PAGE),
                              "ui_sig": canvas_aio.page_signature(canvas_aio.UI_PAGE)},
                             headers={"Cache-Control": "no-store"})


async def handle_page_seen(request: web.Request) -> web.Response:
    """`POST /page/seen {ui_sig}`: an open UI page says which signature it is running (2026-10-29). magnus,
    15:46: "how I can verify it myself next time. Don't claim it until you've seen his page's own
    version." Nothing reported it before: `reload`'s `version` is the canvas page's, and a fresh headless
    page always runs what is on disk. Open like `/page/sigs`: a signature is not a secret."""
    state: TunnelState = _session_of(request)
    try:
        body = await request.json()
    except Exception:
        body = None
    sig = (body or {}).get("ui_sig") if isinstance(body, dict) else None
    if not isinstance(sig, str) or not (8 <= len(sig) <= 64):
        return web.json_response({"error": "ui_sig must be the page's signature", "code": "bad_request"}, status=400)
    # A PAGE LEFT OPEN OVER A KEY CHANGE still reports, though its voice socket and all else it asks is refused. One that
    # sends no key at all (an older page, or the app's, which carries its device key) says nothing about that.
    refused = bool(_request_token(request)) and _check(request, state)[1] == security.BAD_KEY
    key = f"{request.remote}|{(request.headers.get('User-Agent') or '')[:120]}" + ("|refused" if refused else "")
    seen = state.hub.page_seen
    seen[key] = {"from": request.remote, "ui_sig": sig, "at": time.time(),
                 "agent": (request.headers.get("User-Agent") or "")[:80], **({"refused": True} if refused else {})}
    if len(seen) > 12:                                       # the newest dozen pages, nothing grows
        for k, _ in sorted(seen.items(), key=lambda kv: kv[1]["at"])[:len(seen) - 12]:
            del seen[k]
    return web.json_response({"ok": True})


def _chosen_page(views: dict[str, dict[str, Any]], now: float) -> tuple[list, tuple | None]:
    """The pages that count (visible, reported within PAGE_VIEW_STALE_S, no goodbye) and the one `canvas_view` speaks
    for: his hand last on it, or with no touch to go on the page opened last. Never the last to report: heartbeats
    would swap them."""
    live = [(pid, v) for pid, v in views.items()
            if v.get("visible") and not v.get("gone") and now - v.get("at", 0) <= config.PAGE_VIEW_STALE_S]
    if not live:
        return live, None
    return live, max(live, key=lambda pv: (pv[1].get("touched", 0), pv[1].get("since", 0)))


def page_view_now(views: dict[str, dict[str, Any]], now: float,
                  landing: Any = None) -> dict[str, Any] | None:
    """`canvas_view`: what the page he is on shows, or None when no page can say.

    A page counts while it has reported in the last PAGE_VIEW_STALE_S, is visible and has not said goodbye. A
    hidden tab or a locked phone shows him nothing, so it is not an answer. Of those, the one his HAND was on
    last is the one he is on: a tap, a key, the mouse moving, the wheel turning (the page's `touch: "hand"`, or
    `true` from an older page). That is the page's own evidence of him. A tab coming to the front or focus coming
    back is not: a phone screen waking by itself took the view from the laptop. His voice is no evidence, because
    every page with a mic hears it, and a page loading is none either: a phone opening does not mean he has left
    the laptop."""
    live, chosen = _chosen_page(views, now)
    if chosen is None:
        return None
    pid, best = chosen
    def shown(v: dict[str, Any]) -> dict[str, Any]:
        return {"open": bool(v.get("open")), "lane": v.get("lane"), "frame": v.get("frame")}

    out: dict[str, Any] = shown(best)
    # SEVERAL PAGES: say how many, why this one, and what any other shows that differs, so a lead reading "this frame"
    # knows when his screens disagree instead of trusting one of them unseen: three pages at once is common.
    if len(live) > 1:
        out["pages"] = len(live)
        out["chosen"] = "touched last" if best.get("touched", 0) else "opened last"
        out["others"] = [shown(v) for p, v in live if p != pid and shown(v) != shown(best)]
    # `landing(lane, page) -> frame | None`: an agent's camera move that page has not answered
    # (`canvas.not_landed`). Its last report is then older than what was asked of it, so the frame it names is
    # the one he had, not the one he has (JJ, the app minimized: "the frame didn't move").
    lost = landing(best.get("lane"), pid) if landing else None
    if lost:
        out["not_landed"] = lost
    # A frame's sound that could not go to the speaker he picked (the canvas page's routeMedia): only when wrong.
    if best.get("sound"):
        out["sound"] = best["sound"]
        if best.get("sound_error"):
            out["sound_error"] = best["sound_error"]
    return out


def canvas_view_now(state: Any, now: float) -> dict[str, Any] | None:
    """`canvas_view` for a session: what his page says it shows, and any camera move it has not answered."""
    from .canvas import server as _canvas
    _stamp_view_choice(state, state.page_views, now)   # a page gone stale moved the choice with no report to say so
    try:
        cst = _canvas.state(state.session)
    except Exception:  # noqa: BLE001 — what he sees must not turn on this courtesy
        return page_view_now(state.page_views, now)
    return page_view_now(state.page_views, now, lambda lane, pid: _canvas.not_landed(cst, lane, pid, now))


PAGE_SOUND_TROUBLE = ("speaker_gone", "not_allowed", "refused")
"""What a page may say about its canvas media's speaker (canvas page routeMedia), carried as `canvas_view.sound`."""
PAGE_SINK_ERRORS = ("AbortError", "InvalidStateError", "NotFoundError", "NotAllowedError", "SecurityError",
                    "NotSupportedError", "TypeError", "CrossOrigin", "Error")
"""The browser's name for why it refused (canvas page SINK_ERRORS, anything else sent as "Error"), carried as
`canvas_view.sound_error`: what `refused` alone could not say. Only these words, so a page parks no text here."""
PAGE_HOLDS_KEYS = ("canvases_page", "canvases_colony", "raf_page", "raf_colony", "tni_canvases", "tni_labels")
"""What a page says it holds on its beat (index.html pageHolds): counts only. None is "not known there"."""
FLEET_MOVING = ("settling", "edge", "command", "brief", "running")
"""Why the fleet view drew at full rate (index.html FLEET_MOVING): `fleet_moving` is one of these or None."""


def page_holds(raw: Any) -> dict[str, float | str | None] | None:
    """A page's holds block as exactly the known keys, each a count (0 to 1e7) or None, plus `fleet_moving`, one name
    from FLEET_MOVING or None: a missing or odd value reads None (not known), any other key is dropped, so a page can't park text or a large object here. None when there is
    no block. PURE."""
    if not isinstance(raw, dict):
        return None
    def count(v: Any) -> float | None:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 1e7
        return v if ok else None
    why = raw.get("fleet_moving")
    return {**{k: count(raw.get(k)) for k in PAGE_HOLDS_KEYS},
            "fleet_moving": why if isinstance(why, str) and why in FLEET_MOVING else None}


def page_holds_now(views: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """GET /page/view?holds=1: each page's last holds block, when it came and whether that page is still there."""
    return {pid: {"holds": v["holds"], "at": v.get("holds_at"), "visible": v.get("visible"),
                  "gone": bool(v.get("gone"))} for pid, v in views.items() if v.get("holds") is not None}


def page_view_gone(views: dict[str, dict[str, Any]], pid: str, load: Any) -> None:
    """A page's view stops counting: its goodbye, or its event stream ending. Only from the load that is
    ending, because a reload's new page can have spoken first."""
    old = views.get(pid)
    if old is not None and load is not None and old.get("load") == load:
        old["gone"] = True


def watch_page_streams(app: web.Application) -> None:
    """When a UI page's `/events` stream ends, its view ends with it (2026-11-10). A page that died without a
    word (a crash, a killed browser) used to be believed for PAGE_VIEW_STALE_S, so `canvas_view` told agents
    he could see a page that was gone; for those the 75 s is now only the backstop. A phone out of signal
    behind a relay that still acknowledges is not proven to end sooner (mizar, 2026-11-10)."""
    from .canvas import aio as canvas_aio

    def closed(request: web.Request, view: str, load: str) -> None:
        page_view_gone(_session_of(request).page_views, view, load)
    app[canvas_aio.EVENTS_CLOSED] = closed

    def showing(request: web.Request, lane: str) -> list[str]:
        return pages_showing(_session_of(request).page_views, lane, time.time())
    app[canvas_aio.PAGES_SHOWING] = showing


def pages_showing(views: dict[str, dict[str, Any]], lane: str, now: float) -> list[str]:
    """The pages whose own readings a frame on `lane` is judged by. The one his HAND was on last, whatever it shows
    now: a phone he has put down for a moment is hidden, and its event stream may have ended, yet it is where he
    will read the frame, so a page left open elsewhere never answers for it. Once it is gone, a visible page opened
    AFTER that touch ends its say: he has moved, and only listens there. Then, as with none touched, every page
    showing the lane on an open canvas (visible, not gone, reported within PAGE_VIEW_STALE_S). PURE."""
    touched = {pid: v["touched"] for pid, v in views.items() if v.get("touched")}
    if touched:
        last = max(touched, key=lambda pid: touched[pid])
        moved = views[last].get("gone") and any(
            v.get("visible") and not v.get("gone") and v.get("since", 0) > touched[last]
            and now - v.get("at", 0) <= config.PAGE_VIEW_STALE_S for v in views.values())
        if not moved:
            return [last]
    return [pid for pid, v in views.items()
            if v.get("visible") and not v.get("gone") and v.get("open") and v.get("lane") == lane
            and now - v.get("at", 0) <= config.PAGE_VIEW_STALE_S]


CANVAS_OPEN_CAUSES = frozenset({"look", "replay", "clip", "clip_marks", "agent", "tap", "key", "restore"})
"""What may open his canvas, as the page names it (index.html openCanvas). Anything else is stamped `unknown`."""


def _canvas_view_stamps(session: str | None, pid: str, body: dict) -> None:
    """EVERY OPEN AND HIS CLOSE, IN THE LOG, WITH WHY (JJ: "I saw that you were showing me this
    frame, but you didn't speak. Why?"; nothing had recorded what opened it; vela 13:38). Never fails a report."""
    try:
        lane = body.get("lane") if isinstance(body.get("lane"), str) else None
        if body.get("opened"):
            why = body["opened"] if body["opened"] in CANVAS_OPEN_CAUSES else "unknown"
            timing.stamp(session or "main", "canvas_opened", lane=lane, why=why, page=pid)
        elif body.get("closed"):
            timing.stamp(session or "main", "canvas_closed", lane=lane, why="his", page=pid)
    except Exception:  # noqa: BLE001 — diagnostics only
        pass


async def handle_page_view(request: web.Request) -> web.Response:
    """`POST /page/view {id, load, visible, open, lane, frame, touch?, beat?, gone?}`: a page says what it
    shows (JJ). `GET` is what `say` and `watch` read. Token-gated: which frame he is
    reading is his, and a forged answer would steer every agent. The server stamps the times itself."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    if request.method == "GET":
        if request.query.get("holds"):
            return web.json_response({"holds": page_holds_now(state.page_views)})
        return web.json_response({"view": canvas_view_now(state, time.time())})
    try:
        body = await request.json()
    except Exception:
        body = None
    pid = body.get("id") if isinstance(body, dict) else None
    good = (isinstance(pid, str) and 1 <= len(pid) <= 64 and isinstance(body, dict)
            and isinstance(body.get("lane"), (str, type(None))) and len(body.get("lane") or "") <= 64
            and isinstance(body.get("frame"), (str, type(None))) and len(body.get("frame") or "") <= 200)
    if not good:
        return web.json_response({"error": "a report is {id, load, visible, open, lane, frame}",
                                  "code": "bad_request",
                                  "remedy": "this route is the page's own: reload the page"}, status=400)
    assert isinstance(body, dict) and isinstance(pid, str)
    now, views = time.time(), state.page_views
    old = views.get(pid) or {}
    if body.get("gone"):
        page_view_gone(views, pid, body.get("load"))
        return web.json_response({"ok": True})
    # `at` in the reply is when this landed, on the clock a clip's `said_at` is on: the page's report of his
    # closing the canvas needs it (`canvasClosedAt`). A report the network held back loses to a newer one: an
    # older word says nothing about now, but his close did still happen, so the clock answer still goes back.
    _canvas_view_stamps(state.session, pid, body)
    if body.get("closed") and body.get("lane"):   # his tap: the look and marks of a say already sent stay off
        from .canvas import server as _canvas
        _canvas.state(state.session).closed_at[body["lane"]] = now
    seq = body.get("seq")
    if isinstance(seq, int) and isinstance(old.get("seq"), int) and seq <= old["seq"]:
        return web.json_response({"ok": True, "at": now, "stale": True})
    if body.get("visible") and board_period(views, now, _pages_unreported(state)) != FLEET_REFRESH_S:
        state.board_wake.set()                      # back on screen after none was: the board now, not in 30 s
        _live_wake(state)                           # and every live frame older than its every_s, now
    views[pid] = {"load": body.get("load"), "visible": bool(body.get("visible")), "open": bool(body.get("open")),
                  "lane": body.get("lane"), "frame": body.get("frame"), "at": now, "seq": seq,
                  "since": old.get("since", now),
                  # A tab's place in line outlives its reload: a pushed reload lands on every page, and is
                  # no sign that he moved to whichever reloaded last.
                  # ONLY HIS HAND MOVES IT: a page made visible or given focus back says so (`touch` "visible",
                  # "focus") and keeps its place, since a phone screen waking took the view from the laptop he was
                  # looking at. `true` is an older page's word for any touch, still counted as before.
                  "touched": now if body.get("touch") in (True, "hand") else old.get("touched", 0),
                  "touch_kind": body.get("touch") if isinstance(body.get("touch"), str) else old.get("touch_kind"),
                  # only a known word, so a page can't park text in what every say and watch carries
                  "sound": body.get("sound") if body.get("sound") in PAGE_SOUND_TROUBLE else None,
                  "sound_error": (body.get("sound_error") if body.get("sound") in PAGE_SOUND_TROUBLE
                                  and body.get("sound_error") in PAGE_SINK_ERRORS else None)}
    holds = page_holds(body.get("holds"))
    if holds is not None:
        views[pid].update(holds=holds, holds_at=now)
    elif "holds" in old:
        views[pid].update(holds=old["holds"], holds_at=old.get("holds_at"))
    if len(views) > 12:
        for k, _ in sorted(views.items(), key=lambda kv: kv[1]["at"])[:len(views) - 12]:
            del views[k]
    _stamp_view_choice(state, views, now)
    return web.json_response({"ok": True, "at": now})


def _stamp_view_choice(state: Any, views: dict[str, dict[str, Any]], now: float) -> None:
    """WHICH PAGE `canvas_view` SPEAKS FOR, stamped each time that changes (not per report): its id, when his hand was
    last on it and how, and how many pages count. With nothing stamped, a "this frame" that named the wrong frame
    could not be traced to the page chosen."""
    live, chosen = _chosen_page(views, now)
    if chosen is None:
        return
    pid, best = chosen
    was = getattr(state, "view_chosen", None)
    if was == pid:
        return
    try:
        state.view_chosen = pid
    except AttributeError:
        return
    # WHY IT MOVED: the old page dropped out (stale: no report for PAGE_VIEW_STALE_S, gone, hidden) or a newer touch.
    # A page going stale changes the choice with no report at all, so any read of canvas_view stamps it too.
    old = views.get(was) if was else None
    why, stale_at = "touch", None
    if old is not None and old.get("gone"):
        why = "gone"
    elif old is not None and not old.get("visible"):
        why = "hidden"
    elif old is not None and now - old.get("at", 0) > config.PAGE_VIEW_STALE_S:
        why, stale_at = "stale", round(old.get("at", 0) + config.PAGE_VIEW_STALE_S, 3)
    timing.stamp(state.session, "canvas_view_chosen", page=pid, touched=round(best.get("touched", 0) or 0, 3),
                 touch_kind=best.get("touch_kind") or ("hand" if best.get("touched") else None), pages=len(live),
                 frame=best.get("frame"), lane=best.get("lane"), why=why, was=was,
                 **({"stale_at": stale_at} if stale_at is not None else {}))


# ---- the colony tab: Tokens Not Included, through this origin --------------------------------------------
# JJ: "render tokens not included inside of Command Bridge and replace that colony view".
# TNI binds 127.0.0.1 and shows file names from private repos, so a phone reaches it only through here, and
# only past `_check`: unlike /ui this route is token-gated on the loopback listener, which is also what every
# tunnel arrives on. The token stops at this proxy. Everything is async with short timeouts: TNI being down
# or hung costs one failed request and never touches the audio.
TNI_DOWN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Tokens Not Included isn't running</title>
<style>
  html, body { margin: 0; height: 100%; background: #0b0f17; color: #e7eaf1; font: 15px/1.5 system-ui, sans-serif; }
  main { height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center;
         gap: 10px; padding: 16px; box-sizing: border-box; text-align: center; }
  h1 { margin: 0; font-size: 20px; font-weight: 600; }
  code { max-width: 100%; padding: 8px 10px; border-radius: 6px; background: #161b26; color: #9aa3b2;
         font-size: 12px; overflow-wrap: anywhere; }
  p { margin: 0; color: #9aa3b2; }
</style></head>
<body><main>
  <h1>Tokens Not Included isn't running</h1>
  <p>Start it on the computer:</p>
  <code>__START__</code>
  <p>This tab comes back by itself.</p>
</main>
<script>
  setInterval(function () {
    fetch(location.href, { cache: "no-store" }).then(function (r) { if (r.ok) location.reload(); }).catch(function () {});
  }, __RETRY_MS__);
</script>
</body></html>
"""


async def _start_tni(app: web.Application) -> None:
    # TNI is local and its timeouts are ours: never the environment's proxy, never its own redirects.
    app["tni_http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(
        total=config.TNI_TOTAL_TIMEOUT_S, sock_connect=config.TNI_CONNECT_TIMEOUT_S))
    from . import gatherer_board
    app["gatherer_msgs"] = gatherer_board.STREAM   # the one per process: both boards read its command ends too
    app["gatherer_follow"] = {"task": None}   # a holder: the app's own state is fixed once it has started


async def _stop_tni(app: web.Application) -> None:
    task = (app.get("gatherer_follow") or {}).get("task")
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    await app["tni_http"].close()


GATHERER_FOLLOW_RETRY_S = 5.0
"""After the gatherer's stream drops or refuses, the follower waits this long before connecting again."""
GATHERER_FOLLOW_IDLE_S = 300.0
"""A stream silent this long is reconnected (with `Last-Event-ID`, so nothing is lost): a dead connection can't be
told from a quiet one, and this bounds how long a dead one is believed."""


async def _gatherer_follow(app: web.Application) -> None:
    """Follow the gatherer's `GET /events` (spec 005 FR11, Server-Sent Events) into `app["gatherer_msgs"]`, a bounded
    ring of its `message` events, for the `sunflower ²` tab's lines between agents (JJ: "I haven't
    seen the communications between agents though").

    ONE follower per server, started by the tab's first poll or the main board's push, never by a request's own
    wait: requests only read the ring, so a slow or silent gatherer never holds one. The first connect REPLAYS a
    bounded window (`gatherer_board.REPLAY_EVENTS` before the snapshot's `seq`, no older than its `oldest`), so a
    restart doesn't lose the command dots' last ends (the stage-2 verifier); the lines between agents stay
    news only (`MSG_FRESH_S`). A reconnect sends `Last-Event-ID`; a cursor the gatherer no longer keeps (its `error`
    event) replays again. Nothing of any request goes upstream: the URLs are the fixed `/entities` and `/events` on
    the configured base, the only query a number computed here."""
    from . import gatherer_board
    ring: gatherer_board.MessageRing = app["gatherer_msgs"]
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=config.TNI_CONNECT_TIMEOUT_S,
                                    sock_read=GATHERER_FOLLOW_IDLE_S)
    while True:
        if not config.gatherer_url():          # an isolated run with no gatherer of its own: follow nothing
            await asyncio.sleep(GATHERER_FOLLOW_IDLE_S)
            continue
        headers = {"Accept": "text/event-stream"}
        url = config.gatherer_url() + "/events"
        try:
            if ring.last:
                headers["Last-Event-ID"] = str(ring.last)
            else:                                  # first connect, or the cursor fell off: replay a bounded window
                async with app["tni_http"].get(
                        config.gatherer_url() + "/entities", allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=config.GATHERER_TIMEOUT_S,
                                                      sock_connect=config.TNI_CONNECT_TIMEOUT_S)) as snap:
                    doc = await snap.json(content_type=None) if snap.status == 200 else {}
                seq, oldest = int((doc or {}).get("seq") or 0), int((doc or {}).get("oldest") or 0)
                if seq:
                    url += f"?since={max(oldest, seq - gatherer_board.REPLAY_EVENTS, 0)}"
            async with app["tni_http"].get(url, headers=headers, timeout=timeout, allow_redirects=False) as up:
                if up.status != 200:
                    raise aiohttp.ClientResponseError(up.request_info, (), status=up.status)
                tail = ""
                async for chunk in up.content.iter_any():
                    events, tail = gatherer_board.parse_sse(tail + chunk.decode("utf-8", "replace"))
                    if len(tail) > 4_000_000:          # one event is never this big: not a stream we can read
                        raise ValueError("an unterminated event")
                    for _eid, kind, data in events:
                        if kind == "error":            # the cursor fell off the kept stream: start live again
                            ring.last = 0
                            raise ValueError("cursor older than the gatherer keeps")
                        ring.add(data)
        except asyncio.CancelledError:
            raise
        except Exception:   # down, dropped, refused, idle past GATHERER_FOLLOW_IDLE_S: try again in a while
            pass
        await asyncio.sleep(GATHERER_FOLLOW_RETRY_S)


def _gatherer_messages(app: web.Application, since: int | None) -> tuple[list, int]:
    """The ring's message events after `since` (none when the page has no cursor yet: it starts from now), and the
    cursor to send next. Starts the follower the first time it is asked."""
    holder = app["gatherer_follow"]
    if holder["task"] is None or holder["task"].done():
        holder["task"] = asyncio.get_running_loop().create_task(_gatherer_follow(app))
    from . import gatherer_board
    ring = app["gatherer_msgs"]
    fresh = time.time() - gatherer_board.MSG_FRESH_S   # a replayed line is history, not news
    return (ring.since(since, fresh) if since is not None else []), ring.last


def _tni_down(request: web.Request) -> web.Response:
    """The frame's own document gets the page that explains itself; TNI's fetches a bare 503 (its poll keeps
    its last picture on a failure, and an HTML body would only be a JSON parse error there). On a serve, a
    refused request also asks for the companion (companion.py), so a TNI that crashed comes back."""
    _ask_companion()
    headers = {"Cache-Control": "no-store", "Retry-After": "3"}
    if request.method == "GET" and request.path == TNI_PREFIX:
        page = (TNI_DOWN_PAGE.replace("__START__", config.TNI_START_COMMAND)
                .replace("__RETRY_MS__", str(config.TNI_DOWN_RETRY_MS)))
        return web.Response(text=page, content_type="text/html", status=503, headers=headers)
    return web.Response(text="Tokens Not Included isn't running", status=503, headers=headers)


async def handle_tni_bare(request: web.Request) -> web.Response:
    """`/tni` with no slash: TNI's page uses relative URLs, so they'd resolve against the root."""
    raise web.HTTPFound(TNI_PREFIX + (f"?{request.query_string}" if request.query_string else ""))


def tni_location(location: str, upstream: str, at: str) -> str | None:
    """A redirect TNI answered, as the browser must see it behind `/tni/`, or None to send none. The proxy used to
    drop `Location` entirely, so a 3xx from TNI reached the browser with nowhere to go (found reading the
    demo server's bare-page redirect).

    Each target is put under the prefix, then resolved to the path the browser will land on, against `at` (the path
    it asked for, `/tni/...`), dot segments removed as a browser removes them; it is sent, as that path, only if the
    path is still under the prefix. A relative `../../api/status` from `/tni/a/b`, or a rooted `/../api/status`, lands
    on Command Bridge's own `/api/status` and is never sent.

    - relative (`./x`, `x`, `?q`, `#f`): resolved against `at`;
    - absolute path (`/x`): `/tni/x`, or it would leave TNI for Command Bridge's own root;
    - absolute URL on TNI's own origin (`upstream`): its path under the prefix, the same way;
    - anything else (another host, a protocol-relative `//host`, another scheme, a backslash a browser reads as a
      slash, a control character, an encoded dot a browser decodes before it resolves): None. CB's origin
      redirecting to a host it doesn't proxy is an open redirect."""
    loc = location.strip()
    if not loc or any(ord(c) < 0x20 or c == "\\" for c in loc) or "%2e" in urlsplit(loc).path.lower():
        return None
    u = urlsplit(loc)
    if u.scheme or u.netloc or loc.startswith("//"):
        up = urlsplit(upstream)
        if u.scheme.lower() != up.scheme.lower() or u.netloc.lower() != up.netloc.lower():
            return None
        loc = urlunsplit(("", "", TNI_PREFIX + u.path.lstrip("/"), u.query, u.fragment))
    elif loc.startswith("/"):
        loc = TNI_PREFIX + loc[1:]
    landed = urljoin(at, loc)
    return landed if urlsplit(landed).path.startswith(TNI_PREFIX) else None


async def handle_tni(request: web.Request) -> web.StreamResponse:
    """`GET|POST /tni/<path>` -> `<COMMAND_BRIDGE_TNI_URL>/<path>`, streamed. Auth is `_check`: the frame's
    `?token=` once, then a cookie scoped to this prefix for the sub-requests that carry none (a paired phone's
    device cookie works as everywhere). Neither the token nor the session query goes upstream."""
    state: TunnelState = request.app["state"]
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason, "code": "tni_auth",
                                  "remedy": "open the page with ?token="}, status=403)
    # raw_path, on a fixed base: an encoded name stays encoded and no path can change the host
    target = config.tni_url() + request.rel_url.raw_path[len(TNI_PREFIX) - 1:]
    query = [(k, v) for k, v in request.query.items() if k not in ("token", "session")]
    # The validators go up with them, so a file TNI didn't change comes back a 304, not 1.2 MB again (57 of 67
    # switches into the colony were cold, each a new page re-fetching app.js and the cast). Never the cookie or a token.
    headers = {k: request.headers[k] for k in ("Content-Type", "Content-Length", "Accept", *_TNI_VALIDATORS_UP)
               if k in request.headers}
    # The client's own Accept-Encoding goes upstream, and none means none: left out, aiohttp offers its own gzip and
    # unzips the answer, so TNI's level-9 gzip was unzipped here and compressed again per request (mizar).
    headers["Accept-Encoding"] = request.headers.get("Accept-Encoding", "identity")
    resp = web.StreamResponse()
    # AN EVENT STREAM IS NEVER CUT AT THE TOTAL TIMEOUT: a page asking for one (EventSource sends this Accept) holds it
    # open for as long as it reads, so its read is bounded only between events (TNI_STREAM_IDLE_S), never in total.
    # It keys on the REQUEST's Accept: a fetch-based reader that doesn't send Accept: text/event-stream is still cut at
    # the 30 s total, however its answer is typed.
    streaming = "text/event-stream" in request.headers.get("Accept", "")
    timeout = (aiohttp.ClientTimeout(total=None, sock_connect=config.TNI_CONNECT_TIMEOUT_S,
                                     sock_read=config.TNI_STREAM_IDLE_S) if streaming else None)
    # A stop ends this request while the colony hasn't answered, and an event stream for as long as it lasts
    # (_end_long_requests_on_shutdown). Never a POST: cut short, the colony may have done half of it.
    held, me = request.app.get("long_requests"), asyncio.current_task()
    if held is not None and request.method != "POST":
        held.add(me)
    try:
        # the body as a stream: TNI's POST /frames carries JPEGs, past the 1 MB a `request.read()` would allow
        async with request.app["tni_http"].request(
                request.method, URL(target, encoded=True).with_query(query), headers=headers,
                data=request.content if request.method == "POST" else None, allow_redirects=False,
                auto_decompress=False, **({"timeout": timeout} if timeout else {})) as up:
            resp.set_status(up.status)
            # a redirect keeps its target, rewritten under the prefix (tni_location); one it can't keep goes without
            if "Location" in up.headers:
                where = tni_location(up.headers["Location"], config.tni_url(), request.rel_url.raw_path)
                if where is not None:
                    resp.headers["Location"] = where
            kind = up.headers.get("Content-Type", "application/octet-stream")
            if up.status != 304:                 # a 304 has no body to type: the browser keeps its stored one's
                resp.headers["Content-Type"] = kind
            for name in ("Cache-Control", "Vary", *_TNI_VALIDATORS_DOWN):
                if name in up.headers:
                    resp.headers[name] = up.headers[name]
            # TNI answered in an encoding this client offered: its bytes go through as they are
            encoded = up.headers.get("Content-Encoding", "identity").lower() != "identity"
            if encoded:
                resp.headers["Content-Encoding"] = up.headers["Content-Encoding"]
            # The frame goes when the tab does, and TNI's art has no validator, so each return would pull
            # 24 MB again: the images keep a short while, and a new one still lands in minutes.
            if up.status == 200 and kind == "image/webp":
                resp.headers["Cache-Control"] = f"private, max-age={config.TNI_ART_CACHE_S}"
            if request.query.get("token"):
                # HttpOnly and Strict like the LAN's, and scoped so nothing else ever sees it
                resp.set_cookie(TNI_TOKEN_COOKIE, request.query["token"], httponly=True, samesite="Strict",
                                path=TNI_PREFIX, secure=request.headers.get("X-Forwarded-Proto") == "https")
            events = kind.startswith("text/event-stream")
            if events:
                # Each event goes out the moment it comes in: compressing would hold the events in the compressor until
                # its buffer filled, and a proxy between here and the phone must not buffer them either.
                resp.headers["Cache-Control"] = "no-store"
                resp.headers["X-Accel-Buffering"] = "no"
            elif up.status != 304 and not encoded and kind.startswith(("text/", "application/json")):
                resp.enable_compression()      # its bundle is 1.2 MB raw, and it's a phone over a tunnel
                # TNI's tag names one version in one encoding (regulus: the gzip one ends -gz), and the
                # body CB compresses here is neither of TNI's: no tag rather than a wrong one. (aiohttp compresses only
                # when the browser offers gzip or deflate; a plain answer keeps TNI's tag, which is then true.)
                offered = request.headers.get("Accept-Encoding", "").lower()
                if "gzip" in offered or "deflate" in offered:
                    resp.headers.popall("ETag", None)
            await resp.prepare(request)
            # an event stream passes each piece on as it arrives; anything else in 64 KB chunks
            chunks = up.content.iter_any() if events else up.content.iter_chunked(64 * 1024)
            if held is not None and not events:
                held.discard(me)          # it has answered: a file on its way gets the stop's usual grace
            async for chunk in chunks:
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        # After the headers there's no answer left to give: end this request, whichever end went away.
        return resp if resp.prepared else _tni_down(request)
    finally:
        if held is not None:
            held.discard(me)


def _canvas_silent(session: str | None) -> list[dict[str, Any]]:
    """`status.canvas_silent`: the canvas streams open on `session` whose page took a camera move and never answered it
    (canvas.silent_streams): a page gone, frozen or asleep that a look still counted as reaching. Never fails status."""
    try:
        from .canvas import server as _canvas
        return _canvas.silent_streams(session)
    except Exception:  # noqa: BLE001
        return []


PAGE_REFUSED_S = 150
"""Two of a page's reports, one a minute, and some: opened again, the old page leaves `status` soon."""


def _pages_seen(state: TunnelState) -> list[dict[str, Any]]:
    """The UI pages that reported in the last 10 minutes, newest first, each marked current or not. One whose key is
    refused is no open page of his: `refused`, never current, and gone PAGE_REFUSED_S after its last report."""
    from .canvas import aio as canvas_aio
    disk = canvas_aio.page_signature(canvas_aio.UI_PAGE)
    now = time.time()
    out = []
    for p in sorted(state.hub.page_seen.values(), key=lambda p: -p["at"]):
        if now - p["at"] > (PAGE_REFUSED_S if p.get("refused") else 600):
            continue
        out.append({**p, "age_s": round(now - p["at"]), "disk_sig": disk,
                    "current": p["ui_sig"] == disk and not p.get("refused")})
    return out


async def _push_paths(state: TunnelState) -> None:
    """Hand every driven app the current path list, if it changed for that app (spec 049)."""
    for ws, client in list(state.native_clients.items()):
        try:
            for d in native_mod.paths_directive(client, state.paths):
                await ws.send_json(d)
        except Exception:
            pass


async def _refresh_paths(app: web.Application) -> None:
    """Re-detect the paths every PATHS_REFRESH_S (spec 049): a free ngrok URL changes on every ngrok
    start, and the app can learn it only from a server it is connected to. Detection runs in a thread
    (a loopback probe and the tailscale CLI); a failure keeps the last list."""
    state: TunnelState = app["state"]
    loop = asyncio.get_running_loop()
    lan_url = (app.get("lan") or {}).get("url")
    lan_pin = (app.get("lan") or {}).get("pin")
    while True:
        try:
            found = await loop.run_in_executor(None, paths_mod.detect, app.get("port"), lan_url, lan_pin)
            app["hosts"].learn_paths(found)          # before the app is told of them (hostnames.py)
            if found != state.paths:
                state.paths = found
                await _push_paths(state)
        except Exception as exc:
            state.fail("transport", f"path detection failed: {exc}")
        await asyncio.sleep(config.PATHS_REFRESH_S)


async def _start_paths(app: web.Application) -> None:
    # Only on a real serve (run() sets the port): a test that builds the app never probes ngrok or
    # runs the tailscale CLI.
    if app.get("port") is not None:
        app["paths_task"] = asyncio.create_task(_refresh_paths(app))


async def _stop_paths(app: web.Application) -> None:
    task = app.get("paths_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def handle_pair_page(request: web.Request) -> web.Response:
    """`GET /pair` — the pairing page (spec 035): its own link, not a button on the bridge. It mints
    with its own `?token=`, so it can do nothing without one."""
    return _serve_page("pair.html")


async def handle_pair_new(request: web.Request) -> web.Response:
    """`POST /pair/new` — mint a one-time pairing code for the phone app (spec 031 FR1). Token-gated:
    only a page that already holds the token (and is behind the tunnel's sign-in) can mint one."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    code, ttl = state.pairing.mint()
    base = _public_base(request, (body or {}).get("base"))
    # THE HOME ADDRESS TOO (spec 034 FR4), so the app learns it without his typing anything, WITH ITS PIN:
    # the app trusts the home listener by its certificate, never by its address. A page opened on the laptop
    # (loopback) has no https origin, so then the link carries the home address alone.
    # THE PIN ONLY OVER A CHANNEL HE ALREADY TRUSTS: the laptop's own page (loopback) or the https tunnel, never the
    # home listener the pin vouches for, so whatever answers at the home address can never hand out its own pin.
    on_lan = _on_lan(request)
    lan = None if on_lan else (request.app.get("lan") or {}).get("url")
    pin = None if on_lan else (request.app.get("lan") or {}).get("pin")
    tunnel = base if base.startswith("https://") else None
    return web.json_response({"code": code, "expires_in": ttl, "base": tunnel, "lan": lan, "pin": pin,
                              **pairing.pair_links(tunnel, code, lan, pin)})


async def handle_pair_exchange(request: web.Request) -> web.Response:
    """`POST /pair/exchange` — the app trades a one-time code for its device key (spec 031 FR2). No
    token: the code IS the credential, consumed on first use; bad codes count toward a lockout."""
    state: TunnelState = _session_of(request)
    cidrs = (request.app["lan"]["subnet"],) if _on_lan(request) else None
    if not security.peer_allowed(_peer_ip(request), request.headers.get("X-Forwarded-For"), cidrs=cidrs):
        return web.json_response({"error": "peer not in allowlist"}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    status, out = state.pairing.exchange(str((body or {}).get("code") or ""),
                                         str((body or {}).get("name") or ""))
    return web.json_response(out, status=status)


async def handle_android_apk(request: web.Request) -> web.StreamResponse:
    """`GET /android/command-bridge.apk` — the companion app (spec 030 FR9), token-gated like
    `/status`, so he installs it on his phone from the same link he already opens. A missing build is
    a 404 that names the command which produces it, not a bare not-found."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    path = config.ANDROID_APK_PATH
    if not os.path.isfile(path):
        return web.json_response({
            "error": "the Android app has not been built",
            "code": "apk_not_built",
            "remedy": "cd android && gradlew assembleDebug (JDK 17 + Android SDK; see specs/030)",
        }, status=404)
    return web.FileResponse(path, headers={
        "Content-Type": "application/vnd.android.package-archive",
        "Content-Disposition": 'attachment; filename="command-bridge.apk"',
        "Cache-Control": "no-store",
    })


SERVER_ID = secrets.token_hex(8)
"""Which server process this is, random per process: `/health` gives it with no token and `/status` with one, so a reader
holding an address can tell "the same Command Bridge, only busy" from another process on the port, and see a restart's new
server as a new id (mizar on TNI's restart watch). Random rather than the pid, so `/health` still says nothing
about the machine."""


async def handle_health(request: web.Request) -> web.Response:
    # What identifies this server goes to a DIRECT LOCAL caller only (security.direct_local): his https front makes
    # /health reachable from the internet, and `service: command-bridge` would fingerprint a live-mic tool to any
    # scanner (mizar, 2026-11-14). Everyone else gets what they always got.
    if security.direct_local(_peer_ip(request), request.host, request.headers.keys()):
        return web.json_response({"ok": True, "service": "command-bridge", "server_id": SERVER_ID})
    return web.json_response({"ok": True})


async def handle_status(request: web.Request) -> web.Response:
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    return web.json_response(state.snapshot("status"))


# --- `/status` pushed to a waiting `watch` (spec 057) ---------------------------------------------
# JJ: "the agents would still open a watch command ... What we're changing is the
# mechanisms within that watch command, which right now is a loop, and your change proposes a push
# from the server." Every watch polled /status once a second (5x while he talked) and re-read the turn
# log every 100 ms: ~120 file operations a second per agent. Now one shared snapshot is computed here and
# pushed to every waiting watch when it changes; the watch reads the log only when `last_turn_id` moves.

# Fields that move on their own; a change to only these is not worth a push (a keepalive refreshes them).
# `gpu_memory` carries its reading's `age_s`, which moves every 0.1 s, and its use and free MiB, which move on their
# own; no watch acts on any of it (found: each watch was pushed a snapshot on every re-check).
# The same day's audit of the rest (tests/test_status_quiet.py), measured live as a push about once a second: `pages`
# (each one's `age_s`), `seconds_since_audio`, `vision` (each grant's `left_s`) move with the clock; `herdr_calls` and
# `turn_detection` (its `calls`, `last_ms`) are counters. The watch, the stream's only reader, reads none of them.
# (`canvas` was here; the snapshot no longer has it: the canvas block `status` prints is the CLI's own.)
_STATUS_VOLATILE = frozenset({"uptime_s", "frames_received", "audio_seconds", "lane_unanswered",
                              "frames_refused_closed",
                              "canvas_view", "voice_check", "companion_watch", "gpu_memory",
                              "pages", "seconds_since_audio", "vision", "herdr_calls", "git_calls", "gatherer_fetches",
                              "loop_cost", "turn_detection",
                              "snapshot_calls",
                              # its `at` moves every FRONT_CHECK_EVERY_S; `status` reads it from /status (mizar 5f5a5bb)
                              "front_check",
                              # its open_s and oldest_unanswered_s grow with the clock
                              "canvas_silent"})
_SPEECH_KEYS = ("user_speaking", "speech_active", "speech_pending", "utterance_open", "reply_held")


def _status_sig(snap: dict[str, Any]) -> str:
    """What the pump compares to decide a push: the snapshot without its volatile fields."""
    return json.dumps({k: v for k, v in snap.items() if k not in _STATUS_VOLATILE}, sort_keys=True, default=str)


def _end_status_streams(state: TunnelState) -> None:
    """Close every `/status/stream` (a shutdown or restart): each waiting `watch` sees the stream end
    and falls back to polling, which reads the runtime file's restart mark as `server_restarting`."""
    for q in list(state.status_subs):
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(None)


def notify_status(state: TunnelState) -> None:
    """Ask the status pump to re-check now. Safe to call from the server's loop only. Tolerates a
    stand-in state without the field (a broadcast with no pump running has nobody to tell)."""
    ev = getattr(state, "status_dirty", None)
    if ev is not None:
        ev.set()


def _sse_data(payload: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, default=str).encode() + b"\n\n"


async def handle_status_stream(request: web.Request) -> web.StreamResponse:
    """`GET /status/stream`: the `/status` snapshot at once, then each time it changes (SSE)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    resp = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream", "Cache-Control": "no-store", "Connection": "keep-alive"})
    await resp.prepare(request)
    q: asyncio.Queue = asyncio.Queue(maxsize=1)
    state.status_subs.add(q)
    try:
        await resp.write(_sse_data(state.snapshot("stream")))
        while True:
            snap = await q.get()
            if snap is None:                         # the server is going down: end the stream
                break
            await resp.write(_sse_data(snap))
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        state.status_subs.discard(q)
    return resp


async def _status_pump(app: web.Application) -> None:
    """One snapshot for every subscriber: re-checked on a broadcast, every STATUS_TICK_SPEECH_S while
    any speech signal is up, else every STATUS_TICK_IDLE_S; pushed only when it changed (ignoring the
    volatile fields) or a keepalive is due."""
    state: TunnelState = app["state"]
    dirty = state.status_dirty
    assert dirty is not None
    # Per session (spec 059): each session's subscribers get THAT session's snapshot. The speech
    # facts are shared, so `hot` is one answer for all of them.
    last: dict[str, tuple[str | None, float]] = {}
    hot = False
    while True:
        tick = config.STATUS_TICK_SPEECH_S if hot else config.STATUS_TICK_IDLE_S
        try:
            await asyncio.wait_for(dirty.wait(), tick)
        except asyncio.TimeoutError:
            pass
        dirty.clear()
        hot = False
        for st in list(state.hub.sessions.values()):
            if not st.status_subs:
                last.pop(st.session, None)
                continue
            try:
                snap = st.snapshot("pump")
            except Exception as exc:                 # noqa: BLE001 — a bad pass must not end the pump
                st.fail("status", f"status stream snapshot failed: {exc}")
                continue
            hot = hot or any(bool(snap.get(k)) for k in _SPEECH_KEYS)
            sig = _status_sig(snap)
            now = time.monotonic()
            last_sig, last_sent = last.get(st.session, (None, 0.0))
            if sig == last_sig and now - last_sent < config.STATUS_KEEPALIVE_S:
                continue
            last[st.session] = (sig, now)
            for q in list(st.status_subs):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(snap)


async def _start_status_pump(app: web.Application) -> None:
    app["state"].status_dirty = asyncio.Event()
    app["status_pump"] = asyncio.create_task(_status_pump(app))


async def _stop_status_pump(app: web.Application) -> None:
    task = app.get("status_pump")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# --- held clips survive a graceful restart (JJ; backlog 6277) ------------------------
# Held per-lane clips (an agent's off-lane replies, raised as hands) live in `state.lane_held`, in
# MEMORY — so a restart used to wipe them and JJ lost his agents' pending reports ("there are no
# pending turns on any of the lanes"). On a graceful RESTART we pickle them to a sibling of the
# runtime file and reload them on the next startup, so the hands stay raised across the restart. A
# plain stop does not persist (the session is ending). A file older than the window is still restored,
# and its lanes are told so they can rewrite what went old (no expiry: `_restore_held`).
#
# THE WINDOW IS THE RESTART MARK (procyon, 2026-11-14): it was 120 s, while a restart that loads the models may take
# up to cli.RESTART_MARK_S (180 s), so a slow restart discarded the clips silently. A restart past the mark already
# reads as down (exit 3), so that is the honest bound; a discard is stamped with what it held.


def _held_stale_s() -> float:
    from . import cli as _cli
    return float(_cli.RESTART_MARK_S)


def _undelivered_ids(clips: list | None, default_lane: str | None) -> dict[str, list[str]]:
    """Clip ids by lane, oldest first: what `status` and the restore stamp name."""
    out: dict[str, list[str]] = {}
    for c in clips or []:
        out.setdefault(str(c.get("lane") or default_lane), []).append(str((c.get("header") or {}).get("id")))
    return out


def _held_ids(held: dict | None) -> dict[str, list[str]]:
    return {str(lane): [str((c.get("header") or {}).get("id")) for c in clips]
            for lane, clips in (held or {}).items() if clips}


def _held_path(session: str) -> str:
    return os.path.join(config.session_dir(), f"{session}.held.pkl")


def _persist_held(state: TunnelState) -> None:
    """Write the held clips to disk so the next server can raise the same hands (best-effort).

    The UNDELIVERED queue goes with them (JJ: held clips should *"survive restarts or
    toggles"*): a clip said while nobody was connected is as much his as one held for another lane,
    and a restart used to drop it silently.

    BRIEFS AND WORKER ALERTS NOT YET TAKEN GO TOO (vela, 2026-11-09): the sender was told `queued: true`.
    The alert tracker rides along only when an alert does, because the take drops an alert whose episode
    the tracker doesn't know. A crash or a plain stop still loses all of it (`describe` says so)."""
    # The undelivered queue is the PAGE's, shared by every session (spec 059), so it rides in the
    # default session's file only and is not restored once per session.
    hub = getattr(state, "hub", None)
    undelivered = state.undelivered if hub is None or state.session == hub.default else []
    # 🔴 THE CLIPS IN FLIGHT GO TOO, back on their holds in said order (rule 2 of his clip-queue rules: a restart
    # loses no unheard clip). Sent but not yet receipted, they were in neither store saved here, so a restart dropped
    # them: a clip sent two minutes before a restart was never heard of again (gap F). So are the clips a barge or a
    # disconnect left awaiting a receipt
    # (`barged_inflight`). Copied, not moved: nothing awaits between this snapshot and the kill. A clip he did hear,
    # its receipt still on its way, is refused by his page when the hold sends it again (`refuseHeard`, rule 3).
    # 🔴 NEVER HALF OF ONE: a reply still being made holds only its first piece, and came back as if that were all of it.
    # Its `say` fails with the restart and is said again; a `--now` one is told below.
    def _half(c: dict) -> bool:
        return (c.get("header") or {}).get("id") in state.half_made
    lane_held = {lane: kept for lane, clips in state.lane_held.items() if (kept := [c for c in clips if not _half(c)])}
    flying = [(lane, c) for lane, cs in state.lane_inflight.items() for c in cs]
    flying += [(p["lane"], p["released"]) for p in state.parking if p.get("released")]    # on no list until parked
    # 🔴 EXCEPT A BARGED CLIP WHOSE FATE IS "CUT" (ruling 7): saved, a restart inside its receipt wait turned the
    # rule "cut, tell the agent" into a full replay his page would not refuse (only full plays are remembered). It
    # takes that fate now: cut, nothing heard, its agent told.
    # A WORDLESS BARGE'S REPLAY DOES NOT OUTLIVE A RESTART EITHER: `barge_cut` is in memory only, so a restart between
    # the barge and his words takes the cut fate above, never a replay. A replay already on a hold comes back as any
    # held clip; its header keeps `replay_of`, but the link that resolves the first play's phone notice
    # (`state.replay_of`) does not survive.
    # THE PLAYED NEWS GOES TOO, so that telling survives the restart, with any its agent's watch has not yet taken.
    lane_played = {lane: list(v) for lane, v in state.lane_played.items() if v}
    for rec in state.barged_inflight.values():
        if rec.get("why", "barge") == "barge" and config.BARGE_UNHEARD_FATE == "cut":
            lane_played.setdefault(rec["lane"], []).append(
                _barged_cut_record(state, rec["lane"], rec["clip"], at_restart=True))
        else:
            flying.append((rec["lane"], rec["clip"]))
    for lane, c in flying:
        if _half(c):
            continue
        if _overtaken(state, lane, c):    # he heard a newer one: never after it (rule 5)
            lane_played.setdefault(lane, []).append(_no_receipt_record(state, lane, c))
            continue
        cid = (c.get("header") or {}).get("id")
        held = lane_held.setdefault(lane, [])
        if cid and not any((h.get("header") or {}).get("id") == cid for h in held):
            pcm = c.get("pcm") or b""
            # A hold keeps whole one-shot clips (as `_park_handed_back` does): no stream flag, its byte count set.
            header = {k: v for k, v in (c.get("header") or {}).items() if k != "streamed"}
            header["bytes"] = len(pcm)
            _hold_in_order(held, {"header": header, "pcm": pcm, "at": c.get("at")})
    # A `--now` reply that is neither kept nor already told of dies here: its agent's next watch says so.
    kept_ids = {(c.get("header") or {}).get("id") for cs in [*lane_held.values(), state.undelivered] for c in cs}
    kept_ids |= {p.get("clip") for ps in lane_played.values() for p in ps}
    for cid, said in state.saying_now.items():
        if cid not in kept_ids:
            _owed_fate(state, cid, heard=False)
            lane_played.setdefault(said["lane"], []).append(
                {"clip": cid, "text": said["text"], "played_at": round(time.time(), 1), "cut": "restart"})
    if (not lane_held and not undelivered and not state.lane_briefs and not state.lane_alerts and not lane_played
            and not state.lane_bg_unseen and not state.stated_waits):
        return
    try:
        os.makedirs(config.session_dir(), exist_ok=True)
        with open(_held_path(state.session), "wb") as fh:
            pickle.dump({"saved_at": time.time(), "lane_held": lane_held, "lane_played": lane_played,
                         "undelivered": undelivered, "lane_briefs": state.lane_briefs,
                         "lane_bg_unseen": state.lane_bg_unseen,      # turn ids only, never his words
                         "stated_waits": state.stated_waits, "wait_handed": state.wait_handed,
                         "lane_alerts": state.lane_alerts,
                         "alert_tracker": state.alert_tracker if state.lane_alerts else None}, fh)
    except Exception as exc:
        state.fail("transport", f"persist held clips failed: {exc}")


async def _restore_held_on_startup(app: web.Application) -> None:
    """Reload held clips a graceful restart left behind, then delete the file (best-effort, inert in
    tests — no file, no-op). A file older than the restart window is restored too, and its
    lanes are told (`_restore_held`). Every hosted session's file (spec 059)."""
    base: TunnelState = app["state"]
    hub = getattr(base, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [base]):
        _restore_held(st)


def _restore_held(state: TunnelState) -> None:
    """One session's half of `_restore_held_on_startup`."""
    try:
        turn = turn_join.recover(state.session)        # his words, held when the last server died
        if turn is not None:
            age = time.time() - _dt.datetime.fromisoformat(turn["wall"]).timestamp()
            timing.stamp(state.session, "held_turn_recovered", turn=turn.get("id"), age_s=round(age, 1))
    except (OSError, ValueError) as exc:
        state.fail("asr", f"a held turn could not be recovered: {exc}")
    path = _held_path(state.session)
    if not os.path.exists(path):
        return
    try:
        with open(path, "rb") as fh:
            data = pickle.load(fh)
    except Exception as exc:
        _set_held_file_aside(state, path, exc)
        return
    try:
        os.remove(path)
        if not isinstance(data, dict):
            return
        age = time.time() - float(data.get("saved_at") or 0)
        # 🔴 A FILE PAST THE RESTART MARK IS RESTORED, NOT DISCARDED (JJ:
        # "I don't want a expiration"). It used to be dropped whole, every clip in it unheard and
        # gone. Now it comes back like any other and plays the moment he is back (`_flush_undelivered`); each lane with
        # clips is woken (`clips_waiting`, "restored") to edit or retract what went old while the server was down.
        stale = age > _held_stale_s()
        held = data.get("lane_held")
        if stale:
            timing.stamp(state.session, "held_file_restored_stale", age_s=round(age, 1), limit_s=_held_stale_s(),
                         lane_held_ids=_held_ids(held if isinstance(held, dict) else {}),
                         undelivered_ids=_undelivered_ids(data.get("undelivered")
                                                          if isinstance(data.get("undelivered"), list) else [],
                                                          state.lanes.default))
        if isinstance(held, dict) and held:
            state.lane_held = held   # the ready/snapshot frame carries lane_waiting from this, so the
            #                          hands come back the instant a page (re)connects — no extra push.
        undelivered = data.get("undelivered")
        if isinstance(undelivered, list) and undelivered:
            state.undelivered = undelivered   # flushed on the next (re)connect, like any other
            ids = _undelivered_ids(undelivered, state.lanes.default)
            timing.stamp(state.session, "undelivered_restored", ids=ids, count=len(undelivered),
                         age_s=round(age, 1))
        briefs = data.get("lane_briefs")
        if isinstance(briefs, dict) and briefs:
            state.lane_briefs = briefs        # one handed to a watch the restart killed is waiting again (`_hand_over`)
        unseen = data.get("lane_bg_unseen")
        if isinstance(unseen, dict):
            state.lane_bg_unseen = {str(ln): sorted(int(i) for i in ids if isinstance(i, int))
                                    for ln, ids in unseen.items() if isinstance(ids, list) and ids}
        waits, handed = data.get("stated_waits"), data.get("wait_handed")
        if isinstance(waits, dict) and isinstance(handed, set):
            state.stated_waits, state.wait_handed = waits, handed
        played = data.get("lane_played")     # news no watch had taken, and cut fates given at the restart (ruling 7)
        if isinstance(played, dict):
            for ln, recs in played.items():
                if isinstance(recs, list) and recs:
                    heard = state.lane_played.setdefault(str(ln), [])
                    heard[:0] = [r for r in recs if isinstance(r, dict)]
                    del heard[:-config.UNDELIVERED_MAX]
        alerts = data.get("lane_alerts")
        tracker = data.get("alert_tracker")
        if isinstance(alerts, dict) and alerts and isinstance(tracker, alerts_mod.Tracker):
            state.lane_alerts = alerts
            state.alert_tracker = tracker
        if stale:   # after the alerts are back, so the wake is not overwritten by the restored queue
            default = state.lanes.default
            lanes = {ln for ln, clips in state.lane_held.items() if clips}
            lanes |= {str(c.get("lane") or default) for c in state.undelivered
                      if (c.get("session") or state.session) == state.session}
            for ln in sorted(lanes):
                _clip_reminder(state, ln, "restored")
    except Exception as exc:
        state.fail("transport", f"restore held clips failed: {exc}")


def _set_held_file_aside(state: TunnelState, path: str, exc: Exception) -> None:
    """Move a held file that won't load out of the boot's way, and say where it went.

    Left in place, a torn or corrupt file failed every boot the same way until a graceful restart
    happened to overwrite it (vela, 2026-11-09). It is renamed, not deleted, so whatever it held can
    still be looked at; the boot carries on with nothing restored."""
    aside = f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        os.replace(path, aside)
    except OSError as move_exc:
        aside = ""
        state.fail("transport", f"restore held clips failed: {exc}; could not set the file aside: {move_exc}")
    else:
        state.fail("transport", f"held clips file would not load ({exc}); set aside as {aside}")
    timing.stamp(state.session, "held_file_set_aside", path=aside, error=str(exc)[:200])


async def handle_shutdown(request: web.Request) -> web.Response:
    """Stop the server on request.

    Behind the same auth as everything else — this is the one route whose entire purpose is to
    end the process, so an unauthenticated caller must not reach it.

    Graceful rather than a signal because the turn log is the only durable artifact a conversation
    leaves behind. The response is sent BEFORE the loop is asked to stop, or the caller sees a
    dropped connection and cannot distinguish a clean shutdown from a crash.

    Exists because the CLI could start a detached server and never stop one. An audit that
    followed `describe` into a background `serve` had to save the OS handle itself to get back
    out, and in a new session that handle is simply gone.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)

    # A RESTART announces itself; a plain stop does not (JJ). `command-bridge stop
    # --restart` sends `restart: true` so this shutdown leaves a "restarting" hint for the other
    # agents instead of looking like a crash.
    body: dict = {}
    try:
        if request.can_read_body:
            body = await request.json()
    except Exception:
        body = {}
    restart = bool((body or {}).get("restart"))
    _hub = getattr(state, "hub", None)
    _hosted: list[TunnelState] = list(_hub.sessions.values()) if _hub is not None else [state]

    async def _say_going_down() -> None:
        """A SHUTDOWN IS HEARD, on whatever lane he is on (JJ: *"I would also like that
        the graceful shutdown to play something regardless of the lane I am on. So that I know that
        there is a shutdown coming."*). Sent straight to the page as a cue-tagged clip — not through
        `_speak`, which could hold it behind his speech or park it on a lane — and only when he can
        hear it: a notice queued for after the restart would announce something already over."""
        if not state.clients or not state.channel_open:
            return
        try:
            text = "Restarting the server." if restart else "Stopping the server."
            loop = asyncio.get_running_loop()
            pcm, rate = await loop.run_in_executor(None, lambda: tts.synthesize(
                text, voice=None, speed=state.speech_speed, pause=state.sentence_pause))
            state.shutdown_notice_played = asyncio.Event()
            await _send_clip(state, {"type": "audio_header", "id": "cue-shutdown",
                                     "sample_rate": rate, "bytes": len(pcm), "text": text,
                                     "cue": "shutdown"}, pcm)
            # WAIT FOR THE PAGE TO SAY IT PLAYED (JJ: *"the restarting the server thing
            # has properly finished playing before restarting"*). A fixed sleep undercounts whenever
            # another clip is still playing ahead of it. Capped, so a page that never answers can
            # never hold a restart hostage.
            clip_s = len(pcm) / 2.0 / max(1, rate)
            try:
                await asyncio.wait_for(state.shutdown_notice_played.wait(), timeout=clip_s + 20.0)
            except asyncio.TimeoutError:
                pass
        except Exception:
            pass

    async def _drain() -> None:
        """FINISH WHAT IS IN FLIGHT BEFORE GOING DOWN (JJ: *"the graceful shutdown should
        make sure that any synthesization or transcription is finished and properly stored in the
        server"*). A clip mid-synthesis and an utterance mid-transcription both lived only in this
        process; a restart killed them after the agent had been told "queued" (dexter's "shipped and
        live") or after he had finished speaking. Wait for both to land — as a held clip, a sent
        clip, or a logged turn — then persistence carries them over. Capped at 60 s so a wedged
        synthesis cannot block a restart forever.

        HIS OPEN WORDS ARE CLOSED HERE, not left to the socket (`_close_open_utterances`): the ones whose
        frames had already stopped were closed with the request, and anything still open once the wait
        lets go (frames that stopped during it, or the wait's cap) is closed now and logged before the
        process goes, because on Windows the kill below skips every `finally`."""
        await early
        await _wait_for_him_to_finish(state)
        late = _close_open_utterances([_active(state)])
        for entry in _flushed(late):
            timing.stamp(entry["session"], "shutdown_flushed", how="after_wait", audio_s=entry["audio_s"])
        await _log_closed(late)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and (state.synth_inflight > 0 or state.speech_pending > 0):
            await asyncio.sleep(0.2)

    async def _later() -> None:
        await _drain()
        await _say_going_down()
        if restart:
            # TWO AUDIENCES, both best-effort. The other AGENTS poll HTTP and read turns off disk, so
            # their durable signal is the runtime file — stamp it (`mark_restarting`) and `_request`'s
            # unreachable path reads it back as "restarting, re-arm". Any open PAGE holds a websocket,
            # so tell it directly so it shows "reconnecting" rather than "disconnected". A restart must
            # never be blocked by a failure to leave a hint.
            grace = 20.0
            try:
                from . import cli as _cli
                # Every hosted session's runtime file (spec 059): an agent on any of them must read
                # the outage as a restart.
                for st in _hosted:
                    _cli.mark_restarting(st.session)
                grace = _cli.RESTART_GRACE_S
            except Exception:
                pass
            try:
                await _broadcast_json(_active(state),
                                      {"type": "server_restarting", "resume_after_s": grace})
            except Exception:
                pass
            await asyncio.sleep(0.35)   # let the mark reach disk and the frame flush before we die
        else:
            await asyncio.sleep(0.15)
        # After the restart mark is on disk: a waiting watch's stream ends, it falls back to polling,
        # and the poll reads the mark as `server_restarting` (spec 057). Also keeps the open streams
        # from holding up aiohttp's graceful shutdown.
        for st in _hosted:
            _end_status_streams(st)
        await asyncio.sleep(0.05)
        if restart:
            # Keep what the next server has to carry: held clips (JJ), briefs and alerts. Only
            # on restart, a plain stop is ending the session. NOTHING AWAITS BETWEEN THIS AND THE KILL, so
            # no handler can run after the snapshot: a take there would be delivered twice, and a brief
            # queued there lost after its sender was told `queued: true`.
            for st in _hosted:
                _persist_held(st)
        os.kill(os.getpid(), signal.SIGTERM)

    # Said up front, so the caller knows the stop may take until he finishes his sentence.
    waits = state.talking(amplitude=False)
    # Words his page stopped sending in the middle of: no frame will ever close them, so they are closed
    # with the request and transcribed while the stop proceeds, and the reply names them. Only those whose
    # frames have stopped — a sentence still arriving is waited for, and ends the way he ends it.
    closed_now = _close_open_utterances([st for st in [_active(state)] if st.frames_stale()])
    flushed = _flushed(closed_now)
    for entry in flushed:
        timing.stamp(entry["session"], "shutdown_flushed", how="frames_stopped", audio_s=entry["audio_s"])
    early = asyncio.ensure_future(_log_closed(closed_now))
    asyncio.ensure_future(_later())
    return web.json_response({"stopping": True, "restart": restart, "session": state.session,
                              **({"waiting_for_him": True} if waits else {}),
                              **({"flushed": flushed} if flushed else {})})


async def _wait_for_him_to_finish(state: TunnelState) -> None:
    """Hold a shutdown until he has stopped speaking — see `config.SHUTDOWN_SPEECH_WAIT_S`.

    Quiet means the SEGMENTER's view (`talking(amplitude=False)`: speech active or an utterance still
    open, on any lane), held for `SHUTDOWN_QUIET_S` so a breath between sentences is not mistaken for
    the end. The utterance it was waiting on then closes into transcription, which the drain that
    follows already waits for — so his last sentence is logged before the process goes."""
    deadline = time.monotonic() + config.SHUTDOWN_SPEECH_WAIT_S
    quiet_since: float | None = None
    while time.monotonic() < deadline:
        if state.talking(amplitude=False):
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= config.SHUTDOWN_QUIET_S:
            return
        await asyncio.sleep(0.1)
    timing.stamp(state.session, "shutdown_speech_wait_capped", waited_s=config.SHUTDOWN_SPEECH_WAIT_S)


def _say_key(text: str) -> str:
    """What counts as THE SAME SENTENCE for the duplicate-hold refusal (spec 028 FR3).

    Case, surrounding whitespace and trailing punctuation are stripped, because an agent told not
    to *"say it another way"* varies exactly those first and most cheaply. Anything beyond that —
    a real paraphrase — is deliberately NOT matched: swallowing an agent's second, DIFFERENT
    sentence would be a worse failure than the repetition being fixed.
    """
    return " ".join(str(text or "").split()).strip(" .!?,;:—-").casefold()


def _held_duplicate(state: TunnelState, lane: str | None, text: str) -> dict | None:
    """The clip already waiting in THIS lane's hold with this same sentence, if there is one.

    Scoped to one lane on purpose (spec 028 TC2): two agents reaching the same words is honest,
    and they are different voices to him.
    """
    if not lane:
        return None
    key = _say_key(text)
    if not key:
        return None
    for clip in state.lane_held.get(str(lane), []):
        if _say_key((clip.get("header") or {}).get("text", "")) == key:
            return clip
    return None


def _unread_turns(state: TunnelState, lane: str | None = None) -> dict[str, Any]:
    """Everything he said that the agent has not read, for `say` to hand back as it speaks.

    **SCOPED TO THE CALLER'S LANE (spec 013 FR2), and the bug that forced it is worth stating.**
    Spec 007 refuses a `say` on anything unread in the SESSION; spec 012 then made delivery
    per-lane and scoped the waiter guard to `(session, lane)` -- and left this session-wide.
    Measured 2026-08-24 on the first three-agent run: a turn stamped `lane: atlas` refused
    Claude's `say`, naming a turn Claude's own `watch --lane claude` is structurally forbidden to
    deliver. **An agent cannot read its way out of a refusal built on turns it can never be given**,
    so the refusal has to count what that agent could actually have read.

    `lane=None` keeps the old session-wide behaviour, which is what a single-lane session wants and
    what every pre-lanes caller gets.

    **DELIBERATELY DOES NOT ADVANCE THE READ CURSOR**, which is the one design decision here worth
    defending. `watch` consumes what it delivers, because delivering IS the acknowledgement and
    the read boundary drives the divider on his page. `say` is not the reading loop: it is a
    WARNING that the reading loop was skipped. Two reasons to leave the cursor alone:

    * the next `watch` must still return these turns, so an agent that ignores this field loses
      nothing — the failure mode of double-delivery is a re-read, and the failure mode of
      consuming here would be words silently dropped;
    * the page's "read to here" divider would otherwise jump on a REPLY. He has not been read; he
      has been answered, and those are different facts to show someone.

    Bounded because this rides on a hot path and a caller that has been away for an hour must not
    be handed the whole log inside a `say` response.
    """
    last_id = store.last_turn_id(state.session)
    # MEASURED AGAINST **THIS LANE'S** CURSOR (spec 017 FR2). Spec 015 scoped WHICH turns count to
    # the lane; the threshold they were counted against stayed the session number, so a lane whose
    # own turns were unread still reported zero as soon as any other lane read past them. Half a
    # fix reads exactly like a whole one from the outside, which is why this was invisible.
    since = state.lane_cursor(lane)
    if last_id <= since:
        return {"unread": [], "unread_count": 0, "cursor": last_id, "since": since}
    turns = [t for t in store.read_turns(state.session)
             if int(t.get("id", -1)) > since and t.get("addressed")]
    if lane is not None:
        default = state.lanes.default
        turns = [t for t in turns if store.turn_is_for(t, lane, default)]
    # Whether the list below is EVERY unread turn (spec 029 FR9): only then may a refusal that hands
    # it over count as having delivered it.
    complete = len(turns) <= config.UNREAD_ON_SAY_MAX
    turns = turns[-config.UNREAD_ON_SAY_MAX:]
    return {"unread": turns, "unread_count": len(turns), "cursor": last_id, "since": since,
            "complete": complete}


def _partial_so_far(state: TunnelState) -> str:
    """The in-progress turn's text so far: committed pieces first (they are final for their span),
    else the live partial preview, else "" (spec 029 FR10)."""
    pieces = getattr(state, "pieces", None)
    texts = [t for t in (getattr(pieces, "texts", None) or []) if isinstance(t, str) and t.strip()]
    if texts:
        return " ".join(t.strip() for t in texts)
    return str(getattr(state, "partial_text", "") or "")


async def _mark_read(state: TunnelState, lane: str | None, cursor: int) -> None:
    """Advance a lane's read boundary as a `watch` delivering up to `cursor` would (spec 029 FR9):
    the session and per-lane cursors (monotonic per lane), persistence, the lane now holding turns
    it has not answered, and the `consumed` broadcast that moves his page's divider.

    No cue: the acknowledgement belongs to an agent announcing it will respond (`handle_consumed`),
    and a refused `say` is about to do exactly that by saying again."""
    who = lane or state.lanes.default
    state.consumed_cursor = cursor
    state.lane_consumed[who] = max(state.lane_consumed.get(who, -1), cursor)
    store.write_consumed_cursor(state.session, cursor, lanes=state.lane_consumed)
    timing.stamp(state.session, "consumed", cursor=cursor, lane=who, via="say_refusal")
    state.lane_holds_turns[who] = True
    state.agent_holds_turns = True
    await _broadcast_json(
        state,
        {"type": "consumed", "cursor": cursor, "pending": state.pending_turns(),
         "read_through": dict(state.lane_read_through),
         "lane_consumed": dict(state.lane_consumed)},
    )
    await _release_live_hold(state, "read")


def _unread_refusal(state: TunnelState, unread: dict[str, Any],
                    lane: str | None = None) -> dict[str, Any]:
    """The payload `say` returns INSTEAD of speaking, when he said something nobody read.

    **THE CURSOR IN THE REMEDY IS THE ONE FACT THIS FUNCTION EXISTS TO GET RIGHT.** It is
    `consumed_cursor` — where the agent has read to — and NOT `last_turn_id`, which is what
    `_unread_turns` reports and what the success path hands back for resuming. Those are different
    numbers here by definition, and handing over the wrong one makes the refusal unescapable:
    `watch --since <last_turn_id>` returns nothing, so nothing is marked read, so the cursor never
    moves, so the retried `say` refuses again on the same turns, forever. `--since
    <consumed_cursor>` delivers exactly the turns being complained about and advances the cursor
    past them as it does, which is what makes the next `say` succeed.

    So the two cursors are published under names that cannot be confused for one another —
    `since` (run this) and `last_turn_id` (the head of the log) — rather than under one `cursor`
    key whose meaning would depend on which branch produced the payload.

    JJ: *"It should say the operator did not hear you because there was this turn —
    process it, and if you want to restate your message, do so."* Hence `unread` riding along: the
    recovery is a read, and making the agent spend another round trip to find out WHAT it missed
    would be the tool asking for the discipline it just enforced.

    **AND IT RIDES ALONG EXACTLY ONCE PER REFUSAL EVENT, NOT ONCE PER CLIP** (spec 011, FR1). An
    answer is often several `say --now` clips; when the first is refused every one after it is
    refused too, on the same unread turn, and each used to carry the full text again. Measured
    2026-08-19: four clips, one ~700-character turn, **6,268 characters** — of which 2,625 were
    three redundant copies of something already delivered.

    So this function is a builder WITH A MEMORY, and the memory is the pair
    `(since, last_turn_id)`. Matching the previous refusal's pair means nothing the agent could act
    on has changed — it has not read anything and he has not said anything — so the repeat sends
    the ids alone. Anything that WOULD change what the agent needs moves one half of the pair, and
    the next refusal is full again.

    **Omitting the text is safe only because it is never unrecoverable**, and both routes back are
    in the same payload: the ids are listed, and `remedy` is still the literal `watch` that
    delivers every one of those turns with their text. Nothing here decides whether to refuse —
    that verdict is `unread_count` and it is untouched (spec 007 TC4).

    ⚠ **This mutates `state`, which a name ending in `_refusal` does not advertise.** It is
    deliberate and it is the seam FR1's measurement harness drives: two calls with the same state
    and the same unread set must produce first-then-repeat in process, with no server and no HTTP.
    A caller that wants the full payload twice resets `state.last_refusal` to None between them.
    """
    n = unread["unread_count"]
    # THE MEMO IS THIS LANE'S (spec 018 FR4). Two agents refused on the same turn are two separate
    # first refusals, and each needs the text. The identity's first half is this lane's own read
    # cursor for the same reason — it is what `since` was measured from (017 FR3).
    who = lane or state.lanes.default
    # ⚠ THE RESET CONTRACT SURVIVES THE FAN-OUT. `state.last_refusal = None` is documented as the
    # way to make the next call a first again, and both the FR1 harness and `context_cost.py` use
    # it. Normalising here keeps that sentence true now that the memo is a dict: assigning None
    # still clears every lane's memo, because an empty map has no entry for anybody.
    if not isinstance(state.last_refusal, dict):
        state.last_refusal = {}
    if not isinstance(state.refusal_repeat, dict):
        state.refusal_repeat = {}
    identity = (unread.get("since", state.consumed_cursor), unread["cursor"])
    if state.last_refusal.get(who) == identity:
        state.refusal_repeat[who] = state.refusal_repeat.get(who, 0) + 1
    else:
        state.last_refusal[who] = identity
        state.refusal_repeat[who] = 0
    repeat = state.refusal_repeat[who]

    error = (
        f"refusing to speak: he said {n} thing(s) you have not read. Nothing was synthesized "
        f"and nothing was queued — he did not hear this."
    )
    payload: dict[str, Any] = {
        "spoke": False,
        "error": error,
        "code": config.UNREAD_REFUSAL_CODE,
        # RESUMES FROM THE CURSOR THE COUNT WAS MEASURED AGAINST (spec 017 FR2). `unread["since"]`
        # is this lane's own read cursor, published by `_unread_turns` for exactly this reason: a
        # remedy computed from a different number than the complaint delivers the wrong turns and
        # leaves the refusal unescapable, which is the trap documented below.
        # CARRIES `--lane` (spec 061 FR3): on a multi-lane session a laneless watch is refused
        # `no_lane`, so a remedy without it was not runnable verbatim for exactly the agents who
        # pass `--lane`.
        "remedy": (
            f"command-bridge watch --session {state.session}" + (f" --lane {lane}" if lane else "")
            + f" --since {unread['since']}"
        ),
        # Full turn objects the first time, ids alone on every repeat of the same identity. The
        # KEY does not change and neither does its type, so an agent that reads `unread[i]["id"]`
        # keeps working across both; only `text` is conditional, and `unread_text_omitted` says so.
        "unread": (unread["unread"] if repeat == 0
                   else [{"id": t.get("id")} for t in unread["unread"]]),
        "unread_count": n,
        # The cursor the remedy uses, published so a caller building its own command cannot
        # arrive at a different number than the one it was just handed.
        "since": unread["since"],
        "last_turn_id": unread["cursor"],
        # Always present, 0 on the first — a field that only appears on repeats would make its
        # absence ambiguous between "this is the first" and "this build of the tool predates the
        # idea", and an agent cannot branch on that difference.
        "refusal_repeat": repeat,
        # No `next` here. Every other `next` on a `say` response is written by the CLI, which is
        # the layer that knows how the caller invokes this tool; a second author for one field is
        # how two descriptions of the same situation start disagreeing. `remedy` is the part that
        # has to survive without a CLI, and it does.
    }
    if repeat:
        payload["unread_text_omitted"] = True
        # Said in prose as well as in the flag. An agent meeting `unread: [{"id": 42}]` with no
        # explanation has to decide whether the tool lost the text or withheld it, and those call
        # for opposite responses. Both facts it needs are here: the text was already handed over,
        # and the command that hands it over again is unchanged.
        payload["error"] = (
            f"{error} Text omitted: it went out on the first refusal for these ids, "
            f"and `remedy` still delivers it."
        )
    return payload


async def handle_say(request: web.Request) -> web.Response:
    """`_handle_say`, and a stamp in the timing log for every refusal: one place, so no return path
    can be missed. A refusal makes no audio, so `say_requested` never fires for it and nothing else
    records it (magnus, 2026-11-06: the refused says of 11:41 had to be dated from the command log)."""
    resp = await _handle_say(request)
    if resp.status != 200:
        _stamp_say_refusal(_session_of(request), resp, await _say_lane(request))
    else:
        state = _session_of(request)
        _wait_over(state, await _say_lane(request) or state.lanes.default)
    return resp


async def _say_lane(request: web.Request) -> str | None:
    try:
        body = await request.json()
        return (body or {}).get("lane") or None
    except Exception:
        return None


def _stamp_say_refusal(state: TunnelState, resp: web.Response, lane: str | None) -> None:
    """Only a refusal carries a `code`; a 403 or an unreadable body writes nothing to his log."""
    try:
        code = json.loads(resp.text or "{}").get("code")
        if code:
            timing.stamp(state.session, "say_refused", code=code, status=resp.status,
                         lane=lane or state.lanes.default, reply_held=state.reply_held(), **state.speaking_now())
    except Exception as exc:  # the stamp is diagnostics: it never turns a refusal into a 500
        state.fail("timing", f"say_refused: {exc}")


_CLI_REFUSAL_FIELDS = ("reason", "frame", "canvas_view")


async def handle_say_refused(request: web.Request) -> web.Response:
    """`POST /say/refused {code, lane?, reason?, frame?, canvas_view?}`: a say the CLI refused before asking
    `/say` (the frame gate, a failed brief, bad input), stamped `say_refused` with `by: "cli"` beside the
    server's own. Through here so the timing log keeps one writer (magnus, 2026-11-07: the refused say of
    09:41:53 left nothing but its argv). Token-gated: this is his log."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = None
    code = body.get("code") if isinstance(body, dict) else None
    if not isinstance(body, dict) or not isinstance(code, str) or not code or len(code) > 64:
        return web.json_response({"error": "a stamp is {code, lane?, reason?, frame?, canvas_view?}",
                                  "code": "bad_request", "remedy": "this route is the CLI's own"}, status=400)
    lane = body.get("lane") if isinstance(body.get("lane"), str) else None
    extra = {k: body[k] for k in _CLI_REFUSAL_FIELDS if body.get(k) is not None}
    try:
        timing.stamp(state.session, "say_refused", code=code, by="cli", lane=lane or state.lanes.default,
                     **extra, reply_held=state.reply_held(), **state.speaking_now())
    except Exception as exc:  # diagnostics: a stamp that fails is reported, never a 500
        state.fail("timing", f"say_refused: {exc}")
    return web.json_response({"ok": True})


async def _handle_say(request: web.Request) -> web.Response:
    """Synthesize and push to every connected client.

    Returns as soon as the audio is queued, not when playback finishes — the agent should not
    block on the speed of human hearing.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    text = (body or {}).get("text", "")
    voice = (body or {}).get("voice") or None
    # A CLIP IN ANOTHER LANGUAGE (`say --lang es`): spoken in his chosen voice for it, and normalised in it, since the
    # language follows the voice. `--voice` still wins. Refused before anything is synthesized when this server
    # cannot speak it: only kokoro holds voices in another language.
    lang = (body or {}).get("lang") or None
    if lang not in (None, "en"):
        if config.tts_backend().lower() != "kokoro":
            return web.json_response({"error": f"a clip in {lang!r} needs the kokoro voice; this server speaks with "
                                               f"{config.tts_backend()}", "code": "no_voice_for_lang",
                                      "remedy": "say it in English, or `command-bridge config set "
                                                "COMMAND_BRIDGE_TTS kokoro` and restart"}, status=400)
        try:
            voice = voice or config.voice_for_lang(lang)
        except ValueError as exc:
            return web.json_response({"error": str(exc), "code": "bad_lang",
                                      "remedy": f"--lang one of {', '.join(config.SAY_LANGS)}"}, status=400)
    fire_and_forget = bool((body or {}).get("async"))
    timings = bool((body or {}).get("timings"))
    intent = bool((body or {}).get("intent"))   # spec 012: a supersedable announcement
    notify = bool((body or {}).get("notify"))   # spec 036: also a heads-up on his phone
    if notify and intent:
        return web.json_response({"error": "notify cannot be combined with intent", "code": "bad_request",
                                  "remedy": "notify on the result, not on the announcement"}, status=400)
    if not isinstance(text, str) or not text.strip():
        return web.json_response({"error": "text is required"}, status=400)
    # NO CLIP MAY SPEAK HIS CONSENT PHRASE (mizar on 48f007a): played on his speaker, it is the one sentence that turns
    # his screen on for an agent. Refused before anything is synthesized; the echo guard is off by default.
    if vision_mod.speaks_consent(text):
        return web.json_response({
            "error": "this clip speaks a screen-consent phrase, which could grant consent from his speaker",
            "code": "consent_phrase",
            "remedy": "describe it without saying it whole: 'say hey, my name, then look at my screen'"}, status=400)
    # NO CLIP MAY SPEAK AN ID NUMBER (his words: "Put it on the frame, don't don't speak it out loud"). The CLI refuses
    # it first; this covers every other client of /say. Refused before anything is synthesized, the number masked.
    id_hit = spoken_ids.find(text)
    if id_hit:
        return web.json_response(spoken_ids.refusal(id_hit), status=400)
    # `--replaces`: this lane's held clips the new one makes stale (JJ). Validated here so
    # a malformed value is refused before anything is dropped or synthesized.
    replaces = _parse_clip_ids((body or {}).get("replaces"))
    if replaces is False:
        return web.json_response({"error": "replaces must be \"all\" or a list of clip ids",
                                  "code": "bad_request",
                                  "remedy": "command-bridge say --lane <yours> --replaces <clip-id>[,<clip-id>] \"…\""},
                                 status=400)
    # `--answers` (spec 069): the briefs and questions this clip answers, closed once he has heard it. An "about to"
    # clip answers nothing yet, so on an --intent clip they are held for the lane's next result clip (below).
    answers = owed_mod.parse_answers((body or {}).get("answers")) if (body or {}).get("answers") else []
    if answers and owed_mod.bad_answers(answers):
        return web.json_response(
            {"error": ("answers are b<n> brief ids and t<n> turn ids: %s is neither"
                       % ", ".join(owed_mod.bad_answers(answers))),
             "code": "bad_request",
             "remedy": "command-bridge say --lane <yours> --answers b41,t28512 \"…\" on the result clip"},
            status=400)

    # AN AGENT MAY NOT SPEAK WHILE HE IS TALKING TO SOMEBODY ELSE (spec 012 FR9).
    #
    # ⚠ **How FR9 is enforceable at all, ruled here because the spec could not settle it.** It
    # says an agent "cannot speak into a lane that is not its own", but there is no agent identity
    # in this tool and adding one would be a design change — `--lane` IS the caller's claim about
    # itself, so a check of the claim against itself enforces nothing. What IS enforceable, and is
    # what he actually asked for, is the LIVE lane: if he is talking to Codex, Claude does not get
    # to play audio at him.
    #
    # Refused BEFORE synthesis, so nothing is generated and nothing is queued — the same shape as
    # the unread refusal below, and for the same reason: a refusal that has already produced audio
    # is not a refusal.
    #
    # **In Slice B this refusal becomes a HOLD** (FR7): the clip waits and plays when its lane goes
    # live. Refusing is the correct behaviour until the hold is built and proven to deliver (TC3) —
    # the one thing that must not happen in the meantime is speaking over the conversation he is
    # actually having.
    lane = (body or {}).get("lane") or None
    if lane is None and len(state.lanes.names) > 1:
        # 🔴 **THE BUG THAT BROKE THE FIRST THREE-AGENT SESSION (spec 013 FR1).**
        #
        # The off-lane hold below is guarded by `bool(lane) and ...`, so a caller that omits
        # `--lane` is NEVER off-lane and always plays. Measured live 2026-08-24: Codex spoke over
        # a conversation JJ was having with Claude, which is the exact thing FR7 exists to
        # prevent. Every 012 test passed `--lane` explicitly, so nine acceptance criteria could
        # pass while the feature failed in the first minute of real use.
        #
        # 🎯 **A guard whose predicate is satisfied by the ABSENCE of the thing it guards.** The
        # check is present, correct and tested; it simply never fires for the caller who did the
        # least, and that is the caller who most needs it.
        #
        # JJ ruled it himself, minutes after it happened to him: *"I think we should force a lane
        # now."* / *"A say without a lane should reject."*
        #
        # **Refusing is the only thing that closes it.** TC1: the server cannot know who is
        # calling — identity is per-invocation — so there is nothing to infer from and any guess
        # would put audio in the wrong conversation, which is the failure being fixed.
        #
        # ⚠ Only when a SECOND lane exists. A one-agent session has exactly one place the audio
        # could go, so the flag carries no information and demanding it would be ceremony (NFR1).
        return web.json_response(
            {"error": "refusing to speak without a lane: several agents share this session, "
                      "and this tool cannot tell which one you are",
             "code": "no_lane",
             "remedy": f"command-bridge say --session {state.session} --lane <yours> \"…\"",
             "lanes": list(state.lanes.names),
             "live_lane": state.lanes.current},
            status=400,
        )
    if lane is not None:
        if not isinstance(lane, str) or not state.lanes.knows(lane):
            return web.json_response(
                {"error": f"no lane named '{lane}'", "code": "unknown_lane",
                 "remedy": "command-bridge lane list",
                 "lanes": list(state.lanes.names)},
                status=400,
            )
        # ⚠ **AN OFF-LANE `say` USED TO BE REFUSED HERE. IT IS HELD NOW (FR7).**
        #
        # Refusing was the correct interim while there was nowhere safe to put the audio -- the
        # one thing that must never happen is an agent talking over the conversation he is
        # actually having. But he asked for the other behaviour in as many words: *"while I am on
        # the lane with the other one, the other agent cannot barge in -- what it is saying would
        # be queued up."* A refusal makes the waiting agent's answer HIS problem to ask for again,
        # which is the opposite of the point. `_speak` holds it and releases it the moment his
        # attention comes back to that lane.

    # LIAISON MODE (spec 037): only the liaison speaks to him. Refused before anything is
    # synthesized, with the way to reach him through the liaison instead.
    _speaker = lane or state.lanes.default
    if liaison_mod.is_worker(state.liaisons, _speaker):
        return web.json_response(liaison_mod.refusal(state.session, state.liaisons, _speaker, state.teams),
                                 status=409)

    # `say --show <frame>`: THE FRAME THIS CLIP IS ABOUT RIDES THE CLIP (JJ, twice in one
    # afternoon: *"You didn't focus the frame, so I didn't understand what you were saying ... That
    # issue has happened multiple times already."*). Stored on the header, so wherever the clip goes —
    # played now, held off-lane and flushed on his switch-back, parked for a reconnect — his page opens
    # the canvas on that frame before the audio starts. A frame that is not on the lane is refused
    # before synthesis: he must never hear "on screen" over nothing.
    show = (body or {}).get("show") or None
    # When this say was SENT, on this machine's clock (the CLI runs here). His page compares it with when he
    # last closed the canvas: closed since, and this clip leaves it closed. Not acceptance: the gates and
    # the camera's look all come after he could have tapped.
    said_at = (body or {}).get("said_at")
    said_at = float(said_at) if isinstance(said_at, (int, float)) and not isinstance(said_at, bool) else time.time()
    if show is not None:
        if not isinstance(show, str):
            return web.json_response({"error": "show must be a frame id", "code": "bad_request",
                                      "remedy": "command-bridge say --lane <yours> --show <frame> \"…\""},
                                     status=400)
        from .canvas import server as _canvas
        _cst = _canvas.state(state.session)
        # The canvas's own name for a laneless call (`main`), exactly as the CLI's look resolved it.
        _flane = lane or _canvas.DEFAULT_LANE
        # Only asks: a hidden frame comes back after the refusals below, when this say is accepted.
        if not await asyncio.to_thread(_canvas._is_frame, _flane, show, _cst, False):
            return web.json_response({**_canvas._no_frame(show, _flane, _cst), "spoke": False},
                                     status=404)

    # No 409 when nobody is connected. The reply is synthesized and held; see
    # TunnelState.undelivered. Refusing here is what made a locked phone eat answers silently.

    # WHAT HE SAID THAT NOBODY READ, HANDED BACK BY THE ACT OF SPEAKING ITSELF.
    #
    # *"the say command resolves, it should include in its response whatever I said that wasn't
    # drained before."* (2026-08-17)
    #
    # **This turns the project's core invariant from a discipline into a structural fact.** Spec
    # 005 states it as "no speech may be pending when you speak", and until now it was enforced by
    # an agent CHOOSING to run `watch` first — a rule, and one violated repeatedly in live
    # sessions. Handing the unread turns back from `say` means an agent physically cannot speak
    # without being given what it missed. The rule stops depending on memory.
    #
    # Sampled BEFORE synthesis so both paths carry it: `--now` is exactly the path an agent takes
    # when it is in a hurry, which is when it skips the check.
    unread = _unread_turns(state, lane)

    # 🔴 THE SAME SENTENCE IS NOT QUEUED TWICE INTO ONE LANE'S HOLD (spec 028).
    #
    # The off-lane hold response already says, in as many words, *"Do not repeat it and do not say
    # it another way: keep waiting on the watch above."* **That is advice to a model, not a
    # constraint on a system**, and on 2026-08-27 an agent ignored it: two clip ids, identical
    # text, eighty-five seconds apart, both held for kepler and both played when he came back.
    # JJ: *"The Kepler agent just spoke twice to me."* — and, tellingly, *"I don't know if it's an
    # issue of the agent or the command bridge."*
    #
    # ⚠ Against the HOLD only, never against what has already played (TC1): saying something again
    # an hour later is ordinary speech and not the tool's business. And a different lane holding
    # the same words is not a duplicate (TC2) — two agents may honestly reach the same sentence,
    # and they are different voices to him.
    _dup = _held_duplicate(state, lane, text)
    if _dup is not None and (replaces == "all" or (
            isinstance(replaces, list) and (_dup.get("header") or {}).get("id") in replaces)):
        _dup = None   # the waiting copy is the one being replaced, so this is not a second copy
    if _dup is not None:
        return web.json_response(
            {"error": "refusing to speak: this lane is already holding that exact sentence, "
                      "waiting for him to come back to it. Nothing was synthesized and nothing "
                      "was queued.",
             "code": "duplicate_held",
             "clip": (_dup.get("header") or {}).get("id"),
             "waiting_s": round(time.time() - _dup.get("at", time.time()), 1),
             "lane": lane,
             # WITH its cursor (spec 061 FR3): the refusal knows exactly which turns are unread. Before
             # 2026-11-13 a bare watch started at -1 and replayed the whole session; it now resumes
             # from the lane's delivered cursor, but this cursor is still the precise one.
             "remedy": f"command-bridge watch --session {state.session} --lane {lane} "
                       f"--since {unread['since']}",
             "hint": "IT IS ALREADY WAITING AND HE CAN SEE THE RAISED HAND. Say something NEW or "
                     "say nothing — keep waiting on the watch, which returns the moment his "
                     "attention is back on this lane."},
            status=428,
        )

    # AND NOW IT REFUSES, WHERE IT USED TO SPEAK AND THEN WARN (spec 007, FR1).
    #
    # JJ: *"The `say` command should exit with an error and not stream what you're
    # saying if there was a turn from me that you didn't see."*
    #
    # **THIS IS A CHANGE OF VERDICT, NOT OF MEASUREMENT.** The state was already here, already
    # sampled at exactly this point, already filtered to turns actually addressed to the agent.
    # What it did with it was hand it back attached to a reply that had already gone out — a
    # warning, and therefore optional, on a discipline that had failed in live session after live
    # session. Three rewrites of the operating guide did not fix it, which is the signal that the
    # rule belongs in the tool.
    #
    # FOUR PROPERTIES, each load-bearing:
    #
    # * **Before `_speak`, so nothing is synthesized and nothing is queued.** Not synthesise-then-
    #   discard: an early return further down would put a clip into `state.undelivered` and
    #   reintroduce the 409-and-drop this project already fixed (spec 007 TC3).
    # * **Before the `fire_and_forget` branch, so `--now` is refused too.** The hurried path is the
    #   one that skips checks; exempting it would put the hole exactly where the comment above says
    #   it is most likely to be used, and `--now` is one argument away.
    # * **The read cursor is not touched.** `_unread_turns` never advanced it and still does not,
    #   so refusing costs nothing: the next `watch` returns those turns exactly as it would have.
    # * **There is no flag that turns this off**, here or in the CLI. A bypass would be reached for
    #   under precisely the conditions the check exists for. This repo has deleted such a flag
    #   before, for the same reason.
    #
    # Muting does not enter into it and does not need to: a muted microphone sends no frames, so
    # no utterance closes and no turn is appended — muting cannot manufacture an unread turn. What
    # it also cannot do is forgive one said before the mute, and that is correct. Those words were
    # still said, and are still unread.
    #
    # 428 PRECONDITION REQUIRED, and deliberately not 409. The status means "do the thing that has
    # to happen first, then retry", which is exactly the instruction. 409 is the status this same
    # endpoint used to answer when nobody was connected, right before throwing the reply away —
    # and a reader meeting 409 in `handle_say` again would reasonably conclude that bug had come
    # back. It has not: nothing is discarded here because nothing was ever made.
    if unread["unread_count"]:
        refusal = _with_clip_news(state, lane or state.lanes.default, _unread_refusal(state, unread, lane))
        # 🔴 A REFUSAL THAT HANDS OVER THE TEXT HAS DELIVERED IT (spec 029 FR9, KD4).
        #
        # Spec 007 left the cursor alone here so an agent ignoring `unread` would lose nothing. Since
        # 028 the refusal is the NORMAL path — the agent says, is refused, reads what came back — and
        # leaving the cursor put cost a second refusal and a `watch` to re-fetch text it already
        # held. JJ: *"Why force you to another watch?"* So when this refusal carries the
        # full text of EVERY unread turn, it counts as reading them. A truncated list, or a repeat
        # with the text omitted, still leaves the cursor and `remedy` as they were.
        if unread.get("complete") and not refusal.get("unread_text_omitted"):
            await _mark_read(state, lane, int(unread["cursor"]))
            refusal["marked_read"] = True
            refusal["cursor"] = int(unread["cursor"])
        else:
            refusal["marked_read"] = False
        return web.json_response(refusal, status=428)
    # THE SAME GATE FOR A TURN A BACKGROUND WATCH TOOK: counted read by the cursor, but printed to a file the agent may
    # never have opened (his 28389). A say carrying `--seen` at or past it passes; one that does not gets the turns'
    # text here, which counts as reading them. Worst case one refusal, never a lost turn.
    _unseen = _unseen_refusal(state, lane or state.lanes.default, (body or {}).get("seen"))
    if _unseen is not None:
        return web.json_response(_with_clip_news(state, lane or state.lanes.default, _unseen), status=428)

    # AND IT REFUSES WHILE HE IS STILL TALKING TO THIS LANE (spec 028 FR1). The unread refusal above
    # covers a turn he FINISHED; this covers the one he has not finished yet, and together they are
    # the whole of what the pre-say `watch --reply` was checking — so a reply is one call, not two.
    # JJ: *"we are wasting turns on that extra watch … the say command can reject
    # immediately if I'm still speaking."*
    #
    # The SEGMENTER predicate confirmed by the voice check, never raw amplitude (TC1): room noise must
    # not refuse a reply, and barge-in covers the lag. Only a clip that would PLAY now is refused (FR2) — an
    # off-lane clip is held and cannot talk over him — and a muted mic cannot be mid-sentence.
    _plays_now = (not (bool(lane) and lane != state.lanes.current and lane != lanes_mod.BROADCAST)
                  and getattr(state, "is_active", True))   # spec 059: another session's clip is held, not played
    if _plays_now and not state.muted and state.reply_held():
        _mine = lane or state.lanes.default
        return web.json_response(
            {"spoke": False,
             "error": "refusing to speak: he is speaking to you right now. Nothing was synthesized "
                      "or queued — he did not hear this.",
             "code": config.SPEAKING_REFUSAL_CODE,
             "remedy": (f"command-bridge watch --session {state.session} --lane {_mine} "
                        f"--since {unread['since']} --reply"),
             "since": unread["since"],
             # WHAT HE HAS SAID SO FAR (spec 029 FR10): the pieces already transcribed at his
             # pauses, else the live preview. A preview, not a turn — the finished turn still arrives
             # through `watch`, so nothing is marked read.
             "partial": _partial_so_far(state),
             "live_lane": state.lanes.current},
            status=428,
        )
    # PAST EVERY REFUSAL, SO A REFUSED SAY CHANGES NOTHING ON HIS BOARD: the frame this clip is about goes
    # back on the page if it was hidden for age, counts as fresh, and the camera goes to it. The verifier
    # of b1b8862 read the revive above the refusals, and an agent told "he is speaking" had still put an
    # old frame up; the verifier of 6a8d8e9 measured the same for the camera, 100% in view to 0%.
    if show:
        await asyncio.to_thread(_show_clip_frame, state, lane, show, said_at)
    # THE LOG HEAD AT ACCEPTANCE (spec 028 FR4/TC2). A turn above it landed after the agent asked to
    # speak, so the clip no longer answers everything he said — `_speak_now` drops it rather than
    # play it into the conversation he has moved on in.
    accepted_head = int(unread["cursor"])

    # SPEAKING IS WHAT ENDS THE BATCH. Whatever turns the agent was holding, it has now answered
    # them — so its next wait is a LISTEN and should block, rather than the instant pre-reply
    # check. Derived from the act, never declared: see TunnelState.agent_holds_turns.
    #
    # Below the refusal on purpose: a refused `say` answered nothing, so the agent is still
    # holding its turns and its next wait is still the pre-reply check.
    #
    # THIS LANE ANSWERED, so only this lane's batch ends (spec 018 FR1). The session-wide flag is
    # then re-derived from the fan-out rather than set, so one agent speaking cannot end another
    # agent's batch — which is half of the sixty-second pause he timed.
    #
    # ...UNLESS THIS IS AN --intent ANNOUNCEMENT, which has NOT answered anything (spec 012). It is
    # the supersedable "on it, running the tests" clip — a promise the real reply replaces — so the
    # agent is still holding its turns. Ending the batch here would clear the very flag that makes
    # the agent's NEXT pre-reply check return instantly off-lane, and JJ then hits the block this
    # path exists to prevent: root-caused live 2026-09-11 — he ack'd with --intent while on another
    # lane, the holds flag dropped, and the pre-say watch that followed was misread as a listen and
    # blocked off-lane until he came back. So an intent clip leaves the batch OPEN; only a real
    # reply ends it. (`unanswered_s`/blue-tick below still move — an ack is a spoken sign of life;
    # only the pre-vs-listen signal must not treat it as the answer.)
    if not intent:
        state.lane_holds_turns[lane or state.lanes.default] = False
        state.agent_holds_turns = any(state.lane_holds_turns.values())

    # A VOICE THAT CAN'T LOAD REFUSES HERE, last of the refusals and before anything is dropped or queued
    # (2026-11-09: five clips answered `queued` and died in a background task).
    no_voice = tts.cannot_speak()
    if no_voice:
        return web.json_response({"spoke": False, "code": "tts_unavailable",
                                  "error": f"he did not hear this, the voice can't load: {no_voice}",
                                  "remedy": "the server needs a restart through bin/command-bridge; "
                                            "`command-bridge doctor` shows it under `server_voice`"}, status=503)

    # THE RESET HALF OF `unanswered_s` (spec 013 FR8), and its position is the whole point: it sits
    # AFTER every refusal, so a `say` that was declined does not clear a debt it never paid. A
    # refused agent still owes him an answer, and reporting otherwise would hide exactly the case
    # the number exists to surface.
    _who = lane or state.lanes.default
    state.lane_spoke_at[_who] = time.time()
    # The blue tick (013 FR7): everything this lane had in hand at the moment it answered. Taken
    # from the READ cursor and not from the head of the log — a turn that arrived while the reply
    # was being synthesized has not been answered by it, and claiming otherwise would mark
    # something read that nobody has seen.
    #
    # ⚠ **THE LANE'S OWN CURSOR, NOT THE SESSION'S (spec 026 FR6).** `consumed_cursor` is whatever
    # cursor ANY lane last reported — assigned unconditionally, not even monotonically — so with
    # two agents reading, this tick was claiming that THIS lane had answered up to a point a
    # DIFFERENT lane reached. `lane_consumed` has been per-lane and monotonic since spec 015 and
    # `lane_cursor` was already the reader for it; only this write was still session-wide.
    state.lane_read_through[_who] = state.lane_cursor(_who)

    # `since` is the REFUSAL path's business — its remedy watches from it (see `_unread_refusal`).
    # On a delivered or held clip it is redundant with `cursor`, and the agent acts on `next`, not on
    # it, so it is not carried on the non-refusal responses (JJ, informational-field prune).
    public_unread = {k: v for k, v in unread.items() if k != "since"}
    # THE STALE CLIPS GO BEFORE SYNTHESIS, after every refusal: a refused say drops nothing, and
    # dropping only once the new clip exists would leave the 1-6 s synth window in which he could
    # switch here and hear the very clip the agent has just disowned.
    replaced = (_report_drop(await _retract_held(state, _who, replaces), "replaced")
                if replaces is not None else {})
    # SPEC 069: WHAT THIS CLIP ANSWERS OR SHOWS ON A LEAD LANE, recorded past every refusal against a clip id minted
    # now, and closed only by that clip's uncut played receipt (`_owed_fate`): an answer he never heard is still owed.
    # AN "ABOUT TO" CLIP HOLDS ITS ANSWERS FOR THE LANE'S NEXT RESULT CLIP: refusing the pair cost a re-say each time
    # while he waited. Held past every refusal, so a refused intent holds nothing; the next clip that is not an intent
    # carries them, and they close only when he has heard that clip. Kept in memory: a restart drops the hold, which
    # leaves the items owed, never closed.
    held: dict[str, Any] = {}
    if intent and answers:
        waiting = state.held_answers.setdefault(_who, [])
        waiting += [a for a in answers if a not in waiting]
        held = {"answers_held": list(waiting)}
        answers = []
    elif not intent and _who in state.held_answers:
        waiting = state.held_answers.pop(_who)
        answers = waiting + [a for a in answers if a not in waiting]
    lead = _who in state.liaisons
    owed_clip = _new_clip_id() if lead and (answers or show) else None
    owed_said: dict[str, Any] = dict(held)
    if owed_clip:
        owed_said.update(await asyncio.to_thread(_owed_said, state, _who, owed_clip, answers, show))
    elif answers:
        owed_said["answers_unknown"] = answers   # not a lead lane: nothing is owed here to answer
    if fire_and_forget:
        # Return before synthesis so the agent can acknowledge and keep working in parallel,
        # instead of the user waiting out a TTS round trip before anything else starts.
        # The lane travels on the fire-and-forget path too. `--now` is exactly the path an
        # agent takes when it is in a hurry, which is when it would otherwise talk over him.
        asyncio.get_running_loop().create_task(_speak_reporting(state, text, voice, lane=lane, intent=intent,
                                                                accepted_head=accepted_head, notify=notify,
                                                                show=show, said_at=said_at, clip_id=owed_clip))
        return web.json_response({"queued": True, "async": True, **({"notify": True} if notify else {}),
                                  **replaced, **public_unread, **owed_said,
                                  **(await _owed_block(state, _who, closing=bool(answers)) if lead else {})})

    try:
        result = await _speak(state, text, voice, lane=lane, timings=timings, intent=intent,
                              accepted_head=accepted_head, notify=notify, show=show, said_at=said_at,
                              clip_id=owed_clip)
    except tts.TTSError as exc:
        if owed_clip:
            _owed_fate(state, owed_clip, heard=False)
        return web.json_response({"error": str(exc)}, status=500)
    return web.json_response({**result, **replaced, **public_unread, **owed_said,
                              **(await _owed_block(state, _who, closing=bool(answers)) if lead else {}),
                              "sent_to": _sent_to(state, result)})


def _owed_lane_dir(state: TunnelState, lane: str) -> Path:
    from .canvas import folder as canvas_folder
    from .canvas.server import canvas_root
    return canvas_root(state.session) / canvas_folder.safe_name(lane)


def _owed_said(state: TunnelState, lane: str, clip: str, answers: list[str], show: str | None) -> dict[str, Any]:
    """Record a say that answers or shows on a lead lane (spec 069 FR4); report ids that were not owed there. Off the
    loop: it reads the ledger and the lane folder. A failure is reported, never a refused say."""
    try:
        lane_dir = _owed_lane_dir(state, lane)
        items = owed_mod.owed(state.session, lane, lane_dir)
        unknown = [i for i in answers if i not in owed_mod.open_ids(items)]
        owed_mod.record(state.session, "said", clip=clip, lane=lane, answers=answers,
                        **({"show": show, "sha": owed_mod.frame_sha(lane_dir, show)} if show else {}))
        return {"answers_unknown": unknown} if unknown else {}
    except Exception as exc:  # noqa: BLE001 — the count is a bonus; the clip always goes
        state.fail("owed", f"said: {exc}")
        return {}


async def _owed_block(state: TunnelState, lane: str, closing: bool = False) -> dict[str, Any]:
    """`owed` for a say result from a lead lane (FR5): absent when nothing is owed. Off the loop.

    A `closing` clip (it carries --answers) that leaves other items open also gets `next_not_named`: the oldest one no
    clip is carrying. His words: "I feel like if I don't ask you what's next, you leave me hanging." A warning, never a
    refusal: the tool cannot hear whether the clip already named it."""
    try:
        items = await asyncio.to_thread(owed_mod.owed, state.session, lane, _owed_lane_dir(state, lane))
    except Exception as exc:  # noqa: BLE001
        state.fail("owed", f"count: {exc}")
        return {}
    b = owed_mod.block(items)
    out: dict[str, Any] = {"owed": b} if b else {}
    still_open = [i for i in items if i.get("state") == "open"]
    if closing and still_open:
        out["next_not_named"] = {"item": still_open[0]["id"], "kind": still_open[0]["kind"], "open": len(still_open),
                                 "hint": "bring the next owed item in this clip or the next one, so he is not left "
                                         "asking what is next"}
    return out


def _owed_question(state: TunnelState, turn: dict[str, Any]) -> None:
    """Spec 069 FR3: a turn addressed to a lead lane that asks a question is owed an answer he hears. The turn id only,
    never his words: they stay in the turn log."""
    lane = str(turn.get("lane") or "")
    if not (turn.get("addressed") and lane in state.liaisons and owed_mod.is_question(turn.get("text"))):
        return
    try:
        owed_mod.record(state.session, "question", turn=int(turn["id"]), lane=lane)
    except Exception as exc:  # noqa: BLE001 — never breaks a turn
        state.fail("owed", f"question: {exc}")


def _owed_fate(state: TunnelState, clip: str | None, heard: bool) -> None:
    """A clip that carried owed items ended (spec 069 FR4a): played through closes them, any other end reopens them.
    One small append, and only for a clip the ledger is waiting on."""
    if not clip:
        return
    try:
        if clip in owed_mod.pending_clips(state.session):
            owed_mod.record(state.session, "played" if heard else "unheard", clip=clip)
    except Exception as exc:  # noqa: BLE001 — bookkeeping never breaks a receipt
        state.fail("owed", f"fate: {exc}")


def _sent_to(state: TunnelState, result: Any) -> list[str] | None:
    """Where a delivered clip was SENT: one compact heard_via line per connected socket, since a clip goes to every
    one. Never "played": the app's WebView drops clip audio and one device plays (spec 032), so where it PLAYED is the
    receipt's socket, on the watch's `played[].played_on` (mizar, 2026-11-15). None when it was not delivered (held,
    the orb off, no page); the fire-and-forget path carries none, since nothing was sent when it returns."""
    if not isinstance(result, dict) or result.get("delivered") is False or not result.get("spoke", True):
        return None
    return [line for line in (heard_via_mod.compact(v) for v in _clients_via(state)) if line] or None


async def _speak_reporting(state: TunnelState, text: str, voice: Any, *, lane: str | None = None, **kw: Any) -> None:
    """`_speak` for a `--now` clip, whose caller has already been told `queued`. Its failure used to end
    in an unread task exception, so the agent believed he had heard it. Now it reaches the lane's next
    watch, and wakes one already waiting (`lane_say_failed`). So does a restart that comes before it is whole
    (`saying_now`, `_persist_held`)."""
    who = lane or state.lanes.default
    kw["clip_id"] = kw.get("clip_id") or _new_clip_id()
    state.saying_now[kw["clip_id"]] = {"lane": who, "text": text}
    try:
        await _speak(state, text, voice, lane=lane, **kw)
    except Exception as exc:
        _owed_fate(state, kw.get("clip_id"), heard=False)   # spec 069: never synthesized, so nothing it carried landed
        if not isinstance(exc, tts.TTSError):      # `_speak` has already done both for a TTSError
            state.fail("tts", f"{type(exc).__name__}: {exc}")
            await _set_agent_state(state, "idle", who)
        notice = state.lane_expired.setdefault(who, [])
        notice.append({"text": text, "clip": None, "waited_s": 0.0, "why": "synthesis_failed",
                       "error": str(exc)[:300]})
        del notice[:-config.UNDELIVERED_MAX]
        timing.stamp(state.session, "say_failed", lane=who, error=type(exc).__name__)


def _parse_clip_ids(raw: Any) -> list[str] | str | None | Literal[False]:
    """`replaces`/`clips` from a request: None when absent, "all", a list of ids, or False if malformed.
    A comma-joined string is accepted as well as a list, so the CLI's `a,b` needs no reshaping."""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        return False
    ids = [p.strip() for p in raw if p.strip()]
    if not ids:
        return False
    if "all" in ids:
        return "all" if len(ids) == 1 else False
    return ids


async def _retract_held(state: TunnelState, lane: str, which: list[str] | str) -> dict[str, Any]:
    """Drop clips THIS lane is holding that he has not heard — `which` is a list of ids or "all".

    JJ: *"If I haven't heard it and the agent knows that that turn no longer makes sense,
    they should be able to discard it and send a new one."* Before this only an `--intent` clip could
    go (spec 012); deneb's held "Deneb here, ready" (2026-10-21) would have played before its own demo
    explanation with no way to remove it.

    Only `lane`'s own stores are searched, so an agent cannot drop another lane's clip: an id from
    elsewhere is simply `not_found`. Both places an unheard clip waits are covered — the off-lane hold
    and the undelivered queue (orb closed / no page) — and a dropped clip's phone heads-up is cleared
    (spec 036). The hand and badge move exactly as a superseded intent's do."""
    want_all = which == "all"
    wanted = set() if want_all else set(which)

    def hit(c: dict) -> bool:
        return want_all or (c.get("header") or {}).get("id") in wanted

    held = state.lane_held.get(lane, [])
    gone = [c for c in held if hit(c)]
    if gone:
        kept = [c for c in held if not hit(c)]
        if kept:
            state.lane_held[lane] = kept
        else:
            state.lane_held.pop(lane, None)
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(kept),
                                      "split": state.lane_split_for(lane)})
    default = state.lanes.default
    undelivered = [c for c in state.undelivered
                   if str(c.get("lane") or default) == lane
                   and (c.get("session") or state.session) == state.session and hit(c)]
    if undelivered:
        state.undelivered = [c for c in state.undelivered if not any(c is u for u in undelivered)]
    dropped = [str((c.get("header") or {}).get("id")) for c in gone + undelivered]
    if dropped:
        timing.stamp(state.session, "clip_retracted", lane=lane, clips=dropped)
        for cid in dropped:
            _owed_fate(state, cid, heard=False)
        try:
            # every notice is resolved, so the list is built before `any` (a generator would stop at the first)
            resolved = [notices.resolve(state.session, cid) for cid in dropped]
            if any(resolved):
                _notices_changed(state)
        except OSError:
            pass
    missing = [] if want_all else [i for i in which if i not in dropped]
    # Too late to drop: already sent to his speaker, or heard. Anything else was never this lane's
    # unheard clip (another lane's, expired, or a typo).
    out_of_reach = {(c.get("header") or {}).get("id") for c in state.lane_inflight.get(lane, [])}
    out_of_reach |= {r.get("id") for r in state.recent_spoken if r.get("played_at")}
    return {"dropped": dropped,
            "already_played": [i for i in missing if i in out_of_reach],
            "not_found": [i for i in missing if i not in out_of_reach],
            "held": [str((c.get("header") or {}).get("id")) for c in state.lane_held.get(lane, [])]}


def _report_drop(r: dict[str, Any], key: str) -> dict[str, Any]:
    """`_retract_held`'s result as response fields: the dropped ids under `key`, the misses only
    when there are any."""
    return {key: r["dropped"],
            **{k: r[k] for k in ("already_played", "not_found") if r[k]}}


async def handle_retract(request: web.Request) -> web.Response:
    """`retract`: `say --replaces` without a new clip — drop this lane's held, unheard clips."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    which = _parse_clip_ids((body or {}).get("clips"))
    if not which:
        return web.json_response({"error": "name the clips to retract: clip ids, or all",
                                  "code": "bad_request",
                                  "remedy": "command-bridge retract --lane <yours> <clip-id>|all"},
                                 status=400)
    lane = (body or {}).get("lane") or None
    if lane is None and len(state.lanes.names) > 1:
        # Same rule as `say` (spec 013 FR1): with several agents the tool cannot tell whose clips.
        return web.json_response({"error": "refusing to retract without a lane: several agents "
                                           "share this session", "code": "no_lane",
                                  "remedy": "command-bridge retract --lane <yours> <clip-id>|all",
                                  "lanes": list(state.lanes.names)}, status=400)
    # A lane that has LEFT the room may still hold clips (2026-10-29: nova's, from the morning, kept a
    # raised hand nobody could lower): those can be dropped too, so a known lane or one with clips held.
    if lane is not None and (not isinstance(lane, str)
                             or not (state.lanes.knows(lane) or state.lane_held.get(lane))):
        return web.json_response({"error": f"no lane named '{lane}'", "code": "unknown_lane",
                                  "remedy": "command-bridge lane list",
                                  "lanes": list(state.lanes.names)}, status=400)
    r = await _retract_held(state, lane or state.lanes.default, which)
    return web.json_response({**_report_drop(r, "retracted"), "held": r["held"]})


def _held_list(state: TunnelState, lane: str) -> list[dict[str, Any]]:
    """EVERY clip of this lane that he has not heard yet, oldest first, with its words, where it waits and how old it
    is: what `held` and a demotion report show.

    🔴 **ALL THREE PLACES A CLIP WAITS, not only the off-lane hold.** magnus read `held` as []
    while five of his clips sat in the undelivered queue (said while the orb was off) and then played over JJ. So:
    `held` (off-lane, raised as a hand), `undelivered` (no page, or the orb off: plays on the next open or reconnect),
    and `sent` (on its way to his speaker, no receipt yet; `playing` marks the one on the speaker). The first two can
    be retracted; a `sent` one is out of reach (`retract` names it `already_played`)."""
    now = time.time()
    playing = state.playing_clip
    default = state.lanes.default
    rows: list[tuple[float, str, dict]] = []
    for c in state.lane_held.get(lane, []):
        rows.append((c.get("at") or 0, "held", c))
    for c in state.undelivered:
        if str(c.get("lane") or default) == lane and (c.get("session") or state.session) == state.session:
            rows.append((c.get("at") or 0, "undelivered", c))
    for c in state.lane_inflight.get(lane, []):
        rows.append((c.get("at") or 0, "sent", c))
    out = []
    for at, where, c in sorted(rows, key=lambda r: r[0] if isinstance(r[0], (int, float)) else 0):
        h = c.get("header") or {}
        cid = str(h.get("id"))
        row = {"id": cid, "text": h.get("text"), "intent": bool(h.get("intent")), "where": where,
               "at": (_dt.datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds")
                      if isinstance(at, (int, float)) and at else at),
               "age_s": round(now - at, 1) if isinstance(at, (int, float)) and at else None}
        if where == "sent" and cid == playing:
            row["playing"] = True
        out.append(row)
    return out


async def handle_held(request: web.Request) -> web.Response:
    """`GET /held?lane=<lane>`: that lane's unheard clips with their words, read-only (2026-10-29). JJ,
    on demoting a lead with clips held: "Have them dropped, but first understand what [it] was
    trying to say." Any lane may be read; only the owner can `retract` them."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    lane = request.query.get("lane") or ""
    if not state.lanes.knows(lane):
        return web.json_response({"error": f"no lane named '{lane}'", "code": "unknown_lane",
                                  "remedy": "command-bridge lane list", "lanes": list(state.lanes.names)},
                                 status=400)
    held = _held_list(state, lane)
    return web.json_response({"lane": lane, "held": held,
                              **({"remedy": f"command-bridge retract --lane {lane} all"} if held else {})})


# --- the clip queue: reminders, release and edit (JJ) -------------------------------
# *"you just don't queue them and they play in order, but you get the ability to review them and edit them"* · *"I don't
# want a expiration. I want you To you know get a reminder and have the ability to edit the queueed up turns."* Nothing
# is dropped by age or count (`_prune_lane_held`); the agent is reminded, and removes, edits or releases.


def _waiting_rows(state: TunnelState, lane: str) -> list[dict[str, Any]]:
    """`held` rows for the clips an agent can still change: everything but what is already on its way to him."""
    return [r for r in _held_list(state, lane) if r.get("where") != "sent"]


def _clip_reminder(state: TunnelState, lane: str, why: str) -> bool:
    """Queue one `clips_waiting` alert for `lane`, replacing any it has not taken yet (only the newest list matters).
    False when nothing of the lane is waiting."""
    rows = _waiting_rows(state, lane)
    if not rows:
        return False
    now = time.time()
    q = state.lane_alerts.get(lane)
    if q:
        q[:] = [a for a in q if a.get("kind") != "clips_waiting"]
    queue_alerts(state, [alerts_mod.clips_waiting(lane, rows, why, now, config.UNDELIVERED_MAX)])
    state.clip_reminded[lane] = now
    state.clip_reminded_ids[lane] = _waiting_ids(state, lane)
    timing.stamp(state.session, "clips_reminded", lane=lane, why=why, count=len(rows),
                 ids=[r.get("id") for r in rows])
    return True


def _waiting_ids(state: TunnelState, lane: str) -> frozenset[str]:
    """The ids of everything of `lane` still waiting for him: the reminder's episode."""
    return frozenset(str(r.get("id") or "") for r in _waiting_rows(state, lane))


def _reminders_due(state: TunnelState, now: float) -> list[str]:
    """The lanes owed a reminder: something of theirs has waited at least `clip_remind_s`, they were not reminded
    within it, and something waits that was not in the set they were last reminded of. ONE REMINDER PER EPISODE
    (magnus): an unchanged hold re-alerted every 10 min, 6 times over an hour on one clip with the
    orb off, and each wakes the agent for a full-context turn. A NEW clip, or his coming back (`_forget_reminded`),
    starts a new episode; a clip leaving the hold (played, retracted) does not (magnus: "Yes to added-only:
    a new clip in the held set or his return re-fires; a removal does not."). A lane with nothing waiting is
    forgotten, so its next wait starts fresh.

    🔴 **WHILE HE IS AWAY IT REPEATS** (no page, or the orb off), so what plays when he is back is still true. Every `clip_remind_s` for an hour from the newest clip, then every `clip_remind_late_s`; a
    new clip starts the hour over. With him here, on another lane, it is once per episode as above."""
    every = config.clip_remind_s()
    away = not state.channel_open or not _listening(state)
    default = state.lanes.default
    lanes = {ln for ln, clips in state.lane_held.items() if clips}
    lanes |= {str(c.get("lane") or default) for c in state.undelivered
              if (c.get("session") or state.session) == state.session}
    for ln in list(state.clip_reminded):
        if ln not in lanes:
            state.clip_reminded.pop(ln, None)
    for ln in list(state.clip_reminded_ids):
        if ln not in lanes:
            state.clip_reminded_ids.pop(ln, None)
    due = []
    for ln in sorted(lanes):
        ats = [float(a) for c in _lane_waiting_clips(state, ln) if isinstance(a := c.get("at"), (int, float))]
        oldest = now - min(ats) if ats else 0.0
        added = _waiting_ids(state, ln) - state.clip_reminded_ids.get(ln, frozenset())
        if not ats or oldest < every:
            continue
        last = state.clip_reminded.get(ln, 0.0)
        again = every if last - max(ats) < config.CLIP_REMIND_OFTEN_S else config.clip_remind_late_s()
        if now - last >= (every if added else again) and (added or away):
            due.append(ln)
    return due


def _forget_reminded(state: TunnelState) -> None:
    """He is back (the channel reopened): every lane's next reminder is a new episode. Not on a new SOCKET alone: the
    phone reconnects often on a weak network, and each one would re-fire the reminder this exists to stop."""
    state.clip_reminded_ids.clear()


async def _clip_reminder_loop(app: web.Application) -> None:
    """Every CLIP_REMIND_TICK_S, over every session: remind each lane whose clips have waited `clip_remind_s`."""
    base: TunnelState = app["state"]
    while True:
        await asyncio.sleep(config.CLIP_REMIND_TICK_S)
        for st in list(base.hub.sessions.values()):
            try:
                for ln in _reminders_due(st, time.time()):
                    _clip_reminder(st, ln, "reminder")
            except Exception as exc:  # noqa: BLE001 — a bad pass must not end the loop
                st.fail("transport", f"clip reminder failed: {exc}")


async def _start_clip_reminders(app: web.Application) -> None:
    if app.get("port") is not None:      # a real serve only, like the other loops
        app["clip_reminder_task"] = asyncio.create_task(_clip_reminder_loop(app))


async def _stop_clip_reminders(app: web.Application) -> None:
    task = app.get("clip_reminder_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _lane_waiting_clips(state: TunnelState, lane: str) -> list[dict]:
    """The clip records of `lane` an agent can still change: its hold, and this session's undelivered queue."""
    default = state.lanes.default
    return list(state.lane_held.get(lane, [])) + [
        c for c in state.undelivered
        if str(c.get("lane") or default) == lane and (c.get("session") or state.session) == state.session]


def _out_of_reach(state: TunnelState, lane: str) -> set:
    ids = {(c.get("header") or {}).get("id") for c in state.lane_inflight.get(lane, [])}
    return ids | {r.get("id") for r in state.recent_spoken if r.get("played_at")}


async def _lane_body(request: web.Request, state: TunnelState, verb: str) -> tuple[dict, str] | web.Response:
    """The JSON body and the lane of a `release` / `edit` call, or the refusal: the same lane rules as `retract`."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    body = body if isinstance(body, dict) else {}
    lane = body.get("lane") or None
    if lane is None and len(state.lanes.names) > 1:
        return web.json_response({"error": f"refusing to {verb} without a lane: several agents share this session",
                                  "code": "no_lane", "remedy": f"command-bridge {verb} --lane <yours> …",
                                  "lanes": list(state.lanes.names)}, status=400)
    if lane is not None and (not isinstance(lane, str)
                             or not (state.lanes.knows(lane) or state.lane_held.get(lane))):
        return web.json_response({"error": f"no lane named '{lane}'", "code": "unknown_lane",
                                  "remedy": "command-bridge lane list", "lanes": list(state.lanes.names)}, status=400)
    return body, (lane or state.lanes.default)


async def handle_release(request: web.Request) -> web.Response:
    """`release`: play what YOUR lane holds for him now, one at a time, instead of after his next turn, as when he
    talked over one. (His coming back plays them all without it: `_flush_undelivered`.) On his lane they start
    as soon as nothing blocks (he is talking, muted, the orb off); off his lane they play when he comes to it, as ever."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    got = await _lane_body(request, state, "release")
    if isinstance(got, web.Response):
        return got
    _body, lane = got
    held = list(state.lane_held.get(lane, []))     # a copy: the release below takes the first off the hold
    for c in held:
        c["chain"] = True
    sent = await _release_next(state, "release") if held and lane == state.lanes.current else 0
    waiting = sum(1 for c in state.undelivered
                  if str(c.get("lane") or state.lanes.default) == lane
                  and (c.get("session") or state.session) == state.session)
    if held:
        timing.stamp(state.session, "clips_released", lane=lane, count=len(held), sent=sent)
    out: dict[str, Any] = {"released": [str((c.get("header") or {}).get("id")) for c in held], "playing": bool(sent)}
    if held and not sent:
        out["plays"] = ("when he comes to your lane" if lane != state.lanes.current
                        else "as soon as he stops talking, is unmuted, the orb is on and nothing else is playing")
    if waiting:
        out["undelivered"] = waiting          # orb off or no page: they play, one at a time, when he is back
    return web.json_response({**out, "held": _held_list(state, lane)})


async def handle_edit(request: web.Request) -> web.Response:
    """`edit`: new words for a clip of YOUR lane he has not heard, keeping its place in the queue, its id and its frame
    (JJ: *"the ability to review them and edit them"*). Re-synthesized here; if the clip goes out
    while that runs, nothing is changed and the answer says it played."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    got = await _lane_body(request, state, "edit")
    if isinstance(got, web.Response):
        return got
    body, lane = got
    cid, text = body.get("clip"), body.get("text")
    if not isinstance(cid, str) or not cid or not isinstance(text, str) or not text.strip():
        return web.json_response({"error": "name one clip and give its new words", "code": "bad_request",
                                  "remedy": "command-bridge edit --lane <yours> <clip-id> \"new words\""}, status=400)
    if vision_mod.speaks_consent(text):
        return web.json_response({"error": "this clip speaks a screen-consent phrase", "code": "consent_phrase",
                                  "remedy": "describe it without saying it whole"}, status=400)

    def find() -> dict | None:
        return next((c for c in _lane_waiting_clips(state, lane) if (c.get("header") or {}).get("id") == cid), None)

    if find() is None:
        code = "already_played" if cid in _out_of_reach(state, lane) else "not_found"
        return web.json_response({"error": f"clip {cid} is not waiting on your lane", "code": code,
                                  "remedy": f"command-bridge held --lane {lane}"}, status=409)
    voice = ((find() or {}).get("header") or {}).get("voice")   # a Spanish clip is edited in Spanish
    try:
        pcm, rate = await _render_whole((1, 0), text, voice, state.speech_speed, state.sentence_pause)
    except tts.TTSError as exc:
        return web.json_response({"error": str(exc), "code": "tts"}, status=500)
    clip = find()                              # again: it may have gone out while the new words were synthesized
    if clip is None:
        return web.json_response({"error": f"clip {cid} went out before the edit was ready", "code": "already_played",
                                  "remedy": f"command-bridge held --lane {lane}"}, status=409)
    header = clip.setdefault("header", {})
    old = header.get("text")
    header.update(text=text, sample_rate=rate, bytes=len(pcm))
    clip["pcm"] = pcm
    if cid in state.clip_text:
        state.clip_text[cid] = text
    for r in state.recent_spoken:              # the echo guard compares his speech with what will play
        if r.get("id") == cid:
            r["text"] = text
    timing.stamp(state.session, "clip_edited", lane=lane, clip=cid, chars=len(text), was_chars=len(old or ""))
    return web.json_response({"edited": cid, "held": _held_list(state, lane)})


def record_spoken(session: str, clip_id: str, text: str, held_for: float, voice: str | None = None) -> str:
    """Stamp the clip AND the string the engine was actually handed (spec 008, FR4b).

    **A transform nobody can inspect is a transform nobody can debug**, and a clip that has
    already gone out cannot be re-derived from the reply text alone once the rules change. So the
    normalised form is written down beside the clip id at the moment it is spoken, which is the
    only moment both facts exist together.

    This is the AFTER-THE-FACT half. It can only be read back through a session that ran, so it
    is deliberately not the whole answer: `command-bridge pronounce` is the ahead-of-time half and
    needs no server at all. Both call `speech.normalize_for_speech`, so neither can drift from
    what synthesis actually used.

    A separate function rather than an inline `timing.stamp` because it is the one part of FR4b
    that can be verified without a running server — call it, then read the timing log.
    """
    normalized = speech.normalize_for_speech(
        text, config.speech_lang(voice) if config.tts_backend().lower() == "kokoro" else "en")
    timing.stamp(session, "spoken", clip=clip_id, held_for=round(held_for, 1),
                 normalized=normalized)
    return normalized


class _SynthGate:
    """Serialize TTS synthesis to ONE at a time, in PRIORITY order (JJ, dev.jsonl turn
    6259: *"I think the TTS queue should be next … only one TTS is running at a time. And the agent
    that has [the] live [lane] gets priority … Regular turns get priority over intent turns."*).

    Concurrent kokoro synthesis across lanes was the measured CPU spike (six agents synthesizing at
    once on the CPU); serializing it makes the agent he is TALKING TO synthesize first and lets
    background agents wait their turn instead of all fighting for the cores. The priority is a tuple,
    lower first: `(0 if live else 1, 1 if intent else 0)` — so live+regular beats live+intent beats
    off+regular beats off+intent, and arrival order (a monotonic seq) breaks ties FIFO.

    **Why a heap of futures and not an `asyncio.Lock`:** a Lock hands the baton FIFO, which cannot
    prefer the live lane over a background agent that happened to ask first. Each waiter parks on its
    own future in a min-heap keyed by (priority, seq); whoever finishes a synth wakes the current
    highest-priority waiter. The seq keeps the heap total-ordered so two tied priorities never
    compare their futures (futures aren't orderable).
    """

    def __init__(self) -> None:
        self._busy = False
        self._waiters: list = []      # min-heap of (priority, seq, future)
        self._seq = 0
        self._kept: list = []         # the `_Kept` replies still rendering: nothing worse starts between their pieces
        self._lock = asyncio.Lock()   # guards _busy/_waiters only — held for microseconds, never over a synth

    def keep(self, priority) -> _Kept:
        """Keep a streamed reply's place between its pieces, until `drop()`.

        Without it the finishing piece hands the slot to whoever waits, which is another lane's clip whenever the
        reply's next piece is not queued yet, and he hears a hole between two sentences. Other lanes wait for the
        reply's RENDERING, never for its playback.

        Only the lane half of the priority counts. A live intent streaming under the clip lock must still get its
        pieces when a live reply arrives and keeps its place behind it, or each waits on the other for good."""
        kept = _Kept(self, priority)
        self._kept.append(kept)
        return kept

    def _allowed(self, priority) -> bool:
        return all(priority[0] <= k.priority[0] for k in self._kept)

    def _wake(self) -> None:
        """Hand a free slot to the best waiter allowed to run. No await in here, so nothing interleaves with it."""
        while not self._busy and self._waiters and self._allowed(self._waiters[0][0]):
            _, _, nxt = heapq.heappop(self._waiters)
            if not nxt.done():                # a cancelled waiter is skipped, never given the slot
                self._busy = True
                nxt.set_result(None)

    async def run(self, priority, fn):
        loop = asyncio.get_running_loop()
        fut = None
        async with self._lock:
            if not self._busy and self._allowed(priority):
                self._busy = True          # take the slot directly — nothing is synthesizing
            else:
                fut = loop.create_future()
                self._seq += 1
                heapq.heappush(self._waiters, (priority, self._seq, fut))
        if fut is not None:
            await fut                        # our turn, handed to us by the finishing synth
        try:
            return await loop.run_in_executor(None, fn)
        finally:
            async with self._lock:
                self._busy = False
                self._wake()                  # hand the baton to the highest-priority waiter, if one may run


class _Kept:
    """One streamed reply's place in the gate (`_SynthGate.keep`). `drop` may be called any number of times."""

    def __init__(self, gate: _SynthGate, priority) -> None:
        self._gate, self.priority = gate, priority

    def drop(self) -> None:
        if self in self._gate._kept:
            self._gate._kept.remove(self)
            self._gate._wake()


# ONE gate for the whole server, so every lane's synthesis shares the single ordering (module-level,
# like the resident TTS engine it fronts).
_SYNTH_GATE = _SynthGate()

# The rest of a clip he cut off, behind everything anyone is waiting to hear (`_finish_cut`).
_CUT_PRIORITY = (2, 0)


async def _render_whole(priority, text: str, voice: str | None, speed: float, pause: float) -> tuple[bytes, int]:
    """A whole clip for a hold, rendered piece by piece so the live lane goes first between the pieces. In one call it
    held the gate for its full length, and a reply streaming to him fell silent for 2 to 4 s until it was done."""
    if not config.tts_stream():
        return await _SYNTH_GATE.run(priority, lambda: tts.synthesize(text, voice=voice, speed=speed, pause=pause))
    stream = tts.synthesize_stream(text, voice=voice, speed=speed, pause=pause)
    parts, rate = [], 0
    while True:
        nxt = await _SYNTH_GATE.run(priority, lambda: next(stream, None))
        if nxt is None:
            break
        parts.append(nxt[0])
        rate = nxt[1]
    if not parts:
        raise tts.TTSError("nothing to speak")
    return b"".join(parts), rate


async def _speak(state: TunnelState, text: str, voice: str | None,
                 lane: str | None = None, timings: bool = False,
                 intent: bool = False, accepted_head: int | None = None,
                 notify: bool = False, show: str | None = None,
                 said_at: float | None = None, clip_id: str | None = None) -> dict[str, Any]:
    """`_speak_now`, counted in `state.synth_inflight` so a graceful shutdown can wait for it.

    🔴 A restart used to kill a clip mid-synthesis (2026-09-30): dexter's "shipped and live" was
    acknowledged to it as queued (`say` returns before synthesis) and then died with the old process,
    so he never heard that the site was deployed. The count is what `handle_shutdown` drains on."""
    state.synth_inflight += 1
    clip_id = clip_id or _new_clip_id()
    kept: list[_Kept] = []          # a streamed clip's place in the gate, given up here whatever way it ends
    try:
        return await _speak_now(state, text, voice, lane=lane, timings=timings, intent=intent,
                                accepted_head=accepted_head, notify=notify, show=show, said_at=said_at,
                                clip_id=clip_id, kept=kept)
    finally:
        for k in kept:
            k.drop()
        _made_whole(state, clip_id)
        state.synth_inflight -= 1


def _made_whole(state: TunnelState, clip_id: str) -> None:
    """This reply is whole and out, or its sender is done with it: a restart keeps it like any clip."""
    state.half_made.discard(clip_id)
    state.saying_now.pop(clip_id, None)


def _new_clip_id() -> str:
    """UNIQUE, not just a timestamp. Two replies synthesized inside the same millisecond (a fast backend, two lanes at
    once) used to get the SAME id, and everything keyed on it — the playing-clip filter, `played` receipts, clip_owner —
    then treated two clips as one: a barge dropped the queued reply along with the one on the speaker."""
    return f"clip-{int(time.time() * 1000)}-{next(_CLIP_SEQ)}"


def _cpu_mark() -> tuple[float, float, float, float] | None:
    """(wall, this process's CPU s, the machine's busy CPU s, its total CPU s) now, for `_cpu_since`. None when the
    machine's counters can't be read: the stamp then carries nothing more."""
    try:
        import psutil
        t = os.times()
        m = psutil.cpu_times()
        total = sum(m)
        return time.perf_counter(), t.user + t.system, total - m.idle, total
    except Exception:  # noqa: BLE001 — a diagnostic must never fail a clip
        return None


def _cpu_since(mark: tuple[float, float, float, float] | None) -> dict[str, Any]:
    """`synth_s` (the wall time from the mark: the synth queue's wait and the synthesis), and over it `proc_cpu_pct`
    (this server, of one core) and `sys_cpu_pct` (the whole machine, of all cores). A slow first piece on an idle
    machine is the voice; one beside a busy machine is the machine. Numbers only; {} with no mark."""
    if mark is None:
        return {}
    now = _cpu_mark()
    if now is None:
        return {}
    wall = now[0] - mark[0]
    # TOO SHORT A WINDOW READS AS NOTHING, NEVER AS ZERO: Windows moves its CPU counters in 15.6 ms ticks, so over a
    # few ms neither has moved and an idle reading would be made up. The keys are always there; null = too short.
    long_enough = wall >= CPU_WINDOW_MIN_S
    span = now[3] - mark[3]
    return {"synth_s": round(wall, 3),
            "proc_cpu_pct": round(100 * (now[1] - mark[1]) / wall, 1) if long_enough else None,
            "sys_cpu_pct": round(100 * (now[2] - mark[2]) / span, 1) if long_enough and span > 0 else None}


CPU_WINDOW_MIN_S = 0.05
"""The shortest synth window `_cpu_since` reads load over: about three ticks of the Windows CPU counters (15.6 ms)."""


async def _speak_now(state: TunnelState, text: str, voice: str | None,
                     lane: str | None = None, timings: bool = False,
                     intent: bool = False, accepted_head: int | None = None,
                     notify: bool = False, show: str | None = None,
                     said_at: float | None = None, clip_id: str | None = None,
                     kept: list | None = None) -> dict[str, Any]:
    """Synthesize, hold if the speaker is mid-sentence, then push the audio.

    Shared by the blocking and fire-and-forget paths so the interruption guard cannot be
    bypassed by choosing the async one.
    """
    # THE LANE RIDES EVERY STAMP THAT HAS ONE (spec 018 FR5). Without it the timing log cannot
    # tell two agents apart, which is why the sixty-second pause had to be found by reading source
    # rather than by reading the log JJ already had.
    timing.stamp(state.session, "say_requested", chars=len(text),
                 lane=lane or state.lanes.current)
    # 🔴 THE CLIP'S OWN LANE OWNS EVERY STAGE OF IT (spec 016 FR3), resolved ONCE here and never
    # re-read. Synthesis, the hold, playback and the closing idle are one flow that spans seconds
    # of real time, and he can move the conversation at any point inside it. Re-deriving the owner
    # at each step would say a different agent is talking than the one whose words are playing.
    owner = lane or state.lanes.current
    # SPEC 059 FR2: A SESSION HE IS NOT IN IS OFF-LANE FOR EVERY LANE. Its clip takes the existing
    # held path — counted on the owner lane's hand in THAT session — and plays when the session is
    # active and he is on the lane. Resolved once, like `owner`.
    elsewhere = not getattr(state, "is_active", True)
    await _set_agent_state(state, "synthesizing", owner)
    try:
        # `synthesize_timed` is reached only when the schedule was actually asked for: it needs the
        # whole clip in one call. Every other clip renders piece by piece.
        def _synth():
            return tts.synthesize_timed(
                text, voice=voice, speed=state.speech_speed,
                pause=state.sentence_pause, timings=True)

        # SERIALIZED + PRIORITISED (JJ): one synth at a time, live lane first, regular
        # before intent — see `_SynthGate`. `owner` is this clip's lane, resolved above; the live
        # lane is whoever he is talking to right now.
        synth_priority = (0 if owner == state.lanes.current and not elsewhere else 1,
                          1 if intent else 0)
        # 🎯 STREAMED WHEN HE WILL HEAR IT NOW (JJ: "better improvements over the whole
        # chain. End to end."). The whole clip used to wait on its LAST piece — 1-6 s — before he
        # heard its first, which alone takes ~0.2 s. A clip for the live lane synthesizes its first
        # piece, takes the hold, and then plays while the rest renders (`_send_streamed`). A clip
        # that will be HELD (off-lane) gains nothing from streaming, and `--timings` needs the
        # whole schedule, so both keep the one-shot path below unchanged.
        stream = None
        cpu_mark = _cpu_mark()      # the synth's own time and the machine's load beside it, on `synthesized`
        if config.tts_stream() and not timings and not elsewhere and _listening(state) and all(
                c in state.stream_clients for c in _listening(state)) and not (
                bool(lane) and lane != state.lanes.current and lane != lanes_mod.BROADCAST):
            gen = tts.synthesize_stream(text, voice=voice, speed=state.speech_speed,
                                        pause=state.sentence_pause)
            stream = gen
            # 🔴 WHATEVER STREAMS RENDERS AS LIVE. It holds the clip lock while it does, so a clip to everyone, whose
            # lane is not the live one, would starve behind a live reply that keeps the gate and waits for that lock.
            synth_priority = (0, synth_priority[1])
            if kept is not None:
                kept.append(_SYNTH_GATE.keep(synth_priority))
            first = await _SYNTH_GATE.run(synth_priority, lambda: next(gen, None))
            if first is None:
                raise tts.TTSError("nothing to speak")
            pcm, rate = first
            schedule = None
        elif timings:
            pcm, rate, schedule = await _SYNTH_GATE.run(synth_priority, _synth)
        else:
            pcm, rate = await _render_whole(synth_priority, text, voice, state.speech_speed, state.sentence_pause)
            schedule = None
    except tts.TTSError as exc:
        # `tts`, so that "SAPI produced no audio" survives a later voiceprint or capture error.
        # It did not, on 2026-08-10, and the person debugging TTS spent twenty-five minutes
        # reading an accurate message about an optional subsystem nobody had asked about.
        state.fail("tts", str(exc))
        # THE OWNER IS RELEASED ON THE FAILURE PATH TOO (016 FR2). A stage that opens and never
        # closes strands its lane exactly as a mis-attributed close does, and this is the one exit
        # from `_speak` that skips playback entirely.
        await _set_agent_state(state, "idle", owner)
        raise

    # On a streamed clip this is its FIRST piece — the moment playback can begin — and `audio_s` is
    # that piece's length; `synthesized_all` marks the last one.
    timing.stamp(state.session, "synthesized", audio_s=round(len(pcm) / 2 / rate, 2),
                 lane=owner, **({"streamed": True} if stream is not None else {}), **_cpu_since(cpu_mark))
    # A sound when THIS reply has finished synthesizing (JJ). Fired on EVERY lane, NOT
    # gated to the live one: that is the point he clarified — from another lane he wants to hear
    # that an agent has a reply ready. On his live lane the reply plays right after (that is the
    # done signal); OFF his lane the reply is HELD, so this cue is the only audible "a reply is
    # waiting on that lane."
    await _push_cue(state, "synthesized", lane=owner)
    # Minted at acceptance when the say carries owed items (spec 069), so the ledger names the clip before it exists.
    clip_id = clip_id or _new_clip_id()
    # A HEADS-UP, NOT THE MESSAGE (spec 036). The clip below is held or played exactly as any other;
    # the notice only tells his phone it exists, and its `played` receipt resolves the notice.
    if notify:
        try:
            notices.add(state.session, clip_id, owner, text)
            _notices_changed(state)
        except OSError as exc:   # a heads-up must never cost him the clip
            state.fail("notify", str(exc))

    # Do not talk over the speaker. Synthesis is done, but if they are mid-utterance, hold the
    # audio until they finish. Live, 2026-07-29: a batch of voice auditions cut across him
    # mid-sentence, which is the difference between a conversation and a machine that shouts.
    # Bounded so a stuck VAD can never silence the agent permanently.
    waited = 0.0
    announced = False
    # A muted microphone cannot be mid-sentence. Without this the hold ran anyway: muting stops
    # frames arriving, so nothing ever closes the utterance and `speech_active` stays stuck true
    # from the last frame before the mute — the agent then announces it is waiting for someone to
    # finish speaking who has physically switched their microphone off. Live, 2026-08-01:
    # "whenever I mute, you say that you're listening and you're waiting for me to finish, but
    # I'm muted."
    # Since 2026-11-06 the answer is `state.reply_held()`: this, confirmed by a voice check, so the
    # segmenter's energy no longer holds a clip either (see its docstring).
    # THE SEGMENTER HOLDS THE CLIP, NOT THE MICROPHONE LEVEL. `state.talking(amplitude=False)`
    # drops `user_speaking` in this loop: it is the client's raw microphone level and rises on any
    # room sound, and holding a FINISHED clip on it made him wait out noise for whatever he wanted
    # to hear — live 2026-09-04, *"are we just checking amplitude?"*, and *"I'm sitting here waiting
    # for the agent to say whatever it needs to say."* `speech_active` (energy above an ADAPTIVE
    # noise floor) and `speech_pending` still hold it, so real speech is never talked over; the
    # sub-second the segmenter lags his first syllable is covered by BARGE-IN, which cuts the clip
    # on his voiceprint. The CLI's pre-say check took the same narrowing first; this is its other
    # half, because `--now` runs THIS loop in a background task, so noise held the audible clip even
    # when the agent did not block. Everywhere else `talking()` keeps amplitude: the lane-latch and
    # `status` want the earliest possible warning, and a moment's over-hold there costs nothing.
    #
    # STILL ONE PLACE, ONE ANSWER: it goes through `state.reply_held()` rather than re-deriving the
    # test inline. Two copies once existed — this one, which knew about mute, and `status`, which
    # did not — so the CLI carried a caveat telling every reader to apply the exception by hand. It
    # picks up `speech_pending` too: an utterance closed and still in transcription is speech nobody
    # has heard, unless it never held a voice.
    # ONLY THE LANE HE IS TALKING TO WAITS FOR HIM (JJ: "that doesn't make sense for all
    # agents. Of course, it makes sense for the agent I am speaking to … Dexter has shown waiting
    # multiple times because I have been speaking with you"). A clip for any other lane is HELD for his
    # switch-back below, never played now, so there is nothing to talk over: it skips the hold, is
    # stored ready, and its card does not sit on "waiting".
    off_lane_clip = owner != state.lanes.current or elsewhere
    # 🔴 THE CAP WAS 15 s AND IT RELEASED INTO HIM (spec 028 FR3). Five of seven held clips measured
    # 10-05 → 10-08 went out at exactly 15.1 s while his utterance was still running, and his voice cut
    # each one within 1.4 s. A long turn is not a stuck VAD; the bound is now `SPEAK_HOLD_MAX_S`, and
    # reaching it while he is still talking DROPS the clip below instead of playing it.
    while not off_lane_clip and waited < config.SPEAK_HOLD_MAX_S and not state.muted:
        # A barge holds this reply too, not only the speech detector: the barge can fire before the detector opens,
        # and a brand-new reply then played over him (magnus, 2026-11-17 18:49; bounded by `_barge_holds`).
        if state.reply_held() or _barge_holds(state):
            if not announced:
                for k in kept or []:       # he is talking, for who knows how long: other lanes may render meanwhile
                    k.drop()
                await _set_agent_state(state, "waiting", owner)
                announced = True
                # WHICH SIGNAL HELD IT (JJ, from the car: "I distinctly remember seeing two
                # episodes of Waiting after I saw a synthesization happen … I feel like we're missing
                # logging"). The hold set "waiting" and left no trace, so road noise read as speech
                # could not be told from him talking.
                timing.stamp(state.session, "speech_hold", clip=clip_id, lane=owner,
                             speech_active=bool(state.buffer.speech_active),
                             utterance_open=bool(state.buffer.utterance_open),
                             speech_pending=state.speech_pending,
                             user_speaking=bool(state.user_speaking),
                             voice=state.voice_check.verdict(state.buffer))
            await asyncio.sleep(0.1)
            waited += 0.1
            continue
        # Quiet — but a pause longer than END_OF_UTTERANCE_MS closes the turn, so "thinking"
        # and "finished" look identical from here. Wait a beat and re-check before committing.
        # 🔴 THE BEAT IS MEASURED FROM HIS LAST SPEECH, NOT FROM NOW (JJ: "I don't want
        # to have a deliberate pause"). A reply is ready seconds after his turn closed, so he has
        # almost always been quiet far longer than the grace already; a fresh 0.8 s wait on every
        # clip was pure added latency. Only the part of the grace he has NOT yet been silent for
        # is waited, which still protects a mid-sentence pause from being talked over.
        quiet_for = (time.monotonic() - state.last_speech_at) if state.last_speech_at else None
        # No speech ever seen (no audio yet, or a test driving the flags directly): the full wait.
        grace = 0.0 if quiet_for is None else min(config.SPEAK_GRACE_S, quiet_for)
        while grace < config.SPEAK_GRACE_S:
            await asyncio.sleep(0.1)
            grace += 0.1
            waited += 0.1
            if state.reply_held() or _barge_holds(state):
                break
        if not (state.reply_held() or _barge_holds(state)):
            break
    if announced:
        timing.stamp(state.session, "speech_hold_end", clip=clip_id, lane=owner,
                     held_s=round(waited, 1), muted=state.muted)
        if stream is not None and kept is not None:
            kept.append(_SYNTH_GATE.keep(synth_priority))      # given up while he talked; the rest renders now
    # 🔴 THE ACTIVE SESSION IS RE-CHECKED HERE, AT SEND TIME (spec 059, 059-B review). It was read
    # once, before synthesis — 1-6 s ago — so a main clip that started before he switched to the
    # public demo played IN the demo. Now: a session he has left holds the clip (hand up there); a
    # session he has entered plays it, unless he is mid-sentence, since this clip skipped the
    # speech hold above when it thought it was elsewhere — then it waits as a raised hand.
    hold_anyway = False
    _elsewhere_now = not getattr(state, "is_active", True)
    if _elsewhere_now != elsewhere:
        elsewhere = _elsewhere_now
        off_lane_clip = owner != state.lanes.current or elsewhere
        if not elsewhere and not state.muted and state.reply_held():
            hold_anyway = True
        timing.stamp(state.session, "session_changed_mid_clip", clip=clip_id, lane=owner,
                     active=not elsewhere, held=elsewhere or hold_anyway)
    # A CLIP THAT WOULD START INTO HIM, OR ANSWERS LESS THAN HE HAS NOW SAID, IS DROPPED (spec 028
    # FR3/FR4). Decided here — after the hold, immediately before the clip would go to the page — and
    # only for a clip that is about to PLAY: an off-lane clip is held and its fate is decided when he
    # comes back, never here.
    _plays_now = (not off_lane_clip and not hold_anyway and bool(_listening(state)) and state.channel_open
                  and not (bool(lane) and lane != state.lanes.current
                           and lane != lanes_mod.BROADCAST))
    if _plays_now:
        _why = _drop_reason(state, owner, accepted_head)
        if _why is not None:
            return await _drop_clip(state, clip_id, text, owner, _why, waited)
    # ⚠ **`speaking` IS NOT SET HERE ANY MORE.** It used to be, and it was a claim made before the
    # clip's fate was known: the deliverability test is thirty lines below, and a clip for a lane
    # he is not on gets HELD rather than played. So a background agent sat on "speaking" with
    # nothing audible, permanently — the `played` receipt that would clear it never arrives for a
    # clip that never went out.
    #
    # JJ: *"whenever an agent's lane is not focused and that agent is queuing turns,
    # their orb says speaking. But surely they're only speaking when that orb is selected and that
    # turn is being played."* The mark now lives with the send, in the branch that does it.

    # Header first so the client knows how to interpret the bytes that follow — and both under
    # the clip lock, because a second clip slipping between them is what made two replies play
    # as one. See TunnelState._clip_lock.
    header = {
        "type": "audio_header",
        "id": clip_id,
        "sample_rate": rate,
        "bytes": len(pcm),
        "text": text,
        "held_for": round(waited, 1),
        # WHICH AGENT IS SPEAKING (spec 013 FR4), and its absence is why every reply on the page
        # rendered as "claude". JJ, with three agents running: *"In the transcript
        # everybody shows as Claude."* He was reading the page correctly -- the tag was a literal,
        # because before lanes there was only ever one speaker and the wake name was a safe
        # stand-in for it. With N agents the page cannot derive this from anything it holds, so
        # the clip has to carry it.
        "lane": lane or state.lanes.default,
        # SPEC 012: an intent announcement — supersedable while still held. Carried on the clip so the
        # held-queue append can recognise a stale one and the page could style it if it ever wanted.
        "intent": intent,
    }
    if voice:
        # THE VOICE IT WAS SPOKEN IN, when not his configured one (a Spanish clip): an `edit` of the held clip
        # re-synthesizes its new words in the same voice and language, never in English.
        header["voice"] = voice
    if show:
        # THE FRAME THIS CLIP IS ABOUT (`say --show`). On the header, so it is stored with the clip in
        # every hold (off-lane, undelivered, in flight, across a restart) and arrives WITH the audio:
        # the page opens the canvas on it and looks before it starts playing, whenever that is.
        header["show"] = show
        if said_at:
            header["said_at"] = said_at   # closed after this, and the clip leaves it closed: see handle_say
    # TWO ways to have nobody to talk to, and they queue identically. A dropped socket is an
    # accident; a closed orb is a decision. Either way the reply is held rather than played to an
    # empty room, and arrives when he is back — which is what the undelivered queue was built for
    # when a locked phone was silently eating answers.
    # THREE ways to have nobody to talk to now, and the third is new. A dropped socket is an
    # accident, a closed orb is a decision, and an off-lane agent is HIM TALKING TO SOMEBODY ELSE.
    # The third is not a failure at all — it is the feature — so it is held in its own store and
    # released when his attention comes back to this lane (FR7).
    # 🔴 AN AGENT'S CLIPS REACH HIM IN THE ORDER IT SAID THEM (rule 5 of his clip-queue rules). A clip of this lane
    # still waiting on its hold, unheard (a barge or the receipt sweep put it back), was jumped by the agent's next
    # live reply (gap D). The new one waits behind it, and the hold is
    # released by the same rules as any live hold (`_release_live_hold`). Held intents don't count: a live clip
    # supersedes them below.
    # ...and behind a clip its page dropped mid-play, still tracked until its receipt or the sweep (gap G).
    # Keyed by OWNER, as the clip is tracked and swept back: a laneless clip
    # lives under the live lane, and reading only `lane` let the next laneless reply jump it.
    said_on = lane or owner
    behind = (bool(said_on) and said_on != lanes_mod.BROADCAST and not elsewhere
              and (any(not (c.get("header") or {}).get("intent") for c in state.lane_held.get(str(said_on), []))
                   # ...and behind one a flush has taken off the hold and not yet sent: the reply would take the clip
                   # lock first, play ahead of it, and hold the flush (so his next turn) for its whole render.
                   # ...and behind one a page plays on after a lost connection: it may have only half of it, and the reply
                   # would play straight after that half, its receipt retiring the first, which never came again.
                   or any(c.get("after_drop") or (c.get("released") and c.get("sent") is False)
                          for c in state.lane_inflight.get(str(said_on), []))
                   or _parking(state, str(said_on))      # ...and behind one a barge took back before it was sent
                   or _dropped_by_page(state, str(said_on))))
    off_lane = ((bool(lane) and lane != state.lanes.current and lane != lanes_mod.BROADCAST)
                or elsewhere or hold_anyway or behind)
    behind = behind and said_on == state.lanes.current and not hold_anyway
    # A socket still awaiting its hello is not listening yet (`_listening`): the clip waits for its flush. Nor is a phone
    # player with no route yet (`_player_warming`): the clip waits with what was said to nobody, and its report sends it.
    warming = _player_warming(state)
    deliverable = bool(_listening(state)) and state.channel_open and not off_lane and not warming
    if stream is not None and not deliverable:
        # Streamed for a live lane, but it will not go out now after all (he switched lanes during
        # the hold, the orb closed, the socket dropped): the held/undelivered stores keep WHOLE clips,
        # so finish the synthesis here and take the one-shot branches below unchanged.
        for k in kept or []:       # nobody is waiting to hear it now
            k.drop()
        rest = stream
        while True:
            nxt = await _SYNTH_GATE.run(synth_priority, lambda: next(rest, None))
            if nxt is None:
                break
            pcm += nxt[0]
        stream = None
        header["bytes"] = len(pcm)
        timing.stamp(state.session, "synthesized_all", audio_s=round(len(pcm) / 2 / rate, 2),
                     lane=owner)
    if deliverable:
        # A LIVE CLIP SUPERSEDES THIS LANE'S HELD INTENTS TOO (2026-09-30). Supersede ran only on the
        # held path below, so an "about to" parked before a restart (held clips survive it) stayed
        # parked after the agent's next clip went out live — and the card showed an intent pending
        # on the very lane he was talking to: *"why does it say that there is an intent turn from you
        # pending?"* Same rule as below: only intents, never a held result.
        _held = state.lane_held.get(str(lane)) if lane else None
        if _held and any((c.get("header") or {}).get("intent") for c in _held):
            _before = len(_held)
            _held[:] = [c for c in _held if not (c.get("header") or {}).get("intent")]
            timing.stamp(state.session, "announcement_superseded", lane=lane,
                         count=_before - len(_held))
            await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                          "waiting": len(_held),
                                          "split": state.lane_split_for(lane)})
        # SPOKEN WHEN IT IS ACTUALLY GOING OUT, not when it was composed. `speaking_lane` is the
        # lane the `played` receipt will release: the receipt carries a clip id and no lane, and by
        # the time it lands he may have moved on.
        await _set_agent_state(state, "speaking", owner)
        state.speaking_lane = owner
        # KEYED BY CLIP, so a second lane going out cannot make this one unreleasable (spec 024).
        state.clip_owner[clip_id] = owner
        # 🔴 **SENT IS NOT HEARD ON THIS PATH EITHER (spec 026 F6).** `lane_inflight` was added by
        # spec 022 to the FLUSH path only, because that was the path that lost Kepler's three
        # replies. A clip sent straight out — his lane was live when the agent answered — was
        # tracked nowhere, so there was nothing to hand back if the browser's queue got dropped
        # before it played. The same guarantee, applied to one of two senders, is not a guarantee.
        # The seq is also what makes `playing_clip` derivable rather than guessed.
        # NOT SENT until its sender has the clip lock and puts the header out (`_send_clip`): a barge or a
        # session switch before that only marks it `handed_back`, and it is parked whole below instead.
        inflight = state.hand_to_client({"header": dict(header), "pcm": pcm, "at": time.time(), "sent": False})
        state.lane_inflight.setdefault(owner, []).append(inflight)
        # Until it is whole and out, a restart must not keep it (`_persist_held`). A `--now` clip made whole in one go
        # is kept: nobody waits on that `say`, so nobody would say it again.
        if stream is not None or clip_id not in state.saying_now:
            state.half_made.add(clip_id)
        await _push_cue(state, "speaking")

        async def _whole(first: bytes) -> bytes:
            # A hold keeps WHOLE clips: render whatever of a stream has not been rendered yet.
            out = first
            if stream is not None:
                _rest = stream
                while True:
                    try:
                        nxt = await _SYNTH_GATE.run(synth_priority, lambda: next(_rest, None))
                    except tts.TTSError as exc:      # a later piece failed: what there is of it is kept, not lost
                        state.fail("tts", str(exc))
                        break
                    if nxt is None:
                        break
                    out += nxt[0]
                    _still_coming(state, clip_id)
            return out

        if not getattr(state, "is_active", True):
            # He switched sessions during the awaits just above (spec 059, 059-B review). The switch
            # handed back whatever was in flight; this clip goes to its hold the same way, unsent.
            mine = state.lane_inflight.get(owner, [])
            if inflight in mine:
                mine.remove(inflight)
            _coming_back(state, owner, clip_id)      # on no list while the rest renders, and he may be back before it has
            pcm = await _whole(pcm)
            await _park_handed_back(state, owner, header, pcm, inflight["at"])
            state.clip_owner.pop(clip_id, None)
            deliverable, off_lane, elsewhere = False, True, True
            stream = None
        elif stream is not None:
            # STILL RENDERING until the stream ends: what tells a barge's replay to wait for the whole clip
            # (`_settle_barge_cut`). Not `due`: a barge now sets `due` on the clip it cuts (`track="barge"`).
            inflight["streaming"] = True
            sent_pcm = await _send_streamed(state, header, pcm, stream, synth_priority, inflight=inflight)
            cut = bool(inflight.get("cut")) and sent_pcm is not None
            for k in kept or []:
                k.drop()
            if cut:
                # HE STOPPED IT: the clip lock is free, so the next reply is not behind audio nobody will hear.
                sent_pcm = await _finish_cut(state, inflight, sent_pcm, stream, synth_priority)
                header["bytes"] = len(sent_pcm)
            inflight.pop("streaming", None)
            if sent_pcm is None:
                # Handed back by a barge while it waited for the lock: never on the wire, so parked whole.
                # Parked, it has no receipt to wait for: no `_mark_due`.
                pcm = await _whole(pcm)
                await _park_handed_back(state, owner, header, pcm, inflight["at"])
            else:
                pcm = sent_pcm
                # A clip handed back later (reconnect, barge) is re-sent WHOLE from here, so the
                # in-flight record has to hold all of it, not the first piece it started with.
                inflight["pcm"] = pcm
                inflight["header"] = dict(header)
                _made_whole(state, clip_id)
                if not cut:                      # a cut one has its receipt, its barge's deadline, or its hold
                    _mark_due(state, inflight)    # whole and on the wire: its receipt is due from here (G2)
                timing.stamp(state.session, "synthesized_all",
                             audio_s=round(len(pcm) / 2 / rate, 2), lane=owner)
                # A WORDLESS BARGE CUT IT MID-STREAM (`_settle_barge_cut`): whole now, so it goes back on its hold, and
                # his turn has already ended, so nothing else would release it.
                _back_to = inflight.get("return_when_whole")
                if _back_to:
                    await _return_barge_cut(state, _back_to, inflight)
                    await _release_live_hold(state, "barge_cut")
                elif cut:
                    await _release_next(state, "whole")    # a flush that came for it while it was still rendering
        else:
            if await _send_clip(state, header, pcm, inflight=inflight) is False:   # handed back: never sent
                await _park_handed_back(state, owner, header, pcm, inflight["at"])
            else:
                _made_whole(state, clip_id)
                _mark_due(state, inflight)
    elif off_lane:
        # ⚠ A SEPARATE STORE FROM `undelivered`: that one plays as soon as somebody can hear it, this one when he
        # comes to its lane.
        # A laneless clip in a session he is not in (spec 059) is held on its owner's lane.
        lane = lane or owner
        held = state.lane_held.setdefault(str(lane), [])
        superseded = _supersede_intents(state, str(lane))
        if superseded:
            header["superseded"] = superseded
        held.append({"header": header, "pcm": pcm, "at": time.time()})
        _prune_lane_held(state, str(lane))
        timing.stamp(state.session, "lane_held", clip=clip_id, lane=lane,
                     depth=len(state.lane_held.get(str(lane), [])))
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                      "waiting": len(state.lane_held.get(str(lane), [])),
                                      "split": state.lane_split_for(lane)})
        # ITS STAGE ENDED HERE. The clip is composed and parked; the raised hand is what says so.
        # Reporting `idle` hands the lane back to the derivation, which — this agent being in no
        # watch at that instant — renders it as thinking rather than as an agent doing nothing.
        await _set_agent_state(state, "idle", owner)
        if behind:
            # Held only to keep the order: the older clip and this one go now if a live hold may (rule 5).
            await _release_live_hold(state, "say")
    else:
        # THE LANE TRAVELS WITH THE CLIP (spec 026 TC3). `off_lane` above was evaluated against the
        # lane that is live NOW; by the time his phone reconnects it may be a different one, and
        # the flush has to be able to ask the question again rather than assume the answer held.
        superseded = _supersede_intents(state, str(lane or state.lanes.default))
        if superseded:
            header["superseded"] = superseded
        state.undelivered.append({"header": header, "pcm": pcm, "at": time.time(),
                                  "lane": lane or state.lanes.default,
                                  # The queue is the page's, shared by every session (spec 059).
                                  "session": state.session})
        timing.stamp(state.session, "undelivered_queued", clip=clip_id,
                     depth=len(state.undelivered),
                     why=("player_not_ready" if warming and state.channel_open and _listening(state) else
                          "channel_closed" if _listening(state) else "no_client"))
        # ITS STAGE ENDED HERE TOO (JJ: "When I turn off the orb, I notice that you get
        # stuck in synthesizing."). The clip is whole and waiting for him; this was the one exit
        # that left the card reading "synthesizing" until the agent's next clip.
        await _set_agent_state(state, "idle", owner)
    # DID THE SHOWN FRAME LAND IN FRONT OF HIM (`say --show`): when this clip went out now, its look has an `at`, and
    # the pages' answers decide yes, no or cannot tell (canvas.server.look_verdict; a hidden page's `landed` never
    # counts). Waited for up to the look grace, returning as soon as it is decided. A clip held for later has none.
    landed = None
    if show and header.get("look_at"):
        try:
            from .canvas import server as _canvas
            landed = await _canvas.await_landed(_canvas.state(state.session), header["look_at"],
                                                grace=config.LOOK_ANSWER_GRACE_S)
        except Exception:  # noqa: BLE001 — a courtesy: never fails the say
            landed = None
    record_spoken(state.session, clip_id, text, waited, voice)
    state.clip_text[clip_id] = text
    if not any(r.get("id") == clip_id for r in state.recent_spoken):   # _echo_on_air may have it
        state.recent_spoken.append({"id": clip_id, "text": text, "sent_at": time.time(),
                                    "played_at": None})
        del state.recent_spoken[:-32]
    if len(state.clip_text) > 256:                      # clips that never get a receipt must not pile up
        for stale in list(state.clip_text)[:-256]:
            state.clip_text.pop(stale, None)
    return {
        "queued": True,
        "id": clip_id,
        # THE SCHEDULE, WHEN IT WAS ASKED FOR AND CAN BE ANSWERED (spec 020 FR1/FR4). Absent when
        # `--timings` was not passed; `{"words": [], "aligned": false}` never stands in for an
        # engine that has no durations — `timings_unavailable` says that in words instead, so a
        # caller can tell "nothing to report" from "cannot report".
        **({"words": schedule["words"], "words_aligned": schedule["aligned"]}
           if schedule else
           {"timings_unavailable":
            f"the {config.tts_backend()} backend has no per-token durations on this model"}
           if timings else {}),
        "held_for": round(waited, 1),
        # WAS IT HELD **BECAUSE HE WAS TALKING**, or is that just the grace pass?
        #
        # `held_for` is never zero on a blocking say: the loop always spends SPEAK_GRACE_S
        # re-checking before it commits, so every reply comes back at ~0.9 s whether or not
        # anyone said a word. Everything downstream branched on `held_for > 0`, so the warning
        # "he kept talking while you composed this — drain again" fired on EVERY SINGLE REPLY.
        #
        # A warning that always fires is one nobody reads, which is the same defect as a health
        # check that cannot be emptied. `announced` is already the exact fact — it is set only
        # when the loop actually observed him talking — so it is published rather than inferred
        # from a number that cannot express it.
        "held_for_speech": announced,
        # `say --show` only: whether the frame landed in front of him (yes / no / cannot_tell, the pages' counts).
        **({"landed": landed} if landed else {}),
        "delivered": deliverable,
        # HELD BECAUSE HE IS TALKING TO SOMEBODY ELSE, which is not the same as undelivered. The
        # agent is not being told its reply failed; it is being told when he will hear it.
        "held_off_lane": off_lane,
        # Say WHICH kind of not-delivered, so the agent can tell "his phone dropped" from "he
        # closed the channel deliberately" without a second call.
        "reason": None if deliverable else (
            "behind_unheard" if behind else
            "off_lane" if off_lane else
            # His phone's player is taking its route; the clip goes on its report, normally well under a second.
            "player_not_ready" if warming and state.channel_open and _listening(state) else
            ("channel_closed" if _listening(state) else "no_client")
        ),
        # WHAT IT WAITS BEHIND: the clip ahead of it on the hold, whether he never heard that one, how long it has
        # waited, and how many wait. A say that only said "queued" left three replies stuck behind an unheard one
        # with nobody told.
        **({"held_behind": hb}
           if not deliverable and (hb := _held_behind(state, str(lane or owner), clip_id)) else {}),
        # Spec 059: held because the page shows ANOTHER session — the hand is up in this one.
        **({"session_active": False} if elsewhere else {}),
    }


def _held_behind(state: TunnelState, lane: str, clip_id: str, now: float | None = None) -> dict[str, Any] | None:
    """The clip a held clip waits behind on its lane's hold (the oldest other one that is not an intent), or None."""
    now = time.time() if now is None else now
    held = state.lane_held.get(lane) or []
    ahead = next((c for c in held if (c.get("header") or {}).get("id") != clip_id
                  and not (c.get("header") or {}).get("intent")), None)
    if ahead is None:
        return None
    return {"id": (ahead.get("header") or {}).get("id"), "unheard": bool(ahead.get("unheard")),
            "waiting_s": round(now - float(ahead.get("at") or now), 1), "depth": len(held)}


def _drop_reason(state: TunnelState, owner: str, accepted_head: int | None) -> str | None:
    """Why a finished live-lane clip must not start now, or None to play it (spec 028 FR3/FR4).

    `still_speaking` — the hold reached `SPEAK_HOLD_MAX_S` with him still talking; the loop exits
    quiet in every other case, so this is the cap and only the cap.
    `newer_turn` — an addressed turn for this lane landed above the log head the `say` was accepted
    at (TC2: a turn the agent had already read is what it is answering). Read only when the head
    moved, so a clean reply costs one integer comparison (NFR2)."""
    if not state.muted and state.reply_held():
        return "still_speaking"
    if accepted_head is None:
        return None
    if store.last_turn_id(state.session) <= accepted_head:
        return None
    default = state.lanes.default
    for t in store.read_turns(state.session):
        if (int(t.get("id", -1)) > accepted_head and t.get("addressed")
                and store.turn_is_for(t, owner, default)):
            return "newer_turn"
    return None


async def _drop_clip(state: TunnelState, clip_id: str, text: str, owner: str, why: str,
                     waited: float) -> dict[str, Any]:
    """Drop a clip instead of starting it into him, and TELL ITS AGENT (spec 028 FR5).

    Nothing goes to the page. The notice rides the channel the agent already reads — the lane's
    `played` list, which its next `watch` hands back as `played[]` — marked `cut: dropped` with
    `heard_s: 0`, so it reads exactly like the barge-in notice it replaces, minus the interruption.
    The idle anchor does NOT move (spec 024): he heard nothing, so no silence began after it."""
    timing.stamp(state.session, "clip_dropped", clip=clip_id, lane=owner, why=why,
                 held_s=round(waited, 1))
    _owed_fate(state, clip_id, heard=False)
    heard = state.lane_played.setdefault(str(owner), [])
    heard.append({"clip": clip_id, "text": text, "played_at": round(time.time(), 1),
                  "cut": "dropped", "heard_s": 0, "why": why})
    del heard[:-config.UNDELIVERED_MAX]
    await _set_agent_state(state, "idle", owner)
    return {"queued": False, "id": clip_id, "held_for": round(waited, 1),
            "held_for_speech": why == "still_speaking", "delivered": False,
            "held_off_lane": False, "dropped": why, "reason": "dropped"}


def _prune_lane_held(state: TunnelState, lane: str) -> None:
    """Tidy a lane's hold: an empty one is removed. NOTHING IS DROPPED BY AGE OR BY COUNT any more.

    🔴 JJ: *"I don't want a expiration. I want you To you know get a reminder and have
    the ability to edit the queueed up turns."* This used to drop clips past `LANE_HELD_MAX_AGE_S` (8 h) and all but
    the newest `UNDELIVERED_MAX` (8), telling the agent afterwards (JJ). Removal is now only ever the
    agent's act (`retract`, `say --replaces`); what keeps a queue from going stale is the reminder (`_clip_reminders`:
    each waiting clip's id, age and first words, every `CLIP_REMIND_S`, flagged past `UNDELIVERED_MAX`) and `edit`."""
    if not state.lane_held.get(lane):
        state.lane_held.pop(lane, None)


async def _flush_lane_held(state: TunnelState, lane: str, cue: bool = True, start: bool = True) -> int:
    """Play what this lane said while he was talking to somebody else (FR7).

    Called when a lane BECOMES LIVE, which is the moment its speech stops being an interruption
    and becomes an answer. Oldest first, and each clip says how long it waited — a reply arriving
    four minutes after the question, with no acknowledgement that time passed, reads as the agent
    being slow rather than as him having been elsewhere.
    """
    # LIAISON MODE (spec 037): another lane's clips never play to him; they stay held (the hand stays
    # up, the agent's watch still reports them unheard) until liaison mode ends.
    if liaison_mod.is_worker(state.liaisons, lane):
        return 0
    # SPEC 059 FR2: a session he is not in plays nothing; its clips wait until it is active and he
    # is on the lane (`switch_session` flushes then).
    if not getattr(state, "is_active", True):
        return 0
    # Read BEFORE the prune, so a lane whose held clips have ALL expired still counts as having had
    # a raised hand to lower. See the broadcast at the end of this function.
    had = bool(state.lane_held.get(lane))
    _prune_lane_held(state, lane)
    # 🔴 ONE CLIP AT A TIME (vela, from JJ: *"you get the ability to review them and edit
    # them and, you know, expire them and remove them"*). A flush used to send every held clip to the page at once,
    # and from then on none of them could be retracted, edited or expired: at 23:00 five stale clips played through
    # him that way. Now only the oldest goes out, and only when nothing is on the air; the rest stay here, marked as a
    # `chain`, and `_release_next` sends the next one on the previous one's receipt (or once `_return_overdue` gives
    # up on it). Until a clip is on his speaker it stays in the server's queue, where `held`, `retract`, `edit` and
    # `expire` reach it. A barge clears the marks, so what is left waits as any live hold does (`_release_live_hold`).
    # `start`: he came to this lane, his turn ended, or the agent released it, so the whole hold plays. Without it (the
    # reconnect flush, `_release_next`) only a clip already marked goes: one a barge put back stays put.
    # 🔴 `resend`: his mute holds none of it, no more than a live reply. Without it a switch with his mic muted played
    # the hold only if nothing was on the air just then; during another lane's clip it waited for his unmute.
    held = state.lane_held.get(lane, [])
    if start:
        for c in held:
            c["chain"] = c["resend"] = True
    # 🔴 NOTHING STARTS WHILE HE IS TALKING (rule 6 of his clip-queue rules), on this path too: the lane-switch and
    # reconnect flushes sent the oldest clip over him, where `_release_next` and `_release_live_hold` already waited
    # (gap C). Marked above, it goes when his turn ends.
    # ...NOR TO A PHONE PLAYER WITH NO ROUTE YET (`_player_warming`): marked, it goes on the report that shows one.
    # ...NOR AHEAD OF AN OLDER ONE ON ITS WAY BACK HERE (`_parking`): its arrival releases them in order.
    # ...NOR ONE STILL RENDERING (he cut it, and it came back): marked, it goes once it is whole (`_finish_cut`).
    queued = [held.pop(0)] if (held and held[0].get("chain") and not held[0].get("streaming") and not _on_air(state)
                               and not state.reply_held() and not _player_warming(state)
                               and not _parking(state, lane)) else []
    if not held:
        state.lane_held.pop(lane, None)
    # KEEP A COPY UNTIL THE CLIENT SAYS IT PLAYED (spec 022 FR1). Sending is not hearing: the
    # browser can be told to drop its whole queue a second later, and until 2026-08-26 that took
    # these with it because nothing here still held them.
    # 🔴 BEFORE THE FIRST `await`: off the hold and not yet in flight, the clip was nowhere, so whatever ran in
    # between (a reply, a second flush, a barge) saw a free speaker and an empty queue.
    if queued:
        # Stamped in send order, which is what makes `playing_clip` a derivation rather than a
        # guess: a flush sends SEVERAL and they play in order, so the first of them is on the
        # speaker and the rest are queued behind it. Unsent until `_send_clip` puts each out.
        for c in queued:
            c["sent"] = False
            c["released"] = True          # from a hold: until it is sent, its agent's next reply waits behind it
            # ...AND NOT FOREVER: a send that hangs would read as on the air for good, and nothing would play again.
            # Past this it goes back on the hold and the queue moves on (`_return_overdue`). Never the deadline of an earlier
            # play, which a clip a barge put back still carries. A send that starts takes it off (`_send_clip`).
            c["due"] = time.time() + config.RECEIPT_MARGIN_S
            c.pop("handed_back", None)
            c.pop("cut", None)
            c.pop("chain", None)      # out of the queue: if it ever comes back, it waits as a live hold does
            c.pop("resend", None)
            c.pop("unheard", None)
            c.pop("after_drop", None)     # sent again, whole
        state.lane_inflight.setdefault(lane, []).extend(
            state.hand_to_client(c) for c in queued)
        # NOW it is speaking — this is the moment the held audio actually goes out, and the mark
        # was deliberately not made when the clip was composed. See the comment in `_speak`.
        # The cue travels with it for the same reason: it announces that a reply is starting, and
        # this is where one starts.
        await _set_agent_state(state, "speaking", lane)
        state.speaking_lane = lane
        if cue:      # once per reply: the clips a chain sends after the first (`_release_next`) start no new one
            await _push_cue(state, "speaking")
    for clip in queued:
        header = dict(clip["header"])
        header["delayed_s"] = round(time.time() - clip["at"], 1)
        header["held_off_lane"] = True
        # Each flushed clip records its own owner too (spec 024) — a flush sends SEVERAL at once,
        # which is precisely the case a single `speaking_lane` slot cannot represent.
        if header.get("id"):
            state.clip_owner[str(header["id"])] = lane
            # Sent again, so any receipt from here on is about THIS play: a real barge on it is a real cut
            # (it was only the stop of the earlier cross-lane barge that must not retire it).
            state.cross_lane_returned.pop(str(header["id"]), None)
        if await _send_clip(state, header, clip["pcm"], inflight=clip) is False:   # handed back: never sent
            if clip["handed_back"] != "overdue":       # (that one is on its hold again already, or has played since)
                await _park_handed_back(state, lane, clip["header"], clip["pcm"], clip["at"])
        else:
            _mark_due(state, clip)
    if queued:
        timing.stamp(state.session, "lane_held_flushed", lane=lane, count=len(queued),
                     ids=[str((c.get("header") or {}).get("id") or "") for c in queued])
    # THE HAND COMES DOWN WHENEVER THIS LANE'S HELD QUEUE EMPTIED — on a FLUSH (he switched here and
    # the audio is on its way, so lowering it is OPTIMISM; if the clips come back via barge-in, so
    # does the hand) OR on an EXPIRY (the clips are gone and nothing will play). Only the flush path
    # lowered it before, so a lane whose held clips had ALL expired kept a stale raised hand until
    # something else happened to move it — JJ: *"the hand was still up ... it showed at
    # number three ... I had to say something for stuff to play back."* Gated on `had` (read before
    # the prune) so this fires for the expiry case too, and does not broadcast for a lane that never
    # had a hand up.
    if had:
        # What is held NOW, not 0: a clip handed back during this loop was parked again (`_park_handed_back`), and a
        # flat 0 lowered the hand over it (the third verifier, 2026-11-17).
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                      "waiting": len(state.lane_held.get(lane, []))})
    return len(queued)


def _on_air(state: TunnelState) -> bool:
    """Whether any clip is on its way to his speaker or playing: sent (or about to be) and not yet receipted.

    A clip whose page went away mid-play counts too, until its receipt or the sweep (`_dropped_by_page`)."""
    return any(state.lane_inflight.values()) or _dropped_by_page(state)


def _player_warming(state: TunnelState, now: float | None = None) -> bool:
    """Whether a connected phone app the server routes has not yet reported its call held on the wanted output, inside
    NATIVE_READY_BOUND_S of when it had to take it (native.player_ready). While it hasn't, nothing starts: a clip sent
    then plays to no route and still receipts `played`, so he hears nothing and the queue counts it heard. Its report
    releases what waited (`_release_for_player`); past the bound, `_native_ready_bound` does."""
    clients = getattr(state, "native_clients", None)
    if not clients:
        return False
    now = time.monotonic() if now is None else now
    for ws, client in list(clients.items()):
        if ws not in state.clients or client.bound_spent:    # given up on (`_native_ready_bound`): no longer waited for
            continue
        if native_mod.player_ready(state.channel_open, client, state.native_pick):
            continue
        if now - client.warm_since < config.NATIVE_READY_BOUND_S:
            return True
    return False


async def _release_for_player(state: TunnelState, why: str) -> None:
    """Send what waited for a player: anything said to nobody meanwhile joins the live lane's hold, then the head of
    a flush in progress and the live hold go by their own rules. Never raises: it rides on a report and the sweep."""
    try:
        if state.undelivered and state.channel_open:
            delivered = await _flush_undelivered(state)
            if delivered:
                await _broadcast_json(state, {"type": "resumed", "delivered": delivered})
        await _release_next(state, why)
        await _release_live_hold(state, why)
    except Exception as exc:
        state.fail("transport", f"releasing clips held for the phone's player failed: {exc}")


async def _native_ready_bound(state: TunnelState, now: float | None = None) -> None:
    """Give up waiting on a player whose report never matched, once NATIVE_READY_BOUND_S has passed: stamped once per
    wait as `native_ready_bound` with what it last reported, then what waited is released. Run by the receipt sweep."""
    now = time.monotonic() if now is None else now
    spent = False
    for ws, client in list((getattr(state, "native_clients", None) or {}).items()):
        if ws not in state.clients or client.bound_spent:
            continue
        if native_mod.player_ready(state.channel_open, client, state.native_pick):
            continue
        if now - client.warm_since < config.NATIVE_READY_BOUND_S:
            continue
        client.bound_spent = True
        spent = True
        timing.stamp(state.session, "native_ready_bound", bound_s=config.NATIVE_READY_BOUND_S,
                     reported=client.reported, call=client.call, device=client.device,
                     wanted=native_mod.wanted_audio(state.channel_open, client, state.native_pick)["device"])
    if spent:
        await _release_for_player(state, "player_bound")


def _dropped_by_page(state: TunnelState, lane: str | None = None) -> bool:
    """Whether a clip a page DISCONNECTED on is still tracked (`barged_inflight`, why "disconnect"), on `lane` or any.

    🔴 GAP G (sim_clip_queue.py seeds 17 and 18): it left the in-flight list for
    `barged_inflight`, so after the reconnect nothing read as on the air, and the chain's next clip, or the agent's
    next live say, played ahead of a clip nobody heard through (rule 5). The model kept it in flight; this keeps the
    code there. Its receipt retires it and the sweep puts it back on its hold ahead of the rest (`_hold_in_order`)."""
    return any(rec.get("why") == "disconnect" and (lane is None or rec.get("lane") == lane)
               for rec in state.barged_inflight.values())


async def _release_next(state: TunnelState, why: str) -> int:
    """Send the next clip of a flush in progress (`_flush_lane_held`'s ONE CLIP AT A TIME), once nothing is on the air.

    Runs on every `played` receipt and after `_return_overdue` gives up on a receipt, so a lost receipt never stalls
    the queue. Only a `chain` clip at the head of the live lane's hold goes: anything a barge put back waits for his
    turn to end, as `_release_live_hold` decides. Nothing goes while he is talking, muted, behind a barge, with the
    orb off or with no page. Never raises: it rides on the receipt handler and the receipt sweep."""
    try:
        if _on_air(state):
            return 0
        lane = state.lanes.current
        held = state.lane_held.get(lane) if lane else None
        head = held[0] if held else None
        if head is None or not head.get("chain"):
            return 0
        # A resent clip (`_resolve_unheard`) is a fresh reply he never heard: his mute holds it no more than a live one.
        muted = state.muted and not head.get("resend")
        if not _listening(state) or not state.channel_open or muted or state.reply_held() or _barge_holds(state):
            return 0
        # NOR PAST HIS UNREAD TURN: since gap C a head can wait marked while he talks, and his turn may end addressed
        # to this lane, unread. `_release_live_hold` then refuses, but any receipt or overdue return came here and
        # sent a clip older than his words (the rule: a held clip waits until the lane has read his turn). The read
        # releases it (`_release_live_hold("read")`).
        waiting = state.lane_awaiting_read.get(lane)
        if waiting is not None and state.lane_consumed.get(lane, -1) < waiting:
            return 0
        sent = await _flush_lane_held(state, lane, cue=False, start=False)
        if sent:
            timing.stamp(state.session, "chain_released", lane=lane, why=why,
                         left=len(state.lane_held.get(lane, [])))
        return sent
    except Exception as exc:
        state.fail("transport", f"releasing the next queued clip failed: {exc}")
        return 0


def _supersede_intents(state: TunnelState, lane: str) -> int:
    """SUPERSEDE (spec 012). A newer clip from this agent makes any INTENT announcement of it still waiting stale: by
    the time he comes back the thing is done, so *"I'm about to X"* is noise. Drop them, from the lane's hold and from
    what was said to nobody (every clip of a lane is from its agent), so he hears the current state, not a promise.
    Only intents: a result stands until he hears it. Returns how many."""
    held = state.lane_held.get(lane, [])
    gone = [c for c in _lane_waiting_clips(state, lane) if (c.get("header") or {}).get("intent")]
    for c in gone:
        _owed_fate(state, (c.get("header") or {}).get("id"), heard=False)
        (held if any(c is h for h in held) else state.undelivered).remove(c)
    if gone:
        timing.stamp(state.session, "announcement_superseded", lane=lane, count=len(gone))
    return len(gone)


def _hold_in_order(held: list, clip: dict) -> None:
    """Put a clip back on a hold in the order it was SAID (its `at`), not at the end (rule 5 of his clip-queue rules):
    a clip coming back is older than any held after it was sent. The queue's
    model (tla/ClipQueue.tla, f6893f4) found the receipt sweep appending one behind a newer reply that gap D had
    held, so the later clip played first.

    🔴 AHEAD OF A CHAIN, IT JOINS THE CHAIN. `_release_next` sends only a `chain` clip at the head,
    so a clip put back unmarked in front of a flush in progress stopped it for good: the cloud run of 462f06c caught
    `test_a_lost_receipt_does_not_stall_the_queue` stalled. Marked, it goes first and the chain carries on behind
    it, in said order. Behind no chain clip it stays unmarked and waits as a live hold does."""
    at = clip.get("at") or 0
    i = next((i for i, c in enumerate(held) if (c.get("at") or 0) > at), len(held))
    if i < len(held) and held[i].get("chain"):
        clip["chain"] = True
        if held[i].get("resend"):        # or his mute would stop it, and the whole chain behind it
            clip["resend"] = True
    held.insert(i, clip)


async def _park_handed_back(state: TunnelState, lane: str, header: dict[str, Any], pcm: bytes,
                            at: float) -> None:
    """Put a clip barge-in (or a session switch) handed back BEFORE it reached the wire on its lane's hold,
    whole, and raise the hand. Its sender calls this once it holds the clip lock and finds it handed back,
    so the clip is parked exactly once and never also sent (see `_return_inflight`).

    In order of when it was said, not at the end: it is older than any clip held after the barge. And it then
    tries the live-lane release, because this can land AFTER his turn ended: the clip waited for the lock behind a
    long clip, his turn closed meanwhile, and that release found nothing to play.
    A flush he started while this was on its way (`_parking`) goes on from here too, his mute or not."""
    header = {k: v for k, v in header.items() if k != "streamed"}
    header["bytes"] = len(pcm)
    state.parking = [p for p in state.parking if p["id"] != header.get("id")]
    _hold_in_order(state.lane_held.setdefault(lane, []), {"header": header, "pcm": pcm, "at": at})
    _prune_lane_held(state, lane)
    timing.stamp(state.session, "handed_back_parked", clip=header.get("id"), lane=lane)
    await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                  "waiting": len(state.lane_held.get(lane, [])),
                                  "split": state.lane_split_for(lane)})
    await _release_live_hold(state, "parked")
    await _release_next(state, "parked")


def _coming_back(state: TunnelState, lane: str, clip_id: Any, released: dict | None = None) -> None:
    """Note a clip taken out of flight unsent, until `_park_handed_back` puts it on the hold (see `_parking`).
    `released` is its record when it came from a hold: its `say` returned long ago, so a restart meanwhile saves it
    (`_persist_held`). Any other has a `say` still waiting, which fails with the restart and tells its agent."""
    state.parking.append({"lane": lane, "id": clip_id, "at": time.monotonic(), "released": released})


def _still_coming(state: TunnelState, clip_id: Any) -> None:
    """A clip on its way back is still being made: PARK_MAX_S runs from here, since its sender is plainly not lost."""
    for p in state.parking:
        if p["id"] == clip_id:
            p["at"] = time.monotonic()


async def _parking_expired(state: TunnelState) -> None:
    """Drop the notes past PARK_MAX_S and send what waited behind them: with its sender lost, no arrival will, and
    the lane would stay silent until he did something. Run by the receipt sweep."""
    now = time.monotonic()
    lost = [p for p in state.parking if now - p["at"] >= config.PARK_MAX_S]
    if not lost:
        return
    state.parking = [p for p in state.parking if p not in lost]
    for p in lost:
        timing.stamp(state.session, "handed_back_lost", clip=p["id"], lane=p["lane"])
    await _release_next(state, "parking_expired")
    await _release_live_hold(state, "parking_expired")


def _parking(state: TunnelState, lane: str) -> bool:
    """Whether a clip of `lane` handed back before it was sent is still on its way to the hold.

    🔴 IT IS ON NO LIST MEANWHILE: out of flight at once, on the hold only when its sender has the clip lock and, for a
    stream, has rendered the rest. A reply said in between found nothing ahead of it and played first (rule 5). So the
    reply waits behind it, and the hold sends nothing of this lane until it is there. Past PARK_MAX_S its sender is
    taken as lost (`_parking_expired`), so the lane is not silent for good."""
    return any(p["lane"] == lane for p in state.parking)


def _barge_holds(state: TunnelState) -> bool:
    """Whether a barge still holds the live lane's replies: `barge_open`, unless it has gone stuck.

    STUCK means BARGE_OPEN_MAX_QUIET_S with no speech from him, counted from the later of the barge and his last
    detected speech (so a long turn never trips it). Then the flag is cleared, stamped `barge_open_expired` and kept
    as an error in `status`, and the reply plays: a reply that waits until SPEAK_HOLD_MAX_S is dropped, and dropping
    an answer because a flag stuck is worse than playing it late (magnus, 2026-11-17 18:49)."""
    if not state.barge_open:
        return False
    quiet = time.monotonic() - max(state.barge_open_at or 0.0, state.last_speech_at or 0.0)
    if quiet < config.BARGE_OPEN_MAX_QUIET_S:
        return True
    state.barge_open = False
    timing.stamp(state.session, "barge_open_expired", quiet_s=round(quiet, 1))
    state.fail("barge", f"a barge held replies {round(quiet)} s with no speech from him and was cleared as stuck")
    return False


async def _release_live_hold(state: TunnelState, why: str) -> int:
    """Play what the LIVE lane holds once he has finished and nothing he said to it is unread.

    `_flush_lane_held` runs when a lane BECOMES live, so a clip held on the lane he is already on had
    no release at all. Barge-in puts one there (`_return_inflight`), and it sat: on 2026-11-17 magnus's
    clip 111 went back to magnus's own hold at 15:20:59 while magnus stayed live, clips 112-122 played
    past it, and only an unrelated lane add at 15:26:16 sent it, five minutes late.

    The rule is magnus's (2026-11-17 16:44): *"release it when his turn ends, unless that turn was
    addressed to that lane and is unread, in which case it stays held until the agent reads it."* So
    this runs at the end of his turn (`why="turn_end"`), when a lane reads (`"read"`), and on unmute
    (`"unmute"`, since the mute was what blocked it). It plays nothing while he is talking or muted,
    with the orb off, or while his latest turn to that lane is past that lane's OWN read cursor
    (`lane_awaiting_read`): a held clip is older than his words, so it cannot answer them.

    The orb coming back on needs none of this: there every clip his live lane holds plays at once
    (`_flush_undelivered`).

    Never raises: it rides on his turn closing, `/consumed` and a `say` refusal, none of which may fail
    because a held clip did. The verifier of 5b591a3 found the orb-off, unmute and session-cursor holes.
    """
    try:
        # A BARGE MEANS HE IS TALKING, whatever the speech detector says yet: only his turn closing ends that.
        if why == "turn_end":
            state.barge_open = False
        elif _barge_holds(state):
            return 0
        lane = state.lanes.current
        if not lane:
            return 0
        # FIRST, whatever else blocks the release: a turn of his this lane has now read is no longer waiting. Left in
        # place, a turn read while the orb was off still looked "freed" later, and another lane's read after the orb
        # came back on played the hold before he spoke (the third verifier, 2026-11-17).
        waiting = state.lane_awaiting_read.get(lane)
        freed = waiting is not None and state.lane_consumed.get(lane, -1) >= waiting
        if freed:
            state.lane_awaiting_read.pop(lane, None)
        elif waiting is not None:
            return 0                                   # his turn to this lane is still unread
        # A READ RELEASES ONLY THE HOLD IT FREED. Any other read is not him finishing anything.
        if why == "read" and not freed:
            return 0
        if not state.lane_held.get(lane):
            return 0
        # No page to hear it: sent to no socket, a clip is marked sent and then lost (the third verifier).
        if not _listening(state) or not state.channel_open or state.muted or state.reply_held():
            return 0
        sent = await _flush_lane_held(state, lane)
        if sent:
            timing.stamp(state.session, "live_hold_released", lane=lane, count=sent, why=why)
        return sent
    except Exception as exc:
        state.fail("transport", f"releasing the live lane's held clip failed: {exc}")
        return 0


RECEIPT_OUT_FIELDS = ("routed", "volume", "volume_min", "volume_max", "stream_muted", "mode", "comm_device", "wanted",
                      "underruns", "screen_on")
"""The phone app's `out` block on a `played` receipt (Audible.kt): only these, and only a number, a bool or null."""


def _receipt_out(raw: Any) -> dict[str, Any] | None:
    """The `out` block a receipt carried, kept to its known fields of simple types; None when there was none. It is the
    phone's word, so nothing nested, unknown or long reaches the timing log."""
    if not isinstance(raw, dict):
        return None
    out = {k: raw[k] for k in RECEIPT_OUT_FIELDS
           if k in raw and (raw[k] is None or isinstance(raw[k], bool) or _finite(raw[k]))}
    return out or None


def _finite(v: Any) -> bool:
    """A real, finite number: never NaN or Infinity, which a lax sender's JSON can carry and the log must not, and never
    an int past float range, which would make math.isfinite (and the float it is rounded through) raise."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _held_clip_text(state: TunnelState, clip_id: str | None) -> str:
    """The text a clip was said with, from any copy the server still keeps (in flight, held, barged or dropped)."""
    if not clip_id:
        return ""
    copies = [c for cs in list(state.lane_inflight.values()) + list(state.lane_held.values()) for c in cs]
    copies += [rec.get("clip") or {} for rec in state.barged_inflight.values()]
    for c in copies:
        h = c.get("header") or {}
        if h.get("id") == clip_id and h.get("text"):
            return str(h["text"])
    return ""


def _clip_played(state: TunnelState, clip_id: str) -> None:
    """A clip reached his ears, so the server can finally let go of its copy (spec 022 FR2).

    Matched by id rather than popped positionally: clips can be acknowledged out of order when a
    lane switch interleaves two flushes, and dropping the wrong one would keep a played clip
    forever while discarding an unplayed one.
    """
    def _not_it(c: dict) -> bool:
        return (c.get("header") or {}).get("id") != clip_id

    state.barged_inflight.pop(clip_id, None)    # a clip he barged over: its receipt is its fate
    state.clip_on.pop(clip_id, None)
    for lane, clips in list(state.lane_inflight.items()):
        kept = [c for c in clips if _not_it(c)]
        if len(kept) == len(clips):
            continue
        if kept:
            state.lane_inflight[lane] = kept
        else:
            state.lane_inflight.pop(lane, None)
        break
    # HEARD ANYWHERE IS HEARD (spec 032). With two devices connected a clip can be heard on one while
    # a race on the other (a drop, a barge) has already put it back on a hold or the undelivered queue;
    # a receipt from either device retires every copy, so no later page replays it.
    for lane, clips in list(state.lane_held.items()):
        kept = [c for c in clips if _not_it(c)]
        if len(kept) != len(clips):
            state.lane_held[lane] = kept
    state.undelivered = [c for c in state.undelivered if _not_it(c)]


async def _clip_heard(state: TunnelState, clip_id: str, through: bool) -> None:
    """A clip's receipt: retire its copies (`_clip_played`), and when he heard it `through`, note how far into its lane
    he is. An older clip of that lane the sweep already put back, unheard, can't play any more (`_no_receipt`)."""
    lanes = {lane: float(c.get("at") or 0) for store in (state.lane_held, state.lane_inflight)
             for lane, clips in store.items() for c in clips if (c.get("header") or {}).get("id") == clip_id}
    rec = state.barged_inflight.get(clip_id)
    if rec:
        lanes[rec["lane"]] = float(rec["clip"].get("at") or 0)
    _clip_played(state, clip_id)
    if not through:
        return
    # HEARD TO ITS END, SO NO BARGE CUT IT: a sound that came as it ended kept it aside, and with no words it would play
    # again under a new id, which his page can't refuse (rule 3).
    if state.barge_cut and (state.barge_cut["rec"].get("header") or {}).get("id") == clip_id:
        state.barge_cut = None
    # ...NOR IS A REPLAY OF IT OWED, when this came after the sound was settled: one still on its hold, or waiting for the
    # clip lock, never goes out. (One already with the page plays: nothing tells the page to stop it.)
    # Each replay names the FIRST play, so a receipt for a replay is matched by that play too.
    first = state.replay_of.get(clip_id, clip_id)
    fewer: set[str] = set()
    for clips_of in (state.lane_held, state.lane_inflight):
        for lane, clips in clips_of.items():
            for c in [c for c in clips if (c.get("header") or {}).get("replay_of") == first
                      and (clips_of is state.lane_held or c.get("sent") is False)]:
                clips.remove(c)
                c["handed_back"] = "overdue"        # its sender neither sends it nor parks it
                lanes[lane] = float(c.get("at") or 0)
                fewer.add(lane)
    for lane, at in lanes.items():
        state.lane_heard_at[lane] = max(at, state.lane_heard_at.get(lane, 0.0))
        held = state.lane_held.get(lane, [])
        late = [c for c in held if c.get("unheard") and _overtaken(state, lane, c)]
        for c in late:
            held.remove(c)
            _no_receipt(state, lane, c)
        if late or lane in fewer:
            await _broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(held),
                                          "split": state.lane_split_for(lane)})


def _overtaken(state: TunnelState, lane: str, clip: dict) -> bool:
    """Whether this clip went out, and he has heard through one its lane said AFTER it. One never sent has no receipt to
    miss, so it is never told as such."""
    return clip.get("sent") is not False and float(clip.get("at") or 0) < state.lane_heard_at.get(lane, 0.0)


def _no_receipt(state: TunnelState, lane: str, clip: dict) -> None:
    """A clip with no receipt by its deadline, when he has already heard a newer one of its lane: tell its agent, and
    don't play it. A reply goes out while the one before it is still playing, so a page that skips the older one plays
    the newer; back on its hold, the older then played after it (rule 5: an agent's clips reach him in the order it
    said them)."""
    told = state.lane_played.setdefault(str(lane), [])
    told.append(_no_receipt_record(state, lane, clip))
    del told[:-config.UNDELIVERED_MAX]


def _no_receipt_record(state: TunnelState, lane: str, clip: dict) -> dict:
    """The `lane_played` record of such a clip, stamped; shared by the sweep and the restart. A lost receipt looks the
    same as a skipped clip, so it says that none came, never that he didn't hear it. The clip's text and owner stay, for
    a receipt that still lands."""
    header = clip.get("header") or {}
    cid = str(header.get("id") or "")
    timing.stamp(state.session, "clip_overtaken", id=cid, lane=lane)
    _owed_fate(state, cid, heard=False)
    return {"clip": cid, "text": state.clip_text.get(cid) or str(header.get("text") or ""),
            "played_at": round(time.time(), 1), "cut": "no_receipt"}


def _mark_due(state: TunnelState, clip: dict) -> None:
    """A clip is on the wire WHOLE: set when its receipt is due (mizar's G2: a sent clip counted as heard). The page plays
    one clip at a time, so it can't end before the clips ahead of it: its length runs from `air_until`, then the margin.
    Set only once the whole clip is known (after a send, or when a stream ends): a clip still streaming has no `due`
    and is never returned."""
    header = clip.get("header") or {}
    if not header.get("id") or header.get("cue"):
        return                                   # no id, no receipt can match it: never due
    if clip.get("barged"):
        return                                   # a barge cut it: its deadline runs from the barge, and it is not on the air
    rate = header.get("sample_rate") or config.TARGET_SR
    try:
        dur = max(len(clip.get("pcm") or b""), int(header.get("bytes") or 0)) / 2 / float(rate)
    except (TypeError, ValueError, ZeroDivisionError):
        dur = 0.0
    now = time.time()
    start = max(now, state.air_until)
    state.air_until = start + dur
    clip["sent_at"] = now
    clip["due"] = state.air_until + config.RECEIPT_MARGIN_S


def _barged_unheard(state: TunnelState, lane: str, clip: dict) -> None:
    """A clip he barged over drew no receipt by its deadline: retire it as cut with nothing heard, and tell its agent,
    so it answers what he has said since and re-says only what still matters (the `BARGE_UNHEARD_FATE` "cut"
    ruling). Stamped `played` with `no_receipt`, the same record a cut receipt leaves."""
    heard = state.lane_played.setdefault(str(lane), [])
    heard.append(_barged_cut_record(state, lane, clip))
    del heard[:-config.UNDELIVERED_MAX]


def _barged_cut_record(state: TunnelState, lane: str, clip: dict, **why: Any) -> dict:
    """The `lane_played` record of a barged clip given its "cut" fate, stamped; shared by the sweep and the restart."""
    cid = str((clip.get("header") or {}).get("id") or "")
    timing.stamp(state.session, "played", clip=cid, lane=lane, cut="barge_in", heard_s=0.0, no_receipt=True, **why)
    _owed_fate(state, cid, heard=False)
    state.clip_owner.pop(cid, None)
    text = state.clip_text.pop(cid, "") or str((clip.get("header") or {}).get("text") or "")
    return {"clip": cid, "text": text, "played_at": round(time.time(), 1), "cut": "barge_in", "heard_s": 0.0}


async def _return_overdue(state: TunnelState, now: float | None = None) -> list[str]:
    """Clips sent with no receipt by their deadline go back on their lane's hold, unheard: the hand goes up and that
    lane's next watch reports them (mizar's G2; JJ "I didn't hear this last turn. I don't know why
    he didn't play."). Matched by id, so a receipt arriving later still retires the returned copy (`_clip_played`
    sweeps the holds too) and he never hears it twice. Returns the ids put back."""
    now = time.time() if now is None else now
    back: list[str] = []
    overtaken = False

    def unheard(c: dict) -> dict:
        """`c` as it goes back on its hold. One sent before he came back (the orb on, a page back) is part of what plays
        now that he is: marked like the rest, or alone it would wait for his next turn."""
        clip = {"header": dict(c.get("header") or {}), "pcm": c.get("pcm") or b"", "at": c.get("at"), "unheard": True}
        if c.get("half") or float(c.get("sent_at") or now) < state.back_at:
            clip["chain"] = clip["resend"] = True
        if c.get("sent") is False:               # released and never sent: still first to go, and its sender must not
            clip["chain"] = clip["resend"] = True
            c["handed_back"] = "overdue"
        return clip

    # A clip he barged over with no receipt by its deadline gets its fate (`BARGE_UNHEARD_FATE`): "cut" retires it as
    # cut with nothing heard and tells its agent; "return" puts it on its lane's hold, unheard, like any late clip.
    # One a DISCONNECT left with no receipt always goes back on its hold.
    for cid, rec in list(state.barged_inflight.items()):
        c, lane = rec["clip"], rec["lane"]
        if c.get("due") is None or now <= c["due"]:
            continue
        if rec.get("why") == "disconnect" and c.get("streaming"):
            continue                             # still rendering: a later pass puts it back whole, never its first pieces
        state.barged_inflight.pop(cid, None)
        if rec.get("why", "barge") == "barge" and config.BARGE_UNHEARD_FATE == "cut":
            _barged_unheard(state, lane, c)
            continue
        if _overtaken(state, lane, c):
            _no_receipt(state, lane, c)
            overtaken = True
            continue
        held = state.lane_held.setdefault(lane, [])
        if not any((h.get("header") or {}).get("id") == cid for h in held):
            _hold_in_order(held, unheard(c))
            back.append(cid)
            timing.stamp(state.session, "clip_unheard", id=cid, lane=lane, late_s=round(now - float(c["due"]), 1),
                         sent_s_ago=round(now - float(c.get("sent_at") or now), 1), after=rec.get("why", "barge"))
            await _broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(held),
                                          "split": state.lane_split_for(lane)})
    for lane, clips in list(state.lane_inflight.items()):
        late = [c for c in clips if c.get("due") is not None and now > c["due"]]
        if not late:
            continue
        kept = [c for c in clips if c not in late]
        if kept:
            state.lane_inflight[lane] = kept
        else:
            state.lane_inflight.pop(lane, None)
        held = state.lane_held.setdefault(lane, [])
        for c in late:
            cid = str((c.get("header") or {}).get("id") or "")
            if any((h.get("header") or {}).get("id") == cid for h in held):
                continue                         # already back (a barge or a switch got there first)
            if _overtaken(state, lane, c):
                _no_receipt(state, lane, c)
                overtaken = True
                continue
            _hold_in_order(held, unheard(c))
            back.append(cid)
            timing.stamp(state.session, "clip_unheard", id=cid, lane=lane,
                         late_s=round(now - float(c["due"]), 1), sent_s_ago=round(now - float(c.get("sent_at") or now), 1))
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(held),
                                      "split": state.lane_split_for(lane)})
        # No receipt is coming for these, and a lane is released only once nothing of it is on the air (the `played`
        # handler): with nothing of it left, it is released here, or it would read speaking with the barge gate open.
        if not state.lane_inflight.get(lane):
            if state.lane_states.get(lane) == "speaking":     # never over a newer state (synthesizing its next clip)
                await _set_agent_state(state, "idle", lane)
            if state.speaking_lane == lane:
                state.speaking_lane = None
    if back or overtaken:
        # A lost receipt must not stall a flush in progress (vela): the next one goes (`_release_next`).
        await _release_next(state, "overdue")
    await _parking_expired(state)
    return back


async def _receipt_sweep_loop(app: web.Application) -> None:
    """Every RECEIPT_SWEEP_S, over every session: a clip past its receipt deadline comes back unheard."""
    base: TunnelState = app["state"]
    while True:
        await asyncio.sleep(config.RECEIPT_SWEEP_S)
        for st in list(base.hub.sessions.values()):
            try:
                await _return_overdue(st)
            except Exception as exc:  # noqa: BLE001 — a bad pass must not end the loop
                st.fail("transport", f"receipt sweep failed: {exc}")
            try:
                await _native_ready_bound(st)   # a phone player whose report never matched stops holding his replies
            except Exception as exc:  # noqa: BLE001
                st.fail("transport", f"phone player bound check failed: {exc}")


def _live_seen(st: Any) -> bool:
    """Is a page of his on screen, by the board's own test (board_period): a page socket is connected, and one counts
    as on screen or has never said (taken to be)? No page connected at all is nobody seeing anything."""
    clients = getattr(st, "clients", None) or ()
    native = getattr(st, "native_clients", None) or {}
    if not any(ws not in native for ws in clients):
        return False
    return board_period(getattr(st, "page_views", None) or {}, time.time(), _pages_unreported(st)) == FLEET_REFRESH_S


def _live_wake(st: Any) -> None:
    hub = getattr(st, "hub", None)
    if hub is not None:
        hub.live_wake.set()


async def _live_schedule_pass(st: TunnelState, last: dict, now: float | None = None,
                              wall: float | None = None) -> list[dict]:
    """Run each live frame action that is due on its schedule (live.schedule), one at a time, off the loop, through
    the same `live.act` as a tap: pinned, from the manifest, at the version it reads, rate-capped; stamped
    `live_action` as `schedule`. DUE BY THE FRAME'S OWN DATE (mizar-style review on a47a763): when its data was last
    written or confirmed (live.signature) is `every_s` ago, so a restart neither resets the clock nor reruns a fresh
    board, and a refresh his open page made counts. `last` maps (session, lane, frame, action) to this process's last
    try, so a run that fails (untrusted, a broken script) is retried every `every_s`, not every tick. `now` is the
    monotonic clock, `wall` the file clock; both injectable for tests. Returns what it ran."""
    from . import live
    from .canvas.server import canvas_root
    session = st.session or "main"
    root = canvas_root(session)
    loop = asyncio.get_running_loop()
    items = await loop.run_in_executor(None, live.schedule, root)
    seen = _live_seen(st)
    ran: list[dict] = []
    for lane, frame, action, every in items:
        # (nobody can see a board while no page of his is on screen: it still runs, at most LIVE_UNSEEN_EVERY_S apart)
        every = every if seen else max(every, config.LIVE_UNSEEN_EVERY_S)
        t = time.monotonic() if now is None else now
        w = time.time() if wall is None else wall
        key = (session, lane, frame, action)
        if key in last and t - last[key] < every:
            continue
        folder = root / lane / (frame + live.FOLDER_SUFFIX)
        sig = live.signature(folder)
        # A file dated in the FUTURE (a clock set back, a folder copied from a machine ahead) is due, not fresh:
        # otherwise it would neither run nor age off the canvas until the clock caught up.
        if sig and 0 <= w - sig[0] / 1e9 < every:
            continue
        last[key] = t
        v = live.read_data(folder).get("version")
        version = v if isinstance(v, int) and not isinstance(v, bool) else 0
        ctx = {**_live_ctx(st), "who": live.SCHEDULE_WHO, "session": session, "viewport": _live_viewport(session, lane)}
        out = await loop.run_in_executor(None, live.act, root / lane, frame, action, {}, ctx, version)
        err = out.get("error") or {}
        try:
            timing.stamp(session, "live_action", who=live.SCHEDULE_WHO, lane=lane, frame=frame, action=action, args={},
                         ok=out.get("ok"), code=err.get("code"), why=err.get("message"), ms=out.get("ms"),
                         version=out.get("version"), every_s=every)
        except Exception:  # noqa: BLE001 — the stamp is diagnostics
            pass
        ran.append(out)
    return ran


async def _live_schedule_loop(app: web.Application) -> None:
    """Every LIVE_SCHEDULE_TICK_S, over every session: the live frame actions due on their schedule."""
    base: TunnelState = app["state"]
    last: dict = {}
    while True:
        wake = base.hub.live_wake
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), config.LIVE_SCHEDULE_TICK_S)
        wake.clear()
        for st in list(base.hub.sessions.values()):
            try:
                await _live_schedule_pass(st, last)
            except Exception as exc:  # noqa: BLE001 — a bad pass must not end the loop
                st.fail("live", f"live schedule failed: {exc}")


async def _start_live_schedule(app: web.Application) -> None:
    if app.get("port") is not None:      # a real serve only, like the other loops
        app["live_schedule_task"] = asyncio.create_task(_live_schedule_loop(app))


async def _stop_live_schedule(app: web.Application) -> None:
    task = app.get("live_schedule_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _start_receipt_sweep(app: web.Application) -> None:
    if app.get("port") is not None:      # a real serve only, like the other loops
        app["receipt_sweep_task"] = asyncio.create_task(_receipt_sweep_loop(app))


async def _stop_receipt_sweep(app: web.Application) -> None:
    task = app.get("receipt_sweep_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _settle_barge_cut(state: TunnelState, worded: bool, closed_at: float) -> None:
    """His utterance has been transcribed: it decides the clip the barge cut (`state.barge_cut`, set in `_maybe_barge`).

    Words, and the barge was real: the clip stays dropped as heard (spec 025). No words, and it was a sound, not him:
    the clip goes back on its lane's hold, whole, and plays again from the start when this turn ends
    (`_release_live_hold`). He heard a reply stop for no reason ("Playback stopped mid. Turn."), and a sound he never
    meant as an interruption must not cost him the reply.

    Only the utterance the barge cut into decides: one that closed before it (queued ahead) leaves it waiting, and
    one closing over BARGE_OPEN_MAX_QUIET_S after it is not that utterance, so the clip is not replayed minutes late.
    """
    cut = state.barge_cut
    if cut is None or closed_at < cut["at"]:
        return
    state.barge_cut = None
    if worded:
        return
    if closed_at - cut["at"] > config.BARGE_OPEN_MAX_QUIET_S:
        timing.stamp(state.session, "barge_cut_expired", lane=cut["lane"],
                     clip=(cut["rec"].get("header") or {}).get("id"))
        return
    # HE HAS HEARD A NEWER ONE OF ITS LANE, so nothing cut this one: his page had skipped it, and it only read as playing
    # until its deadline. Replayed, it would follow the newer one (rule 5). The barge still tracks it, and tells its agent.
    if _overtaken(state, cut["lane"], cut["rec"]):
        return
    if cut["rec"].get("streaming"):
        # STILL STREAMING (a barge early in a long reply finds most of it unrendered). Its record holds only the
        # pieces so far, so the stream's end returns it once it is whole (`_speak`).
        cut["rec"]["return_when_whole"] = cut["lane"]
        # ON ITS WAY BACK meanwhile, like one taken back before it was sent: nothing newer of its lane goes first
        # (`_parking`, rule 5), and the sweep doesn't tell its agent it was cut when it is about to play again.
        cid = str((cut["rec"].get("header") or {}).get("id") or "")
        state.barged_inflight.pop(cid, None)
        _coming_back(state, cut["lane"], cid)
        return
    await _return_barge_cut(state, cut["lane"], cut["rec"])


async def _return_barge_cut(state: TunnelState, lane: str, rec: dict) -> None:
    """Put a clip a wordless barge cut back on its lane's hold, in the order it was said: older than what was queued behind
    it, newer than one its page had dropped before it."""
    # (its stale send fields need no clearing: `_flush_lane_held` resets `sent`, `chain` and `handed_back`, and
    # `_mark_due` sets `due` again when it goes out)
    # 🔴 THE REPLAY IS A NEW PLAY, SO IT GOES OUT UNDER A NEW ID. Every page plays every clip, and a receipt from any of
    # them retires it (heard anywhere is heard, spec 032): under the old id, a slow second page's cut receipt for the
    # FIRST play, landing after the replay went out, retired the replay, and nothing brought it back (mizar's E2).
    # `replay_of` names the first play; a full play of the replay resolves its phone notice too (the `played` handler).
    header = dict(rec.get("header") or {})
    # THE REPLAY TAKES THE CLIP FROM THE BARGE'S TRACKING (`track="barge"`, `barged_inflight`): left there, with no
    # receipt the sweep would give it the barge's fate (`BARGE_UNHEARD_FATE`) after it has gone back on the hold, and
    # tell its agent it was cut while it is about to play again.
    state.barged_inflight.pop(str(header.get("id") or ""), None)
    state.parking = [p for p in state.parking if p["id"] != header.get("id")]     # (one that was still being made)
    rec.pop("barged", None)
    first = str(header.get("replay_of") or header.get("id") or "")
    state.replays += 1
    header.update({"id": f"{first}-r{state.replays}", "replay_of": first})
    rec["header"] = header
    state.replay_of[header["id"]] = first
    if len(state.replay_of) > 64:
        state.replay_of.pop(next(iter(state.replay_of)))
    if header.get("text"):
        state.clip_text[header["id"]] = str(header["text"])
    # A stream ending after the barge marked it due, moving the play clock out by its whole length; nothing of it is
    # on the page, so the clock comes back down as `_return_inflight` brings it down, or the replay's receipt would
    # be due that much later.
    if not _on_air(state):
        state.air_until = min(state.air_until, time.time())
    _hold_in_order(state.lane_held.setdefault(lane, []), rec)
    timing.stamp(state.session, "barge_cut_returned", lane=lane, clip=(rec.get("header") or {}).get("id"))
    await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                  "waiting": len(state.lane_held.get(lane, [])),
                                  "split": state.lane_split_for(lane)})


async def _return_inflight_on_disconnect(state: TunnelState) -> None:
    """A page went away: every session's in-flight clips come back (spec 059: one sent before a switch is still on the
    page), and the clip on its speaker is tracked until a receipt or its deadline (`track="disconnect"`)."""
    hub = getattr(state, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [state]):
        try:
            await _return_inflight(st, track="disconnect")
        except Exception as exc:
            state.fail("transport", f"return in-flight on disconnect failed: {exc}")


def _sent_clip(state: TunnelState, clip_id: str) -> tuple[str, dict] | None:
    """The lane and record of a clip in flight that is on the wire, or None."""
    return next(((lane, c) for lane, clips in state.lane_inflight.items() for c in clips
                 if (c.get("header") or {}).get("id") == clip_id and c.get("sent") is not False), None)


def _sounds_on(state: TunnelState, clip_id: Any, socks: list) -> None:
    """Note that `clip_id` may be sounding on `socks` too. Bounded: a clip that never gets a receipt must not pile up."""
    if not clip_id:
        return
    on = state.clip_on.setdefault(str(clip_id), weakref.WeakSet())
    for ws in socks:
        try:
            on.add(ws)
        except TypeError:                            # a socket that cannot be weakly referenced
            pass
    for stale in list(state.clip_on)[:-64]:
        del state.clip_on[stale]


def _sounds_elsewhere(state: TunnelState, clip_id: Any, ws: Any) -> bool:
    """Whether `clip_id` may still be sounding on a client other than `ws`. A page that said it makes no sound doesn't
    count (`silent_clients`): it is sent every clip and plays none."""
    return any(other is not ws and other in state.clients and other not in state.silent_clients
               for other in state.clip_on.get(str(clip_id), ()))


async def _still_playing(state: TunnelState, ws: Any, clip_id: Any) -> None:
    """A page came back and names the clip still on its speaker (its hello's `playing`): that clip is on the air again.

    🔴 OR HIS VOICE CAN'T STOP IT. A page plays on over a lost connection, but the server forgot who was speaking when
    its last page went (`_drop_client`), and with no `speaking_lane` the barge gate is shut: he talked, and the reply
    talked over him to its end. Back in flight, a barge, a receipt and the sweep treat it as any clip playing.
    Only the page knows, so a hello that names nothing the server has leaves the gate shut: his first words must not
    pass for an interruption."""
    if not isinstance(clip_id, str) or not clip_id:
        return
    kept = _sent_clip(state, clip_id)
    if kept:                                         # another client kept it in flight: its lane is known
        kept[1]["after_drop"] = True
        _sounds_on(state, clip_id, [ws])
        return
    rec = state.barged_inflight.get(clip_id)
    if rec and rec.get("why") == "disconnect":
        lane, clip = rec["lane"], rec["clip"]
        del state.barged_inflight[clip_id]
    else:
        # Back on its hold already: the sweep, a restart, or a clip that was waiting behind the one playing.
        lane, clip = next(((ln, c) for ln, held in state.lane_held.items() for c in held
                           if (c.get("header") or {}).get("id") == clip_id), (None, None))
        if clip is None:
            return
        state.lane_held[lane].remove(clip)
        if not state.lane_held[lane]:
            del state.lane_held[lane]
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane, "waiting": len(state.lane_held.get(lane, [])),
                                      "split": state.lane_split_for(lane)})
    for mark in ("barged", "cut", "chain", "resend", "unheard", "handed_back", "due", "half"):
        clip.pop(mark, None)
    clip["sent"] = clip["after_drop"] = True         # its agent's next reply waits for its end (`behind` in `_speak_now`)
    _sounds_on(state, clip_id, [ws])
    state.lane_inflight.setdefault(lane, []).insert(0, state.hand_to_client(clip))
    if not clip.get("streaming"):
        _mark_due(state, clip)                       # how much is left isn't known: at most all of it
    state.clip_owner[clip_id] = lane
    state.speaking_lane = lane
    timing.stamp(state.session, "still_playing", clip=clip_id, lane=lane)
    await _set_agent_state(state, "speaking", lane)


async def _half_ended(state: TunnelState, ws: Any, clip_id: Any) -> None:
    """What a page had of a reply cut in half by a lost connection has played out. Once it sounds nowhere else either, the
    gate shuts, and the whole clip goes back on its hold at the sweep's next pass, as one a disconnect left does."""
    found = _sent_clip(state, clip_id) if isinstance(clip_id, str) else None
    if found is None:
        return
    state.clip_on.get(clip_id, set()).discard(ws)
    if _sounds_elsewhere(state, clip_id, ws):
        return
    lane, clip = found
    state.lane_inflight[lane] = [c for c in state.lane_inflight[lane] if c is not clip]
    if not state.lane_inflight[lane]:
        del state.lane_inflight[lane]
    clip["barged"] = True                            # not on the air: a stream's end sets it no new deadline
    clip["due"] = time.time()
    clip["sent_at"] = clip.get("sent_at") or clip.get("at")
    # SENT BEFORE HE CAME BACK, so it plays now that he is: said here, never worked out from the two times. The hello put
    # it on the air again and he came back in one tick of a coarse clock (16 ms on Windows before Python 3.13), and then
    # the reply waited for his next turn.
    clip["half"] = True
    state.barged_inflight[clip_id] = {"lane": lane, "clip": clip, "why": "disconnect"}
    state.air_until = min(state.air_until, time.time())
    if not state.lane_inflight.get(lane):
        await _set_agent_state(state, "idle", lane)
        if state.speaking_lane == lane:
            state.speaking_lane = None


async def _return_inflight(state: TunnelState, keep_playing: bool = True, track: str | None = None) -> int:
    """Put un-played clips back on their lane's hold, and raise the hand again (spec 022 FR3).

    `keep_playing` is whether the clip ON THE SPEAKER counts as heard (spec 026 FR3/FR4). True for
    a real interruption — he was listening to that agent and cut it off. False when he spoke to a
    DIFFERENT lane over the top of it, because then the audio had to stop but that agent was never
    answered, and its reply belongs back in its hold.

    🔴 **Called when the client is told to drop its queue.** Barge-in stops the clip he
    interrupted — that is right — but the same message empties the whole playback queue, and after
    a lane switch that queue can hold a DIFFERENT agent's replies he has not heard a word of.
    Measured 2026-08-26: three of Kepler's clips destroyed 16 seconds after he tapped to that lane.

    Returning them rather than discarding them keeps the guarantee `lane_held` was separated from
    `undelivered` to provide: **nothing an agent said is lost without somebody being told.** He
    interrupted the lane that was speaking; he did not interrupt one he cannot hear.
    """
    returned = 0
    # Read ONCE, before anything is handed back: `playing_clip` is derived from `lane_inflight`,
    # so consulting it while emptying that store would answer a different question each pass.
    playing = state.playing_clip
    # 🔴 A BARGE KEEPS TRACKING THE CLIP IT TAKES AS PLAYING, until its receipt (the clip-queue monitor's rule 1).
    # Counting it heard is spec 025's call, but it is the server's GUESS: a streamed reply cut before its first piece
    # began played nothing and drew no receipt, and dropped from tracking here, nothing ever gave it a fate (seen
    # twice live). Kept in `barged_inflight`, marked `barged`, its receipt
    # retires it as any receipt does, and with none by its deadline the sweep gives it `BARGE_UNHEARD_FATE`
    # (`_barged_unheard`). Its deadline runs from the barge: it will not play any further.
    # ...AND A DISCONNECT THE SAME WAY (`track="disconnect"`): a page that went away mid-clip
    # sends no receipt from that socket, so the clip on its speaker was dropped as heard, unreported. Tracked the same,
    # its fate is the hold, unheard: the server already holds clips for a closed channel until he is back. A receipt
    # from another device that did play it still retires it.
    if track and keep_playing and playing:
        for lane, clips in state.lane_inflight.items():
            for c in clips:
                if (c.get("header") or {}).get("id") == playing and c.get("sent") is not False:
                    c["barged"] = True
                    c["due"] = time.time() + config.RECEIPT_MARGIN_S
                    state.barged_inflight[playing] = {"lane": lane, "clip": c, "why": track}
    for lane, clips in list(state.lane_inflight.items()):
        # 🔴 A CLIP NOT YET ON THE WIRE IS NOT THE HOLD'S TO TAKE. It is in flight from the moment its sender
        # starts waiting for the clip lock, and its sender will still send it. Parked here as well, a flush
        # sent it a second time (and a stream's copy held only its first piece): found by the 2026-11-17
        # verifier, made likelier by the live-lane release. So it is only MARKED, and its sender, once it
        # has the lock, parks it whole instead of sending (`_park_handed_back`).
        for c in clips:
            if c.get("sent") is False:
                c["handed_back"] = True
                _coming_back(state, lane, (c.get("header") or {}).get("id"), c if c.get("released") else None)
            elif track != "disconnect":      # the pages dropped it; on a disconnect another page may still be playing it
                c["cut"] = True
        clips = [c for c in clips if c.get("sent") is not False]
        # 🔴 NEVER RETURN THE CLIP THAT WAS PLAYING (spec 025). He HEARD it — that is what he
        # interrupted — and stopping it is exactly what makes the browser fire `onended` and send
        # its receipt, so that receipt is milliseconds behind this code and finds nothing left to
        # release. Returning it replays a turn he has already heard AND strands the state machine
        # on "speaking". Everything QUEUED BEHIND it never reached his ears, and that is what has
        # to come back.
        #
        # ⚠ Unless he was talking to somebody ELSE over it (spec 026 FR4), in which case this clip
        # was interrupted by a conversation it is not part of and has to come back like the rest.
        if keep_playing:
            clips = [c for c in clips if (c.get("header") or {}).get("id") != playing]
        if not clips:
            continue
        # Oldest first, ahead of anything that arrived while they were in flight.
        state.lane_held[lane] = clips + state.lane_held.get(lane, [])
        _prune_lane_held(state, lane)
        returned += len(clips)
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                      "waiting": len(state.lane_held.get(lane, [])),
                                      "split": state.lane_split_for(lane)})
    state.lane_inflight.clear()
    # THE PAGE'S QUEUE IS EMPTY NOW, so its play clock comes down with it (mizar's N2, vela 10:06): left at the end
    # of the dropped clips, it pushed the next clip's receipt deadline out by their whole length, and a clip the app
    # then dropped came back that much later.
    state.air_until = min(state.air_until, time.time())
    if returned:
        timing.stamp(state.session, "inflight_returned", count=returned)
    return returned


def _hold_kept(state: TunnelState, lane: str) -> bool:
    """Whether a page coming back by itself must leave `lane`'s hold alone: a barge holds it, or he said something to
    the lane that it has not read, and the clips are older than his words."""
    waiting = state.lane_awaiting_read.get(lane)
    return _barge_holds(state) or (waiting is not None and state.lane_consumed.get(lane, -1) < waiting)


async def _undelivered_to_holds(state: TunnelState) -> None:
    """Put what was said to nobody on the hold of the lane and session that said it, in said order, hands up."""
    queued, state.undelivered = state.undelivered, []
    raised: list[tuple[TunnelState, str]] = []
    for clip in queued:
        hub = getattr(state, "hub", None)
        owner = (hub and hub.sessions.get(clip.get("session") or "")) or state
        lane = str(clip.get("lane") or owner.lanes.default)
        if lane == lanes_mod.BROADCAST:
            lane = owner.lanes.current
        _hold_in_order(owner.lane_held.setdefault(lane, []),
                       {"header": dict(clip["header"]), "pcm": clip["pcm"], "at": clip["at"]})
        if (owner, lane) not in raised:
            raised.append((owner, lane))
    for owner, lane in raised:
        await _broadcast_json(owner, {"type": "lane_waiting", "lane": lane, "waiting": len(owner.lane_held.get(lane, [])),
                                      "split": owner.lane_split_for(lane)})


async def _flush_undelivered(state: TunnelState, orb_on: bool = False) -> int:
    """Deliver everything that was said while nobody was listening, oldest first.

    🔴 **HE IS BACK, SO ALL OF HIS LIVE LANE PLAYS NOW**, his own rule: what was said to nobody and what the lane's
    hold already had, one after another, whatever their age. Nothing waits for his next turn or for the agent to look:
    it keeps them true while he is away (`clips_waiting`, `edit`, `retract`), and an edit is synthesized at once, so
    nothing renders now. Holding back the old ones made him wait in silence for clips he knew were there. `orb_on`: he turned it on
    himself, which plays even what is older than words of his the lane has not read; a socket coming back by itself in
    the middle of a conversation leaves those, and what a barge holds, where they are.

    🔴 **THE LANE IS RE-TESTED HERE, AND THAT IS SPEC 026 FR5.** `_speak` checks `off_lane` BEFORE
    queueing, so this store only ever holds clips for the lane that was live at the time. The flush
    then played all of them into whatever lane is live NOW — so a reply his phone missed while he
    was talking to Magnus arrived in the middle of a conversation with Atlas.

    ⚠ This is spec `012` TC3 in the sibling queue. The enqueue site says the two stores are
    *"DELIBERATELY NOT"* shared so this bug is not inherited — and the flush side never got the
    check the hold side has. **A guarantee enforced on one side of a queue is not a guarantee**,
    which is the same lesson spec `022` learned about `lane_held`.

    🔴 **AND THE ORB IS RE-TESTED HERE (spec 036).** A new SOCKET also flushes (`handle_ws`), and that
    flush used to ignore `channel_open`: on 2026-10-09 his app's socket reconnected at 13:10:38 with the
    orb still off, the flush sent the held "Enjoy lunch" clip, and the app played it. JJ: *"I had the orb
    turned off and you still spoke to me."* A closed channel holds; only opening it releases.
    """
    if not state.channel_open:
        return 0
    state.back_at = time.time()
    queued, state.undelivered = state.undelivered, []
    lanes_parked: set[str] = set()
    parked_n = 0
    sent_ids: list[str] = []
    for_him: dict[str, list[dict]] = {}    # his lane's clips, by lane, to go out one at a time
    for clip in queued:
        header = dict(clip["header"])
        # Say how long it waited. A reply arriving 90 seconds after the question, with no
        # acknowledgement that time passed, reads as the agent being slow rather than the phone
        # having been asleep.
        header["delayed_s"] = round(time.time() - clip["at"], 1)
        # SPEC 059: the queue is the page's, shared by every session. A clip from a session the page
        # no longer shows goes to THAT session's hold, like any clip said there while he was away.
        owner_state = getattr(state, "hub", None) and state.hub.sessions.get(clip.get("session") or "")
        if owner_state is not None and owner_state is not state:
            olane = str(clip.get("lane") or owner_state.lanes.default)
            owner_state.lane_held.setdefault(olane, []).append(
                {"header": header, "pcm": clip["pcm"], "at": clip["at"]})
            _prune_lane_held(owner_state, olane)
            parked_n += 1
            continue
        lane = str(clip.get("lane") or state.lanes.default)
        if lane != state.lanes.current and lane != lanes_mod.BROADCAST:
            # He has moved on. Park it where the hand can be raised, exactly as `_speak` would have
            # done had he been on this lane when it was composed — not played at him mid-sentence
            # with another agent.
            state.lane_held.setdefault(lane, []).append(
                {"header": header, "pcm": clip["pcm"], "at": clip["at"]})
            _prune_lane_held(state, lane)
            lanes_parked.add(lane)
            parked_n += 1
            continue
        # 🔴 FOR HIS LANE, THROUGH THE SAME ONE-AT-A-TIME QUEUE AS A HELD CLIP (vela). This sent every
        # clip to the page at once, and at 23:00 five clips 1.5 to 6.7 hours old went out together, beyond the reach of
        # `retract`. Now they join the live lane's hold, oldest first, and `_flush_lane_held` sends the first; the
        # rest follow on receipts (`_release_next`), so until each is on his speaker the agent can still review it
        # (`held`), drop it or edit it. Every sender sets the barge gate and pushes the cue there.
        key = state.lanes.current if lane == lanes_mod.BROADCAST else lane
        for_him.setdefault(key, []).append({"header": header, "pcm": clip["pcm"], "at": clip["at"]})
    # 🔴 ALL OF IT PLAYS, OLDEST FIRST, WITH WHAT THE HOLD ALREADY HAD (the rule above). A socket that came back by
    # itself while a barge holds his lane, or past words of his it has not read, plays only what was said to nobody,
    # and of that only what is older than anything that stays.
    live: str = state.lanes.current
    if orb_on:
        state.lane_awaiting_read.pop(live, None)      # `_release_next` would stop the rest behind it
    kept = _hold_kept(state, live)
    keys = list(for_him)
    if live and not kept and live not in for_him:
        keys.append(live)
    for key in keys:
        clips = sorted(for_him.get(key, []), key=lambda c: c["at"])
        if kept:
            # ...EXCEPT BEHIND AN OLDER ONE THAT STAYS: an agent's clips reach him in the order it said them (rule 5), so a
            # newer one waits there with it. (A held intent holds back nothing, as in `_speak`.)
            stays = state.lane_held.get(key, [])
            oldest = min((c.get("at") or 0 for c in stays if not (c.get("header") or {}).get("intent")), default=None)
            behind = [c for c in clips if oldest is not None and c["at"] > oldest]
            for c in behind:
                _hold_in_order(stays, c)
            if behind:
                clips = [c for c in clips if c not in behind]
                parked_n += len(behind)
                lanes_parked.add(key)
        sent_ids.extend(str((c.get("header") or {}).get("id") or "") for c in clips)
        held = state.lane_held.get(key, [])
        play = clips if kept else sorted([*held, *clips], key=lambda c: c.get("at") or 0)
        if not play:
            continue
        for c in play:
            c["chain"] = c["resend"] = True      # his mute holds these no more than a live reply (`_release_next`)
        state.lane_held[key] = play + held if kept else play
        await _flush_lane_held(state, key, start=False)   # sends the oldest; the rest follow on receipts
    for lane in lanes_parked:
        timing.stamp(state.session, "undelivered_parked", lane=lane,
                     depth=len(state.lane_held.get(lane, [])))
        await _broadcast_json(state, {"type": "lane_waiting", "lane": lane,
                                      "waiting": len(state.lane_held.get(lane, [])),
                                      "split": state.lane_split_for(lane)})
    # ⚠ **DELIVERED, NOT DEQUEUED.** The caller broadcasts this as `resumed.delivered` and the page
    # tells him that many replies just arrived; counting the parked ones would announce audio he is
    # not about to hear. The hand going up on their lanes is how those are reported.
    parked = parked_n
    if queued:
        timing.stamp(state.session, "undelivered_flushed",
                     count=len(queued) - parked, parked=parked, ids=sent_ids)
    return len(queued) - parked


def _echo_on_air(state: TunnelState, header: dict[str, Any]) -> None:
    """Restart a clip's echo window when its audio actually goes to a page (echo.py).

    `sent_at` was stamped at `say`, but a clip held while the orb was off plays when he reopens it,
    which can be many minutes later. Measured from the `say`, it had aged out of `echo.candidates`
    before it played, so its echo became his turn. JJ, after two of magnus's held
    clips were logged as his turns: *"I thought we had already fixed the echo coming from your own
    speakers into the microphone."* So the window runs from the moment it is on the air, and a clip
    trimmed from the list while it waited goes back in."""
    recent = getattr(state, "recent_spoken", None)       # absent on the tests' minimal states
    if recent is None or not header.get("text") or header.get("cue"):
        return
    clip_id = header.get("id")
    now = time.time()
    for r in recent:
        if r.get("id") == clip_id:
            r["sent_at"] = now
            r["played_at"] = None
            return
    recent.append({"id": clip_id, "text": header["text"], "sent_at": now, "played_at": None})
    del recent[:-32]


def _keep_clip_frame_fresh(state: TunnelState, lane: str | None, show: str) -> None:
    """A clip about frame `show` was accepted or is about to play: the frame is on his page and counts as
    shown, which is also what the say gate measures on this lane's next say."""
    from .canvas import server as _canvas
    st = _canvas.state(state.session)
    flane = lane or _canvas.DEFAULT_LANE     # the canvas's own name for a laneless call (`main`)
    if _canvas.keep_fresh(flane, show, st):
        _canvas._mark_shown(flane, show, st)


def _show_clip_frame(state: TunnelState, lane: str | None, show: str, said_at: float | None = None) -> None:
    """A say about frame `show` was accepted: keep it fresh, and bring the camera if he is on that lane,
    unless the canvas was closed after this say was sent."""
    from .canvas import server as _canvas
    _keep_clip_frame_fresh(state, lane, show)
    _canvas.look_for_clip(lane or _canvas.DEFAULT_LANE, show, _canvas.state(state.session), said_at)


async def _send_clip(state: TunnelState, header: dict[str, Any], pcm: bytes,
                     inflight: dict | None = None) -> bool:
    """Send one clip's header and its bytes as an indivisible pair.

    The lock is the whole function. Everything that puts audio on the wire goes through here so
    there is exactly one place the pairing can be reasoned about — a second sender that forgot
    to take the lock would reintroduce the bug silently.

    🔴 **A WHOLE CLIP NEVER SAYS `streamed`.** `_send_streamed` stamps `streamed: true` on the header it
    keeps, so a streamed reply that comes back to a hold (barge-in) and goes out again from here carried
    it: the page opened a stream, played the one piece, and waited forever for an `audio_end` this sends
    none of. No receipt, and every clip behind it stuck. 2026-11-17: magnus's clip 111, flushed at 15:26:16,
    played and was never receipted, and clip 123 never played.

    `inflight` is the clip's in-flight record, when it has one: it becomes `sent` only here, under the lock,
    and a record barge-in handed back while this waited for the lock is NOT sent (returns False), so the
    caller parks it instead (`_park_handed_back`).
    """
    if header.get("streamed"):
        header = {k: v for k, v in header.items() if k != "streamed"}
    async with state._clip_lock:
        if inflight is not None:
            if inflight.get("handed_back"):
                return False
            inflight["sent"] = True
            inflight.pop("due", None)          # its receipt's own deadline is set once it is out whole (`_mark_due`)
        _echo_on_air(state, header)
        # A clip held for a `--show` frame can wait past the frame's expiry, and he is about to hear about
        # it: it goes back on the page first. Here, so a flush, a re-send and a live clip all do it.
        if header.get("show") and not header.get("cue"):
            _keep_clip_frame_fresh(state, header.get("lane"), str(header["show"]))
        socks = _listening(state)              # the header and its bytes go to the same sockets
        if not header.get("cue"):
            _sounds_on(state, header.get("id"), socks)
        _mark_clip_look(header)
        await _broadcast_json(state, header, to=socks)
        # N2 (mizar, vela): the look reached the sockets this clip went to, not every client
        _clip_look_sent(state, header, sum(1 for ws in socks if ws in state.clients))
        went: list[dict[str, Any]] = []
        for ws in socks:
            if ws not in state.clients:
                continue                       # dropped while the header went out
            try:
                await ws.send_bytes(pcm)
                went.append(_client_source(state, ws))
            except Exception:
                state.clients.discard(ws)
    # WHO IT WENT TO (mizar's G3): the flush logged a count, so a clip the app dropped left no trace of which
    # socket had it. Every send names each socket it reached, so a missing receipt points at one.
    if not header.get("cue"):
        # A clip sent whole starts as it is sent: the same mark a streamed clip gets at its first piece, so one name
        # says when any clip began going out to him.
        timing.stamp(state.session, "clip_started", id=header.get("id"), lane=header.get("lane"))
        timing.stamp(state.session, "clip_sent", id=header.get("id"), lane=header.get("lane"), to=went)
    # THE AGENT'S HALF OF THE TRANSCRIPT, ON DISK (JJ, phone after the laptop: "the turns
    # that I did while in the computer are not showing up here, why"). His turns were always in the
    # turn log, but a reply existed only in the browser that played it, so a second device showed a
    # one-sided — or empty — conversation. Logged HERE because every clip that reaches a page goes
    # through this function exactly once; a cue is punctuation and carries no text.
    if header.get("text") and not header.get("cue"):
        _log_said(state.session, header)
    return True


def _mark_clip_look(header: dict[str, Any]) -> None:
    """A clip about a frame (`say --show`) moves his camera when it plays: give that look its `at`, on the server's
    clock like a `point --look`'s, so the page's outcome joins its send (vela: 161 clip looks since
    reported `at: null` and could be matched only by wall time). A re-send is a new look with a new `at`."""
    if header.get("show") and not header.get("cue"):
        header["look_at"] = time.time()


def _clip_look_sent(state: TunnelState, header: dict[str, Any], delivered_to: int) -> None:
    """`canvas_look_sent` for a clip's look, as canvas.server._publish_look stamps a `point --look`. Never stops the
    clip it describes."""
    if not header.get("look_at"):
        return
    try:
        from .canvas import server as _canvas
        _canvas.look_reached(_canvas.state(state.session), header["look_at"], delivered_to)
    except Exception:  # noqa: BLE001 — the verdict is a courtesy; the clip goes regardless
        pass
    try:
        timing.stamp(state.session, "canvas_look_sent", event="clip", lane=header.get("lane"), at=header["look_at"],
                     target=str(header.get("show") or "")[:80], delivered_to=delivered_to)
    except Exception:  # noqa: BLE001
        pass


async def _send_streamed(state: TunnelState, header: dict[str, Any], first: bytes,
                         stream, priority, inflight: dict | None = None) -> bytes | None:
    """Send a clip piece by piece as it synthesizes; return the whole PCM.

    The header goes out with `streamed: true` and no byte count, then the first piece, then each
    later piece the moment it renders, then `{"type": "audio_end", "id"}`. The page starts playing
    on the first piece (`playStream` in shell.html), so he hears a reply ~0.2 s after synthesis
    starts instead of after its last piece.

    🔴 **THE CLIP LOCK IS HELD FOR THE WHOLE STREAM**, for the reason `_send_clip` takes it at all:
    anything that slipped between this header and its bytes — a cue, another lane's clip — would be
    read by the page as part of this reply. Holding it across synthesis delays other audio only by
    what playback would have delayed it anyway, since the page plays one clip at a time.
    Each later piece takes the synth gate again, so the live lane's priority still applies per piece.

    A clip he CUT (`inflight["cut"]`) ends here with the pieces so far, and the lock goes to the next reply: see
    `_finish_cut`.

    Returns None, having sent nothing, when barge-in handed `inflight` back while this waited for the
    lock: the caller finishes the synthesis and parks the clip whole (see `_send_clip`).
    """
    parts = [first]
    async with state._clip_lock:
        if inflight is not None:
            if inflight.get("handed_back"):
                return None
            inflight["sent"] = True
        header["streamed"] = True
        header["bytes"] = None
        _echo_on_air(state, header)
        # One set of sockets for the whole clip: a socket that says hello mid-stream must not get its tail.
        socks = _listening(state)
        _sounds_on(state, header.get("id"), socks)
        _mark_clip_look(header)
        await _broadcast_json(state, header, to=socks)
        went = [_client_source(state, ws) for ws in socks if ws in state.clients]   # who the header reached
        _clip_look_sent(state, header, len(went))   # N2: the sockets the clip went to, not every client
        await _broadcast_bytes(state, first, to=socks)
        # WHEN HIS AUDIO BEGAN GOING OUT: the header and the first piece are on the wire. `clip_sent` is stamped only
        # after the last piece, so `synthesized -> clip_sent` on a streamed clip is the rest of the synthesis, not a
        # wait: a delay read off it looked like a new hold. `synthesized -> clip_started` is the start of the clip.
        timing.stamp(state.session, "clip_started", id=header.get("id"), lane=header.get("lane"), streamed=True)
        try:
            while not (inflight or {}).get("cut"):
                nxt = await _SYNTH_GATE.run(priority, lambda: next(stream, None))
                if nxt is None:
                    break
                parts.append(nxt[0])
                if not (inflight or {}).get("cut"):
                    await _broadcast_bytes(state, nxt[0], to=socks)
        except tts.TTSError as exc:
            # A later piece failed: he has already heard the start, so end the clip where it got
            # to rather than leave the page waiting on bytes that will never come.
            state.fail("tts", str(exc))
        finally:
            await _broadcast_json(state, {"type": "audio_end", "id": header["id"]},
                                  to=[ws for ws in socks if ws in state.clients])
    # WHO IT WENT TO, for a streamed clip too (mizar's N1, vela 10:06): the common case, so without it most sends
    # left no per-socket trace. Once, at its end, naming the sockets its header reached.
    timing.stamp(state.session, "clip_sent", id=header.get("id"), lane=header.get("lane"), to=went, streamed=True)
    pcm = b"".join(parts)
    header["bytes"] = len(pcm)
    if header.get("text"):
        _log_said(state.session, header)
    return pcm


def _rest_wanted(state: TunnelState, rec: dict) -> bool:
    """Whether the unrendered rest of a clip he cut may still be played: his words have not decided it yet
    (`barge_cut`), a wordless barge gave it back, or it went back on a hold (he was talking to another lane)."""
    return bool(rec.get("return_when_whole") or (state.barge_cut or {}).get("rec") is rec
                or any(c is rec for held in state.lane_held.values() for c in held))


async def _finish_cut(state: TunnelState, rec: dict, pcm: bytes, stream, priority) -> bytes:
    """Render the rest of a clip he cut off, only while a replay may need it, and behind everything he is waiting for.

    It used to render inside `_send_streamed`, holding the clip lock: his next reply waited for all of it."""
    while _rest_wanted(state, rec):
        back = rec.get("return_when_whole") or any(c is rec for c in state.lane_held.get(state.lanes.current, []))
        try:
            nxt = await _SYNTH_GATE.run(priority if back else _CUT_PRIORITY, lambda: next(stream, None))
        except tts.TTSError as exc:
            state.fail("tts", str(exc))
            break
        if nxt is None:
            break
        pcm += nxt[0]
        _still_coming(state, (rec.get("header") or {}).get("id"))
    return pcm


async def _broadcast_bytes(state: TunnelState, data: bytes, to: list | None = None) -> None:
    for ws in (list(state.clients) if to is None else to):
        if ws not in state.clients:
            continue                           # dropped since `to` was taken
        try:
            await ws.send_bytes(data)
        except Exception:
            state.clients.discard(ws)


def _log_said(session: str, header: dict[str, Any]) -> None:
    """Append one spoken reply to `<session>.said.jsonl` — best-effort, never fails the clip."""
    try:
        os.makedirs(config.session_dir(), exist_ok=True)
        rec = {"id": header.get("id"), "lane": header.get("lane"), "text": header.get("text"),
               "wall": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        with open(store.said_path(session), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def transcript_history(session: str, limit: int = 200, before: str | None = None) -> list[dict[str, Any]]:
    """His turns and the agents' spoken replies, merged in wall-clock order, newest `limit`.

    What a page rebuilds its transcript from on load, so every device shows the same conversation
    instead of only what it happened to hear live. Each row carries a stable `key` (`t:<turn id>` /
    `c:<clip id>`) so a row that also arrives live is not rendered twice.

    `before`: a row's key; the `limit` rows just older than it, for a page that keeps only its newest rows and loads
    older ones as he scrolls up. An unknown key gives none, never the newest page again."""
    return transcript_page(session, limit, before)[0]


def transcript_page(session: str, limit: int = 200, before: str | None = None) -> tuple[list[dict[str, Any]], bool]:
    """`transcript_history`'s rows, and whether rows older than them exist (so a page knows when to stop asking)."""
    if before is not None:
        rows = _history_rows(session, None)
        at = next((i for i, r in enumerate(rows) if r["key"] == before), None)
        return ([], False) if at is None else (rows[max(0, at - limit):at], at - limit > 0)
    rows = _history_rows(session, limit)
    return rows[-limit:], len(rows) > limit


def _history_rows(session: str, limit: int | None) -> list[dict[str, Any]]:
    """Every row (limit None), or enough of the newest to fill `limit`, in wall-clock order."""
    rows: list[dict[str, Any]] = []
    tail = slice(-limit * 2, None) if limit is not None else slice(None)
    try:
        for t in store.read_turns(session)[tail]:
            if not t.get("final", True) or not t.get("text"):
                continue
            row = {"key": f"t:{t['id']}", "from": "you", "id": t["id"], "text": t["text"],
                   "lane": t.get("lane"), "addressed": bool(t.get("addressed")), "wall": t.get("wall") or ""}
            # A turn the bracket build made (it kept both readings): the page draws its "[or: ...]" as a marked
            # aside. Only then, so every other row is the same as before and a bracket he typed stays text.
            if t.get("readings"):
                row["bracketed"] = True
            rows.append(row)
    except Exception:
        pass
    for r in store.read_said(session)[tail]:
        rows.append({"key": f"c:{r.get('id')}", "from": "agent", "text": r.get("text") or "",
                     "lane": r.get("lane"), "wall": r.get("wall") or ""})
    rows.sort(key=lambda r: store.wall_order(r["wall"]))
    return rows


async def handle_history(request: web.Request) -> web.Response:
    """`GET /history` — the recent transcript for a page to rebuild from (token-gated: it is his
    conversation)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        limit = max(1, min(500, int(request.query.get("limit", "200"))))
    except ValueError:
        limit = 200
    rows, more = transcript_page(state.session, limit, request.query.get("before") or None)
    return web.json_response({"rows": rows, "more": more})


async def _push_cue(state: TunnelState, name: str, lane: str | None = None, now: bool = False) -> None:
    """Send a cue to the client. Silently no-ops on an unknown name — a missing sound must never
    be able to break a conversation. `lane`: whose cue it is; the `synthesized` cue (a reply is ready,
    the audible hand-raise) then sounds as THAT agent's own motif (JJ: "if I would somehow
    hear a cue that's unique for Orion, I would know that Orion just spoke"), unless
    COMMAND_BRIDGE_LANE_EARCONS=0. The page's branch reads `cue`, which stays the name.

    `now`: the cue marks this moment of his turn, so it plays now or not at all. A streamed reply holds the clip lock
    until its last sentence is rendered, and his turn waited on its cue there before his words were even transcribed. A sound that late would be untrue as well."""
    if not state.cues_enabled or not state.clients:
        return
    if now and state._clip_lock.locked():
        return
    if not getattr(state, "is_active", True):   # spec 059: a session he is not in makes no sound
        return
    cue_id = f"cue-{name}"
    try:
        if name == "synthesized" and lane and config.lane_earcons():
            slot = cues.earcon_slots(config.lane_earcon_pins(), [lane])[lane]
            pcm, rate = cues.render_lane(slot)
            cue_id = f"cue-{name}-{lane}"
        else:
            pcm, rate = cues.render(name)
    except KeyError:
        return
    # Cues go through the same lock as speech. A cue landing between a reply's header and its
    # bytes is the exact sequence that made a reply play tagged as a cue, with no transcript row
    # and no playback receipt — so the server believed it had spoken and the owner had heard nothing.
    await _send_clip(
        state,
        {"type": "audio_header", "id": cue_id, "sample_rate": rate,
         "bytes": len(pcm), "text": "", "cue": name},
        pcm,
    )


async def handle_cue(request: web.Request) -> web.Response:
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    name = str((body or {}).get("name") or "")
    if name not in cues.CUES:
        return web.json_response(
            {"error": f"unknown cue {name!r}", "available": cues.names()}, status=400
        )
    await _push_cue(state, name)
    return web.json_response({"played": name})


async def handle_rate(request: web.Request) -> web.Response:
    """Set speech speed and/or sentence pause at runtime. Either may be omitted.

    The owner asked whether "talk faster" could take effect mid-conversation or would need a code
    change. Holding these in server state rather than reading env per call is what makes the
    former possible — a preference the user expresses out loud should not require restarting the
    conversation to apply.

    **This endpoint does not write the settings file.** Persistence belongs to `command-bridge rate`, which
    writes `.env` and then calls this. A long-running server that edits config on disk is a
    process racing every other `command-bridge config set`, for no behaviour anyone needs.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    body = body or {}
    previous = {"speed": round(state.speech_speed, 2), "pause": state.sentence_pause}

    # SPEED, not duration. Piper's length_scale is inverted — lower means faster — and exposing
    # that leaked straight through: the owner asked for 2.0 expecting twice as fast and got half speed.
    # An API that contradicts the plain meaning of its own parameter name is a defect, so speed
    # is what crosses this boundary and the inversion lives in config.length_scale_for alone.
    raw_speed = body.get("speed", body.get("value"))     # `value` kept: the original field name
    if raw_speed is not None:
        try:
            speed = float(raw_speed)
        except (TypeError, ValueError):
            return web.json_response({"error": "speed must be a number"}, status=400)
        if not (config.SPEED_MIN <= speed <= config.SPEED_MAX):
            return web.json_response(
                {"error": f"speed must be between {config.SPEED_MIN} (half speed) and "
                          f"{config.SPEED_MAX} ({config.SPEED_MAX}x faster)"},
                status=400,
            )
        state.speech_speed = speed

    raw_pause = body.get("pause")
    if raw_pause is not None:
        try:
            pause = float(raw_pause)
        except (TypeError, ValueError):
            return web.json_response({"error": "pause must be a number"}, status=400)
        if not (0.0 <= pause <= config.PAUSE_MAX):
            return web.json_response(
                {"error": f"pause must be between 0 and {config.PAUSE_MAX} seconds"}, status=400
            )
        state.sentence_pause = pause

    return web.json_response(
        {"speed": round(state.speech_speed, 2), "pause": state.sentence_pause,
         "previous": previous}
    )


def _vision_root(state: TunnelState) -> str:
    return os.path.join(config.session_dir(), f"{state.session}.vision")


def _vision_revoke(state: TunnelState, lane: str | None, why: str, source: str | None = None) -> list[str]:
    """Take back capture consent for `lane` (None: every lane) AND delete what was captured under it (mizar, on
    214ece5: a revoke takes back what was seen). `source` None takes back the screen AND the phone camera; 'screen' or
    'phone-camera' just that one, and deletes only that source's files. Returns the lanes revoked."""
    kinds = [g for s, g in (("screen", state.vision_grants), ("phone-camera", state.camera_grants))
             if source in (None, s)]
    lanes = [lane] if lane else sorted({ln for g in kinds for ln in g})
    for ln in lanes:
        for grants in kinds:
            grants.pop(ln, None)
        _vision_watch_stop(state, ln, source, why)    # a watch ends with the grant it runs on
        folder = vision_mod.lane_folder(_vision_root(state), ln)
        if folder:
            vision_mod.forget(folder, "" if source is None else vision_mod.SOURCES[source]["file_prefix"])
    if lanes:
        timing.stamp(state.session, "vision_consent", granted=False, lanes=lanes, why=why, source=source or "all")
    return lanes


def _vision_left(grant: dict, now: float) -> float:
    """Seconds left on a grant (VISION_GRANT_S from when he said it); 0 or less: lapsed."""
    return float(grant.get("at") or 0) + config.VISION_GRANT_S - now


def _vision_expire(state: TunnelState) -> list[str]:
    """Revoke every lapsed grant, as a revoke does (its captures deleted), stamped 'lapsed'. Run whenever consent is
    touched (a phrase, a still); status never shows a lapsed grant meanwhile (snapshot)."""
    lapsed: list[str] = []
    for lanes in _vision_lapse(state).values():
        lapsed += [ln for ln in lanes if ln not in lapsed]
    return lapsed


def _vision_lapse(state: TunnelState) -> dict[str, list[str]]:
    """Revoke every lapsed grant of each source, deleting only that source's captures: {source: [lane]}. A lapsed
    camera grant leaves a live screen grant and its captures alone, and the other way round."""
    now = time.time()
    out: dict[str, list[str]] = {}
    for source, grants in (("screen", state.vision_grants), ("phone-camera", state.camera_grants)):
        for ln in [ln for ln, g in grants.items() if _vision_left(g, now) <= 0]:
            _vision_revoke(state, ln, "lapsed", source)
            out.setdefault(source, []).append(ln)
    return out


def _vision_sweep(states) -> dict[str, list[str]]:
    """Revoke every lapsed grant in these sessions, deleting its captures ({session: [lane]} of what was swept)."""
    out: dict[str, list[str]] = {}
    for st in states:
        lapsed = _vision_expire(st)
        if lapsed:
            out[st.session] = lapsed
    return out


async def _vision_sweep_loop(app: web.Application) -> None:
    """Every VISION_SWEEP_S: a lapse takes back what was seen on time, with nothing touching consent (mizar on ff31ecf).
    A failure is recorded and the loop goes on."""
    base: TunnelState = app["state"]
    while True:
        await asyncio.sleep(config.VISION_SWEEP_S)
        try:
            _vision_sweep(list(base.hub.sessions.values()))
        except Exception as exc:  # noqa: BLE001 — a bad pass must not end the loop
            base.fail("vision", f"vision sweep failed: {exc}")


async def _start_vision_sweep(app: web.Application) -> None:
    if app.get("port") is not None:      # a real serve only, like the other loops
        app["vision_sweep_task"] = asyncio.create_task(_vision_sweep_loop(app))


async def _stop_vision_sweep(app: web.Application) -> None:
    task = app.get("vision_sweep_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


_GRANT_GEN = itertools.count(1)


def _vision_voice(state: TunnelState, text: str, his_voice: bool = False) -> tuple[str, str] | None:
    """HIS CONSENT, IN HIS WORDS, CAUGHT HERE (mizar, on 214ece5: an agent-callable grant quoting any turn of his let any
    agent turn his screen on). 'hey <lane>, look at my screen' grants that lane only; 'hey <lane>, stop looking'
    revokes it; 'hey everyone, stop looking' revokes all. The whole utterance, like the voice mute; never a turn.
    A GRANT needs `his_voice` (a positive voiceprint verdict, mizar on 48f007a); without it the grant is refused,
    stamped, and ('refused', lane) is returned: the words carry on as an ordinary turn, tagged so the agent tells him
    (mizar on 1fd3238: a silent refusal reads as a grant that never came). A revoke needs nothing."""
    cmd = vision_mod.consent_command(text, _voice_names(state))
    if not cmd:
        return None
    _vision_expire(state)
    verb, lane = cmd
    if verb in ("grant", "grant_camera") and not his_voice:
        timing.stamp(state.session, "vision_consent_refused", lane=lane, why="not_his_voice",
                     source="phone-camera" if verb == "grant_camera" else "screen")
        return ("refused", lane)
    if verb in ("grant", "grant_camera"):
        # saying it again RENEWS it: VISION_GRANT_S from now (call (b)). The camera's grant is its own (slice 2).
        grants = state.camera_grants if verb == "grant_camera" else state.vision_grants
        renewed = lane in grants
        # `gen` names THIS consent: a renewal keeps it, a new grant after a revoke gets a new one, so a photo asked
        # under the old consent can tell (mizar C2 on 7d8b470)
        gen = grants[lane].get("gen") if renewed else next(_GRANT_GEN)
        grants[lane] = {"at": round(time.time(), 1), "text": text[:120], "gen": gen}
        timing.stamp(state.session, "vision_consent", granted=True, lanes=[lane], why="voice", renewed=renewed,
                     source="phone-camera" if verb == "grant_camera" else "screen")
    elif verb == "revoke_camera":
        _vision_revoke(state, lane, "voice", "phone-camera")
    else:
        _vision_revoke(state, None if verb == "revoke_all" else lane, "voice")
    return cmd


# --- keep an eye (JJ: it only wakes the agent; consent each session. vela:
# screen only for now, a bounded rate, the source and the grant's minutes in the line, visible in the shell) ----------

def _vision_watch_start(state: TunnelState, lane: str, source: str, every: Any) -> dict[str, Any]:
    """Start (or re-rate) a watch on `source` for `lane`. Needs his live grant for that source. PURE of the loop: the
    route starts the task, so tests drive ticks by hand."""
    spec = vision_mod.SOURCES.get(source)
    if spec is None:
        return {"error": f"source is one of {sorted(vision_mod.SOURCES)}", "code": "bad_request"}
    grants = state.camera_grants if source == "phone-camera" else state.vision_grants
    _vision_lapse(state)
    if lane not in grants:
        return {"error": f"he has not said 'hey {lane}, {spec['grant']}' this session", "code": "no_consent",
                "remedy": f"ask him to say: hey {lane}, {spec['grant']}"}
    if not spec.get("watch"):
        return {"error": f"{source} can be looked at once (still) but not watched yet", "code": "not_watchable"}
    try:
        every_s = max(float(spec["watch"]["min_every_s"]), float(every if every is not None else 10))
    except (TypeError, ValueError):
        return {"error": "every is seconds", "code": "bad_request"}
    key = (lane, source)
    old = state.vision_watches.get(key)
    w = {"lane": lane, "source": source, "every": every_s, "interval": every_s, "last_hash": None, "wakes": [],
         "started": round(time.time(), 1), "last_change": None, "task": None}
    if old:                                           # re-rated: keep what it has seen and its wakes
        w.update(last_hash=old["last_hash"], wakes=old["wakes"], started=old["started"],
                 last_change=old["last_change"], task=old["task"])
    state.vision_watches[key] = w
    timing.stamp(state.session, "vision_watch", lane=lane, source=source, on=True, every=every_s)
    return {"lane": lane, "source": source, "every": every_s}


def _vision_watch_stop(state: TunnelState, lane: str | None, source: str | None, why: str) -> list[str]:
    """Stop the watches for `lane` (None: all) on `source` (None: all). Cancels each loop; tells the pages."""
    gone = [k for k in state.vision_watches if (lane is None or k[0] == lane) and (source is None or k[1] == source)]
    for k in gone:
        w = state.vision_watches.pop(k)
        task = w.get("task")
        if task is not None and not task.done() and task is not _current_task():
            task.cancel()
        timing.stamp(state.session, "vision_watch", lane=k[0], source=k[1], on=False, why=why)
    if gone:
        try:
            asyncio.get_running_loop().create_task(_vision_watch_tell(state))
        except RuntimeError:
            pass                                      # no loop (a test, the sweep thread): the next hello carries it
    return [f"{a}:{b}" for a, b in gone]


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _vision_watch_live(state: TunnelState, key: tuple[str, str]) -> bool:
    """Is this watch still running on a live grant? Lapses first (a lapsed grant revokes, and the revoke stops the
    watch and tells the pages). ON THE LOOP only: it touches the grants, the watches and their tasks."""
    _vision_lapse(state)
    lane, source = key
    grants = state.camera_grants if source == "phone-camera" else state.vision_grants
    if key in state.vision_watches and lane not in grants:
        _vision_watch_stop(state, lane, source, "no_grant")
    return key in state.vision_watches


def _vision_watch_look(_key: tuple[str, str]) -> dict[str, Any]:
    """The part OFF the loop: the blacklist, one grab and its hash. Touches no state (mizar on 2460a08)."""
    return vision_mod.probe(None, config.vision_blacklist())


def _vision_watch_tick(state: TunnelState, key: tuple[str, str]) -> str:
    """ONE LOOK, all in one thread (the tests' way; the serve's loop is `_vision_watch_step`). 'stopped' (the grant
    ended: the watch goes with it), 'skipped' (a blacklisted window is up, nothing grabbed), 'baseline' (the first
    picture), 'same', 'woke' (changed: the still is kept and its lane told, once), or 'capped' (changed, but the lane
    was woken enough this window; the change waits). Never speaks."""
    if not _vision_watch_live(state, key):
        return "stopped"
    return _vision_watch_land(state, key, _vision_watch_look(key))


async def _vision_watch_step(state: TunnelState, key: tuple[str, str]) -> str:
    """One look from the serve: lapse and check ON THE LOOP, grab and hash in the executor, land ON THE LOOP. A revoke
    runs on the loop too, so it can't fall between the landing's check and its write (mizar on 2460a08)."""
    if not _vision_watch_live(state, key):
        return "stopped"
    look = await asyncio.get_running_loop().run_in_executor(None, _vision_watch_look, key)
    return _vision_watch_land(state, key, look)


def _vision_watch_land(state: TunnelState, key: tuple[str, str], look: dict[str, Any]) -> str:
    """What one look means. FIRST, in the same step as any write: the watch and its grant must still hold, since he
    may have said 'stop looking' while the grab was in flight; then nothing is written and nobody is woken."""
    lane, source = key
    grants = state.camera_grants if source == "phone-camera" else state.vision_grants
    w = state.vision_watches.get(key)
    g = grants.get(lane)
    if w is None or g is None or _vision_left(g, time.time()) <= 0:
        return "stopped"
    if "hash" not in look:
        timing.stamp(state.session, "vision_watch_look", lane=lane, source=source, outcome="skipped",
                     code=look.get("code"))
        return "skipped"
    if w["last_hash"] is None:
        w["last_hash"] = look["hash"]
        return "baseline"
    distance = vision_mod.hamming(w["last_hash"], look["hash"])
    if distance <= config.vision_watch_distance():
        w["interval"] = min(w["interval"] * 2, w["every"] * 4)        # still: look less often
        return "same"
    now = time.time()
    w["wakes"] = [t for t in w["wakes"] if now - t < config.VISION_WATCH_WINDOW_S]
    w["interval"] = w["every"]
    if len(w["wakes"]) >= config.vision_watch_wakes():
        timing.stamp(state.session, "vision_watch_look", lane=lane, source=source, outcome="capped",
                     distance=distance)
        return "capped"                               # last_hash kept: the change still counts once the window frees
    folder = vision_mod.lane_folder(_vision_root(state), lane)
    if folder is None:
        _vision_watch_stop(state, lane, source, "bad_lane")
        return "stopped"
    path, _pruned = vision_mod.write_png(folder, look["got"]["png"], config.vision_keep(), config.vision_max_age_s())
    w["last_hash"], w["last_change"] = look["hash"], round(now, 1)
    w["wakes"].append(now)
    left = max(0, int(_vision_left(grants[lane], now) // 60))
    text = (f"[vision] {source} changed (distance {distance} of 64), still at {path}; his {source} grant has {left} "
            f"min left. {vision_mod.UNTRUSTED}. Look only if it matters to your work; never say it aloud.")
    state.lane_briefs.setdefault(lane, []).append(
        {"text": text, "at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")})
    timing.stamp(state.session, "vision_watch_look", lane=lane, source=source, outcome="woke", distance=distance)
    return "woke"


async def _vision_watch_loop(state: TunnelState, key: tuple[str, str]) -> None:
    """Look every `interval` seconds until the watch is stopped. A failed look is recorded and the loop goes on."""
    while key in state.vision_watches:
        await asyncio.sleep(state.vision_watches[key]["interval"])
        if key not in state.vision_watches:
            return
        try:
            outcome = await _vision_watch_step(state, key)
        except Exception as exc:  # noqa: BLE001 — one bad look must not end the watch
            state.fail("vision", f"vision watch look failed: {exc}")
            continue
        if outcome == "stopped":
            return
        if outcome == "woke":
            notify_status(state)


async def _vision_watch_tell(state: TunnelState, only=None) -> None:
    """Tell the pages which sources are being watched, so the shell shows 'watching screen' while one runs."""
    msg = {"type": "vision_watch", "sources": sorted({k[1] for k in state.vision_watches})}
    for ws in ([only] if only is not None else list(state.clients)):
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001 — a page that went away just misses it
            pass


async def _stop_vision_watches(app: web.Application) -> None:
    base: TunnelState = app["state"]
    hub = getattr(base, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [base]):
        _vision_watch_stop(st, None, None, "server_stop")


async def handle_vision_watch(request: web.Request) -> web.Response:
    """`command-bridge vision watch|unwatch --lane <l> [--source screen] [--every S]`: an agent may start a watch only
    on a source he has granted to its lane, and stop it any time."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    body = body or {}
    lane, source = body.get("lane"), body.get("source") or "screen"
    if vision_mod.lane_folder(_vision_root(state), lane) is None:
        return web.json_response({"error": "--lane must be a plain lane name", "code": "bad_lane"}, status=400)
    if body.get("action") == "stop":
        stopped = _vision_watch_stop(state, lane, source, "cli")
        return web.json_response({"stopped": stopped, "watching": [f"{a}:{b}" for a, b in state.vision_watches]})
    if body.get("action") != "start":
        return web.json_response({"error": "action is start or stop", "code": "bad_request"}, status=400)
    out = _vision_watch_start(state, str(lane), source, body.get("every"))
    if "error" in out:
        return web.json_response(out, status=409 if out["code"] in ("no_consent", "not_watchable") else 400)
    key = (str(lane), source)
    w = state.vision_watches[key]
    if w.get("task") is None or w["task"].done():
        w["task"] = asyncio.get_running_loop().create_task(_vision_watch_loop(state, key))
    await _vision_watch_tell(state)
    notify_status(state)
    return web.json_response({**out, "watching": [f"{a}:{b}" for a, b in state.vision_watches],
                              "note": "you are woken by a [vision] context line when the picture changes; it never "
                                      "speaks; it stops when his grant ends"})


async def handle_vision(request: web.Request) -> web.Response:
    """`command-bridge vision revoke --lane <l>` (or `--all`): an agent may always take consent BACK, never grant it;
    a grant is his words only (_vision_voice)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    if (body or {}).get("action") != "revoke":
        return web.json_response({"error": "an agent can only revoke; a grant is his words ('hey <lane>, look at my "
                                           "screen')", "code": "grant_is_his"}, status=400)
    lane = (body or {}).get("lane")
    if lane is not None and vision_mod.lane_folder(_vision_root(state), lane) is None:
        return web.json_response({"error": "not a plain lane name", "code": "bad_lane"}, status=400)
    revoked = _vision_revoke(state, lane, "cli")
    return web.json_response({"revoked": revoked, "granted": sorted(state.vision_grants)})


async def handle_still(request: web.Request) -> web.Response:
    """THE SERVER CAPTURES (mizar, on 214ece5: consent checked in the CLI was honour-system). Only for a lane he has
    granted this run, into that lane's folder under <session>.vision (a plain lane name; the path never leaves it)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    lane, region, monitor = (body or {}).get("lane"), (body or {}).get("region"), (body or {}).get("monitor")
    source = (body or {}).get("source") or "screen"
    if source not in vision_mod.SOURCES:
        return web.json_response({"error": f"source is one of {sorted(vision_mod.SOURCES)}", "code": "bad_request"},
                                 status=400)
    folder = vision_mod.lane_folder(_vision_root(state), lane)
    if folder is None:
        return web.json_response({"error": "--lane must be a plain lane name", "code": "bad_lane"}, status=400)
    if source == "phone-camera":
        return await _camera_still(state, str(lane), folder)      # a plain lane name: lane_folder checked it
    if lane in _vision_lapse(state).get("screen", []):
        return web.json_response({"error": f"his grant to {lane} lapsed ({int(config.VISION_GRANT_S // 60)} min after "
                                           f"he said it); what was captured under it is deleted",
                                  "code": "consent_lapsed",
                                  "remedy": f"ask him to say it again: hey {lane}, look at my screen"}, status=409)
    if lane not in state.vision_grants:
        return web.json_response({"error": f"he has not said 'hey {lane}, look at my screen' this session",
                                  "code": "no_consent",
                                  "remedy": f"ask him to say: hey {lane}, look at my screen"}, status=409)
    if region is not None and not (isinstance(region, list) and len(region) == 4
                                   and all(isinstance(v, int) and not isinstance(v, bool) for v in region)):
        return web.json_response({"error": "region is [x, y, w, h] in pixels", "code": "bad_request"}, status=400)
    if monitor is not None and (isinstance(monitor, bool) or not isinstance(monitor, int)):
        return web.json_response({"error": "monitor is an integer", "code": "bad_request"}, status=400)
    out = await asyncio.get_running_loop().run_in_executor(None, lambda: vision_mod.capture(
        folder, monitor=monitor, region=tuple(region) if region else None, blacklist=config.vision_blacklist(),
        keep=config.vision_keep(), max_age_s=config.vision_max_age_s()))
    timing.stamp(state.session, "vision_still", lane=lane, ok="path" in out, code=out.get("code"))
    if "path" in out:
        out["source"] = "screen"
    return web.json_response(out, status=200 if "path" in out else 409)


def _camera_page(state: TunnelState):
    """The page to ask for a camera still: one whose hello said it has a camera, the shell in the app's WebView first
    (the phone in his hand), else the most recent such page. None when no page has one."""
    pages = [ws for ws in state.camera_clients if ws in state.clients]
    in_app = [ws for ws in pages if state.camera_clients.get(ws)]
    return (in_app or pages or [None])[-1]


def _camera_gen(state: TunnelState, lane: str):
    """Which consent the lane's camera grant is now (None: none); a renewal keeps it, a new grant changes it."""
    g = state.camera_grants.get(lane)
    return None if g is None else g.get("gen")


def _paired_socket(state: TunnelState, ws) -> bool:
    """Does this socket carry one of his PAIRED device keys (the app's WebView sends it as its cookie)? What a page
    says about itself (?native, in_app) is not this (mizar on 7d8b470: any page with the token can say it)."""
    key = state.client_key.get(ws) if ws is not None else None
    home = getattr(getattr(state, "hub", None), "home", None) or state.session
    try:
        return bool(key) and pairing.device_ok(home, key)
    except Exception:  # noqa: BLE001 — an unreadable pairing file means not paired
        return False


def _source_state(state: TunnelState, source: str, lane: str) -> str:
    """One source's state for one lane: 'needs_consent' (he hasn't said it, or it lapsed), 'no_device' (no page with a
    camera is connected), or 'ready'. The screen's device is this laptop, always there."""
    grants = state.camera_grants if source == "phone-camera" else state.vision_grants
    g = grants.get(lane)
    if g is None or _vision_left(g, time.time()) <= 0:
        return "needs_consent"
    if source == "phone-camera" and _camera_page(state) is None:
        return "no_device"
    return "ready"


async def _camera_still(state: TunnelState, lane: str, folder: str) -> web.Response:
    """VISION SLICE 2 (vela 2026-11-18 14:04): one still from his phone's camera, on his own grant for it. The server
    asks the page with a camera over ITS socket and waits for the JPEG on that same socket (camera.py); the photo
    never touches a POST."""
    phrase = vision_mod.SOURCES["phone-camera"]["grant"]

    def refuse(error: str, code: str, remedy: str | None = None) -> web.Response:
        timing.stamp(state.session, "vision_still", lane=lane, ok=False, code=code, source="phone-camera")
        body = {"error": error, "code": code, "source": "phone-camera"}
        if remedy:
            body["remedy"] = remedy
        return web.json_response(body, status=409)

    if lane in _vision_lapse(state).get("phone-camera", []):
        return refuse(f"his camera grant to {lane} lapsed ({int(config.VISION_GRANT_S // 60)} min after he said it); "
                      "what was captured under it is deleted", "consent_lapsed",
                      f"ask him to say it again: hey {lane}, {phrase}")
    if lane not in state.camera_grants:
        return refuse(f"he has not said 'hey {lane}, {phrase}' this session (the screen grant is not the camera's)",
                      "no_consent", f"ask him to say: hey {lane}, {phrase}")
    ws = _camera_page(state)
    if ws is None:
        return refuse("no page with a camera is connected", "no_camera_page",
                      "ask him to open Command Bridge on his phone (the app, or the page in its browser)")
    gen = _camera_gen(state, lane)
    rid, fut = camera_mod.ask(ws)
    try:
        await ws.send_json({"type": "camera_still", "id": rid, "facing": "environment", "lane": lane})
        msg = await asyncio.wait_for(fut, camera_mod.STILL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return refuse(f"the phone page did not answer within {camera_mod.STILL_TIMEOUT_S:g} s", "timed_out",
                      "ask him to check the phone is awake with Command Bridge open, then try again")
    except Exception as exc:  # noqa: BLE001 — a dead socket is a reason, not a crash
        return refuse(f"could not ask the phone page: {exc}", "page_gone")
    finally:
        camera_mod.done(rid)
    got = camera_mod.decode(msg)
    if "jpeg" not in got:
        return refuse(got["error"], got["code"], got.get("remedy"))
    # THE PHOTO BELONGS TO THE CONSENT IT WAS ASKED UNDER (mizar C2 on 7d8b470). Taken back while it was on its way,
    # even if he granted again since, it is dropped: checked before the write AND after it, since a revoke can land
    # while the file is being written (its forget would run before the file exists).
    taken_back = ("his camera grant was taken back while the photo was on its way; nothing was kept",
                  "no_consent", f"ask him to say it again: hey {lane}, {phrase}")
    if _camera_gen(state, lane) != gen:
        return refuse(*taken_back)
    path = await asyncio.get_running_loop().run_in_executor(None, camera_mod.write, folder, got["jpeg"])
    if _camera_gen(state, lane) != gen:
        try:
            os.remove(path)
        except OSError:
            pass
        return refuse(*taken_back)
    pruned = vision_mod.prune(folder, config.vision_keep(), config.vision_max_age_s(), prefix="camera-")
    timing.stamp(state.session, "vision_still", lane=lane, ok=True, source="phone-camera")
    return web.json_response({"path": path, "width": got["width"], "height": got["height"], "source": "phone-camera",
                              "device": "android_app" if state.camera_clients.get(ws) else "browser",
                              "pruned": pruned, "untrusted": vision_mod.UNTRUSTED_CAMERA})


def archive_canvas_at_start(session: str) -> dict | None:
    """One session's canvas archive at serve start, stamped in its timing log: `canvas_archived` with how many frames moved
    and which, lane by lane (none moved is stamped too, so the log says it ran), or `canvas_archive_failed` with the error.
    The archive is `canvas archive`'s own (canvas/folder.py `archive`: the render filter's age rule, never deleting, one run
    at a time). No canvas folder yet: nothing to do, no stamp. Never raises: a start is never stopped by its cleanup."""
    from .canvas import folder as canvas_folder
    from .canvas.server import canvas_root
    try:
        root = canvas_root(session)
        if not root.is_dir():
            return None
        out = canvas_folder.archive(root)
    except Exception as exc:  # noqa: BLE001 — a held file, a full disk: stamped, and serving goes on
        timing.stamp(session, "canvas_archive_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        return None
    lanes = {ln: [m["file"] for m in row["moved"]] for ln, row in (out.get("lanes") or {}).items() if row.get("moved")}
    skipped = {ln: row["skipped"] for ln, row in (out.get("lanes") or {}).items() if row.get("skipped")}
    timing.stamp(session, "canvas_archived", moved=out.get("moved", 0), lanes=lanes, **({"skipped": skipped} if skipped else {}),
                 **({"note": out["note"]} if out.get("note") else {}))
    return out


async def _archive_canvas_on_start(app: web.Application) -> None:
    """THE CANVAS ARCHIVE RUNS AT EVERY SERVE START (JJ: "I think we should run it on
    startup." · "something that Command Bridge should just run as part of its startup procedures, without the need for an
    agent to spend inference on it."): every hosted session's, off the event loop, as a task the start doesn't wait for, so
    serving never waits on a slow disk. Only on a real serve (run() sets the port): a test that builds the app moves nothing.
    It replaces the daily schtasks line `canvas archive` offered (a task on his machine was his to install, and never was)."""
    if app.get("port") is None:
        return
    base: TunnelState = app["state"]
    hub = getattr(base, "hub", None)
    sessions = [st.session for st in (list(hub.sessions.values()) if hub is not None else [base])]

    async def run() -> None:
        loop = asyncio.get_running_loop()
        for s in sessions:
            await loop.run_in_executor(None, archive_canvas_at_start, s)
    app["canvas_archive_task"] = asyncio.create_task(run())


async def _stop_canvas_archive(app: web.Application) -> None:
    """A stop mid-archive: the task goes, a move already under way finishes in its thread (the archive's lock and its
    record-first log keep that whole)."""
    task = app.get("canvas_archive_task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def _prune_vision(app: web.Application) -> None:
    """At serve start, nothing outlives its age (mizar, on 214ece5)."""
    try:
        st: TunnelState = app["state"]
        await asyncio.get_running_loop().run_in_executor(
            None, vision_mod.prune_all, _vision_root(st), config.vision_keep(), config.vision_max_age_s())
    except Exception:  # noqa: BLE001 — a prune never stops the server
        pass


async def handle_mute(request: web.Request) -> web.Response:
    """Mute or unmute him from the agent side (spec 064): `command-bridge mute` / `unmute`.

    JJ: "I would like the CLI to allow you to mute or unmute." Refused while he is
    mid-utterance, so an agent never cuts him off mid-sentence; muting through the page's own switch
    stays his. The change is broadcast, so every page shows it, and stamped as a command event."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    value = (body or {}).get("value")
    if not isinstance(value, bool):
        return web.json_response({"error": "value must be true or false"}, status=400)
    previous = state.muted
    if value != previous and not state.muted and state.talking(amplitude=False):
        return web.json_response({"error": "he is speaking; muting now would cut him off mid-sentence",
                                  "code": "he_is_speaking", "muted": state.muted}, status=409)
    # 🔴 WORDS HIS PAGE STOPPED SENDING ARE HIS, AND THE MUTE KEEPS THEM (2026-11-07). Past the refusal, an
    # open utterance means his frames have stopped (`frames_stale` hides it from `talking`), so no frame
    # will ever close it, and the mute's discard was the only thing that ever did: his words, never logged.
    # Refusing instead would refuse for as long as the page stays quiet, which can be forever (the hang
    # `frames_stale` exists to prevent). So it is closed here, as the shutdown closes it and as his own tap
    # does: before the mute, so nothing after the mute joins it, and logged after. Only once frames have
    # stopped — with them still arriving, a blip that never held a voice is discarded, as before.
    here = _active(state)    # the segmenter is the hub's: his words belong to the session the page shows
    closed = (_close_open_utterances([here]) if value and not previous and here.frames_stale() else [])
    if value != previous:
        await _set_mute(state, value, "cli", (body or {}).get("lane"))
    flushed = _flushed(closed)
    for entry in flushed:
        timing.stamp(entry["session"], "mute_flushed", audio_s=entry["audio_s"])
    if closed:
        asyncio.ensure_future(_log_closed(closed))
    return web.json_response({"muted": state.muted, "previous": previous,
                              **({"flushed": flushed} if flushed else {})})


# --- lending the GPU (spec 053) ------------------------------------------------------------------
# JJ: "Assuming that the reprocess by moving Command Bridge to the CPU would be fast. And
# then after it finishes, we return Command Bridge to the GPU." · "The same happens with the
# synthesization, right? We move it to the CPU while we're lending the GPU." A transcription tool's
# reprocess (large-v3, ~4.7 GB peak) cannot fit beside this server's ~5.4 GB on the 8 GB laptop GPU.


def _gpu_free_mib() -> int | None:
    """The GPU's free memory now, per nvidia-smi; None when it cannot be asked."""
    import subprocess

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, creationflags=flags)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


def _gpu_swap(state: TunnelState, provider: str | None) -> dict[str, Any]:
    """Move speech-to-text and the voice to `provider` ("cpu" = lent, None = back to configured).
    Each swap takes its own model's lock, so an in-flight decode or clip finishes first."""
    state.recognizer.set_provider(provider)
    out: dict[str, Any] = {"asr_provider": state.recognizer.provider_effective, "tts_device": None}
    if config.tts_backend() == "kokoro":
        tts._KOKORO.set_provider(provider)
        out["tts_device"] = tts._KOKORO.device
    return out


def gpu_lend(state: TunnelState, action: str, lease_s: float = 0.0,
             by: str = "request") -> dict[str, Any]:
    """Release or restore, synchronously (model loads: run it in an executor). Release while lent
    renews the lease; restore while held changes nothing. A swap that raises leaves the lease set,
    so even a half-done release is taken back by the lease, and returns the remedy."""
    with state.gpu_lock:
        lent = state.gpu_lent_until is not None
        if action == "release" and lent:
            state.gpu_lent_until = time.time() + lease_s
            return {"gpu": "lent", "changed": False, "renewed": True,
                    "gpu_lent_until": state.gpu_lent_until}
        if action == "restore" and not lent:
            return {"gpu": "held", "changed": False}
        before = _gpu_free_mib()
        if action == "release":
            state.gpu_lent_until = time.time() + lease_s
        try:
            swapped = _gpu_swap(state, "cpu" if action == "release" else None)
        except Exception as exc:
            state.fail("gpu", f"gpu {action} failed: {exc}")
            return {"error": f"gpu {action} failed: {exc}", "code": "gpu_swap_failed",
                    "remedy": "command-bridge gpu restore",
                    "gpu": "lent" if state.gpu_lent_until is not None else "held"}
        if action == "restore":
            state.gpu_lent_until = None
        out = {"gpu": "lent" if action == "release" else "held", "changed": True,
               "gpu_lent_until": state.gpu_lent_until, **swapped,
               "gpu_free_mib_before": before, "gpu_free_mib_after": _gpu_free_mib()}
        if action == "restore":
            out["restored_by"] = by
        return out


def gpu_lease_tick(state: TunnelState, now: float | None = None) -> dict[str, Any] | None:
    """Take the GPU back when the lease has run out; None when there is nothing to do."""
    until = state.gpu_lent_until
    if until is None or (now if now is not None else time.time()) < until:
        return None
    return gpu_lend(state, "restore", by="lease")


async def _gpu_lease_loop(app: web.Application) -> None:
    state = app["state"]
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(config.GPU_LEASE_CHECK_S)
        if state.gpu_lent_until is None:
            continue
        try:
            await loop.run_in_executor(None, gpu_lease_tick, state)
        except Exception as exc:
            state.fail("gpu", f"lease restore failed: {exc}")


def _gpu_used_mib() -> int | None:
    """The GPU's used memory now, per nvidia-smi (the whole GPU: no per-process number under Windows' driver
    mode); None when it cannot be asked."""
    import subprocess

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, creationflags=flags)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


def _gpu_for_recycle() -> tuple[int | None, str]:
    """The GPU memory the recycle measures, and whose: this server's OWN dedicated GPU where Windows can say
    (gpu_own.py), else the whole GPU per nvidia-smi. On one boot measured the whole GPU's growth was mostly another
    program's, which tripped the recycle and ratcheted its base past the server's own later step."""
    from . import gpu_own
    own = gpu_own.read()
    if own is not None:
        return own, "own"
    return _gpu_used_mib(), "whole"


def gpu_recycle_tick(state: TunnelState, now: float | None = None,
                     used: Callable[[], int | None] | None = None) -> dict[str, Any] | None:
    """One check of the recognizer recycle (gpu_recycle.py). The first reading with the recognizer on the GPU is
    the base; a recycle reloads the model (`set_provider(None)`, under its lock, so a decode in flight finishes
    first) and then measures the base again. Stamped `gpu_recycled` with before/after. None when nothing ran.

    Known and accepted (mizar on 66ce3ef): (4) a reload that frees less than expected leaves the base HIGH, so the
    next recycle waits for another full `growth_mib` above it; the cooldown and the re-measured base are the
    bound. (5) The first decode after a recycle is slower (onnxruntime and cuDNN warm up again), which is why it
    waits until he has been quiet for `gpu_recycle_quiet_s` (orb on or off since JJ's OK to the ~5 s)."""
    from . import gpu_recycle
    now = time.time() if now is None else now
    # OUR OWN GPU, not the whole GPU's (`_gpu_for_recycle`): another program's memory
    # neither trips a recycle nor raises its base. `used` (tests) stands in for the reader, as "given".
    measure: Callable[[], tuple[int | None, str]] = (lambda: (used(), "given")) if used else _gpu_for_recycle
    if getattr(state.recognizer, "provider_effective", None) != "cuda":
        return None                                   # nothing on the GPU to recycle (cpu, or lent)
    reading, source = measure()
    # A BASE IS ONLY COMPARED WITH A READING OF THE SAME KIND: the server's own GPU and the whole GPU differ by every
    # other program on it, so a switch between them (the counter appearing or going) starts a new base.
    if state.gpu_base_mib is None or (state.gpu_base_source or source) != source:
        state.gpu_base_mib, state.gpu_base_source = reading, source
        return None

    def why_now() -> str | None:
        s = state.speaking_now()
        talking = bool(s["speech_active"] or s["utterance_open"] or s["speech_pending"])
        heard = state.last_heard_at
        return gpu_recycle.due(used_mib=reading, base_mib=state.gpu_base_mib,
                               growth_mib=config.gpu_recycle_growth_mib(),
                               quiet_s=config.gpu_recycle_quiet_s(),
                               heard_ago=None if heard is None else max(0.0, now - heard), talking=talking,
                               lent=state.gpu_lent_until is not None, now=now,
                               last_recycle=state.gpu_last_recycle)

    if not why_now():
        return None
    with state.gpu_lock:
        # ASKED AGAIN UNDER THE LOCK, right before the reload (mizar): the first answer was read before the lock,
        # and he can turn the orb on, start talking, or a lend can land in that gap.
        why = why_now()
        if not why:
            return None
        state.gpu_last_recycle = now
        try:
            state.recognizer.set_provider(None)
        except Exception as exc:
            # NEVER LEFT WITHOUT A MODEL (mizar): `set_provider` drops the old one first, so a reload that raises
            # (OSError, MemoryError, a CUDA error) would leave none and every turn would fail. Load the CPU model.
            state.fail("gpu", f"recognizer recycle failed: {exc}")
            fallback = None
            try:
                state.recognizer.set_provider(
                    "cpu", why=f"the GPU recycle's reload failed ({str(exc)[:120]}); back on the GPU at "
                               "`command-bridge gpu restore` or a restart")
                fallback = getattr(state.recognizer, "provider_effective", None)
            except Exception as exc2:
                state.fail("asr", f"recognizer recycle fallback failed: {exc2}")
            timing.stamp(state.session, "gpu_recycle_failed", error=str(exc)[:200], before_mib=reading,
                         fallback=fallback)
            return {"error": str(exc), "code": "gpu_recycle_failed", "fallback": fallback}
    if getattr(state.recognizer, "provider_effective", None) != "cuda":
        # IT CAME BACK ON THE CPU (mizar): the reload worked but CUDA didn't, so every later tick skips and only
        # `provider_note` said so. Stamped, so the timing log shows why speech got slower.
        note = getattr(state.recognizer, "provider_note", None)
        timing.stamp(state.session, "gpu_recycle_fallback", before_mib=reading,
                     provider=getattr(state.recognizer, "provider_effective", None), note=note)
        state.fail("gpu", f"recognizer recycle landed on the cpu: {note}")
    after, after_source = measure()
    if after_source != source:
        after = None                                  # not comparable: the base stays, the next tick starts anew
    out = {"why": why, "before_mib": reading, "after_mib": after, "base_mib": state.gpu_base_mib, "source": source}
    state.gpu_base_mib = after if after is not None else state.gpu_base_mib
    timing.stamp(state.session, "gpu_recycled", **out)
    return out


def memory_tick(state: TunnelState, sample: Callable[[], dict | None] | None = None,
                gpu: Callable[[], int | None] | None = None, own: Callable[[], int | None] | None = None) -> None:
    """One `proc_memory` row: this server's memory, the GPU's used MiB (memstat.py), and this server's OWN dedicated
    GPU MiB where Windows can say (`gpu_own_mib`, gpu_own.py; the whole GPU holds every other program's too).
    Nothing readable, nothing stamped. Run off the event loop: nvidia-smi takes ~0.1 s."""
    from . import gpu_own, memstat
    mem = (sample or memstat.sample)()
    used = (gpu or _gpu_used_mib)()
    mine = (own or gpu_own.read)()
    memstat.note_gpu(used)   # (the GPU before an engine's first use, which is never read on his turn: memstat.first_use)
    if mem is None and used is None and mine is None:
        return
    why_unread = gpu_own.status() if own is None and mine is None else None
    timing.stamp(state.session, "proc_memory", why="tick", **(mem or {}), gpu_used_mib=used,
                 **({"gpu_own_mib": mine} if mine is not None else {}),
                 # why there is no own reading, when the counter is opening or the machine has none (gpu_own.status)
                 **({"gpu_own_unread": why_unread} if why_unread in ("opening", "unavailable") else {}))


async def _memory_loop(app: web.Application) -> None:
    state = app["state"]
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(None, memory_tick, state)
        except Exception as exc:  # noqa: BLE001 — a failed read must not end the loop
            state.fail("memory", f"memory stamp failed: {exc}")
        await asyncio.sleep(config.memory_stamp_s())     # COMMAND_BRIDGE_MEMORY_STAMP_S, as this serve started with it


def _engine_load_sink(app: web.Application) -> Callable[[dict], None]:
    """Where memstat.loading's record of each engine load goes: an `engine_loaded` stamp on the session the memory rows
    (`proc_memory`) go to, read at each load."""
    def sink(rec: dict) -> None:
        timing.stamp(app["state"].session, "engine_loaded", **rec)
    return sink


async def _start_memory_stamps(app: web.Application) -> None:
    """Only on a real serve (run() sets the port): a test that builds the app starts no loop."""
    if app.get("port") is None:
        return
    app["memory_task"] = asyncio.create_task(_memory_loop(app))


async def _stop_memory_stamps(app: web.Application) -> None:
    task = app.get("memory_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _start_loopcost(app: web.Application) -> None:
    """WHAT THE SERVER SPENDS ITS CPU ON, BY FUNCTION (loopcost.py; status `loop_cost`): every executor call charged to
    its function's name, the rest of the process's CPU reported as uncharged. Only on a real serve, like the others."""
    if app.get("port") is None:
        return
    from . import loopcost
    loopcost.install(asyncio.get_running_loop())


async def _start_loop_lag(app: web.Application) -> None:
    """THE LOOP'S OWN LATENESS, STAMPED (looplag.py; vela, the shot first-sync card): a `loop_lag` row
    for every wake more than STAMP_MS late, with the engine warms alive then. Only on a real serve, like the others."""
    if app.get("port") is None:
        return
    from . import looplag

    session = app["state"].session   # read once: every stamp of this serve in one log, a session switch or not

    def stamp(stage: str, **facts: Any) -> None:
        timing.stamp(session, stage, **facts)
    looplag.set_sink(stamp)          # the canvas stream's first-sync mark goes here too
    app["loop_lag_task"] = asyncio.create_task(looplag.watch(stamp))


async def _mark_startup_done(app: web.Application) -> None:
    """THE END OF STARTUP, stamped `startup_done` (looplag.py): the LAST startup hook `build_app` adds, so it runs once
    every other hook has returned, however many of them yielded the loop. Only on a real serve, like the ticker."""
    if app.get("port") is None:
        return
    from . import looplag
    looplag.startup_done()


async def _stop_loop_lag(app: web.Application) -> None:
    from . import looplag
    looplag.set_sink(None)
    task = app.get("loop_lag_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _gpu_recycle_loop(app: web.Application) -> None:
    state = app["state"]
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(config.GPU_RECYCLE_CHECK_S)
        try:
            await loop.run_in_executor(None, gpu_recycle_tick, state)
        except Exception as exc:
            state.fail("gpu", f"recycle check failed: {exc}")


async def _start_gpu_lease(app: web.Application) -> None:
    app["gpu_lease_task"] = asyncio.create_task(_gpu_lease_loop(app))
    if config.gpu_recycle_growth_mib() > 0:
        app["gpu_recycle_task"] = asyncio.create_task(_gpu_recycle_loop(app))


async def _stop_gpu_lease(app: web.Application) -> None:
    for key in ("gpu_lease_task", "gpu_recycle_task"):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


async def handle_gpu(request: web.Request) -> web.Response:
    """`POST /gpu {action: release|restore, minutes?}` (spec 053)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = None
    body = body if isinstance(body, dict) else {}
    action, minutes = body.get("action"), body.get("minutes")

    def bad(msg: str) -> web.Response:
        return web.json_response({"error": msg, "code": "invalid_input",
                                  "remedy": "command-bridge gpu release [--minutes N] | command-bridge gpu restore"},
                                 status=400)
    if action not in ("release", "restore"):
        return bad("action must be release or restore")
    if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, (int, float))
                                or not 0 < minutes <= config.GPU_LEASE_MAX_MIN):
        return bad(f"minutes must be a number above 0 and at most {config.GPU_LEASE_MAX_MIN}")
    lease_s = float(minutes) * 60 if minutes is not None else config.GPU_LEASE_S
    out = await asyncio.get_running_loop().run_in_executor(None, gpu_lend, state, action, lease_s)
    return web.json_response(out, status=500 if out.get("error") else 200)


def _lane_colors(state: TunnelState) -> dict[str, str]:
    """Every registered lane's colour (spec 029 FR5): the roster's for a roster agent, else a hue
    assigned once by name and persisted. Never raises — colour is cosmetic (NFR2)."""
    try:
        roster = config.lane_colors()
        assigned = getattr(state, "lane_colors_assigned", None) or {}
        colours, grown = colors_mod.resolve(state.lanes.names, roster, assigned)
        if grown != assigned:
            state.lane_colors_assigned = grown
            store.write_lane_colors(state.session, grown)
        # Roster agents not in the room keep their colour on the page too (a transcript row from an
        # agent that has since left still paints in its own hue).
        return {**roster, **colours}
    except Exception:  # noqa: BLE001
        return config.lane_colors()


def _lane_reply(state: TunnelState) -> dict[str, Any]:
    """The whole registry, as every `/lane` reply returns it — plus each lane's colour and any pair
    too close to tell apart (spec 029 FR7)."""
    registered = {n: c for n, c in _lane_colors(state).items() if n in state.lanes.names}
    return {
        "lane": state.lanes.current,
        "lanes": list(state.lanes.names),
        "default_lane": state.lanes.default,
        "broadcast": lanes_mod.BROADCAST,
        "watching_lanes": sorted(state.watching_lanes),
        "colors": registered,
        "color_clashes": colors_mod.clashes(registered, config.LANE_COLOR_MIN_DE),
    }


async def handle_lane(request: web.Request) -> web.Response:
    """Who is in the meeting, and who is being talked to (spec 012 FR1, FR5, FR6).

    One endpoint for add / remove / switch because they are one piece of state, and every reply
    returns the WHOLE registry rather than just what changed — a caller that has to accumulate
    deltas to know the current lane set is a caller that will eventually disagree with the server.

    A refusal returns `{error, code, remedy}` and never a bare 400, so an agent can branch on
    `code` and run `remedy` instead of parsing prose (AGENTS.md convention 8).
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    action = str((body or {}).get("action") or "list")
    name = (body or {}).get("name")

    try:
        if action == "list":
            pass
        elif action == "order":
            # MOVE LANES WITHOUT TEARING THEM DOWN (spec 029 FR1-FR3). Only the list's order changes:
            # the live lane, watches, holds, briefs and cursors are keyed by name and untouched.
            names = (body or {}).get("names")
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                return web.json_response(
                    {"error": "names must be a non-empty list of lane names", "code": "bad_request",
                     "remedy": "command-bridge lane order <lane> <lane> ..."},
                    status=400,
                )
            state.lanes.reorder(names)
            store.write_lanes(state.session, state.lanes.names)
        elif action in ("add", "remove", "switch"):
            if not isinstance(name, str) or not name.strip():
                return web.json_response(
                    {"error": "name must be a non-empty string", "code": "bad_request",
                     "remedy": f"command-bridge lane {action} <name>"},
                    status=400,
                )
            if action == "add":
                state.lanes.add(name)
                # PERSISTED ON THE CHANGE, not on shutdown (spec 019 FR2). A server is stopped by
                # `stop`, by Ctrl-C, by a crash and by the machine sleeping, and only the first of
                # those runs anything — a save-on-exit would be absent in exactly the cases the
                # restart is most likely to follow.
                store.write_lanes(state.session, state.lanes.names)
            elif action == "remove":
                gone = state.lanes.remove(name)
                state.watching_lanes.discard(gone)
                state.watch_open = bool(state.watching_lanes)
                store.write_lanes(state.session, state.lanes.names)
                # A gone lane leaves the liaison map too, as a lead and as a worker — else the
                # page keeps a column for a lead that no longer exists (JJ).
                remaining = liaison_mod.without(state.liaisons, gone)
                teams_left = liaison_mod.teams_without(state.teams, gone)
                if remaining != state.liaisons or teams_left != state.teams:
                    state.liaisons = remaining
                    state.teams = teams_left
                    await _publish_liaisons(state)
                # Its queued worker alerts (spec 058) would wait for a watch that never comes: hand
                # them to whoever hears each worker now (mizar's gap on 2e1f37d, 2026-11-13).
                if state.lane_alerts:
                    before = {k: len(v) for k, v in state.lane_alerts.items()}
                    state.lane_alerts = alerts_mod.hand_up(state.lane_alerts, gone, state.liaisons,
                                                           state.teams, list(state.lanes.names),
                                                           time.time())
                    after = {k: len(v) for k, v in state.lane_alerts.items()}
                    if before != after:
                        timing.stamp(state.session, "liaison_alerts_handed_up", lane=gone,
                                     had=before.get(gone, 0), now=after)
                        notify_status(state)
            else:
                # Switching by tap is the hands-free path's twin, not a lesser one — he asked for
                # both. It goes through the same publish as the spoken switch so a page, a second
                # device and a waiting agent all learn about it the same way.
                # LIAISON MODE (spec 038): he speaks to liaisons only, so a worker is not a lane to
                # switch to — its liaison speaks for it.
                if liaison_mod.is_worker(state.liaisons, name):
                    lead = liaison_mod.liaison_for(state.liaisons, name, state.teams)
                    return web.json_response(
                        {"error": f"liaison mode: {name} speaks through {lead}", "code": "liaison_mode",
                         "liaison": lead, "remedy": f"command-bridge lane switch {lead}"}, status=409)
                await _set_lane(state, state.lanes.require(name), why="tap")
        else:
            return web.json_response(
                {"error": f"unknown action '{action}'", "code": "bad_request",
                 "remedy": "command-bridge lane list"},
                status=400,
            )
    except lanes_mod.LaneError as exc:
        return web.json_response(
            {"error": str(exc), "code": exc.code, "remedy": exc.remedy}, status=400
        )

    if action in ("add", "remove", "order"):
        # The set changed even though the live lane may not have. Publish it, or the page keeps
        # offering a lane that is gone (or in the old order).
        await _set_lane(state, state.lanes.current, why=action)
    return web.json_response(_lane_reply(state))


async def handle_wake(request: web.Request) -> web.Response:
    """Change what the agent answers to, live.

    The name is the one string that ties this tool to any particular agent, so the party that
    knows it is whatever started the tunnel — not the tool. Changing it without a restart matters
    because the alternative is telling someone mid-conversation to stop, restart the server, and
    reopen the page on their phone.

    The broadcast is not cosmetic. The page prints "say hey <name>" as its instruction, and a page
    still showing the old name would be telling the user to say something the gate no longer
    accepts — the tool actively teaching a wrong password.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    name = (body or {}).get("name")
    if not isinstance(name, str) or not name.strip():
        return web.json_response({"error": "name must be a non-empty string"}, status=400)

    previous = config.wake_name()
    # Set it in this process's environment so config.wake_name() — the single reader every other
    # layer goes through — returns the new value. Writing state.wake.phrases alone would leave the
    # ready frame and `describe` reporting the old name.
    os.environ["COMMAND_BRIDGE_WAKE_NAME"] = name.strip().lower()
    state.wake.set_phrases(config.wake_phrases())
    await _broadcast_json(
        state, {"type": "wake", "name": config.wake_name(),
                "phrases": list(state.wake.phrases)}
    )
    return web.json_response(
        {"wake": config.wake_name(), "previous": previous, "phrases": list(state.wake.phrases)}
    )


async def handle_brief(request: web.Request) -> web.Response:
    """Post context for a lane's voice agent. Its open `listen` returns with it within a poll."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lane = str((body or {}).get("lane") or state.lanes.default)
    text = str((body or {}).get("text") or "").strip()
    if not text:
        return web.json_response({"error": "empty brief", "code": "empty"}, status=400)
    pending = state.lane_briefs.setdefault(lane, [])
    item = {"text": text, "at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    # SPEC 069: a brief into a lead lane is owed to him until a say naming its id is heard. The id rides the brief, so
    # the watch that prints it gives the lead what to name. Being printed never closes it.
    if lane in state.liaisons:
        try:
            item["id"] = await asyncio.get_running_loop().run_in_executor(
                None, owed_mod.record_brief, state.session, lane, brief_sender(body, text))
        except Exception as exc:  # noqa: BLE001 — the brief is delivered either way
            state.fail("owed", f"brief: {exc}")
    pending.append(item)
    # WHO WILL READ IT, SAID PLAINLY (deaf.brief_reader): six briefs to a lane with no agent
    # came back `queued: true` while nobody read them. The brief is still kept for the next agent on that lane.
    reader = await _brief_reader(state, lane)
    timing.stamp(state.session, "brief", lane=lane, chars=len(text), reader=reader)
    # THE WORK VIEW DRAWS IT (spec 060). The page animates the tree line between sender and receiver,
    # so it is told WHO to WHOM — never the text, which stays between the two agents. The sender is the
    # body's `from`, else the `[from <lane>]` prefix every liaison brief already starts with (specs
    # 037/050). A sender the server cannot name, or one that is not a lane, draws nothing.
    sender = brief_sender(body, text)
    if sender:
        _wait_over(state, sender)
    if sender and sender != lane and sender in state.lanes.names:
        await _broadcast_json(state, {"type": "brief", "from": sender, "to": lane})
    return web.json_response(brief_reply(lane, len(pending), reader))


def brief_reply(lane: str, pending: int, reader: str) -> dict[str, Any]:
    """The brief's reply: stored, how many wait, who reads it; and for a lane with no agent, the no_agent error."""
    from . import deaf
    return {"queued": True, "lane": lane, "pending": pending, "reader": reader,
            **(deaf.no_agent_reply(lane) if reader == "none" else {})}


async def _brief_reader(state: TunnelState, lane: str) -> str:
    """deaf.brief_reader for a brief to `lane` now: the session's watches, the agent-state file (read off the loop), and
    the pane list the server keeps fresh. A failed read is `unknown`, never a guess."""
    from . import agent_state, deaf, fleet
    if lane in state.watching_lanes:
        return "listening"
    try:
        snap = await asyncio.get_running_loop().run_in_executor(None, agent_state.snapshot, [lane])
        row = (snap.get("lanes") or {}).get(lane)
        panes, age = fleet.cached_agent_panes()
        return deaf.brief_reader(lane, set(state.watching_lanes), row, panes, age, config.PANES_STALE_S)
    except Exception:                                    # noqa: BLE001 — the brief is kept either way
        return "unknown"


_BRIEF_FROM = re.compile(r"^\s*\[from\s+([^\]\s]+)\s*\]", re.IGNORECASE)


def brief_sender(body: Any, text: str) -> str | None:
    """Who sent a brief: the body's `from`, else the `[from <lane>]` prefix of its text (spec 060)."""
    explicit = str((body or {}).get("from") or "").strip() if isinstance(body, dict) else ""
    if explicit:
        return explicit
    m = _BRIEF_FROM.match(text or "")
    return m.group(1) if m else None


async def handle_frame_edit(request: web.Request) -> web.Response:
    """`POST /frame-edit {lane, id, base, text, force?}`: he saved a markdown frame he edited on the canvas
    (canvas.server.edit_frame). On a save, THE LANE THAT OWNS THE FRAME IS TOLD (magnus, JJ
    on the plan): a brief on its watch, so the agent re-reads his version before its next clip rather than speaking to,
    or overwriting, the one it wrote. Stamped `frame_edited`."""
    from .canvas import server as canvas_server
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400
        body = None
    lane, fid = (body.get("lane"), body.get("id")) if isinstance(body, dict) else (None, None)
    if not (isinstance(body, dict) and all(isinstance(v, str) and 1 <= len(v) <= 120 for v in (lane, fid))):
        return web.json_response({"error": "an edit is {lane, id, base, text, force?}", "code": "bad_request"},
                                 status=400)
    assert isinstance(lane, str) and isinstance(fid, str)
    session = state.session or "main"
    code, out = await asyncio.get_running_loop().run_in_executor(
        None, canvas_server.edit_frame, lane, fid, body.get("base"), body.get("text"), bool(body.get("force")),
        session)
    if code == 200:
        # An ALERT, not a brief: every watch takes alerts (a brief only reaches a `--context` one), and this one wakes it.
        queue_alerts(state, [alerts_mod.frame_edited(lane, fid, out["file"], out["path"], time.time())])
    timing.stamp(session, "frame_edited", lane=lane, frame=fid, ok=code == 200, code=out.get("code"),
                 chars=out.get("chars"), forced=out.get("forced"))
    return web.json_response({**out, "session": session}, status=code)


# 🔴 HANDED OVER, KEPT UNTIL THE WATCH HAS PRINTED IT (lyra's code reading JJ "Yeah, perfect,
# do it."). Briefs, alerts and the expired / played notices were popped the moment a watch asked for them, so a watch
# killed or superseded between that request and its printed result (harnesses do both) took them with it, and the
# CLI read the loss as "no context". Now a watch that names itself (`watch_id`) gets the items marked as handed to it,
# and they stay queued until it acks the kinds its printed result carried (`/handed/ack`). An item handed to a watch
# that is no longer the lane's owner (it died, or was replaced) is waiting again: the next watch gets it, marked
# `redelivered`, so a lost result costs at most a repeat, never the brief. A caller that sends no `watch_id` (a CLI
# from before this) is handed the items once and they are cleared, as before.
HANDED = "_handed_to"


def _unmarked(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k != HANDED}


def _out_with_owner(item: dict[str, Any], state: TunnelState, lane: str) -> bool:
    """Is this item with the lane's live watch right now (handed to it, its result not yet acked)?"""
    held_by = item.get(HANDED)
    return held_by is not None and held_by == state.lane_watch_ids.get(lane)


def _still_waiting(items: list[dict[str, Any]], state: TunnelState, lane: str) -> list[dict[str, Any]]:
    """What of a lane's queue nobody living holds: never handed, or handed to a watch that is gone."""
    return [i for i in items if not _out_with_owner(i, state, lane)]


def _hand_over(queue: dict[str, list], state: TunnelState, lane: str, watch_id: Any) -> list[dict[str, Any]]:
    """Hand `queue[lane]` to a watch. With a `watch_id`: every item not already out with a live watch, marked as handed
    to this one and left queued until its ack (an item that had been handed before says `redelivered`). Without
    one: everything, cleared, as a CLI from before the ack expects."""
    if not watch_id:
        return [_unmarked(i) for i in queue.pop(lane, [])]
    wid, out = str(watch_id), []
    for item in queue.get(lane) or []:
        held_by = item.get(HANDED)
        if held_by == wid or (held_by is not None and _out_with_owner(item, state, lane)):
            continue
        item[HANDED] = wid
        out.append({**_unmarked(item), **({"redelivered": True} if held_by is not None else {})})
    return out


def _acked(queue: dict[str, list], lane: str, watch_id: str) -> int:
    """Drop what `watch_id` was handed from `queue[lane]`; how many went."""
    q = queue.get(lane) or []
    kept = [i for i in q if i.get(HANDED) != watch_id]
    if kept:
        queue[lane] = kept
    else:
        queue.pop(lane, None)
    return len(q) - len(kept)


async def handle_handed_ack(request: web.Request) -> web.Response:
    """`POST /handed/ack {lane, watch_id, kinds}`: the watch printed a result carrying these kinds (`context`, `alerts`,
    `expired`, `played`), so what it was handed of them is delivered and leaves the queue. A kind its result did not
    carry stays, waiting for the next watch once this one is gone."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400
        body = None
    wid = body.get("watch_id") if isinstance(body, dict) else None
    kinds = body.get("kinds") if isinstance(body, dict) else None
    if not (isinstance(wid, str) and wid and isinstance(kinds, list)):
        return web.json_response({"error": "an ack is {lane, watch_id, kinds}", "code": "bad_request"}, status=400)
    assert isinstance(body, dict)
    lane = str(body.get("lane") or state.lanes.default)
    queues = {"context": state.lane_briefs, "alerts": state.lane_alerts,
              "expired": state.lane_expired, "played": state.lane_played}
    gone = {k: _acked(queues[k], lane, wid) for k in kinds if k in queues}
    if gone.get("alerts"):
        notify_status(state)
    return web.json_response({"lane": lane, "acked": gone})


async def handle_briefs_take(request: web.Request) -> web.Response:
    """Hand a lane's pending context to its watch: kept until that watch acks it (see `_hand_over`)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lane = str((body or {}).get("lane") or state.lanes.default)
    briefs = _hand_over(state.lane_briefs, state, lane, (body or {}).get("watch_id"))
    if briefs:
        state.wait_handed.add(lane)
    return web.json_response({"lane": lane, "context": briefs})


def _not_heard(state: TunnelState, lane: str) -> list[dict[str, Any]]:
    """Every clip of the lane he has not heard to its end: `{clip, where, said_at}`, oldest first."""
    now = time.time()
    rows = [{"clip": r["id"], "where": "playing" if r.get("playing") else r["where"],
             "said_at": now - r["age_s"] if r["age_s"] is not None else None} for r in _held_list(state, lane)]
    # ON NONE OF THOSE LISTS: a clip whose page went away while it played, or that he talked over, until its receipt or
    # the sweep; and one on its way back to the hold (`_parking`).
    rows += [{"clip": cid, "where": "unconfirmed", "said_at": rec["clip"].get("at")}
             for cid, rec in state.barged_inflight.items() if rec["lane"] == lane]
    rows += [{"clip": p["id"], "where": "held", "said_at": (p.get("released") or {}).get("at")}
             for p in state.parking if p["lane"] == lane]
    rows += [{"clip": cid, "where": "being_made", "said_at": None} for cid, said in state.saying_now.items()
             if said.get("lane") == lane]
    rows = list({r["clip"]: r for r in reversed(rows)}.values())         # one row a clip, the first place found
    return sorted(rows, key=lambda r: r["said_at"] or now)


def _with_clip_news(state: TunnelState, lane: str, refusal: dict[str, Any]) -> dict[str, Any]:
    """A `say` refused over turns nobody read, with the clip each turn came after: this is the moment an agent is about
    to ask him again. The turns are copied, since the caller's may be the log's shared cache."""
    rows, ends = _not_heard(state, lane), state.lane_clip_ends.get(lane, [])
    refusal["unread"] = [t if (began := clip_news.began_at(t)) is None else
                         {**t, **clip_news.fields(clip_news.for_turn(ends, rows, began))} for t in refusal["unread"]]
    if rows:
        refusal["not_heard"] = clip_news.waiting(rows)
    return refusal


async def handle_clips_take(request: web.Request) -> web.Response:
    """`POST /clips/take {lane, watch_id, turns: [{id, began}]}`: what became of a lane's clips, asked by its watch as
    it closes, so an answer never arrives before the news of the clip it answers. Handing over only as a watch OPENED
    told of a clip that ended meanwhile one result late, and its agent asked him again.

    `played` and `expired` as `/watching` hands them; `not_heard`, every clip of the lane he has not heard to its end,
    with where it is; `turns`, for each turn asked about, what he had heard when he began it (`clip_news.for_turn`)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400
        body = None
    wid = body.get("watch_id") if isinstance(body, dict) else None
    asked = body.get("turns", []) if isinstance(body, dict) else None
    if not (isinstance(wid, str) and wid and isinstance(asked, list)):
        return web.json_response({"error": "clip news is asked with {lane, watch_id, turns}", "code": "bad_request"},
                                 status=400)
    assert isinstance(body, dict)
    lane = str(body.get("lane") or state.lanes.default)
    rows = _not_heard(state, lane)
    ends = state.lane_clip_ends.get(lane, [])
    turns = {str(t["id"]): clip_news.for_turn(ends, rows, float(t["began"])) for t in asked
             if isinstance(t, dict) and isinstance(t.get("id"), int) and _finite(t.get("began"))}
    return web.json_response({"lane": lane, "played": _hand_over(state.lane_played, state, lane, wid),
                              "expired": _hand_over(state.lane_expired, state, lane, wid),
                              "not_heard": rows, "turns": turns})


async def handle_alerts_take(request: web.Request) -> web.Response:
    """Hand a lead its pending worker alerts and clear them (spec 058 FR5). An alert whose episode has
    already ended — the worker went back to work before the lead looked — is dropped, not delivered."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lane = str((body or {}).get("lane") or state.lanes.default)
    queued = state.lane_alerts.get(lane) or []
    # An ended episode leaves the queue here either way: it is never delivered, so there is nothing to ack.
    current = [a for a in queued if state.alert_tracker.current(a)]
    dropped = len(queued) - len(current)
    if current:
        state.lane_alerts[lane] = current
    else:
        state.lane_alerts.pop(lane, None)
    fresh = [alerts_mod.public(a) for a in _hand_over(state.lane_alerts, state, lane, (body or {}).get("watch_id"))]
    notify_status(state)
    return web.json_response({"lane": lane, "alerts": fresh, "dropped": dropped})


def queue_alerts(state: TunnelState, new: list[dict[str, Any]]) -> None:
    """Queue alerts for their leads (capped, oldest dropped) and push the change (spec 058 FR5)."""
    for a in new:
        q = state.lane_alerts.setdefault(str(a.get("lead")), [])
        if a.get("kind") in alerts_mod.SNAPSHOT_KINDS:
            # ONLY THE NEWEST DIGEST IS KEPT (spec 068 FR7): a lead back from an hour away reads one, not four. An unread
            # one that woke still had news the lead never saw, so its wake carries over to the one that replaces it.
            old = [x for x in q if x.get("kind") == a["kind"]]
            if any(x.get("wake") for x in old):
                a["wake"] = True
            q[:] = [x for x in q if x.get("kind") != a["kind"]]
        q.append(a)
        # Capped PER KIND OF NEWS: his canvas edits and a lead's worker alerts each keep their newest
        # LIAISON_ALERTS_MAX, so a burst of edits can't push out a blocked worker (second review of the canvas
        # edit, finding 5), nor the reverse.
        mine = a.get("kind") == "frame_edited"
        same = [x for x in q if (x.get("kind") == "frame_edited") == mine]
        if len(same) > config.LIAISON_ALERTS_MAX:
            drop = {id(x) for x in same[:-config.LIAISON_ALERTS_MAX]}
            q[:] = [x for x in q if id(x) not in drop]
        timing.stamp(state.session, "liaison_alert", lane=a.get("lane"), kind=a.get("kind"),
                     lead=a.get("lead"), for_s=a.get("for_s"),
                     **({"judged": a["judged"]} if a.get("judged") else {}))   # the hang alarm's log and pane
    if new:
        notify_status(state)


def _herdr_calls() -> dict[str, Any]:
    from . import fleet as _fleet
    return {"since": _fleet.HERDR_CALLS.get("since"), "counts": dict(_fleet.HERDR_CALLS.get("counts") or {})}


def _git_calls() -> dict[str, Any]:
    from . import fleet, gitruns
    # `failing`: each repo root where git keeps failing, git's reason and when it is tried again (fleet.git_failing)
    return {**gitruns.snapshot(), "failing": fleet.git_failing()}


def _loop_cost() -> dict[str, Any] | None:
    from . import loopcost
    return loopcost.snapshot()


def _gatherer_fetches() -> dict[str, int]:
    from . import fleet
    return fleet.gatherer_fetch_counts()


SNAPSHOT_WINDOW_S = 60.0
"""The window `snapshot_calls.per_minute` counts over."""
_SNAPSHOTS: dict[str, Any] = {"since": time.time(), "recent": {}, "total": {}}
"""Status snapshots by caller: `recent` {caller: deque of times in the window}, `total` {caller: count since start}."""


def _note_snapshot(caller: str, now: float | None = None) -> None:
    """Count one status snapshot for `caller`: `status` (GET /status), `pump` (the status stream's pump), `stream` (a
    stream's first snapshot), `other`. 🔴 THE LIVE COUNTER FOR THE /status COST (py-spy on the idle server: the snapshot
    was a third of the main thread, asked by the colony's voice reader several times a second), so a poller moving to
    the stream shows its drop here."""
    now = time.time() if now is None else now
    q = _SNAPSHOTS["recent"].setdefault(caller, deque())
    q.append(now)
    while q and q[0] < now - SNAPSHOT_WINDOW_S:
        q.popleft()
    _SNAPSHOTS["total"][caller] = _SNAPSHOTS["total"].get(caller, 0) + 1


def _snapshot_calls(now: float | None = None) -> dict[str, Any]:
    """{since, per_minute: {caller: snapshots in the last SNAPSHOT_WINDOW_S}, total: {caller: since start}}."""
    now = time.time() if now is None else now
    recent = {}
    for caller, q in _SNAPSHOTS["recent"].items():
        while q and q[0] < now - SNAPSHOT_WINDOW_S:
            q.popleft()
        recent[caller] = len(q)
    return {"since": _SNAPSHOTS["since"], "per_minute": recent, "total": dict(_SNAPSHOTS["total"])}


_STALL_READS: dict[str, dict[str, Any]] = {}
"""Per worker, its last screen read for spec 058's stall check: {pane, progress (its log's last write then), read_at,
error}. Reused until stall_read_due says read again."""


def stall_read_due(cached: dict[str, Any] | None, pane: str, progress: float | None, now: float,
                   state: str | None = None) -> bool:
    """Read this worker's screen now? Only when it can matter (mizar's post-restart check, vela 2026-11-15 18:03): never
    read or a new pane; no session log to judge by (the every-tick read it always had); the last read older than
    STALL_READ_NET_S; or its log moved since that read and has been quiet STALL_READ_QUIET_S, once per settled burst,
    when an error would be sitting on the screen (an API error is itself a log entry, so a fresh one moves the log).
    PURE."""
    if cached is None or cached.get("pane") != pane or progress is None:
        return True
    if now - float(cached.get("read_at") or 0) >= config.STALL_READ_NET_S:
        return True
    # A RETRY STALL'S SHAPE (mizar on 33587b9): Claude Code logs an API error once, when it gives up; while it retries
    # the banner is on the screen only, so the agent reads working with a still log. Read each tick once that has
    # lasted the stall threshold. Rare (a working agent's log rarely sits still that long), so it costs little.
    if state == "working" and now - progress >= config.liaison_stall_s():
        return True
    return progress != cached.get("progress") and now - progress >= config.STALL_READ_QUIET_S


def _stall_screen(lane: str, pane: str, progress: float | None, now: float,
                  state: str | None = None) -> tuple[str | None, float | None]:
    """The API error on this worker's screen and when its stall began (its log's last write before the read), read
    only when stall_read_due says so. A cached error counts only while the log hasn't moved: progress since the read
    means the agent carried on."""
    from . import fleet as _fleet
    cached = _STALL_READS.get(lane)
    if stall_read_due(cached, pane, progress, now, state):
        error = alerts_mod.find_api_error(_fleet.herdr_pane_tail(pane))
        cached = {"pane": pane, "progress": progress, "read_at": now, "error": error}
        _STALL_READS[lane] = cached
    if cached is None or not cached.get("error"):
        return None, None
    if progress is not None and progress != cached.get("progress"):
        return None, None
    return cached["error"], cached.get("progress")


def _resume_points(workers: list[str], session: str | None) -> dict[str, dict]:
    """{worker: the teardown gate's verdict on its `_status.md`} (alerts.resume_verdict), for the idle and teardown
    alerts. A boot-file role keeps no resume point, so it gets none, as herdr-grid's gate skips it. Stats and a line
    count of a file capped small by the same gate: cheap enough for every tick."""
    from . import fleet
    from .canvas.folder import safe_name
    from .canvas.server import canvas_root
    exempt = config.roster_boot_file_agents()
    starts = fleet.lane_session_start(workers)
    root = canvas_root(session or "main")
    out: dict[str, dict] = {}
    for lane in workers:
        if lane in exempt:
            continue
        path = root / safe_name(lane) / "_status.md"
        try:
            written = path.stat().st_mtime
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = sum(1 for _ in fh)
        except OSError:
            lines, written = None, None
        out[lane] = alerts_mod.resume_verdict(lines, written, starts.get(lane), str(path))
    return out


_JOB_AMBIGUOUS_TOLD: set[tuple[str, str]] = set()
"""(lane, job key) pairs whose ambiguous match was stamped already: once per job, not once per tick."""


def _alarm_jobs(doc: Any) -> dict[str, list[dict[str, Any]]]:
    """Each lane's background jobs from the agent-state file. Every one is work: TNI never makes a wait a job (a watch,
    away_wait.py, a Monitor; regulus, TNI branch job-waits)."""
    agents = (doc or {}).get("agents") if isinstance(doc, dict) else None
    return {str(a.get("lane")): [j for j in (a.get("jobs") or []) if isinstance(j, dict)]
            for a in agents or [] if isinstance(a, dict)}


def _job_key(job: dict[str, Any]) -> str:
    return f"{job.get('t')}|{job.get('command')}|{job.get('target')}"


def _job_cpu_rows(lane_jobs: dict[str, list[dict[str, Any]]], session: str | None,
                  procs: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """For the hang alarm: each lane's background jobs found among the machine's processes (jobcpu.match), with the CPU
    of each found tree per pid: {lane: [{key, state, cpu?: {pid: cpu_s}}]}. One process read for every lane, and only
    when some lane has a job. An ambiguous match judges nothing and is stamped once (vela)."""
    # Live (`procs` None), the table is read only as far as these jobs need it and CPU only for each matched tree
    # (jobcpu.snapshot, jobcpu.cpu_of); a given `procs` is a full table, CPU included.
    if not lane_jobs:
        return {}
    from . import jobcpu
    try:
        table = jobcpu.snapshot([j for js in lane_jobs.values() for j in js]) if procs is None else procs
    except Exception:                                    # noqa: BLE001 — no table, no early hang: the hour stands
        return {}

    def tree_cpu(pids: list[int]) -> dict[int, float]:
        want = set(pids)
        rows = [p for p in table if p["pid"] in want]
        if procs is None:
            return jobcpu.cpu_of(rows)
        return {p["pid"]: float(p.get("cpu_s") or 0.0) for p in rows}
    out: dict[str, list[dict[str, Any]]] = {}
    for lane, jobs in lane_jobs.items():
        rows = []
        for job in jobs:
            key, m = _job_key(job), jobcpu.match(job, table)
            row: dict[str, Any] = {"key": key, "state": m["state"]}
            if m["state"] == "matched":
                try:
                    row["cpu"] = tree_cpu(m["pids"])
                except Exception:                        # noqa: BLE001 — no CPU, no verdict: judged as unfound
                    row["state"] = "unmatched"
            elif m["state"] == "ambiguous" and (lane, key) not in _JOB_AMBIGUOUS_TOLD:
                _JOB_AMBIGUOUS_TOLD.add((lane, key))
                try:
                    timing.stamp(session or "main", "job_match_ambiguous", lane=lane, command=job.get("command"),
                                 target=job.get("target"), roots=m.get("roots"))
                except Exception:                        # noqa: BLE001 — a stamp never breaks the check
                    pass
            rows.append(row)
        out[lane] = rows
    return out


def _liaison_alert_inputs(workers: list[str], lanes: list[str] | None = None,
                          now: float | None = None, session: str | None = None,
                          board: dict | None = None) -> dict[str, dict[str, Any]]:
    """What spec 058's check reads for each worker: its state from the agent-state file (None for
    every worker while that is unavailable, so no episode runs on a guess), its herdr pane, its
    session-log activity (git-annotated files, for "uncommitted"), and any API error on its screen.
    For every lane (`lanes`, leads included) the hang alarm's two more: `progress`, its session log's and
    sub-agents' logs' newest write, and `jobs`, its background jobs running (agent-state file).
    SYNCHRONOUS (herdr + git + file IO): run it in an executor."""
    from . import agent_state, fleet, loopcost, own_lines
    # EACH PART CHARGED BY NAME (loopcost.part, status `loop_cost.parts`): the live tick read 0.54 s of CPU a call
    # where out of process it read under 0.1, and only a live counter can say which part spends it.
    part = loopcost.part
    every = list(lanes if lanes is not None else workers)
    own_lines.forget(set(workers))
    with part("alert.agent_state"):
        snap = agent_state.snapshot(every)
        states = snap.get("lanes") or {}
        got = agent_state.read()
    lane_jobs = _alarm_jobs(got.get("doc")) if "error" not in got else {}
    jobs = {lane: len(js) for lane, js in lane_jobs.items()}
    with part("alert.job_cpu"):
        job_cpu = _job_cpu_rows({ln: js for ln, js in lane_jobs.items() if ln in every and js}, session)
    with part("alert.progress"):
        judged = fleet.lane_progress_judged(every)   # with the log each lane's progress came from, for the alarm
    progress = {lane: d["at"] for lane, d in judged.items()}
    now = time.time() if now is None else now
    # The pane list the server keeps fresh (every PANES_REFRESH_S), trusted up to PANES_STALE_S as the rest of the
    # server trusts it: checked against the 20 s tick, it was older most ticks and herdr was listed again each time.
    panes, age = fleet.cached_agent_panes()
    if age is None or age > config.PANES_STALE_S:
        with part("alert.pane_list"):
            panes = fleet.herdr_panes()
    # THE BOARD THE PUSH ALREADY BUILT (`board`, the last lane_activity, made every FLEET_REFRESH_S) when it is under
    # ALERT_BOARD_FRESH_S old: building it again here was the tick's largest cost (profiled on 3a9a621). Older, or
    # none yet: built as before. Its age is its server_epoch, the time the board was BUILT: right only while every push
    # builds a new board; a push that resent an old board would read as fresh here.
    board_lanes = None
    if isinstance(board, dict) and isinstance(board.get("server_epoch"), (int, float)) \
            and now - float(board["server_epoch"]) <= config.ALERT_BOARD_FRESH_S:
        board_lanes = board.get("lanes") or {}
    if board_lanes is None:
        try:
            with part("alert.board_build"):
                # (no page pushing: this tick is the board's only reader, and asks once a tick)
                board_lanes = _fleet_activity(None, period_s=config.LIAISON_ALERT_TICK_S).get("lanes") or {}
        except Exception:
            board_lanes = {}
    try:
        with part("alert.resume_points"):
            resumes = _resume_points(workers, session)
    except Exception:                                # noqa: BLE001 — a bad read leaves the alert without a verdict
        resumes = {}
    out: dict[str, dict[str, Any]] = {}
    for lane in every:
        pane = panes.get(lane) or ""
        row: dict[str, Any] = {"state": (states.get(lane) or {}).get("state"), "pane": pane,
                               "progress": progress.get(lane), "jobs": jobs.get(lane, 0)}
        if lane in judged:
            row["judged"] = {k: v for k, v in judged[lane].items() if k != "at"}
            # IDLE AT ITS PROMPT, OR HUNG (magnus; alerts.at_prompt): read only for a lane the hang
            # alarm could fire on now, working and silent past the shortest limit. The log first, the screen only when
            # the log says the turn ended (one herdr read, as the stall check's). Both ride in `judged`.
            if row["state"] == "working" and now - judged[lane]["at"] >= config.liaison_hang_s():
                # THE NEWEST RECORD, NOT A STALE STAMP (magnus OK, vela; fleet.newest_record_at):
                # antares read 150+ min silent from its log's mtime while the log took records seconds before.
                # Whichever clock is later is the progress; `judged` says which one it was and carries both.
                with part("alert.hang_read"):
                    stamp, record = judged[lane]["at"], fleet.newest_record_at(judged[lane].get("log"), now)
                    if record is not None and record > stamp:
                        row["progress"] = progress[lane] = record
                    row["judged"].update(progress_from="record" if row["progress"] != stamp else "mtime",
                                         mtime_at=stamp, record_at=record)
                    row["turn_ended"] = fleet.turn_ended(judged[lane].get("log"))
                    if row["turn_ended"] and pane:
                        row["pane_mid_turn"] = fleet.pane_mid_turn(fleet.herdr_pane_tail(pane, 15))
                    row["judged"].update(turn_ended=row["turn_ended"], pane_mid_turn=row.get("pane_mid_turn"))
        if lane in job_cpu:
            row["job_cpu"] = job_cpu[lane]
        if lane in workers:   # a screen read per worker only, and only when it can matter: the hang alarm needs none
            with part("alert.stall_screen"):
                error, since = (_stall_screen(lane, pane, progress.get(lane), now, row["state"]) if pane
                                else (None, None))
            activity = board_lanes.get(lane)
            if row["state"] == "idle":
                # ITS OWN LINES, NOT THE FILE (own_lines): read from its session log only while idle with dirty edits
                try:
                    with part("alert.own_lines"):
                        activity = own_lines.mark(lane, activity, (judged.get(lane) or {}).get("log"))
                except Exception:                    # noqa: BLE001 — no verdict: every dirty file counts, as before
                    pass
            else:
                own_lines.drop(lane)                 # back at work: the next idle episode reads the log afresh
            row.update(activity=activity, error=error, error_since=since)
            if lane in resumes:
                row["resume"] = resumes[lane]
        out[lane] = row
    return out


def _deaf_nudge(lane: str, pane: str, agent_state: str | None, n: int, oldest: float) -> bool:
    """One line into a deaf lane's pane, only when it sits idle at its prompt with nothing typed (deaf.may_nudge, the
    input box read as scripts/herdr/pane-input.ps1 reads it). True when sent. SYNCHRONOUS (herdr): an executor's."""
    from . import deaf, fleet
    if agent_state != "idle":
        return False
    screen = fleet._herdr_run(["pane", "read", pane, "--source", "visible", "--lines", "40", "--ansi"])
    if not screen or not deaf.may_nudge(agent_state, deaf.split_pane_input(screen)):
        return False
    if fleet._herdr_run(["pane", "send-text", pane, deaf.nudge_line(lane, n, oldest)]) is None:
        return False
    return fleet._herdr_run(["pane", "send-keys", pane, "enter"]) is not None


async def _deaf_check(state: TunnelState, lanes: list[str], inputs: dict, loop: Any) -> None:
    """Deaf lanes (deaf.py): a lane with briefs waiting past COMMAND_BRIDGE_DEAF_S and no live watch. Its lead is told
    once per episode; its pane, if idle at an empty prompt, gets one line typed in, once per episode."""
    from . import deaf
    now = time.time()
    tr = getattr(state, "deaf_tracker", None)
    if tr is None:
        tr = state.deaf_tracker = deaf.Tracker()
    found = deaf.deaf_lanes({ln: b for ln, b in state.lane_briefs.items() if ln in lanes}, set(state.watching_lanes),
                            now, config.deaf_s())
    tr.forget(found)
    state.alert_tracker.deaf = {(ln, d["oldest"]) for ln, d in found.items()}   # a told lane that heard: dropped at take
    if not found:
        return
    panes = {ln: str((inputs.get(ln) or {}).get("pane") or "") for ln in found}
    if config.deaf_alert_on():
        queue_alerts(state, deaf.alerts(tr, found, lambda ln: alerts_mod._alert_lead(state.liaisons, state.teams, ln,
                                                                                     lanes), now, panes))
    if not config.deaf_nudge_on():
        return
    for ln, d in found.items():
        key = (ln, d["oldest"])
        if key in tr.nudged or not panes.get(ln):
            continue
        sent = await loop.run_in_executor(None, _deaf_nudge, ln, panes[ln], (inputs.get(ln) or {}).get("state"),
                                          d["n"], d["oldest"])
        if sent:
            tr.nudged.add(key)
            timing.stamp(state.session, "deaf_nudge", lane=ln, briefs=d["n"], waited_s=round(now - d["oldest"]))


async def _liaison_alert_loop(app: web.Application) -> None:
    """Spec 058: every LIAISON_ALERT_TICK_S, while liaison mode is on, check the workers and queue any
    alert newly due for its lead. A failure logs and the loop continues."""
    base: TunnelState = app["state"]
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(config.LIAISON_ALERT_TICK_S)
        # Each session keeps its own liaison map and tracker (spec 059), so each is checked.
        for state in list(base.hub.sessions.values()):
            if not state.liaisons:
                state.alert_tracker.forget(set())
                continue
            try:
                lanes = list(state.lanes.names)
                workers = [ln for ln in lanes if ln not in state.liaisons]
                inputs = await loop.run_in_executor(None, _liaison_alert_inputs, workers, lanes, None,
                                                    state.session, state.last_lane_activity)
                new = alerts_mod.evaluate(state.alert_tracker, state.liaisons, lanes, inputs,
                                          time.time(),
                                          idle_s=config.liaison_idle_s(),
                                          blocked_s=config.liaison_blocked_s(),
                                          stall_s=config.liaison_stall_s(),
                                          teams=state.teams,
                                          hang_s=config.liaison_hang_s(),
                                          hang_job_s=config.liaison_hang_job_s())
                queue_alerts(state, new)
                # DEAF LANES (deaf.py): briefs waiting and no watch; its lead told once, an idle empty pane nudged once
                await _deaf_check(state, lanes, inputs, loop)
                # THE FLEET DIGEST (spec 068): on its own clock, from this tick's inputs and the tracker just updated;
                # the asks command runs in the executor, once per digest, never in the loop.
                every = config.fleet_digest_s()
                if every > 0 and time.time() - state.digest_at >= every and not state.digest_running:
                    state.digest_at = time.time()
                    state.digest_running = True
                    asyncio.create_task(_fleet_digest_pass(state, lanes, inputs))   # a slow asks source never holds a tick
                # THE HEARTBEAT (wakes a lead about its quiet lanes), the same way: its own clock and task, from this tick's inputs.
                if _heartbeat_due(state.heartbeat_at, state.heartbeat_running, time.time()):
                    state.heartbeat_at = time.time()
                    state.heartbeat_running = True
                    asyncio.create_task(_heartbeat_pass(state, lanes, inputs))
            except Exception as exc:                 # noqa: BLE001 — a bad pass must not end the loop
                state.fail("liaison_alerts", f"liaison alert check failed: {exc}")
        try:
            _tell_engine_degraded([s for s in base.hub.sessions.values() if s.liaisons])
        except Exception as exc:                     # noqa: BLE001 — nor a failed engine alert
            base.fail("liaison_alerts", f"engine_degraded alert failed: {exc}")


async def _fleet_digest_pass(state: TunnelState, lanes: list[str], inputs: dict[str, dict[str, Any]]) -> None:
    """One fleet digest (spec 068): read the asks out of the loop, join them with this tick's inputs and the tracker,
    and queue one digest per lead. A failure is logged and the next period tries again."""
    try:
        asks, why = await asyncio.get_running_loop().run_in_executor(
            None, fleet_digest.read_asks, config.asks_argv(), config.asks_timeout_s())
        if not state.liaisons:
            return
        digests, state.digest_prev = fleet_digest.digest(
            lanes, inputs, state.alert_tracker, asks, why, state.liaisons, state.teams, time.time(),
            fleet_digest.thresholds(), state.digest_prev, live=_live_lane_labels())
        queue_alerts(state, digests)
    except Exception as exc:                         # noqa: BLE001 — a bad digest must not end anything
        state.fail("fleet_digest", f"fleet digest failed: {exc}")
    finally:
        state.digest_running = False


def _wait_over(state: TunnelState, lane: str) -> None:
    """The lane spoke, briefed or took up something new, so what it said it was waiting on is over."""
    state.stated_waits.pop(lane, None)
    state.wait_handed.discard(lane)


def _watch_opened(state: TunnelState, lane: str) -> None:
    """A watch opened on `lane`: its stated wait ends if a turn or brief reached it since, and a plain re-arm leaves it."""
    if lane in state.wait_handed:
        _wait_over(state, lane)


def _heartbeat_due(last: float, running: bool, now: float) -> bool:
    every = config.heartbeat_s()
    return every > 0 and now - last >= every and not running


def _heartbeat_evidence(state: TunnelState, lanes: list[str], seen: dict) -> dict[str, dict[str, Any]]:
    """What only a quiet lane is read for: the work running under it with its CPU since the last heartbeat, and its
    screen's last lines. `seen` holds the CPU samples and is updated. SYNCHRONOUS (processes + herdr): an executor's."""
    from . import agent_state, fleet
    got = agent_state.read()
    work = {ln: js for ln, js in heartbeat.open_work(got.get("doc") if "error" not in got else None).items() if ln in lanes}
    kids = heartbeat.children(work, _job_cpu_rows(work, state.session), seen, time.time())
    panes, _age = fleet.cached_agent_panes()
    out = {}
    for lane in lanes:
        pane = panes.get(lane)
        screen = fleet._herdr_run(["pane", "read", pane, "--source", "visible", "--lines", "40", "--ansi"]) if pane else None
        out[lane] = {"children": kids.get(lane) or [], "tail": heartbeat.tail_of(screen)}
    return out


async def _heartbeats(state: TunnelState, lanes: list[str], inputs: dict[str, dict[str, Any]],
                      seen: dict) -> list[dict[str, Any]]:
    """The heartbeat alerts as of now: each source read out of the loop, then the pure rows."""
    loop = asyncio.get_running_loop()
    limit = config.asks_timeout_s()
    (asks, asks_why), (slot, slot_why) = await asyncio.gather(
        loop.run_in_executor(None, lambda: fleet_digest.read_asks(config.asks_argv(), limit)),
        loop.run_in_executor(None, lambda: heartbeat.read_slot(config.slot_argv(), limit)))
    th = {"quiet_s": config.heartbeat_quiet_s(), "wait_ttl_s": config.wait_ttl_s()}
    now = time.time()
    quiet = heartbeat.quiet(lanes, inputs, state.liaisons, state.teams, asks, now, th, live=_live_lane_labels())
    if not quiet:
        return []
    found = await loop.run_in_executor(None, _heartbeat_evidence, state, quiet, seen)
    full = {ln: {**(inputs.get(ln) or {}), **found.get(ln, {})} for ln in quiet}
    rows = heartbeat.rows(quiet, full, state.alert_tracker, state.stated_waits, slot, asks, now, th)
    unread = {k: why for k, why in (("asks", asks_why), ("slot", slot_why)) if why}
    return heartbeat.alerts_for(rows, lanes, state.liaisons, state.teams, now, unread)


async def _heartbeat_pass(state: TunnelState, lanes: list[str], inputs: dict[str, dict[str, Any]]) -> None:
    """One heartbeat, queued for its leads. A failure is logged and the next period tries again."""
    try:
        new = await _heartbeats(state, lanes, inputs, state.heartbeat_cpu)
        if state.liaisons:
            # ONE NOBODY TOOK IS DROPPED once its lead has no quiet lane left: it would wake them on agents now busy.
            quiet_for = {a["lead"] for a in new}
            for lead, q in list(state.lane_alerts.items()):
                kept = q if lead in quiet_for else [a for a in q if a.get("kind") != "heartbeat"]
                if len(kept) == len(q):
                    continue
                if kept:
                    state.lane_alerts[lead] = kept
                else:
                    del state.lane_alerts[lead]
                notify_status(state)
            queue_alerts(state, new)
    except Exception as exc:                         # noqa: BLE001 — a bad heartbeat must not end anything
        state.fail("heartbeat", f"heartbeat failed: {exc}")
    finally:
        state.heartbeat_running = False


async def handle_debug_memory(request: web.Request) -> web.Response:
    """`POST /debug/memory {action: start|mark|diff|stop, top?}`: where Python's memory grows (memtrace.py). Off until
    `start`; a snapshot of a big process takes a while, so every action runs off the event loop."""
    from . import memtrace
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400, never a crash
        body = None
    action = body.get("action") if isinstance(body, dict) else None
    top = body.get("top") if isinstance(body, dict) else None
    acts = {"start": memtrace.start, "mark": memtrace.mark, "stop": memtrace.stop,
            "diff": lambda: memtrace.diff(top if isinstance(top, int) and 0 < top <= 100 else memtrace.TOP)}
    if action not in acts:
        return web.json_response({"error": "action is start, mark, diff or stop", "code": "bad_request",
                                  "remedy": "command-bridge memory start|mark|diff|stop"}, status=400)
    if action != "stop" and state.capturing:
        # A snapshot holds the interpreter lock for every traced block (273 ms at 100 k), and a gap there is a
        # gap in his voice: measured only while the orb is off.
        return web.json_response({"error": f"his orb is capturing: {action} waits until it is off", "code": "capturing",
                                  "remedy": f"command-bridge memory {action} once the orb is off"}, status=409)
    out = await asyncio.get_running_loop().run_in_executor(None, acts[action])
    timing.stamp(state.session, "memtrace", action=action, **{k: out[k] for k in ("traced_kb", "grew_kb") if k in out})
    return web.json_response(out)


async def handle_fleet_heartbeat(request: web.Request) -> web.Response:
    """`GET /fleet/heartbeat[?lead=<lane>]`: the heartbeat built now, READ-ONLY: nothing is queued, and
    the CPU samples the next one measures from are not moved."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    if not state.liaisons:
        return web.json_response({"heartbeats": [], "why": "liaison mode is off: no lead to wake"})
    lanes = list(state.lanes.names)
    workers = [ln for ln in lanes if ln not in state.liaisons]
    inputs = await asyncio.get_running_loop().run_in_executor(None, _liaison_alert_inputs, workers, lanes, None,
                                                              state.session, state.last_lane_activity)
    found = await _heartbeats(state, lanes, inputs, dict(state.heartbeat_cpu))
    lead = request.query.get("lead")
    every = config.heartbeat_s()
    return web.json_response({"heartbeats": [alerts_mod.public(a) for a in found if not lead or a["lead"] == lead],
                              "next_heartbeat_in_s": max(0, int(state.heartbeat_at + every - time.time())) if every > 0 else None})


async def handle_waiting(request: web.Request) -> web.Response:
    """`POST /waiting {lane, kind, what?}`: a lane says what it is waiting on; `none` takes it back."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400
        body = None
    body = body if isinstance(body, dict) else {}
    lane, kind, what = (str(body.get(k) or "").strip() for k in ("lane", "kind", "what"))
    remedy = f"command-bridge waiting --lane <you> <{'|'.join(heartbeat.KINDS)}> [<what>]"
    if not lane or kind not in heartbeat.KINDS:
        return web.json_response({"error": "a wait names its lane and one of " + ", ".join(heartbeat.KINDS),
                                  "code": "bad_request", "remedy": remedy}, status=400)
    if lane not in state.lanes.names:
        return web.json_response({"error": f"no lane named '{lane}'", "code": "unknown_lane", "remedy": remedy,
                                  "lanes": list(state.lanes.names)}, status=400)
    if kind == "ruling" and not what:
        return web.json_response({"error": "a ruling names the key of the ask it waits on", "code": "bad_request",
                                  "remedy": "command-bridge waiting --lane <you> ruling <ask key>"}, status=400)
    _wait_over(state, lane)       # (whatever reached it before this is behind it: re-arming its watch must not clear this)
    if kind != "none":
        state.stated_waits[lane] = {"kind": kind, "what": what[:200], "at": time.time()}
    return web.json_response({"lane": lane, "waiting": None if kind == "none" else {"kind": kind, "what": what[:200]}})


async def _start_liaison_alerts(app: web.Application) -> None:
    # Only on a real serve (run() sets the port), like `_start_paths`: a test that builds the app never
    # runs herdr.
    if app.get("port") is not None:
        app["liaison_alerts_task"] = asyncio.create_task(_liaison_alert_loop(app))


async def _agent_state_loop(interval_s: float) -> None:
    """Look at the agent-state file every `interval_s`, whether or not a page or an alert reads it, so a
    gatherer that dies is started again (`snapshot` starts it when the file is missing or stale)."""
    from . import agent_state
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(None, agent_state.snapshot, [])
        except Exception:                            # noqa: BLE001 — a bad look must not end the loop
            pass
        await asyncio.sleep(interval_s)


async def _start_agent_state(app: web.Application) -> None:
    """TNI spec 002 FR12: a serving Command Bridge brings the agent-state gatherer up when its file is
    missing or stale: at start, and on a periodic check after, since a file still fresh at start goes
    stale with nothing reading it. Only on a real serve (run() sets the port): a test that builds the
    app never spawns a process."""
    if app.get("port") is None:
        return
    from . import agent_state
    agent_state.AUTOSTART["on"] = True
    app["agent_state_task"] = asyncio.create_task(_agent_state_loop(config.AGENT_STATE_CHECK_S))
    # The board's first gatherer document, fetched now so the first page's ready frame finds it (fleet._GDOC_FIRST).
    if config.fleet_source() == "gatherer":
        from . import fleet
        fut = asyncio.get_running_loop().run_in_executor(None, fleet.warm_gatherer_doc)
        fut.add_done_callback(lambda f: f.exception())


def _ask_companion() -> None:
    """Start the companion if it's down (companion.ensure: set, rate-limited, probed), off the event loop: its probe
    can take TNI_CONNECT_TIMEOUT_S. Only on a real serve (`_start_companion` turns it on)."""
    from . import companion
    if not companion.STATE["on"]:
        return
    fut = asyncio.get_running_loop().run_in_executor(None, companion.ensure)
    fut.add_done_callback(lambda f: f.exception())   # ensure never raises; read it so nothing is logged as lost


SERVE_CODE: dict[str, Any] | None = None
"""What `serve` started from, taken once in `run()` (`code_info`), reported as `status.code`; None in tests."""


def code_info(repo: Any, now: float | None = None) -> dict[str, Any]:
    """The commit of the checkout at `repo`, whether its TRACKED files differ from it, and when this was read
    (vela, 2026-11-14 13:08: which code a running serve has, proven rather than inferred from its start time).
    No git or no checkout (an installed wheel) gives commit None, never an error.

    ONLY ITS OWN CHECKOUT (mizar, 2026-11-14, on c555faa): `git -C` walks up to any enclosing repo, so a copy of
    the package inside another checkout reported that outer repo's HEAD as proven. The repo's top has to be
    `repo` itself, else commit None."""
    import subprocess

    from . import gitruns
    at = time.time() if now is None else now
    none = {"commit": None, "dirty": None, "started_at": at}
    try:
        top = gitruns.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], capture_output=True,
                          text=True, timeout=10)
        def same(p: str) -> str:
            return os.path.normcase(os.path.realpath(p))
        if top.returncode != 0 or same(top.stdout.strip()) != same(str(repo)):
            return none
        head = gitruns.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                           timeout=10)
        if head.returncode != 0:
            return none
        st = gitruns.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
                         capture_output=True, text=True, timeout=10)
        return {"commit": head.stdout.strip(), "dirty": bool(st.stdout.strip()), "started_at": at}
    except (OSError, subprocess.SubprocessError):
        return none


async def _start_companion(app: web.Application) -> None:
    """JJ: "I would like TNI to start together with Command Bridge." · "Always." A serve asks
    for its companion at its start, never waiting for it. Only on a real serve (run() sets the port): a test
    that builds the app never spawns a process."""
    if app.get("port") is None:
        return
    from . import companion
    companion.STATE["on"] = True
    _ask_companion()
    app["companion_task"] = asyncio.create_task(_companion_loop(app, companion.HUNG_CHECK_S))


async def _companion_loop(app: Any, interval_s: float) -> None:
    """JJ, on a TNI that held its port and answered nothing: "let's fix that." Look at the
    companion every `interval_s` whether or not the colony tab asks (he opens TNI on its own port too), off the
    event loop: a silent probe takes up to `companion.HUNG_ANSWER_S` (companion.watch_once: HUNG, NOT BUSY)."""
    from . import companion
    loop = asyncio.get_running_loop()
    # Its own record, for `status.companion_watch` (vela): it stamps nothing until it acts, so
    # without this nothing could say the watch was alive.
    companion.STATE["watching"] = True
    try:
        while True:
            await asyncio.sleep(interval_s)
            try:
                got = await loop.run_in_executor(None, companion.watch_once)
            except Exception as exc:                     # noqa: BLE001 — a bad look must not end the loop
                got = {"error": str(exc)[:120]}
            companion.STATE["last_look_at"], companion.STATE["last_look"] = time.time(), got
            try:
                base = app.get("state")
                _tell_companion_down(list(base.hub.sessions.values()) if base is not None else [])
            except Exception:                            # noqa: BLE001 — nor a failed alert
                pass
    finally:
        companion.STATE["watching"] = False


def _tell_companion_down(states: list[TunnelState]) -> None:
    """GIVE UP, AND SAY SO (mizar): once per giving up, an alert to each session's liaison, like the hang alarm."""
    from . import companion
    news = companion.news()
    if not news:
        return
    reached = False
    for state in states:
        new = alerts_mod.companion_down(state.liaisons, state.teams, news, time.time())
        if new:
            queue_alerts(state, new)
            reached = True
    if reached:          # (no liaison on anywhere: asked again next look, so one turned on later still hears it)
        companion.told()


def _tell_engine_degraded(states: list[TunnelState]) -> None:
    """ONE ALERT PER START (degraded.py; magnus): each engine on a fallback goes to the liaison that
    speaks to him in every session, stamped `engine_degraded`, then marked told. With no liaison on anywhere it is asked
    again next pass, so one turned on later still hears it."""
    from . import degraded
    items = degraded.news()
    if not items:
        return
    reached = False
    for state in states:
        new = [a for it in items for a in alerts_mod.engine_degraded(state.liaisons, state.teams, it, time.time())]
        if new:
            queue_alerts(state, new)
            for it in items:
                timing.stamp(state.session, "engine_degraded", engine=it["engine"], fallback=it["fallback"],
                             why=it["why"])
            reached = True
    if reached:
        degraded.told([it["engine"] for it in items])


FRONT_CHECK: dict[str, Any] = {}
"""The last live check of an asserted COMMAND_BRIDGE_PUBLIC_URL: {url, ok, audience, at}, empty until the first one. The snapshot
carries it (`front_check`) and `status` reads `phone` from it, so no CLI process ever waits on the front."""


async def _front_loop(interval_s: float, port: int | None = None) -> None:
    """mizar, 2026-11-14: phone.ready said true while Tailscale was down, and a check in the CLI cost every agent's
    status ~3.5 s (a new process each time, so nothing cached). This one long-lived loop checks the front every
    `interval_s`, off the event loop, and keeps the answer, a failure included, until the next. Nothing set: nothing
    checked, and the result is cleared so a front unset since reads as unasserted."""
    from . import cli as _cli
    from . import paths as _paths
    loop = asyncio.get_running_loop()
    while True:
        url = config.public_url()
        if url:
            ok = await loop.run_in_executor(None, _cli._front_check, url)
            who = await loop.run_in_executor(None, _paths.front_audience, url, port)
            FRONT_CHECK.clear()
            FRONT_CHECK.update({"url": url, "ok": bool(ok), "audience": who, "at": time.time()})
        else:
            FRONT_CHECK.clear()
        await asyncio.sleep(interval_s)


async def _start_front_check(app: web.Application) -> None:
    """Only on a real serve (run() sets the port): a test that builds the app never reaches the network."""
    if app.get("port") is None:
        return
    from . import cli as _cli
    app["front_check_task"] = asyncio.create_task(_front_loop(_cli.FRONT_CHECK_EVERY_S, app["port"]))


async def _stop_front_check(app: web.Application) -> None:
    task = app.get("front_check_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _stop_companion(app: web.Application) -> None:
    task = app.get("companion_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _stop_agent_state(app: web.Application) -> None:
    task = app.get("agent_state_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _stop_liaison_alerts(app: web.Application) -> None:
    task = app.get("liaison_alerts_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def handle_idle_fired(request: web.Request) -> web.Response:
    """Record that a lane's watch reported the silence after this anchor clip (spec 024 FR4/TC2)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lane = str((body or {}).get("lane") or state.lanes.default)
    clip = str((body or {}).get("clip") or "")
    if clip:
        state.lane_idle_fired[lane] = clip
    return web.json_response({"lane": lane, "fired": clip or None})


async def handle_fleet_digest(request: web.Request) -> web.Response:
    """`GET /fleet/digest[?lead=<lane>]` (spec 068 FR8): the fleet digest built now, READ-ONLY: nothing is queued and
    the wake memory (`digest_prev`) is not moved, so `wake` says what the next scheduled digest would decide."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    if not state.liaisons:
        return web.json_response({"digests": [], "why": "liaison mode is off: no lead to send a digest to"})
    loop = asyncio.get_running_loop()
    lanes = list(state.lanes.names)
    workers = [ln for ln in lanes if ln not in state.liaisons]
    inputs = await loop.run_in_executor(None, _liaison_alert_inputs, workers, lanes, None, state.session,
                                        state.last_lane_activity)
    asks, why = await loop.run_in_executor(None, fleet_digest.read_asks, config.asks_argv(), config.asks_timeout_s())
    digests, _ = fleet_digest.digest(lanes, inputs, state.alert_tracker, asks, why, state.liaisons, state.teams,
                                     time.time(), fleet_digest.thresholds(), dict(state.digest_prev),
                                     live=_live_lane_labels())
    lead = request.query.get("lead")
    if lead:
        digests = [d for d in digests if d.get("lead") == lead]
    return web.json_response({"digests": [alerts_mod.public(d) for d in digests],
                              "next_digest_in_s": max(0, int(state.digest_at + config.fleet_digest_s() - time.time()))
                              if config.fleet_digest_s() > 0 else None})


async def handle_fleet_state(request: web.Request) -> web.Response:
    """Each lane's state, for `watch --fleet` (spec 025 FR4), read from the agent-state file (TNI spec
    002 FR11): the same answer the page's cards read (`_with_fleet_state`). 503 with the reason when
    that file is missing or stale; a serving Command Bridge starts the gatherer meanwhile."""
    from . import agent_state
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    snap = await asyncio.get_running_loop().run_in_executor(
        None, agent_state.snapshot, list(state.lanes.names))
    if "error" in snap:
        return web.json_response(snap, status=503)
    return web.json_response({"server_epoch": time.time(), "agent_state_t": snap.get("t"),
                              "lanes": snap["lanes"]})


async def handle_fleet_pin(request: web.Request) -> web.Response:
    """`POST /fleet/pin {repo, x, y}` pins a repo box where he dropped it (canvas units); `{repo, unpin:
    true}` hands it back to the packer. Returns `{pins}`. Other pages get it on the next fleet broadcast."""
    from . import fleet
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        body = None
    repo = body.get("repo") if isinstance(body, dict) else None
    if not isinstance(repo, str) or not repo.strip():
        return web.json_response({"error": "name the repo box", "code": "invalid_input"}, status=400)
    assert isinstance(body, dict)
    if body.get("unpin"):
        return web.json_response({"pins": fleet.unpin_repos([repo])["pins"]})
    xy = [body.get("x"), body.get("y")]
    nums = [float(v) for v in xy if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(nums) != 2 or not all(math.isfinite(v) for v in nums):
        return web.json_response({"error": "x and y must be finite numbers", "code": "invalid_input"}, status=400)
    return web.json_response({"pins": fleet.save_pin(repo.strip(), nums[0], nums[1])})


async def handle_fleet_gatherer(request: web.Request) -> web.Response:
    """The repo canvas's `sunflower ²` tab: the gatherer's `GET /entities` (TNI spec 005), mapped to the board the
    sunflower draws (`gatherer_board.page_payload`). JJ: "the sunflower but with the new
    gatherer ... so that I have the two tabs and I can compare."

    The gatherer binds 127.0.0.1 and lists file names from private repos, so it reaches a phone only through
    here, and only past `_check`, exactly as `/fleet/state`. Neither the token nor anything of the request goes
    upstream: the target is the fixed `/entities` on the configured base. Gatherer down or hung: a quick 503
    with the remedy, and the tab says so."""
    from . import gatherer_board
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason, "code": "gatherer_auth",
                                  "remedy": "open the page with ?token="}, status=403)
    if not config.gatherer_url():
        return web.json_response({"error": "no gatherer on an isolated run", "code": "gatherer_down",
                                  "remedy": "set COMMAND_BRIDGE_GATHERER_URL to a scratch gatherer"}, status=503)
    # THE BOARD'S OWN DOCUMENT, NEVER A FETCH OF ITS OWN: this tab polls every 2 s, and each poll used to fetch the whole
    # entities document again and parse it on the event loop, beside the board's push fetching the same document; now
    # both read the one kept by fleet._gatherer_doc (fetched at most once a GATHERER_REFRESH_S on its fetch thread,
    # asked "unchanged?" with its tag, kept parsed). Off the loop: a fresh server's first call waits for its first fetch.
    from . import fleet
    doc, _why = await asyncio.get_running_loop().run_in_executor(None, fleet._gatherer_doc, False)
    if not isinstance(doc, dict):
        # A plain sentence: the page shows `error` as is, and aiohttp's text names sockets and hosts.
        return web.json_response({"error": "isn't answering", "code": "gatherer_down",
                                  "remedy": config.agents_cmd() or "start Tokens Not Included's tni-agents"},
                                 status=503, headers={"Cache-Control": "no-store"})
    # The lines between agents (JJ): the message events since the page's cursor, from the follower's ring.
    try:
        msg_since: int | None = int(request.query["msg_since"])
    except (KeyError, ValueError):
        msg_since = None
    events, msg_seq = _gatherer_messages(request.app, msg_since)
    payload = await asyncio.get_running_loop().run_in_executor(
        None, gatherer_board.page_payload, doc, state.session, None, events)
    payload["msg_seq"] = msg_seq
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def handle_watching(request: web.Request) -> web.Response:
    """The agent has gone back into `watch`. Therefore it is listening — derive, do not ask.

    **The agent no longer declares what it is doing; the tool observes it.** Reported 2026-08-07:
    *"I have noticed that you are controlling the status changes using commands. But I would like
    to remove that control... when a watch resolves and you don't run another one, that means
    you're thinking. If it detects that you are running another watch, that means you're
    listening."*

    He is right, and this file already contains the argument: the comment on the read boundary
    says **state that can drift from reality should not be maintained by hand.** That was written
    about the cursor, and it applies unchanged here — an agent announcing "I am thinking" is a
    claim, and a claim is wrong exactly when it matters, which is when the agent has stopped
    doing what it said.

    The four states are now each derived from an event the server can see for itself:

        transcribing   audio arrived and Parakeet is running
        thinking       `watch` HANDED TURNS OVER and no new watch has started
        synthesizing   `/say` is in flight
        speaking       the client reported playback beginning
        idle           a `watch` is open  <- this endpoint

    Nothing is left for the agent to remember, which means nothing is left for it to forget.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    watching = bool((body or {}).get("open", True))

    # BOTH EDGES, and the second one is the half that was missing. A watch OPENING means the
    # agent is listening; a watch RETURNING means it is not — it is holding turns and deciding
    # what to do, which is precisely "thinking".
    #
    # Reporting only the opening made the state useless in the case that matters: the loop
    # drains by re-watching, so the flip to thinking survived for milliseconds and the real
    # 20-second think that followed the last drain was painted "Listening" the whole way. The owner,
    # 2026-08-07: "I haven't seen the thinking that often. Whenever the watch resolves and there's
    # no watch going on, I don't see thinking."
    #
    # Either direction only ever moves between idle and thinking. Neither may interrupt work
    # already in flight: a watch is routinely re-armed while a reply is still playing (that is the
    # normal loop), and stamping over `speaking` or `synthesizing` would blank the orb
    # mid-sentence.
    # A WAIT THAT CAME BACK WITH NOTHING ENDS THE BATCH. The agent asked "anything more before
    # I speak?" and the answer was no, so it is no longer holding unanswered turns and its next
    # call is a listen again. Without this the instant-return mode would latch on for an agent
    # that consumed turns and then never replied.
    # WHICH lane is waiting, so a second agent on a second lane is not refused (TC7). A caller
    # that names no lane is the single-agent case and is recorded against the default lane, which
    # is the lane it is in fact watching.
    lane = str((body or {}).get("lane") or state.lanes.default)
    # ONE WATCH PER LANE, THE NEWEST WINS (2026-10-01). An open records its `watch_id` as the lane's
    # owner (published on /status as `lane_watch_ids`, which the older watch polls and steps aside
    # on). A close from a watch that is no longer the owner is a superseded watch saying goodbye —
    # ignored entirely, or it would mark the lane unwatched while its replacement is listening.
    _wid = (body or {}).get("watch_id")
    if watching and _wid:
        state.lane_watch_ids[lane] = str(_wid)
    elif not watching and _wid and state.lane_watch_ids.get(lane) not in (None, str(_wid)):
        return web.json_response({"ok": True, "superseded": True})
    elif not watching and _wid:
        state.lane_watch_ids.pop(lane, None)
    # ⚠ ONLY THIS LANE'S BATCH ENDS (spec 018 FR1). This clear used to be session-wide, so a
    # BYSTANDER lane's empty watch ended the batch of an agent that was still composing an answer
    # — and that agent's next pre-reply check was downgraded to a listen and waited a full rung.
    # Timed by JJ at sixty seconds. Moved below the lane resolution because it now
    # needs the name.
    if not watching and bool((body or {}).get("empty")):
        state.lane_holds_turns[lane] = False
        state.agent_holds_turns = any(state.lane_holds_turns.values())
    if watching:
        state.watching_lanes.add(lane)
        _watch_opened(state, lane)
    else:
        state.watching_lanes.discard(lane)
    state.watch_open = bool(state.watching_lanes)
    # A WATCH OPENING FROM `--since N` IS THIS LANE SAYING IT HAS READ THROUGH N (2026-09-30).
    # Only a watch that RETURNS turns ever posted `/consumed`, so a lane that booted and sat in quiet
    # watches never reported a read position, and the page counted every turn he ever spoke to it as
    # unread. Monotonic like the consume path, persisted and broadcast the same way.
    _raw_since = (body or {}).get("since")
    try:
        _since = int(_raw_since) if _raw_since is not None else None
    except (TypeError, ValueError):
        _since = None
    if watching and _since is not None and _since > state.lane_consumed.get(lane, -1):
        state.lane_consumed[lane] = _since
        store.write_consumed_cursor(state.session, state.consumed_cursor, lanes=state.lane_consumed)
        await _broadcast_json(state, {"type": "consumed", "cursor": state.consumed_cursor,
                                      "pending": state.pending_turns(),
                                      "read_through": dict(state.lane_read_through),
                                      "lane_consumed": dict(state.lane_consumed)})
        await _release_live_hold(state, "read")
    # 🔴 THE EVENT THE TIMING LOG NEVER HAD (spec 018 FR5). Every other stage of an exchange was
    # stamped and the WAIT was not — so the log could show how long an agent took to answer and
    # never why, and the sixty-second pause JJ timed was invisible in the one place built to make
    # latency visible. `holds` is the fact that decides fast-check versus long-listen, recorded at
    # the moment it is read rather than reconstructed afterwards.
    timing.stamp(state.session, "watch_open" if watching else "watch_closed",
                 lane=lane, holds=bool(state.lane_holds_turns.get(lane)),
                 watching=sorted(state.watching_lanes))
    # ATTRIBUTED TO THE LANE THAT SAID IT (FR8). Without this a background agent re-arming its
    # watch would repaint the orb of the agent he is actually talking to — publishing one agent's
    # state through another's channel, which is the defect `agent_state` and `muted` were already
    # separated to avoid.
    mine = state.lane_states.get(lane, "idle")
    if watching:
        if mine == "thinking":
            await _set_agent_state(state, "idle", lane=lane)
    elif mine == "idle":
        await _set_agent_state(state, "thinking", lane=lane)
    # 🔴 HANDED OVER HERE, ON THE OPENING EDGE, AND CLEARED IN THE SAME BREATH. This is the moment
    # the agent comes back to listen, which is exactly when "the thing you said never reached him"
    # is still worth acting on — it can restate before he asks again. Clearing on delivery is what
    # stops a re-armed watch announcing the same dead reply every 30 seconds forever.
    # (Kept until the watch acks its printed result when it names itself, like briefs: see `_hand_over`. A re-open
    # mid-watch names itself as `take_as`, which hands over without claiming the lane the way `watch_id` does.)
    _taker = (body or {}).get("take_as") or _wid
    # A FOREGROUND WATCH GETS BACK what a background watch took and nobody was shown to read: the earliest such turn,
    # so it reads again from just before it (`redeliver_since`) and marks those turns redelivered. A background watch
    # never does: its result may go unread again.
    # An explicit `--since N` (`seen`) is the agent saying it read through N: those turns are seen, not handed back.
    _seen = (body or {}).get("seen")
    if watching and isinstance(_seen, int) and not isinstance(_seen, bool) and state.lane_bg_unseen.get(lane):
        left = [i for i in state.lane_bg_unseen[lane] if i > _seen]
        if left:
            state.lane_bg_unseen[lane] = left
        else:
            state.lane_bg_unseen.pop(lane, None)
    unseen = state.lane_bg_unseen.get(lane) or []
    redeliver = (min(unseen) - 1) if (watching and unseen and not (body or {}).get("background")) else None
    expired = _hand_over(state.lane_expired, state, lane, _taker) if watching else []
    # …and what DID reach him, the same way (JJ): the agent can stop wondering whether a
    # held clip was heard, and never re-says one that was.
    played = _hand_over(state.lane_played, state, lane, _taker) if watching else []
    return web.json_response({"agent_state": state.agent_state,
                              "lane": lane, "watching_lanes": sorted(state.watching_lanes),
                              **({"expired": expired} if expired else {}),
                              **({"played": played} if played else {}),
                              **({"redeliver_since": redeliver} if redeliver is not None else {})})


def _note_seen(state: TunnelState, lane: str, turn_ids: Any, background: bool) -> None:
    """A watch handed these turns over. A BACKGROUND watch's go on the lane's unseen list (its result is a file the
    agent may never read); a FOREGROUND watch's come off it, because its result is in the agent's hands."""
    ids = {int(i) for i in (turn_ids or []) if isinstance(i, int) and not isinstance(i, bool)}
    if not ids:
        return
    have = set(state.lane_bg_unseen.get(lane) or [])
    have = (have | ids) if background else (have - ids)
    if have:
        state.lane_bg_unseen[lane] = sorted(have)
    else:
        state.lane_bg_unseen.pop(lane, None)


def _unseen_refusal(state: TunnelState, lane: str, seen: Any) -> dict[str, Any] | None:
    """The say gate for turns a background watch took (FR9 in shape): a say carrying `seen` at or past them clears
    them and passes; one that does not is refused with their full text, read from the turn log, and that counts as
    reading them. None when nothing is unseen."""
    unseen = state.lane_bg_unseen.get(lane) or []
    if not unseen:
        return None
    if isinstance(seen, int) and not isinstance(seen, bool):
        left = [i for i in unseen if i > seen]
        if left:
            state.lane_bg_unseen[lane] = left
        else:
            state.lane_bg_unseen.pop(lane, None)
        unseen = left
        if not unseen:
            return None
    want = set(unseen)
    turns = [t for t in store.read_turns_shared(state.session) if t.get("id") in want]   # the incremental cache
    state.lane_bg_unseen.pop(lane, None)
    return {"spoke": False,
            "error": "refusing to speak: a background watch took turns of his you were not shown to read (its result "
                     "is a file, and nothing said you read it). Nothing was synthesized; they are here, which counts "
                     "as reading them.",
            "code": config.UNREAD_REFUSAL_CODE, "unread": turns, "unread_count": len(turns), "marked_read": True,
            "from_background_watch": True,
            "remedy": "fold them in, then say again; next time answer with the watch result's `next_say`, which "
                      "carries --seen"}


def _will_respond(agent_state: str) -> bool:
    """Does this read signal carry an INTENT TO RESPOND? The acknowledgement cue follows this.

    **THE READ SIGNAL ALREADY CARRIED THE INTENT; nothing was listening to it.** `/consumed` has
    always taken a `state` — what the agent is doing now that it has the turn — and the two
    answers mean opposite things about whether an answer is coming:

        thinking (the default)   it has the turn and is working on a reply   -> acknowledge
        idle                     it has read the turn and is going straight
                                 back to listening without answering        -> say nothing

    `idle` is the case JJ reported. An agent that reads something and deliberately leaves it
    unanswered must not make a sound that says *I heard you and I am on it*, because then the
    absence of the sound means nothing and the presence of it means nothing either.

    Written as a function rather than an inline `!= "idle"` so there is one definition of "is an
    answer coming", and so a new agent state added later has to come here and decide which side of
    the line it is on rather than silently landing on the acknowledging side.
    """
    return agent_state != "idle"


async def handle_consumed(request: web.Request) -> web.Response:
    """The agent reports how far it has read — mirrors `mc consumed`.

    This is what turns the page from a transcript into a status display: the user can see the
    gap between what they have said and what the agent has actually processed, instead of
    guessing whether they are talking into a void.

    **It is also where the acknowledgement cue now lives** (spec 007, FR3), because this is the
    first moment at which the tunnel knows anything about the agent's intent. Reading is not
    acknowledgement; being answered is.
    """
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "body must be JSON"}, status=400)
    try:
        cursor = int((body or {}).get("cursor", -1))
    except (TypeError, ValueError):
        return web.json_response({"error": "cursor must be an int"}, status=400)
    # WHETHER THIS READ ACTUALLY MOVED THE BOUNDARY, sampled before it is overwritten. A repeated
    # `consumed` at the same cursor acknowledges nothing new, and a cue for it would be a sound
    # with no turn behind it — the same defect as firing on capture, one layer along.
    advanced = cursor > state.consumed_cursor
    state.consumed_cursor = cursor
    # PER-LANE, and the watch has been sending its lane here all along — the server simply threw
    # it away (spec 015 FR1). Monotonic, because a `watch` resuming from an older `--since` is
    # re-reading rather than un-reading, and a receipt flickering back to grey is worse than one
    # that was never drawn.
    _lane = (body or {}).get("lane")
    # NO LANE, NO LANE CREDIT: `command-bridge consumed` sends none, whichever lane runs it, so crediting the default
    # lane let another agent's read free magnus's hold (the fifth verifier, 2026-11-17; reverted from 93fb224).
    if isinstance(_lane, str) and _lane:
        state.lane_consumed[_lane] = max(state.lane_consumed.get(_lane, -1), cursor)
        _note_seen(state, _lane, (body or {}).get("turn_ids"), bool((body or {}).get("background")))
        if (body or {}).get("turn_ids"):
            state.wait_handed.add(_lane)
    # Persisted beside the log so a server restart resumes from the real read position instead
    # of reporting every turn ever logged as pending. Best-effort: see write_consumed_cursor.
    store.write_consumed_cursor(state.session, cursor, lanes=state.lane_consumed)
    # The agent has the turn in hand. Everything from here to `say_requested` is IT thinking —
    # the stage that dominated every measurement and was invisible until it had a name.
    # THE LANE THAT TOOK THE TURN (spec 018 FR5). `consumed` is the stamp that opens the agent's
    # thinking time, and with three lanes an unlabelled one cannot say whose thinking it is.
    timing.stamp(state.session, "consumed", cursor=cursor,
                 lane=(body or {}).get("lane") or state.lanes.default)
    # The agent now HOLDS turns it has not answered, which is what makes its next wait a
    # pre-reply check rather than a listen. See TunnelState.agent_holds_turns.
    agent_state = str((body or {}).get("state") or "thinking")
    consumed_lane = (body or {}).get("lane") or None
    # RECORDED AGAINST THE LANE THAT TOOK THEM (spec 018 FR1), with the session-wide flag kept in
    # step so every existing reader of `agent_holds_turns` sees what it always saw.
    state.lane_holds_turns[consumed_lane or state.lanes.default] = True
    state.agent_holds_turns = True
    await _broadcast_json(
        state,
        {"type": "consumed", "cursor": cursor, "pending": state.pending_turns(),
         # The blue-tick half rides the same message as the boundary it qualifies (013 FR7,
         # NFR2): one event moves both, so sending them separately would let the page paint a
         # turn delivered and read at two different instants for one cause.
         "read_through": dict(state.lane_read_through),
         # PER-LANE READ CURSORS ride the same message as the boundary they qualify (015 FR1):
         # one event moves both, so sending them apart would let the page paint a turn read at a
         # different instant from the cursor that made it so.
         "lane_consumed": dict(state.lane_consumed)},
    )
    # An agent reporting its OWN state names its own lane; `consumed_lane` is absent only on the
    # legacy call shape that predates lanes, where there was exactly one reader and it was live.
    await _set_agent_state(state, agent_state, consumed_lane or state.lanes.current)
    # A read can be what clears the last unread turn on the live lane, which frees its hold.
    await _release_live_hold(state, "read")
    # THE ACKNOWLEDGEMENT, and it is the intent that earns it — not the arrival of the words, and
    # not the act of reading them. See `_will_respond`. An agent that reads a turn and signals it
    # is going back to listening (`state: "idle"`) makes no sound at all, which is the whole point:
    # the cue's absence is now information.
    if advanced and _will_respond(agent_state):
        await _push_cue(state, "heard", now=True)
    # UNAFFECTED, and deliberately so. `thinking` answers a different question — not "did you get
    # that" but "are you still working" — and spec 007 changes the acknowledgement cue only.
    if agent_state == "thinking":
        await _push_cue(state, "thinking", now=True)
    return web.json_response({"consumed": cursor, "state": agent_state})


CONTROL_KINDS = frozenset({
    "camera_still", "capturing", "channel", "client_error", "client_info", "colony_switch", "half_ended",
    "hello", "lane_activity_deltas", "lane_activity_full", "muted", "native_state", "page_cpu", "ping", "played",
    "resync", "route_pick", "shell_reload", "speaking", "typed", "verbose",
})
"""The control message types `_on_control` dispatches (tests/test_socket_survives_a_bad_message.py keeps this in step
with its source). Only these names are ever written to a log as a message's kind."""


def _control_kind(data: Any) -> str | None:
    """A control message's `type`, for a log line, when it is one of the server's own (CONTROL_KINDS), else None. A
    pattern would let any short word through, and a 32-hex token is one: the type is the sender's text."""
    try:
        kind = json.loads(data).get("type") if isinstance(data, (str, bytes)) else None
    except (ValueError, AttributeError):
        return None
    return kind if isinstance(kind, str) and kind in CONTROL_KINDS else None


async def _read_frames(state: TunnelState, ws: Any, loop: asyncio.AbstractEventLoop) -> TunnelState:
    """Read one socket's messages until it closes; returns the session active at the end.

    🔴 **YIELD AFTER EVERY AUDIO FRAME** (two pages in one room, mizar's rig). `async for msg in ws` does not
    suspend while frames are already queued, and `_on_audio` rarely awaits anything that does. So when the server fell
    behind (models loading, a busy machine: 57 s in her run), each socket's backlog was drained as ONE batch: page A's
    whole line closed before page B's copy of it was read, the floor was free again, and the copy became a second turn.
    Lines alternating between pages were lost the same way. Yielding hands the loop to the other page's reader after
    each frame, so two backlogged sockets are read in turns, close to the order the frames were spoken
    (tests/test_two_pages_one_room.py drives this with two backlogged fake sockets)."""
    async for msg in ws:
        state = _active(state)
        if msg.type == WSMsgType.BINARY:
            await _on_audio(state, msg.data, loop, ws)
            await asyncio.sleep(0)
        elif msg.type == WSMsgType.TEXT:
            # ONE BAD CONTROL MESSAGE NEVER ENDS A SOCKET: an error in a handler stays with its message.
            # The error is stamped, by its type and the message's kind
            # only, never its text (a page's words, or a token), and the next message is read as usual. A
            # cancellation is not an Exception and still ends the loop, as a stopping server needs.
            try:
                await _on_control(state, msg.data, ws)
            except Exception as exc:  # noqa: BLE001 — the socket outlives any one message
                timing.stamp(state.session, "control_failed", kind=_control_kind(msg.data),
                             error=type(exc).__name__, **_client_source(state, ws))
        elif msg.type == WSMsgType.ERROR:
            state.fail("transport", str(ws.exception()))
            break
    return state


async def handle_ws(request: web.Request) -> web.StreamResponse:
    """The audio channel.

    **Auth happens here, before `prepare()`.** This is the whole point of not relying on HTTP
    middleware: a middleware that short-circuits on non-HTTP scopes would leave this endpoint —
    the one that turns on a microphone — wide open.
    """
    # ONE SOCKET PER PAGE, SHARED BY EVERY SESSION (spec 059): it always speaks for the ACTIVE
    # session, re-resolved on every message, so a switch needs no reconnect. A `session` query
    # parameter on the socket is ignored — the page shows what is active (TC1).
    state: TunnelState = _active(request.app["state"])
    ok, reason = _check(request, state)
    if not ok:
        _refusal_stamp(request, "ws_refused", reason=reason)
        return web.json_response({"error": reason}, status=403)
    # A PAGE'S SOCKET COMES FROM OUR OWN PAGE: a browser always sends its Origin here, and the phone app
    # sends none.
    if not _app_origin_ok(request):
        _refusal_stamp(request, "ws_refused", code="bad_origin")
        return web.json_response({"error": "the voice socket opens from this server's own pages or the phone app",
                                  "code": "bad_origin"}, status=403)

    ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=8 * 1024 * 1024)
    await ws.prepare(request)
    state.clients.add(ws)
    _live_wake(state)                    # a page that connects: every live frame older than its every_s, now
    _client_connected(state, ws, peer=request.remote)
    _note_path(state, ws, request)
    await ws.send_json(await _ready_frame(state))
    _start_activity_push(state, ws)
    # Deliver anything said while the phone was asleep — on its `hello`, not here (`_connect_flush`). A client
    # that never says hello gets it after a short bound instead.
    state.awaiting_hello[ws] = asyncio.create_task(_flush_if_no_hello(state, ws))

    loop = asyncio.get_running_loop()
    try:
        state = await _read_frames(state, ws, loop)
    finally:
        state = _active(state)
        pending = state.awaiting_hello.pop(ws, None)    # gone before its hello: nothing to flush to
        if pending is not None:
            pending.cancel()
        await _client_gone(state, ws, loop)
    return ws


async def _client_gone(state: TunnelState, ws: Any, loop: asyncio.AbstractEventLoop) -> None:
    """A socket ended. What was being said into it is closed and logged, so a disconnect never silently eats the last
    thing that was said; a sentence going into another client stays open and whole."""
    await _drop_client(state, ws)
    if not _anothers_sentence(state, ws):
        try:
            await _flush(state, loop)
        except Exception as exc:
            state.fail("transport", f"flush failed: {exc}")
    # Opened again it starts from nothing, so it stays open while anyone still records into it.
    if not state.capturing:
        for st in state.hub.sessions.values():
            st.close_capture()


def _anothers_sentence(state: TunnelState, ws: Any) -> bool:
    """With `ws` gone or its microphone off: is a microphone still on, and was `ws` not the one being spoken into?"""
    return state.capturing and state.floor_ws is not ws


async def _connect_flush(state: TunnelState, ws: Any, why: str) -> None:
    """Deliver what was said while nobody listened, once per socket: on its first `hello` (`why="hello"`), or after
    `HELLO_FLUSH_BOUND_S` if none came (`why="no_hello"`). Later hellos (a page re-announcing its rate) do nothing.

    🔴 **AFTER THE `hello_ack`, NOT ON CONNECT** (vela 2026-11-18 10:04, on mizar's G1). The app adopts the channel
    from the ack, and drops a clip it gets while its own channel still reads closed, with no receipt
    (VoiceService.kt `audio_header`). The flush used to run right after `ready`, before the app's hello, so a reconnect
    whose app read closed threw his held replies away. The receipt deadline still backs this up (`_return_overdue`)."""
    task = state.awaiting_hello.pop(ws, None)
    if task is None:
        return                                       # already flushed for this socket, or it is gone
    if why == "hello":
        task.cancel()                                # the fallback; never the task this runs in
    else:
        timing.stamp(state.session, "undelivered_flush_no_hello", bound_s=config.HELLO_FLUSH_BOUND_S,
                     client=_client_source(state, ws))
    try:
        delivered = await _flush_undelivered(state)
        if delivered:
            await _broadcast_json(state, {"type": "resumed", "delivered": delivered})
    except Exception as exc:
        state.fail("transport", f"flush undelivered failed: {exc}")
    # AN UNHEARD CLIP NEVER BLOCKS ITS LANE: settled now, and the live lane's goes out if it may. Never with the orb off:
    # turning it on sends it (`_flush_undelivered`).
    try:
        _resolve_unheard(state)
        lane = state.lanes.current
        if lane and state.channel_open and not _hold_kept(state, lane) and any(c.get("resend") for c in state.lane_held.get(lane, [])):
            await _flush_lane_held(state, lane, start=False)
    except Exception as exc:
        state.fail("transport", f"resending unheard clips failed: {exc}")


async def _replace_socket(state: TunnelState, old: Any, instance: str) -> None:
    """Close a socket its own page has replaced (a reconnect after the path died), so no clip goes to it again."""
    state.clients.discard(old)
    state.mics.gone(old)                 # the page says again on its new socket whether its microphone is on
    state.native_clients.pop(old, None)
    state.stream_clients.discard(old)
    timing.stamp(state.session, "client_replaced", instance=instance, client=_client_source(state, old))
    try:
        await old.close(code=4000, message=b"replaced")
    except Exception:  # noqa: BLE001 — a dead socket may not close cleanly; it is out of the list either way
        pass


def _resolve_unheard(state: TunnelState) -> None:
    """On a page's return, an unheard clip and the clips held only to stay behind it go again in order, whatever their
    age, marked `resend` so his mute does not hold them (a fresh clip plays while he is muted, and these were fresh
    replies)."""
    for held in list(state.lane_held.values()):
        first = next((i for i, c in enumerate(held) if c.get("unheard")), None)
        for c in held[first:] if first is not None else []:
            if not (c.get("header") or {}).get("intent"):
                c["chain"] = c["resend"] = True


async def _flush_if_no_hello(state: TunnelState, ws: Any) -> None:
    await asyncio.sleep(config.HELLO_FLUSH_BOUND_S)
    await _connect_flush(_active(state), ws, "no_hello")


def _client_connected(state: TunnelState, ws: Any, *, peer: str | None) -> None:
    """Remember who this socket is, and stamp the connect (2026-10-28, the orb-off-but-listening
    bug). The timing log recorded every channel change and no connect at all, so a reconnect that
    re-opened the channel was indistinguishable from his tap."""
    try:
        state.client_seen[ws] = {"peer": peer, "at": time.monotonic()}
    except TypeError:                        # a socket that cannot be weakly referenced
        pass
    timing.stamp(state.session, "client_connected", peer=peer)


def _note_path(state: TunnelState, ws: Any, request: web.Request) -> None:
    """The socket's network path as the SERVER saw it accept it (heard_via.network), and its paired device key. The
    listener and the direct-local test cannot be forged by the client; the Host only names which front it was."""
    try:
        on_lan = _on_lan(request)
        local = (not on_lan) and security.direct_local(_peer_ip(request), request.host, request.headers.keys())
        host = request.headers.get("X-Forwarded-Host") or request.host
        state.client_net[ws] = heard_via_mod.network(on_lan, local, host)
        key = (request.headers.get(pairing.DEVICE_HEADER)
               or (getattr(request, "cookies", None) or {}).get(pairing.DEVICE_COOKIE))
        if key:
            state.client_key[ws] = str(key)
    except Exception as exc:   # noqa: BLE001 — telemetry never refuses a socket
        state.fail("transport", f"noting the socket's path failed: {exc}")
    _via_changed(state)


# Why the shell hard-reloaded itself (web/shell.html `hardReload(why)`): a pushed update with nothing live,
# a held update applied at a quiet moment or when the orb went off, or a stale shell found when the tab came
# back. The `shell_reload` stamp carries one of these, or "unknown".
SHELL_RELOAD_WHY = frozenset({"pushed", "quiet", "orb_off", "stale_on_return"})
# How a measured switch into the colony tab ended (index.html colonySwitchStep); anything else stamps "unknown".
COLONY_SWITCH_OUTCOMES = frozenset({"ready", "left", "timeout", "stale"})   # stale: drawn, no new world by the cap
# Why the UI page was new on a cold colony switch (index.html UI_LOAD_WHY; shell.html noteUiLoad): a pushed UI reload, the
# shell reloading a stale UI on return, the shell's own reload (with its why), a discarded tab, or how the tab was opened.
COLONY_REBUILT_WHY = frozenset({"ui_pushed", "ui_stale_on_return", "shell_pushed", "shell_quiet", "shell_orb_off",
                                "shell_stale_on_return", "shell_unknown", "opened", "refreshed", "back_forward",
                                "discarded", "unknown"})
# TNI's boot marks a colony switch carries (index.html colonyMarks; tokens-not-included src/web/marks.ts STAGES), ms
# after the tab showed, plus `doc`, when TNI's document began. Each is stamped as tni_<stage>_ms; any other key is dropped.
COLONY_TNI_MARKS = ("doc", "run", "bar", "world", "mounted", "sheet", "agent", "floors", "still", "gate", "rest")
# Each cast still's steps on a switch (index.html colonyStills): what TNI's stills gate waits on, so a slow floors wait
# names a fetch, a decode, a clean or a queue. Only a plain `char-*.webp` name and four checked numbers are kept.
COLONY_STILLS_MAX = 24
_COLONY_STILL_FILE = re.compile(r"^char-[A-Za-z0-9_.-]{1,60}\.webp$")


def _colony_stills(raw: Any, ms: Callable[[Any], int | None]) -> list[dict[str, Any]] | None:
    """The stills a page sent, checked: None unless a list; each kept only with a plain still name. PURE."""
    if not isinstance(raw, list):
        return None
    out = []
    for s in raw:
        if isinstance(s, dict) and isinstance(s.get("file"), str) and _COLONY_STILL_FILE.match(s["file"]):
            out.append({"file": s["file"], **{k: ms(s.get(k)) for k in ("fetch_ms", "decode_ms", "clean_ms", "done_ms")}})
        if len(out) >= COLONY_STILLS_MAX:
            break
    return out


def _socket_tag(state: TunnelState, ws: Any) -> dict[str, Any]:
    """`socket` (a short id, the same for a socket's whole life) and its `mic` (the device label the page reported), for a
    stamp that must say WHICH page: two pages on one machine share `client` and `peer`. None for no socket."""
    if ws is None:
        return {"socket": None, "mic": None}
    try:
        tag = state.socket_tags.get(ws)
        if tag is None:
            state.socket_seq += 1
            tag = state.socket_tags[ws] = f"s{state.socket_seq}"
    except TypeError:                                     # a socket that can't be a weak key
        tag = None
    return {"socket": tag, "mic": _device_of(state, ws)}


def _client_source(state: TunnelState, ws: Any) -> dict[str, Any]:
    """`client` (native app service | page), `peer`, `since_connect_s` for a stamp."""
    try:
        seen = state.client_seen.get(ws) or {}
        native = ws in state.native_clients
    except TypeError:
        seen, native = {}, False
    at = seen.get("at")
    try:
        inst = state.client_instance.get(ws)
    except (TypeError, AttributeError):
        inst = None
    return {"client": "native" if native else "page", "peer": seen.get("peer"),
            "since_connect_s": round(time.monotonic() - at, 2) if at is not None else None,
            **({"instance": inst} if inst else {})}


async def _ready_frame(state: TunnelState) -> dict:
    """The whole picture a page needs to render, sent on connect and again on `resync`."""
    # `muted` rides (2026-10-29, the phantom mute): since spec 064 the mute is the SESSION's, set by
    # his tap, his voice or the CLI and persisted across a restart. A page that was away when it changed
    # used to re-assert its own stale saved mute on connect; now every page adopts this and asserts nothing.
    # The wake name travels too, so the page's prompt cannot drift from what the gate accepts.
    # Hardcoding "hey claude" in the copy is how a renamed assistant keeps telling people to say
    # the old name.
    # Objective per-lane activity: the LAST one computed rides the ready (a phone reconnecting every lock gets its view
    # at once), and the caller then pushes a fresh one (`_start_activity_push`). 🔴 NEVER AWAITED HERE: on a cold server
    # the derivation took 24.3 s, and the page had no lanes until the ready came (vela).
    activity = state.last_lane_activity
    return (
        {"type": "ready", "session": state.session, "muted": state.muted,
         "wake": config.wake_name(), "wake_phrases": list(state.wake.phrases),
         # The echo guard's page half: silence the mic while a cue plays (shell.html CUE GATE).
         "echo_guard": config.echo_guard_enabled(),
         # THE WHOLE LANE PICTURE ON CONNECT. A page that learned about lanes only from the next
         # change event would show an empty room until somebody moved — and a phone reconnects
         # every time it locks, so that is the common case rather than the edge one.
         "lane": state.lanes.current, "lanes": list(state.lanes.names),
         # Each roster agent's own colour, so blue is magnus whoever else is up (2026-10-01).
         "lane_colors": _lane_colors(state),
         "lane_roles": config.lane_roles(),
         "broadcast": lanes_mod.BROADCAST,
         "lane_states": dict(state.lane_states),
         # A page that reconnects must be able to tell "listening" from "working" immediately
         # (015 FR2), not only after the next state change — a phone reconnects every time it
         # locks, so that is the common case rather than the edge one.
         "watching_lanes": sorted(state.watching_lanes),
         "lane_consumed": dict(state.lane_consumed),
         "default_lane": state.lanes.default,
         **({"lane_activity": {k: v for k, v in activity.items() if k != "type"}} if activity else {}),
         "waiting": {n: len(c) for n, c in state.lane_held.items() if c},
         "waiting_split": state.lane_waiting_split(),
         "liaisons": {k: list(v) for k, v in state.liaisons.items()},
         "teams": {k: list(v) for k, v in state.teams.items()},   # team lead → its workers (2026-10-27)
         # Spec 044: the app's outputs for the page's caret, so a page that (re)loads paints it now.
         "native_routes": _native_routes(state)}
    )


async def _drop_client(state: TunnelState, ws) -> None:
    """Forget a page, and everything that was only true because it existed.

    A named function rather than a block inside a `finally`, because what happens when the last
    page dies is now load-bearing enough to need a test — and a test that re-implemented this
    block would prove nothing about the server.
    """
    # HOW IT ENDED, with its code (a tailscale drop showed only "No PONG received" in status and no close at all in
    # the log): 4000 is a reconnect of the same page replacing it, 1006 a path that died, 1000/1001 a page that left.
    try:
        seen = (getattr(state, "client_seen", {}) or {}).get(ws) or {}
        timing.stamp(state.session, "client_closed", code=getattr(ws, "close_code", None),
                     lifetime_s=round(time.monotonic() - float(seen.get("at") or time.monotonic()), 1),
                     **{"instance": None, **_client_source(state, ws)})
    except Exception:  # noqa: BLE001 — a stamp never decides whether a page is forgotten
        pass
    state.clients.discard(ws)
    state.mics.gone(ws)
    if not state.mics.unclaimed(time.monotonic()):
        state.clear_error("mic_unclaimed")
    state.native_clients.pop(ws, None)
    state.camera_clients.pop(ws, None)
    # ITS FLOOR STATE GOES WITH IT (mizar on ee06bca, vela 18:05): its ring kept up to FLOOR_RING_S of its audio and
    # the idle slot kept the socket itself, and his phone reconnects all day.
    state.floor_rings.pop(ws, None)
    if state.floor_idle_ws is ws:
        state.floor_idle_ws = None
    _via_changed(state)          # an app's canvas was this page, maybe
    if not state.clients:
        # The last page went away, so nothing is capturing regardless of what it last said.
        state.capturing = False
    elif _anothers_sentence(state, ws):
        return
    # WITH NO MICROPHONE LEFT ON, OR WITH THE ONE HE WAS SPEAKING INTO GONE, NOBODY IS SPEAKING, whoever else is here. `user_speaking` is set only by a client message, and a socket that
    # dies mid-word never sends the matching `speaking: false` — so the flag stayed true for the
    # life of the server. Harmless while it only drove a hold loop that a reconnect would clear;
    # fatal once a wait gates on it, because the wait would hold forever on a page that no longer
    # exists.
    state.user_speaking = False
    state.barge_open = False          # nor is he mid-barge: nothing more of that utterance can arrive
    if state.clients:
        return
    # 🔴 NOR IS ANYTHING PLAYING, and both halves of that matter (spec 026 F5).
    #
    # * **The clips die with the page.** They were sent, never confirmed, and no receipt is coming
    #   from a socket that no longer exists — so without this they are simply gone, which is the
    #   one thing `lane_held` exists to prevent. `keep_playing` stays true: whatever was actually
    #   on the speaker he heard some of, and spec 025 is why that one does not come back.
    # * **`speaking_lane` would otherwise be a permanent open barge gate.** It now decides whether
    #   audio can be talked over, so a stale value means the first thing he says after reconnecting
    #   registers as an interruption of nobody — and a barge puts on the hold, until his turn ends, the replies that
    #   were waiting in `undelivered` while the phone was away.
    # Every session's in-flight clips (spec 059): one sent before a switch is still on the page.
    await _return_inflight_on_disconnect(state)
    state.speaking_lane = None
    state.clip_owner.clear()


def _clip_session(state: TunnelState, clip_id: str) -> TunnelState:
    """The session whose in-flight store holds `clip_id` (spec 059), else `state` itself."""
    hub = getattr(state, "hub", None)
    if hub is None or not clip_id:
        return state
    for st in hub.sessions.values():
        for clips in st.lane_inflight.values():
            if any((c.get("header") or {}).get("id") == clip_id for c in clips):
                return st
    return state


TYPED_REFUSALS = {
    "read_only_page": "a read-only page cannot type for him",
    "bad_text": "a typed message carries its line as a string in `text`",
    "empty": "there is nothing in the line",
    "too_long": "the line is longer than a typed turn may be; send it in parts",
    "muted": "he is muted, and a typed line is not taken while muted",
    "orb_off": "the orb is off, and a typed line is not taken while it is",
    "ambiguous_lane": "the name after the greeting is no lane exactly; nothing was sent to anyone",
    "unknown_lane": "no agent of that name is here; nothing was sent to anyone",
}
"""Why a typed line was not taken: the stable `code` a page branches on, and the sentence it may show him."""


async def _on_typed(state: TunnelState, msg: dict, ws: Any) -> None:
    """A line he TYPED on his page, taken as his turn (`{"type": "typed", "text": ..., "ref"?: ..., "lane"?: ...}`).

    It arrives on the page's own socket, so the websocket handshake has already authenticated it and there is no
    second door. From the log on it is a turn like a spoken one: addressed, on a lane, unread until that lane's watch
    returns it, owed an answer when it asks a lead a question. It is marked `typed` (`reason`, `source`,
    `heard_via.input`) so an agent can tell it from speech. It passes no recognizer, wake gate or echo guard, and the
    voiceprint never learns from it: none of those has anything to judge in text.

    It goes to the agent he is on, unless it names one in `lane`: a reply typed into the phone's notification answers
    the agent that spoke, whichever he is on, and moves him nowhere.

    The sender alone is answered, with `typed_ack` (the turn's id and lane) or `typed_refused` (`code`, `error`), each
    echoing the message's `ref` so a page can match the answer to the line it sent. Every page gets the `turn`.
    """
    text = msg.get("text")
    ref = msg.get("ref") if isinstance(msg.get("ref"), str) and len(msg["ref"]) <= 40 else None
    try:
        src = _client_source(state, ws)
    except Exception:  # noqa: BLE001 — a stamp's detail never decides whether his line is taken
        src = {}

    async def refuse(code: str, **extra: Any) -> None:
        # His words stay out of the timing log: a refused line is in no turn log either, so only its length is kept.
        timing.stamp(state.session, "typed_refused", code=code,
                     chars=len(text) if isinstance(text, str) else None, **src)
        await ws.send_json({"type": "typed_refused", "code": code, "error": TYPED_REFUSALS[code],
                            **extra, **({"ref": ref} if ref is not None else {})})

    try:
        role = (state.client_report.get(ws) or {}).get("role")
    except TypeError:          # a test's stand-in socket
        role = None
    if role == "spectate":
        return await refuse("read_only_page")
    if not isinstance(text, str):
        return await refuse("bad_text")
    text = text.strip()
    if not text:
        return await refuse("empty")
    if len(text) > config.TYPED_TURN_MAX_CHARS:
        return await refuse("too_long", max_chars=config.TYPED_TURN_MAX_CHARS)
    if not config.TYPED_WHILE_MUTED_OR_OFF:
        if state.muted:
            return await refuse("muted")
        if not state.channel_open:
            return await refuse("orb_off")

    # Who it is for, when the line itself says: never a guess at a name that isn't here, since his words would reach
    # someone else.
    named = msg.get("lane")
    if named is not None and (not isinstance(named, str) or named not in state.lanes.names):
        return await refuse("unknown_lane")

    # THE SAME LINE SENT AGAIN while his page waited for the answer: the first turn's ack, never a second turn.
    sent_at = msg.get("sent_at") if isinstance(msg.get("sent_at"), (int, float)) and not isinstance(
        msg.get("sent_at"), bool) else None
    # Two ways a line comes again: the SAME SEND (its ref) from the same page, on whatever socket and however late,
    # since the page keeps a line's ref when he sends it again unconfirmed, as after a dropped path; or the same text
    # pressed twice on one socket inside TYPED_DUPLICATE_S. Never the same text with a new ref later: "Yes" to one
    # ruling and "Yes" to the next are two turns.
    inst = state.client_instance.get(ws)
    first = (state.typed_refs.get(inst) or {}).get(ref) if inst and ref is not None else None
    why = "ref" if first else None
    if first is None:
        last = state.typed_last.get(ws)
        if (last and last["text"] == text and (named is None or last["lane"] == named)
                and time.time() - last["at"] <= config.TYPED_DUPLICATE_S):
            first, why = last, "double"
    if first is not None:
        timing.stamp(state.session, "typed_duplicate", turn=first["id"], lane=first["lane"], ref=ref, why=why,
                     first_ref=first["ref"], after_s=round(time.time() - first["at"], 3),
                     **({"sent_at": sent_at} if sent_at is not None else {}), **src)
        await ws.send_json({"type": "typed_ack", "id": first["id"], "lane": first["lane"], "duplicate": True,
                            **({"ref": ref} if ref is not None else {})})
        return

    lane, near, summons_only = named or state.lanes.current, (), False
    if named is None and config.TYPED_MOVES_LANE:
        routing = lanes_mod.resolve(text, state.lanes.names, state.lanes.current)
        if routing.action == "refuse":
            return await refuse("ambiguous_lane", candidates=list(routing.candidates))
        if state.lanes.apply(routing):
            await _set_lane(state, state.lanes.current, why="typed")
        lane, near = routing.lane, routing.near
        # a bare name moves him and asks nobody, as the spoken one does
        summons_only = lanes_mod.is_bare_summons(text, state.lanes.names)

    if (held := _take_held(state)) is not None:             # what he said before he typed this comes before it
        await _log_held(asyncio.get_running_loop(), held)
    now = time.time()
    turn = store.append_turn(
        session=state.session, text=text, t_start=now, t_end=now,
        addressed=not summons_only, reason="summons" if summons_only else "typed",
        lane=lane, stamp_lane=True, source="typed", near=near,
        # where he typed it, on a COPY: the socket's own cached answer still describes his next spoken turn
        heard_via={**(_via_of(state, ws) or {}), "input": "typed"},
    )
    state.turns_logged += 1
    if turn.get("addressed") and turn.get("lane") and turn.get("id") is not None:
        state.lane_awaiting_read[str(turn["lane"])] = int(turn["id"])
        if str(turn["lane"]) in state.liaisons and owed_mod.is_question(turn.get("text")):
            await asyncio.get_running_loop().run_in_executor(None, _owed_question, state, turn)
    logged = {"text": text, "at": now, "id": turn.get("id"), "lane": turn.get("lane"), "ref": ref}
    state.typed_last[ws] = logged
    if inst and ref is not None:
        refs = state.typed_refs.setdefault(inst, {})
        refs[ref] = logged
        while len(refs) > config.TYPED_REFS_KEPT:            # a page's newest sends only; nothing grows
            refs.pop(next(iter(refs)))
    timing.stamp(state.session, "turn_logged", turn=turn.get("id"), text=text[:80],
                 addressed=bool(turn.get("addressed")), typed=True, ref=ref,
                 **({"sent_at": sent_at} if sent_at is not None else {}), **src)
    await ws.send_json({"type": "typed_ack", "id": turn.get("id"), "lane": turn.get("lane"),
                        **({"ref": ref} if ref is not None else {})})
    await _broadcast_json(state, {"type": "turn", **turn})
    await _broadcast_json(state, {"type": "consumed", "cursor": state.consumed_cursor,
                                  "pending": state.pending_turns(int(turn.get("id", -1)))})


def _mic_held_by(state: TunnelState) -> list[str]:
    """Which kind of client has a microphone on (heard_via's names: android_app, laptop_browser, ...), one per client."""
    out = []
    for ws in state.mics.holders(time.monotonic()):
        try:
            via = _via_of(state, ws) if ws is not None else None
        except Exception:  # noqa: BLE001 — a kind nobody can tell never hides that a microphone is on
            via = None
        out.append(str((via or {}).get("client") or "unknown"))
    return sorted(out)


def _mic_says(state: TunnelState, ws: Any, on: bool) -> bool:
    """One client's own word on its microphone. Returns whether it was on by its word before."""
    was = state.mics.says(ws, on, time.monotonic())
    if not state.mics.unclaimed(time.monotonic()):
        state.clear_error("mic_unclaimed")
    if on:
        _stop_tracing()
    return was


def _stop_tracing() -> None:
    """A microphone came on: a memory mark or diff begun with every one off stops at its next step and tracing ends, off
    this loop, so its pause never lands in his speech (memtrace.abort)."""
    import tracemalloc
    if tracemalloc.is_tracing():
        from . import memtrace
        asyncio.get_running_loop().run_in_executor(None, memtrace.abort)


async def _let_go_flush(state: TunnelState, ws: Any) -> None:
    """A client let go of its microphone: close what it was saying. Another client's sentence is left open."""
    if _anothers_sentence(state, ws):
        return
    if not state.capturing:
        state.last_audio_at = 0.0
    state.user_speaking = False
    state.barge_open = False
    try:
        await _flush(state, asyncio.get_running_loop())
    except Exception as exc:
        state.fail("transport", f"flush on capture stop failed: {exc}")


def _mic_unclaimed(state: TunnelState, ws: Any) -> None:
    """🔴 AUDIO FROM A CLIENT THAT DOESN'T SAY ITS MICROPHONE IS ON: an error in `status`, a stamp and a log line, once a
    stretch, also when the orb is off or he is muted and the audio itself is dropped."""
    import sys
    src = {**_client_source(state, ws), **_socket_tag(state, ws)}
    kind = str((_via_of(state, ws) or {}).get("client") or "a client")
    state.fail("mic_unclaimed", f"audio arrived from {kind} ({src.get('socket')}), which did not say its microphone was "
                                f"on; the orb was {'on' if state.channel_open else 'off'}")
    timing.stamp(state.session, "mic_unclaimed", kind=kind, channel_open=state.channel_open, muted=state.muted, **src)
    print(f"command-bridge: {state.errors['mic_unclaimed']}", file=sys.stderr, flush=True)
    _stop_tracing()


async def _on_control(state: TunnelState, raw: str, ws: web.WebSocketResponse) -> None:
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return
    kind = msg.get("type")
    if kind == "ping":
        # THE PAGE'S OWN LIVENESS CHECK: a browser cannot see websocket pings, so a half-open path left it showing
        # "connected" with nothing arriving. Answered at once; no log line, no wake, nothing else.
        await ws.send_json({"type": "pong", "t": msg.get("t")})
        return
    if kind == "typed":
        await _on_typed(state, msg, ws)
        return
    if kind == "hello":
        sr = int(msg.get("sample_rate") or config.TARGET_SR)
        first_hello = ws not in state.client_srs
        state.client_sr = sr
        state.client_srs[ws] = sr
        # WHICH SOCKET SAID HELLO, AND WHY IT IS BACK (vela 2026-11-18 21:32: his app's page went silent after a
        # minimize and the log could not tell a page that never came back from one that never tried). Once per
        # socket; `reconnect_why` is the page's own (closed / resume), absent on a first load.
        if first_hello:
            why = msg.get("reconnect_why")
            timing.stamp(state.session, "ws_hello", client="native" if isinstance(msg.get("native"), dict) else "page",
                         in_app=msg.get("in_app") is True,
                         reconnect_why=why if why in ("closed", "resume", "silent") else None,
                         peer=(state.client_seen.get(ws) or {}).get("peer") if ws in state.client_seen else None)
        # THE SAME PAGE BACK ON A NEW SOCKET REPLACES ITS OLD ONE, and nothing else does. A dropped tailscale path
        # leaves the old socket open here for up to the heartbeat's 45 s, since a send into a half-open path does not
        # fail, and a clip sent to it is lost. `instance` is the page's (or app's) own id, made once per page load or
        # service start: a second tab or the app's native socket has its own, so it is never kicked.
        inst = msg.get("instance") if isinstance(msg.get("instance"), str) and 0 < len(msg["instance"]) <= 64 else None
        if inst is not None:
            for other in [o for o in list(state.clients) if o is not ws and state.client_instance.get(o) == inst]:
                await _replace_socket(state, other, inst)
            state.client_instance[ws] = inst
        if msg.get("sound") is False:                    # said again when he starts the page (`start` in shell.html)
            state.silent_clients.add(ws)
        else:
            state.silent_clients.discard(ws)
        if first_hello:
            await _still_playing(state, ws, msg.get("playing"))      # before the flush below: nothing goes ahead of it
        # What the page's mic ACTUALLY got — which echo canceller, NS, AGC (2026-09-30). Reported
        # by the browser, published on `status` as `client_mic`, so an A/B of `?ec=system` can be
        # read rather than guessed.
        if isinstance(msg.get("mic"), dict):
            state.client_mic = msg["mic"]
            state.client_profiles[ws] = config.voice_profile_for(msg["mic"].get("device"))
            if msg["mic"].get("device"):
                state.client_devices[ws] = str(msg["mic"]["device"])[:80]
        # Where he speaks from (heard_via): a page's self-report rides its hello, and again as `client_info`.
        _note_report(state, ws, **_client_info_fields(msg))
        # A page that can play a streamed clip says so. An older shell still open in a tab would
        # play only the FIRST piece of one and drop the rest, so `_speak_now` streams only when
        # every connected page has declared it (a shell reload lands at the next orb-off).
        if msg.get("streams"):
            state.stream_clients.add(ws)
        else:
            state.stream_clients.discard(ws)
        # VISION SLICE 2: a page that can take a photo says so; a camera still is asked of one of them
        if msg.get("camera") is True:
            # asked first only when the socket carries his PAIRED device key, never because the page says in_app
            state.camera_clients[ws] = _paired_socket(state, ws)
        else:
            state.camera_clients.pop(ws, None)
        # SPEC 044: the primitive handshake. An app that lists `native` is driven from here on, and
        # told so in the ack; anything else (a browser, an app before 0.8.0) never sees a directive.
        client = native_mod.from_hello(msg)
        # `channel`: the conversation's state NOW, so a reconnecting app ADOPTS it rather than
        # re-asserting its own flag, which goes stale when a close was broadcast while its socket was
        # down (the orb-off-but-listening bug, 2026-10-21; fix chosen by magnus 2026-10-28).
        ack: dict[str, Any] = {"type": "hello_ack", "server_sample_rate": config.TARGET_SR,
                               "channel": bool(state.channel_open),
                               # ...and his mute, for the same reason: the app's Mute button says what it would do
                               "muted": bool(state.muted)}
        if client is not None:
            prev = state.native_clients.get(ws)
            if prev is not None and prev.reported:
                # A repeat hello on the same socket is not a new player: what it reported still holds, and it
                # reports again only on a change, so a fresh record would wait out the bound for nothing.
                for f in ("reported", "foreground", "devices", "mic", "call", "device", "mic_error"):
                    setattr(client, f, getattr(prev, f))
            # ITS PLAYER IS NOT READY UNTIL IT REPORTS ITS ROUTE (native.player_ready): from here, nothing starts until
            # its report shows the call on the wanted output, or `_native_ready_bound` gives up.
            client.warm_since = time.monotonic()
            state.native_clients[ws] = client
            ack["native"] = {"protocol": client.protocol}
        else:
            state.native_clients.pop(ws, None)
        await ws.send_json(ack)
        if client is not None and "awake" in client.ops:
            await ws.send_json({"type": "native", "op": "awake", "on": bool(state.channel_open)})
        if client is not None:
            # Spec 049: every address it can reach us on, so a new tunnel URL needs no re-pair.
            for d in native_mod.paths_directive(client, state.paths):
                await ws.send_json(d)
            # Spec 047: the unread picture on connect, silent (nothing new happened).
            for d in native_mod.unread_directives(client, state.lane_held, _lane_colors(state),
                                                  initial=True):
                await ws.send_json(d)
        # A page that connects while a watch runs shows it too ('watching screen' in the shell).
        if state.vision_watches:
            await _vision_watch_tell(state, ws)
        # NOW the held replies: the ack with the channel is out, so the app plays rather than drops them.
        await _connect_flush(state, ws, "hello")
    elif kind == "camera_still":
        # VISION SLICE 2: the photo a camera_still request asked for, honoured only from the socket that was asked
        camera_mod.answer(ws, msg)
    elif kind == "native_state":
        # SPEC 044 FR2: what the app holds now. Correct it if it differs from the policy, and repaint
        # every page's output caret from it.
        client = state.native_clients.get(ws)
        if client is None:
            return
        was_ready = native_mod.player_ready(state.channel_open, client, state.native_pick)
        native_mod.apply_report(client, msg)
        # THE APP'S WORD ON ITS MICROPHONE: driven by the server's directive it lets go with this report and no
        # `capturing` message.
        if "mic" in msg and _mic_says(state, ws, client.mic) and not client.mic:
            await _let_go_flush(state, ws)
        ready = native_mod.player_ready(state.channel_open, client, state.native_pick)
        # STAMPED, every one (the app sends one only on a change): a clip he never heard could not be dated against the
        # app's route, because no report reached the timing log.
        timing.stamp(state.session, "native_report", call=client.call, device=client.device, mic=client.mic,
                     devices=list(client.devices), foreground=client.foreground, ready=ready,
                     **_client_source(state, ws))
        # heard_via: the route is the client's own (`device`); the app's network transport rides from 0.9.3.
        _note_report(state, ws, network=msg["network"][:20] if isinstance(msg.get("network"), str) else None)
        for d in native_mod.audio_if_needed(state.channel_open, client, state.native_pick):
            await ws.send_json(d)
        await _broadcast_routes(state)
        if ready and not was_ready and state.channel_open:
            timing.stamp(state.session, "native_player_ready",
                         waited_s=round(time.monotonic() - client.warm_since, 2), device=client.device)
            await _release_for_player(state, "player_ready")
    elif kind == "client_info":
        # heard_via: what a page says of itself after its hello — a new mic or output (devicechange, a track
        # swap), its visibility, its network type. Never refuses; a wrong type is dropped field by field.
        _note_report(state, ws, **_client_info_fields(msg))
        # WHAT THE PAGE CAN CHOOSE FROM, stamped: a missing mic picker was once reported with nothing here to
        # read the page's shape from. The page sends this only when it changes.
        devices = _page_devices(msg.get("devices"))
        if devices is not None:
            try:
                src = _client_source(state, ws)
            except Exception:
                src = {}
            timing.stamp(state.session, "page_devices", **devices, **src)
    elif kind == "route_pick":
        # SPEC 044 FR5: his pick on the page's caret. Stored, so a restart keeps it, and applied to
        # every driven app at once.
        v = msg.get("value")
        state.native_pick = int(v) if isinstance(v, (int, float)) and int(v) >= 0 else None
        try:
            native_mod.save_pick(config.session_dir(), state.native_pick)
        except OSError as exc:
            state.fail("transport", f"saving the route pick failed: {exc}")
        for nws, client in list(state.native_clients.items()):
            try:
                for d in native_mod.audio_if_needed(state.channel_open, client, state.native_pick):
                    await nws.send_json(d)
            except Exception:
                pass
        await _broadcast_routes(state)
    elif kind == "lane_activity_deltas":
        # This socket's page merges a delta (lane_delta): its next pushes carry only the lanes that changed. A page
        # that never says so keeps getting the whole board.
        state.lane_activity.opt_in(ws)
    elif kind == "lane_activity_full":
        # A delta came for a board this page doesn't hold: the whole last board, to this socket only.
        full = state.last_lane_activity
        if full is not None and not ws.closed:
            await ws.send_json(full)
            state.lane_activity.sent_full(ws, full)
    elif kind == "resync":
        # The UI frame (re)loaded inside a shell whose socket never dropped (spec 023 FR4), so it
        # asks for the ready frame again rather than a replay the shell would have to keep current.
        # To this socket only: no other page is starting over.
        await ws.send_json(await _ready_frame(state))
        _start_activity_push(state, ws)
    elif kind == "played" and str(msg.get("id") or "") == "cue-shutdown":
        # The shutdown notice finished on the page — release the waiting shutdown. It is not an
        # agent's clip, so none of the receipt bookkeeping below applies to it.
        if state.shutdown_notice_played is not None:
            state.shutdown_notice_played.set()
    elif kind == "played":
        # WHERE IT PLAYED is the socket whose receipt this is (mizar, 2026-11-15, on 3d95a4b: every clip goes to every
        # socket, but the app's WebView drops clip audio and one device plays, spec 032). Read before `state` moves to
        # the clip's session below: the socket's reports live on the state that took its hello.
        played_on = heard_via_mod.compact(_via_of(state, ws))
        state.last_played = str(msg.get("id") or "")
        # SPEC 059: the receipt belongs to the session that SENT the clip — he may have switched
        # since — so its lane bookkeeping lands there, not on the session now showing.
        state = _clip_session(state, state.last_played)
        if msg.get("cut") == "session_switch":
            # Stopped because he switched sessions (spec 059): the clip is back on its lane's hold
            # in the session he left, unheard, and must not be retired by this receipt.
            timing.stamp(state.session, "played", clip=state.last_played, cut="session_switch")
            return
        if state.last_played in state.cross_lane_returned:
            # Kept while only CUT receipts arrive (two devices both play it, so two stops), dropped by the
            # first full play, which then retires it below like any receipt.
            if not msg.get("cut"):
                state.cross_lane_returned.pop(state.last_played, None)
            else:
                # THE STOP OF A CROSS-LANE BARGE (spec 014 FR5 / 026 FR3; found by the 2026-11-13 spec
                # audit). He talked to another agent over this clip; the barge put it back on its lane's
                # hold, unheard. Retiring it here ("heard anywhere is heard") DELETED the reply meant to
                # come back, and a cut record told its agent he had cut it off. Neither: log it, and leave
                # the clip on its hold. A later full play retires it as any receipt does.
                timing.stamp(state.session, "played", clip=state.last_played, cut="cross_lane")
                return
        # Its text as said, read before the copies go: `clip_text` loses it to a restart or the cap, the header keeps it.
        said_text = state.clip_text.get(state.last_played or "") or _held_clip_text(state, state.last_played)
        # THE RECEIPT IS WHAT LETS THE SERVER FORGET IT (spec 022 FR2). Until this arrives the
        # clip is still the server's problem, because everything between here and his ear can
        # still drop it.
        # STOPPED FOR GOOD, so the rest of a streamed clip has nobody to go to (`_send_streamed`).
        if msg.get("cut") in ("barge_in", "channel_off"):
            for _cs in state.lane_inflight.values():
                for _c in _cs:
                    if (_c.get("header") or {}).get("id") == state.last_played:
                        _c["cut"] = True
        await _clip_heard(state, state.last_played, through=not msg.get("cut"))
        # HE HEARD IT, SO ITS HEADS-UP IS DONE (spec 036): the phone clears the notification. Only
        # an UNCUT receipt does this: showing the notification never counts as hearing the clip, and
        # neither does a clip he switched off or talked over halfway.
        try:
            if not msg.get("cut"):
                # (a replay's notice was posted for its first play: `replay_of`, see `_return_barge_cut`)
                heard_ids = [state.last_played, state.replay_of.pop(state.last_played, "")]
                # Every notice is resolved, then any one that changed counts: a generator in any() would stop at
                # the first and leave the replay's notice up.
                resolved = [notices.resolve(state.session, c) for c in heard_ids if c]
                if any(resolved):
                    _notices_changed(state)
        except OSError:
            pass
        # TELL THE OTHER DEVICES (spec 032). Every clip goes to every socket, so a backgrounded browser
        # tab holds a copy in its queue and would play it on resume. JJ: *"when I switched
        # back to the browser, the two turns from you played back in the browser again, as if I hadn't
        # heard them in the app."* The receiving pages drop that id from their queues.
        if state.last_played:
            for other in list(state.clients):
                if other is ws:
                    continue
                try:
                    await other.send_json({"type": "clip_played", "id": state.last_played})
                except Exception:
                    state.clients.discard(other)
        said_at = None
        for _r in state.recent_spoken:                   # the echo window runs from here (echo.py)
            if _r.get("id") == state.last_played:
                _r["played_at"], said_at = time.time(), _r.get("sent_at")
        # 🔴 THE LANE THIS CLIP ACTUALLY BELONGED TO (spec 024), looked up by its own id rather
        # than read from a slot the next clip may already have overwritten.
        owner = state.clip_owner.pop(state.last_played, None) \
            or state.speaking_lane or state.lanes.current
        # HOW IT ENDED (JJ: *"an agent should be aware of whether or not their turn
        # played or not or was interrupted by me speaking"*). The page sends `cut` when something
        # stopped the clip before its end — `barge_in` (he talked over it), `channel_off` (he turned
        # the orb off), `stopped` (capture was rebuilt) — with how far in he got. Without it a clip
        # he cut off after two seconds was reported as heard, and its agent built on an answer he
        # never got. Measured 2026-10-05: a barge-in on rigel at 17:38:46.990, `played` 13 ms later.
        cut = msg.get("cut") if isinstance(msg.get("cut"), str) else None
        cut_info = {}
        if cut:
            cut_info = {"cut": cut[:20]}
            for k in ("heard_s", "duration_s"):
                v = msg.get(k)
                if _finite(v):
                    cut_info[k] = round(float(v), 1)
            # PLAYED TO ITS END IS NOT HEARD: the phone app cuts a clip it knows came out nowhere he could hear (a muted
            # voice-call stream, volume 0, the earpiece he never picked), and says which, so its agent knows why.
            why = msg.get("inaudible")
            if cut == "inaudible" and isinstance(why, str) and why:
                cut_info["inaudible"] = why[:20]
        # WHAT THE PHONE SAW OF THE OUTPUT (the app's `out` block): a playhead at its last frame proves the mixer took the
        # audio, not that he heard it.
        out = _receipt_out(msg.get("out"))
        # `already`: the page had played this clip through before and refused it when it was sent again (rule 3, no
        # clip plays twice). Heard, so it is retired like any receipt above. Its agent was told on the first play only
        # if that play's receipt arrived: a page that played it through as its socket closed sent none, so the
        # `already` is the first word of it (rules 1 and 8). `told_played`.
        already = msg.get("already") is True
        # HIS REPLY TO THIS CLIP IS INSIDE THE CONVERSATION. Only a clip that reached his ear to the end, now, from a lane talking to HIM: a cut one was stopped, an
        # `already` one did not play now, and a guest lane's clip answers the guest (spec 042). See `_reopen_on_reply`.
        if not cut and not already and owner and str(owner) not in state.guest_lanes:
            state.reply_window_from = time.time()
        # Spec 069 FR4a: heard through, what this clip answered or showed is closed; cut, it is owed again.
        _owed_fate(state, state.last_played, heard=not cut)
        timing.stamp(state.session, "played", clip=state.last_played, lane=owner, played_on=played_on, **cut_info,
                     **({"already": True} if already else {}), **({"out": out} if out else {}))
        # An `already` receipt says it was heard, not when: the first play's own receipt had the time.
        if state.last_played and owner and not already:
            clip_news.ended(state.lane_clip_ends, str(owner), state.last_played, time.time(), said_at, cut=bool(cut))
        # TELL THE AGENT (JJ) — recorded for its next watch-open, see `lane_played`.
        if state.last_played and owner and not (already and state.last_played in state.told_played):
            state.told_played[state.last_played] = None
            for stale in list(state.told_played)[:-256]:
                state.told_played.pop(stale, None)
            state.clip_text.pop(state.last_played, None)
            heard = state.lane_played.setdefault(str(owner), [])
            heard.append({"clip": state.last_played,
                          "text": said_text or "",
                          "played_at": round(time.time(), 1), **cut_info,
                          **({"played_on": played_on} if played_on else {})})
            del heard[:-config.UNDELIVERED_MAX]
            # The idle anchor moves with every receipt, cut or not (spec 024 FR2/KD6).
            state.lane_last_played[str(owner)] = {"clip": state.last_played,
                                                  "played_at": round(time.time(), 2)}
        # Playback finished, so the agent is no longer speaking. The client is the only party
        # that knows when a clip actually ended — the server only knows when it finished
        # sending — so the receipt is what closes the state machine back to idle.
        #
        # RELEASES THE LANE THAT WAS SPEAKING, not the one that is live now (016 FR3). A clip runs
        # for seconds and he can switch during it; releasing `lanes.current` would leave the real
        # speaker on `speaking` forever and reset an agent that never spoke.
        # 🔴 ...AND ONLY ONCE THAT LANE HAS NOTHING LEFT ON THE AIR (mizar's M2/M6 on 0697812). A reply of
        # several clips, or a flush of several, has the rest of that lane's clips still on the page after this one ends.
        # Released on the first receipt, the lane read idle and `speaking_lane` (the barge gate) closed while clip 2
        # played, so he could not talk over anything after the first clip. `_clip_played` above has already taken this
        # clip out of `lane_inflight`, so whatever is left there is still to play.
        still_on_air = bool(owner and state.lane_inflight.get(str(owner)))
        if not still_on_air:
            await _set_agent_state(state, "idle", owner)
        # ⚠ CLEARED ONLY IF THIS CLIP IS THE ONE IT NAMES. Nulling it unconditionally is what
        # stranded the other lane: with two clips in flight, the first receipt wiped the slot and
        # the second speaker had nothing left that could release it.
        if state.speaking_lane == owner and not still_on_air:
            state.speaking_lane = None
        # `playing_clip` needs no clearing: `_clip_played` above removed this clip from
        # `lane_inflight`, which advances the derivation to whatever is next in the send order.
        # The next clip of a flush goes now, one at a time (`_flush_lane_held`).
        await _release_next(state, "played")
    elif kind == "half_ended":
        await _half_ended(state, ws, msg.get("id"))
    elif kind == "verbose":
        # IGNORED (verbose is the only mode, JJ). A page loaded before the server dropped
        # the flag still sends it until it reloads; nothing is stored, echoed or stamped.
        pass
    elif kind == "colony_switch":
        # THE COLONY TAB'S SWITCH, MEASURED (JJ: "why does the colony take so long to render?";
        # vela: measure first). Stamped only. Every field is checked, so page text never lands as is.
        v = msg.get("value")
        if isinstance(v, dict):
            def _ms(x: Any) -> int | None:
                return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= 600_000 else None
            try:
                src = _client_source(state, ws)
            except Exception:
                src = {}
            outcome = v.get("outcome")
            width = v.get("width")
            age, reloads = v.get("doc_age_s"), v.get("tni_reloads")
            marks = v.get("tni_marks")
            marks = marks if isinstance(marks, dict) else {}
            split = v.get("split")
            split = split if isinstance(split, dict) else {}
            errors = split.get("probe_errors")
            timing.stamp(state.session, "colony_switch",
                         cold=v["cold"] if isinstance(v.get("cold"), bool) else None,
                         # why the UI page was new, on a cold switch (vela); page text only by name
                         rebuilt=(v["rebuilt"] if v.get("rebuilt") in COLONY_REBUILT_WHY
                                  else ("unknown" if v.get("rebuilt") is not None else None)),
                         doc_age_s=(round(float(age), 1) if isinstance(age, (int, float)) and not isinstance(age, bool)
                                    and 0 <= age <= 1e7 else None),
                         tni_reloads=(int(reloads) if isinstance(reloads, int) and not isinstance(reloads, bool)
                                      and 0 <= reloads <= 1000 else None),
                         world_ms=_ms(v.get("world_ms")),
                         boot_ms=_ms(v.get("boot_ms")), ready_ms=_ms(v.get("ready_ms")),
                         fresh_ms=_ms(v.get("fresh_ms")), ms=_ms(v.get("ms")),
                         outcome=outcome if outcome in COLONY_SWITCH_OUTCOMES else "unknown",
                         width=int(width) if isinstance(width, (int, float)) and not isinstance(width, bool)
                         and 0 < width <= 20_000 else None,
                         native=v["native"] if isinstance(v.get("native"), bool) else None,
                         # TNI's own stages on the switch's clock, so one record splits CB's part from TNI's
                         **{f"tni_{k}_ms": _ms(marks.get(k)) for k in COLONY_TNI_MARKS},
                         tni_stills=_colony_stills(v.get("tni_stills"), _ms),
                         # where the wait after TNI's first agent goes: the look, the paint ask, or between them
                         workers_ms=_ms(split.get("workers_ms")), paint_asked_ms=_ms(split.get("paint_asked_ms")),
                         painted_ms=_ms(split.get("painted_ms")), probe_max_ms=_ms(split.get("probe_max_ms")),
                         probe_errors=(int(errors) if isinstance(errors, int) and not isinstance(errors, bool)
                                       and 0 <= errors <= 100_000 else None), **src)
    elif kind == "page_cpu":
        # THE PAGE'S OWN CPU, AS THE PAGE MEASURED IT, once a minute (index.html's head script, window.__cbSelfCpu):
        # frames per second, the JAVASCRIPT time in its own frame callbacks per second, long tasks (over 50 ms), and the
        # colony view's share of the frames, so the minutes with no TNI view open can be read alone. It is a floor, not
        # the page's whole cost: style, layout, paint and compositing (the CSS animations' work) and tasks under 50 ms
        # outside a frame are not in it; the pagecpu harness measures the whole process beside it. Stamped only. Every
        # field is checked, so page text never lands as is.
        v = msg.get("value")
        if isinstance(v, dict):
            def _num(x: Any, hi: float) -> float | None:
                ok = isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= hi
                return round(float(x), 2) if ok else None
            n = v.get("longtasks")
            try:
                src = _client_source(state, ws)
            except Exception:
                src = {}
            timing.stamp(state.session, "page_cpu",
                         window_s=_num(v.get("window_s"), 3600), frames_per_s=_num(v.get("frames_per_s"), 1000),
                         js_frame_ms_per_s=_num(v.get("js_frame_ms_per_s"), 1000),
                         callbacks_per_s=_num(v.get("callbacks_per_s"), 100_000),
                         longtasks=n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 100_000 else None,
                         longtask_ms_per_s=_num(v.get("longtask_ms_per_s"), 1000),
                         colony_share=_num(v.get("colony_share"), 1),
                         visible=v["visible"] if isinstance(v.get("visible"), bool) else None,
                         native=v["native"] if isinstance(v.get("native"), bool) else None, **src)
    elif kind == "shell_reload":
        # A PAGE THAT CAME FROM A SHELL RELOAD SAYS SO, AND WHY (2026-11-13: a quiet reload took a just-opened
        # frame away, and the log held only a socket connect to infer it from). Stamped only: nothing changes.
        # `why` is one of the shell's own reasons; anything else is "unknown", so page text never lands as is.
        why = str(msg.get("why") or "")
        try:
            src = _client_source(state, ws)
        except Exception:
            src = {}
        try:
            ms = max(0, int(msg.get("ms") or 0))
        except (TypeError, ValueError):
            ms = 0
        timing.stamp(state.session, "shell_reload", why=why if why in SHELL_RELOAD_WHY else "unknown",
                     ms=ms, **src)
    elif kind == "capturing":
        _mic_says(state, ws, bool(msg.get("value")))
        if not msg.get("value"):
            # SAME FLUSH MUTE AND DISCONNECT ALREADY DO, and this was the hole. Since 2026-08-16
            # switching the orb off RELEASES the microphone, so releasing capture became the most
            # common way to stop talking — and it was the one path that left a half-utterance open
            # with no further frame able to close it. Two costs: the words spoken immediately
            # before the tap were held rather than logged, and `speech_active` stuck true, which
            # under a speaking-gated wait hangs the wait outright.
            await _let_go_flush(state, ws)
    elif kind == "muted":
        # STAMPED, with where it came from (magnus, 18:38, on a suspected leak: "Find the exact time of that
        # mute event in the log." There was none; it had to be dated from the segmenter's audio clock).
        if bool(msg.get("value")) != state.muted:
            try:
                src = _client_source(state, ws)
            except Exception:
                src = {}
            timing.stamp(state.session, "mute_changed", muted=bool(msg.get("value")), **src)
        # HIS TAP KEEPS WHAT HE SAID BEFORE IT (JJ, using mute as push-to-talk: "I just spoke
        # a very long turn and it was discarded as not recognized"). The utterance is closed at the tap, in
        # this same step, so no later frame can join it, and the mute then stops the hearing; the turn is
        # transcribed after. A CLI or voice mute isn't his tap on a sentence, and still discards.
        closed = _close_utterance(state) if msg.get("value") and not state.muted else None
        _apply_mute(state, bool(msg.get("value")))
        await _broadcast_json(state, {"type": "muted", "value": state.muted})
        if closed:
            try:
                await _emit_closed(state, closed, asyncio.get_running_loop())
            except Exception as exc:
                state.fail("transport", f"the turn closed by a mute failed: {exc}")
        if not state.muted:
            await _release_live_hold(state, "unmute")
        # DELIBERATELY does not touch agent_state. It used to force "idle" while muted, which
        # made muting mid-thought overwrite what the agent was actually doing — the orb dropped
        # from Thinking to Listening and the elapsed-seconds counter vanished with it, while the
        # agent kept working. Found live on 2026-08-07: "the thinking status had the timer,
        # and then the counter disappeared while it was in thinking status."
        #
        # The rule: agent_state says what the AGENT is doing; `muted` says whether he can be
        # heard. They are different facts about different parties, and expressing one through
        # the other's channel means the receiver cannot recover either.
    elif kind == "channel":
        was_open = state.channel_open
        state.channel_open = bool(msg.get("value"))
        timing.stamp(state.session, "channel", open=state.channel_open, was_open=was_open,
                     **_client_source(state, ws))
        if was_open and not state.channel_open:
            # Closing the conversation stops audio in both directions, so it ends an utterance for
            # the same reason a mute does. Ordered before the reopen branch below because the two
            # are mutually exclusive and this one is the one that can lose words.
            state.user_speaking = False
            state.barge_open = False
            try:
                await _flush(state, asyncio.get_running_loop())
            except Exception as exc:
                state.fail("transport", f"flush on channel close failed: {exc}")
            # THE CONVERSATION ENDED, SO HIS SCREEN CONSENT DOES (JJ, call (a)): every grant
            # revoked and what was captured under it deleted, as any revoke
            if state.vision_grants or state.camera_grants:      # the phone camera's grant too (slice 2)
                _vision_revoke(state, None, "orb_off")
        if state.channel_open and not was_open:
            # EVERY ROUTED APP TAKES ITS CALL NOW (the `audio` directive rides on the broadcast below), so its player
            # waits again from here (`_player_warming`), and what this flush sends goes on the report that shows it.
            for client in list(state.native_clients.values()):
                client.warm_since = time.monotonic()
                client.bound_spent = False
            # THE CHANNEL GOES OUT FIRST, THEN THE AUDIO (JJ: "I didn't hear
            # this last turn"): the app drops a clip it gets while its own channel still reads closed, with no
            # receipt, so a flush ahead of this broadcast was audio sent to a device that threw it away.
            await _broadcast_json(state, {"type": "channel", "value": True})
            # Reopening is what releases anything said while he was away. Same path a reconnect
            # takes, because from the queue's point of view they are the same event: somebody is
            # listening again. For the reminders it is HIM coming back, so a held clip is a new episode.
            _forget_reminded(state)
            delivered = await _flush_undelivered(state, orb_on=True)
            if delivered:
                # Clear only the TRANSPORT error this delivery disproves. Wiping `last_error`
                # wholesale, as this used to, threw away an unrelated TTS or voiceprint failure
                # that was still true — the mirror image of the bug where one subsystem's error
                # buried another's.
                state.clear_error("transport")
                state.last_error = state.errors.get("tts") or None
            # His LIVE lane's clips all play here. Every other lane's stay WAITING as raised hands until he goes to it:
            # played here, they would be one agent's report in the middle of another's conversation.
        else:
            await _broadcast_json(state, {"type": "channel", "value": state.channel_open})
        # Same reason as mute above: closing the channel is HIS state, not the agent's, and
        # publishing it as agent_state destroys the agent's.
    elif kind == "speaking":
        # Deliberately NOT broadcast and NOT stamped per transition. It flips several times a
        # sentence, so publishing it would be a firehose for a flag whose only consumer is the
        # hold loop in `_speak`.
        state.user_speaking = bool(msg.get("value"))
        # A BARGE THAT NEVER BECAME A TURN ENDS HERE: the page hears him stop, and the server's own segmenter has
        # nothing open or waiting to be transcribed (a burst it dropped as noise, a door, a TV). Without this
        # `barge_open` stayed set until his next real turn, and a newer clip played before the held one (the fifth
        # verifier, 2026-11-17). A burst still being transcribed closes through `_emit` as before.
        if not state.user_speaking and state.barge_open and not state.talking(amplitude=False):
            state.barge_open = False
            await _release_live_hold(state, "quiet")
    elif kind == "client_error":
        state.fail("client", str(msg.get("message")))


async def _maybe_barge(state: TunnelState, samples: np.ndarray) -> None:
    """Stop the reply if HE is talking over it — and only if it is him.

    Reported 2026-08-06: "barge in but only for my voice." The constraint is the feature: a tunnel that
    stops talking whenever the room makes a noise is worse than one you cannot interrupt at all.

    **The gate is deliberately "not the agent" rather than "definitely him", because those need
    very different amounts of audio.** Confirming him needs about two seconds (see
    config.BARGE_IN_THRESHOLD for the scores), and two seconds of talking over a reply before it
    stops is an apology, not an interruption. But the one thing that must NEVER trigger this — the
    agent's own voice leaking back through the speakers — scores 0.000 at every window length, so
    a low threshold separates it cleanly at one second.

    Both signals must agree: the client says someone is speaking (it has its own 120 ms minimum
    run against coughs) AND the voiceprint says that someone is not the agent.

    🔴 **THE GATE ASKS A PHYSICAL QUESTION, NOT A CONVERSATIONAL ONE (spec 026 FR2).** It used to
    read `agent_state`, which is the LIVE lane's state — so it answered "is the agent I am talking
    to speaking", and got that answer from a cache that a lane switch left stale. `speaking_lane`
    is the honest source: it names whoever's clip is actually on the speaker, which is the only
    thing that can be talked over. WHOSE reply it is changes what happens next, not whether the
    gate opens — see the disposition after the threshold.
    """
    if not config.barge_in_enabled() or state.speaking_lane is None:
        state.barge_buf = None
        return
    if not state.user_speaking or not state.embedder.available:
        return

    state.barge_buf = (samples if state.barge_buf is None
                       else np.concatenate([state.barge_buf, samples]))
    need = int(config.TARGET_SR * config.BARGE_IN_MIN_MS / 1000)
    if state.barge_buf.size < need:
        return

    try:
        emb = await asyncio.get_running_loop().run_in_executor(
            None, state.embedder.embed, state.barge_buf[-need:]
        )
    except Exception as exc:                       # identity is a bonus; never break ingest
        state.fail("voiceprint", f"barge-in: {exc}")
        state.barge_buf = None
        return
    if emb is None:
        return

    _, score = voiceprint.match(emb)
    state.last_barge_score = round(float(score), 3)
    state.barge_buf = None                          # ask again on the next second, not per chunk
    if score < config.barge_in_threshold():
        return

    state.barges += 1
    # He is mid-sentence by definition: until his turn closes, nothing releases the live hold (`_release_live_hold`).
    state.barge_open = True
    state.barge_open_at = time.monotonic()
    # 🔴 WHOSE REPLY THIS ACTUALLY IS (spec 026 FR3/FR4). Two different events wear the same
    # signal, and only the lane tells them apart:
    #
    # * **He interrupted the agent he is talking to.** A real barge. He heard the clip, and spec
    #   025 is right to keep it from coming back.
    # * **He said something to somebody ELSE while a clip was in the air.** *"I didn't barge in. I
    #   just switched the lane and was listening. I didn't interrupt you."* (2026-08-26) The audio
    #   still has to stop — he cannot listen to one agent and talk to another at the same time —
    #   but that agent has NOT been answered, so its reply goes back to its hold with the hand up
    #   and he hears it when his attention returns.
    #
    # The lane he is addressing is `utterance_lane` when an utterance is already open, because a
    # switch made mid-sentence must not redirect what he has already started saying (spec 023).
    interrupted = state.speaking_lane
    addressed = state.utterance_lane or state.lanes.current
    cross_lane = bool(interrupted) and interrupted != addressed
    timing.stamp(state.session, "barge_in", score=state.last_barge_score,
                 lane=interrupted, addressed=addressed, cross_lane=cross_lane)
    await _broadcast_json(state, {"type": "stop_playback", "reason": "barge_in",
                                  "score": state.last_barge_score})
    # Drop anything still queued as well. Stopping the clip he interrupted and then playing the
    # next one at him would be the same interruption wearing a different hat.
    #
    # ⚠ `lane_held` IS DELIBERATELY NOT TOUCHED (spec 012 TC3). He interrupted the lane he is
    # talking to; he has not interrupted an agent he cannot hear, and discarding its held speech
    # would be the tool deciding on his behalf that an answer he never received is no longer
    # wanted. That conflation is the only mechanism found that can lose all nine of the clips
    # TC3 measured, and keeping the two stores apart is what stops it happening again.
    #
    # 🔴 **AND THE PROTECTION ABOVE HAD A HOLE IN IT UNTIL SPEC 022.** `lane_held` was safe here,
    # but `_flush_lane_held` popped clips out of it and pushed them to the browser — where the
    # `stop_playback` this very message sends empties the queue wholesale. So the store was
    # guarded and the clips were not, from the moment he switched lanes until they played.
    # Measured 2026-08-26: three of Kepler's replies gone, and the hand gone with them.
    #
    # `keep_playing` is what splits the two events above. On a cross-lane barge the clip that was
    # on the speaker comes back TOO, because he was not answering it — he was talking to somebody
    # else over the top of it.
    #
    # ⚠ Read BEFORE the return, which empties the store `playing_clip` is derived from.
    interrupted_clip = state.playing_clip
    # 🔴 A SAME-LANE BARGE IS ONLY A GUESS THAT HE SPOKE. The gate passes on one second scoring above the floor, and
    # a sound with no words can do that: a 0.161 barge cut an 11.5 s reply 0.9 s in, the utterance transcribed to
    # nothing, and the reply was gone (2 of 109 barges in the log were wordless; the lowest real one scored 0.223
    # and his worst second 0.20, so no floor separates them). The clip is kept aside here, the same record a
    # stream is still filling, and his utterance decides: no words, it goes back on the hold (`_settle_barge_cut`).
    state.barge_cut = None
    if interrupted_clip and not cross_lane:
        for _lane, _clips in state.lane_inflight.items():
            _rec = next((c for c in _clips if (c.get("header") or {}).get("id") == interrupted_clip), None)
            if _rec is not None:
                state.barge_cut = {"lane": _lane, "rec": _rec, "at": time.monotonic()}
                break
    await _return_inflight(state, keep_playing=not cross_lane, track="barge")
    if cross_lane and interrupted_clip:
        # Its receipt is on the way (the page marks every barge stop `cut: barge_in`); remember that this
        # clip went BACK, so that receipt does not retire it (see the `played` handler). Bounded: a clip
        # pruned off its hold unplayed would otherwise stay here for the life of the server.
        state.cross_lane_returned[interrupted_clip] = time.monotonic()
        if len(state.cross_lane_returned) > 64:
            state.cross_lane_returned = dict(
                sorted(state.cross_lane_returned.items(), key=lambda kv: kv[1])[-64:])
    # WHAT WAS SAID TO NOBODY GOES ON ITS HOLD, never away: said while the phone's player had no route
    # (`_player_warming`), it is in no queue a page has, and dropped here its agent was told nothing (rules 1, 2 and 7 of
    # his clip-queue rules: no clip he has not heard is lost untold). Playing it at him now would be the same interruption
    # again, so on the hold it waits for his turn to end (rule 6) and goes one at a time.
    await _undelivered_to_holds(state)
    # THE REST OF A FLUSH STOPS HERE TOO. Sent all at once, the page's queue held them and this barge dropped them
    # back on the hold; sent one at a time (`_flush_lane_held`), they are still on the hold marked as a chain, and the
    # next receipt (this stop's own) would send the next one into him. Unmarked, they wait for his turn to end, and
    # for the lane to read it if it was addressed to that lane, as every live hold does (`_release_live_hold`).
    for _clips in state.lane_held.values():
        for _c in _clips:
            _c.pop("chain", None)
    # THE INTERRUPTED LANE IS THE ONE RELEASED (016 FR3). Barge-in stops the clip that is playing,
    # so the agent returned to rest is the one whose clip it was — not whoever happens to be live,
    # which after a summons-shaped interruption is frequently somebody else.
    await _set_agent_state(state, "idle", state.speaking_lane or state.lanes.current)
    state.speaking_lane = None
    # The queue is dropped, so the owners would otherwise accumulate for the life of the session
    # (spec 024). The clips themselves went back to their lanes' holds a few lines above.
    #
    # ⚠ **EXCEPT THE ONE THAT WAS PLAYING, WHOSE RECEIPT IS ON ITS WAY.** This used to clear
    # wholesale, on the reasoning that nothing is in flight after a stop — and spec 025 measured
    # the opposite: `stop_playback` is precisely what makes the browser fire `onended`, so a
    # `played` for the interrupted clip lands about 8 ms later. With the map emptied it resolved
    # through the `or state.lanes.current` fallback and marked THE LANE HE IS NOW TALKING TO idle,
    # which is the wrong agent and often one that is mid-thought. Keeping this single entry is
    # what lets that receipt still name its own lane.
    _owner = state.clip_owner.get(interrupted_clip or "")
    state.clip_owner.clear()
    if interrupted_clip and _owner:
        state.clip_owner[interrupted_clip] = _owner


def _client_rate(state: TunnelState, ws: Any) -> int:
    """The rate THIS socket announced; a socket that never said `hello` is taken at the target rate."""
    if ws is None:
        return state.client_sr
    return state.client_srs.get(ws, config.TARGET_SR)


def _profile_of(state: TunnelState, ws: Any) -> str:
    """The voiceprint profile a socket's microphone feeds (spec 066)."""
    if ws is None:
        return "other"
    try:
        return "phone" if ws in state.native_clients else state.client_profiles.get(ws, "other")
    except TypeError:          # a test's stand-in socket
        return "other"


def _device_of(state: TunnelState, ws: Any) -> str | None:
    """The microphone label a socket's page reported in its `hello`; "phone app" for the app, which
    reports none; None when unknown."""
    if ws is None:
        return None
    try:
        return "phone app" if ws in state.native_clients else state.client_devices.get(ws)
    except TypeError:          # a test's stand-in socket
        return None


def _via_changed(state: TunnelState) -> None:
    """Any socket's report changed: drop every cached `heard_via` (an app's canvas reads its WebView page's)."""
    state.client_via.clear()


def _via_canvas(state: TunnelState, ws: Any, native: bool, report: dict) -> dict[str, Any]:
    """Can the screen he is speaking from show the canvas? A page renders it, so `can_show` is true and `visible` is
    what the page last said of itself. The app's voice socket has no screen: its canvas is its own WebView page, the
    connected page carrying the same paired device key. No key: unknown, not guessed."""
    if not native:
        return {"can_show": True, "visible": report.get("visible")}
    key = state.client_key.get(ws)
    if not key:
        return {"can_show": None, "visible": None}
    for other in list(state.clients):
        try:
            if other is ws or other in state.native_clients or state.client_key.get(other) != key:
                continue
            seen = state.client_report.get(other) or {}
        except TypeError:
            continue
        return {"can_show": True, "visible": seen.get("visible")}
    return {"can_show": False, "visible": False}


def _via_of(state: TunnelState, ws: Any) -> dict[str, Any] | None:
    """This socket's `heard_via` (heard_via.build), cached until a report changes; None for no socket."""
    if ws is None:
        return None
    try:
        cached = state.client_via.get(ws)
        if cached is not None:
            return cached
        client = state.native_clients.get(ws)
        report = state.client_report.get(ws) or {}
        net = state.client_net.get(ws) or {"path": "unknown", "front": None}
    except TypeError:          # a test's stand-in socket
        return None
    via = heard_via_mod.build(net=net, native=client, mic=report.get("mic"), page=report,
                              canvas=_via_canvas(state, ws, client is not None, report))
    try:
        state.client_via[ws] = via
    except TypeError:
        pass
    return via


def _clients_via(state: TunnelState) -> list[dict[str, Any]]:
    """Every connected socket's `heard_via`: `status.clients`, and a say's `playing_to` (a clip goes to them all)."""
    out = []
    for ws in list(state.clients):
        via = _via_of(state, ws)
        if via is not None:
            out.append(via)
    return out


def _note_report(state: TunnelState, ws: Any, **fields: Any) -> None:
    """Merge what a page or the app said about itself into its report (absent fields keep their last value)."""
    try:
        report = dict(state.client_report.get(ws) or {})
        if isinstance(fields.get("mic"), dict):
            fields["mic"] = {**(report.get("mic") or {}), **fields["mic"]}
        report.update({k: v for k, v in fields.items() if v is not None})
        state.client_report[ws] = report
    except TypeError:
        return
    _via_changed(state)


def _client_info_fields(msg: dict) -> dict[str, Any]:
    """The self-report a page sends (`hello` and `client_info`), checked field by field: a wrong type is dropped."""
    out: dict[str, Any] = {}
    if isinstance(msg.get("mobile"), bool):
        out["mobile"] = msg["mobile"]
    if isinstance(msg.get("connection"), str):
        out["connection"] = msg["connection"][:20]
    if isinstance(msg.get("visible"), bool):
        out["visible"] = msg["visible"]
    if msg.get("role") in heard_via_mod.PAGE_ROLES:
        out["role"] = msg["role"]
    mic = msg.get("mic")
    if isinstance(mic, dict):
        out["mic"] = {k: str(mic[k])[:80] for k in ("device", "output") if isinstance(mic.get(k), str)}
    return out


PAGE_DEVICE_COUNTS = ("inputs", "outputs", "picker_inputs")
PAGE_DEVICE_FLAGS = ("labelled", "picker_shown")


def _page_devices(raw: Any) -> dict[str, Any] | None:
    """A page's device shape (`client_info.devices`): counts and yes-or-no only, checked field by field.

    Never a label or an id: those name his devices, and the shape alone answers "why is there no picker".
    A count outside 0..64 or a wrong type is dropped; nothing usable is None, so nothing is stamped."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k in PAGE_DEVICE_COUNTS:
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 64:
            out[k] = v
    for k in PAGE_DEVICE_FLAGS:
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
    return out or None


def _floor_admits(state: TunnelState, samples: np.ndarray, ws: Any) -> np.ndarray | None:
    """May this socket's frame go to the segmenter? ONE SOCKET HOLDS THE FLOOR PER UTTERANCE (vela 2026-11-18 11:27:55).

    The hub has one segmenter, and every capturing socket fed it: with two pages open, one page's silence landed between
    the other's speech frames, so in samples every pause in his line doubled, a 0.9 s breath read as 1.8 s, past
    END_OF_UTTERANCE_MS, and one line closed mid-sentence and came back as two turns (mizar's live run, 2026-11-15
    ~18:11: two identical turns 2 s apart, both stamped the speaking page). So the socket whose frame opened the
    utterance holds the floor until it closes, is discarded, or goes away; another socket's frames meanwhile are
    dropped (not captured, not segmented, never a barge) and counted, and the count is stamped `floor_dropped` at the
    release so heard_via can say another socket was sending. He has one voice: per-socket segmenters would turn two
    mics that both hear him into two turns.

    🔴 DECIDED FROM EACH SOCKET'S OWN FRAMES, BEFORE THE SEGMENTER SEES THEM (mizar's W1, vela 11:38): taken at the
    segmenter's onset edge, the floor came after both sockets had already been fed interleaved, so the start of his
    line was diluted with the other page's room. Now a socket's own frame reaching the segmenter's speech threshold
    (any 20 ms window, its rule) takes the floor before it is fed. Until anyone holds it, ONE socket feeds the quiet
    (the last holder, else the first to send), so the room estimate still hears one mic; every other socket's quiet
    goes to its own short ring, and a socket that takes the floor is fed its own ring first: his first syllables, and
    his own pre-roll, never another page's. Returns the samples to feed, or None to drop the frame."""
    if ws is None:
        return samples
    holder = state.floor_ws
    if holder is not None:
        open_ = (getattr(state.buffer, "utterance_open", False)
                 and getattr(state.buffer, "utterance_id", None) == state.floor_uid)
        if not open_ or holder not in state.clients:
            _release_floor(state)
        elif ws is holder:
            return samples
        else:
            try:
                state.floor_drops[ws] = state.floor_drops.get(ws, 0) + 1
            except TypeError:                             # a socket that can't be a key
                pass
            _ring_keep(state, ws, samples)
            return None
    if state.floor_idle_ws not in state.clients:
        state.floor_idle_ws = ws
    if _frame_voiced(state, samples):
        lead = [] if ws is state.floor_idle_ws else list(state.floor_rings.pop(ws, ()))
        state.floor_rings.pop(ws, None)
        # Which page took the floor, and whether it was the one feeding the quiet (for the two-page trace).
        try:
            timing.stamp(state.session, "floor_taken", was_idle=ws is state.floor_idle_ws,
                         lead_frames=len(lead), **_socket_tag(state, ws))
        except Exception:  # noqa: BLE001 — a stamp never stops his audio
            pass
        state.floor_ws, state.floor_uid, state.floor_idle_ws = ws, getattr(state.buffer, "utterance_id", None), ws
        return np.concatenate(lead + [samples]) if lead else samples
    if ws is state.floor_idle_ws:
        return samples
    _ring_keep(state, ws, samples)
    return None


def _frame_voiced(state: TunnelState, samples: np.ndarray) -> bool:
    """Does this socket's own frame reach the segmenter's speech threshold in any 20 ms window (its own rule)?"""
    floor = getattr(state.buffer, "speech_threshold", config.SILENCE_RMS_FLOOR)
    win = max(1, config.TARGET_SR // 50)
    return any(asr_mod.rms(samples[i:i + win]) >= floor for i in range(0, samples.size, win))


def _ring_keep(state: TunnelState, ws: Any, samples: np.ndarray) -> None:
    """A socket's own recent audio, kept while it is not feeding the segmenter: FLOOR_RING_S, longer than the
    segmenter's 0.2 s pre-roll, so when it takes the floor its line starts with its own room, not another page's."""
    try:
        ring = state.floor_rings.setdefault(ws, deque())
    except TypeError:
        return
    ring.append(samples)
    keep = int(config.TARGET_SR * FLOOR_RING_S)
    while sum(a.size for a in ring) - ring[0].size >= keep:
        ring.popleft()


FLOOR_RING_S = 0.3
"""Seconds of a non-feeding socket's own audio kept for when it takes the floor (`_ring_keep`)."""


def _release_floor(state: TunnelState) -> None:
    """The utterance closed (or was discarded, or its socket went): stamp what was dropped meanwhile, free the floor."""
    holder, drops = state.floor_ws, state.floor_drops
    state.floor_ws, state.floor_uid, state.floor_drops = None, None, {}
    if holder is not None and holder in state.clients:
        state.floor_idle_ws = holder                      # the last holder feeds the quiet until someone speaks
    for ws, n in drops.items():
        try:
            timing.stamp(state.session, "floor_dropped", frames=n, held_by=_client_source(state, holder).get("client"),
                         **_client_source(state, ws))
        except Exception:  # noqa: BLE001 — a stamp never stops his audio
            pass


async def _on_audio(state: TunnelState, raw: bytes, loop: asyncio.AbstractEventLoop,
                    ws: Any = None) -> None:
    # SPEC 059 FR2: HIS WORDS GO TO THE SESSION THE PAGE SHOWS, whichever state the caller holds.
    # Resolved once, here, so the turn append and every lane decision below agree on it.
    state = _active(state)
    # 🔴 THE ORB OFF MEANS NOTHING IS HEARD, enforced HERE and FIRST, whatever a client sends. A frame on a closed
    # channel is dropped (`frames_refused_closed`) before it is counted as heard, segmented, recorded, or offered to
    # the unmute listener.
    if state.mics.frame(ws, time.monotonic()):
        _mic_unclaimed(state, ws)
    if not state.channel_open:
        state.frames_refused_closed += 1
        return
    state.voice_profile = _profile_of(state, ws)
    state.voice_device = _device_of(state, ws)
    samples = asr_mod.pcm16_to_float32(raw)
    rate = _client_rate(state, ws)
    if rate != config.TARGET_SR:
        samples = asr_mod.resample_linear(samples, rate, config.TARGET_SR)
    state.frames_received += 1
    state.samples_received += samples.size
    # 🔴 MUTED MEANS NOTHING HE SAYS IS HEARD, enforced HERE (2026-10-28). The server used to trust each
    # client to stop sending frames, and a client that had not heard about the mute (the phone app, after
    # a page un-muted the session by connecting) kept transcribing him. JJ: "I am muted. In the
    # UI, the microphone shows muted. Why are you receiving me when I'm speaking?" So a muted session
    # drops every frame from every client: not recorded, not segmented, not transcribed.
    if state.muted:
        # …EXCEPT the one phrase that ends the mute (spec 064; JJ: "the only thing you have to
        # listen for while muted is hey Magnus unmute"). Its own segmenter, and nothing else: no WAV, no
        # turn segmenter, no partials, no kept audio, no log.
        await _listen_for_unmute(state, samples, loop)
        return
    admitted = _floor_admits(state, samples, ws)          # one socket at a time, decided from its own frames
    if admitted is None:
        return
    samples = admitted
    _now = time.monotonic()
    _note_frame_gap(state, _now)                          # a capture that stalls mid-sentence (voice_scored capture)
    state.last_audio_at = _now
    try:
        state.capture(samples)
    except Exception as exc:  # never let diagnostics break the session
        state.fail("capture", str(exc))

    await _maybe_barge(state, samples)

    # 🔴 WHICH LANE HE STARTED SPEAKING TO (spec 023). Latched on the silence→speech edge and
    # held until the turn is routed, because everything between those two moments takes seconds —
    # ASR, the voiceprint, the turn model — and he can move the conversation inside that window.
    # Reading the live lane at the END of that pipeline delivers his words to whoever he switched
    # TO, which is an agent he was never talking to and cannot un-hear them.
    speaking_before = bool(state.buffer.speech_active)
    utterance_before = state.buffer.utterance_id
    # Read before `feed`, which empties the buffer at the close.
    closes_on_noise = state.voice_check.never_voiced(state.buffer)
    completed = state.buffer.feed(samples)
    if completed is None and state.floor_ws is not None and not getattr(state.buffer, "utterance_open", False):
        _release_floor(state)                             # the frame that took it opened nothing: the next one decides
    state.voice_check.update(state.buffer)
    if completed is None and config.voice_close_enabled():
        voice_end = state.voice_check.voice_stopped(state.buffer)
        if voice_end is not None:
            completed = state.buffer.close_on_voice(voice_end)
            timing.stamp(state.session, "voice_closed", kept=completed is not None,
                         **_socket_tag(state, state.floor_ws))
    # The clip hold's grace counts from his last speech, so noise doesn't restart it.
    if ((state.buffer.speech_active or getattr(state.buffer, "utterance_open", False))
            and state.voice_check.verdict(state.buffer) is not False):
        state.last_speech_at = time.monotonic()
    if not speaking_before and state.buffer.speech_active:
        # WHERE HE SPOKE IT FROM is the socket whose frame opened the utterance, fixed here at its start: with two
        # sockets capturing (the app and a laptop tab), the last frame's socket is whichever sent last, not his
        # (mizar, 2026-11-15, on 3d95a4b). `_emit` takes it before its first await.
        # ONLY ON THE UTTERANCE'S FIRST EDGE (mizar, on f190be8): when smart-turn says "incomplete" the segmenter pulls
        # the trailing silence back and this edge fires again mid-utterance, from whichever socket sent that frame.
        # Keyed on the buffer's utterance_id, which stays put through that and changes for a new utterance, including
        # one discarded as noise, so a dropped noise burst never leaves its socket on the next real turn.
        uid = getattr(state.buffer, "utterance_id", None)
        if state.utterance_via is None or state.utterance_via_for != uid:
            state.utterance_via = _via_of(state, ws)
            state.utterance_via_for = uid
            state.utterance_socket = _socket_tag(state, ws)
        # 🔬 EVIDENCE (2026-09-02): a turn routed to a lane he had not tapped, and the logs could not
        # say why because the latch was never stamped. Now the silence→speech edge records which lane
        # it latched — or, when the slot is STILL OCCUPIED, that this fresh utterance could NOT re-latch
        # (the `is None` guard held a stale lane, which is the spec-027 failure) and will therefore route
        # to `held`, not to the lane that is live NOW. That single line is the whole diagnosis.
        if state.utterance_lane is None:
            state.utterance_lane = state.lanes.current
            timing.stamp(state.session, "utterance_latch", lane=state.utterance_lane)
        else:
            timing.stamp(state.session, "utterance_latch_stale",
                         held=state.utterance_lane, live=state.lanes.current)
    if completed is None:
        _maybe_commit(state, loop)
        _maybe_partial(state, loop)
        return
    _release_floor(state)                                 # the utterance closed: anyone may open the next one
    # This turn's pieces leave with it, BEFORE any await: the next utterance can start committing
    # while `_emit` is still transcribing this one's tail.
    pieces = _take_pieces(state, utterance_before)
    # RAISED BEFORE THE FIRST AWAIT, and that ordering is the whole point. Between the buffer
    # emptying and the turn reaching the log, both speech signals read false while he has in fact
    # just spoken — and `_emit` awaits the recognizer, so `/status` IS served inside that window.
    # Counting from here closes it. See TunnelState.speech_pending.
    state.speech_pending += 1
    state.noise_pending += int(closes_on_noise)
    # Queued, NOT awaited: this reader goes straight back to its socket (`_queue_turn` says why). The worker lowers
    # the counters and lets the live hold go once the turn is logged, a failed transcription included.
    state.closed_buf_utt = utterance_before
    _queue_turn(state, completed, loop, pieces, _closed_turn(state), noise=closes_on_noise)


def _maybe_partial(state: TunnelState, loop: asyncio.AbstractEventLoop) -> None:
    """Fire a live preview transcription of the in-flight utterance, if one isn't already running.

    Scheduled rather than awaited: audio ingest must never block on ASR, or the buffer falls
    behind the microphone and turns arrive late. If a previous partial is still running this
    one is simply skipped — the preview gets sparser under load instead of queueing up work
    that will be stale by the time it finishes.
    """
    if config.PARTIAL_INTERVAL_S <= 0 or state.partial_busy:
        return
    now = time.monotonic()
    if now - state.last_partial_at < config.PARTIAL_INTERVAL_S:
        return
    if not state.buffer.speech_active:
        return
    # A preview says what he has said so far. Nothing here has been called a voice; the turn itself is
    # still decoded at the close, and a voice that starts later in this utterance starts the preview.
    if state.voice_check.never_voiced(state.buffer):
        return
    # ONLY THE UNCOMMITTED TAIL (2026-10-06). The preview used to re-decode the WHOLE turn every
    # 0.7 s: on a minute-long turn that held the model, and four cores, for seconds at a time, and
    # the final decode queued behind it. The pieces already committed are text; prefix them.
    p = state.pieces
    prefix = ""
    if p.usable(state.buffer.utterance_id) and p.upto is not None:
        audio = state.buffer.span(p.upto)
        prefix = asr_mod.join_pieces(p.texts)
    else:
        audio = state.buffer.snapshot()
    if audio is None or audio.size == 0:
        return
    state.partial_busy = True
    state.last_partial_at = now
    buf_utt = state.buffer.utterance_id        # taken now: the turn this preview belongs to has no `utt` until it closes

    async def run() -> None:
        try:
            tail = await loop.run_in_executor(None, state.recognizer.try_transcribe, audio)
            text = asr_mod.join_pieces([prefix, tail or ""]) if prefix else tail
            if text and text != state.partial_text:
                state.partial_text = text
                state.partial_utt = buf_utt
                # a held turn's words stay in front of him: what he says now is the rest of it
                held = getattr(state, "held_turn", None)
                await _broadcast_json(state, {"type": "partial",
                                              "text": turn_join.words([held.words(), text]) if held else text})
                # WHAT HE SAW, kept: the final is a second decode of audio this preview never heard, and it can differ
                # from the last preview, better or worse. Stamped with its text so a day of turns can say how often
                # they differ and which was right against the kept audio (the final's text is on `turn_logged`).
                # `buf_utt` joins it to its turn through `utterance_end`. `audio_s` is what THIS decode heard: the
                # whole utterance so far, or, after committed pieces (`pieces` > 0), only the audio since the last one.
                timing.stamp(state.session, "asr_partial", text=text, audio_s=round(audio.size / config.TARGET_SR, 2),
                             pieces=len(p.texts) if prefix else 0, buf_utt=buf_utt)
        except Exception as exc:  # a preview failing must never break the session
            state.fail("asr", f"partial: {exc}")
        finally:
            state.partial_busy = False

    loop.create_task(run())


def _maybe_commit(state: TunnelState, loop: asyncio.AbstractEventLoop) -> None:
    """Transcribe the next piece of the in-flight turn if he is pausing right now.

    One piece in flight at a time, so pieces finish in order; a pause that arrives while one is
    still decoding is skipped and the next piece simply runs longer. Scheduled, never awaited:
    audio ingest must not block on ASR."""
    pause_ms = config.asr_commit_pause_ms()
    if pause_ms <= 0:
        return
    if state.asr_stalled_from is not None:
        # (a stall is on: no piece, so the turn decodes whole on the recovery recognizer and nothing piles onto the
        # hung one's lock; the pre-read, vela)
        return
    b = state.buffer
    p = state.pieces
    if p.base != b.utterance_id:
        # A new utterance — or the last one was discarded as noise, which `feed` reports the same
        # way as "not finished". Old indices would point into the wrong audio.
        p = state.pieces = _Pieces(b.utterance_id)
    if p.failed or (p.task is not None and not p.task.done()):
        return
    start = p.upto if p.upto is not None else b.onset_index()
    end = b.commit_point(start, int(b.sr * pause_ms / 1000), int(b.sr * config.asr_commit_min_s()))
    if end is None:
        return
    audio = b.span(start, end)
    p.upto = end  # claimed synchronously, so the same pause cannot cut the piece twice
    slot = len(p.texts)
    p.texts.append("")

    async def run() -> None:
        try:
            text = await loop.run_in_executor(
                None, lambda: state.recognizer.transcribe(audio, piece=True))
            p.texts[slot] = text
            p.note_empty(text, start, audio.size, b.sr)
            timing.stamp(state.session, "asr_piece", audio_s=round(audio.size / b.sr, 2),
                         chars=len(text), text=text, buf_utt=p.base)
        except Exception as exc:  # a lost piece must not lose words: fall back to a whole decode
            p.failed = True
            state.fail("asr", f"piece: {exc}")

    p.task = loop.create_task(run())


def _take_pieces(state: TunnelState, utterance_id: int) -> _Pieces | None:
    """Hand the closed turn its pieces and start the next turn clean. None when the pieces belong
    to some other utterance, so the turn decodes whole."""
    p, state.pieces = state.pieces, _Pieces()
    if not p.usable(utterance_id):
        return None
    p.cut = state.buffer.last_cut
    return p


async def _transcribe_turn(state: TunnelState, samples, loop: asyncio.AbstractEventLoop,
                           pieces: _Pieces | None) -> str:
    """The turn's text: the pieces already transcribed at his pauses plus the tail, or one whole
    decode when there are no usable pieces.

    THE STALL WATCHDOG (vela). One decode hung 554.8 s while
    another team's upscale held the GPU; his next five turns queued behind it and nobody knew for nine minutes. So the
    decode runs as a task, and past `config.asr_stall_s()` (30 s, three times the worst real decode) the turn is
    recovered (`_recover_stalled`): said, moved to a fresh CPU recognizer and decoded again there. Under that, the
    decode is exactly what it was.

    WHILE A STALL IS ON, every turn goes straight to the one recovery recognizer and is decoded WHOLE: its pieces may
    sit on the hung recognizer's lock, and waiting for them would stall it again (the pre-read, vela)."""
    if state.asr_stalled_from is not None:
        return await _on_recovery(state, loop, samples, None, None)
    hung = state.recognizer
    work = asyncio.ensure_future(_decode_turn(state, hung, samples, loop, pieces))
    stall_s = config.asr_stall_s()
    # ...OR THE STALL, TRIPPED BY ANOTHER TURN: a turn already waiting on the same hung recognizer when the first one
    # trips joins the recovery at once, rather than waiting out its own 30 s (found on 40476d8, vela)
    # (an event that wakes this turn with no stall actually on, set and not yet cleared, sends it back to waiting on its
    # own decode for the rest of its 30 s: never a false stall, stamped and told, with a CPU model loaded; mizar on
    # c3c6531)
    deadline = loop.time() + stall_s
    while True:
        tripped = asyncio.ensure_future(_stall_event(state).wait())
        try:
            done, _ = await asyncio.wait({work, tripped}, timeout=max(0.0, deadline - loop.time()),
                                         return_when=asyncio.FIRST_COMPLETED)
        finally:
            tripped.cancel()
        if work in done:
            return work.result()
        if tripped in done:
            if state.asr_stalled_from is not None:
                return await _on_recovery(state, loop, samples, work, timing.CURRENT_UTT.get())
            _stall_event(state).clear()
            continue
        return await _recover_stalled(state, hung, work, samples, loop, stall_s)


def _stall_event(state: TunnelState) -> asyncio.Event:
    """Set while a stall is on, so every turn waiting on the hung recognizer learns it at once. Made on the running
    loop (an Event belongs to the loop it's first waited on)."""
    ev = state.asr_stall_event
    if ev is None:
        ev = state.asr_stall_event = asyncio.Event()
    return ev


async def _decode_turn(state: TunnelState, recognizer: Any, samples, loop: asyncio.AbstractEventLoop,
                       pieces: _Pieces | None) -> str:
    """The decode itself, on `recognizer` (the one live when the turn began).

    WITH COHERE 2B (COMMAND_BRIDGE_FINAL_ASR=cohere-2b) both run at once, 2B on the GPU and parakeet on the CPU: 2B's
    text when it comes in time, carrying parakeet's under `.parakeet` for the turn's readings (the fallback's evidence
    and the A/B record); parakeet's, already decoding, when 2B misses, so a fallback never waits for 2B's timeout and
    then a decode of its own. With the preview `none`, parakeet decodes only when 2B misses."""
    reader = state.hub.final_2b
    if reader is None:
        return await _parakeet_final(state, recognizer, samples, loop, pieces)
    beside = (None if config.preview_asr() == "none" else
              asyncio.ensure_future(_parakeet_final(state, recognizer, samples, loop, pieces)))
    text_2b = await _final_by_2b(state, reader, samples, loop)
    if text_2b is None:
        return await beside if beside is not None else await _parakeet_final(state, recognizer, samples, loop, pieces)
    parakeet = None
    if beside is not None:
        try:
            parakeet = await asyncio.wait_for(asyncio.shield(beside), config.FINAL_2B_PARAKEET_GRACE_S)
        except asyncio.TimeoutError:
            timing.stamp(state.session, "final_parakeet_late", grace_s=config.FINAL_2B_PARAKEET_GRACE_S)
        except Exception:  # noqa: BLE001 — parakeet's reading is a record here, never the turn
            parakeet = None
    return final_asr.FinalText(text_2b, parakeet=parakeet)


async def _parakeet_final(state: TunnelState, recognizer: Any, samples, loop: asyncio.AbstractEventLoop,
                          pieces: _Pieces | None) -> str:
    """Parakeet's final, as it always was: the whole turn, or its pieces and the tail."""
    if pieces is not None and pieces.task is not None:
        await pieces.task  # the last piece may still be decoding; it never raises
    if pieces is None or pieces.failed or pieces.upto is None or pieces.upto <= pieces.cut:
        text = await loop.run_in_executor(None, recognizer.transcribe, samples)
        return await _short_turn_again(state, recognizer, samples, text, loop)
    tail = samples[pieces.upto - pieces.cut:]
    tail_text = await loop.run_in_executor(
        None, lambda: recognizer.transcribe(tail, piece=True))
    pieces.note_empty(tail_text, pieces.upto, len(tail), state.buffer.sr)
    return asr_mod.join_pieces([*pieces.texts, tail_text])


async def _final_by_2b(state: TunnelState, reader: Any, samples, loop: asyncio.AbstractEventLoop) -> str | None:
    """2B's text for a finished turn, or None for parakeet's: 2B off, loading, late, blank or failed (stamped
    `final_read` with why, and counted in status). HIS VOICE NEVER TOUCHES THE DISK here: the turn's audio goes to the
    worker as PCM on its stdin (encoded off the event loop), whatever COMMAND_BRIDGE_KEEP_TURN_AUDIO says. Never his
    words in the stamp."""
    audio_s = len(samples) / config.TARGET_SR
    pcm = await loop.run_in_executor(None, final_asr.pcm_b64, samples)
    t0 = time.monotonic()
    text, why = await reader.read(pcm, audio_s)
    waited = round(time.monotonic() - t0, 2)
    if text is None:
        reader.fell_back(why or "error")
    timing.stamp(state.session, "final_read", engine=getattr(reader, "engine", "cohere-2b"), audio_s=round(audio_s, 2),
                 waited_s=waited, **({"fallback": why} if text is None else {}))
    return text


async def _short_turn_again(state: TunnelState, recognizer: Any, samples, text: str,
                            loop: asyncio.AbstractEventLoop) -> str:
    """A SHORT COMMAND, DECODED AGAIN WITH MORE SILENCE IN FRONT (config.SHORT_TURN_LEAD_S): its first sound is misread
    right after silence. Only a whole decode of config.SHORT_TURN_WORDS words or fewer
    pays the second decode; a turn in pieces is long by then. The second text is kept unless it comes back empty.
    Stamped `short_relead` with whether it changed the text, never his words."""
    lead_s = config.short_turn_lead_s()
    words = asr_mod.word_count(text)
    if lead_s <= 0 or not 0 < words <= config.SHORT_TURN_WORDS:
        return text
    t0 = time.perf_counter()
    again = await loop.run_in_executor(None, recognizer.transcribe, asr_mod.with_lead_in(samples, lead_s))
    # `ms`: what the second decode cost this turn, the wait a short "yes" now pays before it is logged, read beside
    # `changed`, what it bought
    ms = round((time.perf_counter() - t0) * 1000, 1)
    changed = bool(again and again.strip()) and " ".join(again.split()) != " ".join(text.split())
    timing.stamp(state.session, "short_relead", lead_s=lead_s, words=words, changed=changed,
                 words_after=asr_mod.word_count(again), ms=ms)
    return again if again and again.strip() else text


def _recovery_recognizer(state: TunnelState) -> Any:
    """A FRESH recognizer on the CPU int8 model, loaded now (vela: "recover on the CPU int8 model, because the
    GPU is the likely culprit and a retry there can hang the same way"). Never the hung one: its lock is held by the
    call that hung, so it can neither decode nor move. Run off the event loop: a load takes seconds."""
    old = state.recognizer
    rec = asr_mod.Recognizer(engine=getattr(old, "engine", None))
    rec._provider_override = "cpu"
    rec._provider_why = "a decode hung on the GPU (asr_stalled)"
    if rec.engine == "parakeet":
        rec._ensure_parakeet()
    else:
        rec._ensure_whisper()
    return rec


async def _recover_stalled(state: TunnelState, hung: Any, work: asyncio.Future, samples,
                           loop: asyncio.AbstractEventLoop, waited_s: float) -> str:
    """A decode past the watchdog: stamp `asr_stalled` and tell the lead, decode the turn again on a fresh CPU
    recognizer, and return THAT text. The hung call can't be cancelled (it is native code); it is left to finish, and
    its text is dropped by this turn's id (`asr_late_dropped`): one turn, one delivery (vela). The moment it
    returns, its recognizer comes back (`asr_recovered`), so he isn't left on the slower CPU engine all day."""
    utt = timing.CURRENT_UTT.get()
    provider = getattr(hung, "provider_effective", None)
    timing.stamp(state.session, "asr_stalled", utt=utt, waited_s=round(waited_s, 1), provider=provider)
    try:
        new = alerts_mod.asr_stalled(state.liaisons, state.teams,
                                     {"utt": utt, "waited_s": round(waited_s), "provider": provider,
                                      "since": time.time() - waited_s}, time.time())
        if new:
            queue_alerts(state, new)
    except Exception as exc:  # noqa: BLE001 — the alert must never cost him the turn
        state.fail("asr_stall", f"asr_stalled alert failed: {exc}")
    if state.asr_stalled_from is None:
        state.asr_stalled_from = hung
        state.asr_stall = {"utt": utt, "since": time.time(), "provider": provider, "on": "cpu"}
        _stall_event(state).set()             # (every turn already waiting on it joins the recovery now)
    return await _on_recovery(state, loop, samples, work, utt)


async def _on_recovery(state: TunnelState, loop: asyncio.AbstractEventLoop, samples, work: asyncio.Future | None,
                       utt: Any) -> str:
    """This turn's text from the recovery recognizer, decoded whole. `work`, its own decode on the hung one if it had
    started, is left to finish: its text is dropped by the turn's id (`asr_late_dropped`) and its return brings the GPU
    one back (`_asr_back`). The recovery can't be built (`_recovery` raised): the turn is never lost; it waits for its
    own decode after all, and that late text is the one delivered (`asr_late_delivered`)."""
    hung = state.asr_stalled_from
    fell_back = {"on": False}
    if work is not None:
        def late(fut: asyncio.Future) -> None:
            if fut.cancelled():
                return
            exc = fut.exception()
            timing.stamp(state.session, "asr_late_delivered" if fell_back["on"] else "asr_late_dropped", utt=utt,
                         chars=None if exc else len(fut.result() or ""), error=str(exc)[:200] if exc else None)
            if hung is not None:
                _asr_back(state, hung, utt)
        work.add_done_callback(late)
    try:
        rec = await _recovery(state, loop)
    except Exception:  # noqa: BLE001 — told once in _recovery; the turn still lands, late
        fell_back["on"] = True
        if work is not None:
            return await asyncio.shield(work)
        return await loop.run_in_executor(None, (hung or state.recognizer).transcribe, samples)
    if state.asr_stalled_from is hung and hung is not None:   # (still stalled: the CPU one from here; else GPU back)
        state.recognizer = rec
    return await loop.run_in_executor(None, rec.transcribe, samples)


async def _recovery(state: TunnelState, loop: asyncio.AbstractEventLoop) -> Any:
    """The ONE recovery recognizer: built once per stall, off the event loop, by whichever turn asks first; every
    other turn waits for that same build (the pre-read: never one CPU model per queued turn). A build that fails is
    let go, so the next turn tries again rather than meeting the same failure forever, and is stamped
    (`asr_recovery_failed`) and told to the lead once per stall."""
    if state.asr_recovery is not None:
        return state.asr_recovery
    if state.asr_recovery_task is None:
        async def build() -> Any:
            try:
                rec = await loop.run_in_executor(None, _recovery_recognizer, state)
            except Exception as exc:
                state.asr_recovery_task = None
                if not state.asr_recovery_failed:
                    state.asr_recovery_failed = True
                    timing.stamp(state.session, "asr_recovery_failed", error=str(exc)[:300])
                    state.fail("asr_stall", f"the CPU recovery recognizer would not load: {exc}")
                raise
            state.asr_recovery = rec
            return rec
        state.asr_recovery_task = asyncio.ensure_future(build())
    return await asyncio.shield(state.asr_recovery_task)


def _asr_back(state: TunnelState, hung: Any, utt: Any) -> None:
    """The hung call returned: its recognizer goes back in (`asr_recovered`), once per stall, and the CPU one is let go.
    ONLY ONCE ITS LOCK IS FREE: a piece queued on that lock before the stall still runs there first, and swapping back
    under it would only hang the next turn behind it (the pre-read). Busy: looked at again in half a second."""
    if state.asr_stalled_from is not hung:
        return
    lock = getattr(hung, "_lock", None)
    if lock is not None and lock.locked():
        asyncio.get_running_loop().call_later(0.5, _asr_back, state, hung, utt)
        return
    state.asr_stalled_from = None
    state.asr_stall = None
    state.recognizer = hung
    state.asr_recovery, state.asr_recovery_task, state.asr_recovery_failed = None, None, False
    if state.asr_stall_event is not None:
        state.asr_stall_event.clear()
    timing.stamp(state.session, "asr_recovered", utt=utt, provider=getattr(hung, "provider_effective", None))


def _latest_preview(state: Any) -> str | None:
    """The latest preview text of the utterance in flight, for the segmenter's hold rule
    (config.TURN_HOLD_WORDS); None when the preview belongs to another utterance (the turn before, still
    logging) or there is none yet."""
    if getattr(state, "partial_utt", None) != state.buffer.utterance_id:
        return None
    return getattr(state, "partial_text", "") or None


def _close_stamp(buffer: Any) -> dict[str, Any]:
    """utterance_end's fields for how the utterance closed: each turn-model ask (kind, silence so far, probability,
    verdict; an early ask also the preview it read and any hold), the trailing silence at the close, and the hold
    standing at the close. On utterance_end, which EVERY closed utterance gets, not turn_logged: an utterance that
    decoded empty or that the voice gate dropped logs no turn, and those are the dropped speech this is for."""
    c = getattr(buffer, "last_close", None)
    if not c:
        return {}
    return {"turn_asks": c.get("asks") or [], "trailing_silence_ms": c.get("trailing_silence_ms"),
            "early_held_for": c.get("held_for")}


def _stamp_empty_pieces(state: TunnelState, pieces: _Pieces | None, turn_id: Any, text: str) -> None:
    """Stamp `asr_piece_empty` for each long piece of this turn that decoded to nothing: the turn id (None when the
    whole turn came back empty, so no turn was logged), where the piece starts in the turn's audio and how long it is,
    and how many words the turn kept. No audio is kept (vela: his voice past a restart is the
    turn-audio store's privacy call), so a replay pairs this with `<session>.turn-audio/<turn id>.wav` when that
    store is on. A turn dropped before it is logged (muted, an echo) stamps nothing."""
    if pieces is None or not pieces.empties:
        return
    sr = state.buffer.sr
    words = len((text or "").split())
    for start, samples in pieces.empties:
        timing.stamp(state.session, "asr_piece_empty", turn=turn_id,
                     start_s=round(max(0, start - pieces.cut) / sr, 2), audio_s=round(samples / sr, 2),
                     words=words)


def _shadow_busy(state: TunnelState) -> str | None:
    """Why a shadow re-decode may not start now, or None when it may: he is talking or a turn of his is between its
    close and the log (in any session: they share the recognizer), a piece is decoding, or a stall is on ("stall":
    the shadow is dropped, never run on the recovery recognizer). The model lock itself is taken without waiting
    (Recognizer.try_transcribe_whole), so a decode already running is never queued behind."""
    if state.asr_stalled_from is not None:
        return "stall"
    b = state.buffer
    if getattr(b, "speech_active", False) or getattr(b, "utterance_open", False):
        return "talking"
    sessions = getattr(state.hub, "sessions", None) or {state.session: state}
    for st in list(sessions.values()) or [state]:
        if int(getattr(st, "speech_pending", 0) or 0) > 0:
            return "turn"
        task = getattr(getattr(st, "pieces", None), "task", None)
        if task is not None and not task.done():
            return "piece"
    return None


def _shadow_redecode(state: TunnelState, pieces: _Pieces | None, turn_id: Any, text: str, samples,
                     loop: asyncio.AbstractEventLoop) -> asyncio.Task | None:
    """THE SHADOW RE-DECODE: a logged turn that had an empty piece of ASR_EMPTY_PIECE_STAMP_S or more is decoded again
    WHOLE, after it is handed on, and `asr_shadow` stamps the word counts, the pieces' text against the whole decode's.
    No text and no audio kept. It answers whether the whole-turn fallback (692b863, which would cost him about a second
    on one turn in 23, by the timing logs) would ever find words the pieces lost.

    🔴 NEVER ON HIS PATH. Scheduled, never awaited. It starts only once `_shadow_busy` is clear (his turn handed on,
    nobody talking, no piece or turn decoding), takes the model lock only if it is free, and yields to a live decode by
    waiting again rather than queueing. What remains: a decode already in flight holds the lock for its own length
    (median ~1 s on these turns), so a piece or turn that closes inside that second waits for it. Past
    ASR_SHADOW_WAIT_S of busy it gives up (skipped "busy"); a stall drops it (skipped "stall")."""
    if (pieces is None or not pieces.empties or samples is None or turn_id is None
            or not config.asr_shadow()):
        return None
    audio = np.array(samples, dtype=np.float32, copy=True)
    pieces_words = len((text or "").split())
    empties = len(pieces.empties)
    audio_s = round(audio.size / state.buffer.sr, 2)

    async def run() -> None:
        t_wait = time.monotonic()
        try:
            while True:
                why = _shadow_busy(state)
                if why == "stall" or (why and time.monotonic() - t_wait > config.ASR_SHADOW_WAIT_S):
                    timing.stamp(state.session, "asr_shadow", turn=turn_id, skipped="stall" if why == "stall"
                                 else "busy", audio_s=audio_s, empties=empties, pieces_words=pieces_words)
                    return
                if why is None:
                    rec = state.recognizer
                    try_whole = getattr(rec, "try_transcribe_whole", None)
                    if try_whole is None:
                        return
                    t0 = time.monotonic()
                    whole = await loop.run_in_executor(None, try_whole, audio)
                    if whole is not None:
                        timing.stamp(state.session, "asr_shadow", turn=turn_id, audio_s=audio_s, empties=empties,
                                     pieces_words=pieces_words, whole_words=len(whole.split()),
                                     decode_ms=round((time.monotonic() - t0) * 1000),
                                     waited_ms=round((t0 - t_wait) * 1000))
                        return
                    # (the lock was taken between the check and the try: a live decode won, so look again)
                await asyncio.sleep(config.ASR_SHADOW_POLL_S)
        except Exception as exc:  # noqa: BLE001 — data, never a broken turn
            # (its own subsystem: a shadow's failure never stands in for the live recognizer's error)
            state.fail("asr_shadow", f"shadow re-decode: {exc}")

    # (held until it ends: the loop keeps only a weak reference to a task, so a shadow waiting up to
    # ASR_SHADOW_WAIT_S for the model could be collected mid-wait)
    task = loop.create_task(run())
    _SHADOWS.add(task)
    task.add_done_callback(_SHADOWS.discard)
    return task


_SHADOWS: set = set()


def _second_pass(state: TunnelState, turn: dict, wav: str, closed_at: float, preview: str | None, final: str,
                 final_s: float, audio_s: float) -> None:
    """Hand a logged turn of his, its audio kept, to the second pass in shadow (second_pass.py), when one is running.
    Never awaited, and a shadow that breaks never costs him the turn."""
    listener = state.hub.second_pass
    if listener is None:
        return
    try:
        listener.submit(second_pass.Job(turn=turn["id"], wav=wav, closed_at=closed_at, preview=preview, final=final,
                                        recorded=turn.get("text") or "", final_s=final_s, audio_s=round(audio_s, 2),
                                        session=state.session, held=bool(turn.get("held"))))
    except Exception as exc:  # noqa: BLE001 — data, never a broken turn
        state.fail("second_pass", f"second pass: {exc}")


def _second_pass_log(session: str, row: dict) -> None:
    second_pass.append(os.path.join(config.session_dir(), session + second_pass.LOG), row)


async def _start_second_pass(app: web.Application) -> None:
    """The second pass's worker, its model loaded once here. Only on a real serve, and only in shadow."""
    if app.get("port") is None or config.second_pass() != "shadow":
        return
    state: TunnelState = app["state"]
    python = config.second_pass_python()
    if not python:
        state.fail("second_pass", "the second pass needs COMMAND_BRIDGE_SECOND_PASS_PYTHON, a Python with torch")
        return

    def fixed(text: str) -> str:
        return corrections.apply(text, corrections.cached(config.corrections_file()), up=_live_agents(state)[0])[0]

    it = second_pass.SecondPass([python, second_pass.WORKER, "--device", config.second_pass_device()],
                                log=lambda row: _second_pass_log(row["session"], row),
                                fail=lambda why: state.fail("second_pass", why), fix=fixed)
    it.start()
    state.hub.second_pass = it


async def _start_final_2b(app: web.Application) -> None:
    """COHERE 2B WRITES HIS TURNS (COMMAND_BRIDGE_FINAL_ASR=cohere-2b): its worker, loaded once here, only on a real
    serve. Parakeet is already on the CPU (config.asr_provider), so it never took the GPU 2B needs. Refused, with
    parakeet writing his turns as before, when there is no Python for it or too little free GPU memory.
    COMMAND_BRIDGE_FINAL_ASR=cohere-nano starts Nano on the CPU through the same reader, with no GPU check."""
    engine = config.final_asr()
    if app.get("port") is None or not config.cohere_final():
        return
    state: TunnelState = app["state"]
    python = config.cohere_2b_python()
    if not python:
        state.fail("final_asr", f"{engine} needs COMMAND_BRIDGE_COHERE_2B_PYTHON, a Python with torch and transformers"
                                + (" and bitsandbytes" if engine == "cohere-2b" else ""))
        return
    if engine == "cohere-2b":            # Nano runs on the CPU: no GPU memory to check
        free = await asyncio.get_running_loop().run_in_executor(None, _gpu_free_mib)
        if free is not None and free < config.FINAL_2B_VRAM_MIN_MIB:
            state.fail("final_asr", f"cohere-2b not loaded: {free} MiB free on the GPU, it needs "
                                    f"{config.FINAL_2B_VRAM_MIN_MIB}; parakeet writes his turns")
            return
    it = final_asr.FinalReader(final_asr.worker_argv(python, engine), fail=lambda why: state.fail("final_asr", why),
                               engine=engine)
    it.start()
    state.hub.final_2b = it


async def _stop_final_2b(app: web.Application) -> None:
    it = app["state"].hub.final_2b
    if it is not None:
        await it.stop()


async def _stop_second_pass(app: web.Application) -> None:
    it = app["state"].hub.second_pass
    if it is not None:
        await it.stop()


def _capture_stamp(samples, opened: dict) -> dict:
    """`voice_scored`'s capture facts: of the slice the voiceprint SCORED (voiceprint.scored_slice, the window with the most
    voiced frames when COMMAND_BRIDGE_VOICEPRINT_MAX_S is set), with `scored_s`, the whole turn's too when that
    slice is shorter (`whole_turn`), and how the utterance closed and held up (`_closed_turn`). Numbers only."""
    scored = voiceprint.scored_slice(samples)
    out: dict = {**(voiceprint.capture_facts(scored) or {}), "scored_s": round(len(scored) / config.TARGET_SR, 2)}
    if len(scored) < len(samples):
        out["whole_turn"] = voiceprint.capture_facts(samples)
    return {**out, **opened.get("capture", {})}


def _note_frame_gap(state: TunnelState, now: float) -> None:
    """Keep the largest gap between two frames while an utterance is open (`utt_frame_gap_max`). A gap before it
    opens is silence between turns, not a stall, and is not counted."""
    if getattr(state.buffer, "utterance_open", False) and state.last_audio_at:
        state.utt_frame_gap_max = max(state.utt_frame_gap_max, now - state.last_audio_at)


def _close_utterance(state: TunnelState) -> tuple[Any, Any] | None:
    """End the utterance in flight, synchronously: -> what `_emit_closed` turns into a turn, or None."""
    quiet = round(time.monotonic() - state.last_audio_at, 2) if state.last_audio_at else None
    utterance_before = state.buffer.utterance_id
    completed = state.buffer.flush()
    # A FLUSH, NOT THE SEGMENTER, and how long the page had been quiet (a turn cut off mid-sentence and stale-closed
    # had a voice score that said nothing about that). Taken by `_closed_turn`. ONLY WHEN IT
    # CLOSED SOMETHING: a mute or a switch with nothing open left it set, and the next clean turn
    # read "flush" with an old quiet time, poisoning the very data the veto ruling needs.
    if completed is not None:
        state.utt_closed_by = {"closed": "flush", "frames_quiet_s": quiet}
        state.closed_buf_utt = utterance_before
    state.voice_check.reset()
    pieces = _take_pieces(state, utterance_before)
    if completed is not None:
        state.last_heard_at = time.time()    # the recognizer recycle waits a quiet window after this
    return (completed, pieces) if completed is not None else None


def _closing_preview(state: Any, buf_utt: Any) -> str | None:
    """The last preview he saw of the utterance `buf_utt`, or None: no preview of it (a short turn, previews off),
    or the preview on screen belongs to another utterance."""
    if buf_utt is None or getattr(state, "partial_utt", None) != buf_utt:
        return None
    return getattr(state, "partial_text", "") or None


def _spoken_at(buffer: Any, now: float) -> tuple[float, float] | None:
    """(when he began, for how many seconds) for the utterance that closed at `now`, on the wall clock. The turn's own
    `wall` can't say: it is stamped when the turn is logged, after the closing silence and the transcription."""
    ago = getattr(buffer, "last_voice", None)
    return (now - ago[0], max(0.0, ago[0] - ago[1])) if ago else None


def _closed_turn(state: TunnelState) -> dict:
    """What `_emit` needs to know about the utterance that just closed, taken AT the close and the slots cleared.

    A closed turn now waits in the session's queue (`_queue_turn`) before `_emit` runs, so the next utterance's first
    edge, from any socket, can come first and overwrite these slots. Where he spoke it from (`utterance_via`), which
    socket opened it, and the mic's profile and device the voiceprint scores it against, are this utterance's own."""
    # The turn's id, carried by every timing stamp made for it (`timing.CURRENT_UTT`), so two overlapping turns read
    # as two exchanges in `command-bridge timing`.
    state.utt_seq = getattr(state, "utt_seq", 0) + 1                # unique across restarts too: timing.turn_id
    opened = {"via": getattr(state, "utterance_via", None),
              "socket": getattr(state, "utterance_socket", None) or {"socket": None, "mic": None},
              "profile": getattr(state, "voice_profile", "other"),
              "device": getattr(state, "voice_device", None),
              "utt": timing.turn_id(state.utt_seq),
              "buf_utt": getattr(state, "closed_buf_utt", None),
              # the last preview he SAW of this utterance, taken now: a queued turn reaches _emit after the next
              # utterance may have started its own preview
              "preview": _closing_preview(state, getattr(state, "closed_buf_utt", None)),
              # A flush can come long after the last frame (a page gone quiet), and the audio counts back from that frame.
              "spoken": _spoken_at(state.buffer, time.time() - ((state.utt_closed_by or {}).get("frames_quiet_s") or 0.0)),
              # how the capture ended and held up, for `voice_scored`'s capture facts (no audio, numbers only)
              "capture": {**(state.utt_closed_by or {"closed": "segmenter"}),
                          "frame_gap_max_s": round(state.utt_frame_gap_max, 2)}}
    state.utt_closed_by, state.utt_frame_gap_max = None, 0.0
    state.closed_buf_utt = None
    state.utterance_via = None
    state.utterance_via_for = None
    state.utterance_socket = None
    return opened


def _queue_turn(state: TunnelState, completed: Any, loop: asyncio.AbstractEventLoop, pieces: _Pieces | None,
                opened: dict, noise: bool = False) -> asyncio.Future:
    """Hand a closed utterance to the ONE turn worker and return at once; the future settles when it is in the log (or
    was dropped).

    🔴 THE TURN CARRIES ITS SESSION. The queue and its worker are the hub's, one for every session, so a worker that
    kept the session it was started with logged every turn after a switch in the one he had left.

    🔴 NO SOCKET READER EVER WAITS ON A TRANSCRIPTION (mizar's cold live run on 11c8556: 10 lines,
    17 turns). `_on_audio` used to await `_emit` inside the reader, so while page A's reader waited on its turn's ASR,
    page B's reader drained its backlog far faster than real time and got about a line ahead in audio time; the floor
    then went by arrival order and every copy became a turn. ONE worker, so turns still reach the log in
    the order they closed. The caller has already raised `speech_pending` (and `noise_pending` when `noise`): the turn
    counts as speech from its close until the worker has logged it."""
    q = getattr(state, "turn_queue", None)
    worker = getattr(state, "turn_worker", None)
    if q is None or worker is None or worker.done():
        # A new worker gets a new queue: an asyncio.Queue belongs to the loop that first waited on it, and a worker
        # is only ever gone because its loop went. Anything still queued moves across, so no turn is lost even then.
        fresh: asyncio.Queue = asyncio.Queue()
        while q is not None and not q.empty():
            fresh.put_nowait(q.get_nowait())
        q = state.turn_queue = fresh
        state.turn_worker = loop.create_task(_turn_worker(q, loop))
    # THE EXCHANGE STARTS AT THE CLOSE: `utterance_end` is the clock the user experiences,
    # so it is stamped here, not when the worker reaches the turn, and the wait in the queue shows as its own step
    # (`turn_started`, in `_emit`) instead of vanishing from his measured latency.
    timing.stamp(state.session, "utterance_end", audio_s=round(completed[2] - completed[1], 2), utt=opened["utt"],
                 buf_utt=opened.get("buf_utt"), **opened["socket"], **_close_stamp(state.buffer))
    opened["queued_at"] = time.monotonic()
    done: asyncio.Future = loop.create_future()
    q.put_nowait((state, completed, pieces, opened, noise, done))
    return done


async def _turn_worker(q: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> None:
    while True:
        state, completed, pieces, opened, noise, done = await q.get()
        try:
            await _emit(state, completed, loop, pieces, opened=opened)
        except Exception as exc:  # noqa: BLE001 — one turn failing never stops the next from being logged
            state.fail("asr", f"turn: {exc}")
        finally:
            state.speech_pending = max(0, state.speech_pending - 1)
            state.noise_pending = max(0, state.noise_pending - int(noise))
            # His turn has ended, and only now: `speech_pending` counted it as speech until the line above.
            try:
                await _release_live_hold(state, "turn_end")
            finally:
                if not done.done():
                    done.set_result(None)
                q.task_done()


async def _turns_settled(state: TunnelState) -> None:
    """Every closed turn, of any session, is in its log (or dropped)."""
    q = getattr(state, "turn_queue", None)
    if q is not None:
        await q.join()
    held = _take_held(state) if getattr(state, "held_turn", None) is not None else None
    if held is not None:
        await _log_turn(held.state, asyncio.get_running_loop(), held.parts)


async def _emit_closed(state: TunnelState, closed: tuple[Any, Any], loop: asyncio.AbstractEventLoop) -> None:
    # Same accounting as the ingest path: a flush is a close, and its turn is pending until
    # it is in the log. This is the path a mute, an orb tap or a dropped socket takes, which
    # is exactly when an agent is most likely to be asking whether he has finished.
    # Through the same queue, so it never overtakes a turn that closed before it, and awaited, so a caller that
    # flushes (a dropped socket, a stop) still returns only once these words are in the log.
    state.speech_pending += 1
    await _queue_turn(state, closed[0], loop, closed[1], _closed_turn(state))


async def _flush(state: TunnelState, loop: asyncio.AbstractEventLoop) -> None:
    closed = _close_utterance(state)
    if closed:
        await _emit_closed(state, closed, loop)


def _close_open_utterances(states: list[TunnelState]) -> list[tuple[TunnelState, tuple[Any, Any]]]:
    """Close every open utterance with speech in it, synchronously, for a process about to go down.

    🔴 A GRACEFUL STOP NEVER DROPS HIS OPEN WORDS (2026-11-07). His page can stop sending mid-utterance with
    the socket alive (a wedged or backgrounded tab): `frames_stale` then reads him as stopped, the wait lets
    go, nothing is pending, and on Windows the stop's `os.kill(SIGTERM)` is TerminateProcess, so the
    socket's `finally: _flush` never runs. magnus: *"a graceful restart must never drop his open words."*

    The SAME close a dropped socket does, so nothing is logged that his stopping wouldn't have logged: a mute
    has already discarded the buffer, a closed channel already flushed it and drops every frame since, and
    what the close hands on goes through `_emit` like any turn (noise ASR hears nothing in stays unlogged;
    unaddressed stays unaddressed). The guards say it again rather than trust that.

    ⚠ PASS THE ACTIVE SESSION (`_active`). The segmenter is the hub's, one for every session, so the open
    utterance is the one the page's session is hearing, and the state passed is where the turn is logged:
    handing it every hosted session logged his words in whichever came first."""
    out = []
    for st in states:
        if st.muted or not st.channel_open or not getattr(st.buffer, "utterance_open", False):
            continue
        closed = _close_utterance(st)
        if closed:
            out.append((st, closed))
    return out


async def _log_closed(closed: list[tuple[TunnelState, tuple[Any, Any]]]) -> None:
    """Transcribe and log what `_close_open_utterances` closed. Never raises: the stop goes ahead."""
    loop = asyncio.get_running_loop()
    for st, c in closed:
        try:
            await _emit_closed(st, c, loop)
        except Exception as exc:
            st.fail("transport", f"flush on shutdown failed: {exc}")


def _flushed(closed: list[tuple[TunnelState, tuple[Any, Any]]]) -> list[dict[str, Any]]:
    """What a stop's reply and its timing stamp say it closed: the session and how much audio."""
    return [{"session": st.session, "audio_s": round(float(c[0][2]) - float(c[0][1]), 2)} for st, c in closed]


async def _flush_on_shutdown(app: web.Application) -> None:
    """aiohttp's graceful shutdown (SIGINT, and SIGTERM where it is a signal): the same close, before the
    sockets are torn down. A graceful `/shutdown` has already emptied the buffers, so this finds nothing."""
    base: TunnelState = app["state"]
    closed = _close_open_utterances([_active(base)])
    for entry in _flushed(closed):
        timing.stamp(entry["session"], "shutdown_flushed", how="signal", audio_s=entry["audio_s"])
    await _log_closed(closed)
    hub = getattr(base, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [base]):
        if (held := _take_held(st)) is not None:
            await _log_held(asyncio.get_running_loop(), held)


async def _close_sockets_on_shutdown(app: web.Application) -> None:
    """CLOSE EVERY PAGE'S SOCKET, or a graceful shutdown waits on it. On Linux and macOS the
    `/shutdown`'s SIGTERM is a signal aiohttp catches: it stops accepting, then waits up to its 60 s
    `shutdown_timeout` for open handlers, and a `/ws` handler only returns when its page goes. So a stop
    with his page open hung a minute (the release CI's restart test, 30 s, timed out on both). Windows
    never showed it: SIGTERM there is TerminateProcess, no graceful path at all. GOING_AWAY is the code a
    page reads as "the server is leaving", the same as a restart's drop."""
    base: TunnelState = app["state"]
    hub = getattr(base, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [base]):
        for ws in list(st.clients):
            try:
                await ws.close(code=WSCloseCode.GOING_AWAY, message=b"server shutting down")
            except Exception:          # noqa: BLE001 — one dead socket must not keep the rest open
                pass


async def _end_canvas_streams_on_shutdown(app: web.Application) -> None:
    """END HIS PAGE'S CANVAS STREAMS TOO, for the same 60 s as the sockets above (mizar, vela): each
    page holds `/events` open, and that handler loops on keep-alives until the browser goes."""
    from .canvas import aio as canvas_aio
    canvas_aio.end_streams()


async def _end_long_requests_on_shutdown(app: web.Application) -> None:
    """END THE REQUESTS THAT ONLY END WHEN THE OTHER SIDE GOES, for the same reason as the sockets and streams above:
    each waiting agent's `/status/stream` (`/shutdown` ended them already; a bare SIGTERM comes straight here), the
    colony's event stream through `/tni/` or a colony that hasn't answered, and the phone's `/notify/wait`, up to its
    50 s. The poll is woken, so the phone gets its usual empty answer and asks again; the colony's have nothing to say,
    so they are cancelled. A new handler that can outlive a few seconds belongs here; one that is forgotten costs
    `config.STOP_REQUEST_WAIT_S`."""
    base: TunnelState = app["state"]
    hub = getattr(base, "hub", None)
    for st in (list(hub.sessions.values()) if hub is not None else [base]):
        _end_status_streams(st)
    for session in list(_NOTICE_WAKE):
        _NOTICE_WAKE.pop(session).set()
    for task in list(app["long_requests"]):
        task.cancel()


async def _close_stale_utterances(app: web.Application) -> None:
    """🔴 `finished` MEANS HIS WORDS ARE LOGGED (2026-11-07). His page can stop sending mid-sentence with the
    socket alive (a wedged or backgrounded tab), and `frames_stale` then stops counting the open utterance
    so a dead page can't hang a wait. But nothing closed it, so `watch --reply` answered `finished: true`
    with his sentence unlogged and `say` spoke over it. So the server closes it itself, after the silence
    that would have closed it had frames kept coming, with the close the mute, switch and shutdown use (the
    same privacy: muted and channel-closed are never closed, noise goes through ASR like any turn), and
    before `frames_stale` stops counting it (config.STALE_CLOSE_MARGIN_S). `finished` and his turn then
    arrive together, and a dead page still releases every wait."""
    base: TunnelState = app["state"]
    while True:
        await asyncio.sleep(config.STALE_CLOSE_TICK_S)
        try:
            here = _active(base)
            if not here.frames_stopped_mid_sentence():
                continue
            closed = _close_open_utterances([here])
            for entry in _flushed(closed):
                timing.stamp(entry["session"], "stale_closed", audio_s=entry["audio_s"])
            if closed:
                asyncio.ensure_future(_log_closed(closed))
        except Exception as exc:          # noqa: BLE001 — a bad pass must not end the loop
            base.fail("transport", f"closing a stale utterance failed: {exc}")


async def _start_stale_closer(app: web.Application) -> None:
    app["stale_closer"] = asyncio.create_task(_close_stale_utterances(app))


async def _stop_stale_closer(app: web.Application) -> None:
    task = app.get("stale_closer")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _keep_audio(session: str, folder: str, name: str, samples: Any, keep: int, days: float) -> str | None:
    """Save `samples` as `sessions/<session>.<folder>/<name>.wav` and prune that store to the newest `keep`,
    none older than `days`. Returns the path, or None. Never raises: keeping audio must not be able to break
    a turn."""
    try:
        d = os.path.join(config.session_dir(), f"{session}.{folder}")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name + ".wav")
        pcm = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(config.TARGET_SR)
            w.writeframes((pcm * 32767).astype("<i2").tobytes())
        _prune_audio(d, keep, days)
        return path
    except Exception:
        return None


def _prune_audio(d: str, keep: int, days: float) -> int:
    """Drop all but the newest `keep` WAVs in `d`, and any older than `days`. Returns how many went."""
    cutoff = time.time() - days * 86400
    files = sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".wav")), key=os.path.getmtime)
    gone = files[:-keep] + [f for f in files[-keep:] if os.path.getmtime(f) < cutoff]
    for f in gone:
        os.remove(f)
    return len(gone)


def _his_turn(turn: dict, guest_speaker: Any, scored: bool, speaker: str | None, similarity: float) -> bool:
    """Is this turn HIS, for keeping its audio? Addressed, not a guest's (spec 042: an unknown voice on a guest lane is
    admitted and tagged, and is not him), and the voice not a stranger's: unscored (no print, or too short to score),
    or its closest match is him above STRANGER_MAX. The rule his voiceprint learns by, so a stranger saying a wake
    phrase, which wins attention for anyone, is not kept as his voice. A wider "accepted or not needed" verdict would
    keep that stranger, since a wake phrase needs no voice; AUTO_THRESHOLD would drop his own short turns, which are
    the mishearings this store is for."""
    if not turn.get("addressed") or guest_speaker:
        return False
    return not scored or (speaker == config.owner_name() and similarity > voiceprint.STRANGER_MAX)


def _second_pass_upkeep() -> None:
    """The second pass's rows past TURN_AUDIO_DAYS, gone from every log, sheet and replay and the Cohere shadow's log; what went,
    and what could not, stamped with its session. Never raises: his audio's own pruning comes after it."""
    try:
        gone, failed = second_pass.prune(config.session_dir(), config.TURN_AUDIO_DAYS)
        for session, kind, rows in gone:
            timing.stamp(session, "second_pass_pruned", file=kind, rows=rows)
        for session, kind, why in failed:
            timing.stamp(session, "second_pass_prune_failed", file=kind, error=why)
    except FileNotFoundError:                             # no sessions folder yet
        return
    except Exception as exc:  # noqa: BLE001 — said, and tried again next time
        timing.stamp("main", "second_pass_prune_failed", file="folder", error=str(exc)[:200])


def _turn_audio_upkeep(prune: bool) -> int:
    """Every session's turn-audio store: switched off, deleted whole; on, and `prune`, past its days. Returns how many
    clips went; each deletion is stamped with its session and why. On a `prune`, the second pass's rows of the same
    turns go past the same days, whether or not his audio is being kept. Never raises."""
    gone_total = 0
    if prune:
        _second_pass_upkeep()
    try:
        root = config.session_dir()
        keep = config.keep_turn_audio()
        stores = [n for n in os.listdir(root) if n.endswith(".turn-audio") and os.path.isdir(os.path.join(root, n))]
    except Exception:
        return 0
    for name in stores:
        d = os.path.join(root, name)
        try:
            if not keep:
                gone = sum(1 for f in os.listdir(d) if f.endswith(".wav"))
                shutil.rmtree(d)
            elif prune:
                gone = _prune_audio(d, config.TURN_AUDIO_KEEP, config.TURN_AUDIO_DAYS)
            else:
                continue
        except Exception:
            continue
        if gone:
            timing.stamp(name[: -len(".turn-audio")], "turn_audio_deleted", clips=gone,
                         why="switched off" if not keep else f"past {config.TURN_AUDIO_DAYS:g} days")
        gone_total += gone
    return gone_total


async def _turn_audio_upkeep_loop(app: web.Application) -> None:
    """From start, then every TURN_AUDIO_UPKEEP_S: delete the stores when keeping is off, and prune them past their
    days every TURN_AUDIO_PRUNE_S. Off the loop; a failure is logged and the next pass tries again."""
    loop = asyncio.get_running_loop()
    pruned_at: float | None = None
    while True:
        now = time.monotonic()
        prune = pruned_at is None or now - pruned_at >= config.TURN_AUDIO_PRUNE_S
        if prune:
            pruned_at = now
        try:
            await loop.run_in_executor(None, _turn_audio_upkeep, prune)
        except Exception as exc:                     # noqa: BLE001 — upkeep must not end
            app["state"].fail("turn_audio", f"turn audio upkeep failed: {exc}")
        await asyncio.sleep(config.TURN_AUDIO_UPKEEP_S)


async def _start_turn_audio_upkeep(app: web.Application) -> None:
    app["turn_audio_upkeep"] = asyncio.create_task(_turn_audio_upkeep_loop(app))


async def _stop_turn_audio_upkeep(app: web.Application) -> None:
    task = app.get("turn_audio_upkeep")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _keep_empty_audio(session: str, samples: Any) -> str | None:
    """Save an utterance ASR returned empty (config.EMPTY_AUDIO_KEEP / _DAYS), named by when it was heard."""
    name = time.strftime("%Y-%m-%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    return _keep_audio(session, "empty", name, samples, config.EMPTY_AUDIO_KEEP, config.EMPTY_AUDIO_DAYS)


def _keep_turn_audio(session: str, turn_id: Any, samples: Any) -> str | None:
    """Save an addressed turn's audio under its turn id (config.TURN_AUDIO_KEEP / _DAYS), so a mishearing he
    corrects can be replayed against what he meant (lyra, 2026-11-12). Only when keep_turn_audio() is on."""
    return _keep_audio(session, "turn-audio", str(turn_id), samples, config.TURN_AUDIO_KEEP, config.TURN_AUDIO_DAYS)


def _voice_names(state: TunnelState) -> list[str]:
    """Who a voice command can be said to: the lanes, and the wake name."""
    return [*state.lanes.names, config.wake_name()]


def _apply_mute(state: TunnelState, value: bool) -> None:
    """The ONE place the mute changes (page, voice or CLI): set it, persist it, and on a mute DISCARD
    whatever is still in flight.

    🔴 Nothing after the mute is kept. His own tap closes the utterance first (`_on_control`, 2026-10-30), so
    the words BEFORE it survive; words in flight may be someone else's, so a mute by CLI or voice
    still drops them. A mute means: stop hearing, now. Persisted under the
    hub's home session, the one the hub restores from at start, so a restart never comes back unmuted."""
    state.muted = bool(value)
    store.write_muted(state.hub.home, state.muted)
    if state.muted:
        state.buffer.discard()
        state.voice_check.reset()
        state.pieces = _Pieces()
        state.user_speaking = False
        state.barge_open = False    # what he said is discarded, so no turn will close the barge; unmute may release
        state.mute_buffer = None   # a fresh segmenter for the unmute phrase


async def _set_mute(state: TunnelState, value: bool, how: str, lane: str | None = None) -> None:
    """One place a mute changes outside the page's own switch (voice or CLI): set, broadcast, and stamp
    the command event. Only the event is kept, never what was said around it."""
    _apply_mute(state, value)
    await _broadcast_json(state, {"type": "muted", "value": state.muted})
    timing.stamp(state.session, "voice_mute" if how == "voice" else "cli_mute",
                 muted=state.muted, lane=lane)
    if not state.muted:
        await _release_live_hold(state, "unmute")


async def _listen_for_unmute(state: TunnelState, samples, loop: asyncio.AbstractEventLoop) -> None:
    """While muted, hear ONLY 'hey <lane> unmute' (spec 064).

    The muted audio goes to a segmenter of its own. When an utterance ends:
    - with more than MUTE_CMD_MAX_S of speech, longer than the phrase takes to say, it is dropped and the
      recogniser never runs, so a side conversation is never recognised at all;
    - otherwise it is recognised in memory and matched against the WHOLE phrase. A match unmutes; anything
      else is dropped on the spot. Neither the audio nor the words go anywhere.

    A miss is stamped with its length and which parts of the phrase were there, never the words, because
    the log couldn't say why he failed to unmute (JJ).
    """
    buf = getattr(state, "mute_buffer", None)
    if buf is None:
        buf = state.mute_buffer = asr_mod.UtteranceBuffer(turn_detector=None)
    completed = buf.feed(samples)
    if completed is None:
        return
    audio = completed[0]
    speech_s = round(buf.last_speech_s, 2)
    if audio is None or buf.last_speech_s > config.MUTE_CMD_MAX_S:
        timing.stamp(state.session, "voice_unmute_missed", reason="too_long", speech_s=speech_s)
        return
    try:
        text = await loop.run_in_executor(None, state.recognizer.transcribe, audio)
    except Exception as exc:      # a failed match must never break the mute
        state.fail("voice_mute", type(exc).__name__)
        return
    names = _voice_names(state)
    lane = voice_mute.unmute_target(text or "", names)
    if not lane:
        timing.stamp(state.session, "voice_unmute_missed", reason="no_match", speech_s=speech_s,
                     **voice_mute.unmute_miss(text or "", names))
        return
    del text
    # ONLY HIS VOICE UNMUTES HIM, when his voiceprint is there to check (magnus, 17:10: "so a stranger
    # saying the phrase doesn't unmute him"). The same owner match and AUTO_THRESHOLD the turn gate uses.
    # With no voiceprint, the phrase alone does it, or he could never unmute by voice.
    if state.embedder.available:
        try:
            emb = await loop.run_in_executor(None, state.embedder.embed, audio)
            speaker, sim = voiceprint.match(emb)
        except Exception as exc:
            state.fail("voice_mute", type(exc).__name__)
            return
        if emb is not None and not (speaker == config.owner_name() and sim >= voiceprint.AUTO_THRESHOLD):
            timing.stamp(state.session, "voice_unmute_refused", reason="not his voice", lane=lane)
            return
    del audio
    await _set_mute(state, False, "voice", lane)


def _live_agents(state: TunnelState) -> tuple[list[str], float | None]:
    """The agents up NOW, for a lane correction, and the age in seconds of the pane list behind it (None: never read):
    his page's lanes AND every agent pane herdr last reported live. A worker under a lead has no lane on his page
    (mizar, on acceea3), and a REGISTRATION is not a live pane (mizar, on 3ed7420). Reads the cache only, never
    herdr, so it can't delay a turn (mizar, on f4b88ef); `_pane_refresh_loop` keeps the cache current.
    FAIL CLOSED: a list older than PANES_DROP_S adds no pane at all (mizar via vela, 17:19); his page's lanes are
    live sockets, not panes, so they still count."""
    names = {str(n).lower() for n in state.lanes.names}
    age: float | None = None
    try:
        from . import fleet as _fleet
        panes, age = _fleet.cached_agent_panes()
        if not _panes_dropped(age):
            names |= {str(label).lower() for label in panes}
    except Exception:  # noqa: BLE001 — no cache: page lanes only
        pass
    return sorted(names), age


def _panes_dropped(age: float | None) -> bool:
    """Is the cached pane list too old to count (PANES_DROP_S)? A list never read has no panes to drop."""
    return age is not None and age > config.PANES_DROP_S


def _stamp_withheld(state: TunnelState, raw_text: str, corrected: list[str], panes_age: float | None) -> None:
    """A dropped pane list kept his word; say which entries the stale list WOULD have fired, so a missed name is
    traceable to herdr being down rather than read as the map failing. Only runs while the list is dropped."""
    try:
        from . import fleet as _fleet
        panes, _ = _fleet.cached_agent_panes()
        stale_up = sorted({str(n).lower() for n in state.lanes.names} | {str(p).lower() for p in panes})
        _, would = corrections.apply(raw_text, corrections.cached(config.corrections_file()), up=stale_up)
        withheld = [i for i in would if i not in corrected]
        if withheld:
            timing.stamp(state.session, "correction_withheld", ids=withheld, panes_age_s=panes_age,
                         reason="pane list older than PANES_DROP_S")
    except Exception:  # noqa: BLE001 — a stamp never costs him a turn
        pass


async def _pane_refresh_loop(interval_s: float) -> None:
    """Refresh herdr's pane list on its own clock, off the event loop, so a turn never waits on herdr (mizar on
    f4b88ef). A failure is recorded with its time and the last good list kept (fleet.herdr_panes)."""
    from . import fleet as _fleet
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(None, _fleet.herdr_panes)
        except Exception:  # noqa: BLE001 — the next tick tries again
            pass
        await asyncio.sleep(interval_s)


async def _start_pane_refresh(app: web.Application) -> None:
    """Only on a real serve (run() sets the port): a test that builds the app never starts herdr."""
    if app.get("port") is None:
        return
    app["pane_refresh_task"] = asyncio.create_task(_pane_refresh_loop(config.PANES_REFRESH_S))


async def _stop_pane_refresh(app: web.Application) -> None:
    task = app.get("pane_refresh_task")
    if task:
        task.cancel()


def _reopen_on_reply(state: TunnelState, t_start: float, began_at: float) -> None:
    """Reopen the wake gate's window from the end of the last agent clip that played through to him.

    WHY: with the window running only from the end of HIS last heard turn, his quick answer to an agent's clip
    ("Ladle it out.", "Bread too.") usually landed after it had closed, where a turn with no wake phrase
    needs the voiceprint at AUTO_THRESHOLD (0.50) — and a one- or two-word clip scores 0.33-0.50, so he had to repeat
    it with the wake phrase. Reopened here, the reply is judged by the stranger veto (WINDOW_STRANGER_MAX, 0.20) as any
    mid-conversation turn is. The measurements are in the commit that added this.

    The receipt is wall clock and the gate runs on audio time, so the gap — clip end to his first syllable, `began_at`
    — is carried across: the anchor sits that far before `t_start`. A turn he began over the clip's tail has a gap of
    0. Never shortens a window already open. The risk JJ took on: a guest answering right after the clip and scoring
    above 0.20 is taken as him.
    """
    ended = state.reply_window_from
    if ended is None:
        return
    anchor = t_start - max(0.0, began_at - ended)
    current = state.wake.window_anchor
    if current is None or anchor > current:
        state.wake.mark_addressed(anchor)


async def _emit(state: TunnelState, completed, loop: asyncio.AbstractEventLoop,
                pieces: _Pieces | None = None, opened: dict | None = None) -> None:
    """Transcribe a completed utterance, gate it, log it, and tell the client. `opened` is what `_closed_turn` took
    at the close; a caller that emits straight away may leave it out and it is taken here, before the first await.
    Every timing stamp made for this turn carries its id (`timing.CURRENT_UTT`)."""
    if opened is None:
        opened = _closed_turn(state)
    token = timing.CURRENT_UTT.set(opened.get("utt"))
    try:
        await _emit_turn(state, completed, loop, pieces, opened)
    finally:
        timing.CURRENT_UTT.reset(token)


async def _emit_turn(state: TunnelState, completed, loop: asyncio.AbstractEventLoop,
                     pieces: _Pieces | None, opened: dict) -> None:
    samples, t_start, t_end = completed
    # Where he spoke it from: the next utterance may open on another socket while this one waits or is transcribed,
    # and its edge would overwrite the slot (mizar, on 3d95a4b), so it is the close's snapshot.
    heard_via = opened["via"]
    opened_by = opened["socket"]
    # The clock the USER experiences starts the moment they stop talking, not when we finish
    # some internal step, so this is where the timing log begins an exchange. Which socket opened it rides along.
    # A queued turn had it stamped at its close (`_queue_turn`); here it says how long it waited for the worker.
    if "queued_at" in opened:
        timing.stamp(state.session, "turn_started",
                     waited_ms=round((time.monotonic() - opened["queued_at"]) * 1000), **opened_by)
    else:
        timing.stamp(state.session, "utterance_end", audio_s=round(t_end - t_start, 2), buf_utt=opened.get("buf_utt"),
                     **opened_by, **_close_stamp(state.buffer))
    # When he began, on the wall clock the played receipts use: the audio just arrived and runs
    # back (t_end - t_start) from here, 0.2 s preroll included, so this errs early. Taken BEFORE
    # ASR, which can take seconds. The echo guard needs it (echo.candidates `began`).
    began_at = time.time() - (t_end - t_start)
    # Announce each stage. The user cannot see any of this from outside, and an unexplained
    # pause is the difference between "it's working" and "it's broken" to someone waiting.
    #
    # 🔴 THE OWNER OF THIS WHOLE FLOW, RESOLVED ONCE (spec 016 FR1, TC2). At this instant nobody
    # knows which lane the utterance is for — that is precisely what ASR is about to reveal — so
    # the stage opens against the lane that is live, which is the only honest answer available.
    # What was wrong was re-asking the same question at the close: ASR returns "hey magnus", the
    # gate moves the conversation, and the `idle` lands on magnus while atlas keeps `transcribing`
    # forever. Reported 2026-08-25: *"if I am talking to you, I do see that the Atlas lane says
    # transcribing."* Holding the name is the entire fix.
    opener = state.lanes.current
    await _set_agent_state(state, "transcribing", opener)
    # A sound the instant transcription starts, so the gap after he stops speaking is audible as
    # "working on your words" rather than silence (JJ). This is the live lane by
    # construction — `opener` is the lane that had the floor when he spoke.
    # ⚠ BEHIND A TOGGLE since 2026-09-30 (COMMAND_BRIDGE_TRANSCRIBING_CUE). It fires on ANY sound
    # the endpointer closes — before ASR and the voiceprint have said whether it was him — so on a desk
    # mic its own chime, picked back up, closed another "utterance" and fired it again. JJ: *"that cue
    # sound when you hear me plays regardless of … you recognize me or just any sound … can we put it
    # behind a toggle and turn off that toggle?"*
    if config.transcribing_cue_enabled():
        await _push_cue(state, "transcribing", now=True)
    # ASR is CPU-bound; keep it off the event loop or audio ingest stalls. With pieces committed at
    # his pauses, only the tail is decoded here.
    closed_at = opened.get("queued_at", time.monotonic())
    text = await _transcribe_turn(state, samples, loop, pieces)
    parakeet_final = getattr(text, "parakeet", None)   # 2B wrote the turn: parakeet's reading, for its readings
    final_s = time.monotonic() - closed_at
    timing.stamp(state.session, "transcribed", chars=len(text or ""),
                 pieces=len(pieces.texts) if pieces is not None else 0)
    await _settle_barge_cut(state, bool(text), opened.get("queued_at", time.monotonic()))
    if not text:
        # No cue here: nothing was heard, and a sound would announce a turn that does not exist.
        await _set_agent_state(state, "idle", opener)
        state.partial_text = ""  # no turn supersedes the preview here; a refusal must not quote it later
        _stamp_empty_pieces(state, pieces, None, "")
        # BUT KEEP WHAT IT WAS (2026-10-28): the segmenter called it speech and ASR heard nothing, which
        # is the "it didn't pick up my words" case (10-27 10:52) — and it could not be replayed. Off the
        # event loop; capped and pruned; local under sessions/.
        if samples is not None:
            kept = await loop.run_in_executor(None, _keep_empty_audio, state.session, samples)
            if kept:
                timing.stamp(state.session, "empty_audio_kept", path=kept,
                             audio_s=round(t_end - t_start, 2))
        return  # silence or a hallucination artifact — never a turn (AC-1)

    # HIS MEASURED MISHEARINGS, CORRECTED HERE (corrections.py; vela 2026-11-15 14:30): before the mute command,
    # the wake gate, the echo guard and routing, so a corrected name wakes and routes like a heard one. Context-bound
    # entries only; the raw transcript is kept on the turn and the entry ids are stamped, so a wrong wake is traceable.
    raw_text = text
    try:
        entries = corrections.cached(config.corrections_file())
        # who is up: the cached pane list, never herdr itself, so this adds nothing to his turn (mizar on f4b88ef)
        up, panes_age = _live_agents(state)
        text, corrected = corrections.apply(text, entries, up=up)
    except Exception as exc:  # noqa: BLE001 — a bad map never costs him a turn
        text, corrected, panes_age = raw_text, [], None
        state.fail("asr", f"corrections failed: {exc}")
    if corrected:
        # how old the pane list behind a lane correction was: STALE past PANES_STALE_S (or never read) is said so
        timing.stamp(state.session, "corrected", ids=corrected, chars=len(raw_text), panes_age_s=panes_age,
                     panes_stale=panes_age is None or panes_age > config.PANES_STALE_S,
                     panes_dropped=_panes_dropped(panes_age))
    if _panes_dropped(panes_age):
        _stamp_withheld(state, raw_text, corrected, panes_age)

    # "HEY MAGNUS, MUTE" IS A COMMAND, NOT A TURN (spec 064). Matched as the whole utterance, so a sentence
    # that mentions muting is still a turn.
    _muted_by = voice_mute.mute_target(text, _voice_names(state))
    if _muted_by:
        await _set_agent_state(state, "idle", opener)
        await _set_mute(state, True, "voice", _muted_by)
        return

    # Session-relative audio time, not wall clock: it is monotonic, it matches the timestamps
    # written to the log, and it lets the gate compare "silence between turns" rather than
    # "time since the last transcription finished".
    # Captured BEFORE evaluate, which extends the window as it grants: if the voiceprint then
    # rejects this turn, the window it opened has to be wound back or a stranger's speech
    # would hold the conversation open on the owner's behalf.
    _reopen_on_reply(state, t_start, began_at)
    window_anchor = state.wake.window_anchor
    wake_said, agent_text = state.wake.evaluate(text, now=t_start, ended=t_end)
    grant = state.wake.last_grant

    # Voice identity. Learn from turns the wake phrase already confirmed, and let a confident
    # match grant attention on turns where it did not fire. Additive only — see
    # voiceprint.should_address for why a match can never withhold attention.
    speaker, similarity, scored = None, 0.0, False
    voice_stamp: dict | None = None   # stamped once the turn's attention is decided, below
    learn: tuple | None = None        # (embedding, mic) to enroll once the turn's final verdict is his
    if state.embedder.available:
        try:
            emb = await loop.run_in_executor(None, state.embedder.embed, samples)
            if emb is not None:
                speaker, similarity, matched = voiceprint.match_profile(emb)
                # A SCORE ONLY WHEN THERE WAS A PRINT TO SCORE AGAINST. With none yet (an empty gallery, or a
                # profile younger than PROFILE_MIN) match_profile returns (None, 0.0), and that 0.0 read as "a
                # confident stranger", so with no print yet the owner's own window turns would be vetoed
                # `not-owner:0.00`. A stranger scoring <= 0 against a real print still
                # comes back None and still counts, which is what has_print tells apart.
                scored = speaker is not None or voiceprint.has_print(config.owner_name())
                mic = opened.get("profile", "other")      # the mic this utterance came from, not the latest frame's
                # WHO MATCHED, not only how well (vela, 2026-11-14, for the 11-20 voiceprint review): the
                # gallery entry (speaker + the profile it matched in), whether it is him, the device, and
                # below, what the turn's attention became, so "someone else accepted as him" is countable.
                # Never any of his words.
                voice_stamp = {"mic": mic, "device": opened.get("device"),
                               "speaker": speaker, "owner": speaker == config.owner_name(),
                               "matched": matched, "similarity": round(similarity, 3),
                               "audio_s": round(t_end - t_start, 2),
                               # NUMBERS ABOUT THE AUDIO IT SCORED, NEVER THE AUDIO (after a turn of his scored
                               # 0.008): level, clipping, zeros, how much was voiced, the largest
                               # frame gap, and whether the page cut it off (voiceprint.capture_facts).
                               "capture": _capture_stamp(samples, opened)}
                # LEARNED ONLY ONCE THE TURN STAYS HIS (procyon's read, vela 2026-11-18 14:46): enrolling here, on
                # the wake gate's yes, learned every turn the stranger veto, the echo guard or guest mode then took
                # away (17 since 11-06, 12 into the phone profile). Kept for after the final verdict, below.
                learn = (emb, mic) if wake_said else None
        except Exception as exc:      # identity is a bonus; never break a turn over it
            state.fail("voiceprint", str(exc))

    addressed, reason = voiceprint.should_address(
        wake_said, speaker, similarity, owner=config.owner_name(),
        grant=grant, scored=scored, words=len((text or "").split()),
    )
    # THE ECHO GUARD (echo.py, behind COMMAND_BRIDGE_ECHO_GUARD). An agent's own clip coming back
    # through his desk mic can pass both gates above — it was spoken inside the conversation window,
    # and the voiceprint is not a hard veto — so it is checked against what was just played, which is
    # the one thing the tool knows for certain. Logged, not discarded, so a false drop is findable.
    if config.echo_guard_enabled():
        from . import echo as echo_mod
        _echoed = echo_mod.match(text, echo_mod.candidates(state.recent_spoken, time.time(),
                                                           began=began_at))
        # (The server-side CUE check — `echo.cue_blip` — ran here and was REMOVED the same day: at
        # 14:08 it dropped his real "ship it" to dexter, which overlapped a cue. The page now ships
        # silence while a cue plays (shell.html CUE GATE), which stops cue blips at the source, so a
        # text rule that can only guess from word count was all risk and no remaining benefit.)
        if _echoed is not None:
            addressed, reason = False, "echo"
            timing.stamp(state.session, "echo_dropped", text=(text or "")[:80],
                         clip=_echoed[:80])

    # "HEY <LANE>, LOOK AT MY SCREEN" IS HIS CONSENT, NOT A TURN (vision.py). Caught AFTER the echo guard, and a GRANT
    # needs a positive voiceprint verdict (mizar on 48f007a: an agent's own clip on his speaker, or anyone in the room,
    # granted it); a revoke stays lenient. A refused grant is stamped and carries on as an ordinary turn.
    vision_note: dict | None = None
    if reason != "echo":
        _consent = _vision_voice(state, text, his_voice=vision_mod.his_voice(
            scored, speaker, similarity, config.owner_name(), voiceprint.AUTO_THRESHOLD))
        if _consent and _consent[0] == "refused":
            # the screen stays off; the turn goes on, tagged, so its lane tells him in one line (describe says how)
            vision_note = {"consent": "refused", "reason": "voice not confirmed", "lane": _consent[1]}
        elif _consent:
            await _set_agent_state(state, "idle", opener)
            notify_status(state)
            return

    # WHICH agent was this for (spec 012). Resolved here, ONCE, on the same pass as the wake
    # verdict — before the window bookkeeping below, because a refusal has to wind the window back
    # exactly like any other unaddressed turn. A refused turn that left the window open would hold
    # the conversation on behalf of a summons nobody could route.
    # 🔴 RESOLVED AGAINST THE LANE HE IS ON WHEN TRANSCRIPTION FINISHES — the current live lane, NOT
    # the one he started speaking to. **This REVERTS specs 023 and 027** at JJ's explicit direction,
    # when asked which he wanted, he said *"the latter, where I am at when transcription finishes.
    # That was the behaviour before we broke it."*
    #
    # 023 had latched the lane at the silence→speech edge (`utterance_lane`) so a tap made while ASR was
    # still running would not redirect words he had already finished saying. That protected the wrong
    # thing for how he actually works now — and its single-slot latch was the source of the recurring
    # mis-route (a fresh utterance inheriting a stale lane, turns 124/241). The simpler model has no
    # latch, no slot, no race: **your words follow you.** The cost, stated honestly so a future reader
    # is not surprised: if he speaks to A and switches to B before the transcript lands, the A-utterance
    # now goes to B — the exact thing 023 was built to stop (his 2026-08-26 complaint). He owns that
    # trade: he waits for transcription before switching. The `utterance_latch` timing stamps stay as
    # evidence but no longer drive routing.
    #
    # An explicit leading summons still switches — `resolve` reads the transcript for that and only uses
    # the lane to decide stay-versus-switch — because saying a name is him addressing someone ON PURPOSE.
    addressed_lane = state.lanes.current
    timing.stamp(state.session, "utterance_route",
                 addressed=addressed_lane, latched=state.utterance_lane, live=state.lanes.current,
                 # a corrected name routes like a heard one; the entry is named so a wrong route is traceable
                 **({"corrected": corrected} if corrected else {}))
    routing = lanes_mod.resolve(text, state.lanes.names, addressed_lane)
    state.utterance_lane = None
    if routing.action == "refuse":
        # He named somebody, and it was not exactly anybody. Deliver to NO ONE rather than to the
        # lane already live: that lane is precisely the wrong guess, since a summons is only
        # ambiguous when it looks like an attempt to leave it. Costs one repeat (TC2).
        addressed, reason = False, (routing.reason or "ambiguous")
        # AND HE IS TOLD, BUT NOT BY THIS PROCESS MAKING A NOISE.
        #
        # TC2 asks for the refusal to be "said audibly", and the obvious implementation — a fifth
        # cue — is one this repo has already refused in an executable guard: *"a fifth is his call,
        # not the implementer's"* (tests/test_acknowledgement_cue.py). That guard is right, and it
        # is right for a better reason than vocabulary size. **A cue could only say that something
        # went wrong. The agent can ask "did you mean Claude or Codex?"** — so the signal goes to
        # the layer that owns words, which is the whole dumb-tool/smart-agent split.
        #
        # It wakes the LIVE lane's wait, because that is the agent he was already talking to and
        # therefore the one who can sensibly ask. A lookup, not a guess.
        state.ambiguous += 1
        state.last_ambiguous = list(routing.candidates)
    lane = routing.lane
    # GUEST MODE (spec 042): on a guest lane a voice the voiceprint does not know (a guest at the
    # game) is addressed anyway and tagged, so the lane's agent hears him. Echo and refusals stand.
    addressed, reason, guest_speaker = guest.admit(addressed, reason, lane, state.guest_lanes)

    if not addressed:
        state.wake.mark_addressed(window_anchor)
    if addressed and not wake_said:
        # Identity granted this one, so identity has to extend the window too — otherwise the
        # conversation only ever continues from phrases, and short follow-ups (too brief for the
        # embedder to score) drop out mid-exchange. See WakeGate.mark_addressed.
        state.wake.mark_addressed(t_end)
    # A SWITCH ONLY LANDS ON AN ADDRESSED TURN. The wake gate can reject a greeting-led utterance
    # it heard from a confident stranger, and a stranger must not be able to move his conversation
    # to a different agent by saying a name out loud in the room.
    # A GUEST NEVER SWITCHES (spec 042): a guest saying an agent's name reaches the genie, it does
    # not move the owner's conversation.
    moved = state.lanes.apply(routing) if (addressed and not guest_speaker) else False
    if moved:
        await _set_lane(state, state.lanes.current, why="wake")

    # A BARE SUMMONS — "hey rigel" and nothing else — moves him and asks nobody anything (JJ,
    # *"switching lanes with the wake word, but that not triggering the agent to
    # respond"*). So it is logged UNADDRESSED, which keeps it out of every agent's `watch` and out of
    # the unread count that would refuse their next `say`. Only the LOG entry: the window above was
    # already opened by it, so what he says next still reaches the lane he just moved to.
    summons_only = addressed and lanes_mod.is_bare_summons(text, state.lanes.names)

    # The voiceprint's line carries the turn's FINAL verdict, the values the log gets below: after the
    # echo guard, routing (an ambiguous name), guest mode and the bare-summons rewrite (mizar, 2026-11-14,
    # on ebe12cb: stamped before them it said "addressed" for a summons and "rejected" for a guest).
    if voice_stamp is not None:
        # THE VERDICT IN WORDS for an agent misled by somebody else's speech: `speaker`/`owner` name the
        # CLOSEST gallery entry, which is him whatever the score (the gallery holds one name), so a stranger's low score read
        # "speaker: me, owner: true" and looked like a pass. `voice_verdict` says what the voice decided; `voice_needed`
        # is the score that would have granted it.
        _final = addressed and not summons_only
        _verdict = ("accepted" if _final and str(reason).startswith(("voice:", "voice-short:"))
                    else "not_needed" if _final else "rejected")
        # a short answer is held to its own bar (config.SHORT_TURN_VOICE_MIN), so its `voice_needed` says that one
        _short = 0 < len((text or "").split()) <= config.SHORT_TURN_WORDS
        # rss_mb: the server's memory as each voiceprint call lands, so growth lines up against the calls (vela,
        # the review of the 10 s window had no memory data at all)
        from . import memstat
        timing.stamp(state.session, "voice_scored", **voice_stamp, addressed=_final,
                     reason="summons" if summons_only else reason, guest=bool(guest_speaker),
                     voice_verdict=_verdict,
                     voice_needed=config.short_turn_voice_min() if _short else voiceprint.AUTO_THRESHOLD,
                     rss_mb=memstat.rss_mb())

    # HIS VOICEPRINT LEARNS A TURN ONLY IF IT STAYED HIS: still addressed after the stranger veto, the echo guard and
    # guest mode, the closest entry is him, and its score is not a stranger's. A spoken wake phrase still wins
    # attention for anyone (should_address); it no longer teaches the gallery their voice. Only this microphone's
    # profile learns, so the channels stop blending (spec 066).
    # NO PRINT OF HIM YET (a first print, a new owner): an addressed wake turn still learns, as before (mizar on
    # 2db3db9), or he could only ever be enrolled by hand. Decided by the GALLERY, not by "nobody matched": a stranger
    # scoring 0 or less against his print also matches nobody, and must not be learned as him (mizar on 8811dfe).
    bootstrap = speaker is None and learn is not None and not voiceprint.has_print(config.owner_name())
    # `reason != "echo"` is a SECOND LOCK behind `addressed` (vela 15:06): the echo guard already sets addressed False
    # and guest mode never re-admits an echo, so no test can make it the only thing holding a turn back. Kept so a
    # future change that re-admits an echo still never teaches the gallery an agent's own voice.
    # A turn taken only by the short-answer bar never teaches it either: learning from a word or two at 0.40 would pull
    # his print toward its weakest samples, and a stranger's short word must never drift it. Today `learn` is set only
    # with a wake phrase or the window, where the short bar never decides, so this is a second lock like the echo one.
    if (learn is not None and addressed and reason != "echo" and not str(reason).startswith("voice-short:")
            and not guest_speaker
            and (bootstrap or (speaker == config.owner_name() and similarity > voiceprint.STRANGER_MAX))):
        try:
            rec = voiceprint.enroll(config.owner_name(), learn[0], profile=learn[1])
            state.voice_samples = int(rec.get("count", 0))
        except Exception as exc:      # identity is a bonus; never break a turn over it
            state.fail("voiceprint", str(exc))

    # HIS RULING: THE SECOND PASS KEPT AS AN EDIT (brackets.py). Everything above (the mute command, the wake gate,
    # routing) read the final, as before; only the text the turn RECORDS changes: the words he saw, with the final's
    # other readings in "[or: ...]". The preview gets the same corrections as the final, so a corrected name is not a
    # bracket. Both readings stay on the turn when they differ.
    turn_text, readings = agent_text, None
    preview_fixed = None
    preview = opened.get("preview")
    if preview:
        try:
            preview_fixed, _ = corrections.apply(preview, corrections.cached(config.corrections_file()),
                                                 up=_live_agents(state)[0])
        except Exception:  # noqa: BLE001 — a bad map never costs him a turn
            preview_fixed = preview
        turn_text, bracketed = brackets.bracket(preview_fixed, agent_text)
        if turn_text != agent_text:
            readings = {"preview": preview, "final": agent_text}
        if bracketed:
            timing.stamp(state.session, "turn_bracketed", brackets=bracketed)
    # COHERE 2B WROTE IT: parakeet's final of the same turn stays on it, the fallback's evidence and the A/B record
    # (`final` is the turn's own text, 2B's)
    if parakeet_final is not None:
        readings = {**(readings or {"preview": preview or agent_text, "final": agent_text}), "parakeet": parakeet_final}

    record = {
        "session": state.session,
        "text": turn_text,
        "t_start": t_start,
        "t_end": t_end,
        "spoken": opened.get("spoken"),
        "addressed": addressed and not summons_only,
        "reason": "summons" if summons_only else reason,
        # FR3: the turn carrying the wake word belongs to the NEW lane, instruction and all —
        # switching on turn N and routing on N+1 would lose the sentence he cared about.
        "lane": lane,
        "stamp_lane": True,
        "speaker": guest_speaker,
        "near": routing.near,
        "vision": vision_note,
        "heard_via": heard_via,
        "raw": raw_text if corrected else "",
        "corrected": corrected,
        "readings": readings,
    }
    await _log_or_hold(state, loop, turn_join.Part(
        record=record, plain=agent_text or "", raw=raw_text, samples=samples, pieces=pieces, opened=opened,
        voice=(guest_speaker, scored, speaker, similarity), opener=opener,
        his=_his_turn(record, guest_speaker, scored, speaker, similarity),
        closed_at=closed_at, final_s=final_s, preview=preview_fixed,
        end_reason=state.buffer.last_end_reason, model_ms=(round(state.turn.last_ms, 1) if state.turn else None)))


class _HeldTurn:
    """A turn held for the rest of what he is saying: its session, its parts so far, and when it goes out whatever he
    does. The slot is the hub's, so whoever takes it logs it in `state`, the session he said it in."""

    def __init__(self, state: TunnelState, parts: list[turn_join.Part], until: float) -> None:
        self.state, self.parts, self.until, self.since = state, parts, until, time.monotonic()
        self.task: asyncio.Task | None = None
        self.checked: int | None = None         # the utterance whose voice has been checked

    def words(self) -> str:
        return turn_join.words([p.record["text"] for p in self.parts])


def _speaking_again(state: TunnelState, own: int, grace: bool = False) -> bool:
    """Is he talking now, past the turn in hand? `own`: how much of `speech_pending` that turn is itself. `grace`: take
    a sound too new to be told from a click as his."""
    if int(state.speech_pending) - int(state.noise_pending) - own > 0:
        return True                                     # words already closed and being transcribed
    if state.frames_stale() or not getattr(state.buffer, "utterance_open", False):
        return False
    if grace:
        return True
    voice = state.voice_check.verdict(state.buffer)
    return bool(getattr(state.buffer, "speech_confirmed", True)) if voice is None else voice


def _take_held(state: TunnelState) -> _HeldTurn | None:
    held, state.held_turn = state.held_turn, None
    if held is not None:
        state.speech_pending = max(0, state.speech_pending - 1)
    return held


async def _log_or_hold(state: TunnelState, loop: asyncio.AbstractEventLoop, part: turn_join.Part) -> None:
    """The turn, or the rest of the one held before it, goes in the log now, unless he is already speaking again."""
    parts, until = [part], time.monotonic() + config.TURN_JOIN_MAX_S
    held = _take_held(state)
    if held is not None:
        if held.state is state and turn_join.joins(held.parts[-1], part):
            parts, until = [*held.parts, part], held.until
        else:
            await _log_held(loop, held)
    # (what he says now is said in the session the page shows, so a turn of one he left waits for nothing)
    if getattr(state, "is_active", True) and turn_join.holdable(part) and time.monotonic() < until and _speaking_again(state, 1, grace=True):
        if config.turn_join() and _save_held(state, parts):
            state.held_turn = held = _HeldTurn(state, parts, until)
            state.speech_pending += 1
            held.task = loop.create_task(_watch_held(state, loop, held))     # first: nothing may leave it held for good
            timing.stamp(state.session, "turn_held", parts=len(parts))
            await _set_agent_state(state, "idle", part.opener)
            return
        timing.stamp(state.session, "turn_not_held", parts=len(parts))      # the switch is off: what it would have done
    await _log_turn(state, loop, parts)


def _save_held(state: TunnelState, parts: list[turn_join.Part]) -> bool:
    """On disk before it counts as held. Unsaved, it is not held: it goes in the log now, where nothing can lose it."""
    try:
        turn_join.save(state.session, parts, next((p.held for p in parts if p.held), "") or uuid.uuid4().hex[:12])
        return True
    except (OSError, TypeError, ValueError) as exc:
        state.fail("asr", f"a held turn could not be saved: {exc}")
        return False


async def _log_held(loop: asyncio.AbstractEventLoop, held: _HeldTurn) -> None:
    """A held turn into the log, for a caller with a turn of its own to log next: one failing never costs the other, and
    this one is still on disk for the next start."""
    try:
        await _log_turn(held.state, loop, held.parts)
    except Exception as exc:  # noqa: BLE001
        held.state.fail("asr", f"held turn: {exc}")


async def _someone_else(state: TunnelState, loop: asyncio.AbstractEventLoop, held: _HeldTurn) -> bool:
    """Once TURN_JOIN_VOICE_S of what is being said now is in: is it not his voice? Asked once for each utterance."""
    buf = state.buffer
    if not state.embedder.available or not getattr(buf, "utterance_open", False) or held.checked == buf.utterance_id:
        return False
    need = int(config.TARGET_SR * config.TURN_JOIN_VOICE_S)
    if buf.buffered_samples - buf.onset_index() < need:
        return False
    held.checked, audio = buf.utterance_id, buf.span(buf.onset_index(), buf.onset_index() + need)
    try:
        emb = await loop.run_in_executor(None, state.embedder.embed, audio)
        who, score = voiceprint.match(emb) if emb is not None else (None, 0.0)
    except Exception as exc:  # noqa: BLE001 (a check that can't run never keeps his turn waiting)
        state.fail("voiceprint", f"held turn: {exc}")
        return True
    return not (who == config.owner_name() and score >= voiceprint.AUTO_THRESHOLD)


async def _watch_held(state: TunnelState, loop: asyncio.AbstractEventLoop, held: _HeldTurn) -> None:
    """Let a held turn go: he stopped and nothing more came of it (a click, a mute, an orb tap), or it has waited long
    enough. What he says next takes it first (`_log_or_hold`), and then there is nothing left to do here."""
    token = timing.CURRENT_UTT.set(held.parts[0].opened.get("utt"))
    try:
        while state.held_turn is held:
            now = time.monotonic()
            late = now >= held.until
            other = not late and await _someone_else(state, loop, held)
            if state.held_turn is not held:
                return
            if late or other or not _speaking_again(state, 1, grace=now - held.since < config.TURN_JOIN_GRACE_S):
                _take_held(state)
                timing.stamp(state.session, "turn_let_go", why="limit" if late else "not his voice" if other else "stopped", parts=len(held.parts))
                await _log_turn(state, loop, held.parts)
                await _release_live_hold(state, "turn_end")
                return
            await asyncio.sleep(config.TURN_JOIN_LOOK_S)
    except Exception as exc:  # noqa: BLE001 (as the turn worker: one turn failing never stops the next)
        state.fail("asr", f"held turn: {exc}")
        if state.held_turn is held:                         # nothing else would ever let it go
            _take_held(state)
            await _log_held(loop, held)
    finally:
        timing.CURRENT_UTT.reset(token)


async def _log_turn(state: TunnelState, loop: asyncio.AbstractEventLoop, parts: list[turn_join.Part]) -> None:
    """One turn into the log and out to the pages: one utterance, or several joined."""
    hold = next((p.held for p in parts if p.held), "")
    turn = store.append_turn(**(parts[0].record if len(parts) == 1 else turn_join.record_of(parts)), held=hold)
    if hold and (refused := turn_join.clear(state.session)) is not None:       # in the log, and only now off the disk
        timing.stamp(state.session, "held_turn_not_cleared", turn=turn.get("id"), error=str(refused)[:120])
    state.turns_logged += 1
    if turn.get("addressed") and turn.get("lane") and turn.get("id") is not None:
        state.lane_awaiting_read[str(turn["lane"])] = int(turn["id"])
        if str(turn["lane"]) in state.liaisons and owed_mod.is_question(turn.get("text")):
            await loop.run_in_executor(None, _owed_question, state, turn)
    # HIS WORDS, KEPT BY TURN ID (COMMAND_BRIDGE_KEEP_TURN_AUDIO, default on): only HIS turns (_his_turn), never
    # someone else in the room. Off the event loop; never breaks the turn.
    if (all(_his_turn(turn, *p.voice) and p.samples is not None for p in parts) and config.keep_turn_audio()):
        samples = parts[0].samples if len(parts) == 1 else np.concatenate([p.samples for p in parts])
        kept_turn = await loop.run_in_executor(None, _keep_turn_audio, state.session, turn.get("id"), samples)
        if kept_turn:
            timing.stamp(state.session, "turn_audio_kept", turn=turn.get("id"), path=kept_turn)
            # A joined turn is read whole, as its audio is kept, and timed from where he stopped: the last part's end.
            preview = (turn_join.words([p.preview or p.plain for p in parts])
                       if any(p.preview for p in parts) else None)
            _second_pass(state, turn, kept_turn, parts[-1].closed_at, preview, turn_join.words([p.plain for p in parts])
                         if len(parts) > 1 else parts[0].plain, parts[-1].final_s,
                         sum(p.record["t_end"] - p.record["t_start"] for p in parts))
    for p in parts:
        _stamp_empty_pieces(state, p.pieces, turn.get("id"), p.raw)
        _shadow_redecode(state, p.pieces, turn.get("id"), p.raw, p.samples, loop)
    last = parts[-1]
    timing.stamp(state.session, "turn_logged", turn=turn.get("id"),
                 text=turn_join.words([p.plain for p in parts])[:80] if len(parts) > 1 else last.plain[:80],
                 addressed=last.record["addressed"] or last.record.get("reason") == "summons",
                 buf_utt=last.opened.get("buf_utt"), **last.opened["socket"],
                 **({"parts": len(parts)} if len(parts) > 1 else {}),
                 # WHICH mechanism closed this turn, and what the model cost. Without it,
                 # "is turn detection helping" is a matter of opinion — and it goes in the
                 # timing log rather than the turn schema, because that schema is a
                 # published contract agents parse and this is an internal diagnostic.
                 end_reason=last.end_reason, turn_model_ms=last.model_ms)
    state.partial_text = ""  # the final turn supersedes any live preview
    await _broadcast_json(state, {"type": "turn", **turn})
    # Republish the read-lag so the gap between "said" and "read by the agent" stays visible
    # without the agent having to report anything.
    await _broadcast_json(
        state,
        {
            "type": "consumed",
            "cursor": state.consumed_cursor,
            # The turn was just appended, so its id IS the log's last — no second read.
            "pending": state.pending_turns(int(turn.get("id", -1))),
        },
    )
    # NO ACKNOWLEDGEMENT CUE HERE ANY MORE (spec 007, FR3).
    #
    # `heard` was pushed on this line, at the end of the turn-logging path — the moment ASR
    # finished, **before any agent had seen the turn and whether or not one was even listening.**
    # So the sound asserted acknowledgement for EVERY utterance: room chatter the wake gate had
    # just rejected, turns nobody would read for twenty minutes, and turns an agent would
    # deliberately never answer.
    #
    # JJ: *"Whenever you hear something that you are not going to acknowledge, it
    # doesn't make sense to reproduce the sound as if you heard me, as if you are acknowledging
    # me."* The cue now follows the agent's intent to respond, on the read signal — see
    # `handle_consumed`. Its ABSENCE is information, which it could never be while it fired on
    # capture.
    #
    # WHAT THIS COSTS, stated rather than left to be discovered: he loses the immediate audible
    # confirmation that the tunnel heard him at all, and there is now silence between his last
    # word and the agent deciding. The page still paints the turn into the transcript the instant
    # it is logged, over the broadcast two lines above, so the confirmation survives VISUALLY —
    # but on a phone in a pocket it does not. A quieter capture tick, distinct from the
    # acknowledgement, would buy the liveness signal back at the cost of a fifth sound in a
    # four-sound vocabulary. That is his call to make, and the spec flags it rather than assuming.
    #
    # CLOSED ON THE LANE THAT OPENED IT (016 FR1). If the gate moved the conversation while ASR
    # ran, `opener` is the lane that was told `transcribing` and this is the only call that will
    # ever release it. The incoming lane needs nothing here — its own agent reports `thinking`
    # when it picks the turn up.
    for opener in dict.fromkeys(p.opener for p in parts):
        await _set_agent_state(state, "idle", opener)


APP_BODY_MAX = 4096
"""An action request is a frame name, an action and a few short args: anything bigger is not one."""


def _live_ctx(state: TunnelState) -> dict:
    """What a live frame's action may know of the room: the running lanes, their colours and roles."""
    return {"lanes": list(state.lanes.names), "colors": _lane_colors(state), "roles": config.lane_roles(),
            "roster": config._roster_doc(), "session_dir": config.session_dir()}


def _app_origin_ok(request: web.Request) -> bool:
    """A request with an Origin must come from this server's own pages (lyra's prior art, vela 11-18 12:02: a
    cross-site form from another tab on his phone carries his cookie). No Origin is the CLI, which holds the token.
    Behind the tunnel the page's origin is the public host, which the proxy passes as X-Forwarded-Host."""
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    host = URL(origin).host if origin != "null" else None
    port = URL(origin).port if host else None
    if not host:
        return False
    mine = {request.host.lower()}
    fwd = request.headers.get("X-Forwarded-Host")
    if fwd:
        mine.add(fwd.split(",")[0].strip().lower())
    named = f"[{host}]" if ":" in host else host          # an IPv6 address is bracketed in a Host
    if f"{named}:{port}".lower() in mine or named.lower() in mine:
        return True
    # THE FRONTS ARE OURS TOO (mizar on 3a5d445, vela 14:07): a front that forwards as loopback with no
    # X-Forwarded-Host (tailscale serve can) leaves Host = 127.0.0.1, so his phone browser's every POST through the
    # ts.net URL would 403. The configured public URL and the fronts the server detected for the app count, matched
    # by exact host and port.
    return (host.lower(), port) in _front_origins(request)


def _front_origins(request: web.Request) -> set[tuple[str, int | None]]:
    urls = [config.public_url()]
    st = request.app.get("state") if hasattr(request, "app") else None
    urls += [str(p.get("url") or "") for p in (getattr(st, "paths", None) or []) if isinstance(p, dict)]
    out = set()
    for u in urls:
        try:
            parsed = URL(u) if u else None
        except ValueError:
            parsed = None
        if parsed is not None and parsed.host:
            out.add((parsed.host.lower(), parsed.port))
    return out


def _live_cli_line(who: str, lane: str, frame: str, action: str, args: dict) -> str:
    """The `command-bridge live act` line that does the same thing (vela 11-18 12:02, a parity check): a page's act and
    a CLI call stamp the same line, so one can be replayed as the other."""
    import shlex
    by = who if not who.startswith("live:") else "<lane>"
    parts = ["command-bridge", "live", "act", frame, action, "--on", lane, "--lane", by]
    for k, v in args.items():
        parts += ["--arg", f"{k}={v}"]
    return shlex.join(parts)


async def _live_run(request: web.Request, who: str) -> web.Response:
    """Run one action of a live frame for `who` (named by the route, never by the body), under live.py's rules
    (pinned, from its manifest, at its version, rate-capped), its script told the lane's canvas size; stamped
    `live_action`."""
    from . import live
    from .canvas.folder import safe_name
    from .canvas.server import canvas_root
    state: TunnelState = _session_of(request)
    # JSON ONLY (mizar on 0bb647d): a `<form enctype=text/plain>` in a frame posts a body that parses as JSON, with
    # the phone's cookie riding along. A form cannot send application/json; a fetch from another origin that does
    # has to pass a CORS preflight this server never answers.
    if request.content_type != "application/json":
        return web.json_response({"error": "an action is a JSON body (Content-Type: application/json)",
                                  "code": "unsupported_media_type"}, status=415)
    if not _app_origin_ok(request):
        return web.json_response({"error": "a tap comes from this server's own page",
                                  "code": "bad_origin"}, status=403)
    try:
        raw = await request.read()
        body = json.loads(raw) if len(raw) <= APP_BODY_MAX else None
    except Exception:  # noqa: BLE001 — a bad body is a 400
        body = None
    lane, frame, action = ((body.get("lane"), body.get("frame"), body.get("action")) if isinstance(body, dict)
                           else (None, None, None))
    args = body.get("args") if isinstance(body, dict) else None
    args = {} if args is None else args
    version = body.get("version") if isinstance(body, dict) else None
    good = (all(isinstance(v, str) and 1 <= len(v) <= 80 for v in (lane, frame, action))
            and isinstance(args, dict) and len(args) <= 8
            and (version is None or (isinstance(version, int) and not isinstance(version, bool)))
            and all(isinstance(v, (str, int)) and len(str(v)) <= 80 for v in args.values()))
    if not good:
        return web.json_response({"error": "an action is {lane, frame, action, args?, version}", "code": "bad_request",
                                  "remedy": "command-bridge live act <frame> <action> --lane <lane>"}, status=400)
    assert isinstance(lane, str) and isinstance(frame, str) and isinstance(action, str)
    lane_dir = canvas_root(state.session or "main") / safe_name(lane)
    ctx = {**_live_ctx(state), "who": who, "session": state.session or "main",
           "viewport": _live_viewport(state.session or "main", safe_name(lane))}
    out = await asyncio.get_running_loop().run_in_executor(
        None, live.act, lane_dir, safe_name(frame), action, args, ctx, version)
    err = out.get("error") or {}
    try:
        timing.stamp(state.session, "live_action", who=who, lane=lane, frame=frame, action=action, args=args,
                     ok=out.get("ok"), code=err.get("code"), why=err.get("message"), ms=out.get("ms"),
                     version=out.get("version"), cli=_live_cli_line(who, lane, frame, action, args))
    except Exception as exc:  # the stamp is diagnostics: never turns a result into a 500
        state.fail("timing", f"live_action: {exc}")
    return web.json_response({**out, "who": who}, status=200 if out.get("ok") else 409)


def _live_viewport(session: str, lane: str) -> dict | None:
    """The lane's canvas size as a page last measured it (`/placed`, last page wins), for a live frame to fit (vela;
    JJ: "take the whole available space"). Only {width, height}; None with no reading."""
    from . import live
    from .canvas import server as canvas_server
    try:
        return live.viewport_of(canvas_server.state(session).viewport.get(lane))
    except Exception:  # noqa: BLE001 — a size is a nicety: an act never fails for want of one
        return None


async def handle_live_tap(request: web.Request) -> web.Response:
    """`POST /live/tap {lane, frame, action, args, version}`: an act a live frame's page posted, relayed by the canvas
    page from that frame's own iframe only (page.py). Not always his tap: a live chart refreshes itself, so it is
    stamped `live:browser|live:phone`; the pin and the rate cap are what make it safe (vela 12:28)."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    device = (request.headers.get(pairing.DEVICE_HEADER)
              or (getattr(request, "cookies", None) or {}).get(pairing.DEVICE_COOKIE))
    return await _live_run(request, "live:phone" if device else "live:browser")


async def handle_live_act(request: web.Request) -> web.Response:
    """`POST /live/act?by=<lane> {lane, frame, action, args}`: `command-bridge live act`, stamped as that lane."""
    state: TunnelState = _session_of(request)
    ok, reason = _check(request, state)
    if not ok:
        return web.json_response({"error": reason}, status=403)
    by = request.query.get("by") or ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", by):
        return web.json_response({"error": "an act names its caller: ?by=<lane>", "code": "bad_request",
                                  "remedy": "command-bridge live act <frame> <action> --lane <lane>"}, status=400)
    return await _live_run(request, by)


LAN_OPEN_PATHS = frozenset({"/pair/exchange"})
"""The LAN route that does something without the key or the token: its one-time code is the credential (spec 031), and
`_check`-free handlers still enforce the Wi-Fi subnet. The page's libraries under /vendor/ are the other exception
(`_library`): published code, to the same subnet."""


GUARDED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
POST_ANY_TYPE = ("/tni/",)
"""Paths whose body may be any type: the TNI proxy streams JPEG frames, and its type is TNI's business (its Origin
is still checked)."""


@web.middleware
async def _post_guard(request: web.Request, handler):
    """NO OTHER PAGE CAN MAKE HIS BROWSER CHANGE ANYTHING HERE (mizar's A2, carried to every route; vela 2026-11-18
    13:56). aiohttp's `request.json()` parses a body whatever its type, so a `<form enctype=text/plain>` in another
    tab on his phone could post JSON-shaped text to any route, with his device cookie riding along. So a request that
    changes state, if it carries an Origin, must carry this server's own (a browser always sends one cross-site),
    and a body it carries must be JSON. A form can't send `application/json`, and a script on another origin that
    does needs a CORS preflight this server never answers. The CLI and the Android app send no Origin and JSON;
    the pages send their own Origin and JSON."""
    if request.method in GUARDED_METHODS:
        if not _app_origin_ok(request):
            _refusal_stamp(request, "post_refused", code="bad_origin")
            return web.json_response({"error": "a change comes from this server's own pages or from its CLI",
                                      "code": "bad_origin"}, status=403)
        # A body with nothing in it carries nothing to parse; a cross-site empty form is the Origin check's.
        has_body = request.body_exists and (request.content_length is None or request.content_length > 0)
        if has_body and request.content_type != "application/json" and not request.path.startswith(POST_ANY_TYPE):
            _refusal_stamp(request, "post_refused", code="unsupported_media_type",
                           content_type=(request.content_type or "")[:60])
            return web.json_response({"error": "a change is a JSON body (Content-Type: application/json)",
                                      "code": "unsupported_media_type"}, status=415)
    return await handler(request)


REFUSAL_STAMP_EVERY_S = 10.0
REFUSAL_KEYS_MAX = 256
_refusal_last: dict[tuple, list] = {}
"""(stage, path, peer, code) -> [when it was last stamped, refusals suppressed since]. Pruned of keys older than
REFUSAL_STAMP_EVERY_S on every stamp and capped at REFUSAL_KEYS_MAX (mizar on 913ca71: the path is the client's
choice, so the dict could otherwise grow without bound)."""


def _refusal_stamp(request: web.Request, stage: str, **kw) -> None:
    """A REFUSED REQUEST IS IN THE LOG (vela 2026-11-18 21:32, the phone page silent since a restart, and nothing in
    the log could say whether it was turned away). Which path, from which peer, with which Origin host, and why; never
    a token, a key or a body. One stamp per (stage, path, peer, code) per REFUSAL_STAMP_EVERY_S, so a page retrying in
    a loop can't flood the log; `suppressed` says how many were held back since the last stamp for that key."""
    try:
        peer = _peer_ip(request)
        # A LIVE FRAME'S KEY IS NEVER WRITTEN DOWN (live.mask_key): the path is logged with any `~<key>` masked.
        path = live_mod.mask_key(request.path)[:80]
        key = (stage, path, peer, kw.get("code") or kw.get("reason"))
        now = time.monotonic()
        entry = _refusal_last.get(key)
        if entry is not None and now - entry[0] < REFUSAL_STAMP_EVERY_S:
            entry[1] += 1                             # counted, and said with the next stamp for this key
            return
        suppressed = entry[1] if entry is not None else 0
        for k in [k for k, v in _refusal_last.items() if now - v[0] >= REFUSAL_STAMP_EVERY_S]:
            del _refusal_last[k]
        while len(_refusal_last) >= REFUSAL_KEYS_MAX:
            del _refusal_last[min(_refusal_last, key=lambda k: _refusal_last[k][0])]
        _refusal_last[key] = [now, 0]
        kw["suppressed"] = suppressed
        origin = request.headers.get("Origin") or ""
        state = request.app["state"]
        timing.stamp(state.session, stage, path=path, method=request.method, peer=peer,
                     origin_host=(origin.split("//", 1)[-1].split("/", 1)[0] if origin else None),
                     host=(request.headers.get("X-Forwarded-Host") or request.host or "")[:80],
                     device_key=bool(request.headers.get(pairing.DEVICE_HEADER)
                                     or (getattr(request, "cookies", None) or {}).get(pairing.DEVICE_COOKIE)),
                     token=bool(_request_token(request)), **kw)
    except Exception:  # noqa: BLE001 — a stamp never changes the answer
        pass


@web.middleware
async def _host_gate(request: web.Request, handler):
    """A REQUEST NAMES THIS SERVER, before anything else is asked of it: every route, the voice socket's handshake and
    a path nobody serves included. The rule is hostnames.py's; a name it doesn't know makes it look at the tunnels once
    more before it refuses, so a front started after `serve` needs no restart."""
    hosts: hostnames.Hosts = request.app["hosts"]
    transport = request.transport
    sock = transport.get_extra_info("sockname") if transport is not None else None
    local = str(sock[0]) if isinstance(sock, tuple) and sock else None
    host = request.headers.get("Host")
    if not hostnames.accepted(host, local, hosts.known()):
        await hosts.ask(request.app.get("port"))
        if not hostnames.accepted(host, local, hosts.known()):
            _refusal_stamp(request, "host_refused", code="unknown_host")
            return web.json_response({
                "error": "this server does not go by the name this request used", "code": "unknown_host",
                "remedy": "open it by an address `command-bridge status` lists. If this name is a tunnel of yours: "
                          "command-bridge config set COMMAND_BRIDGE_PUBLIC_URL https://<that name>, then try again"},
                status=403)
    return await handler(request)


def _live_key_ok(request: web.Request, state: Any) -> bool:
    """A GET of a live frame's own file, by the key in its path. The key binds the session the request names too (the
    canvas's own rule, `?session=`, absent = the default)."""
    try:
        session = store.resolve_session(str(request.query.get("session") or "").strip() or None)
    except ValueError:
        return False
    return request.method == "GET" and session is not None and live_mod.key_opens(request.path, state.token, session)


@web.middleware
async def _lan_gate(request: web.Request, handler):
    """NOTHING ANONYMOUS ON THE HOME WI-FI (spec 034 FR2). Every request that arrives there needs a
    subnet peer AND the device key or the token, the bare pages included, before any handler runs. Only a
    library asks for the subnet alone (`_library`). The loopback listener's rule is `_key_gate`'s."""
    if not _on_lan(request) or request.path in LAN_OPEN_PATHS:
        return await handler(request)
    # A LIVE FRAME'S OWN FILES, BY THE KEY IN THEIR PATH (live.frame_key): the frame's sandboxed page can send no cookie,
    # so the key the canvas built into its src is its credential. A GET of that one frame folder only; the subnet still
    # applies, and the handler still serves only its web files.
    state = request.app["state"]
    if _live_key_ok(request, state):
        # The key stands in for the token, and only that: the same Gate as `_check`, so the same peer rule.
        gate = security.Gate(state.token, cidrs=(request.app["lan"]["subnet"],))
        if gate.check(_peer_ip(request), state.token, request.headers.get("X-Forwarded-For"))[0]:
            return await handler(request)
    ok, reason = _check(request, state)
    # a browser page's own calls (PAGE_COOKIE), and a library, which an animated frame's sandboxed page asks for with no
    # cookie: the same subnet rule for both
    if not ok and (_page_key_ok(request) or _library(request.method, request.path)):
        ok = security.peer_allowed(_peer_ip(request), request.headers.get("X-Forwarded-For"),
                                   cidrs=(request.app["lan"]["subnet"],))
    if not ok:
        _refusal_stamp(request, "lan_refused", reason=reason)
        return web.json_response({"error": reason, "code": "lan_auth",
                                  "remedy": "pair the phone app, or open the page with ?token="},
                                 status=403)
    return await handler(request)


KEYLESS = frozenset({("GET", "/"), ("GET", "/ui"), ("GET", "/canvas"), ("GET", "/pair"), ("GET", "/health"),
                     ("GET", "/page/sigs"), ("GET", "/tni"), ("POST", "/pair/exchange")})
"""What answers a caller from elsewhere with no key: the bare pages, which hold nothing of his and can do nothing
without one, `ok`, the pages' signatures, a redirect, and the pairing whose one-time code is the key. A new route is not
here, so it asks. tests/test_key_on_every_route.py holds the reviewed list this must match."""

PAGE_COOKIE = "cb_page"
PAGE_CALLS = frozenset({
    ("GET", "/events"), ("GET", "/meeting"), ("GET", "/canvas/last-look"), ("POST", "/switch"), ("POST", "/draw"),
    ("POST", "/placed"), ("POST", "/rendered"), ("POST", "/inspected"), ("POST", "/page/seen"), ("POST", "/canvas/reveal"),
    ("POST", "/canvas/repack"), ("POST", "/canvas/look-outcome"), ("POST", "/canvas/page-trouble")})
PAGE_FILES = ("/canvas/file/", "/canvas/live/")
"""The calls an open page makes with no token in them, and all that its cookie opens (with the bare pages, which ask for
a key on the home Wi-Fi).

THE COOKIE IS A RANDOM VALUE OF THIS PROCESS, never the token. It is void when the server stops, and it opens these calls
only: speaking, listening, briefing, pairing and stopping ask for the token or a device key themselves."""


def _library(method: str, path: str) -> bool:
    """A GET of one of the page's own libraries: published code, nothing of his. PURE."""
    return method == "GET" and path.startswith("/vendor/") and ".." not in path


def _keyless(method: str, path: str) -> bool:
    """Does this route answer without a key? /vendor/ is libraries; /tni/ asks by itself, on loopback too. PURE."""
    if ".." in path:
        return False
    return (method, path) in KEYLESS or path.startswith(TNI_PREFIX) or _library(method, path)


def _from_here(request: web.Request) -> bool:
    """A program or page on this machine, straight to the socket (security.direct_local)."""
    return security.direct_local(_peer_ip(request), request.host, request.headers.keys())


def _page_key_ok(request: web.Request) -> bool:
    held = (getattr(request, "cookies", None) or {}).get(PAGE_COOKIE)
    page_call = ((request.method, request.path) in PAGE_CALLS or _keyless(request.method, request.path)
                 or (request.method == "GET" and request.path.startswith(PAGE_FILES)))
    return bool(held) and page_call and security.token_ok(held, request.app["page_key"])


@web.middleware
async def _key_gate(request: web.Request, handler):
    """WHAT TELLS OR CHANGES ANYTHING ASKS FOR A KEY, unless a program or page on this machine asks it directly. The key
    is the token, a paired phone's device key, or, for a page's own calls, the cookie it got when it was opened with
    the token. The home Wi-Fi's rule is stricter and its own (`_lan_gate`)."""
    if _on_lan(request) or _from_here(request) or _keyless(request.method, request.path):
        return await handler(request)
    state: TunnelState = request.app["state"]
    ok, reason = _check(request, state)
    if not ok and security.peer_allowed(_peer_ip(request), request.headers.get("X-Forwarded-For")):
        ok = _page_key_ok(request) or _live_key_ok(request, state)
    if not ok:
        _refusal_stamp(request, "key_refused", code="key_required")
        return web.json_response({"error": reason, "code": "key_required",
                                  "remedy": "open the page with ?token=, or pair the phone app"}, status=403)
    return await handler(request)


async def _page_cookie(request: web.Request, response: web.StreamResponse) -> None:
    """A page opened from elsewhere with the token gets its cookie, and so does one whose voice socket connects, which
    covers a page left open over a restart. Written as a header: by now aiohttp has put its own cookies in."""
    tok = request.query.get("token")
    if not tok or _from_here(request):
        return
    state = request.app["state"]
    if not state.token or not security.token_ok(tok, state.token):
        return
    secure = "; Secure" if request.headers.get("X-Forwarded-Proto") == "https" or request.secure else ""
    response.headers.add("Set-Cookie", f"{PAGE_COOKIE}={request.app['page_key']}; HttpOnly; SameSite=Strict; Path=/{secure}")


NO_MEDIA_POLICY = "camera=(), microphone=(), display-capture=()"


async def _permissions_policy(request: web.Request, response: web.StreamResponse) -> None:
    """ONLY THE SHELL MAY OPEN HIS CAMERA OR HIS MIC (vela 2026-11-18 14:23: "it's a camera in his home"). Once he
    allows the camera for this origin, any same-origin document could call getUserMedia itself: the UI, a canvas
    frame, an .anim.html that runs script. Every response but the shell document (`/`, which takes the mic and the
    photo) says no to both, so a document we serve can never use them, whatever frame it is put in."""
    if request.path != "/" and "Permissions-Policy" not in response.headers:
        response.headers["Permissions-Policy"] = NO_MEDIA_POLICY


def build_app(session: str, token: str | None, gate_enabled: bool = True,
              lan: dict[str, Any] | None = None, default: str | None = None) -> web.Application:
    """`session` is the one ACTIVE at start; `default` is where a request naming no session goes
    (spec 059 FR1/FR5) — `run()` passes `config.DEFAULT_SESSION`; omitted, it is `session` itself.
    `app["state"]` is the DEFAULT session's state; every session shares its `AudioHub`."""
    app = web.Application(middlewares=[_host_gate, _lan_gate, _post_guard, _key_gate])
    app["hosts"] = hostnames.Hosts()                 # the names it goes by (`_host_gate`)
    app["page_key"] = secrets.token_urlsafe(24)      # what a page's cookie holds: this process's own (PAGE_COOKIE)
    app.on_response_prepare.append(_permissions_policy)
    app.on_response_prepare.append(_page_cookie)
    app.on_cleanup.append(_stop_vision_watches)
    # The home-Wi-Fi listener (spec 034): {ip, subnet, url}, or None when `serve` ran without --lan.
    app["lan"] = lan
    active = TunnelState(session, token, gate_enabled)
    hub = active.hub
    if default and default != session:
        hub.default = default
        TunnelState(default, token, hub=hub)
    # Every session with a purpose is hosted from the start, so its agents reach it after a restart.
    for name in list(hub.purposes):
        if name not in hub.sessions:
            try:
                TunnelState(store.validate_session(name), token, hub=hub)
            except ValueError:
                pass                                   # a bad name in the store must not stop serve
    app["state"] = hub.sessions[hub.default]
    app["long_requests"] = set()   # the tasks a stop cancels (_end_long_requests_on_shutdown)
    # Spec 049: the home Wi-Fi is known now; the tunnels are detected once serving (`_refresh_paths`).
    app["state"].paths = paths_mod.ordered((lan or {}).get("url"), [])
    app.add_routes(
        [
            # Spec 059: which sessions exist, and switching the page between them.
            web.get("/session", handle_session_get),
            web.post("/session", handle_session_post),
            web.get("/", handle_index),
            web.get("/ui", handle_ui),
            # /vendor/ is mounted by canvas_aio.setup below: the canvas page needs it wherever it is served.
            # The colony tab: Tokens Not Included, a separate app, through this origin.
            web.get("/tni", handle_tni_bare),
            web.get("/tni/{path:.*}", handle_tni),
            web.post("/tni/{path:.*}", handle_tni),
            web.get("/meeting", handle_meeting),
            web.get("/health", handle_health),
            web.get("/android/command-bridge.apk", handle_android_apk),
            web.get("/pair", handle_pair_page),
            web.get("/notify/wait", handle_notify_wait),
            web.get("/paths", handle_paths),
            web.get("/page/sigs", handle_page_sigs),
            web.post("/page/seen", handle_page_seen),
            web.post("/page/view", handle_page_view),
            web.get("/page/view", handle_page_view),
            web.post("/liaison", handle_liaison),
            web.post("/guest", handle_guest),
            web.post("/pair/new", handle_pair_new),
            web.post("/pair/exchange", handle_pair_exchange),
            web.get("/status", handle_status),
            web.get("/status/stream", handle_status_stream),
            web.get("/history", handle_history),
            web.post("/say", handle_say),
            web.post("/say/refused", handle_say_refused),
            web.post("/live/tap", handle_live_tap),
            web.post("/live/act", handle_live_act),
            web.post("/retract", handle_retract),
            web.get("/held", handle_held),
            web.post("/release", handle_release),
            web.post("/edit", handle_edit),
            web.post("/shutdown", handle_shutdown),
            web.post("/consumed", handle_consumed),
            web.post("/watching", handle_watching),
            web.post("/brief", handle_brief),
            web.post("/frame-edit", handle_frame_edit),
            web.post("/briefs/take", handle_briefs_take),
            web.post("/clips/take", handle_clips_take),
            web.post("/handed/ack", handle_handed_ack),
            web.post("/idle/fired", handle_idle_fired),
            web.post("/alerts/take", handle_alerts_take),
            web.get("/fleet/state", handle_fleet_state),
            web.get("/fleet/digest", handle_fleet_digest),
            web.get("/fleet/heartbeat", handle_fleet_heartbeat),
            web.post("/debug/memory", handle_debug_memory),
            web.post("/waiting", handle_waiting),
            web.get("/fleet/gatherer", handle_fleet_gatherer),
            web.post("/fleet/pin", handle_fleet_pin),
            web.post("/cue", handle_cue),
            web.post("/rate", handle_rate),
            web.post("/mute", handle_mute),
            web.post("/vision", handle_vision),
            web.post("/still", handle_still),
            web.post("/vision/watch", handle_vision_watch),
            web.post("/gpu", handle_gpu),
            web.post("/wake", handle_wake),
            web.post("/lane", handle_lane),
            web.get("/ws", handle_ws),
        ]
    )
    # The canvas rides the same server (spec 003): /events (SSE), the canvas page, and the frame-op
    # routes. Additive only — the voice routes above are untouched. Routes are safe at app-build
    # time; the store/follower threads start on serve (init_canvas), not here, so tests stay inert.
    from .canvas import aio as canvas_aio
    canvas_aio.setup(app)
    watch_page_streams(app)
    # Objective fleet activity is pushed on a cadence while the server runs (spec 021). Created on
    # startup and cancelled on cleanup, so a test that only BUILDS the app (never serves it) stays
    # inert — the task starts with the event loop, not at build time.
    app.on_startup.append(_start_loopcost)          # first: every executor call after it is charged (loopcost.py)
    app.on_startup.append(_start_fleet_broadcaster)
    # Reload held clips a graceful restart left behind, so the agents' raised hands survive it (JJ).
    # Inert in tests: no leftover file, no-op.
    app.on_startup.append(_restore_held_on_startup)
    # Spec 049: re-detect the tunnels while serving. Inert in tests (no port set, see _start_paths).
    app.on_startup.append(_start_paths)
    app.on_startup.append(_start_gpu_lease)
    # The loop's lateness (looplag.py). The FIFTH of this app's startup hooks, not the first (aiohttp's own cleanup-context
    # hook runs ahead of them all). Its task ticks whenever a later hook yields the loop, so it measures startup too;
    # the end of startup is `_mark_startup_done`'s, the last hook here.
    app.on_startup.append(_start_loop_lag)
    app.on_startup.append(_start_memory_stamps)      # its own memory every memory_stamp_s() (memstat.py)
    app.on_startup.append(_start_status_pump)
    app.on_startup.append(_start_turn_audio_upkeep)  # his kept voice: deleted when off, pruned past its days
    app.on_startup.append(_start_second_pass)        # another reading of his turns, logged only (second_pass.py)
    app.on_startup.append(_start_final_2b)           # Cohere 2B writes his turns, behind COMMAND_BRIDGE_FINAL_ASR
    app.on_startup.append(_start_liaison_alerts)
    app.on_startup.append(_start_agent_state)
    app.on_startup.append(_start_tni)
    app.on_startup.append(_start_companion)
    app.on_startup.append(_start_front_check)
    app.on_startup.append(_prune_vision)
    app.on_startup.append(_archive_canvas_on_start)
    app.on_cleanup.append(_stop_canvas_archive)
    app.on_startup.append(_start_vision_sweep)
    app.on_cleanup.append(_stop_vision_sweep)
    app.on_startup.append(_start_pane_refresh)
    app.on_startup.append(_start_receipt_sweep)
    app.on_startup.append(_start_clip_reminders)
    app.on_startup.append(_start_live_schedule)
    # His open words on a signal's graceful shutdown (Ctrl+C), before the sockets go (2026-11-07).
    app.on_shutdown.append(_flush_on_shutdown)
    app.on_shutdown.append(_close_sockets_on_shutdown)   # after the flush: his words first, then the page
    app.on_shutdown.append(_end_canvas_streams_on_shutdown)
    app.on_shutdown.append(_end_long_requests_on_shutdown)
    app.on_startup.append(_start_stale_closer)
    app.on_cleanup.append(_stop_stale_closer)
    app.on_cleanup.append(_stop_tni)
    app.on_cleanup.append(_stop_liaison_alerts)
    app.on_cleanup.append(_stop_agent_state)
    app.on_cleanup.append(_stop_companion)
    app.on_cleanup.append(_stop_front_check)
    app.on_cleanup.append(_stop_pane_refresh)
    app.on_cleanup.append(_stop_receipt_sweep)
    app.on_cleanup.append(_stop_clip_reminders)
    app.on_cleanup.append(_stop_live_schedule)
    app.on_cleanup.append(_stop_fleet_broadcaster)
    app.on_cleanup.append(_stop_paths)
    app.on_cleanup.append(_stop_gpu_lease)
    app.on_cleanup.append(_stop_memory_stamps)
    app.on_cleanup.append(_stop_loop_lag)
    app.on_cleanup.append(_stop_status_pump)
    app.on_cleanup.append(_stop_turn_audio_upkeep)
    app.on_cleanup.append(_stop_second_pass)
    app.on_cleanup.append(_stop_final_2b)
    # LAST, and keep it last: its `startup_done` is the end of startup only because every other hook ran before it.
    app.on_startup.append(_mark_startup_done)
    return app


_CONNECTION_LOST_IN_ACCEPT = {64, 1236, 10053, 10054}
"""ERROR_NETNAME_DELETED, ERROR_CONNECTION_ABORTED, WSAECONNABORTED, WSAECONNRESET: the CLIENT went away."""


async def _serve_split(app: web.Application, host: str, lan_ip: str, port: int, ctx: Any) -> None:
    """One app, two listeners on one port: `host` (loopback, and the tunnel behind it) in plain http, the home
    Wi-Fi address in https with the kept certificate. `web.run_app` takes one ssl context for every host, so this
    is its own loop, kept to what run_app does: the same runner, the same access log, sleep, clean up."""
    import logging
    access_log = requestlog.access_log()
    if access_log.level == logging.NOTSET:
        access_log.setLevel(logging.DEBUG)
    if not access_log.hasHandlers():
        access_log.addHandler(logging.StreamHandler())
    runner = web.AppRunner(app, handle_signals=True, access_log=access_log,
                           shutdown_timeout=config.STOP_REQUEST_WAIT_S)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
        await web.TCPSite(runner, lan_ip, port, ssl_context=ctx).start()
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()


def _run_plain(app: web.Application, host: str, port: int, loop: Any) -> None:
    """Serve on `host` alone."""
    web.run_app(app, host=host, port=port, print=None, loop=loop, shutdown_timeout=config.STOP_REQUEST_WAIT_S,
                access_log=requestlog.access_log())


def _run_with_lan_tls(app: web.Application, host: str, lan_ip: str, port: int, ctx: Any, loop: Any) -> None:
    """`web.run_app`'s outer loop, for `_serve_split`: run until a graceful exit, then cancel what is left."""
    from contextlib import suppress
    main = loop.create_task(_serve_split(app, host, lan_ip, port, ctx))
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(main)
    except (web.GracefulExit, KeyboardInterrupt):
        pass
    finally:
        try:
            if not main.done():
                main.cancel()
                with suppress(asyncio.CancelledError):
                    loop.run_until_complete(main)
        finally:
            rest = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in rest:
                t.cancel()
            if rest:
                loop.run_until_complete(asyncio.gather(*rest, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()


def _steady_accept(loop: Any) -> None:
    """🔴 A CLIENT DYING MID-ACCEPT MUST NOT DEAFEN THE SERVER (2026-11-08). On Windows asyncio's proactor
    treats any OSError from accept as fatal and closes the listening socket for good, so one phone dropping
    off the network at the wrong moment leaves a process that looks alive and that no page can reach until
    a restart. Reproduced on a real `serve`: deaf after 119 reset connections, 2.1 s in. Python gives no
    hook for it, so the proactor's `accept` is wrapped: a lost connection issues the accept again and the
    event loop never sees it. Any other error is the listener's own and surfaces as before. Private API, so
    a loop without a proactor (every other platform, or a Python that renames it) is left alone."""
    proactor = getattr(loop, "_proactor", None)
    if proactor is None:
        return
    accept = proactor.accept

    def steady(listener: Any) -> asyncio.Future:
        outer: asyncio.Future = loop.create_future()

        def issue() -> None:
            try:
                inner = accept(listener)
            except OSError as exc:
                if not outer.done():
                    outer.set_exception(exc)
                return
            outer.add_done_callback(lambda _: inner.cancel() if outer.cancelled() else None)
            inner.add_done_callback(landed)

        def landed(inner: Any) -> None:
            if outer.done():
                return
            if inner.cancelled():
                outer.cancel()
                return
            exc = inner.exception()
            if exc is None:
                outer.set_result(inner.result())
            elif getattr(exc, "winerror", None) in _CONNECTION_LOST_IN_ACCEPT:
                issue()
            else:
                outer.set_exception(exc)

        issue()
        return outer

    proactor.accept = steady


def run(
    session: str = config.DEFAULT_SESSION,
    host: str = config.DEFAULT_HOST,
    port: int = config.DEFAULT_PORT,
    token: str | None = None,
    gate_enabled: bool = True,
    lan: dict[str, Any] | None = None,
    serve_flags: list[str] | None = None,
) -> None:
    session = store.resolve_session(session)   # `dev` is `main` (spec 059 FR8)
    # WHICH CODE THIS SERVE RUNS, read once now (status.code): the checkout this package was imported from.
    global SERVE_CODE
    SERVE_CODE = code_info(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # This process is the server: its timing stamps carry `server_boot`, which is what marks a restart in a timing log
    # the CLI writes into too.
    timing.mark_server()
    if token is None:
        token = os.environ.get("COMMAND_BRIDGE_TOKEN") or security.generate_token()

    is_loopback = security.ip_in_cidrs(host, config.LOOPBACK_CIDRS) or host in ("localhost",)
    if not is_loopback and not token:
        raise SystemExit(
            "refusing to bind a non-loopback interface without a token; set COMMAND_BRIDGE_TOKEN"
        )

    if lan and not token:
        raise SystemExit("refusing to listen on the home Wi-Fi without a token")
    app = build_app(session, token, gate_enabled, lan, default=config.DEFAULT_SESSION)
    # The port the tunnels forward to, for path detection (spec 049).
    app["port"] = port
    app["hosts"].listen(host)
    # SPEC 059 TC2: a runtime file for EVERY hosted session, all pointing here, so `--session <s>`
    # (and no flag at all, which is the default session) reaches this one server.
    _hub = app["state"].hub
    _hub.runtime = _runtime_record(host, port, token, lan, serve_flags)
    for _st in list(_hub.sessions.values()):
        _write_session_runtime(_st)

    # EACH ENGINE'S LOAD, STAMPED (`engine_loaded`, memstat.loading): this process's memory before and after, so the step at
    # his first speech names its owner (procyon's memory review; magnus OK). Set before the warms below,
    # which load three engines at once (each stamp says `overlapped`), on the session the memory rows go to.
    from . import memstat
    memstat.set_load_sink(_engine_load_sink(app), gpu=_gpu_used_mib)
    # Which engine's GPU pool grows (gpu_own.step, lead 3 of the GPU recycle card): a decode or a clip that moved this
    # server's own GPU by 100 MiB or more is stamped `gpu_step` on the same session.
    from . import gpu_own
    gpu_own.set_step_sink(lambda rec: timing.stamp(app["state"].session, "gpu_step", **rec))
    # Its counter query opens now, on a thread of its own (~4 s on his machine), never on a decode's path (mizar on
    # 2ea9fc9): until it is open, a read has no reading and says so.
    gpu_own.warm()
    # A voice event (a run option the GPU session refused and dropped: tts._run_once) goes to the same session.
    from . import tts as _tts_events
    _tts_events.set_event_sink(lambda stage, fields: timing.stamp(app["state"].session, stage, **fields))
    # The clock the loop-lag stamps count from (looplag.py): just before the warms, which looked to hold the loop.
    from . import looplag
    looplag.mark_started()

    # Load the voice model NOW, on a background thread, so the ~4 s load does not land on the
    # first thing the agent says. That is the worst possible place for it: the user has just
    # spoken and is waiting to learn whether any of this works. Backgrounded rather than awaited
    # so the URL is printable and the socket is accepting connections while it loads.
    threading.Thread(target=tts.warm, name="tts-warm", daemon=True).start()
    # Same reason, same shape: 4.7 s cold against 133 ms warm, and unwarmed that cost lands on the
    # very first turn. Reached through the app because the state lives there, not in this scope.
    _turn = app["state"].turn
    if _turn is not None:
        threading.Thread(target=_turn.warm, name="turn-warm", daemon=True).start()
    # Same shape again. Until it lands, and if it never does, the energy rule decides.
    _voice = app["state"].voice_model
    if _voice is not None:
        threading.Thread(target=_voice.warm, name="voice-warm", daemon=True).start()

    # flush=True: without it the banner sits in the pipe buffer when serve is launched
    # detached (which is the normal way an agent runs it), so the operator never sees the URL.
    first, then = requestlog.start_lines(host, port, token, requestlog.in_journal())
    print(first, flush=True)
    # GIVE THIS TO THE HUMAN, WHOLE (JJ). The line above is not just a status message —
    # it is the one thing the operator needs to open the page, and the `?token=` is load-bearing:
    # the page loads without it but cannot connect the microphone, so a URL handed over without it
    # looks like the tool is broken. An agent that restarts DETACHED will not see this banner and
    # must read the same URL back from `command-bridge doctor` / `status.url` instead.
    print(then, flush=True)
    print(f"  session            {session}  (active; a call with no --session goes to "
          f"{config.DEFAULT_SESSION}; hosted: {', '.join(sorted(_hub.sessions))})", flush=True)
    # The re-entry reality, stated where an agent reads it after starting the tunnel. Everything
    # here makes staying in `watch` the easy path, and a blocking watch — re-invoked by the harness
    # when a long one is backgrounded — is what re-enters you. The failure this project keeps
    # hitting is a turn that ENDS ON PROSE: answer in prose, end the turn without re-arming, and the
    # person on the phone is talking to nobody. (The watchdog job that used to guard this was
    # retired 2026-09-17.)
    print("  re-arm             end every turn in `watch` — FOREGROUND by default (it blocks and "
          "returns when he speaks); background it only while you have OTHER work or he is away", flush=True)
    print(f"  log                {store.log_path(session)}", flush=True)
    # The banner is what the operator reads before speaking, so it has to say the phrase. Without
    # this line the one thing you must know to use the tool at all was the one thing it never
    # told you — and a name set on a previous run persists, so it is not safely guessable either.
    if gate_enabled:
        print(
            f'  say                "hey {config.wake_name()}"  '
            f"(`command-bridge serve --wake <your name>` to change it)",
            flush=True,
        )
    else:
        print("  wake gate          OFF — every turn is treated as addressed", flush=True)
    # Which mechanism ends a turn, on the banner, because a silent fall back to the fixed
    # timer and a deliberate one look identical from the outside — the same reason the TTS
    # line says whether the resident path is live.
    _t = app["state"].turn
    if _t is None:
        print("  turns end on       a fixed silence timer (turn detection off)", flush=True)
    elif not turndetect.installed():
        print(f"  turns end on       a fixed {config.END_OF_UTTERANCE_MS} ms silence "
              f"(`command-bridge download turn` to use prosody instead)", flush=True)
    else:
        print("  turns end on       smart-turn — when you sound finished, not on a timer",
              flush=True)
    print(f"  tts                {tts.available()}", flush=True)
    print(
        f"  voice              speed {config.speech_speed()}x, "
        f"{config.sentence_pause()}s between sentences  (`command-bridge rate` to change and persist)",
        flush=True,
    )
    print(f"  allowlist          {', '.join(security.allowed_cidrs())}", flush=True)
    # THE WAY OUT, on the banner that starts it. This told you how to rename the assistant and how
    # to change the speech rate, and not how to shut the thing down — an audit had to find `stop`
    # by reading the whole `describe` payload. The command that starts a background process should
    # say how it ends, in the same breath.
    print(f"  stop it with       command-bridge stop --session {session}", flush=True)
    print(
        "  (a phone needs HTTPS: `tailscale serve` this port — a LAN IP will NOT work)",
        flush=True,
    )
    # Bring the canvas state up on the same server: load the persisted canvas, start its writer and
    # the voice-lane follower (spec 003). Done here, not in build_app, so it only runs on a real serve.
    from .canvas import aio as canvas_aio
    # follow=False: the canvas no longer POLLS /status for the live lane (spec 004). The voice
    # server drives it in-process from `_set_lane`, so the cross-process Follower would be a second,
    # laggier writer of the same value. Its code stays for the standalone canvas.
    restored = canvas_aio.init_canvas(session, follow=False)
    # Reconcile the default lane (spec 004): a fresh canvas starts on its own default ('main') while a
    # fresh voice session starts on the wake/default lane. Left alone they disagree until the first
    # switch, so an agent that draws to the live lane before anyone switches draws onto a lane the
    # canvas is not showing. Sync the canvas to the voice live lane once, here, where both are known.
    from .canvas import server as _canvas
    # Spec 059: the active session's canvas (each session's own; others sync on first switch).
    _act = _active(app["state"])
    _canvas.set_live(_act.lanes.current, session=_act.session)
    # Liaison mode survives a restart (spec 037): the canvas learns it before any edit arrives.
    _canvas.set_liaisons(_act.liaisons, session=_act.session)
    print(f"  canvas             {restored} frame(s) restored, on this same server", flush=True)
    loop = asyncio.new_event_loop()
    _steady_accept(loop)
    if lan:
        # ALSO the Wi-Fi address and only that one (spec 034 FR1): never 0.0.0.0, never the
        # corporate Ethernet or a VPN adapter. Same app, so the LAN gate sees every request.
        print(f"  home wi-fi         {lan['url']}  (key or token required on every route; "
              f"peers in {lan['subnet']} only; https, pin {str(lan.get('pin') or '')[:12]}…)", flush=True)
        _run_with_lan_tls(app, host, lan["ip"], port, lan_tls.server_context(lan), loop)
    else:
        _run_plain(app, host, port, loop)
