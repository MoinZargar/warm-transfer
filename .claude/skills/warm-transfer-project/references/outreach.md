# Deliverables and outreach

## Deliverables

1. **A public GitHub repo** (Moin makes it public; ask first). The README should have:
   - At the top, one line: "Open-source implementation of the one-room warm-transfer design from Synthio Labs' post *Anatomy of a Warm Transfer* (Shashank Tyagi), plus a chaos test suite."
   - A diagram, a quick start (`docker compose up` plus one command) and a results table pulled from real reports.
   - A section on limits: local Docker, bots instead of phones, no SIP, and the numbers depend on the machine.
2. **A 2-minute demo video:**
   - Happy path with the probe view.
   - A reset injected: the leak, then the reconcile closing it.
   - A silent-nurse cancel.
   - The report table.
3. **A short write-up in Synthio's blog style:** what broke, how it was fixed, the real findings. Every number comes from `reports/`. Write "TBD" until a run produces it.

## Order of outreach (Moin does all of this himself)

1. Apply on YC Work at a Startup, with the repo link at the top of the application.
2. Send the main message to **Raj Vasantha (CTO)** on LinkedIn. Optionally send one to Supreet Deshpande (CEO).
3. On X, first reply once to a real Synthio or Raj post with a real technical comment. Then post a short thread tagging @SynthioLabs and Raj.

Message template (fill in the blank **only** with a real test result):

> I read your warm-transfer post and built an open-source version of the single-room routing design with a chaos suite. Repo and demo attached. One thing I found: ___. I've applied for the Software Engineer - AI role.

## Rules

- Never claim a bug in Synthio's product.
- Say plainly that this implements their published design.
- Use only synthetic personas, with no real patient data.
- Every number must come from real runs.
- Don't wait weeks: roles close. Aim to apply within about 7–10 days.
- Be honest about the odds: this raises the chance that someone actually reads the application, nothing more. Not verified: founders' emails, and how active the founders are on X.
