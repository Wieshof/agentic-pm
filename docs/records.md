# Records in your tracker

🇬🇧 English · 🇩🇪 [Deutsch](de/records.md)

From Phase 4 on, the agent keeps a project's records: risks, decisions, change requests, plan drafts and milestones. It keeps them **in your tracker**, as ordinary items your team can read and edit without the agent ([ADR-0003](adr/0003-pm-records-without-a-database.md)). There is no agent database.

> **Status:** the foundation (step 4.0) is built, with plan drafts approved by one link. GitHub and spreadsheets (`.xlsx` / `.csv`) can create items, links and milestones. The features that use it come next: a plan drafted from a goal, the RAID register and change control ([Phase 4 plan](plan-phase-4.md)).

## How a record looks

A record is an item with a type. Trackers with their own item types (Jira, Azure DevOps, OpenProject) will use them. The others get a label:

| Record | Label |
|--------|-------|
| Risk, assumption, issue, dependency | `type:risk`, `type:assumption`, `type:issue`, `type:dependency` |
| Change request | `type:change-request` |
| Decision | `type:decision` |
| Plan draft | `type:plan-draft` |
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
| Proposing a risk, assumption, issue, dependency, decision or change request | Nobody: it's low-risk and audited, and you can close it if you disagree |
| A dependency link between two items | Nobody: low-risk and audited |
| New work items and milestones | A lead, always. They come from an approved plan draft or change request, never on their own |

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
