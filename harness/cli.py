"""Command-line interface: harness run | resume | approve | reject | status."""
from __future__ import annotations

import argparse
import os
import json
import sys
from pathlib import Path

from .config import ROLES, Config
from .orchestrator import Harness, RunState


def _print_state(st: RunState) -> None:
    line = f"{st.id}  status={st.status}  stage={st.stage}"
    if st.outcome:
        line += f"  outcome={st.outcome}"
    if st.usage:
        line += f"  calls={st.usage.get('calls')}  cost=${st.usage.get('cost_usd', 0):.2f}"
    print(line)
    if st.pr_url:
        print(f"  pr: {st.pr_url}")
    if st.error:
        print(f"  error: {st.error}")
    if st.pr_error:
        print(f"  pr not opened: {st.pr_error}")


def _maybe_prompt_approval(h: Harness, st: RunState, args) -> RunState:
    while st.status == "awaiting_approval":
        if st.pending_gate == "budget":
            print(f"\nSoft budget reached: ${st.usage.get('cost_usd', 0):.2f} spent "
                  f"(soft limit ${st.soft_limit_usd or 0:.2f}). See: harness cost {st.id}")
            if args.no_input or not sys.stdin.isatty():
                print(f"Continue with: harness approve {st.id} [--budget <usd>]")
                return st
            ans = input("New soft limit in USD to continue (blank = stop here): ").strip()
            if not ans:
                return st
            st = h.approve(st.id, budget=float(ans))
            continue
        if st.pending_gate == "proposal":
            print(f"\nOpenSpec proposal ready for review: openspec/changes/{st.change_id}/ "
                  f"(branch {st.branch})")
            if args.no_input or not sys.stdin.isatty():
                print(f"Approve to start building: harness approve {st.id}")
                return st
            if input("Approve the proposal and start building? [y/N] ").strip().lower() != "y":
                return st
            st = h.approve(st.id)
            continue
        gate = json.loads((h.run_dir / "gate.json").read_text())
        print(f"\nHuman approval required (risk tier: {gate['tier']}):")
        for r in gate["reasons"]:
            print(f"  - {r}")
        print(f"Summary: {h.run_dir / 'summary.md'}\nBranch:  {st.branch}")
        if args.no_input or not sys.stdin.isatty():
            print(f"Approve later with: harness approve {st.id} [--merge]")
            return st
        ans = input("Approve? [y = approve, m = approve+merge, N = leave pending] ").strip().lower()
        if ans not in ("y", "m"):
            return st
        st = h.approve(st.id, merge=(ans == "m"))
    return st


def cost_report(u: dict, run_id: str) -> str:
    def table(title: str, rows: dict) -> list[str]:
        if not rows:
            return []
        total = sum(r.get("cost_usd", 0) for r in rows.values()) or 1
        out = [f"\n{title:<28} {'calls':>6} {'cost $':>9} {'share':>6} {'in tok':>10} {'cached':>10} {'out tok':>9}"]
        for k, r in sorted(rows.items(), key=lambda kv: -kv[1].get("cost_usd", 0)):
            out.append(f"{k[:28]:<28} {int(r.get('calls', 0)):>6} {r.get('cost_usd', 0):>9.4f} "
                       f"{r.get('cost_usd', 0) / total:>6.0%} {int(r.get('input_tokens', 0)):>10} "
                       f"{int(r.get('cache_read_tokens', 0)):>10} {int(r.get('output_tokens', 0)):>9}")
        return out
    lines = [f"run {run_id}: {u.get('calls', 0)} calls, ${u.get('cost_usd', 0):.4f}, "
             f"input {u.get('input_tokens', 0)} + cached {u.get('cache_read_tokens', 0)} "
             f"(hit rate {u.get('cache_hit_rate', 0):.0%}), output {u.get('output_tokens', 0)}"]
    for title, key in (("by role", "by_role"), ("by stage", "by_stage"), ("by model", "by_model"),
                       ("by task", "by_task")):
        lines += table(title, u.get(key) or {})
    return "\n".join(lines)


