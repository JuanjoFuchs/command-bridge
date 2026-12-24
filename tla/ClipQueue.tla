---------------------------- MODULE ClipQueue ----------------------------
(***************************************************************************)
(* The clip queue of one live lane, as command_bridge/server.py runs it,   *)
(* checked against the owner's rules for it ("These rules make sense").    *)
(*                                                                         *)
(* Clips are numbered in the order the agent said them. The server holds a *)
(* clip on its lane's HOLD, puts it IN FLIGHT, sends it once its sender    *)
(* has the clip lock, and waits for a receipt; the PAGE plays what it is   *)
(* sent in order. A receipt can be late; the page can drop a clip with no  *)
(* receipt; he can talk, barge in, or make a sound that only looks like a  *)
(* barge, at any point.                                                    *)
(*                                                                         *)
(* FixA..FixS each switch one rule of the server or the page on, so TLC    *)
(* shows both that the code as it is keeps the owner's rules               *)
(* (ClipQueueCode.cfg) and that each switch is needed. Each action names   *)
(* the function it stands for; tla/covered.json lists them with a hash of  *)
(* their code, and tests/test_tla_covered.py names any that changed since  *)
(* the last check.                                                         *)
(*                                                                         *)
(* The page is command_bridge/web/shell.html. THE PHONE APP plays its own  *)
(* clips (VoiceService.kt), and this model does not stand for it.          *)
(*                                                                         *)
(* NOT MODELLED: other lanes, a second device or page, a page reload (it   *)
(* forgets what it played), a clip its agent edits or retracts, the orb    *)
(* off, a held announcement, a barge the speech detector never heard, a    *)
(* sender lost for good (PARK_MAX_S), a restart that comes while a reply   *)
(* is still being made (it waits 60 s at most; past that the half is not   *)
(* kept and its agent is told, _persist_held), a full receipt handled      *)
(* after the replay was made (Prompt rules it out; the server drops a      *)
(* replay that is not out yet, _clip_heard). A release                     *)
(* that waits for his unread turn or his mute is one that comes later,     *)
(* which any release here may do. A clip released while he is quiet and    *)
(* sent a moment after he starts to talk is judged by the release: the     *)
(* server asks once.                                                       *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS N,        \* how many clips the agent says
          FixA,     \* a barged clip is tracked until a receipt or the sweep (rule 7)
          FixB,     \* the page takes no copy of a clip it already played through (rule 3)
          FixC,     \* the lane-switch and reconnect flushes wait while he talks (rule 6)
          FixD,     \* a new clip waits behind anything held, or released and not yet sent (rule 5)
          FixE,     \* the sweep puts a clip back on the hold in the order said, not at the end (HoldInOrder)
          FixF,     \* a graceful restart keeps the clips in flight, back on the hold in order (rule 2)
          FixG,     \* a clip a disconnect left tracked counts as on the air: nothing goes out past it (NonePassesDropped)
          FixH,     \* a restart gives a barged clip its BargeFate, as the sweep would, instead of the hold (rule 7)
          FixI,     \* a clip with no receipt is not played after a newer one he heard: its agent is told (rule 5)
          FixJ,     \* a clip taken back before it was sent holds back its lane until it is on the hold again (rule 5)
          FixK,     \* a restart saves a clip taken back before it was sent, on its hold (rule 2)
          FixL,     \* a clip heard through is not replayed, though a sound cut in before its receipt came (rule 3)
          FixM,     \* a sound that seems to cut a clip older than one he heard replays nothing (rule 5)
          FixN,     \* a cut clip still being made holds back its lane until it is whole and on the hold (rule 5)
          FixO,     \* a barge puts what was said to nobody on the hold, instead of dropping it (rules 1, 2 and 7)
          FixP,     \* what was said to nobody comes back behind an older clip on the hold, not ahead of it (rule 5)
          FixQ,     \* a clip a sound cut goes back on the hold in the order said, not to its front (HoldInOrder)
          FixR,     \* the page takes no second copy of a clip it has queued or playing (rule 3)
          FixS,     \* a new clip waits behind one the page plays on after a lost connection (NonePassesDropped)
          Prompt,   \* ASSUMED, not a rule of the server: a receipt on its way is handled before anything that would ask
                    \* for it (a release, a deadline, a restart, its page going away, the words of a barge), and no clip
                    \* still plays after its deadline. Without it he can hear a clip the server has no way to know he
                    \* heard, and no rule of the server keeps the order (rule 5).
          OneFault, \* ASSUMED: a page doesn't both drop a clip in silence and lose its connection, in either order, while it
                    \* has a newer one. If it does, the newer one plays from the page, and the older one after it (rule 5).
          Sounds,  \* a barge can be a sound with no words
          BargeFate \* config.BARGE_UNHEARD_FATE, for a barged clip with no receipt by its deadline: "cut" (its agent is
                    \* told) or "return" (back on its hold, unheard)

ASSUME BargeFate \in {"cut", "return"}

Clips  == 1..N
NoClip == 0

VARIABLES next,       \* the next clip the agent will say
          composing,  \* said, waiting in _speak_now's hold loop, in order
          held,       \* state.lane_held[lane], in order
          inflight,   \* state.lane_inflight[lane], in order: released to the page or waiting for the clip lock
          unsent,     \* those of them still waiting for the lock (`sent` is False)
          released,   \* clips that have gone out from a hold: their `say` has long returned
          parking,    \* state.parking: taken back unsent, on no list until their sender puts them on the hold
          unheard,    \* clips the sweep put on the hold (`unheard`)
          heardUpTo,  \* state.lane_heard_at[lane]: the newest clip a full receipt was handled for
          gen,        \* which play of a clip its id names: a wordless barge's replay goes out under a new id
          page,       \* the page's play queue; its head is what is actually on his speaker
          inTransit,  \* receipts the page has sent that the server hasn't handled yet
          talking,    \* he is talking (reply_held / a barge holds)
          playLog,    \* full plays, in the order he heard them (the truth, not the server's belief)
          badSend,    \* a clip was released while he was talking
          barged,     \* state.barged_inflight: [clip, why], why "barge" or "disconnect"
          cut,        \* state.barge_cut: the clip a barge cut, until his words are known
          settled     \* clips the server let go of with a reason: a receipt retired them, or their agent was told

VARIABLES making,     \* clips sent as a stream, or waiting to be, whose sound is not all made yet
          whole,      \* `return_when_whole`: cut by a wordless barge while being made, back once they are whole
          away,       \* state.undelivered, in order: said while the phone's player had no route (_player_warming)
          ready       \* the player can be heard

core == <<next, composing, held, inflight, unsent, released, parking, unheard, heardUpTo, gen, page, inTransit, talking,
          playLog, badSend, barged, cut, settled>>
\* Kept by no code of the server or the page, only to say what happened:
VARIABLES refused,    \* clips he cut with words, for CutStaysCut
          outlived    \* what the page still had when it last lost its connection, for OneFault

\* After a lost connection:
VARIABLES half,       \* the clip whose first half the page still sounds: the rest of it went to the lost socket (halfClipId)
          back        \* clips in flight that the page said it still plays when it came back (`after_drop`)
hist == <<refused, outlived, half, back>>
rest == <<making, whole, away, ready, hist>>
vars == <<core, rest>>

InSeq(c, s)   == \E i \in 1..Len(s) : s[i] = c
Range(s)      == {s[i] : i \in 1..Len(s)}
Without(s, S) == SelectSeq(s, LAMBDA x : x \notin S)
InOrder(s)    == SortSeq(s, LAMBDA x, y : x < y)
SeqOf(S)      == CHOOSE s \in [1..Cardinality(S) -> S] : \A i, j \in 1..Cardinality(S) : i < j => s[i] < s[j]
Max(a, b)     == IF a > b THEN a ELSE b
Said          == 1..(next - 1)
BargedClips   == {r.clip : r \in barged}
Unbarge(c)    == {r \in barged : r.clip # c}
Heard(c)      == Cardinality({i \in 1..Len(playLog) : playLog[i].clip = c})
Play(c)       == [clip |-> c, gen |-> gen[c]]

Dropped == \E r \in barged : r.why = "disconnect"                 \* _dropped_by_page
OnAir   == inflight # <<>> \/ (FixG /\ Dropped)                   \* _on_air
Parking == (FixJ /\ parking # {}) \/ (FixN /\ whole # {})         \* _parking

\* _hold_in_order: put c on the hold in the order said, unless a copy is there already.
HoldBack(c, h) == IF InSeq(c, h) THEN h ELSE InOrder(Append(h, c))
\* _return_barge_cut: where a clip a sound cut goes.
GiveBack(c, h) == IF FixQ THEN HoldBack(c, h) ELSE <<c>> \o h

Init == /\ next = 1
        /\ composing = <<>> /\ held = <<>> /\ inflight = <<>> /\ page = <<>> /\ playLog = <<>>
        /\ unsent = {} /\ released = {} /\ parking = {} /\ unheard = {} /\ inTransit = {} /\ barged = {} /\ settled = {}
        /\ heardUpTo = 0
        /\ gen = [c \in Clips |-> 0]
        /\ talking = FALSE /\ badSend = FALSE
        /\ cut = NoClip
        /\ making = {} /\ whole = {} /\ away = <<>> /\ ready = TRUE /\ refused = {} /\ outlived = {}
        /\ half = NoClip /\ back = {}

\* handle_say -> _speak: the agent says its next clip; its first piece is made at once, the rest by Made.
Say == /\ next <= N
       /\ composing' = Append(composing, next)
       /\ next' = next + 1
       /\ UNCHANGED <<held, inflight, unsent, released, parking, unheard, heardUpTo, gen, page, inTransit, talking,
                      playLog, badSend, barged, cut, settled, rest>>

\* _speak_now after its hold loop: he is quiet, so the clip goes to the page, even while an older one is playing there,
\* unless it is `behind` one the server still has. With no player ready it waits with what was said to nobody.
Speak == /\ composing # <<>>
         /\ ~talking /\ cut = NoClip                               \* reply_held, _barge_holds
         /\ ready => away = <<>>                                   \* (the player's report sends those at once)
         /\ LET c      == Head(composing)
                behind == \/ FixD /\ (held # <<>> \/ unsent \cap released # {})
                          \/ FixG /\ Dropped
                          \/ FixS /\ Range(inflight) \cap back # {}
                          \/ Parking
            IN /\ composing' = Tail(composing)
               /\ CASE behind -> held' = Append(held, c) /\ UNCHANGED <<inflight, unsent, making, away>>
                    [] ~behind /\ ~ready -> away' = Append(away, c) /\ UNCHANGED <<held, inflight, unsent, making>>
                    [] OTHER -> /\ inflight' = Append(inflight, c)
                                /\ unsent' = unsent \cup {c}
                                /\ \E streamed \in {{}, {c}} : making' = making \cup streamed
                                /\ UNCHANGED <<held, away>>
         /\ UNCHANGED <<next, released, parking, unheard, heardUpTo, gen, page, inTransit, talking, playLog, badSend,
                        barged, cut, settled, whole, ready, hist>>

\* _send_streamed / _finish_cut: the last piece is made. A clip a wordless barge gave back goes on its hold now, whole
\* (_return_barge_cut).
Made(c) == /\ c \in making
           /\ making' = making \ {c}
           /\ whole' = whole \ {c}
           /\ IF c \in whole THEN gen' = [gen EXCEPT ![c] = @ + 1] /\ held' = GiveBack(c, held) /\ barged' = Unbarge(c)
                             ELSE UNCHANGED <<gen, held, barged>>
           /\ UNCHANGED <<next, composing, inflight, unsent, released, parking, unheard, heardUpTo, page, inTransit,
                          talking, playLog, badSend, cut, settled, away, ready, hist>>

\* The phone's player loses its route, or reports one (native_state).
Player == ready' = ~ready /\ UNCHANGED <<core, making, whole, away, hist>>

\* _release_for_player -> _flush_undelivered: what was said to nobody joins the hold and plays. `kept`: a barge holds the
\* lane, or he said something to it that it has not read, so the hold stays and only these go (_hold_kept).
Return == /\ ready /\ away # <<>>
          /\ away' = <<>>
          /\ \E kept \in {TRUE, talking \/ cut # NoClip} :
                held' = IF kept /\ ~FixP THEN away \o held ELSE InOrder(held \o away)
          /\ UNCHANGED <<next, composing, inflight, unsent, released, parking, unheard, heardUpTo, gen, page, inTransit,
                         talking, playLog, badSend, barged, cut, settled, making, whole, ready, hist>>

\* _send_clip: the oldest sender waiting gets the clip lock, and the header and bytes go to the page. A stream keeps the
\* lock until it is whole, or cut. The page looks at the header: a clip it played through it refuses, and answers `already`,
\* which the server reads as a full receipt (refuseHeard); one it still has it refuses too, and the one receipt at its end
\* answers for both (refuseHeld).
Send == /\ unsent # {}
        /\ (Range(inflight) \ unsent) \cap making = {}
        /\ LET c     == Head(SelectSeq(inflight, LAMBDA x : x \in unsent))
               heard == FixB /\ Play(c) \in Range(playLog)
               has   == FixR /\ Play(c) \in Range(page)
           IN /\ unsent' = unsent \ {c}
              /\ page' = IF heard \/ has THEN page ELSE Append(page, Play(c))
              /\ inTransit' = IF heard THEN inTransit \cup {[play |-> Play(c), through |-> TRUE]} ELSE inTransit
        /\ UNCHANGED <<next, composing, held, inflight, released, parking, unheard, heardUpTo, gen, talking,
                       playLog, badSend, barged, cut, settled, rest>>

\* _park_handed_back: the sender of a clip taken back unsent gets the lock, and puts it on the hold.
Park(c) == /\ c \in parking \ making
           /\ parking' = parking \ {c}
           /\ held' = HoldBack(c, held)
           /\ UNCHANGED <<next, composing, inflight, unsent, released, unheard, heardUpTo, gen, page, inTransit, talking,
                          playLog, badSend, barged, cut, settled, rest>>

\* He starts or stops talking. An utterance still being read counts as talking (`speech_pending`), so a barge is decided
\* first.
Talk == /\ cut = NoClip
        /\ talking' = ~talking
        /\ UNCHANGED <<next, composing, held, inflight, unsent, released, parking, unheard, heardUpTo, gen, page,
                       inTransit, playLog, badSend, barged, cut, settled, rest>>

\* The page plays the head of its queue through and sends a `played` receipt.
PagePlays == /\ page # <<>> /\ Head(page).clip \notin making /\ half = NoClip
             /\ page' = Tail(page)
             /\ playLog' = Append(playLog, Head(page))
             /\ inTransit' = inTransit \cup {[play |-> Head(page), through |-> TRUE]}
             /\ UNCHANGED <<next, composing, held, inflight, unsent, released, parking, unheard, heardUpTo, gen, talking,
                            badSend, barged, cut, settled, rest>>

\* The page drops the head of its queue with no receipt (the app's WebView, a channel that reads closed).
PageDrops == /\ page # <<>> /\ half = NoClip
             /\ OneFault => \A p \in outlived \cap Range(page) : p.clip <= Head(page).clip
             /\ page' = Tail(page)
             /\ UNCHANGED <<next, composing, held, inflight, unsent, released, parking, unheard, heardUpTo, gen, inTransit,
                            talking, playLog, badSend, barged, cut, settled, rest>>

\* _on_control `played` -> _clip_heard: every copy with that id is retired. Heard through, it also says how far he is, and
\* an older clip the sweep put back is not played any more. A receipt for an earlier id than the clip's finds nothing.
Receipt(r) ==
    /\ r \in inTransit
    /\ inTransit' = inTransit \ {r}
    /\ LET c     == r.play.clip
           known == r.play.gen = gen[c] /\ (InSeq(c, inflight) \/ InSeq(c, held) \/ c \in BargedClips)
           upTo  == IF known /\ r.through THEN Max(heardUpTo, c) ELSE heardUpTo
           late  == IF FixI /\ known /\ r.through THEN {x \in Range(held) \cap unheard : x < upTo} \ {c} ELSE {}
       IN IF r.play.gen # gen[c]
             THEN UNCHANGED <<held, inflight, unsent, unheard, heardUpTo, barged, settled>>
             ELSE /\ heardUpTo' = upTo
                  /\ held' = Without(held, late \cup {c})
                  /\ inflight' = Without(inflight, {c})
                  /\ unsent' = unsent \ {c}
                  /\ unheard' = unheard \ (late \cup {c})
                  /\ barged' = Unbarge(c)
                  /\ settled' = settled \cup late \cup {c}
    /\ cut' = IF FixL /\ r.through /\ cut = r.play.clip /\ r.play.gen = gen[cut] THEN NoClip ELSE cut
    /\ UNCHANGED <<next, composing, released, parking, gen, page, talking, playLog, badSend, rest>>

\* The page loses its socket and opens another. It keeps its queue and plays on; what it plays through with no socket sends
\* no receipt, but it remembers it. A reply still being made gets no more pieces, so it is closed (dropHalfReply); if it was
\* the one on the speaker, what the page has of it sounds on (`half`), with the rest of the queue behind it.
\* Skipped: the server has a clip still to send that is older than one on the page (OneFault).
Skipped == \E p \in Range(page) : \E c \in 1..(p.clip - 1) :
              /\ c \in Range(held) \cup Range(inflight) \cup parking \cup BargedClips
              /\ Play(c) \notin Range(page) \cup Range(playLog)
Outage  == LET kept == SelectSeq(page, LAMBDA p : p.clip \notin making)
               cutUp == {p.clip : p \in {q \in Range(page) : q.clip \in making}}     \* the last on the page, at most one
           IN
           /\ OneFault => ~Skipped
           /\ \E k \in 0..Len(kept) :
                 /\ playLog' = playLog \o SubSeq(kept, 1, k)
                 /\ page' = SubSeq(kept, k + 1, Len(kept))
                 /\ outlived' = Range(page')
                 /\ half' \in {NoClip} \cup (IF half # NoClip THEN (IF k = 0 THEN {half} ELSE {})
                                                              ELSE (IF k = Len(kept) THEN cutUp ELSE {}))

\* _still_playing: the page's hello names the clip on its speaker, and that one is in flight again. `h` and `b` are the hold
\* and barged_inflight as the outage left them.
Names   == IF half' # NoClip THEN half'
           ELSE IF page' # <<>> /\ Head(page').gen = gen[Head(page').clip] THEN Head(page').clip ELSE NoClip
Hello(h, b) == LET c     == Names
                   known == c # NoClip /\ (InSeq(c, h) \/ [clip |-> c, why |-> "disconnect"] \in b)
               IN /\ held' = IF known THEN Without(h, {c}) ELSE h
                  /\ barged' = IF known THEN b \ {[clip |-> c, why |-> "disconnect"]} ELSE b
                  /\ inflight' = IF known THEN <<c>> ELSE <<>>
                  /\ unheard' = IF known THEN unheard \ {c} ELSE unheard
                  /\ back' = IF known THEN {c} ELSE {}

\* finishClip -> _half_ended: the half has sounded to its end. The clip is one a disconnect left again, due now.
HalfEnded == /\ half # NoClip
             /\ half' = NoClip
             /\ IF InSeq(half, inflight) /\ half \notin unsent
                   THEN /\ inflight' = Without(inflight, {half})
                        /\ barged' = Unbarge(half) \cup {[clip |-> half, why |-> "disconnect"]}
                   ELSE UNCHANGED <<inflight, barged>>
             /\ UNCHANGED <<next, composing, held, unsent, released, parking, unheard, heardUpTo, gen, page, inTransit,
                            talking, playLog, badSend, cut, settled, making, whole, away, ready, refused, outlived, back>>

\* _return_inflight, shared by a barge and a page going away. What the server takes as playing stays tracked until a
\* receipt or the sweep (FixA); what was queued behind it goes back on the hold; what was not sent yet is only marked, and
\* its sender parks it.
SentFlight == Without(inflight, unsent)
Playing    == IF SentFlight # <<>> THEN Head(SentFlight) ELSE NoClip
HeldAfter(said)   == IF said = <<>> THEN Without(SentFlight, {Playing}) \o held
                                    ELSE InOrder(Without(SentFlight, {Playing}) \o held \o said)
BargedAfter(why)  == IF FixA /\ Playing # NoClip THEN Unbarge(Playing) \cup {[clip |-> Playing, why |-> why]} ELSE barged
TakeOff == unsent' = {} /\ parking' = parking \cup unsent

\* _maybe_barge: he talks over it, or a sound does. The page stops, empties its queue, and sends a cut receipt for what it was
\* playing; the clip the server takes as playing is kept aside until his words are known.
Barge == /\ TakeOff
         /\ held' = HeldAfter(IF FixO THEN away ELSE <<>>) /\ barged' = BargedAfter("barge") /\ inflight' = <<>>
         /\ away' = <<>> /\ page' = <<>> /\ half' = NoClip
         /\ talking' = TRUE
         /\ cut' = Playing
         /\ inTransit' = CASE half # NoClip -> inTransit \cup {[play |-> Play(half), through |-> FALSE]}
                           [] half = NoClip /\ page # <<>> -> inTransit \cup {[play |-> Head(page), through |-> FALSE]}
                           [] OTHER -> inTransit
         /\ UNCHANGED <<next, composing, released, unheard, heardUpTo, gen, playLog, badSend, settled, making, whole, ready,
                        refused, outlived, back>>

\* _settle_barge_cut: words, and the clip stays dropped...
SettleWorded == /\ cut # NoClip
                /\ cut' = NoClip
                /\ refused' = refused \cup {cut}
                /\ UNCHANGED <<next, composing, held, inflight, unsent, released, parking, unheard, heardUpTo, gen, page,
                               inTransit, talking, playLog, badSend, barged, settled, making, whole, away, ready,
                               outlived, half, back>>

\* ...none, and it goes back on its hold under a new id, to play again from the start (_return_barge_cut).
SettleWordless == /\ Sounds /\ cut # NoClip
                  /\ Prompt => inTransit = {}
                  /\ cut' = NoClip
                  /\ CASE FixM /\ cut < heardUpTo ->               \* the barge still tracks it, and gives it its fate
                               UNCHANGED <<gen, barged, held, whole>>
                       [] ~(FixM /\ cut < heardUpTo) /\ cut \in making ->                            \* return_when_whole
                               /\ whole' = whole \cup {cut}
                               /\ barged' = IF FixN THEN Unbarge(cut) ELSE barged
                               /\ UNCHANGED <<gen, held>>
                       [] OTHER -> /\ gen' = [gen EXCEPT ![cut] = @ + 1]
                                   /\ barged' = Unbarge(cut)
                                   /\ held' = GiveBack(cut, held)
                                   /\ UNCHANGED whole
                  /\ UNCHANGED <<next, composing, inflight, unsent, released, parking, unheard, heardUpTo, page, inTransit,
                                 talking, playLog, badSend, settled, making, away, ready, hist>>

\* The page's socket goes away mid-clip (_return_inflight_on_disconnect): no receipt comes from it. It is back at once: what
\* the server would do in between, it may do after.
Disconnect == /\ Prompt => inTransit = {}
              /\ TakeOff
              /\ Outage
              /\ Hello(HeldAfter(<<>>), BargedAfter("disconnect"))
              /\ UNCHANGED <<next, composing, released, heardUpTo, gen, inTransit, talking, badSend, cut,
                             settled, making, whole, away, ready, refused>>

\* _return_overdue: a deadline passed with no receipt handled. The deadline is a guess, so the receipt may be on its way.
\* A clip released and never sent has one too; one the agent just said has none until it is out.
Overdue(c) == IF FixI /\ c \notin unsent /\ c < heardUpTo
                 THEN settled' = settled \cup {c} /\ UNCHANGED <<held, unheard>>
                 ELSE /\ held' = IF FixE \/ InSeq(c, held) THEN HoldBack(c, held) ELSE Append(held, c)
                      /\ unheard' = unheard \cup {c}
                      /\ UNCHANGED settled
Sweep(c) == /\ Prompt => inTransit = {} /\ ~InSeq(Play(c), page) /\ half # c
            /\ InSeq(c, inflight) /\ c \notin (unsent \ released) /\ c \notin making
            /\ Overdue(c)
            /\ inflight' = Without(inflight, {c})
            /\ unsent' = unsent \ {c}
            /\ UNCHANGED <<next, composing, released, parking, heardUpTo, gen, page, inTransit, talking, playLog, badSend,
                           barged, cut, rest>>

\* ...and a barged clip gets BargeFate; one a disconnect left goes the way of any late clip.
SweepBarged(r) == /\ Prompt => inTransit = {}
                  /\ r \in barged /\ (r.why = "disconnect" => r.clip \notin making)
                  /\ barged' = barged \ {r}
                  /\ IF r.why = "barge" /\ BargeFate = "cut" THEN settled' = settled \cup {r.clip} /\ UNCHANGED <<held, unheard>>
                                                             ELSE Overdue(r.clip)
                  /\ UNCHANGED <<next, composing, inflight, unsent, released, parking, heardUpTo, gen, page, inTransit,
                                 talking, playLog, badSend, cut, rest>>

\* _flush_lane_held: the oldest held clip is released, when nothing is on the air.
Flush == /\ Prompt => inTransit = {}
         /\ ~OnAir /\ ~Parking /\ ready
         /\ held # <<>>
         /\ held' = Tail(held)
         /\ inflight' = Append(inflight, Head(held))
         /\ unsent' = unsent \cup {Head(held)}
         /\ released' = released \cup {Head(held)}
         /\ unheard' = unheard \ {Head(held)}
         /\ badSend' = (badSend \/ talking)
         /\ back' = back \ {Head(held)}
         /\ UNCHANGED <<next, composing, parking, heardUpTo, gen, page, inTransit, talking, playLog, barged, cut, settled,
                        making, whole, away, ready, refused, outlived, half>>

\* _release_live_hold and _release_next: his turn ended, or a receipt came. Neither goes past a barge still undecided.
ReleaseLiveHold == ~talking /\ cut = NoClip /\ Flush

\* The flush of a lane switch or a reconnect asks only whether he is talking.
SwitchFlush == (FixC => ~talking) /\ Flush

\* stop --restart -> _persist_held: the holds are saved, with the clips in flight and tracked (FixF). To the page
\* it is a lost connection like any other (Outage); receipts on the way are lost. A clip on its way back to the
\* hold is on no list, so without FixK it is not saved: its `say` fails and tells its agent, unless it came from a hold.
\* It waits for what is being made (handle_shutdown), and what was said to nobody is saved as it is.
Restart == /\ Prompt => inTransit = {}
           /\ making = {}
           /\ LET gone  == IF FixH /\ BargeFate = "cut" THEN {r.clip : r \in {q \in barged : q.why = "barge"}} ELSE {}
                  flying == Range(inflight) \cup (BargedClips \ gone) \cup (IF FixK THEN parking \cap released ELSE {})
                  late   == IF FixI THEN {c \in flying \ (unsent \cup parking) : c < heardUpTo} ELSE {}
              IN /\ Outage
                 /\ Hello(IF FixF THEN InOrder(held \o SeqOf(((flying \ late) \ Range(held)))) ELSE held, {})
                 /\ settled' = settled \cup gone \cup late \cup (parking \ released)
           /\ unsent' = {} /\ parking' = {} /\ inTransit' = {}
           /\ cut' = NoClip /\ heardUpTo' = 0
           /\ UNCHANGED <<next, composing, released, gen, talking, badSend, making, whole, away, ready, refused>>

Next == \/ Say \/ Speak \/ Send \/ Talk \/ PagePlays \/ PageDrops \/ Player \/ Return
        \/ Barge \/ SettleWorded \/ SettleWordless \/ Disconnect \/ ReleaseLiveHold \/ SwitchFlush \/ Restart
        \/ HalfEnded
        \/ (\E c \in Clips : Made(c)) \/ (\E c \in Clips : Park(c)) \/ (\E c \in Clips : Sweep(c))
        \/ \E r \in inTransit : Receipt(r)
        \/ \E r \in barged : SweepBarged(r)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* The owner's rules, as invariants.                                       *)

\* Rules 1 and 7: every clip said is still somewhere the server can deliver or report it, or was let go with a reason.
NothingLostUntold == \A c \in Said :
                        \/ InSeq(c, composing) \/ InSeq(c, held) \/ InSeq(c, inflight) \/ c \in parking
                        \/ c \in BargedClips \/ c \in settled \/ cut = c \/ InSeq(c, away) \/ c \in making
                        \/ \E r \in inTransit : r.play.clip = c
                        \/ Heard(c) >= 1

\* Rule 3: no clip plays through twice.
NoClipTwice == \A c \in Clips : Heard(c) <= 1

\* Rule 5: he hears an agent's clips in the order it said them.
InOrderSaid == \A i, j \in 1..Len(playLog) : i < j => playLog[i].clip <= playLog[j].clip

\* ...and the hold is in that order too. A clip behind a newer one there would not play late (FixI): it would not play at all.
HoldInOrder == \A i, j \in 1..Len(held) : i < j => held[i] < held[j]

\* ...and while a clip its page dropped by going away waits for its deadline, no newer one is out: that one would play, and
\* the older one would then only be told as missed (FixI). The one the page named when it came back is no newer one going
\* out: the page has it because the older one had its turn.
NonePassesDropped == \A r \in barged : r.why = "disconnect" => \A c \in Range(inflight) \ back : c < r.clip

\* Rule 6: nothing starts while he is talking.
NothingIntoHim == ~badSend

\* Rule 7: a clip he talked over is cut, and its agent told; the server never sends it again.
CutStaysCut == refused \cap (Range(held) \cup Range(inflight)) = {}

\* Not a rule: checked as an invariant it must be VIOLATED, which shows a history where he hears every clip exists.
NotAllHeard == ~(\A c \in Clips : Heard(c) >= 1)

\* Keeps the search finite: a clip can cycle (dropped, swept, replayed) without end.
Bounds == /\ \A c \in Clips : gen[c] <= 1
          /\ Len(playLog) <= N + 1
          /\ Len(page) <= N
          /\ Cardinality(inTransit) <= 2
=============================================================================
