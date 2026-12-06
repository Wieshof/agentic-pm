# Records in your tracker

🇬🇧 English · 🇩🇪 [Deutsch](de/records.md)

From Phase 4 on, the agent keeps a project's records: risks, decisions, change requests, plan drafts and milestones. It keeps them **in your tracker**, as ordinary items your team can read and edit without the agent ([ADR-0003](adr/0003-pm-records-without-a-database.md)). There is no agent database.

> **Status:** the foundation (step 4.0) is built. GitHub can create items, links and milestones. The features that use it come next: plan drafts from a goal, the RAID register and change control ([Phase 4 plan](plan-phase-4.md)).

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

## Which trackers can create

The **PM records** column in [supported trackers](trackers.md) shows how each tracker keeps records, and ✍️ marks the trackers where agent-pm can already create items. Today that's GitHub. Every other adapter says "not yet" clearly instead of failing halfway.

On GitHub:
- An issue gets its labels, assignees, milestone, and `Due:` / `Estimate:` lines in one request.
- Dependencies use GitHub's blocked-by links. Where those aren't available (older GitHub Enterprise), the agent writes a `Blocked by #N` line into the description, which it reads the same way.
- A parent becomes a sub-issue.
- A milestone is created once. If one with the same name exists, it is reused.
