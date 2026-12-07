# Phase 5 plan: Scrum Artefacts & Spoken Briefings

🇬🇧 English · 🇩🇪 [Deutsch](de/plan-phase-5.md)

- **Status:** planned (after Phase 4 and Phase 3 #13)
- **Date:** 2026-12-07
- **Issues:** #17 (Scrum artefacts & methodology support), #56 (self-improving cadence), #13 (voice agent, shared with Phase 3)

Phases 1–4 let the agent read, follow up across email and chat, and keep project records. Phase 5 adds **Scrum workflows, interactive spoken briefings, and a cadence that improves itself** — without adding a database ([ADR-0003](adr/0003-pm-records-without-a-database.md)), without scoring people ([ADR-0004](adr/0004-people-data-boundaries.md)), and without replacing the tracker with a dashboard.

## Decisions

| Question | Decision |
|----------|----------|
| Remodel artefacts or only report on them? | **Report deterministically; propose remodeling as drafts only.** The agent never splits stories, changes story points, or moves sprint scope on its own. Any re-slicing or carry-over split becomes a `type:plan-draft` proposal approved with one lead link (Phase 4.0/4.1 machinery). |
| Where do sprint boundaries and goals live? | **In the tracker**, never in an agent database. Native sprints/iterations where the adapter supports them; on GitHub and spreadsheets, a milestone (or `sprint:<name>` label) plus an `agent-pm` block on the sprint record (`start`, `end`, `goal`). |
| Where does the Definition of Done (DoD) live? | **`project.dod` in `.agent-pm/team.yaml`**, versioned in the repo. Checked deterministically from live tracker, PR, CI, and how-to signals. Missing DoD items are reported or asked — never enforced as hard merge blocks. |
| How do spoken briefings work before live telephony (#13) is ready? | **Two tiers behind one `BriefingSession` core.** Tier 1 delivers local TTS audio briefs as voice notes on Matrix/Signal (`BriefFormat.VOICE`) with voice-note Q&A replies. Tier 2 connects the same Q&A loop to live phone calls when #13 lands. |
| Where does text-to-speech (TTS) run? | **Locally, RAM-only** behind an `agentic_pm.tts.Synthesizer` protocol (Piper / Kokoro in-process or a self-hosted OpenAI-compatible audio endpoint), matching `agentic_pm.speech.Transcriber` ([ADR-0001](adr/0001-tech-stack-and-llm.md)). |
| How does the agent improve its own cadence (#56) without tracking people? | **Project- and channel-level aggregates only** ([ADR-0004](adr/0004-people-data-boundaries.md)). Monthly review proposes changes to `cadence:` in `.agent-pm/team.yaml` as a pull request. No per-person responsiveness scores or individual rankings. |

## Prerequisites from Phase 3 & Phase 4

Phase 5 reuses building blocks already planned or partly built:

- **Phase 4.0 repo writer** (branch + commit + pull request via GitHub/Gitea API): required for sprint review/retro Markdown files and `#56` cadence PRs to `.agent-pm/team.yaml`.
- **Phase 4.0/4.1 record & plan-draft machinery** (`agentic_pm.records`, `agentic_pm.plans`, `Guard`): required for sprint records, retro action items, and story-splitting proposals.
- **Phase 3 speech-to-text** (`agentic_pm.speech`, already built): reused for voice-note Q&A; Phase 3 `#13` (outbound/inbound calls) is required only for live phone Q&A (step 5.4b), not for voice-note briefings (step 5.4a).

## Steps

### 5.0 Sprint & DoD foundation (`#17`)

Give the adapter and config layers a minimal, tracker-agnostic way to see sprints and Definition of Done rules without breaking existing Kanban or waterfall projects.

- **Adapter model (`adapters/base.py`):** optional sprint metadata on `Task` (`sprint: str | None`) and a lightweight `Sprint` model (`name`, `start`, `end`, `goal`, `state`) populated from milestones or sprint labels/fields. Trackers without sprints keep `sprint=None`.
- **`team.yaml` (`config/team.py`):**
  - `project.methodology`: `kanban` (default) | `scrum` | `hybrid`, so Scrum rituals and prompts only activate when opted in.
  - `project.dod`: list of deterministic checks (e.g. `acceptance_checked`, `linked_pr_merged`, `ci_green`, `howto_attached`, `estimate_set`), validated by `agent-pm validate`.
  - `cadence.daily_scrum`, `cadence.sprint_review`, `cadence.cadence_review` (optional `CadenceSpec` fields).
- **Done when:** `agent-pm validate` validates Scrum and DoD settings, and existing non-Scrum `team.yaml` configs behave identically.

### 5.1 Scrum metrics, DoD checks & backlog refinement (`#17`)

Deterministic sprint health computed live on every run (`agentic_pm.engine.scrum`), with zero LLM guesswork on numbers.

- **Product backlog refinement:** flags stale items (no updates for `N` days), missing acceptance criteria, or missing estimates; feeds focused refinement questions into the existing `completeness` and `followup` loops.
- **Sprint backlog & burndown:** computes committed vs. completed work (count and `estimate_hours`), mid-sprint scope additions, carry-over risk, and a compact text/Markdown burndown summary for briefings and digests (no separate dashboard).
- **Definition of Done checks:** when a task moves to `in_review` or `done`, checks `project.dod` against live acceptance checkboxes, linked PR/CI state, and attached how-to sections. Missing items generate one low-risk audited comment or one owner question in chat.
- **Done when:** unit and contract tests verify burndown math, stale-backlog detection, and DoD checks on GitHub and in-memory adapters without false positives.

### 5.2 Async Daily Scrum (`#17`)

Replace synchronous status-gathering meetings for distributed or non-tracker teams while staying strictly task-centric.

- **Scheduled trigger (`cadence.daily_scrum`):** sends each active sprint contributor a short prompt on their configured channel (chat, email, or voice note; respecting `quiet_hours` and `interruptions`).
- **Focused questions:** at most 1–2 questions derived from live gaps on their open sprint tasks (what moved since yesterday, any blocker), tagged with `agentic_pm.chat.tags` for one-reply routing.
- **Task-centric team summary:** replies update tickets through `Guard` (medium-risk owner-confirmed status/dates; low-risk blocker notes) and assemble a short **team stand-up digest** grouped by work item ("Done / In progress / Blocked"), never by person scorecard.
- **ADR-0004 invariants:** no attendance logs, no "who didn't answer" callouts, and no per-person velocity or sentiment metrics.
- **Done when:** a simulated 3-person sprint runs a full async Daily Scrum across Matrix/Signal/email, updates blocked status on reply, and emits a task-grouped summary with zero per-person history stored.

### 5.3 Sprint Review, Retro drafts & remodeling proposals (`#17`)

Turn live sprint facts into reviewable artefacts and safe restructuring proposals.

- **Sprint Review draft:** compiled deterministically at sprint end (delivered vs. committed items, DoD pass rate, carry-over list, linked PRs/how-tos, key changes and decisions) and opened as `.agent-pm/reviews/<sprint>.md` via pull request (or posted to the sprint record).
- **Sprint Retro prompts:** generated from objective sprint events (mid-sprint scope additions, longest-blocked items, repeated DoD misses, carry-over reasons) — phrasing neutral process questions ("3 items waited > 2 days on external review — what would unblock review earlier?"). Action items become tasks only after lead/team confirmation.
- **Artefact remodeling proposals:** when an item exceeds an estimate threshold (`max_item_hours`), carries over across sprints, or a thread asks to split scope, the agent drafts a `type:plan-draft` split/re-scope proposal using Phase 4's `Plan` model and signed lead approval link. Rejecting leaves the backlog untouched.
- **Eval suite (`agent-pm eval --suite scrum`):** English and German cases grading local models on review summaries, neutral retro prompts (rejecting any people-judging phrasing), and valid split plans.
- **Done when:** sprint end produces a grounded review PR, neutral retro prompts, and an optional approved split without inventing IDs, metrics, or people.

### 5.4 Spoken status briefings with interactive Q&A (`#13`, `BriefFormat.VOICE`)

Enable the **Listener** archetype ([architecture](architecture.md)): hear a concise status briefing and ask follow-up questions by voice, locally and in RAM.

- **TTS abstraction (`agentic_pm.tts`):** `Synthesizer` protocol (`synthesize(text, language) -> bytes`) with a local-first backend (Piper / Kokoro or local OpenAI-compatible TTS server), never writing audio files to disk.
- **Briefing script compiler & guard:** turns `BriefData` + sprint summary into a 60–90 second spoken script (short sentences, no raw URLs, no Markdown tables, task IDs read clearly), checked by a deterministic guard so no task number, date, or blocker is hallucinated.
- **Step 5.4a — Voice-note briefings & Q&A (Matrix/Signal):** delivers the synthesized audio brief to `BriefFormat.VOICE` users on Matrix/Signal; spoken voice-note replies are transcribed in RAM (`agentic_pm.speech`), matched to the briefing context via `chat.tags`, and answered from live tracker data with a spoken + short text reply.
- **Step 5.4b — Live call Q&A (builds on Phase 3 #13):** plugs the same `BriefingSession` turn loop (RAM-only conversation state for the call duration, automatic transcription disclosure per [guardrails](guardrails.md)) into inbound/outbound voice calls.
- **Eval suite (`agent-pm eval --suite briefing_qa`):** grades spoken script brevity/readability and strict factual grounding on follow-up Q&A turns in English and German.
- **Done when:** a `BriefFormat.VOICE` user receives a grounded spoken brief on Matrix/Signal, asks "what is blocking #14?" by voice note, and gets an accurate spoken answer with zero audio or transcript files left on disk.

### 5.5 Self-improving cadence (`#56`)

Make the operating cadence in `.agent-pm/team.yaml` a living document reviewed monthly by the team.

- **Deterministic cadence diagnostics:** inspects aggregate, stateless signals from the current tracker state and bounded runtime counters (quiet-day share per cadence job, share of urgent questions hitting `escalate_after_ignored`, stale-backlog drift, DoD check timing).
- **Proposed diff + PR:** drafts a conservative adjustment to `cadence:` (for example, moving a mostly quiet `end_of_day` trigger to fewer days, shifting `weekly_digest` before sprint planning, or adjusting `daily_scrum` timing) with the exact numeric evidence in the pull request body.
- **Human merge required:** uses the Phase 4 repo writer to open a pull request to `.agent-pm/team.yaml`; the agent never commits cadence changes directly to the default branch.
- **ADR-0004 guard:** checks that no rationale or diff targets an individual person's responsiveness or generates per-person metrics.
- **Done when:** a monthly `cadence_review` run opens a valid, `agent-pm validate`-clean PR to `team.yaml` with deterministic metrics in the description and zero per-person data.

## Risks

- **Dependencies on Phase 3 (#13) and Phase 4 (repo writer, 4.1 plans):** mitigated by shipping voice-note briefings on Matrix/Signal (5.4a) independently of live phone calls (5.4b), and landing the 4.0 repo writer before 5.3 and 5.5.
- **Stand-up & cadence fatigue or surveillance perception:** mitigated by enforcing [ADR-0004](adr/0004-people-data-boundaries.md) in code and tests — task-grouped stand-up summaries, no missed-stand-up tracking, and project-level-only cadence proposals.
- **Local TTS quality and hardware footprint:** mitigated by making TTS an optional extra (like `faster-whisper`), keeping scripts under 90 seconds, and always supporting a plain-text fallback.
- **Spoken Q&A hallucinations on small local models:** mitigated by passing only live `BriefData` / `DependencyGraph` facts and reusing the strict ID/date verification guard from `briefs/summary.py`.

## Exit

A team runs a full sprint end-to-end — backlog refinement, async Daily Scrum, DoD checks, spoken briefing with voice Q&A, sprint review/retro drafts, and a monthly cadence-review PR — without a separate reporting dashboard.
