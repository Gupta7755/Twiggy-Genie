"""Turns evals/results/ into the table in README.md.

    python -m evals.report            print the table and update README.md

Every saved run gets a row, good or bad, and every failure is listed.
"""

import json
import sys
from math import ceil
from pathlib import Path

HERE = Path(__file__).resolve().parent
README = HERE.parent / "README.md"
START, END = "<!-- evals:start -->", "<!-- evals:end -->"

# US dollars for a million tokens, (in, out), from the provider's price page, December 2026.
PRICES = {"gemini-3.5-flash-lite": (0.30, 2.50)}
RUPEES_PER_DOLLAR = 92  # December 2026


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, ceil(len(ordered) * share) - 1)] if ordered else 0


def seconds(values: list[float]) -> str:
    return f"{percentile(values, 0.5) / 1000:.1f} / {percentile(values, 0.95) / 1000:.1f}"


def cost(run: dict) -> str:
    if run["model"] not in PRICES:
        return "price unknown"
    turns = [t for r in run["results"] for t in r["turns"]]
    price_in, price_out = PRICES[run["model"]]
    dollars = sum(t["tokens_in"] * price_in + t["tokens_out"] * price_out for t in turns) / 1e6
    return f"₹{dollars * RUPEES_PER_DOLLAR / run['total']:.2f}"


def row(run: dict) -> str:
    results = run["results"]
    turns = [t for r in results for t in r["turns"]]
    version = run["commit"] + ("+" if run["uncommitted_app_changes"] else "")
    cells = [
        run["started"][:16].replace("T", " "),
        run["note"] or "",
        f"{version} ({run['app_version']})",
        f"**{run['passed']} of {run['total']}**",
        str(sum(len(r["violations"]) for r in results)),
        f"{sum(len(t['tools']) for t in turns) / run['total']:.1f}",
        seconds([t["ms"] for t in turns if t["tokens_in"]]),
        seconds([sum(t["ms"] for t in r["turns"]) for r in results]),
        cost(run),
    ]
    return "| " + " | ".join(cells) + " |"


HEAD = """| Started (UTC) | Run | Commit (code) | Passed | Rule violations | Tool calls | Reply, s (p50 / p95) | Whole chat, s (p50 / p95) | Cost per intent |
|---|---|---|---|---|---|---|---|---|"""


def failures(run: dict) -> list[str]:
    title = f"{run['started'][:16].replace('T', ' ')} {run['note']}".strip()
    return [
        f"- {title}, intent {r['id']} “{r['text']}” ({r['profile']['city']}): {'; '.join(r['reasons'])}"
        for r in run["results"]
        if not r["passed"]
    ]


def build(runs: list[dict]) -> str:
    parts = []
    for cases, title in (("intents", "The 40 dataset intents"), ("hinglish", "Our own cases, mostly Hinglish")):
        chosen = [r for r in runs if r.get("cases", "intents") == cases]
        if chosen:
            models = ", ".join(sorted({r["model"] for r in chosen}))
            parts += [f"**{title}** ({models}, temperature 0)", "", HEAD, *map(row, chosen), ""]
            failed = [line for r in chosen for line in failures(r)]
            parts += ["What failed:" if failed else "Nothing failed.", "", *failed, ""]
    return "\n".join(parts).strip()


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows terminals cannot print ₹ otherwise
    files = sorted((HERE / "results").glob("*.json"))
    if not files:
        sys.exit("No results yet. Run python -m evals.run first.")
    table = build([json.loads(f.read_text(encoding="utf-8")) for f in files])
    print(table)
    readme = README.read_text(encoding="utf-8")
    if START not in readme or END not in readme:
        sys.exit(f"README.md needs the lines {START} and {END}.")
    before, after = readme.split(START)[0], readme.split(END)[1]
    README.write_text(f"{before}{START}\n{table}\n{END}{after}", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
