"""`agent-pm` command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import yaml
from pydantic import ValidationError

from agentic_pm.adapters.base import TrackerAdapter
from agentic_pm.config import json_schema, load_team_config
from agentic_pm.config.team import BriefFormat, TeamConfig

EXAMPLE_CONFIG = ".agent-pm/team.example.yaml"


def _config_or_report(path: str) -> TeamConfig | int:
    """Load a team file, or print what's wrong with it and return the exit code."""
    try:
        return load_team_config(path)
    except FileNotFoundError:
        print(f"✗ {path}: file not found", file=sys.stderr)
        if path == ".agent-pm/team.yaml":
            print(
                "  Copy .agent-pm/team.example.yaml to get started, pass --config, or try --demo",
                file=sys.stderr,
            )
        return 2
    except yaml.YAMLError as e:
        print(f"✗ {path}: not valid YAML: {e}", file=sys.stderr)
        return 1
    except ValidationError as e:
        print(f"✗ {path}: {e.error_count()} problem(s)", file=sys.stderr)
        for err in e.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "(root)"
            msg = err["msg"]
            if err["type"] == "string_type" and isinstance(err.get("input"), int):
                msg += ' (hint: quote times in YAML, e.g. "08:00")'
            print(f"  - {loc}: {msg}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"✗ {path}: {e}", file=sys.stderr)
        return 1


def _validate(path: str) -> int:
    cfg = _config_or_report(path)
    if isinstance(cfg, int):
        return cfg
    if cfg.multi:
        print(f"✓ {path}: {len(cfg.people)} people, {len(cfg.sources)} sources")
        for key, src in cfg.sources.items():
            members = [h for h in cfg.people if cfg.belongs(h, key)]
            print(
                f"  {key}: {src.tracker} {src.project} · {src.isolation} · "
                f"writes {'on' if src.allow_writes else 'off'} · "
                f"leads {', '.join(cfg.leads_of(key))} · sees it: {', '.join(members)}"
            )
            token = f"{src.env_prefix(key)}TOKEN"
            print(f"    credentials: {token} (falls back to the shared token if unset)")
    else:
        print(f"✓ {path}: {len(cfg.people)} people, tracker={cfg.project.tracker}")
    if cfg.project.record_labels:
        from agentic_pm.records import record_labels

        labels = ", ".join(f"{k.value} → {v}" for k, v in record_labels(cfg).items())
        print(f"  record labels: {labels}")
    from agentic_pm import i18n

    ticket_langs = {cfg.ticket_language_of(k) for k in cfg.sources or [None]}
    for lang in sorted({p.language for p in cfg.people.values()} | ticket_langs):
        english = i18n.base_language(lang) == "en"  # "you" is the same either way
        if cfg.project.formality == "formal" and not english and not i18n.has_formal(lang):
            print(
                f"  note: '{lang}' has no formal texts yet; fixed texts stay informal "
                "(the LLM summary follows `formality`). See docs/languages.md"
            )
    for handle, person in cfg.people.items():
        if i18n.base_language(person.language).split("-")[0] != person.language.split("-")[0]:
            print(
                f"  note: {handle} speaks '{person.language}', which has no language file yet; "
                "fixed texts are in English (the optional LLM summary is written in their "
                "language). See docs/languages.md to add it"
            )
    if not cfg.project.agent_accounts:
        print(
            "  note: project.agent_accounts is empty; set it before the agent writes to the tracker"
        )
    return 0


def _load(args: argparse.Namespace) -> tuple[TeamConfig, date]:
    path = args.config or (EXAMPLE_CONFIG if args.demo else ".agent-pm/team.yaml")
    today = date.fromisoformat(args.date) if args.date else date.today()
    cfg = _config_or_report(path)
    if isinstance(cfg, int):
        raise SystemExit(cfg)
    return cfg, today


def _adapter(cfg: TeamConfig, args: argparse.Namespace, today: date) -> TrackerAdapter:
    if args.demo:
        from agentic_pm.demo import demo_tracker

        return demo_tracker(cfg.project.repo or "acme/app", today)
    from agentic_pm.adapters.multi import build_tracker

    return build_tracker(cfg)


async def _deps(args: argparse.Namespace) -> int:
    from agentic_pm.engine import DependencyGraph

    cfg, today = _load(args)
    adapter = _adapter(cfg, args, today)
    graph = await DependencyGraph.build(adapter, cfg.scope)
    risks = graph.risks(today)
    print(f"{len(graph.tasks)} open tasks · {len(risks)} at risk · {len(graph.cycles())} cycle(s)")
    for r in risks:
        print(
            f"  ⚠️  {r.task.ref.label} {r.task.title}: {r.days_late} day(s) late "
            f"(blocker {r.blocker.ref.label} {r.blocker.title}, {r.reason}); "
            f"suggest {r.proposed_due}"
        )
    for c in graph.cycles():
        print("  🔁 " + " → ".join(ref.label for ref in c))
    from agentic_pm.engine.seams import resolve as resolve_seams

    for seam in await resolve_seams(cfg, adapter, graph, today):
        roll = seam.rollup
        state = (
            f"{roll.done}/{roll.total} done · forecast {roll.forecast or '?'}"
            + (f" · {len(roll.undated)} undated" if roll.undated else "")
            + (f" · buffer {seam.buffer} day(s)" if seam.buffer is not None else "")
            + (" · AT RISK" if seam.at_risk else "")
            if roll
            else seam.status
        )
        print(f"  🌉 {seam.waiting.ref.label} waits for {seam.target.text}: {state}")
    from agentic_pm.engine.completeness import check_completeness

    report = check_completeness(cfg, graph)
    print(
        (
            f"readiness: {round(report.readiness * 100)}% of {report.active} planned tasks complete"
            if report.active
            else "readiness: no planned tasks yet"
        )
        + (f" · {report.backlog} in the backlog" if report.backlog else "")
        + (
            f" ({', '.join(f'{n} {c}' for c, n in sorted(report.counts().items()))})"
            if report.gaps
            else ""
        )
    )
    for g in report.gaps:
        detail = f" {g.params}" if g.params else ""
        print(f"  🧩 {g.task.ref.label} {g.code}{detail}")
    cov = graph.coverage
    if cov is not None:
        print(f"coverage {cov.source}: {cov.tasks_loaded}/{cov.rows_scanned} rows loaded")
        for w in cov.warnings:
            mark = "✗" if w.severity == "error" else "!"
            print(f"  {mark} {w.location} ({w.code}): {w.message}")
        if cov.has_errors:
            return 1
    return 0


async def _brief(args: argparse.Namespace) -> int:
    from agentic_pm.briefs import build_email, collect, render_html, render_text
    from agentic_pm.engine import DependencyGraph

    cfg, today = _load(args)
    if args.all:
        handles = [
            h for h, p in cfg.people.items() if p.brief and p.brief.format is BriefFormat.EMAIL
        ]
    elif args.person:
        handles = [args.person]
    else:
        print("✗ pass --person HANDLE or --all", file=sys.stderr)
        return 2
    unknown = [h for h in handles if h not in cfg.people]
    if unknown:
        print(f"✗ unknown person(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    adapter = _adapter(cfg, args, today)
    graph = await DependencyGraph.build(adapter, cfg.scope)
    provider = None
    if args.llm:
        from agentic_pm.llm import provider_from_settings

        provider = provider_from_settings(cfg.llm)

    for handle in handles:
        data = await collect(cfg, handle, adapter, today, graph)
        summary = None
        if provider is not None:
            from agentic_pm.briefs.summary import generate_summary, summary_facts

            raw, problems = await generate_summary(provider, summary_facts(data), data.language)
            summary = None if problems else raw
            if problems:
                print(
                    f"note: {handle}: LLM summary skipped ({'; '.join(problems)})", file=sys.stderr
                )
        email = cfg.people[handle].channels.email
        if args.send or args.format == "eml":
            from agentic_pm.briefs import smtp

            if not email:
                print(f"✗ {handle} has no email channel", file=sys.stderr)
                return 1
            msg = build_email(data, to=email, sender=smtp.sender_address(), summary=summary)
            if args.send:
                smtp.send(msg)
                print(f"✓ sent brief to {handle}")
                continue
            out = msg.as_string()
        elif args.format == "html":
            out = render_html(data, summary)
        else:
            out = render_text(data, summary)
        if args.out:
            Path(args.out).mkdir(parents=True, exist_ok=True)
            ext = {"text": "txt", "html": "html", "eml": "eml"}[args.format]
            target = Path(args.out) / f"{today.isoformat()}-{handle}.{ext}"
            target.write_text(out, encoding="utf-8")
            print(f"✓ wrote {target}")
        else:
            print(out)
    return 0


REPO_URL = "https://github.com/Wieshof/agentic-pm"
TRACKER_DOCS = {"en": Path("docs/trackers.md"), "de": Path("docs/de/trackers.md")}


def _trackers(args: argparse.Namespace) -> int:
    from agentic_pm.adapters.catalog import load_catalog, render_matrix, replace_matrix

    if args.write_docs or args.check_docs:
        stale = []
        for lang, path in TRACKER_DOCS.items():
            doc = path.read_text(encoding="utf-8")
            new = replace_matrix(doc, render_matrix(lang, REPO_URL))  # type: ignore[arg-type]
            if new != doc:
                stale.append(str(path))
                if args.write_docs:
                    path.write_text(new, encoding="utf-8")
        if args.check_docs and stale:
            print(f"✗ outdated: {', '.join(stale)} (run agent-pm trackers --write-docs)")
            return 1
        print(f"✓ tracker matrix {'written' if args.write_docs else 'up to date'}")
        return 0
    entries = sorted(load_catalog().values(), key=lambda e: (e.status != "available", e.tier))
    for e in entries:
        if args.tier and e.tier != args.tier:
            continue
        mark = {"available": "✅", "planned": "🗓️ ", "candidate": "💡"}[e.status]
        issue = f"  #{e.issue}" if e.issue else ""
        print(
            f"{mark} {e.key:<16} tier {e.tier}  deps={e.dependencies:<10} "
            f"events={e.events:<8} {e.name}{issue}"
        )
    return 0


async def _run(args: argparse.Namespace) -> int:
    from agentic_pm.notify import RecordingNotifier
    from agentic_pm.runtime import build_runtime

    cfg, today = _load(args)
    adapter = _adapter(cfg, args, today)
    rt = build_runtime(cfg, adapter, dry_run=args.dry_run, use_llm=not args.no_llm)
    if args.once:
        result = await rt.run_once(args.once)
        if isinstance(rt.notifier, RecordingNotifier):
            for m in rt.notifier.sent:
                print(f"--- to {m.handle}: {m.subject}\n{m.text}\n")
        print(f"✓ {args.once}: {result}")
        return 0
    jobs = rt.jobs()
    print(f"agent-pm running: {len(jobs)} scheduled job(s), web on :{args.port}")
    for j in jobs:
        print(f"  • {j.name} ({j.spec}, {cfg.project.timezone})")
    await rt.serve(host=args.host, port=args.port)
    return 0


async def _onboarding(args: argparse.Namespace) -> int:
    from agentic_pm.messages import onboarding
    from agentic_pm.notify import EmailNotifier

    cfg, _ = _load(args)
    handles = list(cfg.people) if args.all else [args.person]
    for handle in handles:
        if handle not in cfg.people:
            print(f"✗ unknown person: {handle}", file=sys.stderr)
            return 2
        subject, text = onboarding(cfg, handle)
        if args.send:
            ok = await EmailNotifier(cfg).notify(handle, subject, text)
            print(f"{'✓ sent to' if ok else '✗ no email channel for'} {handle}")
        else:
            print(f"--- {handle}: {subject}\n{text}\n")
    return 0


async def _plan(args: argparse.Namespace) -> int:
    from agentic_pm.adapters.base import AuditMeta, Channel
    from agentic_pm.engine import DependencyGraph
    from agentic_pm.plans import render_draft
    from agentic_pm.runtime import build_runtime
    from agentic_pm.wbs import (
        collision_notes,
        draft_and_propose,
        generate_wbs,
        schedule_plan,
        team_context,
    )

    cfg, today = _load(args)
    goal = Path(args.goal_file).read_text(encoding="utf-8").strip()
    if not goal:
        print("✗ the goal file is empty", file=sys.stderr)
        return 2
    source = args.source
    if cfg.multi and source not in cfg.sources:
        print(f"✗ name one source with --source ({', '.join(cfg.sources)})", file=sys.stderr)
        return 2
    if not cfg.multi:
        source = None
    if args.sponsor and args.sponsor not in cfg.people:
        print(f"✗ unknown person: {args.sponsor}", file=sys.stderr)
        return 2
    adapter = _adapter(cfg, args, today)
    rt = build_runtime(cfg, adapter, dry_run=args.dry_run, use_llm=not args.no_llm)
    if args.propose:
        if not args.sponsor:
            print("✗ --propose needs --as <handle>: who asked for the plan", file=sys.stderr)
            return 2
        meta = AuditMeta(
            actor=args.sponsor, channel=Channel.SYSTEM, reason="plan from goal file", source=source
        )
        wbs, sched, out = await draft_and_propose(rt.guard, rt.provider, goal, meta, today=today)
        label = out.task.ref.label if out.task else "?"
        kind = "skeleton plan" if wbs.skeleton else "plan"
        print(f"✓ {kind} draft {label}: {out.message or out.status}")
    else:
        lang = cfg.ticket_language_of(source)
        wbs = await generate_wbs(
            rt.provider,
            goal,
            ticket_language=lang,
            team=team_context(cfg, source),
            valid_owners={h for h in cfg.people if cfg.belongs(h, source)},
        )
        graph = await DependencyGraph.build(adapter, source if source else cfg.scope)
        if source:
            graph = graph.subgraph(lambda t: t.ref.source == source)
        sched = schedule_plan(wbs.plan, today, existing_graph=graph, cfg=cfg, source=source)
        if sched.collisions:
            notes = collision_notes(sched, cfg, lang)
            sched.plan = sched.plan.model_copy(
                update={"questions": [*sched.plan.questions, *notes][:20]}
            )
        print(render_draft(sched.plan, lang))
        print("\n(preview only: run again with --propose --as <handle> to send it to the leads)")
    if wbs.skeleton:
        print(f"⚠️  skeleton plan: {'; '.join(wbs.problems)}", file=sys.stderr)
    print(f"critical path: {' → '.join(sched.critical_path)} · ends {sched.project_end}")
    return 0


async def _baseline(args: argparse.Namespace) -> int:
    from agentic_pm import baselines
    from agentic_pm.adapters.base import AuditMeta, Channel
    from agentic_pm.engine import DependencyGraph
    from agentic_pm.raid import work_only

    cfg, today = _load(args)
    source = args.source if cfg.multi else None
    if cfg.multi and source not in cfg.sources:
        print(f"✗ name one source with --source ({', '.join(cfg.sources)})", file=sys.stderr)
        return 2
    adapter = _adapter(cfg, args, today)
    project = baselines.project_of(cfg, source)
    graph = work_only(await DependencyGraph.build(adapter, project or cfg.scope), cfg)
    if cfg.multi:
        graph = graph.subgraph(lambda t: t.ref.source == source)
    lang = cfg.ticket_language_of(source)
    current = await baselines.latest(adapter, project) if project else None
    if current is None:
        print("no baseline yet")
    else:
        heading, items = baselines.render_slips(
            baselines.slippage(current, graph, today), current, lang
        )
        print("\n".join([heading, *(f"  • {i}" for i in items)]))
    chain = graph.critical_path(today)
    if chain:
        print("critical path: " + " → ".join(t.ref.label for t in chain))
    if not args.propose:
        snapshot = baselines.take(graph, today, source, "preview")
        print(
            f"\nnew baseline would have {len(snapshot.milestones)} milestone(s) and "
            f"{len(snapshot.items)} item(s); run with --propose to open a pull request"
        )
        return 0
    meta = AuditMeta(
        actor=args.sponsor or "agent",
        channel=Channel.SYSTEM,
        reason=args.reason or "re-baseline requested",
        source=source,
    )
    pr = await baselines.propose(cfg, adapter, graph, source, today, meta)
    if pr is None:
        print("✗ this tracker can't open pull requests (or writes are off)", file=sys.stderr)
        return 1
    print(f"✓ pull request for a lead to merge: {pr.url}")
    return 0


async def _health(args: argparse.Namespace) -> int:
    from agentic_pm import health, raid
    from agentic_pm.engine import DependencyGraph
    from agentic_pm.runtime import build_runtime

    cfg, today = _load(args)
    leads = cfg.all_leads()
    lead = args.person or (leads[0] if leads else "")
    if lead not in cfg.people:
        print(f"✗ unknown lead: {lead}", file=sys.stderr)
        return 2
    adapter = _adapter(cfg, args, today)
    rt = build_runtime(cfg, adapter, dry_run=True, use_llm=False)
    graph = raid.work_only(await DependencyGraph.build(adapter, cfg.scope), cfg)
    inputs = await health.gather(
        cfg,
        adapter,
        graph,
        today,
        lead,
        raid_items=await raid.register(adapter, cfg),
        baselines=await rt.agreed_baselines(),
        signing_key=rt.guard.signer.key if rt.guard.signer else None,
    )
    lang = cfg.language_of(lead)
    subject, text = health.render(
        health.evaluate(inputs, today, lang), lang, cfg.display_name(lead)
    )
    print(f"{subject}\n\n{text}")
    return 0


async def _closure(args: argparse.Namespace) -> int:
    from agentic_pm import closure
    from agentic_pm.adapters.base import AuditMeta, Channel
    from agentic_pm.runtime import build_runtime

    cfg, today = _load(args)
    source = args.source if cfg.multi else None
    if cfg.multi and source not in cfg.sources:
        print(f"✗ name one source with --source ({', '.join(cfg.sources)})", file=sys.stderr)
        return 2
    adapter = _adapter(cfg, args, today)
    signer = build_runtime(cfg, adapter, dry_run=True, use_llm=False).guard.signer
    key = signer.key if signer else None
    c = await closure.gather(cfg, adapter, source, today, signing_key=key)
    if not args.propose:
        print(closure.render(c, cfg.ticket_language_of(source)))
        print("(preview only: run again with --propose --as <lead> to open a pull request)")
        return 0
    if args.sponsor not in cfg.leads_of(source):
        print("✗ --propose needs --as <handle> of a lead of this project", file=sys.stderr)
        return 2
    meta = AuditMeta(
        actor=args.sponsor, channel=Channel.SYSTEM, reason="closure requested", source=source
    )
    pr = await closure.propose(cfg, adapter, c, source, meta)
    if pr is None:
        print("✗ this tracker can't open pull requests (or writes are off)", file=sys.stderr)
        return 1
    print(f"✓ pull request for a lead to merge: {pr.url}")
    return 0


async def _agenda(args: argparse.Namespace) -> int:
    from agentic_pm import meetings
    from agentic_pm.runtime import build_runtime

    cfg, today = _load(args)
    leads = cfg.all_leads()
    person = args.person or (leads[0] if leads else "")
    if person not in cfg.people:
        print(f"✗ unknown person: {person}", file=sys.stderr)
        return 2
    adapter = _adapter(cfg, args, today)
    signer = build_runtime(cfg, adapter, dry_run=True, use_llm=False).guard.signer
    key = signer.key if signer else None
    print(await meetings.build_agenda(cfg, adapter, person, today, signing_key=key))
    return 0


async def _why(args: argparse.Namespace) -> int:
    from agentic_pm import decisions, i18n

    cfg, today = _load(args)
    leads = cfg.all_leads()
    person = args.person or (leads[0] if leads else "")
    if person not in cfg.people:
        print(f"✗ unknown person: {person}", file=sys.stderr)
        return 2
    log = await decisions.load(cfg, _adapter(cfg, args, today), person)
    found = decisions.search(" ".join(args.question), log)
    lang = cfg.language_of(person)
    if not found:
        print(i18n.text("decision", lang, "none_found", name=cfg.display_name(person)))
        return 1
    print(decisions.answer(found, lang))
    return 0


def _eval(args: argparse.Namespace) -> int:
    if args.suite == "wbs":
        from agentic_pm.evals.wbs import run as run_wbs

        return asyncio.run(run_wbs(args.model, args.base_url, args.reasoning_effort, args.cases))
    if args.suite == "knowledge":
        from agentic_pm.evals.knowledge import run as run_knowledge

        return asyncio.run(
            run_knowledge(args.model, args.base_url, args.reasoning_effort, args.cases)
        )
    from agentic_pm.evals.brief_summary import run

    return asyncio.run(run(args.model, args.base_url, args.reasoning_effort, args.cases))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-pm")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="validate a team.yaml file")
    v.add_argument("path", nargs="?", default=".agent-pm/team.yaml")
    sub.add_parser("schema", help="print the team.yaml JSON Schema")
    sub.add_parser("mcp", help="run the tracker MCP server (stdio) against demo data")

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", help="team.yaml (default .agent-pm/team.yaml)")
        p.add_argument("--date", help="pretend today is YYYY-MM-DD")
        p.add_argument("--demo", action="store_true", help="use built-in demo data")

    d = sub.add_parser("deps", help="show dependency risks and cycles")
    common(d)
    b = sub.add_parser("brief", help="render (or send) morning briefs")
    common(b)
    who = b.add_mutually_exclusive_group()
    who.add_argument("--person", help="team handle")
    who.add_argument("--all", action="store_true", help="everyone with an email brief")
    b.add_argument("--format", choices=["text", "html", "eml"], default="text")
    b.add_argument("--out", help="write files to this directory instead of stdout")
    b.add_argument("--llm", action="store_true", help="add a short summary from the local LLM")
    b.add_argument("--send", action="store_true", help="send via SMTP (AGENT_PM_SMTP_* env)")
    r = sub.add_parser("run", help="run the agent: cadence, approvals web, webhooks, inbox")
    common(r)
    r.add_argument(
        "--once",
        choices=["briefs", "end_of_day", "weekly_digest", "monthly_health_check", "inbox", "chat"],
        help="run one job now and exit (for cron)",
    )
    r.add_argument("--dry-run", action="store_true", help="print messages instead of sending")
    r.add_argument("--no-llm", action="store_true", help="skip the local model")
    r.add_argument("--port", type=int, default=8787)
    r.add_argument(
        "--host",
        default="127.0.0.1",
        help="interface to listen on (default: this machine only; use 0.0.0.0 behind a "
        "reverse proxy or in a container)",
    )
    o = sub.add_parser("onboarding", help="friendly intro message: what the agent does with data")
    common(o)
    ow = o.add_mutually_exclusive_group(required=True)
    ow.add_argument("--person")
    ow.add_argument("--all", action="store_true")
    o.add_argument("--send", action="store_true", help="send by email instead of printing")
    t = sub.add_parser("trackers", help="list supported and planned trackers")
    t.add_argument("--tier", type=int, choices=[1, 2, 3])
    t.add_argument("--write-docs", action="store_true", help="update the matrix in docs/")
    t.add_argument("--check-docs", action="store_true", help="fail if docs are outdated")
    pl = sub.add_parser("plan", help="draft a plan from a goal (preview, or --propose)")
    common(pl)
    pl.add_argument("--from", dest="goal_file", required=True, help="text or Markdown goal")
    pl.add_argument("--source", help="which source the plan goes into (several trackers)")
    pl.add_argument("--as", dest="sponsor", help="team handle of whoever asked for the plan")
    pl.add_argument(
        "--propose", action="store_true", help="write the draft and ask the leads to approve"
    )
    pl.add_argument("--dry-run", action="store_true", help="print messages instead of sending")
    pl.add_argument("--no-llm", action="store_true", help="skip the model (skeleton plan)")
    bl = sub.add_parser("baseline", help="slippage against the baseline; --propose re-baselines")
    common(bl)
    bl.add_argument("--source", help="which source (several trackers)")
    bl.add_argument("--propose", action="store_true", help="open a pull request a lead merges")
    bl.add_argument("--as", dest="sponsor", help="team handle asking for it (audit trail)")
    bl.add_argument("--reason", help="why, for the pull request and the audit trail")
    hc = sub.add_parser("health", help="show the monthly health check for a lead")
    common(hc)
    hc.add_argument("--person", help="lead handle (default: the first lead)")
    cl = sub.add_parser("closure", help="closure report: delivered against planned, handover")
    common(cl)
    cl.add_argument("--source", help="which source (several trackers)")
    cl.add_argument("--propose", action="store_true", help="open a pull request with the report")
    cl.add_argument("--as", dest="sponsor", help="lead asking for it (audit trail)")
    ag = sub.add_parser("agenda", help="draft a meeting agenda from what's open")
    common(ag)
    ag.add_argument("--person", help="team handle it's for (default: the first lead)")
    wy = sub.add_parser("why", help="look up a recorded decision")
    common(wy)
    wy.add_argument("question", nargs="+", help="e.g. why did we drop the export")
    wy.add_argument("--person", help="team handle asking (default: the first lead)")
    e = sub.add_parser("eval", help="evaluate the brief summary against a local model")
    e.add_argument("--model", required=True)
    e.add_argument("--suite", choices=["brief", "knowledge", "wbs"], default="brief")
    e.add_argument("--base-url", default="http://localhost:11434/v1")
    e.add_argument("--reasoning-effort", default="none")
    e.add_argument("--cases", help="YAML file with cases (default: built-in set)")

    args = parser.parse_args(argv)
    if args.cmd == "validate":
        return _validate(args.path)
    if args.cmd == "schema":
        print(json.dumps(json_schema(), indent=2))
        return 0
    if args.cmd == "mcp":
        from agentic_pm.mcp_server import run_demo

        run_demo()
        return 0
    if args.cmd == "deps":
        return asyncio.run(_deps(args))
    if args.cmd == "brief":
        return asyncio.run(_brief(args))
    if args.cmd == "onboarding":
        return asyncio.run(_onboarding(args))
    if args.cmd == "run":
        return asyncio.run(_run(args))
    if args.cmd == "trackers":
        return _trackers(args)
    if args.cmd == "plan":
        return asyncio.run(_plan(args))
    if args.cmd == "baseline":
        return asyncio.run(_baseline(args))
    if args.cmd == "health":
        return asyncio.run(_health(args))
    if args.cmd == "closure":
        return asyncio.run(_closure(args))
    if args.cmd == "agenda":
        return asyncio.run(_agenda(args))
    if args.cmd == "why":
        return asyncio.run(_why(args))
    if args.cmd == "eval":
        return _eval(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
