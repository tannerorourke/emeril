# emily

A Claude Code plugin marketplace. It ships `executor`: a project executor that compiles plans into contracted checkpoints, briefs cheap delegates, gates their work, and writes a trace at close. It also ships `memory`, the memory core: stores, ingest, recall, and the session hooks.

`manifest.json` lists every skill the plugins ship as `built-in`, grouped by plugin. User skills are not listed there; they live with the user.

## Install

```
git clone <git-url> emily
claude plugin marketplace add ./emily
claude plugin install executor@emily
```

`claude plugin marketplace add` also accepts a git URL directly.

## Profile

The profile holds machine-specific paths (trace directory, thoughts ledger, thoughts inbox, and the memory corpus, transcripts, and store). The real copy lives at `~/.claude/emily/profile.json`; set `EMILY_PROFILE` to use another path. Any missing key falls back to `plugins/executor/profile.example.json`.

```
python3 plugins/executor/scripts/emily_profile.py            # whole resolved profile
python3 plugins/executor/scripts/emily_profile.py traces_dir # one value
```

## The loop

A project holds any number of plan files; each holds checkpoints, each a four-field contract (Inputs, Deliverable, Acceptance, Non-goals). The delegator session runs the skills in order:

| Skill | Does |
|---|---|
| `contract` | writes and upgrades checkpoints; `scripts/contract_check.py <plan>.md` checks them |
| `brief` | renders one checkpoint into a delegate brief (`scripts/brief.py`, under 2,000 tokens) |
| `verify` | gate first (`scripts/gate.py`, run on the implementer's SubagentStop), then the `verifier` agent on the clauses the gate could not run |
| `close` | writes the run's trace to `<traces_dir>/<project>/<run_id>.json` (`scripts/close.py`) |
| `make-task-reminder` | captures a passing thought as one ledger line (`scripts/thoughts.py`) |

Agents: `implementer` (Sonnet, edits), `verifier` (Sonnet, read plus test and lint commands), `surveyor` (Haiku, read only). None can spawn agents. An acceptance code span starting with `$ ` is a command the gate runs; a span followed by `exists` is a path check.

## Requirements

Python 3.11+ with `jsonschema`. `python3 plugins/memory/scripts/check_schemas.py` validates the memory schemas and their examples. Emily's own headless runs set `EMILY_HEADLESS=1`, which silences the session hooks.
