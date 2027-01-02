#!/usr/bin/env python3
"""BTC 周期定位页 · 每日数据更新

拉 Bybit 公开行情 + alternative.me 恐贪，把 template.html 渲染成 btc-cycle-position.html。
判断类文字来自 data.json（手动字段），脚本只负责数字。
结尾打印摘要和 ALERT 行，供每日任务决定要不要改 data.json 的判断。

用法：python3 update_data.py
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Template

import requests

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "template.html"
DATA = HERE / "data.json"
HISTORY = HERE / "history.json"
OUT = HERE / "btc-cycle-position.html"          # Artifact 用（无 doctype，由平台包壳）
OUT_PAGES = HERE / "docs" / "index.html"        # GitHub Pages 用（完整文档）

PAGES_HEAD = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
              '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
              '<meta name="apple-mobile-web-app-capable" content="yes">'
              '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
              '<title>BTC 周期定位</title>'
              '<style>:root{padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}</style>'
              '</head><body>')
PAGES_TAIL = '</body></html>'

KL = timezone(timedelta(hours=8))
BYBIT = "https://api.bybit.com/v5/market"
OKX_LIQ = "https://www.okx.com/api/v5/public/liquidation-orders"
HALVING_NEXT = datetime(2028, 4, 1, tzinfo=KL)


def get(url, params):
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    j = r.json()
    if "retCode" in j and j["retCode"] != 0:
        raise RuntimeError(f"Bybit 错误: {j.get('retMsg')}")
    return j


def bybit(path, **params):
    params.setdefault("category", "linear")
    params.setdefault("symbol", "BTCUSDT")
    return get(f"{BYBIT}/{path}", params)["result"]["list"]


def k(v):
    """80412 -> '80.4k'"""
    return f"{v / 1000:.1f}k"


def pct(a, b):
    return (a / b - 1) * 100


def usd_m(x):
    """7_300_000 -> '$7.3M'"""
    return f"${x / 1e9:.2f}B" if x >= 1e9 else f"${x / 1e6:.1f}M" if x >= 1e6 else f"${x / 1e3:.0f}K"


def fetch_okx_liq(hours=24):
    """OKX 永续 BTC 爆仓单（公开接口，只保留约 1 天），按多/空汇总成美元。
    USDT 本位 1 张 = 0.01 BTC；币本位 1 张 = 100 USD。"""
    cutoff = datetime.now(timezone.utc).timestamp() * 1000 - hours * 3600 * 1000
    rows = []  # (ts, posSide, usd, px)
    for uly, per_contract in (("BTC-USDT", None), ("BTC-USD", 100.0)):
        after = None
        for _ in range(30):
            params = dict(instType="SWAP", state="filled", limit=100, uly=uly)
            if after:
                params["after"] = after
            r = requests.get(OKX_LIQ, params=params, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            d = r.json().get("data") or []
            det = d[0]["details"] if d else []
            if not det:
                break
            for x in det:
                ts, px, sz = int(x["ts"]), float(x["bkPx"]), float(x["sz"])
                usd = sz * per_contract if per_contract else sz * 0.01 * px
                if ts >= cutoff:
                    rows.append((ts, x["posSide"], usd, px))
            oldest = min(int(x["ts"]) for x in det)
            if oldest < cutoff or len(det) < 100:
                break
            after = oldest
    big = max(rows, key=lambda r: r[2]) if rows else (0, "", 0.0, 0.0)

    def rng(side):
        """该方向 24h 爆仓价位区间 (最低, 最高, 最密 $200 档中心)，按美元加权"""
        px = [p for _, s, _, p in rows if s == side]
        if not px:
            return None
        w = {}
        for _, s, u, p in rows:
            if s == side:
                b = int(p // 200) * 200
                w[b] = w.get(b, 0) + u
        return (min(px), max(px), max(w, key=w.get) + 100)

    return dict(liq_ok=True, liq_n=len(rows),
                liq_long=sum(u for _, s, u, _ in rows if s == "long"),
                liq_short=sum(u for _, s, u, _ in rows if s == "short"),
                liq_big=big[2], liq_big_px=big[3], liq_big_side=big[1],
                liq_long_rng=rng("long"), liq_short_rng=rng("short"))


def binance_ls():
    """Binance USDT 永续：全体账户多空、大户持仓多空（最近 1h），主动买卖量比（24h 合计）。"""
    base = "https://fapi.binance.com/futures/data/"
    g = get(base + "globalLongShortAccountRatio", dict(symbol="BTCUSDT", period="1h", limit=1))[0]
    t = get(base + "topLongShortPositionRatio", dict(symbol="BTCUSDT", period="1h", limit=1))[0]
    tk = get(base + "takerlongshortRatio", dict(symbol="BTCUSDT", period="1h", limit=24))
    buy, sell = sum(float(x["buyVol"]) for x in tk), sum(float(x["sellVol"]) for x in tk)
    return dict(bn_ok=True, bn_long=float(g["longAccount"]) * 100, top_long=float(t["longAccount"]) * 100,
                taker=buy / sell if sell else 1.0)


def fetch():
    t = bybit("tickers")[0]
    price = float(t["lastPrice"])
    funding = float(t["fundingRate"]) * 100  # %

    # 日线 200 根：均线、30 日低、60 日高
    daily = bybit("kline", interval="D", limit=200)  # 新 → 旧
    closes = [float(c[4]) for c in daily]
    highs = [float(c[2]) for c in daily]
    lows = [float(c[3]) for c in daily]
    sma30 = sum(closes[:30]) / 30
    ma200 = sum(closes) / len(closes)
    sup30 = min(lows[1:31])
    dts = [datetime.fromtimestamp(int(c[0]) / 1000, KL) for c in daily]

    def high60_before(t):
        """t 之前 60 根日线的最高点"""
        h = [hi for d, hi in zip(dts, highs) if d < t][:60]
        return max(h) if h else max(highs)

    # 周线 200 根：ATH 与本轮低点
    weekly = bybit("kline", interval="W", limit=200)
    wk = [(datetime.fromtimestamp(int(c[0]) / 1000, KL), float(c[2]), float(c[3]), float(c[4])) for c in weekly]
    ath_dt, ath = max(((d, h) for d, h, _, _ in wk), key=lambda x: x[1])
    after = [(d, l) for d, _, l, _ in wk if d > ath_dt]
    low_dt, low = min(after, key=lambda x: x[1]) if after else (ath_dt, price)
    # 周线只知道低点在哪一周（周一起算，月初的低点会被标成上个月）；用日线定到具体那天。
    # 日线只有 200 根，更早的低点保留周起始日。
    in_week = [(datetime.fromtimestamp(int(c[0]) / 1000, KL), float(c[3])) for c in daily
               if 0 <= int(c[0]) / 1000 - low_dt.timestamp() < 7 * 86400]
    if in_week:
        day = min(in_week, key=lambda x: x[1])
        if abs(day[1] / low - 1) < 1e-4:  # 那一周只剩几天在日线窗口里时，日线最低不是真低点，不采用
            low_dt = day[0]
    # 60 日高点 = 本周开盘前 60 天的最高点，只当近期阻力参照（会跟着行情滚动，不再当转牛门槛）。
    res60 = high60_before(wk[0][0])
    # 上一根已收周线（index 1）的收盘价，给转牛清单第 3 项用；门槛是 data.json 里写死的价位。
    prev_wk_close = wk[1][3] if len(wk) > 1 else 0.0

    # OI 60 日
    oi = bybit("open-interest", intervalTime="1d", limit=60)
    oi_now, oi_then = float(oi[0]["openInterest"]), float(oi[-1]["openInterest"])
    oi60 = pct(oi_now, oi_then)

    # 多空比
    ls = bybit("account-ratio", period="4h", limit=1)[0]
    buy = float(ls["buyRatio"])
    ls_ratio = buy / float(ls["sellRatio"])

    # 恐贪
    fng = get("https://api.alternative.me/fng/", {"limit": 1})["data"][0]
    fng_now = int(fng["value"])

    # 爆仓（OKX 样本）：第三方接口挂了不影响其余渲染
    try:
        liq = fetch_okx_liq()
    except Exception as e:  # noqa: BLE001
        print(f"OKX 爆仓接口失败：{e}", file=sys.stderr)
        liq = dict(liq_ok=False, liq_n=0, liq_long=0.0, liq_short=0.0, liq_big=0.0, liq_big_px=0.0, liq_big_side="",
                   liq_long_rng=None, liq_short_rng=None)
    try:
        bn = binance_ls()
    except Exception as e:  # noqa: BLE001
        print(f"Binance 多空接口失败：{e}", file=sys.stderr)
        bn = dict(bn_ok=False, bn_long=0.0, top_long=0.0, taker=1.0)

    return dict(price=price, funding=funding, sma30=sma30, ma200=ma200, res60=res60, sup30=sup30,
                prev_wk_close=prev_wk_close, bars=list(zip(dts, highs, lows)),  # 日线 (日期, 高, 低)，给判断前提用
                ath=ath, ath_dt=ath_dt, low=low, low_dt=low_dt,
                oi60=oi60, ls_ratio=ls_ratio, ls_long=buy * 100, fng=fng_now, **liq, **bn)


def load_history():
    try:
        return json.loads(HISTORY.read_text())
    except FileNotFoundError:
        return {}


def row(state, label, title, note):
    return (f'    <li class="row"><span class="chip {state}">{label}</span>'
            f'<div><b>{title}</b><small>{note}</small></div></li>')


OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b}


def broken_premises(live, data):
    """data.json 的 premises（判断文字依赖的价位前提）对照当前数字，返回已不成立的条目。
    review_by 是判断文字的有效期（例如议息日之后要重写），过期也算。"""
    # low_since / high_since：判断写下那天起的最低 / 最高价（含盘中）。破过一次就一直算失效，
    # 直到人工复核后更新 judged_at，不会因为价格回来就自动恢复。
    # 日线从吉隆坡 08:00 起算，跨过 judged_at 当天凌晨的那根也要算进去（宁可多报，不漏盘中破位）。
    judged = data.get("judged_at")
    since = [(hi, lo) for d, hi, lo in live["bars"]
             if judged and (d + timedelta(days=1)).strftime("%Y-%m-%d") >= judged]
    live["high_since"] = max([hi for hi, _ in since] + [live["price"]])
    live["low_since"] = min([lo for _, lo in since] + [live["price"]])
    out = [f"「{p['msg']}」（实际 {k(live[p['var']])}）" for p in data.get("premises", [])
           if not OPS[p["op"]](live[p["var"]], p["value"])]
    if data.get("review_by") and datetime.now(KL).strftime("%Y-%m-%d") >= data["review_by"]:
        out.append(data.get("review_by_msg", f"判断有效期 {data['review_by']} 已过"))
    return out


def review_flags(data):
    """周一复核留下、等用户处理的矛盾。任务写成字符串时也当一条处理。"""
    f = data.get("review_flags", [])
    return [f] if isinstance(f, str) else [str(x) for x in f]


def set_weekly_break(live, data):
    """转牛清单第 3 项：上一根已收周线收在固定门槛上方。门槛写在 data.json 清单那一项的 level。"""
    live["break_level"] = next(c["level"] for c in data["checklist"] if c["state"] == "auto_weekly_break")
    live["weekly_break"] = live["prev_wk_close"] > live["break_level"]


def live_notes(live):
    """随行情出现、行情走了自动撤掉的提示句。以前由每日任务写死进 data.json，行情变了也不会撤。"""
    out = []
    if live["price"] < live["low"] * 1.02:
        out.append(f"正在测试本轮低点 {k(live['low'])}，守不守住决定熊市是否延长。")
    elif live["price"] < live["sup30"]:
        out.append(f"已跌破 30 日低点 {k(live['sup30'])}。")
    if live["weekly_break"]:
        out.append(f"上周线已收在 {k(live['break_level'])} 上方（转牛清单第 3 项）。")
    if live["funding"] > 0.05:
        out.append(f"费率 {live['funding']:+.3f}% 过热，多头拥挤，不追多。")
    return out


def build(live, data, history):
    now = datetime.now(KL)
    today = now.strftime("%Y-%m-%d")
    months = (now.year - live["ath_dt"].year) * 12 + now.month - live["ath_dt"].month
    months_to_halving = (HALVING_NEXT.year - now.year) * 12 + HALVING_NEXT.month - now.month

    # 恐贪 30 天前
    hist = history.get("fng", {})
    hist[today] = live["fng"]
    past = [(d, v) for d, v in hist.items() if d <= (now - timedelta(days=30)).strftime("%Y-%m-%d")]
    fng_prev = max(past)[1] if past else None
    fng_note = f"一个月前 {fng_prev}" if fng_prev else "6 月极度恐惧时曾 8–12"

    v = dict(
        asof=now.strftime("%Y-%m-%d %H:%M"),
        price=f"{live['price']:,.0f}",
        months=months, months_to_halving=months_to_halving,
        chg_ath=f"{pct(live['price'], live['ath']):+.0f}%".replace("-", "−"),
        ath_k=k(live["ath"]), ath_ym=live["ath_dt"].strftime("%Y-%m"),
        chg_low=f"{pct(live['price'], live['low']):+.0f}%",
        low_k=k(live["low"]), low_ym=live["low_dt"].strftime("%Y-%m"),
        low_months=(live["low_dt"].year - live["ath_dt"].year) * 12 + live["low_dt"].month - live["ath_dt"].month,
        dd_low=f"−{abs(pct(live['low'], live['ath'])):.0f}%",
        judged_at=data.get("judged_at", "—"),
        funding=f"{live['funding']:+.3f}%",
        ls_ratio=f"{live['ls_ratio']:.2f}",
        res_k=k(live["res60"]), sup_k=k(live["sup30"]),
        sma30_k=k(live["sma30"]), ma200_k=k(live["ma200"]),
        oi60=f"{live['oi60']:+.0f}%",
        fng=str(live["fng"]), fng_note=fng_note,
        drawdown=f"−{abs(pct(live['price'], live['ath'])):.0f}%",
    )

    # 自动语义标签
    f = live["funding"]
    v["funding_cls"], v["funding_note"] = (
        ("t-bad", "过热，杠杆多头拥挤") if f > 0.05 else
        ("t-good", "负费率，空头拥挤") if f < -0.01 else
        ("t-good", "中性，无杠杆溢价"))
    r = live["ls_ratio"]
    v["ls_cls"], v["ls_note"] = (
        ("t-bad", f"{live['ls_long']:.0f}% 散户做多，拥挤") if r > 1.5 else
        ("t-good", f"{live['ls_long']:.0f}% 做多，空头拥挤") if r < 0.7 else
        ("", f"{live['ls_long']:.0f}% 做多，均衡"))
    v["oi_cls"], v["oi_note"] = (("t-warn", "价格横盘，仓位在堆") if live["oi60"] > 10 else
                                 ("t-good", "杠杆在退出") if live["oi60"] < -10 else ("", "持平"))
    dd = abs(pct(live["price"], live["ath"]))
    v["dd_note"] = "异常浅" if dd < 65 else "接近历史"

    # 爆仓（OKX 样本）：多/空方向 + 与 7 日均值比；均值要攒够 3 天才显示
    L, S = live["liq_long"], live["liq_short"]
    total = L + S
    lh = history.setdefault("liq", {})
    if live["liq_ok"]:
        lh[today] = round(total)
    prev = [lh[d] for d in sorted(lh) if d < today][-7:]
    liq_avg = sum(prev) / len(prev) if len(prev) >= 3 else None
    live["liq_avg"] = liq_avg
    v["liq_long"], v["liq_short"] = usd_m(L), usd_m(S)
    v["liq_avg_num"] = f"{liq_avg:.0f}" if liq_avg else "0"
    if not live["liq_ok"]:
        v["liq_cls"], v["liq_note"] = "", "OKX 接口暂时拉不到，等实时层补"
    elif L > 2 * S:
        v["liq_cls"], v["liq_note"] = "t-bad", f"多头被杀：下跌中杠杆在清，阶段②③的特征（24h {live['liq_n']} 笔）"
    elif S > 2 * L:
        v["liq_cls"], v["liq_note"] = "t-good", f"空头被轧：反弹逼空，筑底期常见（24h {live['liq_n']} 笔）"
    else:
        v["liq_cls"], v["liq_note"] = "", f"多空均衡，无单边清算（24h {live['liq_n']} 笔）"
    v["liq_big"] = usd_m(live["liq_big"]) if live["liq_big"] else "—"
    v["liq_big_note"] = (("多单" if live["liq_big_side"] == "long" else "空单") + f" @ {k(live['liq_big_px'])}") if live["liq_big"] else ""
    if liq_avg:
        ratio = total / liq_avg
        v["liq_avg"] = f"{ratio:.1f}×"
        v["liq_avg_cls"], v["liq_avg_note"] = (
            ("t-bad", f"爆仓潮，7 日均值 {usd_m(liq_avg)}") if ratio > 3 else
            ("t-good", f"清淡，7 日均值 {usd_m(liq_avg)}") if ratio < 0.5 else
            ("", f"正常，7 日均值 {usd_m(liq_avg)}"))
    else:
        v["liq_avg"], v["liq_avg_cls"], v["liq_avg_note"] = "—", "", f"均值积累中（{len(prev)}/3 天）"
    for key in ("liq_long_rng", "liq_short_rng"):
        r = live[key]
        if not r:
            v[key], v[key + "_note"] = "—", "24h 无"
        else:
            v[key] = k(r[0]) if k(r[0]) == k(r[1]) else f"{k(r[0])}–{k(r[1])}"
            v[key + "_note"] = f"最密 {k(r[2])}，距现价 {pct(r[2], live['price']):+.1f}%".replace("-", "−")

    # 多空比例（Binance）：账户 / 大户持仓 / 主动成交 / 大户与散户分歧
    if live["bn_ok"]:
        bl, tl, tk = live["bn_long"], live["top_long"], live["taker"]
        gap = tl - bl
        v["bn_long"] = f"{bl:.0f}% 多"
        v["bn_cls"], v["bn_long_note"] = (("t-bad", "散户一边倒做多，易被杀多") if bl > 60 else
                                         ("t-good", "散户偏空，易被逼空") if bl < 40 else ("", "均衡"))
        v["top_long"] = f"{tl:.0f}% 多"
        v["top_cls"], v["top_long_note"] = (("t-warn", "大户持仓也偏多") if tl > 60 else
                                           ("t-good", "大户偏空") if tl < 40 else ("", "大户均衡"))
        v["taker"] = f"{tk:.2f}"
        v["taker_cls"], v["taker_note"] = (("t-good", "主动买盘主导") if tk > 1.2 else
                                          ("t-bad", "主动卖盘主导") if tk < 0.83 else ("", "买卖均衡"))
        v["gap"] = f"{gap:+.0f}pp".replace("-", "−")
        v["gap_cls"], v["gap_note"] = (("t-good", "大户比散户更多头") if gap > 5 else
                                      ("t-bad", "大户比散户谨慎，散户多头孤立") if gap < -5 else ("", "大户与散户看法一致"))
    else:
        for key in ("bn_long", "top_long", "taker", "gap"):
            v[key], v[key + "_note"] = "—", "Binance 接口暂不可用"
        v["bn_cls"] = v["top_cls"] = v["taker_cls"] = v["gap_cls"] = ""

    # 手动字段（文本内再做一次 $ 替换）
    sub = lambda s: Template(s).safe_substitute(v)
    v["title"] = f"{data['regime']}第 {months} 个月，{data['phase_label']}"
    v["verdict_big"] = sub(data["verdict_big"])
    # 判断区开头：前提失效标红 + 行情提示，都按当前数字现算
    live["broken"], live["flags"] = broken_premises(live, data), review_flags(data)
    head = ""
    if live["broken"]:
        head += (f'<b class="t-bad">⚠ 判断写于 {v["judged_at"]}，以下前提已不成立：{"；".join(live["broken"])}。'
                 f'下面的文字待复核，先看数字。</b> ')
    if live["flags"]:
        head += f'<b class="t-bad">⚠ 周一复核发现、待处理：{"；".join(live["flags"])}。</b> '
    notes = live_notes(live)
    if notes:
        head += f'<b class="t-warn">{"".join(notes)}</b> '
    v["verdict_sub"] = head + sub(data["verdict_sub"])
    v["clock_note"] = sub(data["clock_note"])
    for i in range(1, 7):
        v[f"ph{i}"] = "done" if i < data["phase_index"] else "now" if i == data["phase_index"] else ""

    # 手动数据格先放进 v，条件/清单文本里才能引用 $fed_rate 等
    for key in ("etf", "fed", "whale"):
        for kk, vv in data[key].items():
            v[f"{key}_{kk}"] = sub(vv)

    crows, cscore = [], 0
    for c in data["conditions"]:
        state, label = c["state"], c["label"]
        if state == "auto_leverage":  # 费率不过热且散户多空比不拥挤才算清干净
            state, label = ("ok", "满足") if live["funding"] <= 0.05 and live["ls_ratio"] <= 1.5 else ("half", "部分")
        cscore += state == "ok"
        crows.append(row(state, label, sub(c["title"]), sub(c["note"])))
    v["cond_rows"], v["cond_score"] = "\n".join(crows), cscore

    rows, score = [], 0
    for c in data["checklist"]:
        state, label = c["state"], c["label"]
        if state == "auto_weekly_break":
            state, label = ("ok", "✓") if live["weekly_break"] else ("no", "✗")
        score += state == "ok"
        rows.append(row(state, label, sub(c["title"]), sub(c["note"])))
    v["check_rows"], v["check_score"] = "\n".join(rows), score

    # 价位梯：自动 + 手动，按价格降序，现价插入高亮
    levels = [
        (live["res60"], None, "60 日高点", ""),
        (live["sma30"], None, "30 日均线", ""),
        (live["ma200"], None, "200 日均线", ""),
        (live["low"], None, "本轮低点", f"{v['low_ym']}，周线收破 = 熊市延长"),
        (live["price"], "NOW", "现价", f"距本轮低点 {v['chg_low']}"),
    ]
    # 30 日低点和本轮低点或某个手动价位重合时不重复列
    if all(abs(live["sup30"] / x - 1) > 0.005 for x in [live["low"]] + [m["k"] for m in data["manual_levels"]]):
        levels.append((live["sup30"], None, "30 日低点", ""))
    levels += [(m["k"], m.get("label"), m["tag"], m.get("sub", "")) for m in data["manual_levels"]]
    lad = []
    for p, label, tag, s in sorted(levels, key=lambda x: -x[0]):
        cls = ' class="now"' if label == "NOW" else ""
        shown = k(p) if label in (None, "NOW") else label
        small = f" <small>{sub(s)}</small>" if s else ""
        lad.append(f'    <li{cls}><span class="lv num">{shown}</span><span class="tag">{tag}{small}</span></li>')
    v["ladder_rows"] = "\n".join(lad)
    # 给页面实时脚本用：手动价位（sub 已替换）与高点时间戳
    v["manual_levels_json"] = json.dumps(
        [{"k": m["k"], "label": m.get("label"), "tag": m["tag"], "sub": sub(m.get("sub", ""))} for m in data["manual_levels"]],
        ensure_ascii=False)
    v["ath_ts"] = int(live["ath_dt"].timestamp() * 1000)

    v["scenario_rows"] = "\n".join(
        f'    <div><div class="head"><span>{s["name"]}</span><span class="num">{s["pct"]}%</span></div>'
        f'<div class="meter {s["cls"]}"><i style="width:{s["pct"]}%"></i></div><p>{sub(s["text"])}</p></div>'
        for s in data["scenarios"])
    v["action_rows"] = "\n".join(
        f'    <li><span class="n">{i}</span><span>{sub(a)}</span></li>' for i, a in enumerate(data["actions"], 1))
    v["event_date"], v["event_text"] = data["event"]["date"], sub(data["event"]["text"])
    v["footer_notes"] = data["footer_notes"]

    history["fng"] = hist
    history.setdefault("price", {})[today] = live["price"]
    return v


def alerts(live):
    out = []
    if live["price"] < live["sup30"]:
        out.append(f"ALERT 跌破 30 日低点 {k(live['sup30'])}，现价 {k(live['price'])}")
    if live["weekly_break"]:
        out.append(f"ALERT 上周线收盘站上 {k(live['break_level'])}（转牛清单第 3 项）")
    if live["funding"] > 0.05:
        out.append(f"ALERT 费率过热 {live['funding']:+.3f}%")
    if live["price"] < live["low"] * 1.02:
        out.append(f"ALERT 逼近本轮低点 {k(live['low'])}")
    for b in live.get("broken", []):
        out.append(f"ALERT 判断前提失效：{b}")
    for b in live.get("flags", []):
        out.append(f"ALERT 待处理复核：{b}")
    total = live["liq_long"] + live["liq_short"]
    if live.get("liq_avg") and total > 3 * live["liq_avg"]:
        side = "多头" if live["liq_long"] > live["liq_short"] else "空头"
        out.append(f"ALERT 爆仓潮（OKX 样本）24h {usd_m(total)}，为 7 日均值 {usd_m(live['liq_avg'])} 的 {total / live['liq_avg']:.1f}×，{side}为主")
    return out


def main():
    data = json.loads(DATA.read_text())
    history = load_history()
    live = fetch()
    set_weekly_break(live, data)
    v = build(live, data, history)
    body = Template(TEMPLATE.read_text()).substitute(v)
    OUT.write_text(body)
    # Pages 版：去掉 body 里的 <title>、claude 专用 meta 和「打开实时版」入口，套完整文档壳
    pages_body = "\n".join(l for l in body.splitlines()
                           if not l.startswith("<title>") and "claude:viewport-fit-sides" not in l
                           and 'class="livelink"' not in l)
    OUT_PAGES.parent.mkdir(exist_ok=True)
    OUT_PAGES.write_text(PAGES_HEAD + "\n" + pages_body + "\n" + PAGES_TAIL)
    HISTORY.write_text(json.dumps(history, ensure_ascii=False, indent=1))

    print(f"已渲染 {OUT.name} + docs/index.html · {v['asof']}")
    print(f"价格 {v['price']} | 距高点 {v['chg_ath']} | 距低点 {v['chg_low']} | 第 {v['months']} 个月")
    print(f"费率 {v['funding']} | 多空比 {v['ls_ratio']} | OI60 {v['oi60']} | 恐贪 {v['fng']}")
    print(f"阻力 {v['res_k']} | SMA30 {v['sma30_k']} | 支撑 {v['sup_k']} | MA200 {v['ma200_k']}")
    print(f"爆仓 24h（OKX）多 {v['liq_long']} | 空 {v['liq_short']} | 最大 {v['liq_big']} | {v['liq_avg_note']}")
    print(f"爆仓区间 多 {v['liq_long_rng']} | 空 {v['liq_short_rng']} | Binance 账户 {v['bn_long']} | 大户 {v['top_long']} | 主动买卖 {v['taker']}")
    a = alerts(live)
    print("\n".join(a) if a else "无 ALERT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
