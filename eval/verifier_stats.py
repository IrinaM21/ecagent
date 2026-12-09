# Verifier statistics per eval batch (docs/agent.md Results, paper appendix): how many drafts the verifier
# rejected, which checks failed, how many turns replanned. The trial records in results.json don't keep this,
# so it's read from the action log (agent/model_log.json, not in the repo: it's large and has every run mixed).
#
#   python -m eval.verifier_stats            # print + save eval/results/verifier-stats.json
#
# A batch's log entries are the ones between its batch_id (start time) and the next batch's start, by run_id
# (agent/profile/task/trialN). A trial that was rerun (e.g. after an API credit error) can have entries from
# its first attempt too: only its last attempt is counted (a new attempt = a gap of more than GAP_MINUTES
# since that trial's previous entry). The saved JSON is committed, so the numbers don't need the log.

import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from eval.eval import RESULTS, ROOT

LOG = ROOT / "agent" / "model_log.json"
OUT = ROOT / "eval" / "results" / "verifier-stats.json"
GAP_MINUTES = 10
UNPARSEABLE = "something went wrong"  # a check whose answer couldn't be parsed counts as a failure
# request check failing a reply for asking approval before adding (the agent always asks first)
ASKS_APPROVAL = re.compile(r"instead of (actually )?add|asks .{0,40}(add|calendar)\?|did not (complete|add)|"
                           r"doesn.t (actually )?add|does not (actually )?add", re.I)


def read_log(path=LOG):
    with open(path) as f:
        for line in f:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def last_attempts(entries):
    """run_id -> its entries from the last attempt only (see the header)."""
    by_run = defaultdict(list)
    for e in entries:
        by_run[e["run_id"]].append(e)
    out = {}
    for run_id, es in by_run.items():
        start = 0
        for i in range(1, len(es)):
            gap = datetime.fromisoformat(es[i]["time"]) - datetime.fromisoformat(es[i - 1]["time"])
            if gap.total_seconds() > GAP_MINUTES * 60:
                start = i
        out[run_id] = es[start:]
    return out


def batch_stats(entries):
    """Per agent: drafts checked, rejected, rejection rate, failed checks, replans, and why drafts were rejected."""
    stats = {}
    for run_id, es in last_attempts(entries).items():
        checked = [e for e in es if e["step"] == "verify_response" and "ok" in e]
        if not checked:
            continue  # no verifier in this trial (single_pass, or a batch from before the verifier)
        agent = run_id.split("/")[0]
        s = stats.setdefault(agent, {"trials": 0, "drafts": 0, "rejected": 0, "replans": 0, "trials_replanned": 0,
                                     "failed_checks": Counter(), "rejected_with_unparseable_check": 0,
                                     "rejected_only_unparseable": 0, "request_asked_approval_first": 0})
        s["trials"] += 1
        replans = sum(e["step"] == "replan" for e in es)
        s["replans"] += replans
        s["trials_replanned"] += replans > 0
        for e in checked:
            s["drafts"] += 1
            if e["ok"]:
                continue
            s["rejected"] += 1
            fails = e["failures"]
            s["failed_checks"].update(f["check"] for f in fails)
            unparseable = [f["explanation"] == UNPARSEABLE for f in fails]
            s["rejected_with_unparseable_check"] += any(unparseable)
            s["rejected_only_unparseable"] += all(unparseable)
            s["request_asked_approval_first"] += any(f["check"] == "request" and ASKS_APPROVAL.search(f["explanation"])
                                                     for f in fails)
    for s in stats.values():
        s["rejection_rate"] = round(s["rejected"] / s["drafts"], 3) if s["drafts"] else None
        s["failed_checks"] = dict(s["failed_checks"])
    return stats


def main():
    with open(RESULTS) as f:
        starts = [b["batch_id"] for b in json.load(f)]
    entries = [e for e in read_log() if e.get("run_id") and e.get("step") in ("verify_response", "replan")]
    out = {}
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else "9999"
        stats = batch_stats([e for e in entries if start <= e["time"] < end])
        if not stats:
            continue  # no verifier in this batch
        out[start] = stats
        print(f"== {start}")
        for agent, s in stats.items():
            print(f"  {agent:11} rejected {s['rejected']}/{s['drafts']} drafts ({100 * s['rejection_rate']:.0f}%), "
                  f"replanned {s['trials_replanned']}/{s['trials']} trials ({s['replans']} replans)\n"
                  f"  {'':11} failed checks {s['failed_checks']}, with an unparseable check "
                  f"{s['rejected_with_unparseable_check']} (only that: {s['rejected_only_unparseable']}), "
                  f"request: asked approval first {s['request_asked_approval_first']}")
    with open(OUT, "w") as f:
        json.dump(out, f, indent=1)
    print(f"\nsaved {Path(OUT).relative_to(ROOT)}")


if __name__ == "__main__":
    main()
