"""實單紀錄器（正式環境，只看不下單）：錄下「使用者用自己的下單介面做的零整股交易」與當時的行情。

用途：使用者在另一台電腦用自己的下單介面（例如券商 APP／網頁）實際做零整股套利，本程式在旁邊同時：
1. 登入後查庫存，以庫存裡的股票為錄製標的（之後出現新的成交代號也會自動加入）；
2. 訂閱這些股票的「整股＋盤中零股」五檔與成交，存成壓縮檔；
3. 收集使用者自己的委託與成交：委託回報（回呼）＋ order_deal_records 定時查詢＋庫存變化，三種來源互相補位；
4. 結束時（預設 13:40 自動結束，或按 q＋Enter）查當日已實現損益，產生「回報包」zip：報告、委託成交紀錄、庫存變化、每次成交前後 2 分鐘的五檔、
   每分鐘價差統計。回報包已遮蔽身分證、帳號、金鑰、IP，委託編號只留雜湊（同一筆可以對得起來）。

安全：Shioaji 物件包在 WatchOnlyClient 白名單裡，沒有 Order／place_order／cancel_order／update_order，
程式裡沒有任何送單、刪單、改單的路徑。
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import re
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .analysis import day_analysis, pnl_lines, split_days, ten_minute_lines
from .costs import CostParams, breakeven_ticks
from .market import fmt_price, instrument_kind, ticks_between, to_cents
from .redact import Redactor
from .safe_client import WatchOnlyClient

log = logging.getLogger("oddlot_recorder")

MAX_CODES = 45                   # 每檔 4 路訂閱（整股／零股 × 五檔／成交），45 檔＝180 路，低於單一連線上限
CONTEXT_S = 120                  # 每次委託／成交前後各保留幾秒五檔
RECORDS_EVERY_S = 15.0           # 定時查 order_deal_records
POSITIONS_EVERY_S = 30.0         # 定時查庫存
LOT_LABEL = {"Common": "整股", "IntradayOdd": "盤中零股", "Odd": "盤後零股", "Fixing": "定盤", "BlockTrade": "鉅額"}
OP_LABEL = {"New": "新單", "Cancel": "刪單", "UpdatePrice": "改價", "UpdateQty": "改量", "Reject": "被拒"}


# ------------------------------------------------------------------ 共用小工具
def g(obj: Any, key: str, default: Any = None) -> Any:
    """SDK 物件可能是 dict、OrderEventDict 或一般物件，一律用這個取值。"""
    if obj is None:
        return default
    try:
        if isinstance(obj, dict) or hasattr(obj, "keys"):
            v = obj.get(key, default) if hasattr(obj, "get") else obj[key]
            return default if v is None else v
    except Exception:  # noqa: BLE001
        pass
    v = getattr(obj, key, default)
    return default if v is None else v


def plain(v: Any) -> Any:
    """列舉轉成字串、Decimal 轉成 float，其他保持可 JSON 化。"""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    val = getattr(v, "value", None)
    if isinstance(val, (str, int)):
        return val
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)


def epoch(v: Any) -> float | None:
    """回報的時間可能是秒／毫秒／奈秒的數字，或 datetime；一律轉成 epoch 秒。"""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.timestamp()
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x <= 0:
        return None
    while x > 1e11:           # 毫秒／微秒／奈秒
        x /= 1000.0
    return x


def hms(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3] if ts else ""


class Hasher:
    """委託書號、序號只保留雜湊：同一次錄製內可以對應，但看不出原始號碼。"""

    def __init__(self) -> None:
        self._salt = secrets.token_hex(16)

    def __call__(self, v: Any) -> str:
        s = str(v or "").strip()
        return hashlib.sha256((self._salt + s).encode()).hexdigest()[:10] if s else ""


def normalize_order_event(state: Any, ev: Any, h: Hasher, redact: Redactor) -> dict | None:
    """把委託／成交回報轉成只含交易內容的 dict（不含帳號、身分證、券商代號、自訂欄位）。"""
    name = str(getattr(state, "name", None) or plain(state) or "")
    if name in ("StockOrder", "SORDER"):
        op, od, st, ct = g(ev, "operation"), g(ev, "order"), g(ev, "status"), g(ev, "contract")
        return {"kind": "order", "op": plain(g(op, "op_type", "")), "op_code": plain(g(op, "op_code", "")),
                "op_msg": redact(str(g(op, "op_msg", "") or ""))[:80],
                "code": str(g(ct, "code", "") or ""), "action": plain(g(od, "action", "")),
                "price": plain(g(od, "price", 0)), "qty": plain(g(od, "quantity", 0)),
                "lot": plain(g(od, "order_lot", "")), "price_type": plain(g(od, "price_type", "")),
                "order_type": plain(g(od, "order_type", "")), "cond": plain(g(od, "order_cond", "")),
                "ordno": h(g(od, "ordno")), "seqno": h(g(od, "seqno")),
                "ts": epoch(g(st, "exchange_ts")), "mod_price": plain(g(st, "modified_price", 0)),
                "cancel_qty": plain(g(st, "cancel_quantity", 0)), "order_qty": plain(g(st, "order_quantity", 0)),
                "web_id": str(g(st, "web_id", "") or "")[:8]}
    if name in ("StockDeal", "SDEAL"):
        return {"kind": "deal", "code": str(g(ev, "code", "") or ""), "action": plain(g(ev, "action", "")),
                "price": plain(g(ev, "price", 0)), "qty": plain(g(ev, "quantity", 0)),
                "lot": plain(g(ev, "order_lot", "")), "cond": plain(g(ev, "order_cond", "")),
                "ordno": h(g(ev, "ordno")), "seqno": h(g(ev, "seqno")), "exseq": h(g(ev, "exchange_seq")),
                "ts": epoch(g(ev, "ts")), "web_id": str(g(ev, "web_id", "") or "")[:8]}
    return None          # 期貨／選擇權回報不在範圍內


def event_key(e: dict) -> str:
    keep = ("kind", "op", "code", "action", "price", "qty", "lot", "ordno", "seqno", "exseq", "ts",
            "mod_price", "cancel_qty", "order_qty")
    return json.dumps([e.get(k) for k in keep], ensure_ascii=False, default=str)


# ------------------------------------------------------------------ 行情
@dataclass
class Book:
    bid_p: tuple = ()
    bid_v: tuple = ()
    ask_p: tuple = ()
    ask_v: tuple = ()
    simtrade: bool = False

    @property
    def bid1(self) -> int:
        return self.bid_p[0] if self.bid_p else 0

    @property
    def ask1(self) -> int:
        return self.ask_p[0] if self.ask_p else 0


def _prices(vals: Any) -> tuple:
    return tuple(to_cents(x) for x in list(vals or []) if x is not None and float(x) > 0)


def _vols(vals: Any) -> tuple:
    return tuple(int(x) for x in list(vals or []))


class QuoteLog:
    """全部行情寫進 gzip（每秒 flush；程式當掉也讀得回大部分）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._f = gzip.open(path, "at", encoding="utf-8")
        self._lock = threading.Lock()
        self._last_flush = time.monotonic()
        self.count = 0

    def write(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            if self._f.closed:
                return
            self._f.write(line + "\n")
            self.count += 1
            if time.monotonic() - self._last_flush >= 1.0:
                self._f.flush()
                self._last_flush = time.monotonic()

    def close(self) -> None:
        with self._lock:
            if not self._f.closed:
                self._f.close()

    @staticmethod
    def read(path: Path):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        return
        except (EOFError, OSError):
            return


class MinuteStats:
    """每檔每分鐘：最後一筆五檔、兩個方向的最大價差（tick）與兩平 tick。"""

    def __init__(self, costs: CostParams) -> None:
        self.costs = costs
        self.rows: dict[tuple[str, str], dict] = {}
        self._be: dict[tuple, int] = {}

    def _breakeven(self, code: str, price: int, direction: str) -> int:
        k = (code, price, direction)
        if k not in self._be:
            self._be[k] = breakeven_ticks(price, instrument_kind(code), code, 500, self.costs, direction)
        return self._be[k]

    def update(self, code: str, minute: str, r: Book, o: Book, odd_update: bool) -> None:
        row = self.rows.setdefault((code, minute), {"code": code, "minute": minute, "odd_updates": 0,
                                                    "sobr_max": None, "bosr_max": None})
        if odd_update:
            row["odd_updates"] += 1
        row.update(round_bid1=fmt_price(r.bid1) if r.bid1 else "", round_ask1=fmt_price(r.ask1) if r.ask1 else "",
                   odd_bid1=fmt_price(o.bid1) if o.bid1 else "", odd_ask1=fmt_price(o.ask1) if o.ask1 else "",
                   odd_bid1_shares=o.bid_v[0] if o.bid_v else "", odd_ask1_shares=o.ask_v[0] if o.ask_v else "")
        if r.simtrade or o.simtrade:
            return
        kind = instrument_kind(code)
        if r.ask1 and o.bid1:
            s = ticks_between(r.ask1, o.bid1, kind)
            row["sobr_max"] = s if row["sobr_max"] is None else max(row["sobr_max"], s)
            row["sobr_breakeven"] = self._breakeven(code, r.ask1, "sell_odd_buy_round")
        if r.bid1 and o.ask1:
            s = ticks_between(o.ask1, r.bid1, kind)
            row["bosr_max"] = s if row["bosr_max"] is None else max(row["bosr_max"], s)
            row["bosr_breakeven"] = self._breakeven(code, r.bid1, "buy_odd_sell_round")

    FIELDS = ["code", "minute", "round_bid1", "round_ask1", "odd_bid1", "odd_ask1", "odd_bid1_shares",
              "odd_ask1_shares", "odd_updates", "sobr_max", "sobr_breakeven", "bosr_max", "bosr_breakeven"]

    def csv_text(self) -> str:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=self.FIELDS, extrasaction="ignore")
        w.writeheader()
        for k in sorted(self.rows):
            w.writerow(self.rows[k])
        return buf.getvalue()