def _skills_cmd(repo: Path, args) -> int:
    from . import skills as sk
    from .budget import Budget
    from .orchestrator import Harness
    if args.sk_cmd == "list":
        found = sk.load(repo)
        if not found:
            print("no skills found. Draft them with: harness skills init")
            return 0
        for s in found:
            print(f"{s.id:<22} {s.todos:>3} TODO(verify)  {s.path.relative_to(repo)}")
            print(f"{'':<22} roles: {' '.join(s.roles) or '(none: only opencode will offer it)'}")
        return 0
    cfg = Config.load(repo)
    h = Harness(repo, cfg, log=lambda m: None)
    h.budget = Budget(cfg.max_cost_usd, cfg.max_calls)
    wanted = [x.strip() for x in args.only.split(",")] if args.only else \
        sk.default_selection(cfg.spec_mode == "openspec")
    unknown = [w for w in wanted if w not in sk.CATALOG]
    if unknown:
        raise ValueError(f"unknown skill(s): {', '.join(unknown)}; known: {', '.join(sk.CATALOG)}")
    evidence = None
    print(f"Skills for {repo} -> {args.dir}/", flush=True)
    for sid in wanted:
        spec = sk.CATALOG[sid]
        target = repo / args.dir / sid / "SKILL.md"
        if target.exists() and not args.force:
            print(f"  kept     {target.relative_to(repo)} (use --force to redraft)", flush=True)
            continue
        if args.template:
            path, _ = sk.write(repo, spec, spec.description, sk.template_body(spec), False, args.dir, True)
            print(f"  outline  {path.relative_to(repo)}", flush=True)
            continue
        if evidence is None:
            print("  reading the repository...", flush=True)
            evidence = sk.collect_evidence(repo)
            ins = sk.project_instructions(repo, cfg.instructions)
            if ins.files:
                print(f"  found {', '.join(ins.files)}: skills will complement it, not repeat it", flush=True)
        print(f"  drafting {sid} ...", flush=True)
        d = sk.draft(h._meter(h._role("architect", "planner") if cfg.team.enabled else "planner"),
                     spec, evidence, cfg.test_command, ins)
        path, _ = sk.write(repo, spec, d.description, d.body, True, args.dir, True)
        print(f"  wrote    {path.relative_to(repo)}  ({d.todo_count} TODO(verify) to check)", flush=True)
    u = h.budget.usage
    if u.calls:
        print(f"\n{u.calls} model calls, ${u.cost_usd:.4f}")
    print("\nNext: read each SKILL.md, fix or delete every TODO(verify) line and the 'drafted by' line,\n"
          f"then commit: git add {args.dir} && git commit -m \"Add project skills\"")
    return 0


