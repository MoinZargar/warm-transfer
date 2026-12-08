---
name: warm-transfer-project
description: Full handoff for the warm-transfer project Moin is building to apply for the Synthio Labs "Software Engineer - AI" role. Use before doing ANY work in this repo - planning, coding, testing, writing the README or write-up, or drafting outreach. Covers why the project exists, the problem, Synthio's published design, the decisions already made, the exact Version 1 build (stack, layout, data model, state machine, apply engine, bots, chaos tests, metrics, day plan), the Version 2 plan (NOT to be built until Moin says so), honesty rules and outreach.
---

# Warm-transfer project: handoff

Last updated: 2026-12-08. Status: **Version 1: happy path, failure cases 1–8 done** (29 pass + 1 opt-in server-restart test; human-join gap measured against 150 ms by Moin's decision; reset exposure against 300 ms; see the "Findings" sections in `references/v1-implementation.md`). Seeded fuzzer + lock experiment done (lock off found no mixed state; dead-air limits from Aria-hosted music and a wedged-Aria case documented); first report in `reports/REPORT.md`. Next step: README, architecture diagram, optional real-voice Aria demo.

## Read in this order

1. This file: the summary and the hard rules.
2. `references/context.md`: the job, the company, the research, and why this project was chosen.
3. `references/problem-and-design.md`: the problem in plain words, Synthio's design, the failure cases, and the race discussion.
4. `references/v1-implementation.md`: **what to build now**, in detail.
5. `references/participants-and-modes.md`: how the Ravi, Priya and Aria bots work in test mode, and demo mode with real STT/LLM/TTS.
6. `references/testing-and-metrics.md`: the tone bots, the chaos tests and what to measure.
7. `references/v2-plan.md`: later work. **Do not build until Moin says so.**
8. `references/outreach.md`: the write-up, the demo and how to contact the founders.

## One-paragraph summary

Moin (SDE-1 at Vahan.ai, about 1.5 years of experience; his stack is RabbitMQ, Postgres, caching, rate limiting, cron and APIs) is applying to Synthio Labs (YC, voice AI for pharma). He is building an open-source **warm-transfer controller**. An AI voice agent ("Aria") puts the caller ("Ravi") on hold, briefs a human ("Priya") privately, then connects them. All three stay in **one LiveKit room**, and only the subscriptions ("who hears whom") change. The intended routing lives in **Postgres**, and a **reconciler** reapplies it after a reset. **Chaos tests** with tone-playing bots prove two rules hold: the caller never hears the briefing, and the caller is never left in silence. Every result is measured in ms. This openly implements the design from Synthio's own post "Anatomy of a Warm Transfer", and adds tests and measurements.

## Decisions already made (do not re-open without Moin)

- The project is **warm transfer**, Option 2. It was chosen over Option 1 (speech-to-text on drug names: vendors already solve it) and Option 3 (CRM extraction pipeline: least voice/AI). See `references/context.md`.
- **One-room design** (Synthio's). The two-room design (LiveKit's `WarmTransferTask` with `MoveParticipant`) is only a possible Version 2 comparison.
- **No separate per-call event queue or "call desk" in Version 1.** Moin judged the race too unlikely in practice to headline. Keep only a **per-call `asyncio.Lock`** around reconcile, which **reads the latest phase inside the lock**, plus a **`version` column with conditional UPDATE**. The chaos suite runs once with the lock off (`RECONCILE_LOCK=0`). If that finds mixed states, report it as a finding. If not, say so honestly and drop it.
- **No fencing tokens, leases, sweeper, RabbitMQ, outbox or crash recovery in Version 1.** These are Version 2 only.
- **No phone lines (SIP).** The human is a bot that joins the room. **Free tools only:** self-hosted LiveKit in Docker, Postgres in Docker, Python.
- **Tests use tone bots, not real AI voices**, so a run costs nothing and the results are exact. A real LLM voice for Aria is an optional demo extra at the end of Version 1.
- **Two modes, same controller code.**
  - **Test mode:** Ravi, Priya and Aria are Python bots playing tones (300, 700 and 1000 Hz, plus music at 440 Hz). Ravi's bot runs an FFT to prove who he heard. Priya's bot is started by the dialer, with a set behaviour (answer, no answer, decline, voicemail, silent, hang up). Aria hosts the controller and gets "transfer needed" from the test harness.
  - **Demo mode (video only):** Aria uses the `livekit-agents` STT/LLM/TTS plugins on free tiers. Ravi and Priya are real people in a browser.
  - **We do not build STT or TTS**; the ready-made plugins are used in demo mode only. Details: `references/participants-and-modes.md`.

## Hard rules

1. **Say plainly** in the README, the write-up and the outreach that this implements Synthio's published design. Credit the post and its author (Shashank Tyagi, Software Engineer - AI).
2. **Never claim a bug in Synthio's product.** We have no access to it.
3. **Every number in the write-up comes from real runs** in this repo. Never invent or estimate results. Put a blank or "TBD" until a run produces the number.
4. **No real patient data.** Only synthetic personas (Ravi, Aria, Priya).
5. **Report uncertainty honestly.** A test verdict is `pass`, `fail` or `uncertain`, never a forced pass.
6. **Be honest with Moin about his odds.** A strong project improves his chances but guarantees nothing.
7. **Keep explanations simple.** Moin asked for plain language, step-by-step flows and examples. Use the Ravi/Aria/Priya example.
8. **Ask before** committing, pushing, publishing, or contacting anyone. Moin does the outreach himself.
9. **Version 2 items stay unbuilt** until Moin explicitly says to start them.

## Visual explainer

A step-through page of the scenarios (happy path, silent nurse, reset, race and fix):
- https://claude.ai/artifact/5zaW7NRMywWRcYYMrx5HCU
- Source: `C:\Users\MOIN\Projects\synthio-explainer\index.html`

It still shows the "call desk" as a component. In Version 1 that role is the per-call lock, not a queue. Update the page if Moin asks.

## Open items to check on Day 1 (write the answers into `references/v1-implementation.md`)

- Does a full disconnect and reconnect of a participant on self-hosted LiveKit really restore default subscriptions (auto-subscribe)? Does a quick ICE "resume" keep them? Synthio's post says a rebuild restores defaults. Confirm it on our setup.
- `RoomService.UpdateSubscriptions` via `livekit-api`: confirm the exact request fields and that it works for any participant identity.
- Can the server API report what a participant is **actually** subscribed to? We believe `ListParticipants` reports published tracks, not subscriptions. If so, "actual hearing" comes from the bots' own reports. That matters for the Version 2 sweeper.
- Docker Desktop on Windows: which LiveKit flags make the host Python SDK connect (`--dev --bind 0.0.0.0 --node-ip 127.0.0.1`, plus the UDP port range).
