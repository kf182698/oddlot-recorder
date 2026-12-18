"""實單紀錄器：只看不下單、庫存決定錄製標的、三種來源收集委託成交、回報包遮蔽（全部離線，假 SDK）。"""

from __future__ import annotations

import gzip
import json
import threading
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from oddlot_recorder.live_recorder import LiveRecorder, RecorderInputs, default_until, epoch, normalize_order_event, Hasher
from oddlot_recorder.redact import Redactor
from oddlot_recorder.safe_client import BlockedOperation

PERSON = "A123456789"          # 假資料（教科書範例號碼）
ACCOUNT = "9876543"
SECRET = "SECRET-abcdef-123456"
T0 = datetime(2026, 12, 9, 9, 30, 0)


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def now(self) -> datetime:
        return self.t


def ev_order(code="00878", action="Sell", lot="IntradayOdd", price=21.5, qty=500, op="New", ordno="X0001", ts=None):
    return {"operation": {"op_type": op, "op_code": "00", "op_msg": ""},
            "order": {"id": "abc", "seqno": "000123", "ordno": ordno, "account": {"person_id": PERSON,
                      "account_id": ACCOUNT, "broker_id": "9A95"}, "action": action, "price": price,
                      "quantity": qty, "order_type": "ROD", "price_type": "LMT", "order_cond": "Cash",
                      "order_lot": lot, "custom_field": "zz"},
            "status": {"id": "abc", "exchange_ts": ts or T0.timestamp(), "modified_price": 0, "cancel_quantity": 0,
                       "order_quantity": qty, "web_id": "137"},
            "contract": {"security_type": "STK", "exchange": "TSE", "code": code, "name": ""}}


def ev_deal(code="00878", action="Sell", lot="IntradayOdd", price=21.5, qty=500, ordno="X0001", seq="S1", ts=None):
    return {"trade_id": "t1", "seqno": "000123", "ordno": ordno, "exchange_seq": seq, "broker_id": "9A95",
            "account_id": ACCOUNT, "action": action, "code": code, "order_cond": "Cash", "order_lot": lot,
            "price": price, "quantity": qty, "web_id": "137", "custom_field": "zz", "ts": ts or T0.timestamp()}


ORDER = SimpleNamespace(name="StockOrder")
DEAL = SimpleNamespace(name="StockDeal")


class FakeApi:
    instances: list = []

    def __init__(self, simulation=None, proxy=None, vpn=None):
        self.simulation = simulation
        self.calls: list[str] = []
        self.cb: dict = {}
        self.subs: list = []
        self.records: list = []
        self.positions = [SimpleNamespace(code="00878", quantity=3000, yd_quantity=3000, price=21.3, cond="Cash",
                                          direction="Buy"),
                          SimpleNamespace(code="ZZZZ", quantity=1000, yd_quantity=1000, price=1, cond="Cash",
                                          direction="Buy")]
        self.placed = 0
        FakeApi.instances.append(self)
        stocks = {c: SimpleNamespace(code=c, name=n) for c, n in
                  (("00878", "國泰永續高股息"), ("2330", "台積電"), ("00981A", "主動統一台股增長"))}
        self.Contracts = SimpleNamespace(Stocks=stocks)
        self.stock_account = SimpleNamespace(person_id=PERSON, account_id=ACCOUNT, broker_id="9A95", signed=True)

    def set_event_callback(self, cb):
        self.calls.append("set_event_callback")
        self.cb["event"] = cb

    def set_session_down_callback(self, cb):
        assert "login" in self.calls
        self.cb["down"] = cb

    def login(self, api_key, secret_key, subscribe_trade=True):
        self.calls.append("login")
        assert subscribe_trade is True                    # 要收自己的委託回報
        if secret_key != SECRET:
            raise ValueError(f"bad secret {secret_key} for {PERSON}")
        self.cb["event"](0, 0, f"host 1.2.3.4 PYAPI/{PERSON}/", "Session up")
        return [self.stock_account]

    def logout(self):
        self.calls.append("logout")

    def activate_ca(self, ca_path, ca_passwd, person_id):
        return True

    def set_order_callback(self, cb):
        self.cb["order"] = cb

    def set_on_bidask_stk_v1_callback(self, cb):
        self.cb["bidask"] = cb

    def set_on_tick_stk_v1_callback(self, cb):
        self.cb["tick"] = cb

    def subscribe(self, contract, quote_type, intraday_odd, version):
        self.subs.append((contract.code, quote_type, intraday_odd))

    def unsubscribe(self, *a, **k):
        pass

    def list_positions(self, account, unit=None):
        assert unit == "Share"
        return list(self.positions)

    def order_deal_records(self, account):
        return list(self.records)

    def list_profit_loss(self, account, begin_date, end_date):
        return [SimpleNamespace(code="00878", quantity=1000, price=21.5, pnl=37, pr_ratio=0.17, cond="Cash",
                                date=begin_date)]

    def place_order(self, *a, **k):
        self.placed += 1


