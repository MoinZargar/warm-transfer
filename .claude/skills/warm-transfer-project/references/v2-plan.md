# Version 2 plan: DO NOT BUILD until Moin says so

This list exists so the Version 1 design leaves room for it. Don't write any of it, scaffold it, or add dependencies for it until Moin explicitly starts Version 2. If a Version 1 task seems to need one of these items, ask Moin first.

## 1. Crash recovery for the controller (leases and fencing)

- **Problem:** if Aria's worker process crashes mid-transfer, Ravi stays on hold music, because nobody owns the call any more.
- **Design:**
  - Add `owner_worker`, `lease_until` and `fencing_token` to `calls`. The owner renews its lease every 2 s.
  - On startup and periodically, a worker claims calls whose lease has expired and whose phase isn't DONE: it sets `fencing_token = fencing_token + 1` and becomes the owner.
  - The new owner rejoins the room, reads the phase, reconciles, and restores timers from the DB.
  - Every write includes `AND fencing_token = $mine`, so a frozen old worker that wakes up gets 0 rows and stops.
  - Honest limit: LiveKit API calls can't check our token, so check the lease before each call. Document this.
- **Needs:** timers persisted in a `timers` table (`call_id, kind, fire_at, set_at_version, fired`) instead of only in memory.
- **Test:** kill the worker process at random phases, then measure time to recovery and stuck time.

## 2. Drift sweeper

- **Problem:** reconcile runs on events. If an event is missed, nothing triggers a fix.
- **Design:**
  - A separate loop, every 3 s, compares what participants **actually** hear with `routing_for(phase)`.
  - If they differ, it inserts a `drift_detected` event and signals the owner (Postgres `LISTEN/NOTIFY`). The owner reconciles.
  - The sweeper never touches LiveKit itself, so there's still only one writer.
- **Blocker to resolve first:** whether the server API can report actual subscriptions (checked on Day 1 of Version 1). If it can't, actual state has to come from client reports. That works for the test bots, but production would need its own approach.

## 3. Callbacks that never get lost (RabbitMQ and outbox)

- **Problem:** if every human fails, an adverse-event caller must still be followed up.
- **Design:**
  - On final cancel, insert an `outbox` row in the same transaction as the phase change.
  - An outbox sender loop publishes it to the RabbitMQ `callbacks` exchange and marks it sent.
  - A `callback-worker` consumer retries with backoff. After 5 failures the job goes to the dead-letter queue `callbacks.dlq`.
  - A `callbacks` table with a unique `call_id` makes it idempotent.
- **Also:** try the next human in a list before giving up.
- Why RabbitMQ only here: slow work that can wait goes to a queue. Live-call routing stays in memory (the hot-path lesson from the abuse masker).

## 4. Two-room comparison

- Run the same chaos suite against LiveKit's `WarmTransferTask` (two rooms plus `MoveParticipant`), where possible without SIP.
- Find out first whether `MoveParticipant` works on self-hosted LiveKit (a forum claim says Cloud-only). That result is a finding either way.
- Report where each design passes, fails, or is uncertain.

## 5. Handback and extras from Synthio's "future" list

- Handback with context: after the human drops, Aria returns, knowing what happened.
- Supervised join: a supervisor listens in silently. This means a new routing row per participant, so routing moves from a pure function to a table.

## 6. Multiple workers and scale

- Many workers, each call owned by one (via leases), plus a load test of N concurrent calls with reconcile latency under load.
