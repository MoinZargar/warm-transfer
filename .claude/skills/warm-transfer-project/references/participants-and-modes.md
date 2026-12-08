# Participants and modes: how Ravi, Priya and Aria work

There are two modes. The controller code (state machine, Postgres, apply engine, reconciler) is **identical** in both; only the participants change.

- **Test mode:** tone-playing bots. Used for every chaos test. Costs nothing.
- **Demo mode:** a real voice agent and real people. Used only for the 2-minute demo video, as an optional step at the end of Version 1 (Day 6).

STT and TTS are **not built by us**. They are ready-made `livekit-agents` plugins, used **only in demo mode**. Speech has nothing to do with the transfer logic, which only changes who hears whom.

## Test mode

Each participant is a small Python script that joins the LiveKit room as a real participant, using the `livekit` rtc SDK.

### Ravi bot (caller): `bots/ravi.py`

- Joins as identity `ravi`, with default auto-subscribe **on** (like a real client, so a reset leak shows up if it happens).
- Publishes track `ravi-voice`: a 300 Hz tone.
- Receives every track it is subscribed to. Every 20 ms it runs an FFT and identifies the tones it hears:
  - 1000 Hz means Aria (`aria-voice`)
  - 440 Hz means the music (`hold-music`)
  - 700 Hz means Priya (`priya-voice`)
- Writes a probe record to the trace every 20 ms. This proves from **real audio** whether Ravi heard the briefing or sat in silence.
- Can be told to disconnect and rejoin with the same identity, to simulate a network blip (case 8a), or to leave (case 7).

### Priya bot (nurse): `bots/priya.py`

- **Not running at the start.** When Aria "dials", `BotDialer` (in `dialer.py`) starts the Priya bot after `ring_delay_ms`. This replaces a phone call; there is no SIP.
- Joins as identity `priya` and publishes track `priya-voice`: a 700 Hz tone.
- Each test gives her one behaviour:

| Behaviour | What the bot does | Event it causes |
|---|---|---|
| `answer` | joins, waits, sends data message `put_through` on topic `wt.control` | `human_answered`, then `briefing_done` |
| `no_answer` | never joins | `ring_timeout` |
| `decline` | joins, sends `decline` | `human_declined` |
| `voicemail` | joins, sends `voicemail` | `human_voicemail` |
| `silent` | joins, publishes silence, never sends `put_through` | `briefing_deadline` |
| `hangup_during_briefing` | leaves N ms after joining | `human_left` in BRIEFING |
| `hangup_after_connect` | leaves N ms after CONNECTED | `human_left` in CONNECTED, so Aria hands back |

### Aria (AI agent): `agent/aria.py`

- A Python process that joins as identity `aria`, with auto-subscribe **off** (the controller decides what she hears).
- Publishes **two tracks at join**: `aria-voice` (a 1000 Hz tone) and `hold-music` (a 440 Hz tone).
- Hosts the controller for its calls: the state machine, Postgres, the apply engine, the reconciler, timers and the per-call lock.
- **No AI in test mode.** "Transfer needed" (`transfer_requested`) is sent by the test harness as a data message on `wt.control`, standing in for the moment the LLM would decide.

### Why tones instead of voices

1. **Free:** no STT, LLM or TTS API calls.
2. **Repeatable:** the same result every run, so failures can be replayed by seed.
3. **Provable:** each tone identifies exactly who was heard. With real speech, proving "Ravi heard Aria, not Priya" is hard and noisy.

## Demo mode (video only, optional, Day 6)

- **Aria** becomes a real voice agent built with `livekit-agents`:
  - STT: Deepgram (free credit).
  - LLM: Groq or Gemini (free tier). Use whichever is free when building, and record the choice here.
  - TTS: Deepgram Aura or Cartesia (free credit).
  - LLM tools:
    - `request_transfer`: called when Ravi mentions a possible side effect. Replaces the test-mode data message.
    - `complete_transfer`: "put him through".
  - The LLM writes the briefing summary from the conversation, and TTS speaks it to Priya. During the briefing the prompt is remapped so Aria knows she is talking to a colleague, not the patient.
  - When parked after connect: idle prompts and the inactivity timeout are suppressed.
  - `hold-music` becomes a real music file. Use only royalty-free or self-made audio.
- **Ravi** is Moin, talking in a browser connected to local LiveKit (the LiveKit Meet example or the Agents Playground, with a token we generate). **Check on Day 6** that the chosen browser client works with a local self-hosted server.
- **Priya** is a second browser tab, or a friend.
- API keys go in `.env` only, never committed.
- **Fallback if time runs short:** the demo uses test mode, with tones, plus a live view of the trace and probe. That is still a valid demo.
