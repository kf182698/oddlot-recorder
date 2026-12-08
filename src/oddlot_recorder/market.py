"""台股升降單位（tick）與價格換算。價格單位：分（1 元 = 100）。

"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

Kind = Literal["stock", "etf"]

# (上限_不含, tick) — 單位：分
_STOCK_LADDER = ((1_000, 1), (5_000, 5), (10_000, 10), (50_000, 50), (100_000, 100))
_STOCK_TOP = 500
# ETF（受益憑證）：未滿 50 元 0.01、50 元以上 0.05
_ETF_LADDER = ((5_000, 1),)
_ETF_TOP = 5


def instrument_kind(code: str, override: str | None = None) -> Kind:
    """以代號判斷商品類別；台灣 ETF 代號以 00 開頭。可用 override 指定。"""
    if override in ("stock", "etf"):
        return override  # type: ignore[return-value]
    return "etf" if code.startswith("00") else "stock"


def tick_size(price: int, kind: Kind) -> int:
    if price <= 0:
        raise ValueError(f"price must be positive: {price}")
    ladder, top = (_ETF_LADDER, _ETF_TOP) if kind == "etf" else (_STOCK_LADDER, _STOCK_TOP)
    for upper, tick in ladder:
        if price < upper:
            return tick
    return top


def tick_up(price: int, kind: Kind, n: int = 1) -> int:
    for _ in range(n):
        price += tick_size(price, kind)
    return price


def tick_down(price: int, kind: Kind, n: int = 1) -> int:
    for _ in range(n):
        if price <= 1:
            raise ValueError("price would go non-positive")
        price -= tick_size(price - 1, kind)
    return price


def ticks_between(lo: int, hi: int, kind: Kind, cap: int = 200) -> int:
    """hi 比 lo 高幾個 tick（hi < lo 時為負值）。跨級距時逐檔計算。

    若 hi 不在 lo 的跳檔格點上，回傳「至少需要幾檔才 >= hi」的檔數。
    """
    if hi == lo:
        return 0
    if hi < lo:
        return -ticks_between(hi, lo, kind, cap)
    n, p = 0, lo
    while p < hi:
        p = tick_up(p, kind)
        n += 1
        if n >= cap:
            break
    return n


def to_cents(value) -> int:
    """SDK 價格（str/Decimal/float）→ 分。"""
    if value is None or value == "":
        return 0
    d = Decimal(str(value)) * 100
    return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fmt_price(cents: int) -> str:
    return f"{cents / 100:.2f}"
