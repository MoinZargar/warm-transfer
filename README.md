# warm-transfer

Open-source implementation of the one-room warm-transfer design from Synthio Labs' post
[*Anatomy of a Warm Transfer*](https://synthiolabs.com/blog/anatomy-of-a-warm-transfer) (Shashank Tyagi), plus a chaos test suite.

The design is theirs. This repo builds it on self-hosted LiveKit, stores the routing in Postgres, and
measures in milliseconds whether it holds up under resets, races and every way the human side can fail.

Technical spec: [`docs/tech-spec.md`](docs/tech-spec.md).

## The problem in one example

Ravi (caller) talks to Aria (AI voice agent). Aria needs a nurse, Priya. Aria puts Ravi on hold,
briefs Priya privately ("possible adverse event, patient sounds anxious"), then connects them.

All three stay in **one LiveKit room**. Only *who hears whom* changes:

| Phase | Ravi hears | Aria hears | Priya hears |
|---|---|---|---|
| TALKING | Aria | Ravi | — |
| HOLD / DIALING | hold music | nobody | — |
| BRIEFING | hold music | Priya | Aria |
| CONNECTED | Priya | nobody (parked as backup) | Ravi |

Two rules must always hold:

1. **Privacy:** Ravi never hears the briefing.
2. **No dead air:** Ravi is never left in silence for more than 500 ms while the call is live.

The catch, as the post explains: the media server does not keep subscriptions when a session is
rebuilt. After a reconnect, everyone hears everyone again. So the intended routing must live outside the
media server and be re-applied after every event that can reset it.

## How it works

```mermaid
flowchart LR
    subgraph Room["One LiveKit room"]
        R["Ravi (caller)<br/>ravi-voice"]
        A["Aria (AI agent)<br/>aria-voice + hold-music<br/>hosts the controller"]
        P["Priya (human)<br/>priya-voice"]
    end
    A -- "events: transfer, answered,<br/>left, reconnected, track published" --> C["CallController<br/>per-call lock"]
    C -- "conditional UPDATE<br/>(phase, version)" --> DB[("Postgres<br/>calls + transitions")]
    C -- "UpdateSubscriptions<br/>3 ordered stages" --> LK["LiveKit RoomService"]
    LK -. "who hears whom" .-> Room
    D["Dialer"] -- "starts Priya" --> P
    C --> D
```

- **Phase in Postgres.** Every change is a conditional `UPDATE ... WHERE version = $read`, plus an
  audit row in `transitions`. A stale writer loses and retries.
- **Reconcile.** Read the phase, list the room, compute the subscriptions the phase requires, apply them.
  It runs after every event and every 5 s.
- **Ordered apply.** Three stages: (1) unsubscribe what must stop, except music; (2) subscribe what
  must start; (3) remove the music last. So Ravi is never briefly in silence, and never briefly hears
  something private. Each stage checks that the phase hasn't moved.
- **Fast path.** When a track appears (join, republish, reconnect), Aria blocks it at once from her
  local view, without waiting for a full reconcile.
- **Failure paths all end safely.** No answer, decline, voicemail, a silent human (deadline timer),
  a hang-up during or after the briefing, a failed connect: each returns Ravi to Aria. If Ravi hangs
  up, the call ends and Priya is released.

Code map: `src/wt/phases.py` (state machine, pure), `controller.py`, `apply.py`, `db.py`,
`agent/aria.py`, `bots/` (tone bots with FFT probes), `analysis.py` (grading from traces),
`fuzz.py`.

## How it is tested

No real voices and no phone lines. Each participant is a Python bot playing a pure tone: Ravi 300 Hz,
music 440 Hz, Priya 700 Hz, Aria 1000 Hz. Every bot runs an FFT every 20 ms and records which
tones it actually hears. Verdicts (`pass` / `fail` / `uncertain`) are computed from these recordings,
not from what the controller believes it did.

- Unit tests for the state machine.
- Integration tests for the happy path and failure cases 1–8. Case 8 covers resets: Ravi or Aria
  resume, full reconnect, rejoin, and a LiveKit server restart.
- A seeded fuzzer: random human behaviour, random resets, duplicate and stale events, and concurrent
  bursts. Any failing seed replays exactly.

## Setup

### Option A: everything in Docker (only Docker needed)

Needs [Docker](https://docs.docker.com/get-docker/) with Compose v2 (Docker Desktop on Windows/macOS works).

```sh
git clone https://github.com/MoinZargar/warm-transfer.git
cd warm-transfer

docker compose up -d                                   # LiveKit server + Postgres
docker compose --profile runner run --build --rm runner  # build the test image, run all tests
```

The `runner` container shares the LiveKit container's network, so the bots reach the server
at `localhost:7880` and the media stays on `127.0.0.1`, as it would on one host. Postgres is
reached as `postgres:5432`. The database schema is created on first use.

Measurement runs write JSON to `./reports` and traces to `./traces` on your machine:

```sh
docker compose --profile runner run --build --rm runner python scripts/run_happy.py --n 10 --fast-path 1
docker compose --profile runner run --build --rm runner python -u scripts/run_resets.py --n 10
docker compose --profile runner run --build --rm runner python -u scripts/run_fuzz.py --seeds 1-50 --lock both
docker compose --profile runner run --build --rm runner python scripts/make_report.py   # writes reports/REPORT.md
```

`--build` picks up code changes; leave it out to reuse the last image. Stop everything with
`docker compose down`.

The opt-in LiveKit restart test (`RUN_SERVER_RESTART=1`) restarts the LiveKit container, which
the runner lives inside, so run that one from the host (Option B).

### Option B: Python on the host, servers in Docker

Needs Docker, Python 3.12+ and [uv](https://github.com/astral-sh/uv) (`pip install uv`).

```sh
git clone https://github.com/MoinZargar/warm-transfer.git
cd warm-transfer
docker compose up -d                      # LiveKit + Postgres
python -m uv sync                         # creates .venv with pinned dependencies
cp .env.example .env
.venv/Scripts/python -m pytest -q         # Windows; on Linux/macOS use .venv/bin/python
```

Measurement runs:

```sh
.venv/Scripts/python scripts/run_happy.py --n 10 --fast-path 1
PYTHONPATH=scripts .venv/Scripts/python -u scripts/run_resets.py --n 10
PYTHONPATH=scripts .venv/Scripts/python -u scripts/run_fuzz.py --seeds 1-50 --lock both
.venv/Scripts/python scripts/make_report.py
RUN_SERVER_RESTART=1 .venv/Scripts/python -m pytest tests/test_resets.py -k server_restart -s
```

Ports used on the host: 7880 (LiveKit HTTP/WebSocket), 7881 (WebRTC TCP), 50000–50100/udp
(WebRTC media), 5432 (Postgres). Keep the machine awake during long runs: a sleeping laptop
pauses the bots, and those runs are graded `uncertain`.

## Results

All numbers come from the run files linked in [`reports/REPORT.md`](reports/REPORT.md), on one Windows laptop.

- **The reset leak is real.** In the first spike, a full reconnect, a rejoin or a republish restored
  default subscriptions in 5/5 trials each. A quick ICE resume kept them (0/5 leaked).
- **Happy path, 10 runs:** 10 pass, 0 leaks. When hold starts, Ravi still hears Aria for
  p50 153.1 ms (in-flight audio after the unsubscribe). Max dead air per run p50 0.0 ms, max 64.2 ms.
  Reconcile p50 26.3 ms; one `UpdateSubscriptions` call p50 1.9 ms.
- **One reset during the briefing, 10 runs per kind, 50 total:** 50 pass, 0 leaks.

| Reset | Runs where Ravi heard any briefing | Exposure max | Max dead air max |
|---|---|---|---|
| Ravi resume | 0/10 | — | 82.5 ms |
| Ravi full reconnect | 10/10 | 216.2 ms | 126.2 ms |
| Ravi rejoin | 10/10 | 194.9 ms | 122.8 ms |
| Aria resume | 0/10 | — | 109.2 ms |
| Aria full reconnect | 1/10 | 70.0 ms | 400.0 ms |

- **Fuzzer, 50 seeds × lock on/off:** 0 privacy leaks in 100 runs. With the per-call lock turned off,
  no mixed or stale routing appeared: the version check and the per-stage abort caught every race
  (170 aborted applies, 1 rejected stale write). The failures were dead air, not leaks; see Limits.

## What the tests found

- Without a fast path, Ravi heard Priya for p50 286.7 ms when she joined in 10/10 runs of the first
  measurement (`reports/happy-path/20261208T102407Z-happy-fp0.json`). A reconciler that only reacts
  was too slow; blocking from Aria's local view fixed it. On the final code the reconciler is faster:
  without the fast path 1/10 runs had a join tail (108.5 ms, under the 150 ms budget); with it, 0/10.
- After Aria's own reconnect, her SDK reports a republished track before the server lists it. An
  unsubscribe for a sid the server doesn't know yet is accepted silently and does nothing. Ravi
  heard the briefing for up to 2163.6 ms, until retries were added while the server lags.
- During Aria's full reconnect, her SDK reports everyone as disconnected for about 20 ms. Trusting
  that hung up on Priya. Departures are now confirmed with the server.
- `UpdateSubscriptions` for an identity that has just left blocks about 3 s, then returns 503. It
  held the lock and a caller's hang-up was missed, so each call is now capped at 0.5 s.

## Real-voice demo

`demo/` runs the same controller with a real voice agent (`livekit-agents`, free Groq tier) as Aria,
and you as Ravi and Priya in browser tabs. It is for a video only; no result above comes from it.
Setup: [`demo/README.md`](demo/README.md).

## Limits

- Local Docker on one laptop; bots instead of phones; no SIP. Numbers depend on the machine.
- **Join and reset tails are measured, not prevented.** When Priya joins, or Ravi fully reconnects,
  the server subscribes him by default before anyone can react. Worst seen in the final reset
  runs: 216.2 ms after Ravi's full reconnect (budget 300 ms). An earlier happy-path run saw 98.1 ms
  when Priya joins (budget 150 ms); the final one saw none. Publisher-side allow-lists would close this;
  not built.
- **The hold music comes from Aria,** so while Aria's own connection rebuilds, Ravi hears silence:
  up to 400.0 ms for one reset, and 500–1140 ms when resets come close together in the fuzzer. Music
  from a separate participant would fix it; not built.
- **One reproducible stuck case:** an Aria full reconnect followed about 70 ms later by a resume
  leaves her SDK unable to publish. Ravi hears silence until the ring timeout returns the call
  (about 4.9 s). Re-publishing hangs too.
- A LiveKit server restart kept the routing correct (phase survived in Postgres, 0 exposure), but
  meant 22.6 s of dead air while the media server was down. One run.
- These are results from this implementation on this setup. They say nothing about Synthio's product.

## License

MIT, see [LICENSE](LICENSE).
