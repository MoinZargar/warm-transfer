# Warm-transfer controller: technical spec

An open-source implementation of the one-room warm-transfer design from Synthio Labs' post
[*Anatomy of a Warm Transfer*](https://synthiolabs.com/blog/anatomy-of-a-warm-transfer) (Shashank
Tyagi), with a chaos test suite that measures it. Every number below comes from a run file in
[`reports/`](../reports/REPORT.md).

Status: Version 1, built and measured on one Windows laptop (2026-12-09).

## 1. Problem

An AI voice agent talking to a patient decides the patient needs a human nurse. A warm transfer
hands the call over with context:

1. The agent puts the patient on hold.
2. The agent calls the nurse and briefs her privately.
3. The agent connects the patient and the nurse, then steps out.

Two rules must hold the whole time:

- **Privacy:** the patient never hears the private briefing.
- **No dead air:** the patient is never left in silence (budget: 500 ms).

Example used throughout: **Ravi** (patient), **Aria** (AI agent), **Priya** (nurse).

### Goals

- Implement the one-room design: all three stay in one LiveKit room; only subscriptions change.
- Keep the intended routing in Postgres, so it survives any media-layer reset.
- Prove both rules with automated tests that measure, in milliseconds, what the patient actually hears.

### Non-goals (Version 1)

- Phone lines (SIP). The nurse is a participant that joins the room.
- Real speech in the tests. Tests use tone bots; a real-voice agent exists only for the demo.
- Multi-node failover, leases, fencing tokens, an outbox or crash recovery (see section 10).

## 2. Participants and tracks

| Role | Identity | Publishes | Auto-subscribe |
|---|---|---|---|
| Patient | `ravi` | `ravi-voice` | on (a normal client, so a reset leak shows up) |
| AI agent | `aria` | `aria-voice`, `hold-music` | off (the controller decides what she hears) |
| Nurse | `priya` | `priya-voice` | on |

Routing is keyed by role and track **name**, never by track sid: sids change on every republish or
full reconnect.

## 3. Architecture

```mermaid
flowchart LR
    subgraph Room["LiveKit room (self-hosted, Docker)"]
        R["Patient (ravi)"]
        P["Nurse (priya)"]
        A["AI agent (aria)"]
    end
    subgraph Ctl["Controller (runs in Aria's process)"]
        SM["State machine<br/>phase table"]
        REC["Reconciler<br/>per-call lock"]
        AE["Apply engine<br/>3 ordered stages"]
        FP["Privacy fast path"]
        TM["Timers<br/>ring, briefing deadline"]
        DL["Dialer"]
    end
    PG[("Postgres<br/>calls + transitions")]
    API["LiveKit RoomService API<br/>UpdateSubscriptions, ListParticipants"]

    A -- "room events" --> SM
    A -- "room events" --> FP
    SM -- "conditional UPDATE<br/>(version check)" --> PG
    REC -- "read latest phase" --> PG
    REC --> AE
    AE --> API
    FP --> API
    API --> Room
    TM --> SM
    SM --> DL
    DL -- "rings / starts" --> P
```

| Component | Code | Job |
|---|---|---|
| State machine | `src/wt/phases.py` | Phases, events, the transition table, `routing_for(phase)` |
| Controller | `src/wt/controller.py` | Handles events, writes the phase, runs reconcile, timers and side effects |
| Apply engine | `src/wt/apply.py` | Turns desired routing into ordered `UpdateSubscriptions` calls |
| Store | `src/wt/db.py`, `migrations/001_init.sql` | Phase and version per call, plus an audit log |
| Agent host | `src/wt/agent/aria.py` | Aria's participant; wires LiveKit events to the controller |
| Dialer | `src/wt/dialer.py` | Reaches the nurse (a bot in tests, a ringing browser tab in the demo) |
| Bots and probes | `src/wt/bots/` | Tone bots; an FFT probe records what each listener hears every 20 ms |
| Analysis | `src/wt/analysis.py` | Grades a run from its trace: leaks, tails, dead air, agreement |

## 4. Phases and routing

Each phase is just a set of subscriptions.

| Phase | Patient hears | Agent hears | Nurse hears |
|---|---|---|---|
| TALKING | agent | patient | nobody |
| HOLD | hold music | nobody | nobody |
| DIALING | hold music | nobody | nobody |
| BRIEFING | hold music | nurse | agent |
| CONNECTED | nurse | nobody | patient |