# ------------------------------------------------------------------ 服務
@dataclass
class RecorderInputs:
    api_key: str
    secret_key: str
    proxy: str = ""
    vpn: bool = False
    live: bool = True                # 預設正式環境（要錄的是實單）；模擬環境只給開發測試用
    ca_path: str = ""
    ca_passwd: str = ""
    extra_codes: tuple = ()
    max_codes: int = MAX_CODES


class JsonlFile:
    def __init__(self, path: Path, redact: Redactor) -> None:
        self.path, self._redact = path, redact
        self._f = path.open("a", encoding="utf-8")
        self._lock = threading.Lock()

    def __call__(self, rec: dict) -> None:
        line = self._redact(json.dumps(rec, ensure_ascii=False, default=str))
        with self._lock:
            if not self._f.closed:
                self._f.write(line + "\n")
                self._f.flush()

    def close(self) -> None:
        with self._lock:
            self._f.close()


class LiveRecorder:
    def __init__(self, sj: Any, inp: RecorderInputs, out_dir: Path, redact: Redactor,
                 now: Callable[[], datetime] = datetime.now, sleep: Callable[[float], None] = time.sleep,
                 costs: CostParams | None = None) -> None:
        self.sj, self.inp, self.out, self.redact = sj, inp, out_dir, redact
        self._now, self._sleep = now, sleep
        out_dir.mkdir(parents=True, exist_ok=True)
        self.timeline = JsonlFile(out_dir / "timeline.jsonl", redact)
        self.events_f = JsonlFile(out_dir / "user_orders.jsonl", redact)
        self.positions_f = JsonlFile(out_dir / "positions.jsonl", redact)
        self.quotes = QuoteLog(out_dir / "quotes.jsonl.gz")
        self.minutes = MinuteStats(costs or CostParams())
        self.h = Hasher()
        self.api: WatchOnlyClient | None = None
        self.contracts: dict[str, Any] = {}
        self.names: dict[str, str] = {}
        self.books: dict[tuple[str, bool], Book] = {}
        self.quote_counts: dict[tuple[str, bool, str], int] = {}
        self.events: dict[str, dict] = {}        # key → 事件（含 sources）
        self.positions: dict[str, dict] = {}
        self.first_positions: dict[str, dict] | None = None
        self.pnl_rows: list[dict] = []
        self.skipped_codes: list[str] = []
        self.conn_up = False
        self.downs = 0
        self.started = now()
        self._lock = threading.RLock()
        self._poke = threading.Event()
        self._last_records = -1e9
        self._last_positions = -1e9
        self.errors: dict[str, str] = {}
        self.n_ingested = 0

    # ------------------------------------------------------------ 紀錄
    def note(self, level: str, text: str, code: str = "") -> None:
        self.timeline({"t": self._now().strftime("%H:%M:%S"), "level": level, "code": code, "text": self.redact(text)})

    def _err(self, where: str, exc: BaseException) -> None:
        msg = self.redact(f"{type(exc).__name__}: {exc}")[:160]
        if self.errors.get(where) != msg:
            self.errors[where] = msg
            self.note("warn", f"{where} 失敗：{msg}")

    # ------------------------------------------------------------ 連線
    def connect(self) -> None:
        kwargs: dict[str, Any] = {}
        if self.inp.proxy:
            kwargs["proxy"] = self.inp.proxy
        if self.inp.vpn:
            kwargs["vpn"] = True
        api = WatchOnlyClient(self.sj.Shioaji(simulation=not self.inp.live, **kwargs))
        try:      # 一定要在 login 前接管，否則 SDK 會把含身分證與 IP 的事件印到畫面
            api.set_event_callback(self._on_event)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"無法接管連線事件輸出，為避免身分證外洩而停止登入：{type(exc).__name__}") from None
        try:
            api.login(api_key=self.inp.api_key, secret_key=self.inp.secret_key, subscribe_trade=True)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"登入失敗：{self.redact(f'{type(exc).__name__}: {exc}')}") from None
        acct = getattr(api, "stock_account", None)
        if acct is None:
            raise RuntimeError("登入成功但找不到證券帳戶")
        self.redact.add(getattr(acct, "person_id", None), getattr(acct, "account_id", None),
                        getattr(acct, "broker_id", None) and f"{getattr(acct, 'broker_id')}-{getattr(acct, 'account_id', '')}")
        try:
            api.set_session_down_callback(self._on_down)
        except Exception as exc:  # noqa: BLE001
            self._err("註冊斷線回呼", exc)
        if self.inp.live and self.inp.ca_path:
            try:
                ok = api.activate_ca(ca_path=self.inp.ca_path, ca_passwd=self.inp.ca_passwd,
                                     person_id=getattr(acct, "person_id", None))
                self.note("ok" if ok else "warn", "憑證啟用成功" if ok else "憑證啟用回傳 False（庫存／回報可能查不到）")
            except Exception as exc:  # noqa: BLE001
                self._err("憑證啟用", exc)
        try:
            api.set_order_callback(self._on_order)
        except Exception as exc:  # noqa: BLE001
            self._err("註冊委託回報", exc)
        api.set_on_bidask_stk_v1_callback(self._on_bidask)
        api.set_on_tick_stk_v1_callback(self._on_tick)
        with self._lock:
            self.api = api
            self.conn_up = True
            old = list(self.contracts)
            self.contracts.clear()
        self.note("ok", f"已登入{'正式' if self.inp.live else '模擬'}環境（只看不下單）")
        self.poll_positions()
        self.add_codes(old + list(self.inp.extra_codes))
        self.poll_records()

    def close(self) -> None:
        with self._lock:
            api, self.api = self.api, None
            self.conn_up = False
        if api is None:
            return
        for code, c in list(self.contracts.items()):
            for odd in (False, True):
                for qt in (self.sj.QuoteType.BidAsk, self.sj.QuoteType.Tick):
                    try:
                        api.unsubscribe(c, quote_type=qt, intraday_odd=odd, version=self.sj.QuoteVersion.v1)
                    except Exception:  # noqa: BLE001
                        pass
        try:
            api.logout()
        except Exception:  # noqa: BLE001
            pass

    def _on_event(self, *args: Any) -> None:
        try:
            resp, code = (args[0] if args else None), (args[1] if len(args) > 1 else None)
            event = args[3] if len(args) > 3 else ""
            self.note("info", f"連線事件：{self.redact(str(event))}（{resp}/{code}）")
        except Exception:  # noqa: BLE001
            pass

    def _on_down(self, *_a: Any) -> None:
        self.conn_up = False
        self.downs += 1
        self.note("alarm", "連線中斷，稍後自動重新登入")

    # ------------------------------------------------------------ 標的
    def add_codes(self, codes: list[str]) -> None:
        api = self.api
        if api is None:
            return
        for code in codes:
            code = str(code).strip()
            if not code or code in self.contracts or code in self.skipped_codes:
                continue
            if len(self.contracts) >= self.inp.max_codes:
                self.skipped_codes.append(code)
                self.note("warn", f"錄製標的已達上限 {self.inp.max_codes} 檔，{code} 未錄製", code)
                continue
            c = None
            for _ in range(10):
                try:
                    c = api.Contracts.Stocks[code]
                except Exception:  # noqa: BLE001
                    c = None
                if c is not None:
                    break
                self._sleep(1.0)
            if c is None:
                self.skipped_codes.append(code)
                self.note("warn", f"找不到 {code} 的股票合約（可能不是上市櫃股票），未錄製", code)
                continue
            self.contracts[code] = c
            self.names[code] = str(getattr(c, "name", "") or "")
            for odd in (False, True):
                for qt in (self.sj.QuoteType.BidAsk, self.sj.QuoteType.Tick):
                    try:
                        api.subscribe(c, quote_type=qt, intraday_odd=odd, version=self.sj.QuoteVersion.v1)
                    except Exception as exc:  # noqa: BLE001
                        self._err(f"訂閱 {code}", exc)
            self.note("info", f"開始錄製 {code} {self.names[code]}", code)

    # ------------------------------------------------------------ 行情回呼
    def _ts(self, ev: Any) -> float:
        t = epoch(getattr(ev, "datetime", None))
        return t if t else self._now().timestamp()

    def _on_bidask(self, *args: Any) -> None:
        try:
            ev = args[-1]
            code = str(getattr(ev, "code", ""))
            if code not in self.contracts:
                return
            odd = bool(getattr(ev, "intraday_odd", False))
            b = Book(_prices(getattr(ev, "bid_price", [])), _vols(getattr(ev, "bid_volume", [])),
                     _prices(getattr(ev, "ask_price", [])), _vols(getattr(ev, "ask_volume", [])),
                     bool(getattr(ev, "simtrade", False)))
            ts = self._ts(ev)
            with self._lock:
                self.books[(code, odd)] = b
                k = (code, odd, "q")
                self.quote_counts[k] = self.quote_counts.get(k, 0) + 1
                self.minutes.update(code, datetime.fromtimestamp(ts).strftime("%H:%M"),
                                    self.books.get((code, False), Book()), self.books.get((code, True), Book()), odd)
            self.quotes.write({"e": round(ts, 3), "c": code, "o": int(odd), "q": "b", "s": int(b.simtrade),
                               "bp": list(b.bid_p), "bv": list(b.bid_v), "ap": list(b.ask_p), "av": list(b.ask_v)})
        except Exception:  # noqa: BLE001 — SDK 回呼不可拋例外
            log.debug("bidask error", exc_info=True)

    def _on_tick(self, *args: Any) -> None:
        try:
            ev = args[-1]
            code = str(getattr(ev, "code", ""))
            if code not in self.contracts:
                return
            odd = bool(getattr(ev, "intraday_odd", False))
            ts = self._ts(ev)
            with self._lock:
                k = (code, odd, "t")
                self.quote_counts[k] = self.quote_counts.get(k, 0) + 1
            self.quotes.write({"e": round(ts, 3), "c": code, "o": int(odd), "q": "t",
                               "s": int(bool(getattr(ev, "simtrade", False))),
                               "p": to_cents(getattr(ev, "close", 0) or 0), "v": int(getattr(ev, "volume", 0) or 0),
                               "tt": plain(getattr(ev, "tick_type", ""))})
        except Exception:  # noqa: BLE001
            log.debug("tick error", exc_info=True)

    # ------------------------------------------------------------ 使用者自己的委託／成交
    def _market_at(self, code: str) -> dict:
        r, o = self.books.get((code, False), Book()), self.books.get((code, True), Book())
        kind = instrument_kind(code)
        m = {"round_bid1": fmt_price(r.bid1) if r.bid1 else "", "round_ask1": fmt_price(r.ask1) if r.ask1 else "",
             "odd_bid1": fmt_price(o.bid1) if o.bid1 else "", "odd_ask1": fmt_price(o.ask1) if o.ask1 else "",
             # 買一／賣一掛單量（整股＝張、零股＝股）：用來分析排隊位置與吃價時機
             "round_bid1_v": r.bid_v[0] if r.bid_v else 0, "round_ask1_v": r.ask_v[0] if r.ask_v else 0,
             "odd_bid1_v": o.bid_v[0] if o.bid_v else 0, "odd_ask1_v": o.ask_v[0] if o.ask_v else 0}
        if r.ask1 and o.bid1:
            m["sobr_ticks"] = ticks_between(r.ask1, o.bid1, kind)
        if r.bid1 and o.ask1:
            m["bosr_ticks"] = ticks_between(o.ask1, r.bid1, kind)
        return m

    def _ingest(self, state: Any, ev: Any, source: str) -> None:
        e = normalize_order_event(state, ev, self.h, self.redact)
        if e is None:
            return
        key = event_key(e)
        with self._lock:
            old = self.events.get(key)
            if old is not None:
                if source not in old["sources"]:
                    old["sources"].append(source)
                return
            e["sources"] = [source]
            e["recv"] = round(self._now().timestamp(), 3)
            e["market"] = self._market_at(e["code"]) if e["code"] in self.contracts else {}
            self.events[key] = e
        self.events_f(e)
        if e["code"] and e["code"] not in self.contracts:
            self.add_codes([e["code"]])
        self.n_ingested += 1
        if self.n_ingested > 30:          # 時間軸只記前 30 筆，證明收得到；完整明細在 user_orders.jsonl
            return
        lot = LOT_LABEL.get(str(e.get("lot")), str(e.get("lot")))
        side = "買" if e.get("action") == "Buy" else "賣"
        what = "成交" if e["kind"] == "deal" else OP_LABEL.get(str(e.get("op")), str(e.get("op")))
        self.note("order", f"你的{lot}{side} {e['code']} {what} {e.get('qty')} @{e.get('price')}（來源：{source}）", e["code"])

    def _on_order(self, state: Any, msg: Any, *_a: Any) -> None:
        try:
            self._ingest(state, msg, "callback")
        except Exception:  # noqa: BLE001
            log.debug("order callback error", exc_info=True)
        self._poke.set()

    def poll_records(self) -> None:
        api = self.api
        if api is None:
            return
        self._last_records = time.monotonic()
        try:
            recs = api.order_deal_records(api.stock_account)
        except Exception as exc:  # noqa: BLE001
            self._err("查詢委託成交紀錄", exc)
            return
        for item in list(recs or []):
            try:
                state, ev = (item[0], item[1]) if isinstance(item, (tuple, list)) else (g(item, "state"), item)
                self._ingest(state, ev, "records")
            except Exception:  # noqa: BLE001
                log.debug("record parse error", exc_info=True)

    def poll_positions(self) -> None:
        api = self.api
        if api is None:
            return
        self._last_positions = time.monotonic()
        try:
            unit = getattr(self.sj, "Unit", None)
            kw = {"unit": unit.Share} if unit is not None else {}
            rows: dict[str, dict] = {}
            for p in api.list_positions(api.stock_account, **kw):
                code = str(g(p, "code", ""))
                r = rows.setdefault(code, {"quantity": 0, "yd_quantity": 0, "price": 0.0, "cond": ""})
                r["quantity"] += int(g(p, "quantity", 0) or 0)
                r["yd_quantity"] += int(g(p, "yd_quantity", 0) or 0)
                r["price"] = plain(g(p, "price", 0))
                r["cond"] = str(plain(g(p, "cond", "")))
                r["direction"] = str(plain(g(p, "direction", "")))
        except Exception as exc:  # noqa: BLE001
            self._err("查詢庫存", exc)
            return
        now = self._now()
        t, e = now.strftime("%H:%M:%S"), round(now.timestamp(), 3)
        with self._lock:
            if self.first_positions is None:
                self.first_positions = json.loads(json.dumps(rows))
            changed = {c: r for c, r in rows.items() if self.positions.get(c, {}).get("quantity") != r["quantity"]}
            gone = [c for c in self.positions if c not in rows]
            self.positions = rows
        for c, r in changed.items():
            self.positions_f({"t": t, "e": e, "code": c, **r, "market": self._market_at(c) if c in self.contracts else {}})
        for c in gone:
            self.positions_f({"t": t, "e": e, "code": c, "quantity": 0, "yd_quantity": 0})
        new = [c for c in rows if c not in self.contracts]
        if new:     # 庫存裡的股票＝錄製標的；張數多的優先（超過上限時）
            self.add_codes(sorted(new, key=lambda c: -rows[c]["quantity"]))

    def poll_pnl(self) -> None:
        api = self.api
        if api is None:
            return
        d = self._now().strftime("%Y-%m-%d")
        try:
            rows = api.list_profit_loss(api.stock_account, begin_date=d, end_date=d)
        except Exception as exc:  # noqa: BLE001
            self._err("查詢已實現損益", exc)
            return
        self.pnl_rows = [{"code": str(g(r, "code", "")), "quantity": plain(g(r, "quantity", 0)),
                          "price": plain(g(r, "price", 0)), "pnl": plain(g(r, "pnl", 0)),
                          "pr_ratio": plain(g(r, "pr_ratio", 0)), "cond": str(plain(g(r, "cond", ""))),
                          "date": str(g(r, "date", ""))} for r in list(rows or [])]

    # ------------------------------------------------------------ 背景
    def run(self, stop: threading.Event, until: datetime | None = None, tick_s: float = 1.0,
            status: Callable[[str], None] | None = None) -> None:
        last_status, backoff_until = 0.0, 0.0
        while not stop.is_set():
            m = time.monotonic()
            if until is not None and self._now() >= until:
                self.note("info", f"到達自動結束時間 {until:%H:%M}")
                break
            try:
                if not self.conn_up and m >= backoff_until:
                    backoff_until = m + 60
                    self.close()
                    try:
                        self.connect()
                        self.note("ok", "重新登入成功")
                    except Exception as exc:  # noqa: BLE001
                        self._err("重新登入", exc)
                if self.conn_up:
                    if self._poke.is_set() and m - self._last_records >= 2.0:
                        self._poke.clear()
                        self.poll_records()
                    if m - self._last_records >= RECORDS_EVERY_S:
                        self.poll_records()
                    if m - self._last_positions >= POSITIONS_EVERY_S:
                        self.poll_positions()
                if status is not None and m - last_status >= 60:
                    last_status = m
                    status(self.status_line())
            except Exception:  # noqa: BLE001
                log.exception("recorder loop error")
            stop.wait(tick_s)

    def status_line(self) -> str:
        with self._lock:
            deals = sum(1 for e in self.events.values() if e["kind"] == "deal")
            orders = len(self.events) - deals
            return (f"{self._now():%H:%M:%S} {'連線正常' if self.conn_up else '連線中斷'}｜錄製 {len(self.contracts)} 檔｜"
                    f"行情 {self.quotes.count} 筆｜你的委託回報 {orders} 筆、成交 {deals} 筆")

    def finish(self) -> None:
        """結束前最後一次收集：委託成交紀錄、庫存、已實現損益。"""
        if self.api is not None:
            self.poll_records()
            self.poll_positions()
            self.poll_pnl()
        self.close()
        self.quotes.close()
        for f in (self.timeline, self.events_f, self.positions_f):
            f.close()

    # ------------------------------------------------------------ 回報包
    def build_bundle(self, header: list[str], dest: Path | None = None) -> Path:
        return build_bundle(self.out, header, self.redact, summary=self._summary(), dest=dest)

    def _summary(self) -> dict:
        with self._lock:
            return {"live": self.inp.live, "started": self.started.strftime("%Y-%m-%d %H:%M:%S"),
                    "codes": {c: self.names.get(c, "") for c in self.contracts}, "skipped": list(self.skipped_codes),
                    "first_positions": self.first_positions or {}, "last_positions": self.positions,
                    "pnl": self.pnl_rows, "downs": self.downs, "errors": dict(self.errors),
                    "quote_counts": {f"{c}|{'odd' if o else 'round'}|{k}": n for (c, o, k), n in self.quote_counts.items()},
                    "minutes_csv": self.minutes.csv_text()}


