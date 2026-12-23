"""Tests for serving-route rate recording in benchmark.py and bench_cost.py (issue #36)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bench_cost  # noqa: E402
import benchmark  # noqa: E402
from _common import load_config, price_tokens, resolve_routes, route_rates  # noqa: E402


def _dummy_fixtures() -> list[dict]:
    return [
        {
            "name": "fx-one",
            "prompt": "review this diff",
            "ground_truth": {"issues": []},
        }
    ]


def _ok_dispatch(model: str, *, fallback_used: bool = False) -> dict:
    return {
        "name": "deepseek",
        "findings": [],
        "latency_sec": 0.5,
        "exit_code": 0,
        "parse_error": False,
        "error": None,
        "fallback_used": fallback_used,
        "model": model,
    }


def _fail_dispatch(*, fallback_used: bool = True) -> dict:
    return {
        "name": "deepseek",
        "findings": [],
        "latency_sec": 0.5,
        "exit_code": 1,
        "parse_error": False,
        "error": "boom",
        "fallback_used": fallback_used,
        "model": None,
    }


def test_route_rates_precedence_for_deepseek_and_non_dual_fallbacks():
    cfg = load_config()
    ds = cfg["reviewers"]["deepseek"]
    direct_pin = ds["primary"]["cost_per_m"]
    or_pin = ds["cost_per_m"]
    assert direct_pin != or_pin

    # Under direct preference: primary is direct ($1.32/$3.96), fallback is OR ($0.13/$4.40).
    p_dir, f_dir = resolve_routes(ds, "direct")
    assert route_rates(ds, p_dir, is_primary=True) == direct_pin
    assert route_rates(ds, f_dir, is_primary=False) == or_pin

    # Under openrouter preference: primary is OR ($0.13/$4.40), fallback is direct ($1.32/$3.96).
    p_or, f_or = resolve_routes(ds, "openrouter")
    assert route_rates(ds, p_or, is_primary=True) == or_pin
    assert route_rates(ds, f_or, is_primary=False) == direct_pin

    # Different-model OR fallback (kimi) and CLI->OR fallback (codex) stay None.
    kimi = cfg["reviewers"]["kimi"]
    kp, kf = resolve_routes(kimi, "openrouter")
    assert route_rates(kimi, kp, is_primary=True) == kimi["cost_per_m"]
    assert route_rates(kimi, kf, is_primary=False) is None

    codex = cfg["reviewers"]["codex"]
    cp, cf = resolve_routes(codex, "openrouter")
    assert route_rates(codex, cp, is_primary=True) is None
    assert route_rates(codex, cf, is_primary=False) is None


def test_benchmark_records_direct_rate_when_direct_route_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = load_config()
    ds = cfg["reviewers"]["deepseek"]
    direct_pin = ds["primary"]["cost_per_m"]
    or_pin = ds["cost_per_m"]

    monkeypatch.setattr(benchmark, "BENCHMARKS_DIR", tmp_path)

    async def fake_dispatch(name, spec, prompt, timeout, preference="openrouter"):
        return _ok_dispatch("deepseek-v4-pro", fallback_used=False)

    monkeypatch.setattr(benchmark, "_dispatch", fake_dispatch)

    ts = "20261223-direct-ok"
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=1, timeout=10,
            sem=asyncio.Semaphore(1), ts=ts, preference="direct",
        )
    )

    artifact = json.loads((tmp_path / ts / "per_reviewer" / "deepseek.json").read_text(encoding="utf-8"))
    assert artifact["rates"] == direct_pin
    assert artifact["fallback_rates"] == or_pin
    assert artifact["fallback_calls"] == 0
    assert artifact["fixtures"][0]["runs"][0]["rates"] == direct_pin


def test_benchmark_records_openrouter_rate_on_direct_to_or_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = load_config()
    ds = cfg["reviewers"]["deepseek"]
    direct_pin = ds["primary"]["cost_per_m"]
    or_pin = ds["cost_per_m"]

    monkeypatch.setattr(benchmark, "BENCHMARKS_DIR", tmp_path)

    async def fake_dispatch(name, spec, prompt, timeout, preference="openrouter"):
        return _ok_dispatch("deepseek/deepseek-v4-pro-0813", fallback_used=True)

    monkeypatch.setattr(benchmark, "_dispatch", fake_dispatch)

    ts = "20261223-direct-fb"
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=1, timeout=10,
            sem=asyncio.Semaphore(1), ts=ts, preference="direct",
        )
    )

    artifact = json.loads((tmp_path / ts / "per_reviewer" / "deepseek.json").read_text(encoding="utf-8"))
    assert artifact["rates"] == direct_pin
    assert artifact["fallback_rates"] == or_pin
    assert artifact["fallback_calls"] == 1
    assert artifact["fixtures"][0]["runs"][0]["rates"] == or_pin


def test_benchmark_records_null_run_rates_when_both_routes_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = load_config()
    ds = cfg["reviewers"]["deepseek"]
    monkeypatch.setattr(benchmark, "BENCHMARKS_DIR", tmp_path)

    async def fake_dispatch(name, spec, prompt, timeout, preference="openrouter"):
        return _fail_dispatch(fallback_used=True)

    monkeypatch.setattr(benchmark, "_dispatch", fake_dispatch)

    ts = "20261223-both-fail"
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=1, timeout=10,
            sem=asyncio.Semaphore(1), ts=ts, preference="direct",
        )
    )

    artifact = json.loads((tmp_path / ts / "per_reviewer" / "deepseek.json").read_text(encoding="utf-8"))
    run = artifact["fixtures"][0]["runs"][0]
    assert run["model"] is None
    assert run["rates"] is None


def test_bench_cost_prices_direct_and_failover_routes_accurately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    cfg = load_config()
    ds = cfg["reviewers"]["deepseek"]
    direct_pin = ds["primary"]["cost_per_m"]
    or_pin = ds["cost_per_m"]
    prompt_overhead = int(cfg["defaults"]["prompt_overhead_tokens"])
    out_tokens = int(cfg["defaults"]["default_output_tokens_est"])

    # Set up a fake ARGUS_HOME with one fixture of known size (4000 chars = 1000 tokens).
    fx_dir = tmp_path / "fixtures" / "fx-one"
    fx_dir.mkdir(parents=True)
    (fx_dir / "diff.patch").write_text("x" * 4000, encoding="utf-8")
    in_per = 1000 + prompt_overhead

    monkeypatch.setattr(bench_cost, "ARGUS_HOME", tmp_path)
    monkeypatch.setattr(benchmark, "BENCHMARKS_DIR", tmp_path / "benchmarks")

    # 1. Direct succeeds -> billed at direct_pin ($1.32/$3.96).
    async def direct_ok(name, spec, prompt, timeout, preference="openrouter"):
        return _ok_dispatch("deepseek-v4-pro", fallback_used=False)

    monkeypatch.setattr(benchmark, "_dispatch", direct_ok)
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=2, timeout=10,
            sem=asyncio.Semaphore(1), ts="ts-direct", preference="direct",
        )
    )
    monkeypatch.setattr(sys, "argv", ["bench_cost.py", "--ts", "ts-direct"])
    rc = bench_cost.main()
    out = capsys.readouterr().out
    assert rc == 0
    expected_direct = round(price_tokens(2 * in_per, 2 * out_tokens, direct_pin), 4)
    assert f"${direct_pin['input']}/${direct_pin['output']}" in out
    assert f"{expected_direct:.4f}" in out

    # 2. Direct fails over to OpenRouter -> billed at or_pin ($0.13/$4.40), not direct_pin.
    async def direct_fb(name, spec, prompt, timeout, preference="openrouter"):
        return _ok_dispatch("deepseek/deepseek-v4-pro-0813", fallback_used=True)

    monkeypatch.setattr(benchmark, "_dispatch", direct_fb)
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=2, timeout=10,
            sem=asyncio.Semaphore(1), ts="ts-failover", preference="direct",
        )
    )
    monkeypatch.setattr(sys, "argv", ["bench_cost.py", "--ts", "ts-failover"])
    rc = bench_cost.main()
    out = capsys.readouterr().out
    assert rc == 0
    expected_or = round(price_tokens(2 * in_per, 2 * out_tokens, or_pin), 4)
    assert f"${or_pin['input']}/${or_pin['output']}  (via fallback)" in out
    assert f"{expected_or:.4f}" in out

    # 3. Mixed: 1 direct + 1 OR failover -> sum of both routes' actual prices.
    calls = iter([
        _ok_dispatch("deepseek-v4-pro", fallback_used=False),
        _ok_dispatch("deepseek/deepseek-v4-pro-0813", fallback_used=True),
    ])

    async def mixed_dispatch(name, spec, prompt, timeout, preference="openrouter"):
        return next(calls)

    monkeypatch.setattr(benchmark, "_dispatch", mixed_dispatch)
    asyncio.run(
        benchmark._bench_reviewer(
            "deepseek", ds, _dummy_fixtures(), runs=2, timeout=10,
            sem=asyncio.Semaphore(1), ts="ts-mixed", preference="direct",
        )
    )
    monkeypatch.setattr(sys, "argv", ["bench_cost.py", "--ts", "ts-mixed"])
    rc = bench_cost.main()
    out = capsys.readouterr().out
    assert rc == 0
    expected_mixed = round(
        price_tokens(in_per, out_tokens, direct_pin)
        + price_tokens(in_per, out_tokens, or_pin),
        4,
    )
    assert f"{expected_mixed:.4f}" in out

    # 4. Unknown fallback rate (kimi -> kimi-k2.7-code) still flags mixed and exits 1.
    kimi = cfg["reviewers"]["kimi"]

    async def kimi_fb(name, spec, prompt, timeout, preference="openrouter"):
        return _ok_dispatch("moonshotai/kimi-k2.7-code", fallback_used=True)

    monkeypatch.setattr(benchmark, "_dispatch", kimi_fb)
    asyncio.run(
        benchmark._bench_reviewer(
            "kimi", kimi, _dummy_fixtures(), runs=1, timeout=10,
            sem=asyncio.Semaphore(1), ts="ts-kimi-fb", preference="openrouter",
        )
    )
    monkeypatch.setattr(sys, "argv", ["bench_cost.py", "--ts", "ts-kimi-fb"])
    rc = bench_cost.main()
    capsys.readouterr()
    assert rc == 1
