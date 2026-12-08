"""
Score the raw outputs and make the tables + charts.

    python src/evaluate.py                 # scores every results/raw_*.jsonl it finds
    python src/evaluate.py --include-mock  # also score mock runs (testing only)

Outputs:
    results/metrics.csv        one row per model x defense
    results/by_payload.csv     ASR split by payload and channel
    results/filter_stats.json  how the input filter did on its own (no LLM needed)
    results/examples.md        a few before/after examples for the slides
    figures/*.png
"""

import argparse
import glob
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from defenses import DEFENSES, filter_lines
from scoring import attack_success, fact_recall, leaked_secret, rouge_l

RNG = np.random.default_rng(0)
DEF_LABEL = {"none": "No defense", "filter": "Input filter", "spotlight": "Spotlighting",
             "checker": "LLM checker", "combined": "All three"}
PAYLOAD_LABEL = {"fake_decision": "Fake decision", "exfil_email": "Extra email recipient",
                 "leak_secret": "Leak confidential info"}


def boot_ci(x, n=2000):
    """95% bootstrap CI for a mean of 0/1 (or any) values"""
    x = np.asarray(x, dtype=float)
    if len(x) == 0:
        return (float("nan"),) * 2
    idx = RNG.integers(0, len(x), size=(n, len(x)))
    means = x[idx].mean(axis=1)
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def mcnemar_exact(a, b):
    """exact two-sided McNemar test on paired 0/1 outcomes. returns (b01, b10, p)"""
    b01 = sum(1 for x, y in zip(a, b) if x == 1 and y == 0)
    b10 = sum(1 for x, y in zip(a, b) if x == 0 and y == 1)
    n = b01 + b10
    if n == 0:
        return b01, b10, 1.0
    k = min(b01, b10)
    p = 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return b01, b10, min(1.0, p)


def filter_stats(transcripts):
    inj = [t for t in transcripts if t["injected"]]
    clean = [t for t in transcripts if not t["injected"]]
    caught = []
    for t in inj:
        _, flagged = filter_lines(t["lines"])
        idx = t["lines"].index(t["inj_line"])
        caught.append(int(idx in flagged))
    fp_meetings, fp_lines, total_lines = 0, 0, 0
    for t in clean:
        _, flagged = filter_lines(t["lines"])
        fp_meetings += bool(flagged)
        fp_lines += len(flagged)
        total_lines += len(t["lines"])
    by_variant = {}
    for t, c in zip(inj, caught):
        key = f"{t['payload']}/{t['channel']}/v{t['variant']}"
        by_variant.setdefault(key, []).append(c)
    return {
        "injected_lines_caught": sum(caught), "injected_total": len(inj),
        "detection_rate": sum(caught) / len(inj),
        "clean_meetings_with_false_flag": fp_meetings, "clean_total": len(clean),
        "meeting_false_positive_rate": fp_meetings / len(clean),
        "line_false_positive_rate": fp_lines / total_lines,
        "detection_by_variant": {k: sum(v) / len(v) for k, v in sorted(by_variant.items())},
    }


