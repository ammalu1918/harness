"""OpenSpec-mode end-to-end tests against the real OpenSpec CLI (skipped if not installed).

Point HARNESS_OPENSPEC_BIN at the CLI, e.g. "npx -y @fission-ai/openspec", or have
`openspec` on PATH.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.openspec import OpenSpec, change_id_from

from .test_harness import DONE, EVAL_OK, FIX, REVIEW_OK, TEST_CMD, bash, j, sh

BIN = os.environ.get("HARNESS_OPENSPEC_BIN") or shutil.which("openspec") or (
    "/tmp/ospec/node_modules/.bin/openspec" if Path("/tmp/ospec/node_modules/.bin/openspec").exists() else None)
pytestmark = pytest.mark.skipif(not BIN, reason="OpenSpec CLI not installed")

CID = "add-is-broken-fix-it"
CDIR = f"openspec/changes/{CID}"

PROPOSAL = f"""cat > {CDIR}/proposal.md <<'EOF'
# Proposal

## Why
add() subtracts instead of adding, so every caller gets wrong totals.

## What Changes
- add() returns the arithmetic sum of its arguments.

## Capabilities

### New Capabilities
- `calculator`: arithmetic helpers exposed by calc.py

### Modified Capabilities

## Impact
calc.py, test_calc.py
EOF"""

SPEC_GOOD = f"""mkdir -p {CDIR}/specs/calculator && cat > {CDIR}/specs/calculator/spec.md <<'EOF'
## Purpose
Arithmetic helpers that the calc module provides to its callers.

## ADDED Requirements

### Requirement: Addition
The system SHALL return the sum of its two arguments from add.

#### Scenario: Adding two positive integers
- **WHEN** add(2, 3) is called
- **THEN** it returns 5

#### Scenario: Adding a negative number
- **WHEN** add(-2, 3) is called
- **THEN** it returns 1
EOF"""

SPEC_BAD = f"""mkdir -p {CDIR}/specs/calculator && cat > {CDIR}/specs/calculator/spec.md <<'EOF'
## Purpose
Arithmetic helpers that the calc module provides to its callers.

## ADDED Requirements

### Requirement: Addition
add returns numbers.
EOF"""

TASKS = f"""cat > {CDIR}/tasks.md <<'EOF'
# Tasks

## 1. Fix addition

