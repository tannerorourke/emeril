"""The labels an item carries into a rendered block, computed at render and never stored.

Used by: recall.py (recalled records), prefix.py (core and open loops), render.py (gist cut)
  age, stale, status, replaces, kind and the other label fields of a recall response, from a record body or a
  chunk's provenance.
The service does the date arithmetic; the model reads the result.
"""
from datetime import datetime, timedelta, timezone

GIST_CHARS = 200
KIND = {"durable_fact": "fact", "temporal_fact": "temporal", "bounded_directive": "directive",
        "open_intention": "intention", "trigger_event": "trigger"}


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def age(then, t):
    """'under an hour', whole hours below 48, then whole days; no time, no label."""
    if then is None:
        return None
    hours = (t - then).total_seconds() / 3600
    if hours < 1:
        return "under an hour"
    if hours < 48:
        n = int(hours)
        return f"{n} hour{'' if n == 1 else 's'}"
    return f"{int(hours // 24)} days"


def stale(lifecycle, profile, valid_from, t):
    """An intention past stale_after_days, a trigger past cue_at plus grace_days, a temporal fact past half_life_days."""
    if lifecycle == "open_intention":
        return (t - valid_from) > timedelta(days=profile.get("stale_after_days", 90))
    if lifecycle == "trigger_event" and profile.get("cue_at"):
        return t > _ts(profile["cue_at"]) + timedelta(days=profile.get("grace_days", 7))
    if lifecycle == "temporal_fact":
        return (t - valid_from) > timedelta(days=profile.get("half_life_days", 90))
    return False


def record_status(status, lifecycle, profile, t):
    if status == "historical":
        return "historical"
    if lifecycle == "bounded_directive" and profile.get("window_end") and _ts(profile["window_end"]) < t:
        return "expired"
    return None


def record_labels(body, lifecycle, status, valid_from, t, predecessor=None):
    """The label fields for a record: body is its stored JSON, predecessor the replaced record's description."""
    profile = body.get("relevance_profile") or {}
    asserted = (body.get("provenance") or {}).get("asserted_by")
    stance = body.get("stance")
    return {
        "asserted_by": asserted,
        "kind": "note" if asserted == "document" else KIND.get(lifecycle, "fact"),
        "stance": None if stance in (None, "attested") else stance,
        "status": record_status(status, lifecycle, profile, t),
        "stale": stale(lifecycle, profile, valid_from, t),
        "sensitive": bool(body.get("sensitive", False)),
        "scope": body.get("project"),
        "replaces": predecessor,
        "as_of": _iso(valid_from),
        "age": age(valid_from, t),
    }


def chunk_labels(asserted_by, modified_at, path_class, t):
    """A chunk is a note: never stale, its age alone from the source file's modified time."""
    return {"asserted_by": asserted_by or "document", "kind": "note", "stance": None, "status": None, "stale": False,
            "sensitive": path_class == "sensitive", "scope": None, "replaces": None, "as_of": _iso(modified_at),
            "age": age(modified_at, t)}


def gist(text):
    """The first GIST_CHARS characters, cut at a word; an ellipsis marks a cut."""
    if text is None:
        return None
    # -- a chunk opens on the heading its description already carries
    if text.startswith("#"):
        text = text.partition("\n")[2].lstrip()
    if len(text) <= GIST_CHARS:
        return text
    cut = text[:GIST_CHARS]
    if not text[GIST_CHARS].isspace() and " " in cut:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip() + "…"
