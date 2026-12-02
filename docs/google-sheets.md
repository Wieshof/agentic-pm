# Google Sheets as your tracker

🇬🇧 English · 🇩🇪 [Deutsch](de/google-sheets.md)

A shared Google Sheet is the simplest open task list there is: everyone can see it, anyone can fix a row, and nobody needs a tracker account. agentic-pm reads it live and, if you allow it, **writes the answers back**:

- "Friday", then "yes" in Signal → the **Due** cell of that row changes.
- "#T-12 is done", then "yes" → the **Status** cell says done.
- A how-to, a status note, or "I asked Sam about the missing date" → a new row in a tab the agent owns, **`agent-pm notes`**.

It reads the sheet the same way as an [Excel or CSV file](spreadsheets.md): same columns, same status words, same report of every row it can't use.

> **Status:** built and tested against a simulated Sheets API, but not yet tried live with Google. If you run it, please tell us how it went ([open an issue](https://github.com/Wieshof/agentic-pm/issues)).

## What gets written where

| What | Where | When |
|------|-------|------|
| Status, due date, owner, estimate | The task's own row, only in the mapped column | After the owner's "yes" or a lead's approval ([guardrails](guardrails.md)) |
| Notes, how-tos, "I asked …" markers | One new row in the `agent-pm notes` tab: Task · When (UTC) · Who · Note · Audit | Automatically (low risk) |
| Anything else | Nowhere | Never. Other columns, formatting and other tabs stay untouched |

- **Sorting is safe.** The agent finds the row again by its ID right before it writes, so you can sort, filter or insert rows at any time.
- **Your words stay yours.** For a status change it uses the spelling your sheet already uses ("erledigt", "Done ✅"), so dropdowns keep working.
- **No formulas from chat.** Notes are stored as plain text. Something like `=IMPORTXML(…)` written in a chat never becomes a formula.
- **The notes tab is the history.** You can add your own rows there too (Task, When, Who, Note). The agent reads them along with its own. It only trusts its own rows, recognisable by the signed text in the Audit column.
- Labels don't exist in a sheet, so label changes are skipped.

## Set it up (about 15 minutes, once)

You need a Google account that can create a Google Cloud project. It's free for this use.

1. **Create a project.** Open [console.cloud.google.com](https://console.cloud.google.com), create a project, e.g. "agent-pm".
2. **Turn on the Sheets API.** *APIs & Services → Library → Google Sheets API → Enable.*
3. **Create a service account.** *IAM & Admin → Service accounts → Create.* It needs no roles. Note its e-mail address, e.g. `agent-pm@your-project.iam.gserviceaccount.com`.
4. **Create a key.** Open the service account → *Keys → Add key → JSON.* A file downloads. Put it on the agent's machine, readable only by the agent (`chmod 600`), and **never** in the repository.
5. **Share the sheet** with the service account's e-mail address, like you would with a colleague: **Editor** if the agent should write, **Viewer** if it should only read. It can see nothing else in your Drive.

Then point the agent at the key:

```bash
export AGENT_PM_GOOGLE_SERVICE_ACCOUNT=/etc/agent-pm/google-key.json
# or the JSON itself, e.g. from a secret manager:
# export AGENT_PM_GOOGLE_SERVICE_ACCOUNT='{"type": "service_account", ...}'
```

With [several sources](sources.md), each one can have its own key: `AGENT_PM_<SOURCE>_GOOGLE_SERVICE_ACCOUNT`, e.g. `AGENT_PM_CLIENT_GOOGLE_SERVICE_ACCOUNT`.

## team.yaml

```yaml
project:
  tracker: google-sheets
  repo: team                         # a short name for this sheet
  leads: [alex]
  allow_writes: true                 # without it the agent only reads
  ticket_language: de                # language of the notes it writes
  tracker_options:
    spreadsheet_id: https://docs.google.com/spreadsheets/d/1AbC…/edit   # the URL or just the id
    sheet: Aufgaben                  # the tab with the tasks (default: the first tab)
    columns:                         # your column names, as in spreadsheet mode
      id: ID
      title: Aufgabe
      status: Status
      due: Fällig
      owner: Wer
      depends_on: Hängt ab von
      estimate: Schätzung
    status_map:
      blocked: ["wartet auf Kunde"]
    notes_sheet: agent-pm notes      # default; created on the first note
    cache_seconds: 30                # one read is reused this long (Google allows ~60 reads/minute)

people:
  alex:
    tracker_login: Alex              # what the Owner column says
    channels: {signal: "+43 660 1234567"}
    brief: {when: "08:00", format: chat}
```

All column options (`header_row`, `estimate_unit`, owners like "Sam, Kim", `Depends On` like "T-12, T-15") work exactly as in [spreadsheet mode](spreadsheets.md#use-your-own-sheet). Date cells and typed dates (`2026-11-20`, `20.11.2026`) are both understood.

Check it:

```bash
uv run agent-pm validate
uv run agent-pm deps                 # reads the sheet and lists risks and unreadable rows
uv run agent-pm brief --person alex
```

## When something is wrong

Problems show up in the brief and in `agent-pm deps`, never silently:

| You see | Do this |
|---------|---------|
| "no access to the sheet; share it with agent-pm@…" | Share the sheet with that address (Editor for writing) |
| "the file wasn't found (1AbC…)" | Check `spreadsheet_id`; copy the URL from the browser |
| "sheet 'Aufgaben' not found (sheets: …)" | Fix `sheet:` to one of the listed tab names |
| "Google sign-in … was refused" | The key was deleted or the Sheets API isn't enabled in that project |
| In the agent's log: "can't write due: the sheet has no 'Due' column" | Map the column under `columns:`; nothing was changed |

## Privacy

The sheet lives at Google, so its contents are as private as your sharing settings. The language model still runs on your own machine: what people tell the agent in chat goes to the sheet only as the notes and field changes listed above. Keep the sheet shared with the people who should see it, not "anyone with the link".

## Limits

- **No instant updates.** Google Sheets has no webhooks for this, so the sheet is read when the agent needs it (briefs, chat replies), at most once per `cache_seconds`.
- **A tiny write race.** Between reading the row and writing the cell there are milliseconds. If someone moves exactly that row at exactly that moment, the write can land in the wrong row; the note in `agent-pm notes` still shows what was meant.
- **One task tab per source.** Use [several sources](sources.md) for several sheets.
