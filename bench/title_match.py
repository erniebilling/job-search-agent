"""Decide Apply / Do not apply from a job title and the user's preferences.

The preferences name target roles in plain words, such as "senior graphic
or brand designer" or "AI writer, or technical writer roles".  A role is a
role noun (designer, writer, ...) and the words in front of it.

match(title, prefs) gives:
  "match"     the title's role noun is a target and every word in front of
              it (seniority aside) appears in the preferences:
              "Senior Graphic Designer", "Technical Writer"
  "conflict"  the role noun is a target but the title names a discipline the
              preferences don't: "Senior Product Designer" for a brand
              designer, "AI Prompt Writer" for a technical writer
  "unknown"   the title's role noun isn't a target: "Knowledge Engineer"
"""

import re

ROLE_NOUNS = {
    "designer", "writer", "author", "editor", "engineer", "developer",
    "scientist", "analyst", "manager", "specialist", "strategist", "advocate",
    "associate", "practitioner", "consultant", "director", "architect",
    "researcher", "illustrator", "artist", "marketer", "trainer",
}
SENIORITY = {
    "senior", "sr", "staff", "lead", "principal", "junior", "jr", "head",
    "chief", "associate", "mid", "level", "i", "ii", "iii", "iv",
}
STOP = {"or", "and", "&", "a", "an", "the", "of", "for", "in", "to", "with"}

_WORD = re.compile(r"[a-z0-9]+(?:/[a-z0-9]+)?")


def _stem(word):
    for suffix in ("ing", "er", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _words(text):
    return _WORD.findall(text.lower())


def targets(prefs):
    """Role nouns the preferences ask for, and every preference word."""
    words = _words(prefs)
    nouns = {_stem(w) for w in words if w.rstrip("s") in ROLE_NOUNS}
    vocab = {_stem(w) for w in words}
    for w in words:
        vocab.update(_stem(p) for p in w.split("/"))
    return nouns, vocab


def match(title, prefs):
    nouns, vocab = targets(prefs)
    # The role is in the title's first part: "Senior Designer, Brand",
    # "Instructional Designer - US", "Technical Writer (contract)".
    head = re.split(r",| [–—-] |\(| \| ", title)[0]
    words = [w for w in _words(head) if w not in STOP]
    idx = [i for i, w in enumerate(words) if w in ROLE_NOUNS]
    if not idx:
        return "unknown"
    noun = words[idx[-1]]
    if _stem(noun) not in nouns:
        return "unknown"
    modifiers = [w for w in words[: idx[-1]] if w not in SENIORITY]
    parts = [p for w in modifiers for p in w.split("/")]
    if all(_stem(p) in vocab for p in parts):
        return "match"
    return "conflict"


def decide(title, prefs, model_decision=None):
    """code: match -> Apply, otherwise Do not apply.
    hybrid: match -> Apply, conflict -> Do not apply, unknown -> the model's."""
    m = match(title, prefs)
    code = "Apply" if m == "match" else "Do not apply"
    if m == "unknown" and model_decision:
        hybrid = model_decision
    else:
        hybrid = code
    return m, code, hybrid
