"""The two blocks as text: the recalled block and the session prefix, under contract c1 or c0.

Used by: hooks.py (the hook routes), prefix.py (the character cap measures the c1 prefix)
Pure functions over the memory_recall and memory_open responses; no store access.
c0 is the form before the instruction contract, kept so a ladder run can compare the two.
"""
from html import escape

PREFIX_LEAD = "Assembled at session open from what always applies, what is open, and what is recent. Frozen for this session."
RECALL_LEAD = "Selected automatically by similarity to this prompt."
# -- attribute order, and which labels print only when set
ATTRS = ("asserted_by", "kind", "age", "stale", "status", "stance", "sensitive", "scope")


def _attrs(item, with_id=True):
    out = []
    if with_id and item.get("id"):
        out.append(f'id="{escape(item["id"])}"')
    for k in ATTRS:
        v = item.get(k)
        if v is None or v is False:
            continue
        out.append(f'{k}="{"true" if v is True else escape(str(v))}"')
    return " ".join(out)


def _body(text):
    return text.replace("<", "&lt;")


def memory(item, text, with_id=True, details=None):
    lines = [f"<memory {_attrs(item, with_id)}>", _body(text)]
    if details:
        lines.append(_body(details))
    if item.get("replaces"):
        lines.append(f"Replaces: {_body(item['replaces'])}")
    lines.append("</memory>")
    return "\n".join(lines)


def prefix_c1(p, version="c1"):
    out = [f'<emeril-prefix contract="{version}">', PREFIX_LEAD]
    groups = (("core", [memory(m, m["description"]) for m in p["core_memories"]]),
              ("open-loops", [memory(m, m["description"]) for m in p["open_loops"]]),
              ("recent-sessions", [memory({**s, "kind": "session", "asserted_by": "assistant", "scope": s["project"]},
                                          s["summary"], with_id=False) for s in p["recent_sessions"]]))
    for name, items in groups:
        if items:
            out += [f"<{name}>", *items, f"</{name}>"]
    if p["active_tasks"]:
        out.append("Active tasks: " + "; ".join(p["active_tasks"]))
    if p["entities"]:
        out.append("Entities: " + ", ".join(p["entities"]))
    if p["open_sessions"]:
        out.append("Open sessions: " + ", ".join(f"{s['session']} ({s['project'] or 'no project'})" for s in p["open_sessions"]))
    out.append(f"Last consolidation: {p['last_consolidation'] or 'never'}")
    out.append("</emeril-prefix>")
    return "\n".join(out)


def prefix_c0(p):
    out = ["Emeril memory prefix (frozen for this session)"]
    if p["core_memories"]:
        out += ["Core:"] + [f"- {m['description']}" for m in p["core_memories"]]
    if p["open_loops"]:
        out += ["Open loops:"] + [f"- {m['description']}{' (stale)' if m['stale'] else ''}" for m in p["open_loops"]]
    if p["recent_sessions"]:
        out += ["Recent sessions:"] + [
            f"- {s['project'] or 'no project'}, closed {s['closed_at']}: {s['summary']}" for s in p["recent_sessions"]]
    if p["active_tasks"]:
        out.append("Active tasks: " + "; ".join(p["active_tasks"]))
    if p["entities"]:
        out.append("Entities: " + ", ".join(p["entities"]))
    if p["open_sessions"]:
        out.append("Open sessions: " + ", ".join(f"{s['session']} ({s['project'] or 'no project'})" for s in p["open_sessions"]))
    out.append(f"Last consolidation: {p['last_consolidation'] or 'never'}")
    return "\n".join(out)


def recall_c1(resp):
    if not resp["records"]:
        return ""
    items = [memory(r, r["description"], details=r["details"]) for r in resp["records"]]
    return "\n".join([f'<emeril-recalled contract="{resp["contract_version"]}">', RECALL_LEAD, *items,
                      "</emeril-recalled>"])


def recall_c0(resp):
    if not resp["records"]:
        return ""
    out = ["Emeril recalled memory (matched on this prompt; may be irrelevant, ignore what is)"]
    for r in resp["records"]:
        out.append(f"- [{r['id']}] {r['description']}")
        if r["details"]:
            out.append(f"  {r['details']}")
    return "\n".join(out)


def prefix(p, version):
    return prefix_c0(p) if version == "c0" else prefix_c1(p, version)


def recall(resp, version):
    return recall_c0(resp) if version == "c0" else recall_c1(resp)
