from dataclasses import dataclass, field
from typing import Optional

STATUS_SWEPT = "swept"
STATUS_PENDING = "pending"
STATUS_UNSWEEPABLE = "unsweepable"
STATUS_DRY_RUN = "dry_run"
STATUS_ERROR = "error"
STATUS_EMPTY = "empty"


@dataclass
class SweepResult:
    chain: str
    asset: str
    symbol: str
    decimals: int
    address: str
    amount_raw: int = 0
    status: str = STATUS_EMPTY
    txid: str = ""
    detail: str = ""

    def format_amount(self) -> str:
        if self.decimals == 0:
            return str(self.amount_raw)
        s = str(abs(self.amount_raw)).rjust(self.decimals + 1, "0")
        whole, frac = s[:-self.decimals], s[-self.decimals:].rstrip("0")
        sign = "-" if self.amount_raw < 0 else ""
        return f"{sign}{whole}.{frac}" if frac else f"{sign}{whole}"

    def as_dict(self):
        return {
            "chain": self.chain,
            "asset": self.asset,
            "symbol": self.symbol,
            "decimals": self.decimals,
            "address": self.address,
            "amount_raw": str(self.amount_raw),
            "amount": self.format_amount(),
            "status": self.status,
            "txid": self.txid,
            "detail": self.detail,
        }


@dataclass
class TxRecord:
    chain: str
    asset: str
    symbol: str
    txid: str
    frm: str
    to: str
    amount_raw: int
    status: str
    detail: str = ""
