# Real-voice demo

The demo shows the same warm-transfer controller the tests use, with a real voice agent instead of
tone bots. It is for the demo video only; no number in the README or the reports comes from it.

- **Aria** is a voice agent built with `livekit-agents`: speech-to-text, an LLM and text-to-speech.
- **Ravi** (the caller) and **Priya** (the nurse) are browser tabs with your microphone.
- **Monitor** is a third tab: the phase from Postgres, the intended routing and a live transcript.

The demo has its own Python environment in `demo/.venv`, because `livekit-agents` pins a different
`livekit` SDK version than the tests use. The tests are not affected.

## What changes from test mode

| | Test mode | Demo mode |
|---|---|---|
| Aria's voice | 1000 Hz tone | TTS of what the LLM says |
| Hold music | 440 Hz tone | Self-made arpeggio, generated in code |
| "Transfer needed" | Test harness | LLM tool `request_transfer`, when Ravi mentions a side effect |
| Dialing Priya | Bot joins after a delay | Priya's tab rings; she clicks Answer or Decline |
| "Put him through" | Bot sends `put_through` | Priya clicks the button, or says it and the LLM calls `complete_transfer` |
| Aria's ears | Subscriptions only | Subscriptions, plus audio passes to the agent only from a track the phase allows |

The controller, the phase table, Postgres, the apply engine and the reconciler are unchanged.

## Providers (free tiers)

- **Required: Groq.** It covers all three parts: STT (`whisper-large-v3-turbo`), the LLM
  (`openai/gpt-oss-120b` by default) and TTS (`canopylabs/orpheus-v1-english`).
- **Optional: Deepgram.** If `DEEPGRAM_API_KEY` is set, Deepgram does STT (streaming, faster) and
  TTS (Aura) instead; Groq still runs the LLM.

## Setup, step by step

1. **Get a Groq API key.** Sign in at https://console.groq.com, open **API Keys**, click
   **Create API Key**, and copy it.
2. **Groq TTS terms.** The Orpheus TTS model may ask you to accept its terms once. Open the
   playground at https://console.groq.com/playground, choose the model
   `canopylabs/orpheus-v1-english`, and accept if asked. Skip this if you use Deepgram for TTS.
3. **Optional: a Deepgram key.** Sign up at https://console.deepgram.com (free credit), create an
   API key, and copy it.
4. **Add the keys to `.env`** in the repo root (it is never committed):

   ```
   GROQ_API_KEY=gsk_...
   # optional
   DEEPGRAM_API_KEY=...
   ```

5. **Start LiveKit and Postgres** (same as for the tests):

   ```
   docker compose up -d
   ```

6. **Install the demo environment** (once):

   ```
   python -m uv sync --project demo
   ```

7. **Start the demo** from the repo root:

   ```
   demo/.venv/Scripts/python demo/voice_demo.py
   ```

   On macOS or Linux: `demo/.venv/bin/python demo/voice_demo.py`. It prints three links.

8. **Open the three links in Chrome**, each in its own window:
   - http://localhost:8090/?as=patient
   - http://localhost:8090/?as=nurse
   - http://localhost:8090/?as=monitor

9. **Use headphones.** With speakers, Aria hears herself through your microphone.

When a call ends (Ravi hangs up), the demo starts a fresh call by itself. Reload the Ravi tab and
click **Call Aria** again. Stop the demo with Ctrl+C.

### Playing Ravi and Priya alone

Both tabs use the same microphone. Use the **Mute mic** buttons so only the person you are playing
is live:

- While you are Ravi: Ravi unmuted. Priya has not joined yet.
- After Priya answers: mute Ravi, unmute Priya. Ravi is on hold anyway, so nobody hears his tab.
- After "Put him through": unmute the one you are speaking as, mute the other.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `DEMO_PORT` | 8090 | Port of the demo web page |
| `DEMO_RING_TIMEOUT_S` | 30 | How long Priya's tab rings before Aria gives up |
| `DEMO_BRIEFING_DEADLINE_S` | 300 | How long the briefing may last before the transfer is cancelled |
| `DEMO_CALLER_GRACE_S` | 5 | Wait after Ravi drops before the call ends |
| `DEMO_LLM_MODEL` | plugin default | Groq model id for the LLM |
| `DEMO_TTS_VOICE` | `aura-2-thalia-en` | Deepgram voice, if Deepgram is used |

Each call writes a trace to `traces/demo-*.jsonl`.

## Scenes for the 2-minute video

Every scene starts with a fresh call. Keep the Monitor tab visible.

1. **Happy path (about 60 s).**
   - Ravi: "Hi, I started Zentrovir last week and I've had a rash on my arms since Tuesday."
   - Aria says she will bring in a nurse and asks Ravi to hold. Ravi's tab shows **Hold music:
     hearing**. The Monitor shows HOLD, then DIALING.
   - Priya's tab rings. Click **Answer**. Aria briefs Priya. The Monitor marks those lines
     private, and Ravi's tab still shows only hold music.
   - Priya: "Thanks, put him through" (or click **Put him through**). The phase becomes CONNECTED,
     and Ravi's tab shows **Priya: hearing**.
2. **Network reset during the briefing (about 25 s).** During the briefing, click
   **Simulate network reset** on Ravi's tab. His connection is rebuilt, and LiveKit gives him
   default subscriptions. The controller removes them again, and Ravi stays on hold music.
   The tests measure the tail this leaves: up to 216.2 ms in the final reset matrix.
3. **The nurse cannot take it (about 20 s).** Click **Decline** on Priya's tab while it rings.
   The phase goes back to TALKING and Aria tells Ravi a nurse will call back. For a silent nurse
   instead, start the demo with `DEMO_BRIEFING_DEADLINE_S=20`, answer, and say nothing.
4. **The numbers (about 15 s).** Show `reports/REPORT.md`: the measured happy path, reset matrix
   and fuzzer results from the tone-bot runs.
