#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看板数据流水线 v2.2
- 持有池快照（poolFields）
- 日频榜单：先穿透收集→合并去重→一次快照（享阶梯折扣，避免跨榜重复计费）
- 大集合两段式：>bigBoardThreshold 时先用 preFilterFields（强度+节气）粗筛，
  幸存者再补剩余字段（条件为合取式，粗筛只剔除必然不合格者，无漏判）
- 缓存榜（右侧基金）：本地缓存 boardCacheMaxAgeDays 天（默认14，双周报告），
  缓存到期才重新穿透；年龄驱动，漏跑自愈
输出: data/<asOfDate>.json（pools + candidates + sources + asOfDate）+ meta.json
余额不足或接口失败立即终止（不重试付费接口）。
"""
import json, pathlib, urllib.request, urllib.parse, datetime, sys, time, os, re

BASE = pathlib.Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
API = "https://www.trendtrader.cn/apiData/data/"
KEY = os.environ.get("TREND_API_KEY") or CFG["apiKey"]
WEEK_CACHE = BASE / "data" / "_weekly_boards.json"


def call(endpoint, **params):
    # 加 _t 时间戳参数（cache-buster），尝试绕过 API 端可能的缓存层
    qs = urllib.parse.urlencode({"apiKey": KEY, "_t": int(time.time()), **params})
    req = urllib.request.Request(API + endpoint + "?" + qs,
                                 headers={"User-Agent": "trend-dashboard/2.2",
                                          "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def must_ok(d, endpoint):
    if d.get("code") != "00000":
        msg = (d.get("msg") or "")
        if "余额" in msg or "balance" in msg.lower():
            print("INSUFFICIENT_BALANCE: %s" % msg)
        else:
            print("API_ERROR %s: %s" % (endpoint, msg))
        sys.exit(2)


def balance():
    d = call("getAccountBalance", viewLevel="summary")
    must_ok(d, "getAccountBalance")
    return float(d["data"][0]["balance"])


def snapshot(tmids, fields):
    if not tmids:
        return []
    d = call("getTickerSnapshot", tmIds=",".join(map(str, tmids)),
             fields=",".join(fields))
    must_ok(d, "getTickerSnapshot")
    return d.get("data", [])


def penetrate(board_id):
    d = call("getComponentTicker", tmId=board_id)
    must_ok(d, "getComponentTicker")
    return d.get("data", [])


CATEGORY_PATTERNS = [
    # 顺序敏感：长模式在前，避免子串误匹配（如"港股央企红利"含"央企红利"）
    ("港股央企红利", ["港股央企红利", "港股通央企红利"]),
    ("央企红利", ["央企红利"]),
    ("港股红利", ["港股通高股息", "港股红利", "港股通红利"]),
    ("红利低波", ["红利低波"]),
    ("A500红利", ["A500红利"]),
    ("红利", ["红利", "高股息", "股息"]),
    ("银行", ["银行"]),
    ("科创债", ["科创债"]),
    ("信用债", ["信用债"]),
    ("公司债", ["公司债"]),
    ("城投债", ["城投债"]),
    ("国开债", ["国开债"]),
    ("地方债", ["地方债"]),
    ("国债政金债", ["国债", "政金债"]),
    ("短融", ["短融"]),
    ("货币", ["货币"]),
    ("纳指美股科技", ["纳指科技", "纳斯达克", "纳指", "标普信息科技", "海外科技"]),
    ("美股宽基", ["美国50", "美股", "标普500", "道琼斯"]),
    ("巴西", ["巴西"]),
    ("石油油气", ["石油", "油气", "原油"]),
    ("央企国企", ["央企", "国企"]),
    ("黄金", ["黄金"]),
    ("有色", ["有色"]),
]


def category_key(name):
    """按类别关键词归并同类基金（跟踪同一指数的不同公司产品视为同类）。"""
    for cat, pats in CATEGORY_PATTERNS:
        for p in pats:
            if p in name:
                return cat
    n = re.sub(r"(ETF|LOF|基金|联接|增强)", "", name)
    return n.strip() or name


def macro_key(cat):
    """二级大类归并：每个大类只挑最优秀一只，不全部列出。
    v3.4(12/21)：骄阳指令扩展行业归并——消费/食品饮料/医药/科技/芯片/新能源/军工等
    同行业ETF只推最强一只，避免重复展示+省API token。"""
    # 资产大类
    if "债" in cat or "短融" in cat:
        return "债券"
    if cat in ("红利低波", "A500红利", "央企红利", "港股央企红利", "港股红利", "红利"):
        return "红利"
    if "银行" in cat:
        return "银行"
    if "货币" in cat or "现金" in cat:
        return "货币"
    if cat in ("纳指美股科技", "美股宽基"):
        return "美股"
    if cat in ("石油油气", "能源化工"):
        return "能源"
    # 行业大类（12/21 骄阳指令）
    if "消费" in cat:
        return "消费"
    if "食品" in cat or "饮料" in cat:
        return "食品饮料"
    if "医药" in cat or "医疗" in cat or "生物" in cat:
        return "医药"
    if "科技" in cat or "人工智能" in cat:
        return "科技"
    if "芯片" in cat or "半导体" in cat:
        return "芯片半导体"
    if "新能源" in cat or "光伏" in cat or "碳中和" in cat:
        return "新能源"
    if "军工" in cat or "国防" in cat:
        return "军工"
    return cat


def dedupe(rows):
    """同类归并（两级）：先按细类（跟踪同一指数）去重，再按大类（债券/红利/
    银行/货币/美股/能源等资产大类）取强度最高者——每个大类只推一只。
    加 _cat（大类）/ _same（该大类内品种总数）自定义字段。幂等。"""
    fine = {}
    for r in rows:
        fine.setdefault(category_key(r.get("tickerName", "")), []).append(r)
    macro = {}
    for cat, g in fine.items():
        best = max(g, key=lambda r: (r.get("trendStrengthLocalCurr") or 0))
        best["_fine_cat"] = cat
        best["_fine_same"] = len(g)
        macro.setdefault(macro_key(cat), []).append(best)
    out = []
    for m, reps in macro.items():
        champion = max(reps, key=lambda r: (r.get("trendStrengthLocalCurr") or 0))
        champion["_cat"] = m
        champion["_same"] = sum(r.get("_fine_same", 1) for r in reps)
        out.append(champion)
    return out


def snapshot_smart(ids):
    """v3.1 基金口径两段式 + 同类归并：粗筛后按类别去重（每类取强度最高者
    为代表），仅对代表补全字段——避免同质化推荐且大幅降低补全成本。"""
    if not ids:
        return {}
    pre = snapshot(ids, CFG["preFilterFields"])
    F = CFG["filters"]
    survivors = [r for r in pre
                 if r.get("isTrendRightSide")
                 and (r.get("trendTemperatureCurr") or "") in F["industryTempAllowed"]
                 and (r.get("trendStrengthLocalCurr") or 0) >= F["strengthMin"]]
    if not survivors:
        return {}
    reps = [r["tmId"] for r in dedupe(survivors)]
    pre_by_id = {r["tmId"]: r for r in pre}
    merged = {}
    for r in snapshot(reps, CFG["candidateFields"]):
        m = dict(pre_by_id.get(r["tmId"], {}))
        m.update(r)
        merged[r["tmId"]] = m
    return merged


def main():
    held = CFG["held"]
    watch = CFG.get("watch", [])
    boards_daily = CFG.get("boardsDaily", CFG.get("leaderboards", []))
    boards_cached = CFG.get("boardsCached", CFG.get("boardsWeekly", []))
    board_names = CFG.get("boardNames", {})
    max_age = CFG.get("boardCacheMaxAgeDays", 14) * 86400

    (BASE / "data").mkdir(exist_ok=True)

    status = call("getUpdateStatus")
    must_ok(status, "getUpdateStatus")
    # 诊断：打印 getUpdateStatus 完整返回，确认接口真实 asOfDate 和 updateDt
    print("DIAG getUpdateStatus: %s" % json.dumps(status, ensure_ascii=False)[:800])
    bal0 = balance()
    print("DIAG balance=%.3f" % bal0)

    pools = snapshot(held + watch, CFG["poolFields"]) if (held or watch) else []
    # 诊断：打印持仓快照的 asOfDate 及完整字段（查 API 返回结构是否变化）
    if pools:
        print("DIAG pools[0] asOfDate=%s tickerName=%s" % (
            pools[0].get("asOfDate"), pools[0].get("tickerName")))
        # 打印所有日期类字段
        date_fields = {k: v for k, v in pools[0].items() if "date" in k.lower() or "asof" in k.lower() or "update" in k.lower() or "Dt" in k}
        print("DIAG pools[0] date_fields=%s" % json.dumps(date_fields, ensure_ascii=False))
        # 打印完整 keys
        print("DIAG pools[0] keys=%s" % list(pools[0].keys()))
    else:
        print("DIAG pools 为空！getTickerSnapshot 可能返回了空数据")

    # ---- 日频榜：穿透→合并去重→智能快照
    daily_ids, sources = [], {}
    for b in boards_daily:
        bname = board_names.get(str(b), str(b))
        for x in penetrate(b):
            tid = x["tmId"]
            if tid not in sources:
                daily_ids.append(tid)
                sources[str(tid)] = []
            if bname not in sources[str(tid)]:
                sources[str(tid)].append(bname)
    candidates = snapshot_smart(daily_ids)

    # ---- 缓存榜（双周）：年龄驱动刷新
    if boards_cached:
        cached_data, use_cache = None, False
        if WEEK_CACHE.exists():
            try:
                cached_data = json.loads(WEEK_CACHE.read_text(encoding="utf-8"))
                use_cache = (time.time() - cached_data.get("fetchedTs", 0)) < max_age
            except Exception:
                use_cache = False
        if not use_cache:
            cached_data = {"fetchedTs": time.time(), "rows": [], "sources": {}}
            cached_ids, cached_src = [], {}
            for b in boards_cached:
                bname = board_names.get(str(b), str(b))
                for x in penetrate(b):
                    tid = x["tmId"]
                    if tid not in cached_src:
                        cached_ids.append(tid)
                        cached_src[str(tid)] = []
                    if bname not in cached_src[str(tid)]:
                        cached_src[str(tid)].append(bname)
            for tid, row in snapshot_smart(cached_ids).items():
                cached_data["rows"].append(row)
            cached_data["sources"] = cached_src
            WEEK_CACHE.write_text(json.dumps(cached_data, ensure_ascii=False),
                                  encoding="utf-8")
        for row in dedupe(cached_data.get("rows", [])):
            tid = row.get("tmId")
            if tid is None:
                continue
            if tid not in candidates:
                candidates[tid] = row
            for nm in cached_data.get("sources", {}).get(str(tid), []):
                sources.setdefault(str(tid), [])
                if nm not in sources[str(tid)]:
                    sources[str(tid)].append(nm)

    bal1 = balance()
    cand_list = dedupe(list(candidates.values()))
    # 取所有数据中最大的 asOfDate（避免单只 ticker 缓存未刷新导致整体 asOf 停在旧日期）
    as_of = "unknown"
    all_dates = sorted({r.get("asOfDate") for r in pools + cand_list
                        if r.get("asOfDate")})
    if all_dates:
        as_of = all_dates[-1]  # 取最新日期

    out = {"asOfDate": as_of, "discipline": CFG["disciplineVersion"],
           "heldIds": held, "watchIds": watch,
           "pools": pools, "candidates": cand_list, "sources": sources}
    (BASE / "data").mkdir(exist_ok=True)
    (BASE / "data" / ("%s.json" % as_of)).write_text(
        json.dumps(out, ensure_ascii=False), encoding="utf-8")

    meta = {"asOfDate": as_of,
            "pools": len(pools),
            "cand": len(cand_list),
            "cost": round(bal0 - bal1, 3),
            "balance": round(bal1, 3),
            "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
    (BASE / "meta.json").write_text(json.dumps(meta, ensure_ascii=False),
                                    encoding="utf-8")
    print("OK asOf=%s pools=%d cand=%d cost=%.3f bal=%.3f"
          % (as_of, len(pools), len(cand_list), meta["cost"], bal1))


if __name__ == "__main__":
    main()