def fake_sj():
    return SimpleNamespace(Shioaji=FakeApi, QuoteType=SimpleNamespace(BidAsk="BidAsk", Tick="Tick"),
                           QuoteVersion=SimpleNamespace(v1="v1"), Unit=SimpleNamespace(Share="Share"))


def mk(tmp_path, **kw):
    FakeApi.instances.clear()
    red = Redactor()
    red.add("KEY-0000-1111", SECRET)
    clk = Clock()
    inp = RecorderInputs("KEY-0000-1111", SECRET, ca_path="C:/ekey/x.pfx", ca_passwd="pw-998877", **kw)
    rec = LiveRecorder(fake_sj(), inp, tmp_path / "rec", red, now=clk.now, sleep=lambda s: None)
    return rec, clk, red


def ba(code, odd, bid, ask, t, bv=(2000,), av=(2000,)):
    return SimpleNamespace(code=code, intraday_odd=odd, bid_price=[bid], ask_price=[ask], bid_volume=list(bv),
                           ask_volume=list(av), datetime=t, simtrade=False)


# ------------------------------------------------------------------ 連線與標的
def test_connect_live_watch_only_and_codes_from_positions(tmp_path):
    rec, _, _ = mk(tmp_path, extra_codes=("2330",))
    rec.connect()
    api = FakeApi.instances[0]
    assert api.simulation is False                           # 正式環境
    assert api.calls[:2] == ["set_event_callback", "login"]  # 事件回呼在登入前接管（不讓 SDK 印身分證）
    assert list(rec.contracts) == ["00878", "2330"]          # 庫存＋指定；查不到合約的 ZZZZ 略過
    assert "ZZZZ" in rec.skipped_codes
    assert len([s for s in api.subs if s[0] == "00878"]) == 4  # 整股／零股 × 五檔／成交
    with pytest.raises(BlockedOperation):
        rec.api.place_order()
    with pytest.raises(BlockedOperation):
        rec.api.cancel_order
    with pytest.raises(BlockedOperation):
        rec.api.update_order
    assert api.placed == 0
    rec.finish()
    tl = (tmp_path / "rec" / "timeline.jsonl").read_text(encoding="utf-8")
    assert PERSON not in tl and "1.2.3.4" not in tl


def test_max_codes_cap(tmp_path):
    rec, _, _ = mk(tmp_path, extra_codes=("2330", "00981A"), max_codes=2)
    rec.connect()
    assert list(rec.contracts) == ["00878", "2330"] and "00981A" in rec.skipped_codes
    rec.finish()


def test_sim_option_for_dev(tmp_path):
    rec, _, _ = mk(tmp_path, live=False)
    rec.connect()
    assert FakeApi.instances[0].simulation is True
    rec.finish()


