# Input wrapper — the user message

<!--
This is the message the pipeline sends to the summarizer for each meeting.
Fill what you have; delete blocks you do not have (do not leave them empty).
-->

Summarize the meeting below following your instructions.

<meeting_metadata>
id: {{MEETING_ID}}
title: {{MEETING_TITLE}}
date: {{YYYY-MM-DD}}            # required: relative dates are resolved from it
timezone: {{TIMEZONE}}
type: {{planning | sync | standup | incident review | client call | 1:1 | brainstorm | other}}
duration_min: {{N}}
scheduled_participants: {{Name (role), Name (role), ...}}
series: {{e.g. "Backend weekly"; empty if one-off}}
privacy: {{team | participants-only}}
</meeting_metadata>

<team_roster>
{{paste context/team_roster.md, or the part relevant to this meeting}}
</team_roster>

<glossary>
{{paste context/glossary.md}}
</glossary>

<previous_summary>
{{the full record of the previous meeting of the same series, if any}}
</previous_summary>

<transcript>
{{the transcript, as exported by the transcriber, unedited}}
</transcript>
