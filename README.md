# emeril

A Claude Code plugin marketplace. It ships `memory`, the memory core: stores, ingest, recall, and the session hooks.

`manifest.json` lists every skill the plugins ship as `built-in`, grouped by plugin. User skills are not listed there; they live with the user.

## Install

```
git clone <git-url> emeril
claude plugin marketplace add ./emeril
claude plugin install memory@emeril
```

`claude plugin marketplace add` also accepts a git URL directly.

## Profile

The profile holds machine-specific values: the memory corpus, the transcripts folder, the store, the service ports, and the folders ingest reads. `traces_dir` is the folder of run traces to ingest, one JSON file per run, such as the ones the `executor` plugin writes. The real copy lives at `~/.claude/emeril/profile.json`; set `EMERIL_PROFILE` to use another path. Any missing key falls back to `plugins/memory/profile.example.json`.

```
python3 plugins/memory/scripts/emeril_profile.py            # whole resolved profile
python3 plugins/memory/scripts/emeril_profile.py memory_dir # one value
```

## Requirements

Python 3.11+ with `jsonschema`. `python3 plugins/memory/scripts/check_schemas.py` validates the memory schemas and their examples. Emeril's own headless runs set `EMERIL_HEADLESS=1`, which silences the session hooks.
