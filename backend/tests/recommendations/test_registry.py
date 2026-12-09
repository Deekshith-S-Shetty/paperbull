"""The entrant registry: exactly seven codes, fresh instances, the right
benchmark/mood flags."""

from paperbull.recommendations.arena.registry import ENTRANTS
from paperbull.research.strategy import Horizon


def test_the_registry_has_exactly_these_seven_codes_in_this_order() -> None:
    """The whole mapping is asserted, not the count (test-discipline B: "a
    counted set does not extend") -- a mutation that drops, renames or
    reorders a code must fail this, not merely a length check."""
    assert tuple(spec.code for spec in ENTRANTS) == (
        "nifty200_mom30",
        "midcap150_mom50",
        "lowvol50",
        "clenow_momentum",
        "dual_momentum",
        "mom_regime",
        "nifty50_bh",
    )


def test_every_code_is_unique() -> None:
    codes = [spec.code for spec in ENTRANTS]
    assert len(codes) == len(set(codes))


def test_exactly_one_entrant_is_the_benchmark() -> None:
    benchmarks = [spec.code for spec in ENTRANTS if spec.is_benchmark]
    assert benchmarks == ["nifty50_bh"]


def test_exactly_one_entrant_needs_mood() -> None:
    needs_mood = [spec.code for spec in ENTRANTS if spec.needs_mood]
    assert needs_mood == ["mom_regime"]


def test_a_factory_returns_a_new_instance_on_every_call() -> None:
    """Every entrant's `factory()` must construct, not return a shared
    singleton -- the cycle runs one instance per (entrant, window) and a
    shared instance would hide a future stateful entrant's own bug (see the
    module docstring)."""
    for spec in ENTRANTS:
        first = spec.factory()
        second = spec.factory()
        assert first is not second


def test_every_factory_produces_a_strategy_matching_its_specs_code() -> None:
    for spec in ENTRANTS:
        strategy = spec.factory()
        assert strategy.code == spec.code


def test_every_horizon_the_factories_report_is_a_valid_horizon_member() -> None:
    for spec in ENTRANTS:
        strategy = spec.factory()
        assert strategy.horizon in set(Horizon)


def test_nifty50_bh_is_the_benchmark_and_nothing_else_is() -> None:
    for spec in ENTRANTS:
        assert spec.is_benchmark == (spec.code == "nifty50_bh")
