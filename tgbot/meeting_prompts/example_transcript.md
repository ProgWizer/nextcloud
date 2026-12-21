# Example input

<!-- A short invented meeting. It contains the traps the core prompt is written for: a suggestion that is not a
decision, a task nobody took, a relative date, a misheard term, a reversal, an unclear number, a personal remark. -->

<meeting_metadata>
id: backend-weekly-2026-12-16
title: Backend weekly
date: 2026-12-16   # Wednesday
timezone: UTC+3
type: sync
duration_min: 5
scheduled_participants: Anna (backend lead), Ivan (backend), Maria (SRE), Oleg (product)
series: Backend weekly
privacy: team
</meeting_metadata>

<team_roster>
- Anna Petrova — backend lead. Runs the meeting.
- Ivan Sokolov — backend engineer. Owns the payments service.
- Maria Lebedeva — SRE. Owns monitoring and on-call.
- Oleg Kim — product manager.
</team_roster>

<glossary>
- PayGate — external payment provider.
- Kafka — message broker.
- orders-api — the orders service.
- p95 — 95th percentile latency.
</glossary>

<transcript>
[00:05] Speaker 1: Okay, let's start. Oleg can't join today, he's out sick. First thing, the pay gate timeouts.
[00:21] Speaker 2: Yeah, so we had about four hundred, or maybe forty, failed payments yesterday, I need to recheck the dashboard. All timeouts on the PayGate side.
[00:38] Speaker 3: On our side the alert fired after twelve minutes, that's way too late.
[00:45] Speaker 1: Maria, can you lower the alert threshold?
[00:49] Speaker 3: Sure, I'll do it today.
[00:53] Speaker 1: And Ivan, the retry logic — should we add retries on our side?
[01:02] Speaker 2: I think three retries with backoff. I can have it by Friday.
[01:10] Speaker 1: Good, let's do that, three retries.
[01:15] Speaker 3: Just be careful about double charges. We need an idempotency key, otherwise a retry can charge twice.
[01:24] Speaker 2: Right, PayGate supports it. I'll add it to the same change.
[02:40] Speaker 1: Next, the Kafta migration for orders-api. Last time we said we'd move in January.
[02:52] Speaker 2: Honestly with the payments work I don't see it happening in January.
[03:05] Speaker 1: Then let's say February. Actually — no, let's keep January but only the read path. Write path in February.
[03:20] Speaker 3: Works for me.
[03:24] Speaker 2: Fine.
[04:10] Speaker 3: Someone should also write a runbook for PayGate outages. We don't have one.
[04:16] Speaker 1: Yeah, that would be good.
[04:20] Speaker 1: Last thing, p95 on orders-api is up to 340 milliseconds. Do we know why?
[04:31] Speaker 2: No idea yet. Could be the new indexes.
[04:36] Speaker 1: Let's get to the bottom of that next week. Okay, that's it, thanks.
</transcript>
