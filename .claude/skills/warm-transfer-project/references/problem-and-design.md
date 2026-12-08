# The problem, Synthio's design, failure cases, race discussion

Running example (synthetic personas only): **Ravi** = patient/caller, **Aria** = AI agent, **Priya** = human nurse.

## The problem in plain words

Ravi calls. Aria answers. Ravi says "I started drug X last week and I feel dizzy" — possible adverse event, a human must take over.

- **Cold transfer** (bad): connect Ravi straight to Priya; she knows nothing, Ravi repeats everything.
- **Warm transfer** (goal): hold Ravi with music → Aria briefs Priya privately → connect Ravi and Priya → Aria steps aside.

Hard part: the briefing must stay private, Ravi must never sit in dead silence, and anything can fail at any moment.

## How LiveKit audio works (needed for everything)

- A call is a **room**. Each participant **publishes** tracks and **subscribes** to tracks.
- Being in the room ≠ hearing everyone. You hear only tracks you are subscribed to. Subscriptions can change live (server API `UpdateSubscriptions`, or client `set_subscribed`).
- Aria publishes **two tracks from the start**: `aria-voice` and `hold-music`, so a transfer never waits for a publish.

## Synthio's design ("Anatomy of a Warm Transfer", Shashank Tyagi, 29 Sep 2026)

- **One room, not two.** Phases are just different subscription sets. Nothing migrates between rooms/nodes, so behaviour is the same on 1 node or 20.
- Phases and who hears whom:

| Phase | Ravi hears | Aria hears | Priya hears |
|---|---|---|---|
| TALKING | aria-voice | ravi-voice | — (not in room) |
| HOLD (and dialing) | hold-music | nobody (so she does not transcribe music) | — |
| BRIEFING | hold-music | priya-voice | aria-voice |
| CONNECTED | priya-voice | nobody (parked, stays in room as backup) | ravi-voice |
| CANCEL | back to TALKING settings | | |

- **Ordering matters.** Hold: unsubscribe Ravi from aria-voice *before* subscribing music. Connect: subscribe Ravi to priya-voice *before* removing music (no dead air).
- **Cancel is legal from every phase** and restores TALKING. All failure paths resolve to cancel, so Ravi always ends with a human or Aria.
- **Subscriptions are not persisted by the media server.** Rebuilds (deploys, autoscaling, WebRTC reconnects, scheduled actions) restore defaults (everyone hears everyone). Nothing logs it → Ravi on hold could hear the briefing.
- **Fix:** store intended routing **outside** the media server, keyed by **participant identity** (not track id — track ids change on republish), and **reconcile** after every event that can rebuild session state.
- Silent human fires no event → a **deadline timer** per briefing triggers handback.
- Briefing prompt is remapped (Aria knows she talks to a colleague). Parked Aria's idle prompts/inactivity timeout are suppressed (else she would end the call for everyone). Ending Aria's part removes only Aria, not the room.
- Listed as future directions in their post (not shipped): supervised joins, handback, audible multi-party, other briefing formats.

## All failure cases

| # | What happens | Detected by | Result |
|---|---|---|---|
| 1 | Priya does not answer / busy / declines | ring timeout / decline signal | cancel |
| 2 | Voicemail picks up | voicemail signal (bot flag in our tests) | cancel |
| 3 | Priya answers but stays silent | **no event** → briefing deadline timer | cancel |
| 4 | Priya hangs up during briefing | participant left | cancel |
| 5 | Priya hangs up after connect | participant left | cancel → parked Aria takes Ravi back |
| 6 | Connect step fails | API error | cancel |
| 7 | Ravi hangs up anytime | participant left | end everything, release Priya |
| 8 | Reset (Ravi reconnect, Aria reconnect, server restart) | reconnect / participant_connected / track_published | reconcile from Postgres |

Case 8 is the dangerous one (silent privacy leak). Example: Ravi on hold during briefing, his network blips, he rejoins with default subscriptions and hears "possible adverse event, patient sounds anxious".

## The two rules every test checks

1. **Privacy:** Ravi never hears `aria-voice` or `priya-voice` while phase is HOLD/DIALING/BRIEFING.
2. **No dead air:** Ravi never hears nothing for longer than a threshold (start with 500 ms; tune and document) while the call is live.
(Plus: the call never ends stuck with Ravi on music after the transfer time limit.)

## Race discussion (decided)

- Theoretical race: a reconcile reads phase v4 (BRIEFING), then makes several separate LiveKit calls with `await` between them. Meanwhile "put him through" moves the phase to v5 (CONNECTED) and applies it. The old reconcile then finishes its stale v4 calls → Ravi hears music, not Priya, until something triggers another fix. Mixed states (both or neither) are also possible because each apply is several non-atomic API calls.
- Moin's view: in practice the last update wins and the race will not matter. **Decision:** no queue/call desk. Keep a cheap guard — per-call `asyncio.Lock`, read latest phase inside the lock, conditional `version` UPDATE — and **test empirically** with the lock disabled (`RECONCILE_LOCK=0`). Report whatever the runs show; drop the topic if no mixed state appears.

## `version` column — why it exists

A counter on the `calls` row, +1 on every phase change.
1. Stale plan check: apply engine re-reads version before each LiveKit call; changed → abort and re-run with latest.
2. Two writers cannot both win: `UPDATE calls SET phase=$new, version=version+1 WHERE call_id=$id AND version=$read` → 0 rows means stale, reload.
3. **Ignore late timers/events** (the main V1 use): every timer carries the version it was set at. Ring timer set at v3 fires after Priya answered (v4) → v3 ≠ v4 → ignored, instead of wrongly cancelling a good transfer.

## One room vs two rooms

| | One room (Synthio, we build) | Two rooms (LiveKit WarmTransferTask) |
|---|---|---|
| Privacy if reset | reset = everyone hears everyone → **needs reconciler** | safer: Ravi physically in another room |
| Moving people | nothing moves | move may migrate media across nodes |
| Self-hosted | works anywhere | `MoveParticipant` reportedly Cloud-only (unconfirmed forum claim) |
| Cancel | flip subscriptions back | remove human from other room, two agent sessions |
| Failure mid-step | routing wrong but everyone still in room | failed move can leave human in neither room |
| Future features | new rows in routing table | harder |
