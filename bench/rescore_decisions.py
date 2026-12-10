"""Rescore apply decisions from saved per-job answers: model vs code vs hybrid.

No model runs. For every scoring run in bench/results/scoring/, take each
answer's model decision (model_decision when a comparison step ran, else
decision) and compare it with title_match's code and hybrid decisions
against the labels. Relevant should get Apply or Maybe; not relevant, Do not
apply.

  python3 bench/rescore_decisions.py [--detail]
"""

import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.title_match import decide  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def ok(decision, relevant):
    return (decision in ("Apply", "Maybe")) == relevant


def main():
    detail = "--detail" in sys.argv
    prefs = {}
    print(f"{'fixture':8}{'run':48}{'model':>8}{'code':>8}{'hybrid':>8}")
    for path in sorted(glob.glob(os.path.join(HERE, "results", "scoring", "*", "*.json"))):
        fixture = os.path.basename(os.path.dirname(path))
        if fixture not in prefs:
            meta = json.load(open(os.path.join(HERE, "fixtures", fixture, "meta.json")))
            prefs[fixture] = meta["preferences"]
        run = json.load(open(path))
        tally = {"model": 0, "code": 0, "hybrid": 0}
        n = 0
        # compact is the gold file's path, relative to the repo or in the pod.
        gold = os.path.join(HERE, run["compact"].split("bench/", 1)[1])
        labels = {j["url"]: j.get("relevant") for j in json.load(open(gold))["compact"]}
        for a in run["answers"]:
            rel = (a.get("job") or {}).get("relevant", labels.get(a["url"]))
            if rel not in (True, False):
                continue
            n += 1
            model = a.get("model_decision") or a.get("decision")
            m, code, hybrid = decide(a["title"], prefs[fixture], model)
            tally["model"] += ok(model, rel)
            tally["code"] += ok(code, rel)
            tally["hybrid"] += ok(hybrid, rel)
            if detail:
                print(f"    {str(rel):5} {m:8} model={model:12} code={code:12} {a['title'][:60]}")
        name = os.path.basename(path)[:-5]
        print(f"{fixture:8}{name:48}" + "".join(f"{tally[k]:>5}/{n:<2}" for k in ("model", "code", "hybrid")))


if __name__ == "__main__":
    main()
