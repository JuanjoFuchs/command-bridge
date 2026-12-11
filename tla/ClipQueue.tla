---------------------------- MODULE ClipQueue ----------------------------
(***************************************************************************)
(* The clip queue of one live lane, as command_bridge/server.py runs it,   *)
(* checked against JJ's rules ("These rules make                           *)
(* sense"). Step 3 of the TLA+ trial: steps 1-2 were the rules and the     *)
(* randomized checks (tests/test_props_clip_queue.py), which found gaps A-D.*)
(*                                                                         *)
(* Clips are numbered in the order the agent said them. The server holds a *)
(* clip on its lane's HOLD, sends it (IN FLIGHT until a receipt), and the  *)
(* PAGE plays what it is sent in order. A receipt can be late; the page can *)
(* drop a clip with no receipt; he can talk or barge in at any point.      *)
(*                                                                         *)
(* FixA..FixD switch on the fix for each gap, so TLC checks the design as  *)
(* it is today (all FALSE, ClipQueueToday.cfg) and as fixed (all TRUE,     *)
(* ClipQueueFixed.cfg). Each action names the server function it stands   *)
(* for; the model keeps only what decides the rules.                       *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS N,        \* how many clips the agent says
          FixA,     \* a barged clip stays in flight until a receipt or the sweep (rule 7)
          FixB,     \* the page never plays through an id it already played through (rule 3)
          FixC,     \* the lane-switch and reconnect flushes wait while he talks (rule 6)
          FixD,     \* a new live clip waits behind anything held or in flight (rule 5)
          FixE,     \* the sweep puts a clip back on the hold in the order said, not at the end (rule 5).
                    \* Found by this model, not by step 2: with FixD in, the sweep's append is what breaks rule 5.
          FixF,     \* a graceful restart keeps the clips in flight, back on the hold in order (rule 2)
          Store,    \* where FixA keeps the clip a barge or disconnect took off the air:
                    \*   "inflight": still in lane_inflight (the design steps 3-4 checked);
                    \*   "separate": its own store, state.barged_inflight, as procyon's fix branch does it.
                    \* vela 12-01 19:55 (mintaka's pre-read): a green rule 5 under "inflight" says nothing about
                    \* clips coming back from the separate store, which is the shape of gap G.
          BargeFate,\* config.BARGE_UNHEARD_FATE, for a BARGED clip with no receipt by its deadline: "cut" (retired as
                    \* cut, its agent told; magnus 12-01 17:23:09) or "return" (back on its hold, unheard)
          FixG,     \* with Store = "separate": a clip a DISCONNECT left there counts as on the air, so nothing is
                    \* released past it (`_dropped_by_page` in `_on_air` and the live-say hold, 1850e08's branch)
          FixH      \* a restart gives a BARGED record its BargeFate, as the sweep would, instead of the hold. Found
                    \* by this model once it had the separate store: a barge record never counts as on the air, so
                    \* clips said after it may already have played, and the hold then plays it after them (rule 5).

ASSUME Store \in {"inflight", "separate"} /\ BargeFate \in {"cut", "return"}

Clips  == 1..N
NoClip == 0

VARIABLES next,       \* the next clip the agent will say
          composing,  \* said, waiting in _speak_now's hold loop; in order, since _SYNTH_GATE serializes synthesis
                      \* and a clip's id (its "said" order) is made when its synthesis ends
          held,       \* state.lane_held[lane], in order
          inflight,   \* state.lane_inflight[lane]: sent, no receipt yet; its head is state.playing_clip
          page,       \* the page's play queue; its head is what is actually on his speaker
          inTransit,  \* receipts the page has sent that the server hasn't handled yet
          heard,      \* how many times each clip played through to him (the truth, not the server's belief)
          retired,    \* clips a receipt (full or cut) retired on the server
          talking,    \* he is talking (reply_held / a barge holds)
          playLog,    \* full plays, in the order he heard them
          badSend,    \* a clip was sent while he was talking
          barged,     \* state.barged_inflight (Store = "separate"): [clip |-> c, why |-> "barge" | "disconnect"]
          told        \* clips retired as cut with nothing heard, their agent told (`_barged_unheard`)

vars == <<next, composing, held, inflight, page, inTransit, heard, retired, talking, playLog, badSend, barged, told>>

InSeq(c, s)   == \E i \in 1..Len(s) : s[i] = c
Remove(s, c)  == SelectSeq(s, LAMBDA x : x # c)
Said          == 1..(next - 1)
InOrder(s)    == SortSeq(s, LAMBDA x, y : x < y)
BargedClips   == {r.clip : r \in barged}
SeqOf(S)      == CHOOSE s \in [1..Cardinality(S) -> S] : \A i, j \in 1..Cardinality(S) : i < j => s[i] < s[j]
Unbarge(c)    == {r \in barged : r.clip # c}

\* _on_air: something is on his speaker or may still be. With FixG, that includes a clip a disconnect left tracked.
OnAir == inflight # <<>> \/ (FixG /\ \E r \in barged : r.why = "disconnect")

\* _hold_in_order: put c on the hold in the order said, unless a copy is there already.
HoldBack(c, h) == IF InSeq(c, h) THEN h ELSE InOrder(Append(h, c))

\* _send_clip: the header and bytes go to the page; the clip is in flight until a receipt.
SendNow(c) == /\ inflight' = Append(inflight, c)
              /\ page'     = Append(page, c)
              /\ badSend'  = (badSend \/ talking)

Init == /\ next = 1
        /\ composing = <<>>
        /\ held = <<>>
        /\ inflight = <<>>
        /\ page = <<>>
        /\ inTransit = {}
        /\ heard = [c \in Clips |-> 0]
        /\ retired = {}
        /\ talking = FALSE
        /\ playLog = <<>>
        /\ badSend = FALSE
        /\ barged = {}
        /\ told = {}

\* handle_say -> _speak: the agent says its next clip; synthesis is instant here.
Say == /\ next <= N
       /\ composing' = Append(composing, next)
       /\ next' = next + 1
       /\ UNCHANGED <<held, inflight, page, inTransit, heard, retired, talking, playLog, badSend, barged, told>>

\* _speak_now after its hold loop: he is quiet, so the clip goes out live (today, even past older held clips: gap D).
Speak == /\ composing # <<>>
         /\ ~talking
         /\ LET c == Head(composing) IN
            /\ composing' = Tail(composing)
            /\ IF FixD /\ (held # <<>> \/ OnAir)
                  THEN /\ held' = Append(held, c)
                       /\ UNCHANGED <<inflight, page, badSend>>
                  ELSE /\ SendNow(c)
                       /\ UNCHANGED held
            /\ UNCHANGED <<next, inTransit, heard, retired, talking, playLog, barged, told>>

\* He starts or stops talking.
Talk == /\ talking' = ~talking
        /\ UNCHANGED <<next, composing, held, inflight, page, inTransit, heard, retired, playLog, badSend, barged, told>>

\* The page plays the head of its queue through and sends a `played` receipt.
PagePlays == /\ page # <<>>
             /\ LET c == Head(page) IN
                  /\ page' = Tail(page)
                  /\ IF FixB /\ heard[c] >= 1
                        THEN UNCHANGED <<heard, playLog>>
                        ELSE /\ heard' = [heard EXCEPT ![c] = @ + 1]
                             /\ playLog' = Append(playLog, c)
                  /\ inTransit' = inTransit \cup {c}
             /\ UNCHANGED <<next, composing, held, inflight, retired, talking, badSend, barged, told>>

\* The page drops the head of its queue with no receipt (the app's WebView, a channel that reads closed).
PageDrops == /\ page # <<>>
             /\ page' = Tail(page)
             /\ UNCHANGED <<next, composing, held, inflight, inTransit, heard, retired, talking, playLog, badSend,
                            barged, told>>

\* _on_control `played` -> _clip_played retires every copy by id; then _release_next sends the next held clip
\* if nothing is on the air and he is quiet.
Receipt(c) == /\ c \in inTransit
              /\ inTransit' = inTransit \ {c}
              /\ retired' = retired \cup {c}
              /\ barged' = Unbarge(c)                    \* "a clip he barged over: its receipt is its fate"
              /\ LET inf == Remove(inflight, c)
                     hd  == Remove(held, c)
                     air == inf # <<>> \/ (FixG /\ \E r \in Unbarge(c) : r.why = "disconnect")
                 IN IF ~air /\ hd # <<>> /\ ~talking
                       THEN /\ held' = Tail(hd)
                            /\ inflight' = <<Head(hd)>>
                            /\ page' = Append(page, Head(hd))
                            /\ UNCHANGED badSend
                       ELSE /\ held' = hd
                            /\ inflight' = inf
                            /\ UNCHANGED <<page, badSend>>
              /\ UNCHANGED <<next, composing, heard, talking, playLog, told>>

\* _return_inflight, shared by a barge (track="barge") and a page disconnecting (track="disconnect"): the page's
\* queue is gone; the server hands back what was in flight behind its `playing_clip`. Today that clip is counted heard
\* and its record cleared (gap A). With FixA it is still tracked until a receipt or the sweep: in flight
\* (Store = "inflight") or in barged_inflight (Store = "separate"), and lane_inflight is cleared.
TakeOff(why) ==
    LET p    == IF inflight # <<>> THEN Head(inflight) ELSE NoClip
        rest == IF inflight # <<>> THEN Tail(inflight) ELSE <<>>
    IN /\ page' = <<>>
       /\ held' = rest \o held
       /\ IF FixA /\ p # NoClip /\ Store = "separate"
             THEN /\ inflight' = <<>>
                  /\ barged' = Unbarge(p) \cup {[clip |-> p, why |-> why]}
             ELSE /\ inflight' = IF FixA /\ p # NoClip THEN <<p>> ELSE <<>>
                  /\ UNCHANGED barged

\* Barge-in: he talks over it; the page stops and sends a cut receipt for what it was actually playing.
Barge == LET onPage == IF page # <<>> THEN Head(page) ELSE NoClip
         IN /\ TakeOff("barge")
            /\ talking' = TRUE
            /\ inTransit' = IF onPage # NoClip THEN inTransit \cup {onPage} ELSE inTransit
            /\ UNCHANGED <<next, composing, heard, retired, playLog, badSend, told>>

\* The page's socket goes away mid-clip (_on_disconnect, vela 12-01 17:46:38): no receipt comes from it.
Disconnect == /\ TakeOff("disconnect")
              /\ UNCHANGED <<next, composing, inTransit, heard, retired, talking, playLog, badSend, told>>

\* _receipt_sweep_loop -> _return_overdue: a clip's deadline passed with no receipt handled, so it goes back on the
\* hold, unheard. The deadline is a guess at when it finished, so it can pass while the receipt is still on its way.
Sweep(c) == /\ InSeq(c, inflight)
            /\ inflight' = Remove(inflight, c)
            /\ held' = IF InSeq(c, held) THEN held
                       ELSE IF FixE THEN InOrder(Append(held, c))
                       ELSE Append(held, c)                                  \* held.append in _return_overdue
            /\ UNCHANGED <<next, composing, page, inTransit, heard, retired, talking, playLog, badSend, barged, told>>

\* _return_overdue's first loop: a barged_inflight record past its deadline. A barge gets BargeFate; a disconnect
\* always goes back on its hold, in the order said (_hold_in_order).
SweepBarged(r) == /\ r \in barged
                  /\ barged' = barged \ {r}
                  /\ IF r.why = "barge" /\ BargeFate = "cut"
                        THEN /\ told' = told \cup {r.clip}
                             /\ UNCHANGED held
                        ELSE /\ held' = HoldBack(r.clip, held)
                             /\ UNCHANGED told
                  /\ UNCHANGED <<next, composing, inflight, page, inTransit, heard, retired, talking, playLog, badSend>>

\* _release_live_hold: his turn ended, nothing is on the air: the oldest held clip goes.
ReleaseLiveHold == /\ ~talking
                   /\ ~OnAir
                   /\ held # <<>>
                   /\ SendNow(Head(held))
                   /\ held' = Tail(held)
                   /\ UNCHANGED <<next, composing, inTransit, heard, retired, talking, playLog, barged, told>>

\* _flush_lane_held from a lane switch (or the reconnect flush): today it doesn't check his talking (gap C).
SwitchFlush == /\ FixC => ~talking
               /\ ~OnAir
               /\ held # <<>>
               /\ SendNow(Head(held))
               /\ held' = Tail(held)
               /\ UNCHANGED <<next, composing, inTransit, heard, retired, talking, playLog, barged, told>>

\* stop --restart -> handle_shutdown: _persist_held saves lane_held (and undelivered), the process dies, the next one
\* restores it. The page loses its socket and its queue; receipts on the way are lost; nothing is in flight after.
\* Today lane_inflight is not saved (gap F); FixF puts it back on the hold first, in the order said, and the
\* barged_inflight records with it.
\* With FixH a barge record whose fate is "cut" is cut here and its agent told, as the sweep would do.
Restart == /\ LET cut    == IF FixH /\ BargeFate = "cut" THEN {r.clip : r \in {q \in barged : q.why = "barge"}}
                             ELSE {}
                 flying == SeqOf({inflight[i] : i \in 1..Len(inflight)} \cup (BargedClips \ cut))
              IN /\ held' = IF FixF THEN InOrder(held \o SelectSeq(flying, LAMBDA x : ~InSeq(x, held)))
                                    ELSE held
                 /\ told' = told \cup cut
           /\ inflight' = <<>>
           /\ page' = <<>>
           /\ inTransit' = {}
           /\ barged' = {}
           /\ UNCHANGED <<next, composing, heard, retired, talking, playLog, badSend>>

Next == \/ Say
        \/ Restart
        \/ Speak
        \/ Talk
        \/ PagePlays
        \/ PageDrops
        \/ \E c \in Clips : Receipt(c)
        \/ Barge
        \/ Disconnect
        \/ \E c \in Clips : Sweep(c)
        \/ \E r \in barged : SweepBarged(r)
        \/ ReleaseLiveHold
        \/ SwitchFlush

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* JJ's rules, as invariants.                                              *)

\* Rules 1 and 7: every clip said is still somewhere the server can deliver or report it, or a receipt is on its
\* way or has retired it, or he heard it. Otherwise the server let go of it with no receipt: gone, nobody told.
NothingLostUntold == \A c \in Said :
                        \/ InSeq(c, composing)
                        \/ InSeq(c, held) \/ InSeq(c, inflight) \/ InSeq(c, page)
                        \/ c \in inTransit \/ c \in retired
                        \/ c \in BargedClips \/ c \in told
                        \/ heard[c] >= 1

\* Rule 3: no clip plays through twice.
NoClipTwice == \A c \in Clips : heard[c] <= 1

\* Rule 5: he hears an agent's clips in the order it said them.
InOrderSaid == \A i, j \in 1..Len(playLog) : i < j => playLog[i] <= playLog[j]

\* Rule 6: nothing starts while he is talking.
NothingIntoHim == ~badSend

\* Not a rule: a sanity check that the design isn't safe only because nothing plays. Checked as an invariant, it must
\* be VIOLATED, which shows a history where he hears every clip, in order, exists.
NotAllHeard == ~(\A c \in Clips : heard[c] >= 1)

\* Keeps the search finite: a clip can cycle (dropped, swept, replayed) without end.
Bounds == /\ \A c \in Clips : heard[c] <= 2
          /\ Len(page) <= N + 1
          /\ Len(held) <= N + 1
          /\ Len(inflight) <= N + 1
          /\ Len(playLog) <= N + 2
=============================================================================