# ------------------------------------------------------------------ 回報包（也可以事後用資料夾重建）
def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def _windows(events: list[dict], pad: float) -> dict[str, list[tuple[float, float]]]:
    """每檔股票：使用者委託／成交時間前後 pad 秒，重疊的合併。"""
    per: dict[str, list[tuple[float, float]]] = {}
    for e in events:
        t = e.get("ts") or e.get("recv")
        if e.get("code") and t:
            per.setdefault(e["code"], []).append((t - pad, t + pad))
    for code, ws in per.items():
        ws.sort()
        merged = [ws[0]]
        for a, b in ws[1:]:
            if a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        per[code] = merged
    return per


def report_text(header: list[str], s: dict, events: list[dict], positions: list[dict]) -> str:
    started = str(s.get("started", ""))[:10]
    L = list(header)
    L.append(f"環境：{'正式（實單，只看不下單）' if s.get('live') else '模擬（開發測試用）'}；開始錄製：{s.get('started', '')}")
    codes = s.get("codes", {})
    L.append(f"錄製標的 {len(codes)} 檔：" + "、".join(f"{c} {n}".strip() for c, n in codes.items()))
    if s.get("skipped"):
        L.append("未錄製（超過上限或找不到合約）：" + "、".join(s["skipped"]))
    if s.get("errors"):
        L.append("查詢錯誤：" + "；".join(f"{k}：{v}" for k, v in s["errors"].items()))
    L.append(f"連線中斷 {s.get('downs', 0)} 次；庫存變化紀錄 {len(positions)} 筆")
    days = split_days(events)
    L += ["", "== 摘要 =="]
    if not days:
        L.append("※ 沒有收到任何委託／成交回報。若今天有下單，請另外附上下單介面的成交明細截圖，並以下方庫存變化為準。")
    for d, evs in days.items():
        n_deal = sum(1 for e in evs if e.get("kind") == "deal")
        L.append(f"{d}{'（今天，即時回報＋當下行情）' if d == started else '（前一交易日，登入時查到的紀錄，無行情）'}："
                 f"委託事件 {len(evs) - n_deal}、成交 {n_deal}")
    fp, lp = s.get("first_positions", {}), s.get("last_positions", {})
    allc = set(fp) | set(lp)
    changed = [c for c in sorted(allc) if fp.get(c, {}).get("quantity", 0) != lp.get(c, {}).get("quantity", 0)]
    L += ["", f"== 庫存變化（股；{len(allc)} 檔中 {len(changed)} 檔有變動） =="]
    for c in changed:
        a, b = fp.get(c, {}).get("quantity", 0), lp.get(c, {}).get("quantity", 0)
        L.append(f"{c} {codes.get(c, '')}：開始 {a:,} → 結束 {b:,}（{b - a:+,}）")
    L += ["", "== 當日已實現損益（券商資料，依代號加總） =="] + pnl_lines(s.get("pnl", []))
    for d, evs in days.items():
        L += ["", "=" * 70, f"== {d} 下單模式分析 ==", "=" * 70]
        L += day_analysis(evs, live_today=(d == started))
        L += ["", f"【7】{d} 每 10 分鐘彙總"] + ten_minute_lines(evs)
    L += ["", "本報告與附檔不含金鑰、密碼、身分證字號、帳號、IP；委託書號只保留雜湊。"]
    return "\n".join(L) + "\n"


