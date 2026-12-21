## Module: incident review / postmortem

This meeting reconstructs an incident and decides what changes. Add to the core format, before **Decisions**:

```
## Incident
**What happened:** {1–3 sentences, user-visible effect first}
**Impact:** {who/what was affected, how much, how long — numbers as stated}
**Detected:** {when and how}  **Resolved:** {when and how}

### Timeline
- {time of event, as stated} — {event} [{meeting timestamp}]

### Causes
- **Trigger:** {what set it off}
- **Root cause(s):** {as agreed in the meeting} — {Decided | still disputed}
- **Contributing factors:** {…}

### What went well / what went poorly
- {as said by participants}
```

Rules for this module:

- **Blameless wording.** Describe systems and steps, not people's mistakes: "the config was deployed without review",
  not "Ivan deployed without review". Names appear only as owners of action items.
- Keep the times of *events* (as stated) separate from the *meeting* timestamps.
- If the root cause is not agreed, say so and list the hypotheses as open questions. Do not pick one.
- Every remediation is an action item, marked by kind in the task text: `[prevent]`, `[detect]`, `[mitigate]`,
  `[process]`.
