CREATE TABLE IF NOT EXISTS calls (
  call_id      text PRIMARY KEY,
  room         text NOT NULL,
  phase        text NOT NULL,          -- TALKING|HOLD|DIALING|BRIEFING|CONNECTED|DONE
  version      int  NOT NULL DEFAULT 1,
  human_id     text,                   -- identity of the human being transferred to
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS transitions (   -- audit log: who/when/why
  id           bigserial PRIMARY KEY,
  call_id      text NOT NULL REFERENCES calls(call_id),
  from_phase   text NOT NULL,
  to_phase     text NOT NULL,
  version      int  NOT NULL,          -- version AFTER the change
  event        text NOT NULL,          -- what caused it
  at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS transitions_call_id ON transitions(call_id);
