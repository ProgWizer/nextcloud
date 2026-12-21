# Example output

<!--
The record the core prompt should produce from example_transcript.md (no modules). Things to notice:
- "Speaker N → name" is inferred from how people are addressed, and said so.
- "out sick" is a personal matter: omitted, the gap marked.
- "four hundred, or maybe forty" is copied with [?], not chosen.
- "by Friday" said on Wednesday 2026-12-16 → 2026-12-18.
- The Kafka date changed during the meeting: the final position is recorded with the change.
- The runbook got "that would be good", but nobody took it: Unowned.
- "Let's get to the bottom of that next week" has no owner and no clear output: an open question, not a task.
-->

# Backend weekly — 2026-12-16

**Type:** sync
**Duration:** 5 min  **Participants:** Anna, Ivan, Maria  **Absent / mentioned:** Oleg [personal matter omitted]
**Speakers:** Speaker 1 → Anna [inferred: runs the meeting], Speaker 2 → Ivan [inferred: addressed by name at 00:53],
Speaker 3 → Maria [inferred: addressed by name at 00:45]
**Tags:** #system/paygate #system/orders-api #system/kafka #topic/payments #topic/migration

## TL;DR
Payment failures yesterday were caused by PayGate timeouts, and our alert fired 12 minutes late. Decided to add
retries (3, with backoff, with an idempotency key) by 2026-12-18 and to lower the alert threshold today. The Kafka
migration of orders-api is split: read path in January, write path in February. The orders-api p95 increase (340 ms)
has no explanation and no owner yet.

## Decisions
- **D1 · Add 3 retries with backoff on PayGate calls, with an idempotency key.** Decided.
  Why: PayGate timeouts caused failed payments; the key prevents double charges on retry. By: Anna, Ivan. [01:10]
- **D2 · Migrate orders-api to Kafka in two steps: read path in January, write path in February.** Decided.
  Why: payments work leaves no capacity for the full migration in January. By: Anna; Ivan and Maria agreed.
  [03:05] (Initially "move to February"; changed within the same turn.)

## Action items
- [ ] **A1 · Maria** — Lower the alert threshold for PayGate timeouts. Due: 2026-12-16 (said: "today"). committed.
  [00:49]
- [ ] **A2 · Ivan** — Implement 3 retries with backoff for PayGate calls. Due: 2026-12-18 (said: "by Friday").
  committed. [01:02] Related: D1
- [ ] **A3 · Ivan** — Add an idempotency key to PayGate calls, in the same change as A2. Due: 2026-12-18 (with A2).
  committed. [01:24] Related: D1
- [ ] **A4 · Ivan** — Recheck the number of failed payments on 2026-12-15 on the dashboard. no deadline. committed.
  [00:21]
- [ ] **A5 · Unowned** — Write a runbook for PayGate outages. no deadline. unowned. [04:10]

## By person
### Maria
- A1 — Lower PayGate timeout alert threshold. Due: 2026-12-16
### Ivan
- A2 — Retries for PayGate calls. Due: 2026-12-18
- A3 — Idempotency key for PayGate calls. Due: 2026-12-18
- A4 — Recheck failed-payment count. no deadline
### Unowned
- A5 — PayGate outage runbook

## Open questions and blockers
- **Q1 · Why did orders-api p95 rise to 340 ms?** Expected from: not stated ("next week"). Blocks: nothing stated.
  Hypothesis raised: the new indexes (Ivan). [04:20]

## Risks
- A retry without an idempotency key can charge a customer twice — raised by Maria; addressed by D1. [01:15]
- Payments work competes with the Kafka migration for Ivan's time — raised by Ivan; addressed by D2. [02:52]

## Topics
### T1 · PayGate timeouts
Payments failed on 2026-12-15 because of timeouts on PayGate's side; the count is unclear. Our alert fired after 12
minutes, which Maria called too late. Anna proposed retries on our side; Ivan suggested 3 with backoff; Maria raised the
double-charge risk and Ivan will add an idempotency key, which PayGate supports. Maria suggested an outage runbook;
nobody took it.
Outcome: Decided → D1

### T2 · Kafka migration of orders-api
The previous plan was to migrate in January. Ivan said it would not fit alongside the payments work. Anna first moved it
to February, then split it: read path stays in January, write path moves to February.
Outcome: Decided → D2

### T3 · orders-api latency
p95 rose to 340 ms. Cause unknown; Ivan suggested the new indexes as a possibility. To be looked at next week.
Outcome: Discussed, no outcome → Q1

## Facts and references
- Failed payments on 2026-12-15: "about four hundred, or maybe forty" [?] — to be rechecked (A4). [00:21]
- Alert delay on the PayGate incident: 12 minutes. [00:38]
- PayGate supports idempotency keys (per Ivan). [01:24]
- orders-api p95: 340 ms. [04:20]

## Check against the recording
- [00:21] Number of failed payments: 400 or 40 [?].
- [00:05–04:36] Speaker mapping is inferred (see header); it affects owners of A1–A4.
- [04:36] "next week" for Q1: no owner, no date.
