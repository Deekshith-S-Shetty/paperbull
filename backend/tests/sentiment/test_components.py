"""The closed registry of 17 components (Ruling R-G, Task 4).

The whole tuple of keys is asserted, in order, as a literal -- not a count
and not a set -- per `.claude/skills/paperbull/references/test-discipline.md`
catalogue B ("a counted set does not extend"): `len(set(...)) == 17` would
not notice a dropped key swapped for a duplicate of a surviving one, and an
unordered set comparison would not notice two keys trading places.
"""

from paperbull.sentiment.mood.components import COMPONENTS

_EXPECTED_KEYS = (
    "vix_level",
    "vix_5d",
    "fii_1d",
    "dii_1d",
    "fii_5d",
    "dii_5d",
    "ad_fraction",
    "above_50dma",
    "above_200dma",
    "nh_nl",
    "pcr",
    "nifty_vs_200dma",
    "sp500_1d",
    "nasdaq_1d",
    "usdinr_5d",
    "brent_5d",
    "ust10y_5d",
)


def test_the_registry_is_exactly_the_seventeen_keys_in_order() -> None:
    assert tuple(c.key for c in COMPONENTS) == _EXPECTED_KEYS


def test_there_are_exactly_seventeen_components() -> None:
    # Restates the literal 17 independently of _EXPECTED_KEYS's own length,
    # so a test file edit that silently shortens _EXPECTED_KEYS is also
    # caught.
    assert len(COMPONENTS) == 17


def test_every_component_has_a_non_empty_label() -> None:
    for component in COMPONENTS:
        assert component.label.strip() != ""


def test_keys_are_unique() -> None:
    assert len({c.key for c in COMPONENTS}) == len(COMPONENTS)
