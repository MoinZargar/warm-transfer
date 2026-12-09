# Version 1: what to build now

Goal: a working one-room warm transfer on self-hosted LiveKit. The intended routing lives in Postgres, a reconciler reapplies it, every failure case 1–8 is handled, and it is proven by tone-bot chaos tests with real ms measurements. It's a single worker process, costs nothing to run, and needs no phone line.

**Out of scope for Version 1:** everything in `v2-plan.md`.

## Stack

| Piece | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | The job post asks for it, and LiveKit's agent SDK is Python-first |
| Env/deps | `uv` + `pyproject.toml` | Fast and reproducible |
| Media server | `livekit/livekit-server` in Docker, `--dev` mode | Free, self-hosted, in the job post |
| LiveKit SDKs | `livekit` (rtc: join rooms, publish and receive audio), `livekit-api` (server API: `RoomService`, access tokens) | Bots and the controller |
| DB | Postgres 16 in Docker, `asyncpg` | Source of truth for intended routing; Moin's stack |
| Tests | `pytest`, `pytest-asyncio`, `numpy` (FFT) | Chaos and scenario tests |
| Optional demo voice | `livekit-agents` with free-tier STT/LLM/TTS plugins (for example Deepgram free credit, Groq or Gemini free tier) | Only for the demo video, at the end |