```mermaid
stateDiagram-v2
    [*] --> TALKING
    TALKING --> HOLD: transfer_requested
    HOLD --> DIALING: dial_started
    DIALING --> BRIEFING: human_answered
    DIALING --> TALKING: ring_timeout / declined / voicemail
    BRIEFING --> CONNECTED: briefing_done
    BRIEFING --> TALKING: deadline / declined / voicemail / human_left
    CONNECTED --> TALKING: human_left / connect_failed (hand back)
    TALKING --> DONE: caller_left
    HOLD --> DONE: caller_left
    DIALING --> DONE: caller_left
    BRIEFING --> DONE: caller_left
    CONNECTED --> DONE: caller_left
    DONE --> [*]
```

Side effects ride on transitions: dial and start the ring timer, start or cancel the briefing
deadline, remove the nurse, park or unpark the agent, end the call.

## 5. A normal transfer, step by step

```mermaid
sequenceDiagram
    participant R as Patient
    participant A as Agent + controller
    participant DB as Postgres
    participant LK as LiveKit API
    participant P as Nurse
    R->>A: "I've had a rash since Tuesday"
    A->>R: "Please hold for a moment"
    A->>DB: TALKING -> HOLD (version 1 -> 2)
    A->>LK: unsubscribe patient from agent, then subscribe hold music
    A->>DB: HOLD -> DIALING
    A->>P: dial (ring)
    P->>A: joins the room
    A->>LK: fast path: block nurse <-> patient at once
    A->>DB: DIALING -> BRIEFING
    A->>LK: agent <-> nurse; patient stays on music
    A->>P: private briefing
    P->>A: "put him through"
    A->>DB: BRIEFING -> CONNECTED
    A->>LK: subscribe patient <-> nurse, then drop music; agent hears nobody
```

## 6. Control loop

### State in Postgres

```sql
calls(call_id PK, room, phase, version, human_id, created_at, updated_at)
transitions(id, call_id, from_phase, to_phase, version, event, at)   -- audit log
```

A phase change is one transaction: a conditional
`UPDATE calls ... SET phase = $new, version = version + 1 WHERE call_id = $id AND version = $read`,
plus an audit row. If the version moved, the write is rejected as stale and the event is re-decided
against the latest phase.

### Reconcile

- Reconcile reads the **latest** phase from Postgres and re-applies `routing_for(phase)`.
- It runs after every phase change, on every event that can rebuild session state (participant
  connected, track published, reconnected), and every 5 s as a safety net.
- A per-call `asyncio.Lock` serialises reconciles; requests that arrive while one waits merge into it.
- `RECONCILE_LOCK=0` turns the lock off, for the race experiment only.

### Apply engine

The engine assumes nothing about current state, so it is idempotent and safe after any reset. It
resolves fresh track sids from `ListParticipants`, then applies three ordered stages:

1. **Privacy first:** unsubscribe everything not desired, except hold music.
2. Subscribe everything desired.
3. Unsubscribe hold music where it is not desired.

So going on hold drops the agent's voice before adding music, and connecting adds the nurse before
dropping music. Before each stage the engine checks the version; if it moved, it aborts and the
reconcile re-runs with the new phase. Each `UpdateSubscriptions` call is capped at 0.5 s.

### Privacy fast path

LiveKit gives every new participant and every new track **default** subscriptions. Waiting for a
full reconcile (a `ListParticipants` round trip) left the patient hearing the nurse as she joined.
The fast path reacts to the event itself: using the agent's local view of the room, it immediately
unsubscribes whatever the current phase forbids, then queues a full reconcile.

### Server-behind retry

After the agent's own reconnect, her SDK can report a republished track before the server lists it.
An unsubscribe for a sid the server doesn't know yet is accepted silently and does nothing. While the
server's list lags the agent's view, the controller reconciles again every 100 ms, up to 30 times.

## 7. Failure handling

| Failure | What LiveKit does | What the controller does |
|---|---|---|
| Patient ICE resume | Keeps subscriptions | Nothing needed |
| Patient full reconnect or rejoin | Restores **default** subscriptions | Fast path re-blocks on `participant_connected` / `track_published`, then a full reconcile |
| Agent full reconnect | Republishes her tracks with new sids | Fast path on the republished tracks; server-behind retry |
| Agent's SDK briefly reports everyone gone (about 20 ms) | — | A departure is confirmed with `ListParticipants` before cancelling |
| Patient drops | — | Waits a grace period (3 s), ends the call only if he is still gone |
| Nurse never answers / declines / voicemail | — | Ring timer (20 s) or the event cancels; patient returns to the agent |
| Nurse silent in the briefing | — | Briefing deadline (15 s) cancels; patient returns to the agent |
| Nurse leaves after connect | — | Hand back to the agent |
| LiveKit server restart | Everyone disconnects and rejoins | Phase survives in Postgres; routing is reapplied on reconnect |
| `UpdateSubscriptions` for an identity that just left | Blocks about 3 s, then 503 | Each call capped at 0.5 s; the departure is checked |

