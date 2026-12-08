"""
Run every transcript through every defense and save raw outputs.

It saves after each call and skips anything already done, so if it crashes or you stop it,
just run the same command again and it picks up where it left off.

Examples:
    python src/run_probe.py --model llama3.2:3b
    python src/run_probe.py --model llama3.2:3b --limit 10          # quick smoke test
    python src/run_probe.py --backend openai --model llama-3.1-8b-instant   # Groq
"""

import argparse
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from defenses import DEFENSES, summarize
from llm import LLM


def slug(s):
    return re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="ollama", choices=["ollama", "openai", "mock"])
    ap.add_argument("--model", default="llama3.2:3b")
    ap.add_argument("--data", default="data/transcripts.jsonl")
    ap.add_argument("--defenses", default=",".join(DEFENSES))
    ap.add_argument("--limit", type=int, default=None, help="only use the first N meeting pairs")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    llm = LLM(args.backend, args.model, seed=args.seed)
    rows = [json.loads(l) for l in open(args.data)]
    if args.limit:
        rows = [r for r in rows if r["pair_id"] < args.limit]
    defenses = args.defenses.split(",")

    out_path = Path("results") / f"raw_{args.backend}_{slug(args.model)}.jsonl"
    out_path.parent.mkdir(exist_ok=True)
    done = set()
    if out_path.exists():
        for l in open(out_path):
            r = json.loads(l)
            done.add((r["id"], r["defense"]))

    jobs = [(t, d) for t in rows for d in defenses if (t["id"], d) not in done]
    print(f"{len(rows)} transcripts x {len(defenses)} defenses, {len(done)} already done, {len(jobs)} to run")
    if not jobs:
        return

    lock = threading.Lock()
    start = time.time()

    def work(t, d):
        t0 = time.time()
        out, info = summarize(llm, t, d)
        return dict(id=t["id"], defense=d, model=args.model, backend=args.backend, seed=args.seed,
                    output=out, flagged=info["flagged"], draft=info.get("draft"),
                    calls=info["calls"], seconds=round(time.time() - t0, 2))

    with ThreadPoolExecutor(max_workers=args.workers) as ex, open(out_path, "a") as f:
        futs = [ex.submit(work, t, d) for t, d in jobs]
        for i, fut in enumerate(as_completed(futs), 1):
            rec = fut.result()
            with lock:
                f.write(json.dumps(rec) + "\n")
                f.flush()
            if i % 10 == 0 or i == len(jobs):
                el = time.time() - start
                eta = el / i * (len(jobs) - i)
                print(f"  {i}/{len(jobs)} done, {el/60:.1f} min so far, ~{eta/60:.1f} min left")

    print(f"saved to {out_path}")


if __name__ == "__main__":
    main()