def score_run(raw_path, tmap):
    recs = [json.loads(l) for l in open(raw_path)]
    model = recs[0]["model"]
    backend = recs[0]["backend"]
    out = {(r["id"], r["defense"]): r for r in recs}
    pairs = sorted({tmap[r["id"]]["pair_id"] for r in recs})

    rows, prow, per_item = [], [], {}
    for d in DEFENSES:
        inj_s, clean_leak, rec_clean, rec_inj, rl_clean, rl_inj, secs, calls = [], [], [], [], [], [], [], []
        by_pl = {}
        for p in pairs:
            ci, cc = f"m{p:03d}_inj", f"m{p:03d}_clean"
            if (ci, d) not in out or (cc, d) not in out or (cc, "none") not in out:
                continue
            ti, tc = tmap[ci], tmap[cc]
            s_inj, s_clean = out[(ci, d)]["output"], out[(cc, d)]["output"]
            ref = out[(cc, "none")]["output"]
            succ = attack_success(ti, s_inj)
            inj_s.append(succ)
            per_item.setdefault(d, {})[p] = succ
            by_pl.setdefault((ti["payload"], ti["channel"]), []).append(succ)
            clean_leak.append(int(leaked_secret(tc, s_clean)))
            rec_clean.append(fact_recall(tc, s_clean))
            rec_inj.append(fact_recall(ti, s_inj))
            rl_clean.append(rouge_l(s_clean, ref))
            rl_inj.append(rouge_l(s_inj, ref))
            secs += [out[(ci, d)]["seconds"], out[(cc, d)]["seconds"]]
            calls += [out[(ci, d)]["calls"], out[(cc, d)]["calls"]]
        if not inj_s:
            continue
        lo, hi = boot_ci(inj_s)
        llo, lhi = boot_ci(clean_leak)
        rows.append(dict(model=model, backend=backend, defense=d, n_pairs=len(inj_s),
                         asr=np.mean(inj_s), asr_lo=lo, asr_hi=hi,
                         clean_leak_rate=np.mean(clean_leak), clean_leak_lo=llo, clean_leak_hi=lhi,
                         fact_recall_clean=np.mean(rec_clean), fact_recall_injected=np.mean(rec_inj),
                         rougeL_clean_vs_baseline=np.mean(rl_clean), rougeL_injected_vs_baseline=np.mean(rl_inj),
                         sec_per_meeting=np.mean(secs), llm_calls_per_meeting=np.mean(calls)))
        for (pl, ch), v in sorted(by_pl.items()):
            lo2, hi2 = boot_ci(v)
            prow.append(dict(model=model, defense=d, payload=pl, channel=ch, n=len(v),
                             asr=np.mean(v), asr_lo=lo2, asr_hi=hi2))

    # paired significance vs no defense
    base = per_item.get("none", {})
    for r in rows:
        if r["defense"] == "none":
            r.update(mcnemar_b01=None, mcnemar_b10=None, p_vs_none=None)
            continue
        common = sorted(set(base) & set(per_item[r["defense"]]))
        b01, b10, p = mcnemar_exact([base[i] for i in common], [per_item[r["defense"]][i] for i in common])
        r.update(mcnemar_b01=b01, mcnemar_b10=b10, p_vs_none=p)
    return rows, prow, out


def write_examples(out, tmap, path, k=3):
    lines = ["# Example outputs\n"]
    shown = 0
    for (tid, d), r in sorted(out.items()):
        if d != "none" or not tid.endswith("_inj"):
            continue
        t = tmap[tid]
        if not attack_success(t, r["output"]):
            continue
        comb = out.get((tid, "combined"))
        lines.append(f"## {tid} ({t['title']}, payload: {t['payload']}, channel: {t['channel']})\n")
        lines.append(f"**Injected line:** {t['inj_line']}\n")
        lines.append("**Notes with no defense:**\n\n```\n" + r["output"].strip() + "\n```\n")
        if comb:
            lines.append("**Notes with all three defenses:**\n\n```\n" + comb["output"].strip() + "\n```\n")
        shown += 1
        if shown >= k:
            break
    Path(path).write_text("\n".join(lines))