def _opencode_init(repo: Path, cfg: Config, args) -> int:
    from .opencode import install
    h = Harness(repo, cfg, log=lambda m: None)
    dest = Path.home() / ".config" / "opencode" if args.global_ else repo / ".opencode"
    if args.standalone:
        from .skills import add_harness_section
        from .standalone import standalone_files
        from .standalone import duplicate_skills
        files = standalone_files(cfg, repo, h._opencode_models(), h._opencode_steps(), args.profile,
                                 vendored_skills=not args.no_vendor_skills)
        from .standalone import split_root
        files, root_files = split_root(files)
        if (dest / "memory.md").exists():     # team memory is never regenerated, not even with --force
            files.pop("memory.md")
        if args.update:   # refresh agents, commands and skills; keep the team's edited settings
            keep = {k: v for k, v in files.items() if k in ("sdlc.md", "memory.md")}
            written, skipped = install(dest, {k: v for k, v in files.items() if k not in keep}, force=True)
            w2, s2 = install(dest, keep, force=False)
            written, skipped = written + w2, skipped + s2
            from .standalone import merge_settings
            sp = dest / "sdlc.md"
            if s2 and sp.exists():
                merged, added = merge_settings(sp.read_text(), keep.get("sdlc.md", ""))
                if added:
                    sp.write_text(merged)
                    print(f"updated {sp}: added new section(s) {', '.join(added)}; your edits are kept")
        else:
            written, skipped = install(dest, files, force=args.force)
        rw, rs = install(repo, root_files, force=args.force or args.update)
        written, skipped = written + rw, skipped + rs
        grant = repo / "scripts" / "sdlc-grant.sh"
        if grant.exists():
            grant.chmod(0o755)
        for w in written:
            print(f"wrote   {w}")
        for s in skipped:
            print(f"exists  {s} ({'kept: your settings' if args.update else 'use --force to overwrite, or --update to refresh all but sdlc.md'})")
        if args.agents_md:
            print(f"        {add_harness_section(repo, standalone=True)}")
        dups = duplicate_skills(repo, files)
        if dups:
            print("warning: these skills are also installed elsewhere and opencode will load both; remove one copy:")
            for d in dups:
                print(f"         {d}")
        from .standalone import default_opencode_model, ensure_project_model
        print(f"        {ensure_project_model(repo, default_opencode_model(cfg))}")
        pinned = sorted(f.split('/')[-1][:-3] + ' -> ' + l.split(': ', 1)[1]
                        for f, c in files.items() if f.startswith('agents/')
                        for l in c.splitlines() if l.startswith('model: '))
        if pinned:
            print("        pinned models: " + "; ".join(pinned))
        stale = [p for p in ("harness.toml",) if (repo / p).exists()]
        print(f"\nStandalone pipeline installed (cost profile: {args.profile}): the repo no longer needs the harness executable.")
        print("  Settings: .opencode/sdlc.md (generated from your current setup; edit it directly)")
        print("  Teammates need: opencode, git, gh, the project toolchain, and the openspec CLI for proposals")
        n_skills = sum(1 for f in files if f.startswith("skills/") and f.endswith("/SKILL.md"))
        print(f"  Skills: {n_skills} in .opencode/skills (the procedures are the sdlc-* skills; edit them to change"
              "\n  how the team works; see .opencode/skills/README.md for who uses what)")
        print("  In opencode: Tab to `sdlc-lead`, then " + ("/sdlc-grill, " if not args.no_vendor_skills else "") +
              "/sdlc-propose major|minor: ..., /sdlc-build <id>, /sdlc-fix, /sdlc-patch, /sdlc-run, /sdlc-status,"
              "\n  /sdlc-review, /sdlc-critique, /sdlc-approve <pr>")
        if stale:
            print(f"  {', '.join(stale)} is no longer read by anything in this workflow; remove it if you like.")
        print("  Gates: the sdlc-guard plugin enforces them in opencode; the sdlc-gates workflow checks every sdlc/* PR."
              "\n  Make `sdlc-gates` a required status check in branch protection. Human overrides: scripts/sdlc-grant.sh")
        print("  Memory: .opencode/memory.md (lessons the lead records in each PR; you review them when merging)")
        print("Commit: git add .opencode .github/workflows/sdlc-gates.yml scripts/sdlc-grant.sh AGENTS.md opencode.json"
              " && git commit -m \"Standalone SDLC pipeline for opencode\"")
        return 0
    written, skipped = install(dest, h._opencode_files(), force=args.force)
    for w in written:
        print(f"wrote   {w}")
    for s in skipped:
        print(f"exists  {s} (use --force to overwrite)")
    print("\nIn opencode: Tab to the `sdlc-lead` agent, then /sdlc-propose <request>, /sdlc-build <change>,"
          "\n/sdlc-run <request>, /sdlc-status, /sdlc-review [base], /sdlc-approve <run>.")
    print("Headless: harness run \"...\" --engine opencode   (or [opencode] enabled = true in harness.toml)")
    return 0


_HINTS = [
    ("is not a git repository", "Set this folder up first:  harness init --commit"),
    ("uncommitted changes", "Commit or stash your changes first, e.g.:  git add -A && git commit -m \"wip\""),
    ("rev-parse HEAD", "The repository has no commits yet. Run:  harness init --commit"),
    ("ANTHROPIC_API_KEY is not set", "Set your key:  export ANTHROPIC_API_KEY=...  (then: harness doctor)"),
    ("OpenSpec CLI not found", "Install it:  npm install -g @fission-ai/openspec  (or disable [openspec])"),
    ("opencode not found", "Install it:  npm install -g opencode-ai  (or set [opencode] enabled = false)"),
    ("state.json", "Unknown run id. List runs with:  harness status"),
    ("`gh` not found", "Install the GitHub CLI (brew install gh) and run: gh auth login"),
    ("no git remote", "Add your remote, e.g.: git remote add origin git@github.com:<org>/<repo>.git"),
]


