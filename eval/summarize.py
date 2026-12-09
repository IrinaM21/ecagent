# Results tables + figure for one batch of eval/results/results.json (the numbers in docs/agent.md and the paper).
#
#   python -m eval.summarize                       # newest batch
#   python -m eval.summarize 2026-12-08T04:22:53   # a batch by batch_id (or its index: 0 = oldest, -1 = newest)
#   python -m eval.summarize --list                # batch_ids + descriptions
#   python -m eval.summarize --figure docs/figures/results-by-task.png   # also save the figure (needs matplotlib)
#   python -m eval.summarize --path eval/results/fix-register.json        # another results file
#
# "auto" = automatic checks only: a trial passes if it picked something and every automatic check passes
# (empty picks count as fails until nothing_fits_justified is graded by hand). "final" = Evaluator.trial_pass
# (automatic + manual labels), shown with how many trials are still waiting on manual grading.

import argparse
import json
from collections import Counter, defaultdict

from eval.eval import AGENTS, RESULTS, TASKS

PRICE_IN, PRICE_OUT = 3e-6, 15e-6  # claude-sonnet-4-6, $ per token
DIFFICULTIES = ["easy", "medium", "hard"]
# agent colors for the figure (validated default categorical palette, slots 1-3, fixed order)
COLORS = {"full_agent": "#257de0", "no_compact": "#f47230", "single_pass": "#00b894"}


def load_batch(path, which=None):
    with open(path) as f:
        batches = json.load(f)
    if which is None:
        return batches[-1]
    for b in batches:
        if b["batch_id"] == which:
            return b
    return batches[int(which)]


def auto_pass(t):
    """Automatic checks only (what the 3-trial tables in docs/agent.md report until manual grading is done)."""
    return bool(t["picked"]) and bool(t["auto_grade"]) and t["auto_grade"]["pass"]


_evaluator = None


def action_passes(trials):
    """
    required_actions pass per trial. eval.py only scores them for full_agent (not compared to the baselines),
    so no_compact's trials are re-graded here the same way (same agent code minus the compactor, so it can act).
    """
    global _evaluator
    if _evaluator is None:
        from eval.eval import Evaluator
        _evaluator = Evaluator("summarize", api_key="offline")  # grading only: no API calls
    out = []
    for t in trials:
        g = _evaluator.auto_grade(dict(t, agent="full_agent"))
        if g["action_pass"] is not None:
            out.append(g["action_pass"])
    return out


def pct(n, d):
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "-"


def by_instance(trials):
    """(profile, task) -> [auto pass per trial]."""
    out = defaultdict(list)
    for t in trials:
        out[(t["profile"], t["task"])].append(auto_pass(t))
    return out


