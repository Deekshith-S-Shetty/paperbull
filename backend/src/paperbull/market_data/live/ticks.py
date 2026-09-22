from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

Mode = Literal["live", "delayed"]


@dataclass(frozen=True)
class Tick:
    upstox_key: str
    last_price: Decimal
    close_price: Decimal | None
    volume: int | None
    ts: datetime
    source: str
