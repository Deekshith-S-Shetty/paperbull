import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class ActionKind(StrEnum):
    SPLIT = "split"
    BONUS = "bonus"
    DIVIDEND = "dividend"
    OTHER = "other"


@dataclass(frozen=True)
class ParsedAction:
    kind: ActionKind
    price_factor: Decimal | None
    dividend_amount: Decimal | None


_BONUS = re.compile(r"\bBonus\s+(\d+)\s*:\s*(\d+)\b", re.IGNORECASE)
_SPLIT = re.compile(
    r"From\s+R[se]\.?\s*(\d+(?:\.\d+)?)\s*/?-?\s*Per\s+Share\s+To\s+R[se]\.?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_DIVIDEND = re.compile(r"Dividend\s*-?\s*R[se]\.?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_NOT_A_SPLIT = re.compile(r"reduction\s+of\s+capital|capital\s+reduction|buy\s*back", re.IGNORECASE)


def parse_subject(subject: str) -> ParsedAction:
    if "ncrps" in subject.lower():
        return ParsedAction(ActionKind.OTHER, None, None)
    if _NOT_A_SPLIT.search(subject):
        return ParsedAction(ActionKind.OTHER, None, None)
    if bonus := _BONUS.search(subject):
        new, held = Decimal(bonus.group(1)), Decimal(bonus.group(2))
        return ParsedAction(ActionKind.BONUS, held / (new + held), None)
    if split := _SPLIT.search(subject):
        old, new = Decimal(split.group(1)), Decimal(split.group(2))
        return ParsedAction(ActionKind.SPLIT, new / old, None)
    amounts = [Decimal(value) for value in _DIVIDEND.findall(subject)]
    if amounts:
        return ParsedAction(ActionKind.DIVIDEND, None, sum(amounts, Decimal(0)))
    return ParsedAction(ActionKind.OTHER, None, None)