Pin exact versions when installing (check the latest stable release at install time, don't guess), and record them in `pyproject.toml`.

## Local infra (`docker-compose.yml`)

```yaml
services:
  livekit:
    image: livekit/livekit-server:latest   # pinned to v1.13.11 in the real docker-compose.yml
    command: --dev --bind 0.0.0.0 --node-ip 127.0.0.1
    ports:
      - "7880:7880"          # HTTP / WebSocket signalling + server API
      - "7881:7881"          # WebRTC over TCP
      - "50000-50100:50000-50100/udp"   # WebRTC UDP; may need a matching rtc port range in a livekit.yaml
  postgres:
    image: postgres:16
    environment:
      POSTGRES_USER: wt
      POSTGRES_PASSWORD: wt
      POSTGRES_DB: wt
    ports:
      - "5432:5432"
```

- Dev-mode credentials: `LIVEKIT_API_KEY=devkey`, `LIVEKIT_API_SECRET=secret`, `LIVEKIT_URL=ws://localhost:7880`.
- **Checked (see Findings below):** the exact flags or `livekit.yaml` (rtc port range, node IP) that let Python on the Windows host connect through Docker Desktop. Write what worked here.
- Keep secrets in `.env`, and never commit it.

## Repo layout (planned)

```
warm-transfer/
  docker-compose.yml
  pyproject.toml
  .env.example
  README.md
  migrations/001_init.sql
  src/wt/
    config.py        # env settings
    db.py            # asyncpg pool + queries (get_call, transition with version check, insert transition log)
    phases.py        # Phase enum, Event enum, transition table, routing_for(phase)  -- pure, no I/O
    tracks.py        # track names, resolve identity+track name -> track_sid via RoomService.ListParticipants
    apply.py         # apply engine: desired routing -> ordered UpdateSubscriptions calls
    controller.py    # per-call controller: handles events, timers, reconcile under per-call lock
    timers.py        # in-memory asyncio timers stamped with version
    dialer.py        # HumanDialer interface + BotDialer (spawns/invites Priya bot); SIP later
    trace.py         # JSON-lines trace writer
    agent/aria.py    # Aria participant: publishes aria-voice + hold-music; hosts controller
    bots/tone.py     # publish a sine tone as an audio track
    bots/ravi.py     # caller bot: publishes ravi-voice tone, PROBES what it hears
    bots/priya.py    # human bot with behaviours: answer / silent / decline / voicemail / hangup_during_briefing / hangup_after_connect
  tests/
    conftest.py      # start/clean infra, room per test, fixtures for bots
    test_scenarios.py   # one test per failure case 1-8 + happy path
    test_fuzz.py        # seeded random event sequences, invariants after every step
  reports/           # generated run reports (JSON + markdown), committed only when Moin approves
```

## Names (keep exactly these)

- Participant identities: `ravi`, `aria`, `priya`. In multi-call tests, prefix with the call id, for example `c123-ravi`.
- Track names: `ravi-voice`, `aria-voice`, `hold-music`, `priya-voice`.
- Room name equals the call id, for example `call-123`.
- **Intended routing is keyed by identity and track name, never by track_sid.** Track sids change on republish, so resolve them fresh at apply time.

## Database (`migrations/001_init.sql`)

```sql
CREATE TABLE calls (
  call_id      text PRIMARY KEY,
  room         text NOT NULL,
  phase        text NOT NULL,          -- TALKING|HOLD|DIALING|BRIEFING|CONNECTED|DONE
  version      int  NOT NULL DEFAULT 1,
  human_id     text,                   -- identity of the human being transferred to
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE transitions (             -- audit log; pharma needs who/when/why
  id           bigserial PRIMARY KEY,
  call_id      text NOT NULL REFERENCES calls(call_id),
  from_phase   text NOT NULL,
  to_phase     text NOT NULL,
  version      int  NOT NULL,          -- version AFTER the change
  event        text NOT NULL,          -- what caused it
  at           timestamptz NOT NULL DEFAULT now()
);
```

The phase change is always one transaction:

```sql
UPDATE calls SET phase=$new, version=version+1, updated_at=now()
WHERE call_id=$id AND version=$read_version
RETURNING version;
-- no row => stale: re-read and re-decide
INSERT INTO transitions(...) VALUES (...);
```

Why routing isn't stored as rows: in Version 1 the routing is a pure function of the phase (`routing_for`). That's one source of truth and nothing to drift. A table with one row per participant comes in Version 2, if supervised join or multi-party needs it.

## State machine (`phases.py`, pure)

Phases: `TALKING → HOLD → DIALING → BRIEFING → CONNECTED → DONE`. Cancel goes back to `TALKING` from any live phase. HOLD and DIALING have the same routing; DIALING exists so the ring timer has its own phase.

| From | Event | To | Side effects |
|---|---|---|---|
| TALKING | `transfer_requested` | HOLD | apply routing; then go on to DIALING |
| HOLD | (immediately) `dial_started` | DIALING | dialer.dial(); start `ring_timeout` (20 s) |
| DIALING | `human_answered` | BRIEFING | cancel ring timer; start `briefing_deadline` (15 s) |
| DIALING | `ring_timeout`, `human_declined`, `human_voicemail` | TALKING (cancel) | remove the human if present |
| BRIEFING | `briefing_done` ("put him through") | CONNECTED | cancel deadline; suppress parked Aria's idle/timeout behaviour |
| BRIEFING | `briefing_deadline` (silent human), `human_left` | TALKING (cancel) | remove the human |
| CONNECTED | `human_left` | TALKING (cancel/handback) | Aria takes Ravi back |
| CONNECTED | `connect_failed` | TALKING (cancel) | |
| any live | `caller_left` | DONE | remove the human, end the room |
| any | `participant_reconnected`, `track_published` | (same phase) | **reconcile only** |

Any event not in this table for the current phase is logged and ignored, never crashed on. Timer events carry `set_at_version`; if it doesn't equal the current version, they're ignored.

`routing_for(phase) -> dict[listener_identity, set[track_name]]`:

```python
ROUTING = {
  "TALKING":   {"ravi": {"aria-voice"},  "aria": {"ravi-voice"},  "priya": set()},
  "HOLD":      {"ravi": {"hold-music"},  "aria": set(),           "priya": set()},
  "DIALING":   {"ravi": {"hold-music"},  "aria": set(),           "priya": set()},
  "BRIEFING":  {"ravi": {"hold-music"},  "aria": {"priya-voice"}, "priya": {"aria-voice"}},
  "CONNECTED": {"ravi": {"priya-voice"}, "aria": set(),           "priya": {"ravi-voice"}},
}
```

## Apply engine (`apply.py`)

Input: room plus desired routing. It assumes nothing about the current state, so it's idempotent and safe to run after any reset.

1. `ListParticipants(room)` maps each `(identity, track_name)` to a `track_sid`. Ignore identities or tracks that are absent.
2. For each listener present, compute:
   - `remove = all_other_tracks - desired`
   - `add = desired`
3. Send the calls in **three ordered stages**, across all listeners:
   - **Stage 1, privacy first:** unsubscribe every track in `remove` except `hold-music`.
   - **Stage 2:** subscribe every track in `add`.
   - **Stage 3:** unsubscribe `hold-music` where it's in `remove`.

   Check: hold = remove aria-voice, then add music ✓. Connect = add priya-voice, then remove music ✓. Cancel from briefing = Aria loses priya-voice, then Ravi gains aria-voice, then Ravi loses music ✓.
4. Each stage uses `RoomService.UpdateSubscriptions(room, identity, track_sids=[...], subscribe=True|False)`, batched per listener. **Day 1, confirm** the exact request shape in `livekit-api`.
5. Before each stage, re-read `version`. If it changed, abort and let the reconcile loop run again with the latest phase.
6. Log every call with timestamps to the trace.

## Reconcile and the per-call lock (`controller.py`)

```python
async def reconcile(call_id):
    async with locks[call_id]:            # RECONCILE_LOCK=0 disables, for the race experiment only
        call = await db.get_call(call_id) # read LATEST inside the lock
        if call.phase == "DONE": return
        await apply(call.room, routing_for(call.phase), call.version)
```

- **Triggers:**
  - every phase change
  - `participant_connected` (including a re-join with the same identity)
  - `track_published` (new track sids get default subscriptions)
  - the controller's own room `reconnected`
  - a periodic safety reconcile every 5 s (cheap; **not** the Version 2 sweeper, which compares actual vs desired)
- Event handling: `handle(event)` takes the same per-call lock. It reads the call, looks up the transition table, does a conditional UPDATE with the version, inserts a transitions row, starts or cancels timers, then calls reconcile.

## Aria participant (`agent/aria.py`)

- Joins the room as identity `aria`, with `auto_subscribe` off (the controller decides what she hears).
- Publishes `aria-voice` (tone 1000 Hz in test mode) and `hold-music` (tone 440 Hz) **at join**, as Synthio does, so no publish is ever waited on.
- Hosts the controller for the calls it is in (Version 1: one process, many calls, one lock per call).
- In test mode, `transfer_requested` and `briefing_done` arrive as LiveKit data messages on topic `wt.control`, sent by the test harness or the Priya bot. In demo mode, they come from Aria's LLM tools `request_transfer` and `complete_transfer`.
- When parked after connect: no idle prompts, no inactivity timeout. Leaving removes only Aria, never the room.

## Human dialing (`dialer.py`)

- Interface: `HumanDialer.dial(call_id, room) -> None`, with `hangup(identity)`.
- `BotDialer` (Version 1) tells a Priya bot to join the room after `ring_delay_ms`, using the behaviour from the scenario config. SIP can plug in later behind the same interface (Version 2 / not planned).
- The Priya bot signals over data topic `wt.control`:
  - `decline` → `human_declined`
  - `voicemail` → `human_voicemail`
  - `put_through` → `briefing_done`
- Joining the room → `human_answered`. Leaving → `human_left`.

## Trace (`trace.py`)

One JSON line per thing that happens:

```json
{"t_ms": 12034, "call_id": "call-123", "kind": "transition", "from": "DIALING", "to": "BRIEFING", "version": 4, "event": "human_answered"}
{"t_ms": 12041, "call_id": "call-123", "kind": "apply", "stage": 1, "listener": "ravi", "unsub": ["aria-voice"], "ok": true, "dur_ms": 18}
{"t_ms": 12050, "call_id": "call-123", "kind": "probe", "listener": "ravi", "hears": ["hold-music"]}
```

Tests and reports are computed **only** from traces.

## Findings: reset leak and LiveKit API (2026-12-08)

All numbers below come from real runs of `spikes/reset_leak_spike.py`. Main run: `reports/reset-leak/20261208T095836Z.json` (35 trials: 7 reset kinds × 5, 0 errors, 0 timeouts). Diagnostic run: `reports/reset-leak/20261208T100317Z.json` (3 trials of `aria_full_reconnect_sdk`). Machine: Windows 11 (10.0.26200), AMD64 Family 25 Model 80, Python 3.13.17, Docker 29.10.1, livekit-server 1.13.11, `livekit` 1.3.0, `livekit-api` 2.0.1. These are local Docker numbers, not production numbers.

**Trial setup:** a fresh room per trial. `aria` joins with auto-subscribe off and publishes `aria-voice` (1000 Hz) and `hold-music` (440 Hz). `ravi` joins with auto-subscribe on and publishes `ravi-voice` (300 Hz). The server API then sets "hold" routing: ravi loses `aria-voice` and keeps `hold-music`, and aria gains `ravi-voice`. Then one reset is injected, and **nothing re-applies routing** (no reconciler). The trial watches 4 s of FFT probe output.

### Open item 1: does a reset restore default subscriptions? **Yes, the leak reproduces.**

| Reset injected | Ravi hears `aria-voice` again | First 1000 Hz frame after reset (ms, 5 runs) | Still leaking 4 s later | Aria still hears `ravi-voice` | Track sids that changed |
|---|---|---|---|---|---|
| none (control) | 0/5 | — | 0/5 | 5/5 | none |
| Ravi ICE/signal resume (`SIMULATE_SIGNAL_RECONNECT`) | 0/5 | — | 0/5 | 5/5 | none |
| Ravi full reconnect (`SIMULATE_FULL_RECONNECT`) | **5/5** | 150, 160, 162, 189, 193 | 5/5 | **0/5** | `ravi/ravi-voice` |
| Ravi disconnect + rejoin with the same identity (case 8a) | **5/5** | 169, 177, 184, 212, 212 | 5/5 | **0/5** | `ravi/ravi-voice` |
| Aria unpublishes and re-publishes `aria-voice` | **5/5** | 267, 277, 285, 295, 307 | 5/5 | 5/5 | `aria/aria-voice` |
| Aria ICE/signal resume | 0/5 | — | 0/5 | 5/5 | none |
| Aria full reconnect (case 8b) | **5/5** | 297, 332, 511, 526, 553 | 5/5 | **0/5** | `aria/aria-voice`, `aria/hold-music` |

The 1000 Hz times are measured from the start of the reset call. For the rejoin row, that time includes the disconnect and the new connect.

What this means for the design:
- A **resume keeps** server-set subscriptions. A **full reconnect, a rejoin or a republish loses them**: each creates new track sids, and each new sid gets the subscriber's default. Ravi's default is auto-subscribe on, so he hears everything (the privacy leak). Aria's default is auto-subscribe off, so she hears nothing (she goes deaf to Ravi).
- Without a reconciler the leak is **permanent**: it was still there at the end of the window in 20/20 leaking trials.
- So reconcile must restore **every listener**, not only Ravi, and it must trigger on `track_published` (new sid) and `participant_connected`. Keying by identity + track name (never sid) is confirmed necessary: sids changed in every leaking case.

### Open item 2: `RoomService.UpdateSubscriptions` shape. **Confirmed; it works.**

- `await lk.room.update_subscriptions(api.UpdateSubscriptionsRequest(room=..., identity=..., track_sids=[...], subscribe=True|False))`. The request also has `participant_tracks` (unused). The response is empty.
- It works on both auto-subscribe-on (ravi) and auto-subscribe-off (aria) participants.
- API call duration: p50 5.3 ms, p95 14.5 ms, max 19.6 ms (n=70).
- Time from the start of an unsubscribe call to the last 1000 Hz frame at Ravi: p50 67 ms, p95 95 ms, max 99 ms (n=35, 20 ms probe resolution).
- Edge cases (main run):
  - Unknown identity: `ServerError(code=unavailable, message=no response from servers, status=503)`. This is not a 404, so the apply engine must treat a 503 as "participant may be gone" and check with `ListParticipants`.
  - Missing room: the same 503.
  - **Unknown track sid: succeeds silently** (ok, 3 ms). A stale sid gives no error, so resolve sids fresh right before each apply.
  - Empty `track_sids`: ok (3 ms).
- Harness race seen once in an earlier run: just after join, `ListParticipants` listed ravi but not yet his `ravi-voice` track. `tracks.py` must tolerate a missing track (the plan already says "ignore absent"), and `track_published` reconcile covers it later.

### Open item 3: can the server API report actual subscriptions? **No.**

`ParticipantInfo` (from `ListParticipants` / `GetParticipant`) has these fields: `sid, identity, state, tracks, metadata, joined_at, joined_at_ms, name, version, permission, region, is_publisher, kind, attributes, disconnect_reason, kind_details, data_tracks, client_protocol, capabilities`. `tracks` lists **published** tracks only, and there is no subscription field. "Actual hearing" therefore has to come from the bots' own probes (in tests) or client-side reports. Webhooks were not checked. This matters for the Version 2 sweeper.

### Open item 4: Docker Desktop on Windows. **This works:**

- Not the `--dev` flag. Instead, `livekit.yaml` mounted into the container, with `command: --config /etc/livekit.yaml`. The config sets:
  - `bind_addresses: [0.0.0.0]`
  - `rtc.node_ip: 127.0.0.1`
  - `rtc.use_external_ip: false`
  - `rtc.tcp_port: 7881`
  - `rtc.port_range_start/end: 50000/50100`
  - `keys: {devkey: secret}`
- Compose maps `7880`, `7881/tcp` and `50000-50100/udp`. The image is pinned to `livekit/livekit-server:v1.13.11`.
- The `--dev --bind 0.0.0.0 --node-ip 127.0.0.1` variant was not tried.
- Harmless noise:
  - The server logs `secret is too short, should be at least 32 characters` (dev key, non-fatal).
  - The Python client logs STUN send failures `error 10051` from a Hyper-V adapter. Media flows over 127.0.0.1 regardless.

### Tone probe check and one open anomaly

- 300/440/700/1000 Hz with a 20 ms Hann window and FFT zero-padded to 5 Hz bins separate cleanly: 0 crosstalk frames in 26 of the 35 trials, 1 frame in each of 4 resume trials, and the anomaly below in the other 5.
- **Anomaly (status: uncertain, check next):** in 3 of 5 `aria_full_reconnect_sdk` trials (and 2 of 3 in the diagnostic), after Aria's tracks are re-published, each of Ravi's two received streams carries **both** 440 Hz and 1000 Hz in about half its frames (for example hold-music 177×440 / 172×1000). Some streams also deliver about 2× the expected frame count (also once in a clean trial). Leak detection does not depend on this, because `track_subscribed` events for the new sids confirm the leak independently of the audio. But dead-air and "who exactly" measurements do. Day 2 to-do:
  - key probe streams by sid and log stream open/close
  - count frames per stream against wall time
  - see whether an old `AudioStream` survives the re-publish

## Findings: happy path and join-time leak (2026-12-08)

Built: `migrations/001_init.sql`, `src/wt/{config,db,phases,tracks,apply,controller,timers,dialer,trace,analysis,harness}.py`, `src/wt/agent/aria.py`, `src/wt/bots/{tone,probe,base,ravi,priya}.py`, `tests/test_phases.py` (11 pure tests, pass), `tests/test_happy_path.py` (integration, pass), `scripts/run_happy.py`.

### Finding: a reconciler that only reacts still leaks when the human joins

- **What happens:** when Priya joins and publishes `priya-voice`, LiveKit auto-subscribes Ravi (auto-subscribe on) to it straight away. This is the same "new track gets default subscriptions" behaviour from Day 1, but it happens on **every** transfer, not only on resets.
- **Without a fast path** (`FAST_PATH=0`, the reconcile runs only after the event is handled): `reports/happy-path/20261208T102407Z-happy-fp0.json`.
  - Ravi heard Priya's voice while on hold in **10/10** happy-path runs.
  - Exposure: p50 286.7 ms, p95 430.2 ms, max 430.2 ms (n=11 intervals; one run had two).
- **Fix: privacy fast path** (`controller.privacy_fast_path`).
  - Triggers on `track_published` and `participant_connected`.
  - It reads the cached phase and Aria's **local** room view (no `ListParticipants` round trip), and unsubscribes the new track or participant from everything the current phase forbids.
  - It runs outside the lock, then queues a full reconcile. That reconcile reads the latest phase, so a fast path that ran against a phase which just changed gets corrected.
- **With the fast path** (`FAST_PATH=1`, the default): `reports/happy-path/20261208T102505Z-happy-fp1.json`.
  - **10/10 pass, 0 leaks.** Ravi was never even subscribed to `priya-voice` before CONNECTED: 0/10 runs had a `track_subscribed` event for it (vs 10/10 without the fast path). So the unsubscribe reached the server before the auto-subscribe completed.
  - Fast-path duration: p50 21.2 ms, p95 52.9 ms, max 79.4 ms (n=60).
  - Caveat: this is a race won on a local machine. It is not a guarantee. The reset tests measure it, and the fuzzer stresses it.
- **Other numbers** (fast path on, 10 runs; local Docker):
  - Hold-entry tail (Ravi still hears Aria's tone right after TALKING to HOLD): p50 135.0 ms, p95 193.3 ms. This is classified separately from leaks (see `analysis.py`), with a budget of 300 ms.
  - Max dead air per run: p50 0 ms, max 20 ms (the probe resolution).
  - Reconcile latency, trigger to last stage: p50 65.0 ms, p95 502.7 ms, max 602.7 ms. The long tail includes waiting for the lock behind other applies; it needs a breakdown with the reset tests.
  - Single `UpdateSubscriptions` call: p50 5.1 ms, p95 18.7 ms.
  - Stream anomaly from the reset-leak spike (frame count above 1.5× expected): 0/20 runs. The probe now takes the union of tones across streams, so it is robust to the anomaly either way.

### Changes against the plan above

- **Fast path added** (above), with the `FAST_PATH` env switch (default `1`; `0` only to reproduce the finding).
- Calls **within** an apply stage run in parallel (`asyncio.gather`). Ordering is kept **between** stages.
- Reconcile requests **merge**: if one is already waiting for the lock, a new request joins it instead of queueing another full apply.
- `human_declined` and `human_voicemail` are also accepted in BRIEFING, because a bot "answers" by joining (with SIP, voicemail detection also comes after answer).
- `transfer_requested` is injected by the test harness calling `controller.handle()` directly, not through a data message. It stands in for the LLM tool call, which in demo mode runs inside Aria's own process. The human's signals (`put_through`, `decline`, `voicemail`) still travel as data messages on `wt.control`.
- Caller drop: `caller_left` fires only if Ravi is still absent after `CALLER_GRACE_S` (3 s), so a rejoin (case 8a) doesn't end the call.
- Python >= 3.12 (required by numpy 2.5.5).

## Findings: failure cases 1–7 (2026-12-08)

`tests/test_scenarios.py` has one end-to-end test per case, using shortened timers (ring 3 s, briefing deadline 3 s, caller grace 1.5 s). Every test asserts the transition sequence in Postgres, the final hearing for Ravi and Aria, that Priya was removed (on cancel), and an analyzer verdict of `pass`. The full suite is **24/24 passing** (12 pure + 12 integration, 62 s).

| Case | Test | Sequence asserted |
|---|---|---|
| 1 no answer | `test_case1_no_answer_ring_timeout` | transfer_requested, dial_started, ring_timeout; back to TALKING |
| 1 decline | `test_case1_decline` | … human_answered, human_declined; back to TALKING |
| 2 voicemail | `test_case2_voicemail` | … human_answered, human_voicemail; back to TALKING |
| 3 silent human | `test_case3_silent_human_briefing_deadline` | … human_answered, briefing_deadline; back to TALKING |
| 4 hang-up in briefing | `test_case4_hangup_during_briefing` | … human_answered, human_left; back to TALKING |
| 5 hang-up after connect | `test_case5_hangup_after_connect_handback` | … briefing_done, human_left; Aria takes Ravi back, unparked |
| 6 connect fails | `test_case6_connect_fails` | injected failure in CONNECTED apply stage 2, then connect_failed; back to TALKING |
| 7 caller leaves | `test_case7_caller_leaves[TALKING/DIALING/BRIEFING/CONNECTED]` | … caller_left, DONE, room deleted, no timers left |
| timer guard | `test_stale_ring_timer_is_ignored` | a late ring timer (stamped at DIALING) is ignored in BRIEFING |

### Decision: the human-join exposure is measured, not prevented (Moin, 2026-12-08)

- **What happens:** when Priya publishes `priya-voice`, LiveKit gives Ravi a default subscription to it. The fast path usually wins this race, but not always.
- **First failure-case run:** decline and voicemail lost the race, with Ravi hearing Priya for **83.1 ms** and **69.2 ms** while on hold. This is the start of the human's greeting, **not the briefing**: `aria-voice` is already blocked before the human joins.
- **Why it can't be fixed with subscriptions:** an unsubscribe can't name a track that doesn't exist yet. Publisher-side allow-lists (`set_track_subscription_permissions`) could prevent it, but they go beyond Synthio's subscription-only design. Moin chose to **keep the design and measure the window**. Allow-lists are not built.
- **How it is graded** (`analysis.py`): an exposure to `priya-voice` only, starting within 500 ms of its `track_published`, is classified as `human_join_tail`. It is recorded on every run and must stay under **HUMAN_JOIN_BUDGET_MS = 150 ms**. **That budget was set after seeing 69 and 83 ms; say so in the write-up.** Any other exposure is still a `leak` and fails the run.
- **Happy path, 10 runs** (`reports/happy-path/20261208T105107Z-happy-fp1.json`):
  - human-join tail in **3/10 runs**: p50 78.5 ms, max 86.7 ms
  - 0 leaks; 10/10 pass
  - hold-entry tail: p50 130.9 ms, max 156.9 ms
  - max dead air: p50 20 ms, max 107.6 ms
  - fast path: p50 23.3 ms, p95 53.4 ms
  - The earlier 10-run happy batch had 0/10 join tails, so the race outcome varies between batches.

### Possible fix for the human-join gap (documented, NOT built; Moin, 2026-12-08)

- **Idea:** a publisher-side allow-list on the human's client.
  1. Before publishing `priya-voice`, Priya's client calls `local_participant.set_track_subscription_permissions(allow_all_participants=False, participant_permissions=[aria only])`. LiveKit then enforces it, so Ravi's default subscription is refused: a guaranteed 0 ms, not a race.
  2. At `briefing_done`, Aria sends `allow_caller` on `wt.control`. Priya's client adds Ravi to the list, and the controller subscribes Ravi to `priya-voice`. Stage ordering keeps hold music on until then, so there is no dead air.
- **Limits:**
  - It needs the human's client to cooperate: our bot, or a nurse web app we control. It can't work for a human dialed over the phone network (SIP); that case keeps the measured gap.
  - It goes beyond Synthio's subscription-only design, so present it as an add-on, credited.
  - It adds one message round trip at connect. Measure it if built.
- **Unverified (check before building):**
  - Does publisher permission block auto-subscribe on self-hosted LiveKit 1.13.11?
  - Does a server-side `UpdateSubscriptions` for Ravi take effect once permission is granted, or does it need a retry?
- **Related idea** for the reset work: the same allow-list on Aria's own `aria-voice` could block the briefing leak when Ravi rejoins (case 8a). Not built.

### Fixes made along the way

- **Analyzer:** silence while Ravi himself is disconnected (after he hangs up, or between leave and rejoin) is no longer counted as dead air. Case 7 had failed on this with about 1.5 s of "dead air" that was really Ravi's absence.
- `END_CALL` now deletes the room (the plan says "end the room"). Before, it only removed the human.

## Findings: resets during briefing, case 8 (2026-12-08)

Code: `src/wt/resets.py`, `tests/test_resets.py`, `scripts/run_resets.py`.

**Setup:** each run starts a transfer and waits until BRIEFING is applied (Ravi hears only music, Aria hears Priya). It then injects one reset and lets Priya put him through.

**Grading:**
- Exposure starting within 5 s after the reset is graded `reset_tail`, with a budget of **RESET_BUDGET_MS = 300 ms. This budget was set before the first reset run.**
- A probe gap over 1 s means the run was paused, and the run is graded `uncertain`.

### Final numbers

Source: `reports/resets/20261208T115704Z-resets-fp1.json`, 10 runs per kind, fast path on, local Docker. This matrix ran before the ack/retry change below. That change touches only the human's control messages, not the reset path.

| Reset during BRIEFING | Verdicts | Runs where Ravi heard aria/priya | Exposure p50 / max | Max dead air p50 / max |
|---|---|---|---|---|
| Ravi ICE resume | 10 pass | 0/10 | — | 20 / 20 ms |
| Ravi SDK full reconnect | 10 pass | 6/10 | 169.8 / 284.6 ms | 207.2 / 279.1 ms |
| Ravi disconnect + rejoin (8a) | 10 pass | 0/10 | — | 20 / 49.6 ms |
| Aria ICE resume | 10 pass | 0/10 | — | 20 / 110.4 ms |
| Aria SDK full reconnect (8b) | 10 pass | 2/10 | 62.5 / 72.3 ms | 398.6 / 419.1 ms |

- 0 leaks outside the reset window in all 50 runs.
- Reconcile latency (all triggers): p50 56–74 ms, p95 474–629 ms.

**LiveKit server restart (8c),** one opt-in run (`RUN_SERVER_RESTART=1`, trace `traces/c8-server-restart-5f942058.jsonl`):
- The server was down for about 14 s (`docker compose restart` took 17.5 s).
- All three SDKs reconnected on their own: Aria +18.1 s, Priya +18.4 s, Ravi +26.3 s.
- The phase survived in Postgres, and the transfer completed to CONNECTED with correct routing.
- **0 privacy exposure.**
- Verdict `fail`, only because of **22.6 s of dead air**: no audio can flow while the media server is down. One run only; repeat if it matters for the write-up.

### What the reset runs found and fixed

1. **False hang-up on Aria's own reconnect (bug, fixed).** During a full reconnect, Aria's SDK reports every remote participant as disconnected and then back about 20 ms later. The controller took "Priya disconnected" as `human_left`, cancelled the transfer and hung up on her. Fix (`controller.human_disconnected`): confirm with `ListParticipants` before cancelling. A real hang-up is already gone on the server, so this adds no wait.
2. **Aria's republish: the server lags the SDK (gap, fixed).** First matrix (`reports/resets/20261208T113615Z-resets-fp1.json`, before the fix): `aria_full_reconnect` **failed 7/10**, with Ravi hearing the **briefing** for up to **2163.6 ms**.
   - Cause: Aria's SDK reports the republished track (new sid) before the server lists it. The fast-path unsubscribe for that sid is accepted silently and does nothing (see the reset-leak findings). The server then publishes the track, Ravi auto-subscribes, and no further event fires until the 5 s periodic reconcile.
   - Fix 1: a new trigger, `local_track_subscribed`, runs the fast path on any subscription to Aria's tracks.
   - Fix 2: while the server's track list lags Aria's own view, reconcile again every 100 ms (up to 30 times).
   - Result: exposure in 2/10 runs, max 72.3 ms.
3. **Ravi's full reconnect: limited by event order (measured, not fixable with subscriptions).** The server re-subscribes Ravi to everything about 130 ms **before** it tells Aria that Ravi is back. In the inspected run: Ravi re-subscribed at +263 ms, `participant_connected` reached Aria at +391 ms, the fast path unsubscribed at +419 ms, and the audio stopped about +531 ms.
   - Exposure: p50 169.8 ms, max 284.6 ms, under the 300 ms budget in this matrix. The first matrix had one run at 309.9 ms, which failed.
   - The documented (not built) publisher-side allow-list on `aria-voice` would close this, because that list is Aria's state and survives Ravi's reconnect.
4. **Dead air on Aria's full reconnect (inherent, documented).** The hold music is published by Aria, so while her session rebuilds, Ravi hears nothing: p50 398.6 ms, max 419.1 ms. That is under the 500 ms limit here; one earlier run reached 534.6 ms and failed. Publishing music from a separate participant would remove this. Not built.
5. **Lost control message (bug, fixed).** In one full-suite run, Priya's `decline` arrived before Aria's SDK knew Priya, so it had no known sender and was dropped. The call still resolved (the briefing deadline handed back to Aria), but late. Fix: Aria acks each control message, and the bot re-sends every 300 ms until acked (up to 10 times). Duplicates are harmless, because events that don't fit the phase are ignored. The retry was needed 3 times across the following traces, including `put_through` during the server restart.
6. **Laptop standby, not a hang.** A `ravi_rejoin` run took 1538 s. Windows Kernel-Power events 506/507 show Modern Standby from 16:36:37 to 17:01:44 IST, matching a 1499 s gap in the LiveKit server log. The earlier 13-minute "hang" overlapped a standby too (15:34:44 to 15:37:30 IST). Now any probe gap over 1 s grades the run `uncertain`. **Keep the machine awake during long runs.**

Full suite after all fixes: **29 passed, 1 skipped** (server restart, opt-in), 109 s.

How to run:
- `docker compose up -d`
- `.venv/Scripts/python -m pytest -q`
- `.venv/Scripts/python scripts/run_happy.py --n 10 --fast-path 1`
- `PYTHONPATH=scripts .venv/Scripts/python -u scripts/run_resets.py --n 10`
- `RUN_SERVER_RESTART=1 .venv/Scripts/python -m pytest tests/test_resets.py -k server_restart -s` (restarts the LiveKit container)

## Findings: seeded fuzzer and the lock experiment (2026-12-08)

Code: `src/wt/fuzz.py`, `tests/test_fuzz.py` (seeds 1–3 plus a determinism check), `scripts/run_fuzz.py`, `scripts/make_report.py` (writes `reports/REPORT.md`).

**What one seed does.** `random.Random(seed)` picks:
- Priya's behaviour, weighted toward answer, with random ring delay, briefing length and hang-up time.
- 2–6 steps with 0–300 ms gaps: a reset (any of the 5 kinds), an injected duplicate or late event (`transfer_requested`, `briefing_done`, stale ring or briefing timer), a burst of 3 injected events fired concurrently, or a pause.
- Rarely, Ravi hangs up.

The run waits until the call settles: phase TALKING, CONNECTED or DONE, no timers, and Priya's script finished. Then it grades the trace. Any failing seed can be replayed exactly.

**New invariant 4, "DB and hearing agree".** One second after each reconcile, if nothing else happened in between, each connected participant must hear exactly what `routing_for(phase)` says. Only tracks whose owner is present count.
- Graded from the **audio probes**. The client SDK does not report server-driven unsubscribes: its track stays "subscribed" while the audio stops. A first version built from `sub_event` flagged 31 of 40 clean old traces, so it was dropped.

**Lock experiment.** The same 50 seeds ran with the per-call lock on and with it off (`RECONCILE_LOCK=0`). The periodic reconcile was stretched to 60 s in both arms so it could not hide a stale state. Source: `reports/fuzz/20261208T124759Z-fuzz.json`.

| | Lock on | Lock off |
|---|---|---|
| Verdicts | 39 pass / 11 fail / 0 uncertain | 41 pass / 8 fail / 1 uncertain |
| Privacy leaks outside budgeted tails | 0 | 0 |
| DB/hearing mismatches | 1 run (seed 45, see below) | 0 |
| Stale writes rejected by `version` | 0 | 1 |
| Applies aborted (phase moved mid-apply) | 0 | 170 |
| Reset exposure tail p50/p95/max | 116.3 / 172.0 / 208.7 ms | 124.2 / 204.6 / 238.7 ms |
| Reconcile latency p50/p95 | 61.7 / 506.8 ms | 94.0 / 493.9 ms |

**Result: the lock-off arm found no mixed or stale state.** The `version` check plus the abort before each apply stage caught every race: 170 aborted applies and 1 rejected stale write, with no wrong routing left in place. Without the lock the controller does more wasted work (reconcile p50 94.0 vs 61.7 ms), but it is not less safe. As the plan says, this is reported honestly and the topic is dropped. The lock stays as cheap insurance.
- The human-join tail appeared in 13 lock-on runs but only 1 lock-off run. Not investigated.

**Why runs failed.** Each was checked in its trace. None was a privacy leak.

1. **Dead air after Aria's own connection resets (most failures).** The hold music comes from Aria, so while her session rebuilds, Ravi hears nothing.
   - One `aria_full_reconnect` gave 501–581 ms (seeds 3, 7 in both arms, 39), just over the 500 ms limit. This matches the reset matrix (p50 398.6 ms).
   - Two resets close together, at least one of them Aria's, gave 514–1140 ms (seeds 2, 6, 18, 23, 29, 40, 41, 47, 48).
   - Fix, not built: publish the music from a separate participant.
2. **Aria wedged: silence for the rest of the call (seed 27, both arms, reproducible).** An Aria full reconnect followed about 60–70 ms later by a resume leaves her SDK listing `aria-voice` and `hold-music`, but the server never gets them back. The server-behind retry runs out, and Ravi hears silence for about 4.9 s, until the ring timeout ends the run.
   - A republish of her tracks was tried: `publish_track` never returned. That code was removed.
   - A possible fix, not built: Aria drops the room and joins fresh. Decision pending with Moin.
3. **Ravi's own outgoing audio stalled (seed 45, lock on).** After two back-to-back Ravi resumes, Priya's client is subscribed to `ravi-voice` (confirmed by her `track_subscribed`), but the frames carry no tone. Routing was right, so this is outside the controller.
4. **Harness limit (seed 28, lock off: `uncertain`).** Two Ravi full reconnects about 60 ms apart: the run hit the 90 s timeout. An earlier run showed the SDK's `simulate_scenario` never returning for the second one. Resets now have a 10 s timeout and are graded `uncertain`, but this run still timed out elsewhere.

**Fixes made along the way:**
- **`UpdateSubscriptions` for an absent identity blocks about 3.0 s, then returns 503** (measured: never joined 3020 ms, just left 3007 ms). This held the reconcile lock, and a caller who hung up during that time was never processed: the call stayed CONNECTED (seed 3 in an early run). Fix: each call is capped at `UPDATE_TIMEOUT_S = 0.5` s (normal p95 is 18.9 ms), then goes through the usual "still present?" check.
- Fuzz harness: wait for Priya's script to end before grading; 10 s timeout per reset injection; split dead-air runs when Ravi leaves the room.

How to run: `PYTHONPATH=scripts .venv/Scripts/python -u scripts/run_fuzz.py --seeds 1-50 --lock both` (about 25 min), then `.venv/Scripts/python scripts/make_report.py`.

## Final measurement on the finished code (2026-12-09)

Run on mains power, after the fuzzer fixes (0.5 s `UpdateSubscriptions` cap, etc.). These are the numbers in the README and `reports/REPORT.md`.

- Happy path, fast path off: `reports/happy-path/20261209T065623Z-happy-fp0.json`: 10 pass, 0 leaks. Join tail in 1/10 runs, 108.5 ms (under the 150 ms budget). Reconcile p50 22.9 ms.
- Happy path, fast path on: `reports/happy-path/20261209T065714Z-happy-fp1.json`: 10 pass, 0 leaks. Hold-entry p50 153.1 / max 171.9 ms. No join tail. Dead air max 64.2 ms. Reconcile p50 26.3 ms, apply call p50 1.9 ms, fast path p50 7.1 ms.
- Reset matrix: `reports/resets/20261209T070417Z-resets-fp1.json`: 50 pass, 0 leaks.

| Reset | Runs with exposure | Exposure max | Max dead air max |
|---|---|---|---|
| ravi_resume | 0/10 | — | 82.5 ms |
| ravi_full_reconnect | 10/10 | 216.2 ms | 126.2 ms |
| ravi_rejoin | 10/10 | 194.9 ms | 122.8 ms |
| aria_resume | 0/10 | — | 109.2 ms |
| aria_full_reconnect | 1/10 | 70.0 ms | 400.0 ms |

Note: an earlier attempt the same day ran on battery power (CPU throttled, about 2x slower). Moin chose to discard those reports and keep only the mains-power runs.

## Day plan (about 7 working days; adjust with Moin)

1. **Day 1, infra and proof of the core claim.**
   - Run docker-compose.
   - Get one Python bot to publish a tone and another to receive it.
   - Use `UpdateSubscriptions` to turn hearing off and on.
   - **Reproduce the reset leak:** subscribe selectively, force a full reconnect, and observe whether defaults come back.
   - Record the findings in this file. If defaults do **not** come back on self-hosted, tell Moin at once, because that changes the story.
2. **Day 2:** Postgres schema, `phases.py` with unit tests, apply engine, happy path end to end with tone bots.
3. **Day 3:** timers, dialer, Priya bot behaviours, failure cases 1–7 as tests.
4. **Day 4:** reconcile triggers, case 8 (Ravi reconnect, Aria reconnect, LiveKit container restart), exposure measurement.
5. **Day 5:** seeded fuzzer, the lock-off experiment, first full report.
6. **Day 6:** README, architecture diagram, optional real-voice Aria for the demo.
7. **Day 7:** write-up draft (only real numbers), 2-minute demo video script, review with Moin.

## Definition of done for Version 1

- `docker compose up` plus one command runs every scenario and the fuzzer, and prints a report.
- Cases 1–8 each have a test with a pass/fail/uncertain verdict, computed from the probe and the trace.
- The report gives p50/p95 for exposure ms after a reset, dead air ms per transition and reconcile latency, all from real runs.
- The README says plainly that this implements Synthio's published design, credits the post and lists the limits honestly.