def overall(batch, tasks):
    trials = batch["trials"]
    errors = sum(1 for t in trials if t["error"])
    print(f"== {batch['batch_id']}  {len(trials)} trials, {errors} errors\n   {batch['description']}\n")
    rows = []
    for ag in AGENTS:
        tr = [t for t in trials if t["agent"] == ag]
        if not tr:
            continue
        inst = by_instance(tr)
        checks = defaultdict(lambda: [0, 0])  # check -> [passed, applicable]
        for t in tr:
            for name, v in (t["auto_grade"] or {}).get("checks", {}).items():
                if v is not None:
                    checks[name][0] += v
                    checks[name][1] += 1
        acts = action_passes(tr) if ag != "single_pass" else []  # single_pass can't act (no calendar/register)
        not_asked = [t for t in tr if t["task"] != "multi-step"]  # only multi-step asks to register
        tok_in = sum(t["usage"].get("input_tokens", 0) for t in tr)
        tok_out = sum(t["usage"].get("output_tokens", 0) for t in tr)
        rows.append((ag, {
            "trials passed (auto)": pct(sum(map(auto_pass, tr)), len(tr)),
            "pass^3 (auto)": pct(sum(all(v) for v in inst.values()), len(inst)),
            "pass@3 (auto, any trial)": pct(sum(any(v) for v in inst.values()), len(inst)),
            "empty picks": str(sum(1 for t in tr if not t["picked"])),
            "required actions": f"{sum(acts)}/{len(acts)}" if acts else "N/A",
            "matches current interests": "{}/{}".format(*checks["interest"]),
            "avoids dislikes": "{}/{}".format(*checks["no_avoid"]),
            "fits schedule": "{}/{}".format(*checks["fits_schedule"]),
            "unrequested registrations": f"{sum(1 for t in not_asked if t['registered'])}/{len(not_asked)}",
            "tokens per trial": f"{(tok_in + tok_out) / len(tr) / 1000:.1f}k",
            "cost per trial": f"${(tok_in * PRICE_IN + tok_out * PRICE_OUT) / len(tr):.3f}",
            "total cost": f"${tok_in * PRICE_IN + tok_out * PRICE_OUT:.2f}",
        }))
    table([("", [ag for ag, _ in rows])] + [(k, [r[k] for _, r in rows]) for k in rows[0][1]])

    print("\nPer automatic check (passed/applicable):")
    names = sorted({c for t in trials for c in (t["auto_grade"] or {}).get("checks", {})})
    per = {ag: defaultdict(lambda: [0, 0]) for ag, _ in rows}
    for t in trials:
        for name, v in (t["auto_grade"] or {}).get("checks", {}).items():
            if v is not None:
                per[t["agent"]][name][0] += v
                per[t["agent"]][name][1] += 1
    table([("", [ag for ag, _ in rows])] +
          [(n, ["{}/{}".format(*per[ag][n]) if per[ag][n][1] else "-" for ag, _ in rows]) for n in names])

    fails = {ag: Counter(k for t in trials if t["agent"] == ag and t["picked"]
                         for k, v in t["auto_grade"]["checks"].items() if v is False) for ag, _ in rows}
    print("\nMost common failed checks:")
    for ag, c in fails.items():
        print(f"  {ag:12} {dict(c.most_common(5))}")


def breakdown(batch, tasks, key, title):
    """Trials passed (auto) and pass^3 per group (difficulty, task or profile)."""
    trials = batch["trials"]
    groups = sorted({key(t) for t in trials}, key=lambda g: (DIFFICULTIES.index(g) if g in DIFFICULTIES else 9, g))
    print(f"\n{title} (trials passed / pass^3, auto):")
    rows = [("", AGENTS)]
    for g in groups:
        cells = []
        for ag in AGENTS:
            tr = [t for t in trials if t["agent"] == ag and key(t) == g]
            inst = by_instance(tr)
            cells.append(f"{sum(map(auto_pass, tr))}/{len(tr)}  {sum(all(v) for v in inst.values())}/{len(inst)}"
                         if tr else "-")
        rows.append((g, cells))
    table(rows)


def final_report(batch):
    """Evaluator.report: automatic + manual labels (None until manual grading is done)."""
    r = batch.get("report")
    print("\nFinal report (automatic + manual, python -m eval.manual_grading updates it):")
    if not r:
        print("  not saved in this batch")
        return
    # pass^3 here is over decided instances only, so it isn't comparable to the auto numbers until pending is 0
    print(f"  pass^3 (decided instances only): {r['pass^3']}\n  quality: {r['quality']}  "
          f"pending (trials + quality scores): {r['pending']}  pass_overall: {r['pass_overall']}")


def table(rows):
    width = [max(len(str(r[0])) for r in rows)] + \
            [max(len(str(r[1][i])) for r in rows) for i in range(len(rows[0][1]))]
    for label, cells in rows:
        print("  " + str(label).ljust(width[0]) + "  " + "  ".join(str(c).ljust(w) for c, w in zip(cells, width[1:])))