TZ8 = timezone(timedelta(hours=8))
BUNDLE_FORMAT = "oddlot-record/2"
_DIGIT2LETTER = str.maketrans("0123456789", "ghijklmnop")
# 寄出前自我檢查：看起來像個資的格式（身分證、IP、email、手機、10 碼以上連續數字）
_LOOKS_SENSITIVE = {
    "身分證": re.compile(r"(?<![A-Za-z0-9])[A-Z][1289]\d{8}(?![0-9])"),
    "IP": re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])"),
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    "手機": re.compile(r"(?<!\d)09\d{8}(?!\d)"),
    "長數字": re.compile(r"\d{10,}"),
}


def sensitive_hits(text: str) -> dict[str, int]:
    return {k: n for k, p in _LOOKS_SENSITIVE.items() if (n := len(p.findall(text)))}


def _mask_sensitive(text: str) -> str:
    for p in _LOOKS_SENSITIVE.values():
        text = p.sub("＊", text)
    return text


def _clock(ts: Any) -> str:
    """epoch → 「HH:MM:SS.fff」（台灣時間）；回報包不放 10 位數的 epoch。"""
    try:
        return datetime.fromtimestamp(float(ts), TZ8).strftime("%H:%M:%S.%f")[:12]
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _day_of(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), TZ8).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _token(v: Any) -> str:
    """委託書號／序號的雜湊碼改成全英文字母（避免剛好是 09 開頭的 10 碼數字，被誤認成電話）。"""
    return str(v or "").lower().translate(_DIGIT2LETTER)