# ------------------------------------------------------------------ 委託成交
def test_normalize_drops_account_and_hashes_ids():
    h = Hasher()
    e = normalize_order_event(ORDER, ev_order(), h, Redactor())
    assert e["kind"] == "order" and e["code"] == "00878" and e["lot"] == "IntradayOdd" and e["qty"] == 500
    blob = json.dumps(e, ensure_ascii=False)
    assert PERSON not in blob and ACCOUNT not in blob and "9A95" not in blob and "X0001" not in blob
    assert "zz" not in blob and e["ordno"] == h("X0001")
    d = normalize_order_event(DEAL, ev_deal(), h, Redactor())
    assert d["kind"] == "deal" and d["ordno"] == e["ordno"] and ACCOUNT not in json.dumps(d)
    assert normalize_order_event(SimpleNamespace(name="FuturesDeal"), {}, h, Redactor()) is None


def test_epoch_units():
    assert epoch(1765244400.5) == 1765244400.5
    assert abs(epoch(1765244400500) - 1765244400.5) < 1e-6
    assert abs(epoch(1765244400500000000) - 1765244400.5) < 1e-3
    assert epoch(None) is None and epoch(0) is None


def test_callback_and_records_dedupe_and_new_code_added(tmp_path):
    rec, clk, _ = mk(tmp_path)
    rec.connect()
    api = FakeApi.instances[0]
    t = T0.timestamp()
    api.cb["bidask"]("TSE", ba("00878", False, 21.40, 21.41, T0))
    api.cb["bidask"]("TSE", ba("00878", True, 21.50, 21.53, T0))
    api.cb["order"](ORDER, ev_order(ts=t))
    api.cb["order"](DEAL, ev_deal(ts=t + 3))
    api.records = [(ORDER, ev_order(ts=t)), (DEAL, ev_deal(ts=t + 3)),
                   (DEAL, ev_deal(code="2330", lot="Common", action="Buy", price=1000, qty=1, ordno="X9", seq="S9",
                                  ts=t + 5))]
    rec.poll_records()
    evs = list(rec.events.values())
    assert len(evs) == 3
    first = next(e for e in evs if e["kind"] == "deal" and e["code"] == "00878")
    assert sorted(first["sources"]) == ["callback", "records"]
    assert first["market"]["sobr_ticks"] == 9                  # 21.41 → 21.50
    assert "2330" in rec.contracts                              # 成交的新代號自動加入錄製
    rec.finish()


