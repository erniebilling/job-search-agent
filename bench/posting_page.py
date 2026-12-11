"""Read a LinkedIn posting page (as openserp's /extract returns it) into the
facts a decision can use.

parse(text) -> {"found": bool, "description": str, "seniority": str,
                "employment": str}

found is False for LinkedIn's "Page not found" page (a closed posting).
description is the job text with links, images and headings flattened;
some pages show only the top card and no description.
"""
import html
import re

_FIELD = re.compile(r"^- ### (Seniority level|Employment type)\s*\n\s*(.+)$", re.M)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def parse(text: str) -> dict:
    if "Page not found" in text and "### Seniority level" not in text:
        return {"found": False, "description": "", "seniority": "", "employment": ""}
    fields = {k: v.strip() for k, v in _FIELD.findall(text)}
    # The job text ends at the criteria list, or at the related-jobs lists
    # on pages that have none.
    body = re.split(r"^- ### Seniority level|^## Similar jobs|^## People also viewed", text, maxsplit=1, flags=re.M)[0]
    # The description starts after the top card ("See who X has hired ...").
    parts = re.split(r"See who .{1,80} has hired for this role\s*\n", body)
    body = parts[-1] if len(parts) > 1 else body
    body = _LINK.sub(r"\1", body)
    body = re.sub(r"^#+ ", "", body, flags=re.M)
    lines = [l.strip(" -*\t") for l in html.unescape(body).splitlines()]
    description = " ".join(l for l in lines if l and l not in ("Show more", "Show less"))
    return {"found": True, "description": description,
            "seniority": fields.get("Seniority level", ""), "employment": fields.get("Employment type", "")}