def bundle_lines(summary: dict, events: list[dict], positions: list[dict], quotes: list[dict]) -> list[dict]:
    """回報包唯一的資料檔：一行一筆，k＝meta／ev（委託成交）／pos（庫存）／q（前後 2 分鐘行情）／m（每分鐘價差）。
    只放當天的交易內容，不放成本價、已實現損益、程式事件、epoch 與原始雜湊碼。"""
    day = str(summary.get("started", ""))[:10]
    qty = lambda d: {c: int((v or {}).get("quantity", 0) or 0) for c, v in (d or {}).items()}
    rows: list[dict] = [{"k": "meta", "format": BUNDLE_FORMAT, "version": _version(), "date": day,
                         "live": bool(summary.get("live")), "started": str(summary.get("started", ""))[11:],
                         "codes": summary.get("codes", {}), "skipped": summary.get("skipped", []),
                         "first_qty": qty(summary.get("first_positions")), "last_qty": qty(summary.get("last_positions")),
                         "downs": summary.get("downs", 0), "errors": len(summary.get("errors", {}) or {})}]
    for e in events:
        t = e.get("ts") or e.get("recv")
        if day and _day_of(t) != day:                       # 前一交易日的紀錄不放（只留在本機報告）
            continue
        r = {"k": "ev"} | {k: v for k, v in e.items() if k not in ("ts", "recv", "ordno", "seqno", "exseq")}
        r["ts"], r["recv"] = _clock(e.get("ts")), _clock(e.get("recv"))
        for k in ("ordno", "seqno", "exseq"):
            if e.get(k):
                r[k] = _token(e[k])
        rows.append(r)
    for p in positions:
        rows.append({"k": "pos", "t": p.get("t") or _clock(p.get("e")), "code": p.get("code"),
                     "quantity": p.get("quantity", 0), "yd_quantity": p.get("yd_quantity", 0)})
    for q in quotes:
        rows.append({"k": "q", "t": _clock(q.get("e"))} | {k: v for k, v in q.items() if k != "e"})
    for m in csv.DictReader(io.StringIO(summary.get("minutes_csv", "") or "")):
        rows.append({"k": "m"} | dict(m))
    return rows


