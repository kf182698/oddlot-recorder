"""手續費、證交稅與損益兩平 tick。金額單位：元（整數，無條件捨去）。

成本假設：手續費 0.1425% × 2.8 折、每筆最低 1 元；ETF 證交稅 0.1%、個股 0.3%。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal

from .market import Kind, tick_up


@dataclass(frozen=True)
class CostParams:
    fee_rate: float = 0.001425
    fee_discount: float = 0.28
    min_fee_odd: int = 1
    min_fee_round: int = 1
    tax_rate_stock: float = 0.003
    tax_rate_etf: float = 0.001
    tax_overrides: dict[str, float] = field(default_factory=dict)


def _floor(d: Decimal) -> int:
    return int(d.to_integral_value(rounding=ROUND_FLOOR))


def notional_yuan(price_cents: int, shares: int) -> Decimal:
    return Decimal(price_cents) * shares / 100


def fee(price_cents: int, shares: int, odd: bool, costs: CostParams) -> int:
    raw = _floor(notional_yuan(price_cents, shares) * Decimal(str(costs.fee_rate)) * Decimal(str(costs.fee_discount)))
    return max(raw, costs.min_fee_odd if odd else costs.min_fee_round)


def tax_rate(code: str, kind: Kind, costs: CostParams) -> float:
    if code in costs.tax_overrides:
        return costs.tax_overrides[code]
    return costs.tax_rate_etf if kind == "etf" else costs.tax_rate_stock


def sell_tax(price_cents: int, shares: int, rate: float) -> int:
    return _floor(notional_yuan(price_cents, shares) * Decimal(str(rate)))


@dataclass(frozen=True)
class CycleEconomics:
    ticks: int
    gross: int
    fees: int
    tax: int

    @property
    def net(self) -> int:
        return self.gross - self.fees - self.tax


def cycle_economics(
    base_price: int,
    ticks: int,
    kind: Kind,
    code: str,
    odd_lot_shares: int,
    costs: CostParams,
    direction: str = "sell_odd_buy_round",
) -> CycleEconomics:
    """以 base_price（較低那一邊）與 +ticks 的較高價，估算一個 1,000 股循環的損益。"""
    high = tick_up(base_price, kind, ticks)
    k = 1000 // odd_lot_shares
    rate = tax_rate(code, kind, costs)
    if direction == "buy_odd_sell_round":
        # 賣整股 1 張 @high，買零股 k 筆 @base
        fees = fee(high, 1000, False, costs) + k * fee(base_price, odd_lot_shares, True, costs)
        tax = sell_tax(high, 1000, rate)
    else:
        # 賣零股 k 筆 @high，買整股 1 張 @base
        fees = k * fee(high, odd_lot_shares, True, costs) + fee(base_price, 1000, False, costs)
        tax = k * sell_tax(high, odd_lot_shares, rate)
    gross = int((high - base_price) * 1000 / 100)
    return CycleEconomics(ticks=ticks, gross=gross, fees=fees, tax=tax)


def breakeven_ticks(
    base_price: int,
    kind: Kind,
    code: str,
    odd_lot_shares: int,
    costs: CostParams,
    direction: str = "sell_odd_buy_round",
    max_ticks: int = 60,
) -> int:
    """淨利 > 0 所需的最少 tick 數；超過 max_ticks 回傳 max_ticks + 1。"""
    for n in range(1, max_ticks + 1):
        if cycle_economics(base_price, n, kind, code, odd_lot_shares, costs, direction).net > 0:
            return n
    return max_ticks + 1
