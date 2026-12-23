#!/usr/bin/env python3
"""Compute estimated cost of a benchmark run from per-reviewer JSON + config rates.

Usage:
  bench_cost.py --ts TS

Cost model (rough — we don't track exact tokens per call):
  input_tokens_per_call  ≈ prompt_overhead_tokens + avg_diff_tokens (fixture-weighted)
  output_tokens_per_call = 800 (config default_output_tokens_est)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (
    load_config, estimate_tokens, ARGUS_HOME,
    rates_for, price_tokens,
)


# rates_for lives in _common (issue #22 slice 2). Re-exported above so
# existing `from bench_cost import rates_for` tests keep working.

def _format_rate_label(
    rates: dict,
    fb_rates: dict | None,
    primary_input: int,
    fb_priced_calls: int,
) -> str:
    if fb_priced_calls and fb_rates:
        if primary_input == 0:
            return f"${fb_rates['input']}/${fb_rates['output']}  (via fallback)"
        if fb_rates != rates:
            return (
                f"${rates['input']}/${rates['output']} + "
                f"${fb_rates['input']}/${fb_rates['output']} ({fb_priced_calls} fb)"
            )
    return f"${rates['input']}/${rates['output']}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ts", required=True)
    args = ap.parse_args()

    cfg = load_config()
    d = cfg["defaults"]
    prompt_overhead = int(d["prompt_overhead_tokens"])
    out_tokens = int(d["default_output_tokens_est"])

    # Compute avg input tokens from the actual fixtures
    fixtures_dir = ARGUS_HOME / "fixtures"
    fixture_tokens = {}
    for fdir in fixtures_dir.iterdir():
        if fdir.is_dir():
            diff = fdir / "diff.patch"
            if diff.exists():
                fixture_tokens[fdir.name] = estimate_tokens(diff.read_text(encoding="utf-8", errors="replace")) + prompt_overhead

    per_dir = ARGUS_HOME / "benchmarks" / args.ts / "per_reviewer"
    rows = []
    total = 0.0
    for p in sorted(per_dir.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        name = data.get("reviewer", p.stem)
        # Keep the recorded name for display — this is a historical artifact —
        # but price it through the canonical key.
        fb_rates = data.get("fallback_rates")
        total_calls = 0
        est_input = 0
        est_output = 0
        fb_calls = 0
        fb_priced_calls = 0
        fb_est_input = 0
        fb_est_output = 0
        for fr in data.get("fixtures", []):
            in_per = fixture_tokens.get(fr["fixture"], prompt_overhead + 400)
            runs = fr.get("runs", [])
            total_calls += len(runs)
            # Primary-served calls price at `rates`. Fallback calls price at
            # `fallback_rates` when the artifact recorded a known fallback rate
            # (e.g. direct↔OpenRouter dual route); otherwise they are counted
            # in `fb_calls` so `rates_for` marks the row `mixed` (unpriced).
            for r in runs:
                if r.get("fallback_used"):
                    if fb_rates:
                        fb_priced_calls += 1
                        fb_est_input += in_per
                        fb_est_output += out_tokens
                    else:
                        fb_calls += 1
                else:
                    est_input += in_per
                    est_output += out_tokens

        # Single source for the unpriced fallback count: the same `runs` array
        # that was just priced. The artifact also carries a `fallback_calls`
        # total, but deciding the status from one number and printing another
        # invites the two to drift.
        canonical, rates, status = rates_for(cfg, name, data.get("rates"), fb_calls)
        label = name if canonical == name else f"{name}\u2192{canonical}"

        if rates:
            cost = (
                price_tokens(est_input, est_output, rates)
                + price_tokens(fb_est_input, fb_est_output, fb_rates)
            )
            rate_str = _format_rate_label(rates, fb_rates, est_input, fb_priced_calls)
            rows.append({
                "reviewer": label,
                "calls": total_calls,
                "in_tokens": est_input + fb_est_input,
                "out_tokens": est_output + fb_est_output,
                "cost_usd": round(cost, 4),
                "rate": (rate_str
                         + {"estimated": "  (current rate)",
                            "mixed": f"  ({fb_calls} fallback NOT priced)"}.get(status, "")),
                "estimated": status == "estimated",
                # Priced, but only partly: this row's cost IS in the total,
                # so it is not "excluded" — it is incomplete. Distinct from
                # `unpriced` below, which is genuinely left out.
                "partial": status == "mixed",
            })
            total += cost
        else:
            rows.append({
                "reviewer": label,
                "calls": total_calls,
                "cost_usd": 0.0,
                "note": {
                    "cli-sub": "paid CLI sub (no per-token cost)",
                    "mixed": (f"MIXED billing - {fb_calls} of {total_calls} "
                              "call(s) via fallback, NOT priced"),
                }.get(status, "UNKNOWN reviewer - NOT priced"),
                "unpriced": status in ("unknown", "mixed"),
            })

    rows.sort(key=lambda r: -r.get("cost_usd", 0))

    # Size the text columns from the data instead of a fixed width. A row label
    # can be `recorded->canonical` (e.g. opencode-minimax-m3->opencode-minimax,
    # 36 chars), which blew past the old hard-coded 18 and shoved every later
    # column right by however much it overflowed. Deriving the width means a
    # future alias chain of any length still lines up, and the notes stop being
    # truncated mid-word ("paid CLI sub (").
    # 18 / 15 are the original fixed widths, kept as floors so the common
    # all-canonical table looks exactly as it did before.
    name_w = max(18, *(len(r["reviewer"]) for r in rows)) if rows else 18
    note_w = max(15, *(len(r.get("note") or r.get("rate") or "") for r in rows)) if rows else 15
    ruler = name_w + note_w + 5 + 8 + 8 + 10 + 5  # +5 for the single spaces between columns

    print(f"{'REVIEWER':<{name_w}} {'CALLS':>5} {'IN tok':>8} {'OUT tok':>8} "
          f"{'RATE in/out':<{note_w}} {'COST USD':>10}")
    print("-" * ruler)
    for r in rows:
        calls = r["calls"]
        cost = r["cost_usd"]
        note = r.get("note", "")
        rate = r.get("rate", "")
        intok = r.get("in_tokens", 0)
        outtok = r.get("out_tokens", 0)
        if note:
            print(f"{r['reviewer']:<{name_w}} {calls:>5} {'-':>8} {'-':>8} "
                  f"{note:<{note_w}} {cost:>10.4f}")
        else:
            print(f"{r['reviewer']:<{name_w}} {calls:>5} {intok:>8} {outtok:>8} "
                  f"{rate:<{note_w}} {cost:>10.4f}")
    print("-" * ruler)
    print(f"{'TOTAL':<{name_w}} {'':>5} {'':>8} {'':>8} {'':<{note_w}} {total:>10.4f}")

    partial = [r["reviewer"] for r in rows if r.get("partial")]
    if partial:
        sys.stderr.write(
            "NOTE: partially priced - fallback calls excluded from these rows: "
            f"{', '.join(partial)}\n"
            "      Their primary-served calls ARE in the TOTAL; the fallback "
            "calls are not, so the TOTAL is a LOWER BOUND.\n"
        )

    estimated = [r["reviewer"] for r in rows if r.get("estimated")]
    if estimated:
        # Say plainly that these rows are priced at today's rates rather than
        # the ones the run was billed at. The arithmetic is identical; the
        # claim is not, and a total that silently mixes the two invites being
        # quoted as fact.
        sys.stderr.write(
            "NOTE: no rates recorded in the artifact for: "
            f"{', '.join(estimated)}\n"
            "      Priced at CURRENT registry rates, which may differ from "
            "what the run was billed at\n"
            "      (model pins and prices drift). Treat those rows as "
            "estimates, not actuals.\n"
        )

    unpriced = [r["reviewer"] for r in rows if r.get("unpriced")]
    if unpriced:
        # Never let an unpriceable reviewer vanish into a total that reads as
        # complete: say so, and fail, rather than under-reporting in silence.
        sys.stderr.write(
            "WARNING: could not be priced, excluded from the total: "
            f"{', '.join(unpriced)}\n"
        )

    # ONE rule, and the exit code is the only part of it automation can read:
    # if any spend is missing from the TOTAL, the TOTAL is a lower bound and
    # this run fails. `partial` and `unpriced` differ in how much is missing
    # (some calls vs the whole row) — not in whether anything is, so both
    # belong here. Keying the exit off `unpriced` alone let a partially
    # priced run print "LOWER BOUND" and still exit 0, which is precisely
    # the "complete report" a caller would infer.
    if unpriced or partial:
        sys.stderr.write(
            "The TOTAL above is a LOWER BOUND, not the run cost.\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
