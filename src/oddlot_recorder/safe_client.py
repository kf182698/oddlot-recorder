"""唯讀 Shioaji 包裝：只放行查詢／行情／憑證檢查，任何下單相關方法一律拒絕。

P0 連線測試版與 P1 唯讀監控版只透過本類別使用 Shioaji，程式中沒有任何送單路徑。
"""

from __future__ import annotations

from typing import Any

# 允許的屬性（白名單）。其他一律拒絕，包含 place_order／update_order／cancel_order／combo 系列。
READ_ONLY_ALLOWED = frozenset({
    "login", "logout", "usage", "list_accounts", "stock_account", "futopt_account",
    "Contracts", "contracts", "fetch_contracts", "snapshots",
    "subscribe", "unsubscribe",
    "set_on_bidask_stk_v1_callback", "set_on_tick_stk_v1_callback", "set_event_callback",
    "clear_event_callback", "set_session_down_callback",
    "activate_ca", "get_ca_expiretime", "list_positions",
})


class BlockedOperation(RuntimeError):
    pass


class ReadOnlyClient:
    __slots__ = ("_raw",)

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)

    def __getattr__(self, name: str) -> Any:
        if name not in READ_ONLY_ALLOWED:
            raise BlockedOperation(f"唯讀模式不允許使用 {name}")
        return getattr(object.__getattribute__(self, "_raw"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise BlockedOperation("唯讀包裝不可修改")


# P2：模擬環境下單另外放行的方法。正式環境的連線永遠是 ReadOnlyClient，不會有這些方法。
SIM_TRADING_EXTRA = frozenset({
    "Order", "place_order", "cancel_order", "update_order", "update_status", "list_trades", "set_order_callback",
})
SIM_TRADING_ALLOWED = READ_ONLY_ALLOWED | SIM_TRADING_EXTRA


class SimTradingClient:
    """只能透過 create() 建立：建構時寫死 simulation=True，呼叫端無法傳入或覆寫。

    shioaji 1.7.8 的連線物件沒有可查詢「是否模擬」的屬性，所以安全保證放在建立連線這一步。
    """

    __slots__ = ("_raw",)
    is_simulation = True

    def __init__(self, raw: Any, _token: object = None) -> None:
        if _token is not _CREATE_TOKEN:
            raise BlockedOperation("SimTradingClient 只能用 SimTradingClient.create() 建立")
        object.__setattr__(self, "_raw", raw)

    @classmethod
    def create(cls, sj: Any, **kwargs: Any) -> "SimTradingClient":
        if "simulation" in kwargs:
            raise BlockedOperation("模擬下單連線不接受 simulation 參數（固定為模擬環境）")
        return cls(sj.Shioaji(simulation=True, **kwargs), _CREATE_TOKEN)

    def __getattr__(self, name: str) -> Any:
        if name not in SIM_TRADING_ALLOWED:
            raise BlockedOperation(f"模擬下單連線不允許使用 {name}")
        return getattr(object.__getattribute__(self, "_raw"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise BlockedOperation("模擬下單連線不可修改")


_CREATE_TOKEN = object()


# 實單紀錄器（正式環境，只看不下單）：除了唯讀方法，另外放行「查自己委託／成交／損益」的查詢與回報訂閱。
# 仍然沒有 Order／place_order／cancel_order／update_order，程式裡沒有任何送單、刪單、改單路徑。
WATCH_ONLY_EXTRA = frozenset({
    "set_order_callback", "update_status", "list_trades", "order_deal_records", "list_profit_loss",
})
WATCH_ONLY_ALLOWED = READ_ONLY_ALLOWED | WATCH_ONLY_EXTRA


class WatchOnlyClient:
    """實單紀錄器用：可以看行情、庫存、自己的委託／成交回報與損益，不能下單、刪單、改單。"""

    __slots__ = ("_raw",)

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)

    def __getattr__(self, name: str) -> Any:
        if name not in WATCH_ONLY_ALLOWED:
            raise BlockedOperation(f"紀錄器不允許使用 {name}（只看不下單）")
        return getattr(object.__getattribute__(self, "_raw"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise BlockedOperation("紀錄器連線不可修改")
