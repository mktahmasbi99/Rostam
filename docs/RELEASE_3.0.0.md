# Rostam 3.0.0

## Compatibility

Ledger access and new saves now require a server connection. The installed app
shell can still open offline and offer a retry. Previously queued workout sets
are replayed with their original operation IDs after reconnection. Rejected
sets remain available for review. Keep browser storage until pending sets are
resolved.

The old offline snapshot endpoint and rotation-wide skip endpoints have been
removed. API clients must use the connected ledger endpoints and the
per-exercise rotation skip endpoint. Refresh installed clients after upgrading.

## Changes

- Rank rotation members by last completed date and support skipping individual
  suggestions for a chosen number of days.
- Move completed activity sessions and workouts between dates.
- Improve time wheels, activity reminders, and automatic reconnection.
- Add supplement bottle photos and preserve schedule history across stops,
  resumes, and schedule edits.
- Open set editors only when requested. Preserve drafts when navigating or
  switching sets.
- Strengthen backup access, restore validation, migrations, upload limits,
  browser write protection, and handling of uncertain saves.
