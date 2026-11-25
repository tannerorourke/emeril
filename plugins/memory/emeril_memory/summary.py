"""The summary runner: a background thread that turns due sessions into sessions.summary and an episodes row.

Used by: service.py (start)
Wakes on the earliest summary_due, or at once on a close event. A due session is summarized only when its
transcript has more turns than the last summary covered. The model call is `claude -p` on the subscription
login with the headless marker set, so Emeril's hooks skip it; no API key is passed on.
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

from psycopg.types.json import Jsonb

from emeril_memory.sessions import WAKE

MODEL = "haiku"
CALL_TIMEOUT_SECONDS = 180
RETRY = timedelta(minutes=5)
IDLE_WAIT_SECONDS = 60
MAX_CHARS = 30000
HEAD_CHARS = 6000
SYSTEM = "You write concise factual summaries of working sessions from their transcripts."
PROMPT = (
    "Summarize this working session in one paragraph of at most 120 words: what was worked on, the "
    "decisions made, and the open loops left. Plain prose, no lists, no headings, no preamble.\n\n"
    "<transcript>\n{transcript}\n</transcript>"
)


def read_transcript(path):
    """(turns, text): user and assistant text only, head and tail kept when over the cap."""
    lines, turns = [], 0
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        # -- the last line may be mid-write
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if d.get("type") not in ("user", "assistant") or d.get("isMeta") or d.get("isSidechain"):
            continue
        content = d["message"]["content"]
        text = content if isinstance(content, str) else "\n".join(
            b["text"] for b in content if b.get("type") == "text")
        if text.strip():
            turns += 1
            lines.append(f"{d['type'].capitalize()}: {text.strip()}")
    text = "\n\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[:HEAD_CHARS] + "\n[...]\n" + text[-(MAX_CHARS - HEAD_CHARS):]
    return turns, text


def generate(text):
    # -- TOOLKIT_HEADLESS silences the executor plugin's session hook, when that plugin is installed
    env = ({k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
           | {"EMERIL_HEADLESS": "1", "TOOLKIT_HEADLESS": "1"})
    try:
        done = subprocess.run(
            [shutil.which("claude"), "-p", "--model", MODEL, "--setting-sources", "project,local",
             "--no-session-persistence", "--tools", "", "--disable-slash-commands", "--system-prompt", SYSTEM],
            input=PROMPT.format(transcript=text), capture_output=True, text=True, env=env,
            cwd=tempfile.gettempdir(), timeout=CALL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _settle(store, session, due, summary=None, turns=None, retry=False):
    # -- summary_due clears only if no Stop re-armed it meanwhile
    with store.lock:
        conn = store.conn()
        if summary:
            conn.execute("UPDATE sessions SET summary = %s, summary_turns = %s WHERE id = %s", (summary, turns, session))
            conn.execute(
                """INSERT INTO episodes (session_id, host, project, started, ended, summary, trace)
                   SELECT id, host, project, started, coalesce(closed, last_seen), summary,
                          %s::jsonb FROM sessions WHERE id = %s
                   ON CONFLICT (session_id) DO UPDATE SET host = excluded.host, project = excluded.project,
                     started = excluded.started, ended = excluded.ended, summary = excluded.summary""",
                (Jsonb({"turns": turns}), session),
            )
        conn.execute(
            "UPDATE sessions SET summary_due = CASE WHEN %s THEN now() + %s ELSE NULL END WHERE id = %s AND summary_due = %s",
            (retry, RETRY, session, due),
        )


def summarize(store, session, path, due, done_turns):
    t0 = time.perf_counter()
    if not path or not Path(path).is_file():
        return _settle(store, session, due)
    turns, text = read_transcript(path)
    if turns == 0 or turns == done_turns:
        return _settle(store, session, due)
    summary = generate(text)
    _settle(store, session, due, summary, turns, retry=summary is None)
    print(f"summary {'ok' if summary else 'failed'} {session} {turns} turns {(time.perf_counter() - t0) * 1000:.0f} ms",
          flush=True)


def run(store):
    while True:
        WAKE.clear()
        with store.lock:
            row = store.q(
                """SELECT id, transcript_path, summary_due, summary_turns FROM sessions
                   WHERE summary_due <= now() ORDER BY summary_due LIMIT 1"""
            )
            wait = store.q("SELECT extract(epoch FROM min(summary_due) - now()) FROM sessions")[0][0]
        if row:
            summarize(store, *row[0][:2], row[0][2], row[0][3])
            continue
        WAKE.wait(IDLE_WAIT_SECONDS if wait is None else min(max(float(wait), 0.5), IDLE_WAIT_SECONDS))


def start(store):
    threading.Thread(target=run, args=(store,), daemon=True, name="summary-runner").start()
