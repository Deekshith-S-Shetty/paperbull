"""The rolling 756-observation mid-rank percentile (Ruling R-B, Task 4).

Expected values are hand-computed literals, never read back from
`percentiles.py`, per `.claude/skills/paperbull/references/test-discipline.md`.
`756` is restated as a literal everywhere a test's correctness depends on
the *default* window -- importing `PERCENTILE_WINDOW` would make a test
blind to a change in that constant (catalogue B).
"""

from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from paperbull.sentiment.mood.percentiles import rolling_percentiles

_VALUE_SCALE = Decimal("0.0001")
_value_or_none = st.one_of(
    st.none(),
    st.decimals(
        min_value=Decimal("-1000"),
        max_value=Decimal("1000"),
        places=4,
        allow_nan=False,
        allow_infinity=False,
    ),
)


def test_mid_rank_of_a_tied_middle_value() -> None:
    # Hand-computed: window [1, 2, 2], ranking the second 2 (index 2, the
    # first point at which the window of 3 is full). less = 1 (the value
    # 1), equal = 2 (both 2s, including itself). pct = (1 + 1)/3 =
    # 0.666667. The sabotaged "count(x <= xt)/n" formula would instead
    # count the 1 and both 2s as "<=" and give 3/3 = 1.0 -- a different,
    # specific, wrong number, not merely "a number that happens to differ".
    values = [Decimal("1"), Decimal("2"), Decimal("2"), Decimal("3")]
    out = rolling_percentiles(values, window=3)
    assert out[2] == Decimal("0.666667")


@given(
    values=st.lists(_value_or_none, min_size=0, max_size=25),
    window=st.integers(min_value=1, max_value=8),
)
@settings(max_examples=200)
def test_percentile_symmetry(values: list[Decimal | None], window: int) -> None:
    """pct(-x)_t == 1 - pct(x)_t for every t (Ruling R-C's sign flip depends

    on this holding exactly, not approximately).
    """
    negated = [None if v is None else -v for v in values]
    out = rolling_percentiles(values, window=window)
    out_negated = rolling_percentiles(negated, window=window)
    assert len(out) == len(out_negated)
    for original, flipped in zip(out, out_negated, strict=True):
        if original is None:
            assert flipped is None
        else:
            assert flipped is not None
            assert flipped == Decimal("1") - original


@given(
    values=st.lists(_value_or_none, min_size=1, max_size=25),
    window=st.integers(min_value=1, max_value=8),
)
@settings(max_examples=200)
def test_percentile_is_point_in_time(values: list[Decimal | None], window: int) -> None:
    """Truncating the series after t must not change t's percentile --

    ranking against data t has not yet seen is exactly the look-ahead this
    engine must never commit.
    """
    full = rolling_percentiles(values, window=window)
    for k in range(len(values)):
        truncated = rolling_percentiles(values[: k + 1], window=window)
        assert truncated[k] == full[k]


def test_warm_up_straddle_755_vs_756() -> None:
    # 756 is restated as a literal: this test exercises the DEFAULT window
    # (no `window=` kwarg), so it is sensitive to PERCENTILE_WINDOW itself,
    # not merely to an explicit parameter.
    almost = [Decimal(i) for i in range(755)]
    assert rolling_percentiles(almost)[-1] is None

    enough = [Decimal(i) for i in range(756)]
    out = rolling_percentiles(enough)
    assert out[-1] is not None
    # Hand-computed: ranking the max (755) against all 756 distinct
    # ascending values 0..755. less = 755, equal = 1 (itself).
    # pct = (755 + 0.5) / 756 = 755.5 / 756 = 0.9993386...
    assert out[-1] == Decimal("0.999339")


def test_the_window_drops_its_oldest_point() -> None:
    """A 757-point ascending fixture, ranked with the DEFAULT window.

    At the last point (the 757th, value 756), the correct 756-window
    excludes only the very first point (value 0) -- the "757th-back"
    observation. A window that is one too wide (757, i.e. "forgot to
    drop") would include it; a window that is one too narrow (755, the
    sabotage's literal mutation) would additionally exclude the second
    point (value 1) too. Both wrong window sizes change the rank of the
    last point, which is exactly why this single fixture also witnesses
    the `756 -> 755` sabotage, without relying on an explicit `window=`
    kwarg.
    """
    values = [Decimal(i) for i in range(757)]
    out = rolling_percentiles(values)
    # Hand-computed: the correct window is values[1:757] (756 values,
    # 1..756). less = 755 (values 1..755), equal = 1 (756 itself).
    # pct = (755 + 0.5) / 756 = 755.5 / 756 = 0.9993386...
    assert out[-1] == Decimal("0.999339")


def test_a_missing_value_produces_no_percentile_and_is_never_in_the_window() -> None:
    values: list[Decimal | None] = (
        [Decimal(i) for i in range(5)] + [None] + [Decimal(i) for i in range(5, 9)]
    )
    out = rolling_percentiles(values, window=9)
    assert out[5] is None  # the missing value itself
    # Only 9 non-missing observations exist in a list of 10; the window
    # needs 9, so the first point at which it is reached is the very last
    # one (index 9), not index 8 (which would be the case if the missing
    # slot still "counted" towards the window).
    assert out[8] is None
    assert out[9] is not None