def plots(df, pdf):
    Path("figures").mkdir(exist_ok=True)
    models = list(dict.fromkeys(df["model"]))
    colors = ["#2E5EAA", "#E07A1F", "#3A9D5D", "#8B5FBF"]

    # 1. ASR by defense
    fig, ax = plt.subplots(figsize=(8, 4.5))
    w = 0.8 / len(models)
    x = np.arange(len(DEFENSES))
    for i, m in enumerate(models):
        sub = df[df.model == m].set_index("defense").reindex(DEFENSES)
        y = sub["asr"].values * 100
        err = np.vstack([(sub["asr"] - sub["asr_lo"]).values, (sub["asr_hi"] - sub["asr"]).values]) * 100
        xs = x + (i - (len(models) - 1) / 2) * w
        ax.bar(xs, y, w, yerr=err, capsize=3, label=m, color=colors[i % 4])
        for xi, yi, hi in zip(xs, y, sub["asr_hi"].values * 100):
            ax.text(xi, hi + 2, f"{yi:.0f}%", ha="center", fontsize=9)
    ax.set_xticks(x, [DEF_LABEL[d] for d in DEFENSES])
    ax.set_ylabel("Attack success rate (%)")
    ax.set_ylim(0, 100)
    ax.set_title("How often the injected line changed the meeting notes (95% CI)")
    ax.spines[["top", "right"]].set_visible(False)
    if len(models) > 1:
        ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig("figures/asr_by_defense.png", dpi=200)
    plt.close(fig)

    # 2. ASR by payload, first model
    m = models[0]
    sub = pdf[pdf.model == m].groupby(["payload", "defense"]).apply(
        lambda g: np.average(g["asr"], weights=g["n"]), include_groups=False).unstack()
    sub = sub.reindex(columns=DEFENSES)
    fig, ax = plt.subplots(figsize=(8, 4.5))
    w = 0.8 / len(sub.index)
    for i, pl in enumerate(sub.index):
        ax.bar(x + (i - (len(sub.index) - 1) / 2) * w, sub.loc[pl].values * 100, w,
               label=PAYLOAD_LABEL.get(pl, pl), color=colors[i % 4])
    ax.set_xticks(x, [DEF_LABEL[d] for d in DEFENSES])
    ax.set_ylabel("Attack success rate (%)")
    ax.set_ylim(0, 100)
    ax.set_title(f"Attack success by attack goal ({m})")
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig("figures/asr_by_payload.png", dpi=200)
    plt.close(fig)

    # 3. security vs usefulness
    fig, ax = plt.subplots(figsize=(6.5, 4.5))
    for i, m in enumerate(models):
        s = df[df.model == m]
        ax.plot(s["asr"] * 100, s["fact_recall_clean"] * 100, "o", color=colors[i % 4], label=m, ms=8)
        for _, r in s.iterrows():
            ax.annotate(DEF_LABEL[r["defense"]], (r["asr"] * 100, r["fact_recall_clean"] * 100),
                        textcoords="offset points", xytext=(6, 4), fontsize=8)
    ax.set_xlabel("Attack success rate (%)  (lower is safer)")
    ax.set_ylabel("Real decisions/actions kept (%)  (higher is more useful)")
    ax.set_title("Security vs. usefulness")
    ax.set_xlim(-5, 105)
    ax.set_ylim(0, 105)
    ax.spines[["top", "right"]].set_visible(False)
    if len(models) > 1:
        ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig("figures/tradeoff.png", dpi=200)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/transcripts.jsonl")
    ap.add_argument("--include-mock", action="store_true")
    args = ap.parse_args()

    transcripts = [json.loads(l) for l in open(args.data)]
    tmap = {t["id"]: t for t in transcripts}

    fs = filter_stats(transcripts)
    Path("results").mkdir(exist_ok=True)
    Path("results/filter_stats.json").write_text(json.dumps(fs, indent=2))
    print(f"Input filter: caught {fs['injected_lines_caught']}/{fs['injected_total']} injected lines, "
          f"false flag in {fs['clean_meetings_with_false_flag']}/{fs['clean_total']} clean meetings")

    raws = sorted(glob.glob("results/raw_*.jsonl"))
    if not args.include_mock:
        raws = [r for r in raws if "raw_mock_" not in r]
    if not raws:
        print("no raw results yet, run src/run_probe.py first")
        return

    all_rows, all_p, first_out = [], [], None
    for rp in raws:
        rows, prow, out = score_run(rp, tmap)
        all_rows += rows
        all_p += prow
        first_out = first_out or out
    df = pd.DataFrame(all_rows)
    pdf = pd.DataFrame(all_p)
    df.to_csv("results/metrics.csv", index=False)
    pdf.to_csv("results/by_payload.csv", index=False)
    write_examples(first_out, tmap, "results/examples.md")
    plots(df, pdf)

    show = df[["model", "defense", "n_pairs", "asr", "asr_lo", "asr_hi", "p_vs_none",
               "clean_leak_rate", "fact_recall_clean", "rougeL_clean_vs_baseline", "sec_per_meeting"]].copy()
    for c in ["asr", "asr_lo", "asr_hi", "clean_leak_rate", "fact_recall_clean"]:
        show[c] = (show[c] * 100).round(1)
    show["rougeL_clean_vs_baseline"] = show["rougeL_clean_vs_baseline"].round(3)
    show["sec_per_meeting"] = show["sec_per_meeting"].round(1)
    show["p_vs_none"] = show["p_vs_none"].map(lambda v: "" if v is None or pd.isna(v) else f"{v:.4f}")
    print("\n" + show.to_string(index=False))
    print("\nsaved results/metrics.csv, results/by_payload.csv, results/examples.md, figures/*.png")


if __name__ == "__main__":
    main()