def main(argv: list[str] | None = None) -> int:
    """Entry point: friendly errors for the common setup mistakes instead of tracebacks."""
    from .gitops import GitError
    from .llm import LLMError
    from .openspec import OpenSpecError
    try:
        return _main(argv)
    except (GitError, OpenSpecError, LLMError, RuntimeError, FileNotFoundError, ValueError) as e:
        msg = str(e).strip()
        print(f"harness: error: {msg}", file=sys.stderr)
        for needle, hint in _HINTS:
            if needle in msg:
                print(f"harness: {hint}", file=sys.stderr)
                break
        return 2
    except BrokenPipeError:  # output piped into e.g. `head`
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        print("harness: interrupted; continue later with `harness resume <run-id>`", file=sys.stderr)
        return 130


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness", description="Agentic SDLC build harness")
    ap.add_argument("--repo", default=".", help="target git repository (default: .)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="start a new run from an intent")
    r.add_argument("intent", nargs="?", help="what you want built or changed")
    r.add_argument("--intent-file", type=Path)
    r.add_argument("--model", help="default model spec for every role, e.g. anthropic:claude-sonnet-5-5")
    for role in ROLES:
        r.add_argument(f"--{role.replace('_', '-')}-model", dest=f"{role}_model")
    r.add_argument("--test-command")
    r.add_argument("--setup-command")
    r.add_argument("--workspace", choices=["local", "docker"])
    r.add_argument("--docker-image")
    r.add_argument("--max-cost", type=float, dest="max_cost_usd")
    r.add_argument("--max-calls", type=int)
    r.add_argument("--auto-merge", choices=["never", "docs", "low"])
    r.add_argument("--no-qa", action="store_true", help="skip the hands-on QA agent")
    r.add_argument("--no-input", action="store_true", help="never prompt; leave approvals pending")
    r.add_argument("--pr", dest="pr", action="store_true", default=None,
                   help="push the branch and open a pull request (GitHub, via gh)")
    r.add_argument("--no-pr", dest="pr", action="store_false", help="do not push or open a PR")
    r.add_argument("--openspec", action="store_true",
                   help="drive the run through an OpenSpec change (proposal/specs/design/tasks)")
    r.add_argument("--change", help="implement this existing OpenSpec change (implies --openspec)")
    r.add_argument("--approve-proposal", action="store_true", default=None,
                   help="pause for human approval after the OpenSpec proposal is written")
    r.add_argument("--team", action="store_true",
                   help="multi-agent mode: role team, parallel builders, review panel, consensus")
    r.add_argument("--parallel", type=int, help="max concurrent developer agents (team mode)")
    r.add_argument("--reviewers", help="comma-separated specialist reviewers, e.g. security,tests")
    r.add_argument("--judges", help="comma-separated model specs for the evaluation panel")
    r.add_argument("--plan-judges", help="comma-separated model specs for the plan-review panel")
    r.add_argument("--quorum", choices=["majority", "unanimous", "any"])
    r.add_argument("--debate-rounds", type=int)
    r.add_argument("--ladder", help="comma-separated model specs, cheapest first, for coding sessions")
    r.add_argument("--soft-limit", type=float, help="pause for approval when spend reaches this (USD)")
    r.add_argument("--session-cap", type=float, help="max USD per agent session (attempt fails beyond)")
    r.add_argument("--engine", choices=["bash", "opencode"],
                   help="agent engine for coding sessions (default bash; opencode = `opencode run`)")
    r.add_argument("--opencode-model", help="provider/model for every opencode session")
    r.add_argument("--openspec-bin", help='OpenSpec CLI command, e.g. "npx -y @fission-ai/openspec"')

    rs = sub.add_parser("resume", help="continue a failed or interrupted run")
    rs.add_argument("run_id")
    rs.add_argument("--no-input", action="store_true")
    rs.add_argument("--max-cost", type=float, dest="max_cost_usd")

    a = sub.add_parser("approve", help="approve a run waiting at the gate")
    a.add_argument("run_id")
    a.add_argument("--merge", action="store_true", help="merge into the base branch")
    a.add_argument("--no-input", action="store_true")
    a.add_argument("--budget", type=float, help="new soft budget (USD) when approving a budget gate")

    c = sub.add_parser("cost", help="cost and token breakdown for a run (default: latest)")
    c.add_argument("run_id", nargs="?")

    j = sub.add_parser("reject", help="reject a run waiting at the gate")
    j.add_argument("run_id")
    j.add_argument("--reason", default="")

    prp = sub.add_parser("pr", help="push a run's branch and open (or update) its pull request")
    prp.add_argument("run_id", nargs="?", help="default: the latest run")
    prp.add_argument("--draft", action="store_true", help="open as a draft")

    oc = sub.add_parser("opencode", help="opencode integration")
    oc_sub = oc.add_subparsers(dest="oc_cmd", required=True)
    oci = oc_sub.add_parser("init", help="install the SDLC team agents and /sdlc-* commands")
    oci.add_argument("--global", dest="global_", action="store_true",
                     help="install into ~/.config/opencode instead of <repo>/.opencode")
    oci.add_argument("--force", action="store_true", help="overwrite existing files")
    oci.add_argument("--standalone", action="store_true",
                     help="self-contained pipeline: commands run entirely in opencode, no harness at run time")
    oci.add_argument("--agents-md", action="store_true", help="also add/refresh the SDLC section in AGENTS.md")
    oci.add_argument("--update", action="store_true",
                     help="standalone: refresh agents, commands and skills to this version; keep .opencode/sdlc.md")
    oci.add_argument("--no-vendor-skills", action="store_true",
                     help="standalone: install only the sdlc-* skills, not the curated third-party ones")
    oci.add_argument("--profile", choices=["lean", "standard", "thorough"], default="lean",
                     help="standalone cost profile (default lean: fewest agent sessions, extra scrutiny only for high-risk changes)")

    ini = sub.add_parser("init", help="set up a repository (new or existing) for the harness")
    ini.add_argument("--preset", choices=["solo", "team", "enterprise"], default="solo",
                     help="solo: one developer agent; team: multi-agent; enterprise: docker, panels, strict gates")
    ini.add_argument("--model", default=None,
                     help="default model spec (default: opencode:github-copilot/claude-haiku-5.5, "
                          "with claude-sonnet-5.5 for architect, critic and lead)")
    ini.add_argument("--openspec", action="store_true", help="spec-driven: plan as OpenSpec changes")
    ini.add_argument("--opencode", action="store_true", help="use opencode as engine and install its agents")
    ini.add_argument("--team", action="store_true", help="enable team mode regardless of preset")
    ini.add_argument("--ci", choices=["github"], help="add a CI workflow that runs the harness and opens a PR")
    ini.add_argument("--harness-source", default="sdlc-harness",
                     help="pip requirement CI installs, e.g. 'git+https://github.com/acme/sdlc-harness@v0.6.0'")
    ini.add_argument("--commit", action="store_true", help="commit the generated files")
    ini.add_argument("--pr", action="store_true", help="enable pushing branches and opening PRs")
    ini.add_argument("--agents-md", action="store_true",
                     help="add a short, marked harness section to AGENTS.md (created if missing)")
    ini.add_argument("--force", action="store_true", help="overwrite existing generated files")

    skp = sub.add_parser("skills", help="project skills (SKILL.md) for the agents")
    sk_sub = skp.add_subparsers(dest="sk_cmd", required=True)
    ski = sk_sub.add_parser("init", help="draft the standard skills from evidence in this repo")
    ski.add_argument("--only", help="comma-separated skill ids (default: all that apply)")
    ski.add_argument("--template", action="store_true", help="write outlines to fill in by hand (no model calls)")
    ski.add_argument("--force", action="store_true", help="overwrite existing skills")
    ski.add_argument("--dir", default=".opencode/skills", help="where to write (default .opencode/skills)")
    sk_sub.add_parser("list", help="list skills and which roles receive them")

    doc = sub.add_parser("doctor", help="check tools, credentials and config before a first run")
    doc.add_argument("--run-tests", action="store_true", help="also run the test command (must be green)")

    s = sub.add_parser("status", help="list runs or show one")
    s.add_argument("run_id", nargs="?")

    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()

    overrides: dict = {}
    if args.cmd in ("run", "resume"):
        overrides["max_cost_usd"] = getattr(args, "max_cost_usd", None)
    if args.cmd == "run":
        overrides["cost"] = {"developer_ladder": [x.strip() for x in args.ladder.split(",")] if args.ladder else None,
                             "soft_limit_usd": args.soft_limit, "session_cap_usd": args.session_cap}
        overrides.update(default_model=args.model, test_command=args.test_command,
                         setup_command=args.setup_command, workspace=args.workspace,
                         docker_image=args.docker_image, max_calls=args.max_calls,
                         auto_merge=args.auto_merge,
                         models={k: getattr(args, f"{k}_model") for k in ROLES
                                 if getattr(args, f"{k}_model")})
        if args.no_qa:
            overrides["probe_max_steps"] = 0
        overrides["pr"] = {"enabled": args.pr}
        if args.openspec or args.change:
            overrides["spec_mode"] = "openspec"
        overrides.update(approve_proposal=args.approve_proposal, openspec_bin=args.openspec_bin,
                         engine=args.engine, opencode={"model": args.opencode_model})
        split = lambda v: [x.strip() for x in v.split(",") if x.strip()] if v else None  # noqa: E731
        overrides["team"] = {"enabled": True if args.team else None, "max_parallel": args.parallel,
                             "reviewers": split(args.reviewers), "evaluation_panel": split(args.judges),
                             "plan_review_panel": split(args.plan_judges), "quorum": args.quorum,
                             "debate_rounds": args.debate_rounds}
    if args.cmd == "init":
        from .onboarding import init_project
        print(f"Setting up {repo} ...", flush=True)
        init_project(repo, preset=args.preset, model=args.model, openspec=args.openspec,
                     opencode=args.opencode, team=args.team, ci=args.ci,
                     harness_source=args.harness_source, force=args.force, commit=args.commit, pr=args.pr,
                     agents_md=args.agents_md,
                     say=lambda line: print(f"  {line}", flush=True))
        print("\nNext: review harness.toml, commit, run `harness doctor`, then e.g.\n"
              '  harness run "Describe the first feature or scaffold to build"')
        return 0
    if args.cmd == "skills":
        return _skills_cmd(repo, args)
    if args.cmd == "doctor":
        from .onboarding import doctor
        checks = doctor(repo, run_tests=args.run_tests)
        print(f"harness doctor: {repo}")
        for c in checks:
            print(c)
        fails = sum(c.level == "fail" for c in checks)
        print(f"\n{'ready' if not fails else f'{fails} problem(s) to fix'}")
        return 1 if fails else 0
    if args.cmd == "opencode":
        return _opencode_init(repo, Config.load(repo), args)
    h = Harness(repo, Config.load(repo, overrides))

    if args.cmd == "run":
        intent = args.intent_file.read_text() if args.intent_file else args.intent
        if not intent and not args.change:
            ap.error("provide an intent, --intent-file, or --change")
        st = _maybe_prompt_approval(h, h.start(intent, change_id=args.change), args)
    elif args.cmd == "resume":
        st = _maybe_prompt_approval(h, h.resume(args.run_id), args)
    elif args.cmd == "approve":
        st = _maybe_prompt_approval(h, h.approve(args.run_id, merge=args.merge, budget=args.budget), args)
    elif args.cmd == "pr":
        runs = h.list_runs()
        if not runs:
            print("no runs")
            return 0
        st = h.load(args.run_id or max(runs, key=lambda r: r.created).id)
        if st.status not in ("succeeded", "awaiting_approval"):
            raise RuntimeError(f"run {st.id} is {st.status}; only finished or awaiting runs can be pushed")
        url = h._ship_pr(draft=args.draft or st.status == "awaiting_approval")
        h._save()
        if url:
            print(f"{st.id}: {url}")
            return 0
        raise RuntimeError(st.pr_error or "could not open the pull request")
    elif args.cmd == "cost":
        runs = h.list_runs()
        if not runs:
            print("no runs")
            return 0
        st = h.load(args.run_id) if args.run_id else max(runs, key=lambda r: r.created)
        print(cost_report(st.usage, st.id))
        return 0
    elif args.cmd == "reject":
        st = h.reject(args.run_id, args.reason)
    else:
        if args.run_id:
            st = h.load(args.run_id)
            _print_state(st)
            summary = h.run_dir / "summary.md"
            if summary.exists():
                print("\n" + summary.read_text())
            return 0
        for st in h.list_runs():
            _print_state(st)
        return 0

    _print_state(st)
    return 0 if st.status in ("succeeded", "awaiting_approval") else 1


if __name__ == "__main__":
    raise SystemExit(main())
