# Testing and metrics

## Why tone bots

A real speech pipeline would add cost and noise, and it can't prove *who* was heard. Instead, every source plays a unique sine tone. Ravi's bot runs an FFT on what it receives, which proves from real audio what Ravi hears: this checks the actual audio, not just the configured subscriptions.

| Source track | Tone |
|---|---|
| `ravi-voice` | 300 Hz |
| `hold-music` | 440 Hz |
| `priya-voice` | 700 Hz |
| `aria-voice` | 1000 Hz |

The tones are spaced so that FFT bins at 48 kHz with 20 ms windows separate them cleanly. Check this on Day 1, and widen the spacing if Opus artefacts blur them.

## Publishing a tone (`bots/tone.py`)

- `rtc.AudioSource(48000, 1)` plus `rtc.LocalAudioTrack.create_audio_track(name, source)`, published with `publish_track`.
- Push 10 ms frames (480 samples of int16) of `sin(2π f t)` in a loop, keeping the phase continuous between frames.

## The probe (`bots/ravi.py`)

- The Ravi bot joins with **default auto-subscribe on**, like a real client, so it shows the reset leak if one happens.
- For each subscribed remote audio track, run `rtc.AudioStream(track)` and read its frames.
- Every 20 ms window, FFT the samples and mark each known tone above an energy threshold as heard.
- Every 20 ms, write a probe record to the trace: `{"t_ms", "listener": "ravi", "hears": [...track names identified by tone...]}`. Use the tone frequency, not the track name, so the evidence comes from the audio itself.
- Do the same, more simply, for the Aria and Priya bots if their hearing needs checking (for example, Aria must hear nothing during HOLD).

## Fault injection (how each case is caused)

| Case | Injection |
|---|---|
| 1 no answer / decline | Priya bot never joins (ring timeout), or joins and sends `decline` |
| 2 voicemail | Priya bot joins and sends `voicemail` |
| 3 silent human | Priya bot joins and publishes silence (or nothing), never sends `put_through` |
| 4 hang-up in briefing | Priya bot disconnects N ms after joining |
| 5 hang-up after connect | Priya bot disconnects N ms after CONNECTED |
| 6 connect fails | test hook makes the apply engine raise during the CONNECT stage |
| 7 caller leaves | Ravi bot disconnects at a random phase |
| 8a Ravi reset | Ravi bot `disconnect()` then reconnect with the same identity (full rejoin) |
| 8b Aria reset | Aria's room connection dropped and rejoined |
| 8c server reset | `docker restart` of the livekit container (rooms may be lost: record what really happens and mark it `uncertain` if the room is gone) |

## Invariants checked from the trace

1. **Privacy:** while phase ∈ {HOLD, DIALING, BRIEFING}, Ravi's probe never shows 1000 Hz or 700 Hz. A violation records its start, end and duration (the **exposure ms**).
2. **No dead air:** while the call is live and not DONE, Ravi's probe never has an empty `hears` for longer than `DEAD_AIR_MS` (start at 500, and document the value used).
3. **No stuck call:** within `TRANSFER_LIMIT_S` (say 60 s) of `transfer_requested`, the phase is CONNECTED, TALKING or DONE.
4. **DB and audio agree:** about 1 s after the last reconcile, the probe matches `routing_for(phase)` for Ravi.

Reset cases always show some exposure in the gap before reconcile. The finding is **how long** it lasts: report p50 and p95, not pass/fail alone. A case is `pass` if exposure stays under a stated budget, `fail` if over, and `uncertain` if the probe or trace is missing data (for example, a container restart dropped the room).

## Fuzzer (`tests/test_fuzz.py`)

- A seeded generator (`random.Random(seed)`) builds a random sequence of the events and faults above, with random gaps between 0 and 300 ms.
- It runs the sequence and checks the invariants after every step.
- It saves the seed and the trace of every failing run, so any failure can be replayed exactly.
- Run N sequences (start with 200, then increase as time allows). Hypothesis stateful testing is optional; the seeded generator is enough and works easily with asyncio.
- **Lock experiment:** run the same seeds with `RECONCILE_LOCK=1` and with `RECONCILE_LOCK=0`, and compare the invariant-4 violations (mixed or stale routing). Report what really happens, even if it's "0 differences".

## Metrics in the report (all from traces)

| Metric | Definition |
|---|---|
| Exposure ms | Duration of each privacy violation after a reset (p50, p95, max, count) |
| Dead air ms | Longest empty-`hears` gap per transition type (hold, connect, cancel) |
| Reconcile latency | Trigger event received until the last apply stage finishes |
| Apply call latency | Each `UpdateSubscriptions` call duration |
| Case verdicts | pass / fail / uncertain per scenario, with the reason |

Each report writes `reports/<date>-<run>.json` and a `.md` summary, with machine info (CPU, OS, Docker version, LiveKit version), because ms numbers depend on the machine. Local Docker numbers aren't production numbers, and the write-up must say so.