def figure(batch, tasks, out, metric="pass3"):
    """
    Per agent, by difficulty and by task: one PNG for the paper.
    metric "pass3" = % of instances whose every trial passed (auto), the paper's main metric.
    metric "trials" = % of trials passed (auto).
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    trials = batch["trials"]
    k = max(t["trial"] for t in trials)  # trials per instance (3 in the eval)
    task_ids = sorted(tasks, key=lambda t: (DIFFICULTIES.index(tasks[t]["difficulty"]), tasks[t]["paper_task"]))
    panels = [("By difficulty", DIFFICULTIES, lambda t: tasks[t["task"]]["difficulty"]),
              ("By task", task_ids, lambda t: t["task"])]
    fig, axes = plt.subplots(1, 2, figsize=(11, 3.8), gridspec_kw={"width_ratios": [1, 3]})
    width = 0.8 / len(AGENTS)
    for ax, (title, groups, key) in zip(axes, panels):
        n_instances = {g: len(by_instance([t for t in trials if t["agent"] == AGENTS[0] and key(t) == g]))
                       for g in groups}
        for i, ag in enumerate(AGENTS):
            rates = []
            for g in groups:
                tr = [t for t in trials if t["agent"] == ag and key(t) == g]
                if not tr:
                    rates.append(0)
                elif metric == "pass3":
                    inst = by_instance(tr)
                    rates.append(100 * sum(all(v) for v in inst.values()) / len(inst))
                else:
                    rates.append(100 * sum(map(auto_pass, tr)) / len(tr))
            xs = [x + (i - (len(AGENTS) - 1) / 2) * width for x in range(len(groups))]
            ax.bar(xs, rates, width * 0.9, color=COLORS[ag], label=ag, edgecolor="white", linewidth=1)
            for x, r in zip(xs, rates):
                if r == 0:  # a 0% bar has no height: label it so it doesn't read as missing
                    ax.text(x, 1.5, "0", ha="center", va="bottom", fontsize=7, color="#666666")
        ax.set_title(title, fontsize=10, loc="left", color="#191919")
        ax.set_xticks(range(len(groups)))
        # instance count under each group: per-task groups are small (1-5 instances), so a bar is a coarse step
        sep = "\n" if len(groups) <= 3 else " "  # unrotated labels: n on its own line so neighbors don't collide
        ax.set_xticklabels([f"{g}{sep}(n={n_instances[g]})" for g in groups], rotation=0 if len(groups) <= 3 else 35,
                           ha="center" if len(groups) <= 3 else "right", fontsize=8, color="#666666")
        ax.set_ylim(0, 100)
        ax.set_yticks([0, 25, 50, 75, 100])
        ax.tick_params(axis="y", labelsize=8, colors="#666666", length=0)
        ax.tick_params(axis="x", length=0)
        ax.grid(axis="y", color="#e6e6e6", linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color("#cccccc")
    axes[0].set_ylabel(f"pass^{k} (% of instances)" if metric == "pass3" else "trials passed (%)",
                       fontsize=9, color="#666666")
    axes[1].legend(frameon=False, fontsize=8, ncol=3, loc="upper right", bbox_to_anchor=(1, 1.15))
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    print(f"\nsaved {out}")


def main():
    p = argparse.ArgumentParser(description="Tables (and a figure) for one eval batch.")
    p.add_argument("batch", nargs="?", help="batch_id or index (default: newest)")
    p.add_argument("--path", default=RESULTS, help="results file (default: eval/results/results.json)")
    p.add_argument("--figure", help="save the by-difficulty/by-task figure to this PNG")
    p.add_argument("--metric", choices=["pass3", "trials"], default="pass3",
                   help="figure: pass^3 per instance (default) or trials passed")
    p.add_argument("--list", action="store_true", help="list the batches in the file")
    args = p.parse_args()
    if args.list:
        with open(args.path) as f:
            for i, b in enumerate(json.load(f)):
                print(f"{i:3}  {b['batch_id']}  {len(b['trials'])} trials  {b['description'][:90]}")
        return
    with open(TASKS) as f:
        tasks = json.load(f)
    batch = load_batch(args.path, args.batch)
    overall(batch, tasks)
    breakdown(batch, tasks, lambda t: tasks[t["task"]]["difficulty"], "By difficulty")
    breakdown(batch, tasks, lambda t: t["task"], "By task")
    breakdown(batch, tasks, lambda t: t["profile"], "By profile")
    final_report(batch)
    if args.figure:
        figure(batch, tasks, args.figure, args.metric)


if __name__ == "__main__":
    main()