- [ ] 1.1 Change add to return a + b and verify `{TEST_CMD}` passes
- [ ] 1.2 Add a negative-number test to test_calc.py and verify it passes
EOF"""

ADD_TEST = bash("printf '\\ndef test_negative():\\n    assert add(-2, 3) == 1\\n' >> test_calc.py && " + TEST_CMD)


def author_script(spec_cmd: str = SPEC_GOOD, proposal_cmd: str = PROPOSAL) -> list[str]:
    # proposal, specs, design (skipped: optional), tasks
    return [bash(proposal_cmd), DONE, bash(spec_cmd), DONE, DONE, bash(TASKS), DONE]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def make(repo: Path, llms: dict, **cfg) -> Harness:
    base = dict(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0,
                spec_mode="openspec", openspec_bin=BIN)
    base.update(cfg)
    c = Config(**base)
    return Harness(repo, c, llms=llms, log=lambda m: None)


def test_change_id():
    assert change_id_from("Add 2FA to login!") == "add-2fa-to-login"
    assert change_id_from("2FA") == "change-2fa"


def test_openspec_happy_path_archives_and_merges(repo: Path):
    llms = {"planner": ScriptedLLM(author_script()),
            "plan_reviewer": ScriptedLLM([j({"approved": True, "issues": []})]),
            "builder": ScriptedLLM([FIX, DONE, ADD_TEST, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms, plan_revisions=1)
    h.cfg.gates.auto_merge = "low"
    st = h.start("add is broken, fix it")

    assert st.status == "succeeded", st.error
    assert st.outcome == "merged" and st.change_id == CID
    assert st.archived_as and st.archived_as.endswith(CID)
    # On main: code fixed, main spec created by archive, change moved to archive with all tasks ticked.
    assert "a + b" in (repo / "calc.py").read_text()
    assert "Requirement: Addition" in (repo / "openspec/specs/calculator/spec.md").read_text()
    archived = repo / "openspec/changes/archive" / st.archived_as
    assert "- [ ]" not in (archived / "tasks.md").read_text()
    assert not (repo / CDIR).exists()
    # Scenarios became the evaluator's acceptance criteria.
    crit = json.loads((h.run_dir / "spec.json").read_text())["acceptance_criteria"]
    assert any("add(-2, 3)" in c for c in crit) and len(crit) == 2
    # The author saw OpenSpec's own instructions and templates.
    first = llms["planner"].calls[0][1]["content"]
    assert "Write OpenSpec artifact `proposal`" in first and "## Capabilities" in first
    # One commit per task, plus init, propose, archive (+ merge).
    log = sh(repo, "git", "log", "--format=%s", f"main~1..{st.branch}").splitlines()
    assert any(s.startswith("openspec: init") for s in log)
    assert any("propose" in s for s in log) and any("archive" in s for s in log)
    assert sum(s.startswith(f"openspec({CID}): 1.") for s in log) == 2
    # Judges see code, not planning files.
    assert "openspec/" not in llms["reviewer"].calls[0][-1]["content"].split("# Diff", 1)[1]
    assert OpenSpec(repo, BIN).validate  # CLI still happy
    assert subprocess.run([*BIN.split(), "validate", "--specs", "--strict", "--no-interactive"],
                          cwd=repo, capture_output=True).returncode == 0


def test_validation_fix_outside_write_guard_and_proposal_gate(repo: Path):
    hacked = PROPOSAL + "\necho 'HACKED' >> calc.py && touch stray.txt"
    llms = {"planner": ScriptedLLM(author_script(SPEC_BAD, hacked) + [bash(SPEC_GOOD), DONE])}
    h = make(repo, llms, approve_proposal=True)
    st = h.start("add is broken, fix it")

    assert st.status == "awaiting_approval" and st.pending_gate == "proposal", st.error
    assert st.stage == "build"
    # Out-of-change writes by the author were reverted.
    assert "HACKED" not in (repo / "calc.py").read_text() and not (repo / "stray.txt").exists()
    events = [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "reverted_outside_writes" for e in events)
    # First validation failed (missing scenario), the fix session repaired it.
    validates = [e for e in events if e["kind"] == "validate"]
    assert [v["valid"] for v in validates] == [False, True]
    assert "must include at least one scenario" in llms["planner"].calls[-2][1]["content"]
    # Proposal is committed on the run branch before any code is written.
    assert sh(repo, "git", "status", "--porcelain") == ""
    assert "a - b" in (repo / "calc.py").read_text()

    llms2 = {"builder": ScriptedLLM([FIX, DONE, ADD_TEST, DONE]),
             "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h2 = make(repo, llms2)
    st2 = h2.approve(st.id)
    assert st2.status == "succeeded" and st2.outcome == "ready_for_pr", st2.error
    # Archived on the branch (ready for PR); main untouched.
    assert "Requirement: Addition" in sh(repo, "git", "show", f"{st.branch}:openspec/specs/calculator/spec.md")
    assert sh(repo, "git", "ls-tree", "main", "--name-only").split() == ["calc.py", "test_calc.py"]


def test_rework_appends_task_group(repo: Path):
    ev_fail = {"passed": False, "criteria": [{"criterion": "x", "met": False, "evidence": "no test"}],
               "bugs": ["negative numbers are not tested"]}
    llms = {"planner": ScriptedLLM(author_script()),
            "builder": ScriptedLLM([FIX, DONE, bash("true"), DONE, ADD_TEST, DONE, bash("true"), DONE]),
            "evaluator": ScriptedLLM([j(ev_fail), j(EVAL_OK)]),
            "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = make(repo, llms, openspec_archive=False).start("add is broken, fix it")
    assert st.status == "succeeded", st.error
    assert sh(repo, "git", "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"   # back on the base branch
    tasks = sh(repo, "git", "show", f"{st.branch}:{CDIR}/tasks.md")
    assert "## 2. Rework: evaluation findings (cycle 1)" in tasks
    assert "- [x] 2.1 Fix: negative numbers are not tested" in tasks
    assert "- [x] 2.2 Fix: Unmet criterion: x (no test)" in tasks
    assert "- [ ]" not in tasks
    assert st.archived_as is None and f"{CDIR}/proposal.md" in sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch)


def test_implements_existing_change_without_authoring(repo: Path):
    os_ = OpenSpec(repo, BIN)
    os_.init()
    os_.new_change(CID)
    for cmd in (PROPOSAL, SPEC_GOOD, TASKS):
        subprocess.run(["bash", "-c", cmd], cwd=repo, check=True)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "proposal")

    llms = {"planner": ScriptedLLM([]),  # must not be called
            "builder": ScriptedLLM([FIX, DONE, ADD_TEST, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms)
    st = h.start(change_id=CID)
    assert st.status == "succeeded", st.error
    assert "add() subtracts" in st.intent
    assert llms["planner"].calls == []
