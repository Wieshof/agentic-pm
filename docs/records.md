# Records in your tracker

🇬🇧 English · 🇩🇪 [Deutsch](de/records.md)

From Phase 4 on, the agent keeps a project's records: risks, decisions, change requests, plan drafts, milestones and lessons learned. It keeps them **in your tracker**, as ordinary items your team can read and edit without the agent ([ADR-0003](adr/0003-pm-records-without-a-database.md)). There is no agent database.

> **Status:** the foundation (step 4.0) is built, with plan drafts approved by one link, and so are the first features on top of it: a [plan drafted from a goal](#a-plan-from-a-goal) (4.1), the [RAID register](#the-raid-register) (4.2), [change requests](#change-requests) (4.3), [baselines](#baselines) (4.4), the [monthly health check](#the-monthly-health-check) (4.5), [decisions and meetings](#decisions-and-meetings) (4.6) and [quality and closure](#quality) (4.7). GitHub and spreadsheets (`.xlsx` / `.csv`) can create items, links and milestones. Order and decisions: [Phase 4 plan](plan-phase-4.md).

## How a record looks

A record is an item with a type. Trackers with their own item types (Jira, Azure DevOps, OpenProject) will use them. The others get a label:

| Record | Label |
|--------|-------|
| Risk, assumption, issue, dependency | `type:risk`, `type:assumption`, `type:issue`, `type:dependency` |
| Change request | `type:change-request` |
| Decision | `type:decision` |
| Plan draft | `type:plan-draft` |
| Lessons learned | `type:lessons` |
| Milestone | the tracker's own milestone (GitHub), else `type:milestone` |

Details the tracker has no field for go into a small block at the end of the description. You can edit it too:

````markdown
```agent-pm
probability: 3
impact: 4
review: 2026-12-01
```
````

The agent only changes this block and never touches the text around it.

### Your team already uses other labels?

Tell the agent once in `team.yaml`. Types you leave out keep the default:

```yaml
project:
  record_labels:
    risk: kind/risk
    decision: adr
```

`agent-pm validate` refuses unknown types and two types that share a label.

## What it may create

Creating follows the same tiers as every other change ([what it may change](guardrails.md)):

| What | Who says yes |
|------|--------------|
| Proposing a risk, assumption, issue, dependency, decision, change request or lessons-learned item | Nobody: it's low-risk and audited, and you can close it if you disagree |
| A dependency link between two items | Nobody: low-risk and audited |
| An action item from meeting notes | The person who would own it. It can only become *their* task |
| Other new work items and milestones | A lead, always. They come from an approved plan draft or change request, never on their own |

Every created item carries the signed audit footer in its description: who caused it, through which channel and why. The webhook for an item the agent created itself is ignored, so it never reacts to its own writes.

With several trackers ([sources](sources.md)), an item is created in exactly one source. Its title and text are checked like every other write: nothing about a `strict` source ends up anywhere else, and links between sources stay seams, never tracker links.

## Plan drafts

A plan can have dozens of items, too many for one approval link each. So the agent writes the whole plan as **one** `type:plan-draft` item:

- At the top, the plan for people to read: goal, milestones, work items with owner, estimate and date, and open questions.
- Below it, an `agent-pm-plan` block with the same plan as YAML. This block is what gets created.

The leads get one link. The approval page shows the plan as it is in the YAML block right now, so you always see exactly what would be created. Looking at the page never changes anything.

| What happens | Result |
|--------------|--------|
| A lead approves | Milestones first, then the work items in dependency order, with owners, estimates, dates and links. The draft gets a list of everything created and is closed. |
| A lead declines | Nothing is created, and the link is used up for everyone. |
| Someone edited the YAML after the link was sent | Nothing is created. The leads get a fresh link for the current version. |
| The YAML can't be read anymore | Nothing is created. A note on the draft says what's wrong. |
| The tracker failed halfway | Approve again: what already exists is reused, the rest is created. Nothing is created twice. |
| The approver is no longer a lead | Nothing is created. |

The link only carries the draft and a hash of its plan, so it stays short however big the plan is. Owners are matched by their `team.yaml` handle; someone who doesn't belong to the source stays unassigned.

## A plan from a goal

Describe a goal, and the agent drafts the plan for you. Anyone in the team can ask:

- **Email or chat:** start the message with `/plan` (or `plan:`), then the goal. In email, a subject like `Plan: Open day flyer` works too, with the details in the body. In a [voice note](chat.md#voice-notes), say "Make a plan for …".
- **Command line:** `agent-pm plan --from goal.md` shows the draft without writing anything. Add `--propose --as <handle>` to write it and ask the leads.

Here's what happens:

1. The local model drafts milestones, work items with acceptance criteria, rough estimates, dependencies, and the **open questions** it would need answered. It writes them in the ticket language, even if the goal is in another language.
2. A check looks at the draft before anyone sees it: every item belongs to a milestone, estimates are between half an hour and four weeks, owners are real people from `team.yaml`, no ticket numbers are made up, there are no circular dependencies, and the text is in the ticket language. If the model gets something wrong, it gets one more try with the list of problems.
3. Dates are worked out from the dependencies and estimates, Monday to Friday, starting today. Where someone would have more due than fits next to their existing work, that becomes an open question on the draft.
4. The draft is written as one `type:plan-draft` item (see [plan drafts](#plan-drafts)), and the leads get their approval link. You get a reply with the open questions; answer them or edit the draft directly.

If the model can't produce a plan that passes the check, or there is no model, you get a small starter plan instead: one milestone, one "clarify the goal" item, and questions about scope, the target date and what success looks like. A weak plan is never proposed.

With several trackers, the plan goes into the source of the message you replied to, or into your only source. If that's unclear, the agent asks.

To compare local models on this, run `agent-pm eval --suite wbs --model <model>`.

## The RAID register

Risks, assumptions, issues and dependencies are ordinary items with a `type:risk`, `type:assumption`, `type:issue` or `type:dependency` label. Add one yourself whenever you like. The details go into the item's `agent-pm` block:

````markdown
```agent-pm
probability: 3        # 1 (unlikely) to 5 (almost certain)
impact: 4             # 1 (minor) to 5 (severe)
mitigation: Ask a second supplier for a quote
review: 2026-12-14    # when someone should look at it again
```
````

- **Owner:** whoever the item is assigned to.
- **Score:** probability times impact, so 1 to 25. An issue is already happening, so its probability counts as 5.

### What the agent adds on its own

The agent proposes risks from what it already sees in the tracker:

- **Slips:** a task that will miss its date because something it waits for won't be done in time.
- **Dates on the other side:** a task that waits for another source (a vendor, another team, see [seams](sources.md)) whose forecast is later than the task's date.

Each proposal is a `type:risk` item with a first guess at probability and impact, a review date a week out and a question to get the mitigation started. Nobody has to approve it: it's low-risk and audited, and if you disagree, close it. A closed proposal is never raised again. At most five come in one day.

It doesn't propose risks from contradictions between a message and the tracker: those are already settled by [asking the person who knows](guardrails.md).

### Where you see it

- **End-of-day note (leads):** what's new in the register today, risks whose score went up, items nobody owns, and items overdue for review.
- **Morning brief (owners):** your items that are due for a look today.
- **Weekly digest (leads):** the score of each open item over the past weeks, like `4 → 8 → 12 ↑`.

There's no agent database for this. "New" and "went up" come from two lines the agent keeps in the same block: `raised` (the day it first saw the item) and `trend` (one score per week, written by the weekly digest). This needs a tracker where the agent can update the item text, which today means GitHub. On other trackers you still see the register, unowned items and reviews, without "new" and trends.

Risks, plan drafts and other records are never counted as work: they don't show up as overdue tasks or in anyone's capacity.

## Change requests

When someone asks for more on a task, in any channel ("could you also add a CSV export?"), the agent doesn't just pass it on. It writes a `type:change-request` item with:

- **the request in the person's own words**, quoted, plus who asked, how, and about which task
- **the timeline impact**: the new work is drafted like a [plan from a goal](#a-plan-from-a-goal) and scheduled from today, and the task it was asked for waits for it. The change request says how much effort that is, when the new work could be done, whether the task's due date would move and by how many working days, which tasks waiting for it would be overtaken, and who would have more due than fits.
- **the open risks** from the [RAID register](#the-raid-register) on that task and on the tasks waiting for it, highest score first. A risk counts if it names the task (like "#12") or is linked to it.
- **the new work items**, in the same `agent-pm-plan` block as a plan draft, so you can edit them before deciding

The leads get one approval link, with the impact in the message. **No work item exists before a lead approves.** Then:

| What happens | Result |
|--------------|--------|
| A lead approves | The work items are created like a plan draft's. The task the request was about is linked to wait for the last of them. The change request is closed with a list of what was created. |
| A lead declines | Nothing is created. |
| Someone edited the request after the link was sent | Nothing is created, and the leads get a fresh link. |

The person who asked gets a short reply with the change request's number and the impact in one line. The message is also kept on the task as a note, as before.

This needs approvals (`AGENT_PM_SIGNING_KEY`) and a tracker that can create items. Without them, the leads are simply told about the request, as before.

## Baselines

A baseline is what was agreed: every open work item with its date and milestone, and each milestone's date (the latest date of its items). It's a JSON file in your repository, `.agent-pm/baselines/YYYY-MM-DD.json`.

The agent never writes it straight into your main branch. It opens a **pull request**, and the baseline counts once a lead merges it. So moving the baseline always needs a lead, and the history of baselines is simply your repository's history.

The agent proposes a new baseline:

- when a lead approves a [plan draft](#plan-drafts) or a [change request](#change-requests). The approval note on the draft links to the pull request.
- when you ask for one: `agent-pm baseline --propose --reason "New launch date agreed"`. Without `--propose`, `agent-pm baseline` just shows the slippage and the critical path.

In the **weekly digest**, leads then see:

- **slippage per milestone:** the agreed date next to today's forecast, like `Beta: planned 2027-01-15, now 2027-01-20 (5 days later)`, plus how many milestones are on track
- **the critical path:** the chain of tasks with the least room, and how much buffer is left (or how late it is)

Float is worked out from the dependencies and estimates: how many days a task can slip before its own date, or a date of something waiting for it, is missed.

This needs a tracker with a repository the agent can open pull requests in, which today means GitHub. On other trackers you still get the critical path in the digest.

## The monthly health check

Once a month (`monthly_health_check` in [your cadence](running.md), by default the last Friday), each lead gets a short report on the last 30 days of their part of the project. It's computed live from the tracker and the repository, with fixed rules and no model guesswork:

| Area | What it counts | 🟠 amber when | 🔴 red when |
|---|---|---|---|
| **Schedule** | share of finished work done by its due date, and each milestone against the latest [baseline](#baselines) | any milestone is behind, or under 85% on time | a milestone is more than 7 days behind, or under 60% on time |
| **Scope** | [change requests](#change-requests) raised: approved, declined, waiting, and how many days the approved ones moved dates | dates moved at all, or 3 or more requests | dates moved more than 10 days, or more than 5 requests |
| **Risks** | open [RAID items](#the-raid-register), the high ones (score 12 or more), their age, overdue reviews, unowned ones, and how many were resolved and how fast | a high item, an overdue review or an unowned item | a score of 20 or more, or 3 or more high items |
| **Quality** | [acceptance criteria, tests and UAT](#quality) per milestone, and open defects over four weeks | defects went up, an urgent one is open, finished work has unticked criteria, or tests are open for a milestone due within 14 days | 5 or more open defects than four weeks ago, or tests are open for a milestone whose date has passed |
| **Knowledge** | how many finished tasks got a how-to | under 30% | – |

An area without data yet (no due dates, no baseline, nothing finished) is ⚪ grey, not green. Each area lists its numbers and the reasons it isn't green. The report ends with the **decisions needed**: change requests and plan drafts waiting for approval, milestones that slipped, high risks nobody owns.

Like everything else, it's about the work, never about people: no names, no counts per person ([ADR-0004](adr/0004-people-data-boundaries.md)).

To see it any time: `agent-pm health` (or `agent-pm health --demo`).

## Decisions and meetings

"Why did we do it like this again?" The agent keeps decisions where the work is, drafts your next agenda, and turns meeting notes into decisions and tasks. You write to it by email or chat:

| You send | What happens |
|----------|--------------|
| `/decision We ship without the export, finance needs it in March` | Becomes a `type:decision` item with the date and who sent it. Name a task ("#12") and that task gets a link to it |
| `/agenda` | An agenda draft: what waits for a decision, which risks need a look, what was decided in the last two weeks |
| `/notes` and your meeting notes | Decisions are written down, and everyone with an action item is asked to confirm it |
| `/why did we drop the export` | The recorded decision in its original words, with date and link. "Why did we …?" works too |

By email, the subject works as well: `Decision: …` or `Meeting notes: …`. The German words (`/entscheidung`, `/notizen`, `/tagesordnung`, `/warum`) work in every project.

**Decisions in a thread.** If someone replies "we agreed to go with provider B" on a task, the local model recognises it. The reply stays on the task, and the decision is recorded too. An open decision stands; close it when it no longer applies.

**Action items need a yes from their owner.** The owner gets a link with the title and due date. Only when they confirm does the task exist, assigned to them. If they decline, whoever sent the notes hears about it. Items without a clear owner come back to the sender, and nobody is guessed.

**Nothing is invented.** Numbers, ticket ids and people that aren't in the notes are rejected, and a due date only counts if its words are in the notes. Without a model, lines like these always work:

```text
Decision: We ship without the export.
Action: Sam: send the offer by Friday
```

**The notes themselves aren't kept.** Only the decisions and action items are, so a side remark in a meeting doesn't end up in the tracker.

**Prefer files?** With `decision_log: repo` under `project:`, decisions become Markdown files in `.agent-pm/decisions/`, proposed as a pull request. They count once merged.

In the terminal: `agent-pm agenda` and `agent-pm why "drop the export"`.

## Quality

The agent reads quality from ordinary items, so there's nothing extra to fill in:

| What | How your team records it |
|---|---|
| **Acceptance criteria** | Checkboxes under a heading "Acceptance criteria" (or "Definition of done") in the task. Ticked means met. Plans the agent drafts already have them |
| **Tests** | Tasks labelled `test` or `qa`. Done means passed |
| **User acceptance (UAT)** | Tasks labelled `uat` or `acceptance-test`. Done means accepted |
| **Defects** | Tasks labelled `bug` or `defect` |

The weekly digest for leads gets a short section, but only while something is left to check:

```text
🧪 Quality
  • Beta: 5 of 8 acceptance criteria met · tests 3 of 4 · UAT 0 of 2 · 1 open defect
  • finished, but not every criterion is ticked: #12
  • Defects: 4 → 4 → 6 → 5 → 3 ↓ open over four weeks (2 new, 3 fixed)
```

The monthly health check has a quality area with the same numbers. Nothing is ever blocked or reopened: the agent shows what's unticked, and you decide.

The trend needs the date each defect was opened. GitHub, Gitea and OpenProject have it; spreadsheets don't, so there you see only how many are open.

## Closing a project

Two commands for leads, in any chat or by email:

**`/lessons`** creates one `type:lessons` item and asks everyone in the project a single question in their own channel: what should we do the same way next time, and what differently? A plain reply is enough. It's kept word for word as a comment on that item, where the team can read it, and the question says so. Nobody is reminded, and nobody is listed for not answering. Comments written straight into the tracker aren't picked up, only replies to the agent.

**`/closure`** works out the closure report:

- delivered against planned, from the first [baseline](#baselines), with each milestone's planned, agreed and actual date
- change requests: approved, declined, still waiting
- acceptance, tests and defects
- what is handed over: open work, open risks, undecided change requests, and which of the work nobody owns yet
- decisions that still stand, and the lessons learned, without names

You get a short summary and a pull request with two files for the next project to read: `.agent-pm/closure/<date>.md` and `.agent-pm/lessons/<date>.md`. It counts once a lead merges it. Trackers without a repository send you the full report as a message instead.

Without a baseline the report still works, but can only say what was delivered, not how that compares to the plan.

To look at it first: `agent-pm closure` prints the report and changes nothing (`--propose --as <lead>` opens the pull request). With several trackers, every source closes on its own (`--source`).

## Which trackers can create

The **PM records** column in [supported trackers](trackers.md) shows how each tracker keeps records, and ✍️ marks the trackers where agent-pm can already create items. Today that's GitHub and local spreadsheets. Every other adapter says "not yet" clearly instead of failing halfway.

On GitHub:
- An issue gets its labels, assignees, milestone, and `Due:` / `Estimate:` lines in one request.
- Dependencies use GitHub's blocked-by links. Where those aren't available (older GitHub Enterprise), the agent writes a `Blocked by #N` line into the description, which it reads the same way.
- A parent becomes a sub-issue.
- A milestone is created once. If one with the same name exists, it is reused.

On spreadsheets (`.xlsx` / `.csv`, with `allow_writes: true`):
- Records live in agent-owned sheets (`Plan draft`, `RAID`, `Changes`, `Decisions`, `Milestones`, `Notes`, `Dependencies`) or sibling CSV files (`plan-draft.csv`, `raid.csv`, …).
- Before the first write the agent keeps a `.backup` copy. Workbooks with charts, pivot tables, images, macros or formulas are left untouched and written to `<name>.agent-pm.xlsx` instead.
- Approved work items are only ever appended as new rows to the task sheet; existing rows stay read-only.
