"""Normalized tape and integer constant-product paper quotes."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

SOL = 1_000_000_000
BPS = 10_000


def lamports(value):
    try:
        amount = Decimal(str(value)) * SOL
        if not amount.is_finite() or not 0 < amount <= 10**18 or amount != int(amount):
            raise ValueError
        return int(amount)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Укажи положительную сумму SOL с точностью до 9 знаков") from exc


@dataclass(frozen=True, slots=True)
class Event:
    ms: int                     # Local receive time relative to start, never block time.
    kind: str                   # create, buy, sell, complete, gap, end
    mint: str = ""
    slot: int = 0
    sig: str = ""
    index: int = 0              # Several events may share a transaction.
    symbol: str = ""
    user: str = ""
    creator: str = ""
    amount: int = 0             # Lamports, for signed order flow
    vs: int = 0                 # Post-trade virtual SOL, lamports
    vt: int = 0                 # Post-trade virtual token units (raw)
    rs: int = 0                 # Real SOL
    rt: int = 0                 # Real tokens
    chain_ts: int = 0

    def __post_init__(self):
        if self.kind not in ("create", "buy", "sell", "complete", "gap", "end"):
            raise ValueError("Неизвестный тип события")
        for x in (self.ms, self.slot, self.index, self.amount, self.vs, self.vt,
                  self.rs, self.rt, self.chain_ts):
            if type(x) is not int or not 0 <= x < 2**64:
                raise ValueError("Неверное числовое поле события")
        for s in (self.mint, self.sig, self.symbol, self.user, self.creator):
            if not isinstance(s, str) or len(s) > 128 or (s and not s.isprintable()):
                raise ValueError("Некорректная строка в событии")
        if self.kind not in ("gap", "end") and not (self.mint and self.sig):
            raise ValueError("Пропущен mint или signature")
        if self.kind in ("buy", "sell") and not (self.user and self.vs and self.vt and self.amount):
            raise ValueError("Пропущены данные сделки")


@dataclass(frozen=True)
class Rules:
    balance: int = SOL
    size: int = 50_000_000      # All-in curve budget, excluding tx fee
    risk_pct: int = 5           # Allocation cap, NOT a loss guarantee
    max_positions: int = 3
    buyers: int = 3
    min_flow: int = 500_000_000
    window: int = 12_000
    latency: int = 1_000
    ttl: int = 4_000
    fee_bps: int = 125
    slip_bps: int = 20
    max_chase_bps: int = 500
    tx_fee: int = 10_000
    tp: int = 15
    sl: int = 8
    trail: int = 6
    hold: int = 25_000
    stale: int = 5_000

    def __post_init__(self):
        for k, v in vars(self).items():
            if type(v) is not int or v < 0 or (not v and k not in (
                    "latency", "fee_bps", "slip_bps", "tx_fee", "max_chase_bps", "trail")):
                raise ValueError(f"Недопустимое значение {k}")
        if max(self.slip_bps, self.max_chase_bps, self.fee_bps) >= BPS:
            raise ValueError("Ожидалось значение от 0 до 9999 базисных пунктов")
        if max(self.risk_pct, self.sl, self.trail) > 100:
            raise ValueError("Процент выше 100")
        if self.balance <= self.tx_fee or min(self.size, self.balance*self.risk_pct//100) < 2:
            raise ValueError("Слишком маленький баланс или размер сделки")


@dataclass(frozen=True)
class Quote:
    units: int                  # Received tokens on buy, SOL before tx fee on sell
    fee: int                    # SOL curve fee
    haircut: int                # Additional adverse execution in output units


def buy(e: Event, budget: int, cfg: Rules) -> Quote | None:
    # The fee is charged on top of the SOL added to the curve.
    net = budget * BPS // (BPS + cfg.fee_bps)
    gross = e.vt * net // (e.vs + net)
    out = gross * (BPS - cfg.slip_bps) // BPS
    if out <= 0 or gross >= e.rt:
        return None  # No partial fills or synthetic migrations
    return Quote(out, budget - net, gross - out)


def sell(e: Event, tokens: int, cfg: Rules) -> Quote | None:
    gross = e.vs * tokens // (e.vt + tokens)
    if gross > e.rs or not e.rt or not gross:
        return None
    fee = (gross * cfg.fee_bps + BPS - 1) // BPS
    out = (gross - fee) * (BPS - cfg.slip_bps) // BPS
    if out <= 0:
        return None
    return Quote(out, fee, gross - fee - out)
