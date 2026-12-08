# Context: job, company, research, project choice

## The goal

Moin is applying for **Software Engineer - AI** at Synthio Labs. The role is remote in India, listed at $15K–$25K, and asks for 1+ years of experience (1–3+ in the body of the post). Many people apply. To stand out, he wants a small public project that shows real skill, sent directly to the founders.

- YC job post: https://www.ycombinator.com/companies/synthio-labs/jobs/Vd4zX2N-software-engineer-ai
- **The role is backend-heavy.** It asks for: Python, APIs, low latency and high availability, productionizing LLM workflows (prompting, retrieval, orchestration, **evals**), Docker/AWS (ECS/EKS/Lambda), CI/CD, PostgreSQL, Node.js, and voice systems (STT, TTS, streaming APIs). The aggregator listing also names Vapi, LiveKit and Deepgram.

## About Moin

- SDE-1 at Vahan.ai (YC S19), about 1.5 years of experience.
- Production stack: RabbitMQ, PostgreSQL, caching, rate limiting, cron jobs, APIs at scale.
- Based in India. Keep API costs low and prefer free tiers.
- He prefers simple explanations with sequential flows and examples.
- He has built a real-time chat abuse masker: an in-memory trie inside the chat server rather than a separate microservice. The lesson from it ("keep the hot path in memory, no network hop") is reused in this design.

## Company facts

- YC Spring 2025, founded 2024, team of about 29, based in San Francisco.
- Seed round of $5M led by Elevation Capital, with 1984 Ventures, Peak XV, YC and angels. Announced 19 Nov 2025.
- Products:
  - Jarvis: voice copilot for pharma field reps.
  - Ather: engagement with doctors (HCPs).
  - Helix: patient support.
  - Simulation Studio.
  - Atlas: an HCP 360 data platform.
- On AWS Marketplace. Has an ElevenLabs partnership.
- Founders:
  - Supreet Deshpande, CEO: linkedin.com/in/supreetdeshpande, X @iamsupreetd.
  - Sahitya Sridhar, COO/CPO: linkedin.com/in/sahitya-sridhar, X @sahitya0808.
  - Rajashekar "Raj" Vasantha, CTO: linkedin.com/in/rajashekar-v, X @RajashekarV95. **Raj writes most of the technical posts and is the main reader to impress.**
  - Company on X: @SynthioLabs.
- **DOSE benchmark** (17 Sep 2026): 9 TTS models pronouncing 274 drug names. Synthio's RxPronounce scored 91.2%, and general-purpose models scored 63–80%. Most of these figures come from secondary coverage.

## Engineering blog (https://synthiolabs.com/blogs), posts that matter

| Post | Author | Key points |
|---|---|---|
| Anatomy of a Compliant Voice Agent (/blog/anatomy-of-a-voice-agent) | Raj | Pipeline: audio, STT, LLM with guardrails, TTS. Target **under 800 ms** end to end. Speculative execution. Endpointing and barge-in are hard. |
| Why We Evaluate Voice Agents in Voice (/blog/why-we-evaluate-voice-agents-in-voice) | Raj | Another voice agent should test a voice agent. Text evals miss timing, interruptions and STT errors on drug names. Treated like CI. |
| Keep the Model in the Driver's Seat (/blog/keep-the-model-in-the-drivers-seat) | Raj | Thin harness. Deterministic code only for permissions, scoping, audit, retry and sandboxing. Progress is measured by code deleted. |
| Building Reliable AI Agents for Life Sciences (/blog/building-reliable-ai-agents-for-life-sciences) | Raj | Context assembled at runtime, hybrid retrieval, a verifier before TTS, async session scoring, safe self-modification. |
| **Anatomy of a Warm Transfer** (/blog/anatomy-of-a-warm-transfer) | **Shashank Tyagi, Software Engineer - AI** | **The design this project implements.** See `problem-and-design.md`. |
| When the Product Talks Back (/blog/when-the-product-talks-back) | Niteeq Sheik, FDE | Testers that start from a goal. A two-agent voice tester. "Uncertain" is better than a false pass. |
| Engineering the Agentic Extraction Engine for Jarvis (/blog/engineering-the-agentic-extraction-engine-for-jarvis) | Aman Madhukar | Event ingestion, extraction, modules, CRM. No detail on failure handling. |
| Shipping Features at Conversation Speed (/blog/shipping-features-at-conversation-speed) | Eng team | A disposable VM per agent, a shared chat thread, screen recordings. |
| Evaluation, Monitoring & Continuous Improvement (EMCI) for Medical Voice Agents (/blog/evaluation-monitoring-continuous-improvement-for-medical-voice-agents) | — | LLM judges plus human experts, drift monitoring. |

## Why warm transfer was chosen

1. **STT on drug names (rejected).** It's already solved in industry by keyterm boosting (Deepgram up to 100 terms, AssemblyAI up to 1,000), medical STT modes (AssemblyAI Medical Mode, Google MedASR), trie-based contextual biasing in research (TCPGen) and LLM post-correction. Only a measurement angle (latency plus new drugs plus Indian accents) was left. Open datasets found: EKA medical ASR (Indian accents, MIT), MultiMed EN (MIT), DOSE audio on Hugging Face (license unconfirmed).
2. **Warm transfer (chosen).** It matches the role (the post's author has the same title), LiveKit is in the job post, and it plays to Moin's backend and reliability strengths. It's free to run locally. Its weakness is that Synthio already published the design, so the value is in execution, tests, measurements and the add-ons.
3. **Extraction pipeline (rejected).** Closest to his résumé (RabbitMQ, outbox, idempotency), but it's the least voice/AI option and hard to demo memorably.

## Industry research on warm transfer

- **SIP:** RFC 5589 defines blind and attended (consultative) transfer via REFER and Replaces. Telecom-level, no AI.
- **Twilio:** a conference call plus the Participants API.
- **Vapi:** 5 warm-transfer modes, Twilio only.
- **Retell:** warm transfer with an auto summary and human detection. Users report dead air and hold problems.
- **LiveKit:**
  - `WarmTransferTask` (Python, beta) uses **two rooms**. The caller's audio is disabled with hold music. The human is dialed via SIP into a consultation room, briefed there, then moved into the caller's room with `MoveParticipant`.
  - On failure, the docs say the caller conversation resumes only on the ring timeout. Decline and voicemail are handled through tools, with the outcome unclear.
  - A forum post (Jul 2026, no answer) says `MoveParticipant` is **LiveKit Cloud-only**. Not confirmed.
  - The LiveKit docs do **not** mention that subscriptions are lost on reconnect. Synthio found that themselves.
- **The gap this project fills:** no open-source warm transfer for **self-hosted** LiveKit with guaranteed recovery after a reset, tested under chaos.