def test_positions_diff_logged(tmp_path):
    rec, clk, _ = mk(tmp_path)
    rec.connect()
    api = FakeApi.instances[0]
    api.positions = [SimpleNamespace(code="00878", quantity=2500, yd_quantity=3000, price=21.3, cond="Cash",
                                     direction="Buy")]
    clk.t += timedelta(seconds=30)
    rec.poll_positions()
    rec.finish()
    rows = [json.loads(x) for x in (tmp_path / "rec" / "positions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["quantity"] for r in rows if r["code"] == "00878"] == [3000, 2500]
    assert rec.first_positions["00878"]["quantity"] == 3000 and rec.positions["00878"]["quantity"] == 2500


# ------------------------------------------------------------------ 回報包
def test_bundle_redacted_with_context_and_pairs(tmp_path):
    rec, clk, red = mk(tmp_path)
    rec.connect()
    api = FakeApi.instances[0]
    t = T0.timestamp()
    far = T0 + timedelta(minutes=30)
    api.cb["bidask"]("TSE", ba("00878", False, 21.40, 21.41, T0))
    api.cb["bidask"]("TSE", ba("00878", True, 21.50, 21.53, T0))
    api.cb["bidask"]("TSE", ba("00878", True, 21.45, 21.48, far))      # 離委託 30 分鐘，不放進前後 2 分鐘
    api.cb["tick"]("TSE", SimpleNamespace(code="00878", intraday_odd=True, close=21.5, volume=500, datetime=T0,
                                          simtrade=False, tick_type=1))
    api.cb["order"](ORDER, ev_order(ts=t))
    api.cb["order"](DEAL, ev_deal(ts=t + 3))
    api.cb["order"](DEAL, ev_deal(lot="IntradayOdd", qty=500, seq="S2", ts=t + 20))
    api.cb["order"](DEAL, ev_deal(lot="Common", action="Buy", price=21.41, qty=1, ordno="X2", seq="S3", ts=t + 25))
    rec.finish()
    path = rec.build_bundle(["測試標頭"], dest=tmp_path / "dest")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        assert names == ["data_20261209.jsonl"]        # 只有 1 個資料檔
        blob = z.read(names[0]).decode("utf-8")
    rows = [json.loads(x) for x in blob.splitlines()]
    report = (tmp_path / "rec" / "report.txt").read_text(encoding="utf-8")
    assert list((tmp_path / "dest" / "報告（自己看，不用寄）").glob("報告_*.txt"))
    for bad in (PERSON, ACCOUNT, SECRET, "KEY-0000-1111", "pw-998877", "1.2.3.4", "X0001", "9A95"):
        assert bad not in blob, bad
    from oddlot_recorder.live_recorder import sensitive_hits
    assert sensitive_hits(blob) == {}                               # 沒有像電話／email／10 碼以上數字的內容
    assert "@" not in blob
    kinds = {r["k"] for r in rows}
    assert {"meta", "ev", "pos", "q", "m"} <= kinds
    meta = rows[0]
    assert meta["k"] == "meta" and meta["date"] == "2026-12-09" and meta["format"] == "oddlot-record/2"
    evs = [r for r in rows if r["k"] == "ev"]
    from oddlot_recorder.live_recorder import _clock
    assert all(isinstance(r["ts"], str) and r["ts"][:5] == _clock(t)[:5] for r in evs)   # 時分秒（台灣時間）
    assert all(r["ordno"].isalpha() for r in evs if r.get("ordno"))
    assert not any("pnl" in r or "price" in r for r in rows if r["k"] in ("meta", "pos"))   # 不放損益、成本價
    ctx = [r for r in rows if r["k"] == "q"]
    assert len(ctx) == 3 and all(_clock(t - 150) <= r["t"] <= _clock(t + 150) for r in ctx)
    assert any(r["k"] == "m" and r["code"] == "00878" and r["minute"] == "09:30" for r in rows)
    assert "2026-12-09 下單模式分析" in report and "賣零買整 配對 1,000 股" in report
    assert "補整股延遲 中位 14 秒（快 5、慢 22）" in report   # 零股 09:30:03／09:30:20 各 500 股 → 整股 09:30:25
    assert "09:30  整股買 0筆/1@21.410；零股賣 1筆/1,000@21.500" in report
    assert "00878：1 筆、損益合計 37 元" in report


def test_bundle_drops_previous_day_records_and_masks_lookalikes(tmp_path):
    from oddlot_recorder.live_recorder import bundle_lines, sensitive_hits, _token
    assert _token("0912345678").isalpha()
    s = {"started": "2026-12-09 07:50:00", "live": True, "codes": {"00878": "x"},
         "first_positions": {"00878": {"quantity": 3000, "price": 21.0}}, "last_positions": {}}
    prev = (T0 - timedelta(days=1)).timestamp()
    rows = bundle_lines(s, [{"kind": "deal", "code": "00878", "ts": prev, "ordno": "0912345678"},
                            {"kind": "deal", "code": "00878", "ts": T0.timestamp(), "ordno": "0912345678"}], [], [])
    evs = [r for r in rows if r["k"] == "ev"]
    assert len(evs) == 1 and evs[0]["ordno"] == "gphijklmno"
    assert rows[0]["first_qty"] == {"00878": 3000}
    assert sensitive_hits("call 0912345678 or a@b.com 1797562294.1") == {"email": 1, "手機": 1, "長數字": 2}


def test_rebuild_from_folder_after_crash(tmp_path):
    from oddlot_recorder.live_recorder import build_bundle
    rec, clk, red = mk(tmp_path)
    rec.connect()
    FakeApi.instances[0].cb["order"](DEAL, ev_deal())
    rec.finish()
    rec.build_bundle(["x"])
    p = build_bundle(tmp_path / "rec", ["重建"], Redactor())       # 用存好的 summary.json 重建
    with zipfile.ZipFile(p) as z:
        assert len(z.namelist()) == 1 and PERSON not in z.read(z.namelist()[0]).decode()
    assert "重建" in (tmp_path / "rec" / "report.txt").read_text(encoding="utf-8")


def test_quote_log_readable_while_open(tmp_path):
    rec, clk, _ = mk(tmp_path)
    rec.connect()
    FakeApi.instances[0].cb["bidask"]("TSE", ba("00878", True, 21.5, 21.53, T0))
    rec.quotes.close()
    with gzip.open(tmp_path / "rec" / "quotes.jsonl.gz", "rt") as f:
        assert json.loads(f.readline())["c"] == "00878"
    rec.finish()


# ------------------------------------------------------------------ 背景迴圈
def test_run_stops_at_until_and_reconnects_after_drop(tmp_path):
    rec, clk, _ = mk(tmp_path)
    rec.connect()
    rec._on_down()
    assert not rec.conn_up
    stop = threading.Event()
    calls = {"n": 0}

    def status(_s):
        calls["n"] += 1
        clk.t = T0 + timedelta(hours=5)          # 下一圈就超過結束時間

    rec.run(stop, until=T0 + timedelta(hours=4), tick_s=0.0, status=status)
    assert rec.conn_up and len(FakeApi.instances) == 2      # 重新登入（每次只有 1 條連線）
    assert "logout" in FakeApi.instances[0].calls
    rec.finish()


def test_default_until():
    assert default_until(datetime(2026, 12, 9, 8, 50)) == datetime(2026, 12, 9, 13, 40)
    assert default_until(datetime(2026, 12, 9, 14, 0)) == datetime(2026, 12, 10, 13, 40)


# ------------------------------------------------------------------ 金鑰輸入（Windows 傳統主控台 Ctrl+V 只收到 \x16）
def test_ctrl_v_in_password_prompt_reads_clipboard():
    from oddlot_recorder.recorder_app import ask_secret, clean_secret
    key = "K" * 44
    assert clean_secret("\x16", lambda: key + "\r\n") == key
    assert clean_secret("  " + key + " \t", lambda: "") == key
    out: list[str] = []
    answers = iter(["\x16"])
    assert ask_secret("API Key：", 10, getpw=lambda p: next(answers), clipboard=lambda: key, out=out.append) == key
    assert out == ["    已收到 44 個字元"] and key not in "".join(out)


def test_short_secret_retries_then_gives_up():
    from oddlot_recorder.recorder_app import ask_secret
    out: list[str] = []
    answers = iter(["\x16", "x", "K" * 44])
    assert ask_secret("API Key：", 10, getpw=lambda p: next(answers), clipboard=lambda: "", out=out.append) == "K" * 44
    assert sum("只收到" in o for o in out) == 2
    with pytest.raises(SystemExit):
        ask_secret("API Key：", 10, getpw=lambda p: "\x16", clipboard=lambda: "", out=out.append)


def test_order_lines_collapse_identical():
    from oddlot_recorder.analysis import order_lines
    base = dict(kind="order", op="New", code="00953B", lot="Common", action="Buy", qty=1, price=9.56, ts=T0.timestamp())
    evs = [dict(base, ordno=f"o{i}") for i in range(5)] + [dict(base, ordno="x", price=9.55)]
    lines = order_lines(evs, limit=10)
    assert len(lines) == 2 and lines[0].endswith("×5 筆")
