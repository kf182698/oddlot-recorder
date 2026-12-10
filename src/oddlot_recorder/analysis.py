"""回報包內建分析：把使用者自己的委託／成交依「交易日」分開，整理成下單模式摘要。

只用標準函式庫；輸入是 user_orders.jsonl 的事件（已遮蔽、委託書號為雜湊）。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime
from statistics import median

from .costs import CostParams, breakeven_ticks
from .market import instrument_kind, ticks_between, to_cents

LOT = {"Common": "整股", "IntradayOdd": "零股", "Odd": "盤後零股", "Fixing": "定盤", "BlockTrade": "鉅額"}
SIDE = {"Buy": "買", "Sell": "賣"}
MAX_ORDER_LINES = 400          # 每天委託明細最多列幾行（相同內容已合併）（完整明細在 user_orders.jsonl）


def ev_time(e: dict) -> float:
    return e.get("ts") or e.get("recv") or 0.0


def trade_day(e: dict) -> str:
    t = ev_time(e)
    return datetime.fromtimestamp(t).date().isoformat() if t else "未知日期"


def split_days(events: list[dict]) -> dict[str, list[dict]]:
    days: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        days[trade_day(e)].append(e)
    return dict(sorted(days.items(), reverse=True))


def shares(e: dict) -> int:
    return int(e.get("qty") or 0) * (1000 if e.get("lot") == "Common" else 1)


def _hm(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S") if t else "--:--:--"


def _pct(sorted_xs: list[float], p: float) -> float:
    return sorted_xs[min(len(sorted_xs) - 1, int(len(sorted_xs) * p))]


def _tax_rate(code: str, costs: CostParams) -> tuple[float, str]:
    if code.startswith("00") and code.endswith("B"):
        return 0.0, "債券 ETF 以免證交稅計"
    return (costs.tax_rate_etf if instrument_kind(code) == "etf" else costs.tax_rate_stock), ""


def day_analysis(evs: list[dict], costs: CostParams | None = None, live_today: bool = True) -> list[str]:
    """一天的下單模式摘要（文字行）。"""
    costs = costs or CostParams()
    deals = sorted((e for e in evs if e.get("kind") == "deal"), key=ev_time)
    orders = sorted((e for e in evs if e.get("kind") == "order"), key=ev_time)
    src = Counter(s for e in evs for s in e.get("sources", []))
    L = [f"委託事件 {len(orders)} 筆、成交回報 {len(deals)} 筆；來源：即時回報 {src.get('callback', 0)}、"
         f"登入／定時查詢 {src.get('records', 0)}；下單管道代碼 {dict(Counter(e.get('web_id') for e in evs).most_common(4))}"]
    if not live_today:
        L.append("※ 這一天是程式登入時向券商查到的歷史紀錄，當時沒有錄行情，所以沒有「當下五檔／價差」。")

    # 1) 每檔零整成交與價差損益估算
    L += ["", "【1】每檔成交（整股換算成股）與賣零買整／買零賣整估算"]
    agg: dict[str, dict[tuple, list]] = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
    for e in deals:
        a = agg[e["code"]][(e.get("lot"), e.get("action"))]
        n = shares(e)
        a[0] += n
        a[1] += n * float(e.get("price") or 0)
    total_net = 0.0
    for code, m in sorted(agg.items(), key=lambda x: -sum(v[0] for v in x[1].values())):
        vw = {k: (v[0], v[1] / v[0] if v[0] else 0.0) for k, v in m.items()}
        os_, rb = vw.get(("IntradayOdd", "Sell"), (0, 0.0)), vw.get(("Common", "Buy"), (0, 0.0))
        ob, rs = vw.get(("IntradayOdd", "Buy"), (0, 0.0)), vw.get(("Common", "Sell"), (0, 0.0))
        L.append(f"{code}：零股賣 {os_[0]:,} 股（均 {os_[1]:.4f}）、整股買 {rb[0]:,} 股（均 {rb[1]:.4f}）、"
                 f"零股買 {ob[0]:,} 股（均 {ob[1]:.4f}）、整股賣 {rs[0]:,} 股（均 {rs[1]:.4f}）")
        tax, note = _tax_rate(code, costs)
        kind = instrument_kind(code)
        for label, sell, buy in (("賣零買整", os_, rb), ("買零賣整", rs, ob)):
            n = min(sell[0], buy[0])
            if not n:
                continue
            gross = (sell[1] - buy[1]) * n
            fee = (sell[1] + buy[1]) * n * costs.fee_rate * costs.fee_discount
            t = sell[1] * n * tax
            total_net += gross - fee - t
            tk = ticks_between(to_cents(buy[1]), to_cents(sell[1]), kind)
            L.append(f"   {label} 配對 {n:,} 股：均價差 {sell[1] - buy[1]:+.4f} 元／股（約 {tk} tick），毛利 {gross:,.0f}、"
                     f"手續費估 {fee:,.0f}、證交稅估 {t:,.0f} → 淨 {gross - fee - t:,.0f} 元{('（' + note + '）') if note else ''}")
    L.append(f"   合計估計淨利 {total_net:,.0f} 元（以均價配對；手續費以 {costs.fee_discount * 10:g} 折估，實際依你的費率）")

    # 2) 委託行為
    L += ["", "【2】委託行為（新單、成交率、沒成交多久刪單、每筆數量、條件）"]
    new: dict[str, dict] = {}
    cancel: dict[str, dict] = {}
    for o in orders:
        if o.get("op") == "New":
            new.setdefault(o["ordno"], o)
        elif o.get("op") == "Cancel":
            cancel.setdefault(o["ordno"], o)
    filled: Counter = Counter()
    for e in deals:
        filled[e.get("ordno")] += int(e.get("qty") or 0)
    for lot, act in (("IntradayOdd", "Sell"), ("Common", "Buy"), ("Common", "Sell"), ("IntradayOdd", "Buy")):
        ks = [k for k, o in new.items() if o.get("lot") == lot and o.get("action") == act]
        if not ks:
            continue
        nf = sum(1 for k in ks if filled.get(k))
        life = sorted(ev_time(cancel[k]) - ev_time(new[k]) for k in ks if k in cancel and not filled.get(k))
        qty = Counter(new[k].get("qty") for k in ks).most_common(3)
        typ = Counter(f"{new[k].get('price_type')}/{new[k].get('order_type')}" for k in ks).most_common(2)
        life_s = (f"沒成交就刪單：中位 {median(life):.0f} 秒（快的 {_pct(life, .1):.0f} 秒、慢的 {_pct(life, .9):.0f} 秒）"
                  if life else "沒有未成交刪單")
        L.append(f"{LOT.get(lot, lot)}{SIDE.get(act, act)}：新單 {len(ks)} 筆、有成交 {nf} 筆（{nf / len(ks):.0%}）；{life_s}；"
                 f"常用數量 {qty}；{typ}")

    # 3) 新單掛價位置
    if live_today:
        L += ["", "【3】新單掛價位置（相對下單當下同一市場的買一／賣一）"]
        for lot, act in (("IntradayOdd", "Sell"), ("Common", "Buy"), ("Common", "Sell"), ("IntradayOdd", "Buy")):
            c: Counter = Counter()
            for o in new.values():
                if o.get("lot") != lot or o.get("action") != act:
                    continue
                m = o.get("market") or {}
                pre = "odd" if lot == "IntradayOdd" else "round"
                b, a = m.get(f"{pre}_bid1"), m.get(f"{pre}_ask1")
                if not b or not a:
                    c["當下無報價"] += 1
                    continue
                p, b, a = to_cents(o.get("price")), to_cents(b), to_cents(a)
                if act == "Sell":
                    c["吃買一（≤買一）" if p <= b else "排賣一（=賣一）" if p == a else "買賣之間" if p < a else "高於賣一"] += 1
                else:
                    c["吃賣一（≥賣一）" if p >= a else "排買一（=買一）" if p == b else "買賣之間" if p > b else "低於買一"] += 1
            if c:
                n = sum(c.values())
                L.append(f"{LOT.get(lot, lot)}{SIDE.get(act, act)}：" + "、".join(f"{k} {v}（{v / n:.0%}）" for k, v in c.most_common()))

        # 4) 成交當下價差
        L += ["", "【4】零股賣成交當下的「零股買一 − 整股賣一」（tick）與兩平"]
        for code in agg:
            xs = [e.get("market", {}).get("sobr_ticks") for e in deals
                  if e["code"] == code and e.get("lot") == "IntradayOdd" and e.get("action") == "Sell"]
            xs = [x for x in xs if x is not None]
            if not xs:
                continue
            price = to_cents([e.get("price") for e in deals if e["code"] == code][0])
            be = breakeven_ticks(price, instrument_kind(code), code, 500, costs, "sell_odd_buy_round")
            L.append(f"{code}：{len(xs)} 筆，分布 {dict(sorted(Counter(xs).items()))}（兩平約 {be} tick，以 {costs.fee_discount * 10:g} 折估）")

    # 5) 順序、補腳延遲、未對沖部位
    L += ["", "【5】先後順序與補另一腳的時間（零股賣 → 整股買，依股數先進先出配對）"]
    for code in agg:
        seq = [e for e in deals if e["code"] == code]
        q: list[list] = []
        lags: list[float] = []
        pos = lo = hi = 0
        for e in seq:
            n = shares(e)
            pos += n if e.get("action") == "Buy" else -n
            lo, hi = min(lo, pos), max(hi, pos)
            if e.get("lot") == "IntradayOdd" and e.get("action") == "Sell":
                q.append([ev_time(e), n])
            elif e.get("lot") == "Common" and e.get("action") == "Buy":
                need = n
                while need and q:
                    k = min(q[0][1], need)
                    lags += [ev_time(e) - q[0][0]] * k
                    need -= k
                    q[0][1] -= k
                    if not q[0][1]:
                        q.pop(0)
        lag = (f"補整股延遲 中位 {median(lags):.0f} 秒（快 {_pct(sorted(lags), .1):.0f}、慢 {_pct(sorted(lags), .9):.0f}）"
               if lags else "無零股賣→整股買配對")
        L.append(f"{code}：{lag}；當天淨買賣（股）最低 {lo:,}、最高 {hi:,}、收盤 {pos:,}；首筆 {_hm(ev_time(seq[0]))}、末筆 {_hm(ev_time(seq[-1]))}")

    # 6) 時段
    L += ["", "【6】成交時段（每 30 分鐘；零股股數／整股張數）"]
    tb: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for e in deals:
        t = datetime.fromtimestamp(ev_time(e))
        k = f"{t.hour:02d}:{30 * (t.minute // 30):02d}"
        if e.get("lot") == "Common":
            tb[k][1] += int(e.get("qty") or 0)
        else:
            tb[k][0] += int(e.get("qty") or 0)
    L += [f"{k}  零股 {v[0]:,} 股、整股 {v[1]:,} 張" for k, v in sorted(tb.items())]
    return L


def order_lines(evs: list[dict], limit: int = MAX_ORDER_LINES) -> list[str]:
    """每筆委託一行：新單時間、代號、市場、買賣、數量、價格、當下五檔，及後續成交／刪單。"""
    by: dict[str, dict] = {}
    for e in sorted(evs, key=ev_time):
        k = e.get("ordno") or f"?{id(e)}"
        r = by.setdefault(k, {"new": None, "fills": 0, "fill_px": [], "cancel": None, "first": e, "upd": 0})
        if e.get("kind") == "deal":
            r["fills"] += int(e.get("qty") or 0)
            r["fill_px"].append(float(e.get("price") or 0))
            r["last_fill"] = ev_time(e)
        elif e.get("op") == "New":
            r["new"] = r["new"] or e
        elif e.get("op") == "Cancel":
            r["cancel"] = r["cancel"] or e
        else:
            r["upd"] += 1
    rows = sorted(by.values(), key=lambda r: ev_time(r["new"] or r["first"]))
    raw = []
    for r in rows:
        o = r["new"] or r["first"]
        m = o.get("market") or {}
        q = f"｜當下 整股 {m.get('round_bid1', '')}/{m.get('round_ask1', '')} 零股 {m.get('odd_bid1', '')}/{m.get('odd_ask1', '')}" if m.get("round_bid1") or m.get("odd_bid1") else ""
        res = []
        if r["fills"]:
            res.append(f"成交 {r['fills']}@{min(r['fill_px']):g}" + (f"~{max(r['fill_px']):g}" if max(r["fill_px"]) != min(r["fill_px"]) else "")
                       + f"（+{ev_time({'ts': r.get('last_fill')}) - ev_time(o):.0f}s）")
        if r["cancel"]:
            res.append(f"刪單（+{ev_time(r['cancel']) - ev_time(o):.0f}s）")
        if r["upd"]:
            res.append(f"改單 {r['upd']} 次")
        raw.append(f"{_hm(ev_time(o))} {o.get('code')} {LOT.get(str(o.get('lot')), o.get('lot'))}{SIDE.get(str(o.get('action')), '')} "
                   f"{o.get('qty')}@{o.get('price')}{q} → {'、'.join(res) or '未成交／未刪單'}")
    L: list[str] = []
    n_rows = 0
    for line in raw:                                   # 同一秒、內容完全相同的委託合併成一行「×N 筆」
        if L and L[-1].split("  ×")[0] == line:
            head, _, cnt = L[-1].partition("  ×")
            L[-1] = f"{head}  ×{int(cnt.split()[0]) + 1 if cnt else 2} 筆"
            continue
        if len(L) >= limit:
            break
        L.append(line)
        n_rows += 1
    shown = sum(int(x.partition("  ×")[2].split()[0]) if "  ×" in x else 1 for x in L)
    if shown < len(raw):
        L.append(f"…另有 {len(raw) - shown} 筆委託未列出（完整明細見 user_orders.jsonl）")
    return L


def pnl_lines(pnl: list[dict]) -> list[str]:
    by: dict[str, list] = defaultdict(lambda: [0, 0.0, 0])
    for p in pnl:
        r = by[str(p.get("code"))]
        r[0] += 1
        r[1] += float(p.get("pnl") or 0)
        r[2] += int(float(p.get("quantity") or 0))
    L = [f"{c}：{v[0]} 筆、損益合計 {v[1]:,.0f} 元" for c, v in sorted(by.items(), key=lambda x: -abs(x[1][1]))]
    if L:
        L.append(f"合計 {sum(v[1] for v in by.values()):,.0f} 元（券商以庫存成本計算，含原本持股的漲跌，不等於零整價差的獲利）")
    return L or ["（無）"]


def today_str() -> str:
    return date.today().isoformat()


def ten_minute_lines(evs: list[dict]) -> list[str]:
    """有零股成交的股票：每 10 分鐘的新單／成交（零股股數、整股張數）與成交均價。"""
    odd_codes = sorted({e["code"] for e in evs if e.get("kind") == "deal" and e.get("lot") == "IntradayOdd"})
    L: list[str] = []
    for code in odd_codes:
        b: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0.0]))   # [新單數, 成交量, 成交金額]
        for e in evs:
            if e.get("code") != code or not ev_time(e):
                continue
            t = datetime.fromtimestamp(ev_time(e))
            k = f"{t.hour:02d}:{10 * (t.minute // 10):02d}"
            key = f"{LOT.get(str(e.get('lot')), e.get('lot'))}{SIDE.get(str(e.get('action')), '')}"
            if e.get("kind") == "order" and e.get("op") == "New":
                b[k][key][0] += 1
            elif e.get("kind") == "deal":
                b[k][key][1] += int(e.get("qty") or 0)
                b[k][key][2] += int(e.get("qty") or 0) * float(e.get("price") or 0)
        L.append(f"{code}（零股＝股、整股＝張；新單筆數／成交量@均價）")
        for k in sorted(b):
            parts = [f"{side} {v[0]}筆/{v[1]:,}" + (f"@{v[2] / v[1]:.3f}" if v[1] else "") for side, v in sorted(b[k].items())]
            L.append(f"  {k}  " + "；".join(parts))
    return L or ["（這一天沒有零股成交）"]