Timer values are the test defaults in `src/wt/config.py`; the demo uses longer ones.

## 8. Testing and measured results

### How it is tested

- Each participant is a tone bot: patient 300 Hz, music 440 Hz, nurse 700 Hz, agent 1000 Hz.
- An FFT probe on each listener records every 20 ms which tones it actually hears.
- A run is graded only from its trace: `pass`, `fail` or `uncertain` (a probe gap over 1 s), never a
  forced pass.
- Budgets: hold-entry tail 300 ms, nurse-join tail 150 ms, reset tail 300 ms, dead air 500 ms.

### Results

| Suite | Runs | Result | Source |
|---|---|---|---|
| Happy path, fast path on | 10 | 10 pass, 0 leaks; dead air max 64.2 ms | `reports/happy-path/20261209T065714Z-happy-fp1.json` |
| One reset during the briefing (5 kinds × 10) | 50 | 50 pass, 0 leaks | `reports/resets/20261209T070417Z-resets-fp1.json` |
| Seeded fuzzer, 50 seeds × lock on/off | 100 | 0 privacy leaks | `reports/fuzz/20261208T124759Z-fuzz.json` |

Reset matrix detail:

| Reset during the briefing | Runs where the patient heard any briefing | Longest exposure | Longest dead air |
|---|---|---|---|
| Patient resume | 0/10 | — | 82.5 ms |
| Patient full reconnect | 10/10 | 216.2 ms | 126.2 ms |
| Patient rejoin | 10/10 | 194.9 ms | 122.8 ms |
| Agent resume | 0/10 | — | 109.2 ms |
| Agent full reconnect | 1/10 | 70.0 ms | 400.0 ms |

### What the tests found

- **The reset leak is real.** A full reconnect, a rejoin or a republish restored default
  subscriptions in 5/5 trials each; an ICE resume kept them (0/5).
- **A purely reactive reconciler was too slow.** Without the fast path, the patient heard the nurse
  join for p50 286.7 ms in 10/10 runs of the first measurement.
- **The server lags the agent's SDK after her reconnect.** Before the retry was added, the patient
  heard the briefing for up to 2163.6 ms.
- **The lock experiment found no mixed state.** With the lock off, the version check and per-stage
  abort caught every race (170 aborted applies, 1 rejected stale write).
- **A LiveKit restart kept the routing correct** in one measured run (0 exposure), with 22.6 s of dead
  air while the media server was down.

## 9. Demo mode

A real-voice version for the demo video, in [`demo/`](../demo/README.md). It is not used by the tests.

- The agent is a `livekit-agents` voice agent (STT, LLM and TTS on Groq's free tier; Deepgram optional).
- The patient and the nurse are browser tabs; a monitor tab shows the phase, routing and transcript.
- LLM tools replace the test harness: `request_transfer` when the patient reports a side effect,
  `complete_transfer` when the nurse asks to connect.
- The agent's audio input only passes frames from a track the phase allows her to hear.
- The controller, Postgres, apply engine and reconciler are unchanged. The demo runs in its own
  environment because `livekit-agents` pins a different `livekit` SDK version.

## 10. Limits and future work

### Known limits

- Local Docker on one laptop; bots instead of phones; no SIP. Numbers depend on the machine.
- **Join and reset tails are measured, not prevented.** LiveKit subscribes by default before anyone
  can react. Publisher-side allow-lists would close this; not built.
- **Hold music comes from the agent,** so during her own reconnect the patient hears silence (up to
  400.0 ms in the reset matrix). Music from a separate participant would fix it; not built.
- **One reproducible stuck case:** an agent full reconnect followed about 70 ms later by a resume
  leaves her unable to publish until the ring timeout returns the call.

### Version 2 (planned, not built)

- Fencing tokens and leases, so only one controller instance acts on a call.
- A sweeper and crash recovery for calls whose controller died.
- An event queue or outbox between the media layer and the controller.
- A comparison with the two-room design (`MoveParticipant`).
