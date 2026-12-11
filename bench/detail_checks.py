"""Reasons to skip a job, read by code from the posting's details.

Only facts a posting states outright are used, so a check can say no but
never yes:

  other_state  remote only in another US state: "Remote in California",
               "US-PA-Remote", "North Carolina Based", "must reside in Texas"
  part_time    part-time, unless the preferences allow part time
  freelance    freelance or gig work, unless the preferences allow it
  junior       junior, entry-level, intern or level I, for a senior candidate
  clearance    a security clearance is required

reasons(job, preferences, cv) returns the list of reasons (empty: no
objection). job has title, location and details, as in a compact list, and optionally
the description and employment type from the posting page (posting_page.py).
"""

import re

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
_NAMES = "|".join(sorted(STATES.values(), key=len, reverse=True))
_ABBRS = "|".join(STATES)

# A remote job limited to one state.
_STATE_ONLY = [
    re.compile(rf"Remote in ({_NAMES})\b"),
    re.compile(rf"\bUS-({_ABBRS})-Remote\b"),
    re.compile(rf"\b({_NAMES})[ -]Based\b", re.I),
    re.compile(rf"\b(?:reside|resides|live|located) in (?:the state of )?({_NAMES})\b", re.I),
]
_PART_TIME = re.compile(r"\bpart[- ]time\b", re.I)
# Pay-policy boilerplate: "full-time or part-time status".
_EITHER_TIME = re.compile(r"\bfull[- ]time (?:or|and|/) part[- ]time\b", re.I)
_FREELANCE = re.compile(r"\b(freelance|gig)\b", re.I)
_JUNIOR = re.compile(r"\b(junior|jr\.?|entry[- ]level|intern|internship|apprentice)\b", re.I)
# Level I, as in "Data Analyst I" or "Analyst I - CETCE", but not II or III.
_LEVEL_ONE = re.compile(r"\b[A-Za-z]+ I\b(?![IV])")
_CLEARANCE = re.compile(
    r"(?<!credit )\b((?:secret|security|active|government|dod|federal|public trust)\s+clearance|clearance level|clearance (?:is )?required"
    r"|obtain (?:and maintain )?(?:a|an) .{0,30}clearance|TS/SCI|top secret|polygraph)\b", re.I)
_YEARS = re.compile(r"\b(\d{1,2})\+? years\b", re.I)


def _state(text):
    """The first US state a text names, as a full name."""
    m = re.search(rf"\b({_NAMES})\b", text)
    if m:
        return m.group(1)
    m = re.search(rf",\s*({_ABBRS})\b", text)
    return STATES[m.group(1)] if m else None


def candidate(preferences, cv=""):
    """What the checks need to know about the candidate."""
    years = [int(y) for y in _YEARS.findall(cv[:3000])]
    return {
        "state": _state(preferences) or _state(cv[:500]),
        "part_time_ok": bool(_PART_TIME.search(preferences)),
        "freelance_ok": bool(re.search(r"\b(freelance|contract)\b", preferences, re.I)),
        "senior": bool(re.search(r"\bsenior\b", preferences, re.I)) or (max(years) >= 5 if years else False),
    }


def reasons(job, preferences, cv=""):
    who = candidate(preferences, cv)
    title = job.get("title") or ""
    # description and employment come from a fetched posting page, if any.
    text = " ".join(str(job.get(k) or "") for k in ("title", "location", "details", "description", "employment"))
    out = []
    for pattern in _STATE_ONLY:
        m = pattern.search(text)
        if m:
            found = m.group(1)
            state = STATES.get(found, found.title())
            if state != who["state"]:
                out.append(f"other_state: {state}")
                break
    # A posting page's employment type, when there is one, settles part time.
    employment = job.get("employment") or ""
    part_time = _PART_TIME.search(employment) if employment else _PART_TIME.search(_EITHER_TIME.sub("", text))
    if part_time and not who["part_time_ok"]:
        out.append("part_time")
    if _FREELANCE.search(text) and not who["freelance_ok"]:
        out.append("freelance")
    level_one = _LEVEL_ONE.search(title) and not re.search(r"\b(senior|sr\.?)\b", title, re.I)
    if who["senior"] and (_JUNIOR.search(title) or level_one):
        out.append("junior")
    if _CLEARANCE.search(text):
        out.append("clearance")
    return out
