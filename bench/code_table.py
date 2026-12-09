"""Track C3 variant: the model writes only Job Notes (and Rejected Jobs);
code sorts the notes by fit score and builds Best Match and Ranked Jobs.

The 2B report model's Best Match and table disagreed with its own notes
(F3: ShopMy 85 as Best Match, 75 and rank 3 in the table), and writing the
table twice over costs output tokens at ~5.6 tok/s. If this works it can
move into jobfit/runner.py.
"""
import re

from jobfit.prompts import REPORT_AGENT_INSTRUCTIONS


def _notes_only_instructions() -> str:
    text = REPORT_AGENT_INSTRUCTIONS
    replacements = [
        ("in Best Match, Ranked Jobs or Job Notes", "in Job Notes"),
        ("in Ranked Jobs and Job Notes", "in Job Notes"),
    ]
    for old, new in replacements:
        assert old in text, old
        text = text.replace(old, new)
    start = text.index("## Best Match\n")
    end = text.index("## Job Notes")
    text = text[:start] + text[end:]
    rule_anchor = "Report rules:\n"
    assert rule_anchor in text
    return text.replace(
        rule_anchor,
        rule_anchor + "- Write only the sections shown below. The Best Match and Ranked Jobs sections are\n"
        "  built from your Job Notes afterwards; do not write them.\n",
    )


NOTES_INSTRUCTIONS = _notes_only_instructions()

_NOTE_HEAD_RE = re.compile(r"^###\s+(?:\d+\.\s*)?(.+?)\s*$")
_FIELD_RE = {
    "apply": re.compile(r"\*\*Apply decision:\*\*\s*(.+)"),
    "fit": re.compile(r"\*\*Fit score:\*\*\s*(\d+)"),
    "link": re.compile(r"\*\*Link:\*\*\s*\[[^\]]*\]\(([^)]+)\)"),
}


def _section(text: str, heading: str) -> tuple[int, int]:
    """Start and end offsets of a '## heading' section, or (-1, -1)."""
    m = re.search(rf"^## {re.escape(heading)}\s*$", text, re.M)
    if not m:
        return -1, -1
    nxt = re.search(r"^## ", text[m.end():], re.M)
    return m.start(), (m.end() + nxt.start()) if nxt else len(text)


def _table_rows(lines: list[str]) -> list[str]:
    """Body rows of a Markdown table: header and separator rows dropped."""
    rows = [l.strip() for l in lines if l.strip().startswith("|")]
    return [r for r in rows if not re.fullmatch(r"\|[\s|:-]*\|", r) and not r.startswith("| Job |")]


def parse_notes(text: str) -> tuple[list[dict], list[str]]:
    """The Job Notes entries, and the Rejected Jobs table rows. The 2B
    sometimes writes Rejected Jobs as '### Rejected Jobs' inside Job Notes."""
    start, end = _section(text, "Job Notes")
    if start < 0:
        return [], []
    body = text[start:end].split("\n", 1)[1] if "\n" in text[start:end] else ""
    notes, current, rejected_lines = [], None, []
    for line in body.splitlines():
        head = _NOTE_HEAD_RE.match(line)
        if head and head.group(1).strip().lower() == "rejected jobs":
            current = None
            rejected_lines = []
            continue
        if head:
            current = {"head": head.group(1), "lines": []}
            notes.append(current)
        elif current is not None:
            current["lines"].append(line)
        else:
            rejected_lines.append(line)
    rej_start, rej_end = _section(text, "Rejected Jobs")
    if rej_start >= 0:
        rejected_lines += text[rej_start:rej_end].splitlines()
    for note in notes:
        role, _, company = note["head"].rpartition(" at ")
        note["role"], note["company"] = (role, company) if role else (note["head"], "Not listed")
        block = "\n".join(note["lines"])
        for key, rx in _FIELD_RE.items():
            m = rx.search(block)
            note[key] = m.group(1).strip() if m else None
        note["fit"] = int(note["fit"]) if note["fit"] else 0
        why = re.search(r"\*\*Why it fits:\*\*\s*\n(.*?)(?:\n\*\*|\Z)", block, re.S)
        note["why"] = [l for l in (why.group(1).splitlines() if why else []) if l.strip().startswith("- ")]
    return notes, _table_rows(rejected_lines)


def build_report(text: str) -> str:
    """Rebuild the report from its Job Notes: notes sorted by fit (stable),
    one per link, renumbered; Best Match and Ranked Jobs generated from
    them; rejected rows for a ranked link dropped."""
    notes, rejected = parse_notes(text)
    if not notes:
        return text
    notes.sort(key=lambda n: -n["fit"])
    seen, unique = set(), []
    for n in notes:
        if n["link"] and n["link"] in seen:
            continue
        seen.add(n["link"])
        unique.append(n)
    notes = unique
    rejected = [r for r in rejected if not any(link and link in r for link in seen)]
    head_end = text.find("\n## ")
    head = text[:head_end].rstrip() if head_end >= 0 else "# JobFit AI Report"
    best = notes[0]
    parts = [head, "", "## Best Match", "",
             f"- **Role:** {best['role']}",
             f"- **Company:** {best['company']}",
             f"- **Apply decision:** {best['apply'] or 'Maybe'}",
             f"- **Fit score:** {best['fit']}/100",
             f"- **Link:** [Apply here]({best['link'] or ''})", "",
             "**Why this is the best match:**", "", *(best["why"] or ["- Highest fit score of the jobs read."]), "",
             "## Ranked Jobs", "",
             "| Rank | Role | Company | Apply? | Fit | Link |",
             "| --- | --- | --- | --- | --- | --- |"]
    def cell(text):
        return str(text).replace("|", "/")

    for i, n in enumerate(notes, 1):
        parts.append(f"| {i} | {cell(n['role'])} | {cell(n['company'])} | {cell(n['apply'] or 'Maybe')} | {n['fit']}/100 | "
                     f"[Apply here]({n['link'] or ''}) |")
    parts += ["", "## Job Notes", ""]
    for i, n in enumerate(notes, 1):
        parts.append(f"### {i}. {n['head']}")
        parts.append("")
        parts.append("\n".join(n["lines"]).strip("\n"))
        parts.append("")
    if rejected:
        parts += ["## Rejected Jobs", "", "| Job | Link | Reason |", "| --- | --- | --- |", *rejected]
    return "\n".join(parts).rstrip() + "\n"
