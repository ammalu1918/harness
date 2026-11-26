# Contributing

Thanks for improving sdlc-harness. Agents working on this repo follow `AGENTS.md`; humans should
read it too, since it lists the invariants changes must keep.

## Setup

```bash
git clone <this repo> && cd sdlc-harness
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest -q
```

Some tests need real CLIs and skip without them:

| Tool | Used for | How the tests find it |
|---|---|---|
| opencode 1.19.x | agents, skills, permissions, the guard plugin | `$HARNESS_OPENCODE_BIN`, `opencode` on PATH, or `/tmp/oc/node_modules/.bin/opencode` (`npm i --prefix /tmp/oc opencode-ai`) |
| openspec 2.1.x | OpenSpec mode | `openspec` on PATH |
| node 18+ | the shared gate rules (`gates.mjs`) and the CI check | `node` on PATH |

No API keys are needed: opencode tests use `FakeModel`, a local scripted model server.

## Making a change

1. Find the right place with the table in `AGENTS.md` ("Where things live").
2. Write the test first. Anything that depends on opencode or openspec behaviour gets a test against
   the real binary; don't infer behaviour from documentation alone.
3. Keep generated files independent of the harness executable, and keep merges into protected
   branches manual. The tests check both.
4. Update the docs the change touches (`README.md`, `docs/ADOPTION.md`, `docs/GATES.md`,
   `docs/ARCHITECTURE.md`) and add a line to `CHANGELOG.md` under "Unreleased".
5. Run the full suite.

### Common changes

- **A rule agents should follow:** add it to the relevant `sdlc-*` skill in `pipeline_skills.py`.
  If a tool can check it, enforce it in `harness/assets/sdlc/gates.mjs` too (guard and CI), with a
  test in `tests/test_guard.py`.
- **A new setting:** add it to `Settings` and `render_settings` (prose) and, if enforced, to
  `guard_config` (JSON). Make sure `merge_settings` adds it to existing files on `--update`.
- **A new agent or command:** base definition in `opencode.agent_defs`, standalone body in
  `standalone._ROLE_BODIES`, skills in `pipeline_skills.AGENT_SKILLS`, command in
  `STANDALONE_COMMANDS`. Run `opencode debug agent <name>` to check opencode accepts it.
- **A vendored skill:** see `docs/ARCHITECTURE.md` → Extending.

## Pull requests

- One topic per PR, with a short description of the behaviour change and how it was verified
  (which tests, with which real binaries).
- No skipped or weakened tests. A bug fix includes the test that failed before it.
- A human merges; nothing in this repo or its generated output merges automatically.

## Releasing

1. Move the "Unreleased" entries in `CHANGELOG.md` under the new version.
2. Bump the version in `pyproject.toml`, `harness/__init__.py`, and the install examples in
   `README.md` and `docs/ADOPTION.md`.
3. `pytest -q` with opencode, openspec and node available.
4. `python -m pip wheel --no-deps -w dist .` and check that the wheel contains `harness/assets/**`
   and `harness/vendor/**`.
5. Install the wheel in a clean venv and run `harness opencode init --standalone --update` in a repo
   set up with the previous version; review the diff.
6. Tag `vX.Y.Z` and publish the wheel where your teams install from.