def _version() -> str:
    try:
        from . import __version__
        return __version__
    except ImportError:          # pragma: no cover
        return "?"


def build_bundle(out: Path, header: list[str], redact: Redactor, summary: dict | None = None,
                 dest: Path | None = None) -> Path:
    """產生回報包：zip 裡只有 1 個資料檔（data_日期.jsonl）。報告（report.txt）只存在本機給自己看，不放進 zip。
    全部內容先過遮蔽，再做「像個資的格式」自我檢查；有命中就遮掉並在畫面提示。"""
    if summary is None:
        p = out / "summary.json"
        summary = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    else:
        (out / "summary.json").write_text(redact(json.dumps(summary, ensure_ascii=False, indent=1)), encoding="utf-8")
    events = _load_jsonl(out / "user_orders.jsonl")
    positions = _load_jsonl(out / "positions.jsonl")
    wins = _windows(events + [{"code": p.get("code"), "recv": p.get("e")} for p in positions], CONTEXT_S)
    quotes = [rec for rec in QuoteLog.read(out / "quotes.jsonl.gz")
              if (ws := wins.get(rec.get("c"))) and any(a <= rec.get("e", 0) <= b for a, b in ws)]
    report = redact(report_text(header, summary, events, positions))
    (out / "report.txt").write_text(report, encoding="utf-8")

    day = str(summary.get("started", ""))[:10].replace("-", "") or datetime.now().strftime("%Y%m%d")
    data = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                   for r in bundle_lines(summary, events, positions, quotes))
    data = redact(data)
    hits = sensitive_hits(data)
    if hits:                                             # 理論上不會發生；發生就遮掉並提示
        log.warning("bundle self-check hits %s", hits)
        data = _mask_sensitive(data)
    (out / "bundle_check.txt").write_text(
        "回報包自我檢查（身分證／IP／email／手機／10 碼以上數字）：" + (f"發現並遮蔽 {hits}" if hits else "沒有發現") + "\n",
        encoding="utf-8")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out / f"OddlotRecord_{stamp}.zip"          # 檔名＝產生日期時間（每天一個，寄回最新那個）
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"data_{day}.jsonl", data)
    if dest is not None:                                # 另存到固定的「回報包」資料夾；報告放子資料夾（自己看，不用寄）
        try:
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / path.name
            target.write_bytes(path.read_bytes())
            rdir = dest / "報告（自己看，不用寄）"
            rdir.mkdir(exist_ok=True)
            (rdir / f"報告_{stamp}.txt").write_text(report, encoding="utf-8")
            return target
        except OSError:
            log.warning("copy bundle to %s failed", dest, exc_info=True)
    return path


def default_until(now: datetime, hhmm: str = "13:40") -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)
