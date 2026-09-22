from dataclasses import dataclass
from typing import Any

ASM_URL = "https://www.nseindia.com/api/reportASM"
GSM_URL = "https://www.nseindia.com/api/reportGSM"


@dataclass(frozen=True)
class SurveillanceFlag:
    isin: str
    symbol: str
    stage: str


def _flag(row: dict[str, Any], stage: str) -> SurveillanceFlag | None:
    isin = str(row.get("isin") or "").strip()
    if not isin:
        return None
    return SurveillanceFlag(isin, str(row.get("symbol") or "").strip(), stage)


def parse_asm(payload: Any) -> list[SurveillanceFlag]:
    flags: list[SurveillanceFlag] = []
    if not isinstance(payload, dict):
        return flags
    for section in ("longterm", "shortterm"):
        block = payload.get(section) or {}
        for row in block.get("data", []) if isinstance(block, dict) else []:
            indicator = str(row.get("asmSurvIndicator") or "").strip() or "flagged"
            flag = _flag(row, f"ASM {indicator}")
            if flag is not None:
                flags.append(flag)
    return flags


def parse_gsm(payload: Any) -> list[SurveillanceFlag]:
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    flags: list[SurveillanceFlag] = []
    for row in rows if isinstance(rows, list) else []:
        stage = str(row.get("gsmStage") or "").strip() or "flagged"
        flag = _flag(row, f"GSM {stage}")
        if flag is not None:
            flags.append(flag)
    return flags
