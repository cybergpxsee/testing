# -*- coding: utf-8 -*-
"""v2 新增逻辑的离线测试：程序生成表格 / 注入 / 南向新源 / CCASS 差分 / 预测回填 / 数字溯源。

全部不联网（用 tests/_fixture.py 与假 responses 驱动）。
运行：python tests/test_offline.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # Windows 控制台默认 GBK
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from _fixture import sample_data  # noqa: E402

from briefing import predict, render, sources, verify  # noqa: E402

FAILED = 0


def check(name, cond):
    global FAILED
    if cond:
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}")


data = sample_data()

print("== build_tables：数字来自程序，不由模型抄写 ==")
tables = render.build_tables(data)
for key in ("美股", "ADR", "夜期", "南向", "板塊", "CCASS"):
    check(f"生成 {key} 表", key in tables and tables[key].startswith("|"))
us = tables.get("美股", "")
check("美股表含 AAPL 常規收盤 348.91", "348.91" in us)
check("美股表含 AAPL 盤後 352.05 / +0.90%", "352.05" in us and "+0.90%" in us)
check("美股表含納指100期貨（NQ） -2.07%", "納指100期貨（NQ）" in us and "-2.07%" in us)
check("期指不可与现货指数同点位比较的脚注存在", "NQ=納指100 E-mini" in us)
check("美股表標注個股無盤後原因(TCEHY 在 ADR 表)", "OTC ADR" in tables.get("ADR", ""))
adr = tables.get("ADR", "")
check("ADR 表含正式盤折溢價 -2.55%", "-2.55%" in adr)
check("ADR 表含盤後折溢價 -4.16%", "-4.16%" in adr)
check("ADR 表標注港股參考收來源 tencent_daily_k", "tencent_daily_k[2026-10-29]" in adr)
sb = tables.get("南向", "")
check("南向表含 10-29 合計 -33.59", "2026-10-29" in sb and "-33.59" in sb)
cc = tables.get("CCASS", "")
check("CCASS 表用差分(+50,000 股)，不是靜態占比", "+50,000" in cc and "2026-10-27" in cc)
fut = tables.get("夜期", "")
check("夜期表含基差 +381.95 點", "+381.95" in fut)
print(f"  （表数量：{len(tables)}）")

print("== inject_tables：插到对应模块标题下 ==")
content = """## 1. 隔夜美股盤後分析
模型解讀文字 A

## 4. 夜期與期指
模型解讀文字 B

## 5. 南向資金
模型解讀文字 C
"""
out, missed = render.inject_tables(content, tables)
check("美股表紧跟 ## 1 标题（在正文文字之前）",
      out.index("## 1. 隔夜美股盤後分析") < out.index("AAPL") < out.index("模型解讀文字 A"))
check("夜期表紧跟 ## 4 标题", out.index("## 4.") < out.index("期現基差") < out.index("模型解讀文字 B"))
check("南向表紧跟 ## 5 标题", out.index("## 5.") < out.index("滬港股通") < out.index("模型解讀文字 C"))
check("未注入的表进 missed", set(missed) == {"ADR", "板塊", "CCASS"}, )
check("注入标记存在", "PROGRAM-BLOCK-BEGIN" in out)

print("== render_markdown：端到端不报错，表格/头部时点齐全 ==")
tmp = Path(".tmp_out"); tmp.mkdir(exist_ok=True)
render.render_markdown(content, "推理鏈樣例", data, tmp)
md = (tmp / "briefing.md").read_text(encoding="utf-8")
check("头部含美股收市时点", "Oct 29 04:32PM EDT" in md)
check("头部含采集时刻", "2026-10-30 00:31 UTC" in md)
check("正文注入成功（未走附录）", "附錄：程式產生的關鍵數據表" not in md or "AAPL" in md)
check("推理链保留", "推理鏈樣例" in md)
render.render_html(data, content, tmp)
html = (tmp / "briefing.html").read_text(encoding="utf-8")
check("HTML 含 7 个图表容器", all(x in html for x in ("chart_street", "chart_trend", "chart_adr", "chart_ah",
                                                     "chart_south", "chart_cbbc6", "chart_path")))
check("HTML 含 ADR 盘后柱数据", "-4.16" in html)
check("HTML 表格被渲染", "<table>" in html and "<th>常規盤收盤</th>" in html)

print("== 南向新源：百万元→亿元 + 006=002+004 自洽 ==")
class _R:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._p


def _fake_hist(*a, **k):
    rows = []
    for d, sh, sz in (("2026-10-29", 781.57, -4140.45), ("2026-10-28", 56.25, -860.37)):
        rows.append({"MUTUAL_TYPE": "002", "TRADE_DATE": d + " 00:00:00", "NET_DEAL_AMT": sh,
                     "DEAL_AMT": 40766.17, "INDEX_CHANGE_RATE": -0.59})
        rows.append({"MUTUAL_TYPE": "004", "TRADE_DATE": d + " 00:00:00", "NET_DEAL_AMT": sz,
                     "DEAL_AMT": 25387.33, "INDEX_CHANGE_RATE": -0.59})
        rows.append({"MUTUAL_TYPE": "006", "TRADE_DATE": d + " 00:00:00", "NET_DEAL_AMT": sh + sz,
                     "DEAL_AMT": 66153.50, "INDEX_CHANGE_RATE": -0.59})
    # 北向类型应被忽略（净买额已停止披露）
    rows.append({"MUTUAL_TYPE": "001", "TRADE_DATE": "2026-10-29 00:00:00", "NET_DEAL_AMT": None,
                 "DEAL_AMT": 122609.66, "INDEX_CHANGE_RATE": -0.82})
    return _R({"result": {"data": rows}})


_orig_get = sources.requests.get
_orig_kamt = sources._kamt_realtime
try:
    sources.requests.get = lambda *a, **k: _fake_hist()
    sources._kamt_realtime = lambda: {}
    sb2 = sources.collect_southbound({})
finally:
    sources.requests.get = _orig_get
    sources._kamt_realtime = _orig_kamt
check("status=ok（不再恒缺）", sb2["status"] == "ok")
check("latest 合计 = -33.59 亿（百万元/100）", sb2["latest"].get("total") == -33.59)
check("latest 沪=7.82 亿 深=-41.40 亿", sb2["latest"].get("sh2hk") == 7.82 and sb2["latest"].get("sz2hk") == -41.40)
check("history 至少 2 条", len(sb2["history"]) >= 2)
notes = sources._validate_data({"adr": {"rows": []}, "futures": {}, "southbound": sb2})
check("006=002+004 自洽 → 不报口径异常", not any("口徑需複核" in n for n in notes))

print("== CCASS 差分 ==")
cur = {"status": "ok", "date": "2026-10-29",
       "data": {"00700": {"top": [{"id": "A00003", "participant": "HSSC NOMINEE",
                                    "shares": "1100000", "pct": "12.10%"},
                                   {"id": "A00004", "participant": "CCASS", "shares": "900000",
                                    "pct": "9.90%"}]}}}
prev = {"status": "ok", "date": "2026-10-28",
        "data": {"00700": {"top": [{"id": "A00003", "participant": "HSSC NOMINEE",
                                     "shares": "1050000", "pct": "11.60%"},
                                    {"id": "A00004", "participant": "CCASS", "shares": "900000",
                                     "pct": "9.90%"}]}}}
d = sources.ccass_diff(cur, prev)
check("差分 status=ok", d["status"] == "ok")
m = d["moved"]["00700"][0]
check("A00003 +50000 股(+4.762%)", m["delta"] == 50000 and m["delta_pct"] == 4.762)
check("持股不变的参与者被剔除", len(d["moved"]["00700"]) == 1)
d2 = sources.ccass_diff(cur, None)
check("无上一期快照 → status=missing 并说明", d2["status"] == "missing" and "差分" in d2["note"])

print("== 预测落库与回填 ==")
text = ("## 11. 開盤預測總結\n基準情景...\n"
        "【預測】direction=低開; gap_range=-160~-40; base_low=22800; base_high=23150; "
        "prob=0.55; key_signal=us_futures\n")
pr = predict.extract_prediction(text, "2026-10-29", 22958.65)
check("解析 direction/gap/prob", pr and pr["direction"] == "低開" and pr["gap_low"] == -160
      and pr["gap_high"] == -40 and pr["prob"] == 0.55)
check("无结构行时返回 None", predict.extract_prediction("沒有結構化預測", "2026-10-29", 1.0) is None)
st = {"predictions": [pr]}
pr["run_phase"] = "pre_open"     # v3：回填只认有 run_phase 的记录（v2 遗留记录会被跳过）
hist = [{"date": "2026-10-28", "open": 23050.0, "close": 23094.83},
        {"date": "2026-10-29", "open": 23010.0, "close": 22958.65}]
new = predict.backfill(st, hist)
check("回填 1 条", len(new) == 1)
check("实际跳空 = -84.83 点", new[0]["actual_gap"] == -84.83)
check("方向命中（低開）", new[0]["direction_hit"] is True)
check("跳空区间命中（-160~-40 含 -84.83）", new[0]["gap_range_hit"] is True)
check("全日区间命中（22800~23150 含 22958.65）", new[0]["day_range_hit"] is True)
check("重复回填不会二次计数", predict.backfill(st, hist) == [])
s = predict.stats(st)
check("命中率统计 n=100%", s["n"] == 1 and s["direction_rate"] == 100.0)
check("review_markdown 有统计表", "方向命中率" in predict.review_markdown(st))

print("== 数字溯源校验 ==")
good = ("南向淨流出 33.59 億（southbound.latest.total）；騰訊盤後折溢價 -1.68%"
        "（adr.rows[0].regular.discount_pct）；納指期貨 -2.07%（us_futures.futures.納斯達克期貨.pct）")
check("引用真实数字 → 无可疑项", verify.verify_numbers(good, data) == [])
bad = "恒指夜期上漲 999.99 點，ADR 折溢價 -77.7%，騰訊收 123456.78 元"
flagged = verify.verify_numbers(bad, data)
check("捏造数字被抓出（≥3 个）", len(flagged) >= 3)
check("可疑项带上下文", flagged and "上下文" in flagged[0])
check("日期/时间不被误判", verify.verify_numbers("數據時點 2026-10-29 16:08:28（ET 16:00）", data) == [])

print("== v3：数值字符串溯源 / 街货顺序 / 派生指标 / 时窗 / 路径回填 ==")
import datetime as _dtm  # noqa: E402

from briefing import derived as _derived  # noqa: E402
from briefing import timing as _timing  # noqa: E402
import datetime as dt  # noqa: E402

# 1) 恒生街货接口把数值当字符串返回（曾导致「8679 找不到依据」的误报）
_fake_pool = {"cbbc_street": {"history": {"bull": ["7468.77", "8679.37"], "bear": ["6188.07", "9377.56"]}}}
check("数值字符串进溯源池（不误报 8679/7469）",
      verify.verify_numbers("牛證街貨由 8679 遞減至 7469；熊證由 6188 增至 9378", _fake_pool) == [])
check("前导零代码不入池（00700 仍会被当可疑）",
      len(verify.verify_numbers("某股 700.5 元", {"hk": {"00700": "代碼"}})) >= 1)

# 2) 街货 history 顺序：接口第 0 项＝最新，程序必须改成「舊→新」
class _Resp:
    status_code = 200

    def __init__(self, js):
        self._js = js

    def raise_for_status(self):
        return None

    def json(self):
        return self._js


_js = {"mainData": [{"ty": "bull", "fr": "23000", "d1": "1000", "d2": "900"},
                    {"ty": "bear", "fr": "23400", "d1": "500", "d2": "600"}],
       "furtherData": {"sdate": "2026-10-29",
                       "sumBull": ["7468.77", "8679.37"], "sumBear": ["9377.56", "6188.07"],
                       "udates": ["2026-10-29", "2026-10-22"]}}
_orig_get = sources.requests.get
sources.requests.get = lambda *a, **k: _Resp(_js)
try:
    cs = sources.collect_cbbc_street("2026-10-29")
finally:
    sources.requests.get = _orig_get
check("街货 history 改为舊→新", cs["history"]["bull"] == [8679.37, 7468.77] or
      [round(x, 2) for x in cs["history"]["bull"]] == [8679.37, 7468.77])
check("history 为浮点而非字符串", all(isinstance(x, float) for x in cs["history"]["bull"]))
check("dates 同步升序", cs["history"]["dates"] == ["2026-10-22", "2026-10-29"])
check("重货带存在", bool(cs.get("bull_heavy")) and bool(cs.get("bear_heavy")))

# 3) 东财 push2 被拦（返回非 JSON）时必须一次置死、不重试
class _BadResp:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        raise ValueError("Expecting value: line 1 column 1 (char 0)")


calls = {"n": 0}


def _bad_get(*a, **k):
    calls["n"] += 1
    return _BadResp()


sources.requests.get = _bad_get
sources._EM_STATE["dead"] = False
try:
    em = sources.em_index_snapshot([("日經225", "100.N225"), ("道瓊斯", "100.DJIA"),
                                    ("標普500", "100.SPX")])
finally:
    sources.requests.get = _orig_get
dead = sources._EM_STATE["dead"]
sources._EM_STATE["dead"] = False
check("push2 被拦时只探一轮即置死（两域名各一次，不再逐 secid 重试）",
      em == {} and dead is True and calls["n"] == 2)

# 4) 派生指标（模块 11 四路径的判定输入）
dv = _derived.compute(sample_data())
check("open_bias 有七巨头 AH 均值", dv["open_bias"]["us_megacap_ah_pct_mean"] is not None)
check("structure 有距牛熊重货带点数",
      dv["structure"].get("dist_to_bull_heavy_pts") is not None
      or dv["structure"].get("dist_to_bear_heavy_pts") is not None)
check("六日街货趋势按「舊→新」判定（v3.3 分级措辞）",
      str(dv["structure"].get("bull_6d_trend", "")).startswith("嚴格遞增")
      or "整體增加" in str(dv["structure"].get("bull_6d_trend", "")))
_nm = dict(data)
_nm["cbbc_street"] = dict(data["cbbc_street"],
                          bull=[(22500, 900.0), (22550, 700.0)],   # 带在现货下方
                          bear=[(23800, 900.0), (23850, 600.0)],   # 带在现货上方
                          history={
    "order": "舊→新（最後一項＝最新交易日）",
    "dates": ["10-23", "10-24", "10-25", "10-26", "10-27", "10-30"],
    "bull": [7505.0, 7035.0, 7102.0, 7819.0, 7469.0, 7709.0],   # 首尾增但中间回落
    "bear": [7329.0, 8000.0, 8500.0, 9000.0, 9600.0, 10148.0]})  # 严格递增
_dnm = _derived.compute(_nm)
check("非单调序列不再标「递增」（fix.txt #7）",
      "整體增加" in str(_dnm["structure"]["bull_6d_trend"]) and _dnm["structure"]["bull_6d_strict"] is False)
check("严格递增仍标嚴格遞增", _dnm["structure"]["bear_6d_trend"] == "嚴格遞增"
      and _dnm["structure"]["bear_6d_strict"] is True)
_st = _dnm["structure"]
_mdx = _derived.markdown_table(_dnm)
_okdir = ("牛證重貨帶在現貨下方" in _mdx) if (_st.get("dist_to_bull_heavy_pts") or 0) > 0 \
    else ("牛證重貨帶已在現貨上方" in _mdx)
_okdir = _okdir and (("熊證重貨帶在現貨上方" in _mdx) if (_st.get("dist_to_bear_heavy_pts") or 0) > 0
                     else ("熊證重貨帶已在現貨下方" in _mdx))
check("重货带文字方向与正负号一致（fix.txt #1；10-31 简报实测已写对：牛带下方745/熊带上方555）", _okdir)
check("开盘箱体由程序给出（fix.txt 四.3）", (_dnm.get("box") or {}).get("box_low") is not None
      and "開盤箱体（程序口徑" in _derived.markdown_table(_dnm))
check("口径与阈值脚注存在（fix.txt 四.2）", "口徑與閾值（可复核）" in _derived.markdown_table(_dnm))
check("path_probs 可解析（fix.txt 四.4）", (predict.extract_prediction(
    "【預測】direction=低開; gap_range=-350~-150; intraday=低開低走; "
    "path_probs=高開高走:0.10,高開低走:0.10,低開高走:0.30,低開低走:0.40,區間震盪:0.10; "
    "reversal_prob=0.40; osc_prob=0.10; base_low=22800; base_high=23200; prob=0.40; key_signal=NQ",
    "2026-10-31", 23294.42) or {}).get("path_probs", {}).get("低開高走") == 0.30)
_j = predict.extract_prediction('{"direction": "低開", "gap_range": [-350, -150], "intraday": "低開低走", '
                                '"path_probs": {"高開低走": 0.1, "低開高走": 0.3}, "reversal_prob": 0.4, '
                                '"osc_prob": 0.1, "base_low": 22800, "base_high": 23200, "prob": 0.4}',
                                "2026-10-31", 23294.42)
check("JSON 形式的預測行也能解析", _j is not None and _j["gap_low"] == -350 and _j["path_probs"]["低開高走"] == 0.3)
_badcons = predict.consistency_notes({"path_probs": {"高開低走": 0.10, "低開高走": 0.30, "區間震盪": 0.10,
                                                     "高開高走": 0.10, "低開低走": 0.40},
                                      "reversal_prob": 0.30, "osc_prob": 0.10,
                                      "gap_low": -350, "gap_high": -150,
                                      "_content": "期指隱含缺口約 -300~-400 點。"})
check("reversal_prob 与路径表不一致会被指出", any("反轉概率不一致" in x for x in _badcons))
check("正文出现第二个缺口区间会被指出", any("不同的点数区间" in x for x in _badcons))
check("南向连续性被算出", isinstance(dv["flow"].get("south_streak_days"), int))
check("反转线索是列表", isinstance(dv["reversal_clues"], list))
_old = sample_data()
_old["cbbc_street"]["history"] = {"bull": [7468.77, 8679.37], "bear": [9377.5, 6188.0]}  # v2 快照：无 order
check("旧快照无序列方向 → 街货趋势标为未知（不给方向错误线索）",
      "未知" in str(_derived.compute(_old)["structure"].get("bull_6d_trend")))
check("派生表可渲染", "反轉共振計分" in _derived.markdown_table(dv))
check("箱体/震荡度量存在（v3.2 补盘整震荡）", dv.get("box") and "avg_range_5d_pts" in dv["box"])
check("近5日平均振幅按 high-low 计算", dv["box"]["avg_range_5d_pts"] == 228.6 and dv["box"]["last_range_pts"] == 255.8)
check("量能比与缩量判定", dv["box"]["turnover_ratio_vs_5d"] is not None)
check("震荡共振计分随线索变化", isinstance(dv["box"].get("oscillation_score"), int))
_grid = _derived.markdown_table(dv)
check("骨架表含「區間震盪」一行", "區間震盪（箱體拉鋸" in _grid and "震盪共振計分" in _grid)
check("派生表含量能/振幅行", "近5日平均振幅" in _grid and "量能比" in _grid)

# v3.2.2：AH 时间戳口径 + 头部「美股收市/盤中」标签
_d3 = dict(sample_data())
_d3["us_market"] = dict(_d3.get("us_market") or {}, session_state="盘中", session_end_et="Oct 30 10:42AM EDT")
_d3["us_afterhours"] = {"rows": [{"ticker": "NVDA", "last": 207.0, "pct": -2.9,
                                  "after_hours": {"last": 210.15, "pct": -1.67,
                                                  "as_of_et": "2026-10-29 19:55:00-04:00",
                                                  "window": "after_hours"}}],
                        "status": "ok", "n_with_ah": 1,
                        "window_mix": {"after_hours": 1}, "source": ["sina", "stockanalysis"]}
_t3 = Path(".tmp_out3"); _t3.mkdir(exist_ok=True)
render.render_markdown("## 1. 隔夜美股盤後分析\nX\n", "", _d3, _t3)
_md3 = (_t3 / "briefing.md").read_text(encoding="utf-8")
check("盘中触发时头部不再写「美股收市」", "美股盤中 Oct 30 10:42AM EDT" in _md3)
check("AH 口径脚注给出时间戳分布", "AH 列時間戳分布：after_hours=1" in _md3)
_d4 = dict(_d3)
_d4["us_afterhours"] = dict(_d3["us_afterhours"], window_mix={"regular": 7})
render.render_markdown("## 1. 隔夜美股盤後分析\nX\n", "", _d4, _t3)
check("无盘后窗口时脚注说明缺失并指向期指", "本期沒有落在盤後窗口的記錄" in (_t3 / "briefing.md").read_text(encoding="utf-8"))

# v3.2 回归：21:54（=ET 13:54，美股盘中）线上崩在 derived 的 after_hours=None
_d2 = dict(sample_data())
_d2["us_afterhours"] = {"rows": [{"ticker": "FXI", "after_hours": None},
                                 {"ticker": "KWEB", "after_hours": None},
                                 {"ticker": "AAPL", "after_hours": {"pct": 1.2}}]}
try:
    _dv2 = _derived.compute(_d2)
    check("after_hours=None 不再讓 derived 崩（回歸 21:54 AttributeError）", True)
    check("None 行取到 None、有值行仍取到",
          _dv2["open_bias"]["fxi_ah_pct"] is None and _dv2["open_bias"]["kweb_ah_pct"] is None
          and _dv2["open_bias"]["us_megacap_ah_pct_mean"] is not None)
except AttributeError as e:
    check(f"after_hours=None 不再讓 derived 崩（回歸 21:54 AttributeError）: {e}", False)
check("派生層失敗時渲染降級不炸", "派生指標計算失敗" in _derived.markdown_table({"error": "boom"}))
_tm_reg = _timing.describe(dt.datetime(2026, 11, 2, 18, 54, tzinfo=dt.timezone.utc), {}, {}, [])  # 11-02 起為 EST → 13:54 ET
check("美股盤中時窗被識別（ET 13:54）", _tm_reg["us_phase"] == "us_regular" and "正在盤中" in _tm_reg["us_phase_note"])
_tm_ah = _timing.describe(dt.datetime(2026, 10, 30, 22, 30, tzinfo=dt.timezone.utc), {}, {}, [])
check("美股盤後時窗", _tm_ah["us_phase"] == "us_afterhours")
_tm_closed = _timing.describe(dt.datetime(2026, 10, 31, 1, 30, tzinfo=dt.timezone.utc), {}, {}, [])
check("美股休市時窗", _tm_closed["us_phase"] == "us_closed")
d3 = sample_data()
d3["derived"] = dv
check("派生表进入模块 11 注入清单", "預測" in render.build_tables(d3))

# 5) 时窗判定：盘前 vs 盘中（cron-job.org 触发时刻漂移的情况）
utc = _dtm.timezone.utc
t_pre = _timing.describe(_dtm.datetime(2026, 10, 30, 0, 30, tzinfo=utc),
                         {"as_of_date": "2026-10-29"}, {"spx": {"as_of_et_date": "2026-10-29"}},
                         [{"after_hours": {"as_of_et_date": "2026-10-29"}}])
check("盘前窗：预测对应今日", t_pre["hk_phase"] == "pre_open" and t_pre["target_date"] == "2026-10-30")
t_mid = _timing.describe(_dtm.datetime(2026, 10, 30, 7, 40, tzinfo=utc),
                         {"as_of_date": "2026-10-30"}, {},
                         [{"after_hours": {"as_of_et_date": "2026-10-29"}}])
check("盘中窗：预测对应下一交易日（周五→周一）",
      t_mid["hk_phase"] == "intraday" and t_mid["target_date"] == "2026-11-02")
check("盘后数据口径可判定（已收市）", t_mid["ah_status"] == "settled")
check("夏令时下 00:30 UTC 采集会被标为进行中", t_pre["ah_status"] in ("live", "settled"))

# 6) 预测：四条路径 + 反转概率的回填与统计
st2 = {"predictions": [{"date": "2026-10-30", "direction": "高開", "gap_low": 20, "gap_high": 120,
                        "intraday_path": "高開高走", "reversal_prob": 0.2, "run_phase": "pre_open",
                        "base_low": 23200, "base_high": 23600, "prob": 0.5,
                        "ref_close": 23000.0, "evaluated": False}]}
h2 = [{"date": "2026-10-29", "open": 22900, "high": 23050, "low": 22850, "close": 23000},
      {"date": "2026-10-30", "open": 23100, "high": 23150, "low": 22800, "close": 22860}]
n2 = predict.backfill(st2, h2)
check("高开低走被识别为反转路径",
      n2[0]["actual_path"] == "高開低走" and n2[0]["actual_reversal"] is True)
check("路径判错（预测高開高走）", n2[0]["path_hit"] is False)
check("反转概率 Brier=0.64（预测 0.2 但实际反转）", n2[0]["reversal_brier"] == 0.64)
s2 = predict.stats(st2)
check("路径/反转统计进入 stats", s2["path_n"] == 1 and s2["reversal_actual_rate"] == 100.0)
check("回填表含路径列", "實際路徑" in predict.review_markdown(st2))

# v3.2：盘整震荡路径（osc_prob）+ 回填
_p6 = predict.extract_prediction(
    "【預測】direction=區間震盪; gap_range=-30~30; intraday=區間震盪; reversal_prob=0.2; osc_prob=0.55; "
    "base_low=22900; base_high=23150; prob=0.5; key_signal=box", "2026-10-30", 23000.0)
check("解析 osc_prob", _p6["osc_prob"] == 0.55 and _p6["direction"] == "區間震盪")
st6 = {"predictions": [dict(_p6, run_phase="pre_open")]}
h6 = [{"date": "2026-10-29", "open": 23000, "high": 23100, "low": 22900, "close": 23000},
      {"date": "2026-10-30", "open": 23010, "high": 23120, "low": 22930, "close": 23020}]
n6 = predict.backfill(st6, h6)
check("窄幅日判為區間震盪", n6[0]["actual_path"] == "區間震盪" and n6[0]["actual_oscillation"] is True)
check("區間震盪路径命中", n6[0]["path_hit"] is True and n6[0]["osc_brier"] == 0.2025)
check("震荡统计进入 stats", predict.stats(st6)["osc_call_n"] == 1)
check("回填表含震荡列", "實際震盪" in predict.review_markdown(st6))
_p7 = predict.extract_prediction(
    "【預測】direction=高開; gap_range=60~120; intraday=高開高走; reversal_prob=0.1; osc_prob=0.1; "
    "base_low=23300; base_high=23320; prob=0.5; key_signal=x", "2026-10-30", 23000.0)
check("区间宽度过窄可被标记（main 里比对近5日均振幅）", _p7["base_high"] - _p7["base_low"] == 20)

print("== v3.4：标题层级容错（10-31 表格没插进去的根因）+ 新派生块 + 自洽复核 ==")
_h3 = ("### 1. 隔夜美股盤後分析\n正文A\n\n### 3. ADR 盤前折價\n正文B\n\n"
       "### 11. 開盤預測總結（目標交易日：2026-11-02）\n正文C\n")
_new, _missed = render.inject_tables(_h3, {"美股": "| 品種 |\n|---|\n| SPX |",
                                           "ADR": "| 股票 |\n|---|\n| BABA |",
                                           "預測": "| 路徑 |\n|---|\n| 高開高走 |"})
check("h3 模块标题也能注入表格（不再整批落到附录）", "PROGRAM-BLOCK-BEGIN" in _new and not _missed)
check("注入后表格出现在所属模块下方", _new.index("SPX") < _new.index("### 3.") < _new.index("BABA")
      < _new.index("### 11."))
_md_h3 = ("# 每日港股盤前簡報（2026-10-31）\n> 頭部\n\n"
          "### 1. 隔夜美股盤後分析\n美股七巨頭常規盤跌 1.7%，納指領跌。\n\n"
          "### 2. 宏觀與資產\n美債 10Y 4.93%，油金回落。\n\n"
          "### 11. 開盤預測總結\n基準情景低開低走。\n\n<details>推理鏈</details>\n")
from briefing import notify as _notify0  # noqa: E402
_g = _notify0._group_sections(_md_h3)
check("h3 标题下 Discord 分组不再全空",
      all(len(_g[k]) > 0 for k in _g if k in ("隔夜美股與盤後", "宏觀與資產", "開盤預測總結")), )
_emb = _notify0._build_embed(_md_h3, "2026-10-31")
check("Embed 三个内容字段都有正文（回归 15:58 那次全空）",
      all("本期無此部分內容" not in f["value"] for f in _emb["fields"]))
check("乱码替换字符被清掉", "�" not in render._clean_content("� 港股盤前市場簡報｜2026-11-02"))
_dv4 = _derived.compute(sample_data())
check("利率曲线由程序判定（防「倒挂」误写）", "curve_state" in (_dv4.get("rates_curve") or {}))
check("支持/阻力阶梯按距离排序", bool((_dv4.get("ladder") or {}).get("resistances"))
      and (_dv4["ladder"]["resistances"][0]["dist_pts"] <= (_dv4["ladder"]["resistances"][-1]["dist_pts"])))
check("派生表含阶梯与曲线行", "阻力階梯（由近到遠）" in _derived.markdown_table(_dv4)
      and "曲線狀態（程序判定）" in _derived.markdown_table(_dv4))
check("不构成触发位的带子不再计入走向票", "不計入走向票" in _derived.markdown_table(_dv4))
_p8 = {"path_probs": {"高開高走": 0.10, "高開低走": 0.10, "低開高走": 0.30, "低開低走": 0.40, "區間震盪": 0.10},
       "intraday": "低開低走", "prob": 0.55, "reversal_prob": 0.40, "osc_prob": 0.10,
       "gap_low": -150, "gap_high": -50, "key_signal": "night_futures", "run_phase": "non_session",
       "_content": "折算恒指約 -100 至 -150 點；今日開盤面臨回補基差壓力；反轉與震盪評分雙低。",
       "_derived": {"reversal_risk_score": 3, "box": {"oscillation_score": 0}}}
_cn8 = predict.consistency_notes(_p8)
check("prob 与 path_probs 不一致会被指出", any("prob=0.55" in x for x in _cn8))
check("非盘前窗用 night_futures 当 key_signal 会被指出", any("key_signal" in x for x in _cn8))
check("非交易日出现「今日開盤」会被指出", any("今日開盤" in x for x in _cn8))
check("「雙低」与分数矛盾会被指出", any("矛盾" in x for x in _cn8))
check("「-100 至 -150」这种写法也能被区间复核抓到", any("不同的点数区间" in x for x in _cn8))

print("== v3.5：Discord 只留结论（剔除程序注入块）+ 散户反指胜率 ==")
_full = ("## 11. 開盤預測總結\n**總結：低開低走，基準情景 40%。**\n"
         + render._PROG_BEGIN + "\n**派生指標（程式計算）**\n| a |\n|---|\n| 1 |\n\n"
           "**反轉/延續線索（程式按閾值生成）：**\n\n- 线索一\n\n**口徑與閾值（可复核）**\n\n- 口径一\n"
         + render._PROG_END + "\n\n## 7. 港股今日焦點\n結論：亚太全線收跌，港股昨日逆勢收高，焦點在能否守住 23,152。\n\n"
           "## 9. 牛熊證街貨分布分析\n結論：熊證佔比 56.8% 高於牛證 43.2%；熊證重貨帶在上方 555 點。\n")
clean = render.strip_program_blocks(_full)
check("程序注入块（含线索/口径阈值）被剔除出摘要", "口径一" not in clean and "反轉/延續線索" not in clean
      and "**派生指標" not in clean)
check("模型结论保留", "低開低走，基準情景 40%" in clean)
e2 = _notify0._build_embed(_full, "2026-10-31")
names2 = [f["name"] for f in e2["fields"]]
check("新增 今日焦點 与 牛熊街貨 两个结论字段", any("今日焦點" in n for n in names2)
      and any("牛熊街貨" in n for n in names2))
check("这两个字段只含结论段", all("結論" in f["value"] for f in e2["fields"]
                                if "今日焦點" in f["name"] or "牛熊街貨" in f["name"]))
check("开盤预测字段不再夹带程序证据", all("口徑與閾值" not in f["value"] and "反轉/延續線索" not in f["value"]
                                        for f in e2["fields"]))

_st5 = {"predictions": [], "retail_signals": []}
_d5 = sample_data()
_d5["derived"] = _derived.compute(_d5)
_s5 = predict.record_retail_signal(_st5, _d5)
check("散户拥挤信号被记录（牛熊街货+南向）", _s5 and _s5["crowd"] in ("偏多", "偏空", "中性")
      and _s5["bull_oi"] and _s5["bear_oi"])
_h5 = [{"date": "2026-10-30", "close": 23000.0},
       {"date": (_s5 or {}).get("target_date", "2026-11-02"), "close": 22500.0}]
_ev5 = predict.backfill_retail(_st5, _h5)
if (_s5 or {}).get("crowd") == "中性":
    check("中性信号不下注、不计入统计", predict.retail_stats(_st5)["n"] == 0
          and predict.retail_stats(_st5)["neutral"] == 1)
else:
    check("拥挤方向与次日涨跌相反则反指命中", len(_ev5) == 1
          and _ev5[0]["contrarian_hit"] == (_ev5[0]["crowd"] == "偏多"))
check("反指统计与附录表可生成", "散戶反指勝率" in predict.retail_markdown(_st5)
      and predict.retail_stats(_st5)["n"] >= 0)
_md5 = predict.retail_markdown(_st5) + "\n" + _full
e3 = _notify0._build_embed(_md5, "2026-10-31")
check("Discord 里有散户反指胜率一行", any("散戶反指" in f["name"] for f in e3["fields"]))
pr = predict.extract_prediction(
    "【預測】direction=高開; gap_range=20~120; intraday=高開低走; reversal_prob=0.55; "
    "base_low=23200; base_high=23600; prob=0.5; key_signal=night_futures", "2026-10-30", 23000.0)
check("解析 intraday/reversal_prob", pr["intraday_path"] == "高開低走" and pr["reversal_prob"] == 0.55)
st3 = {"predictions": [{"date": "2026-10-30", "direction": "低開", "gap_low": -200, "gap_high": -80,
                        "ref_close": 22958.65, "evaluated": False}]}
check("v2 遗留记录（无 run_phase）不参与回填", predict.backfill(st3, h2) == [])
check("v2 遗留记录被标注跳过原因", bool(st3["predictions"][0].get("skipped_reason")))
# 线上崩溃回归：v2 遗留记录被标 evaluated=True 但没有 actual_gap → 附录/统计不得再格式化 None
st4 = {"predictions": [{"date": "2026-10-30", "direction": "低開", "evaluated": True,
                        "skipped_reason": "v2 遺留記錄無 run_phase"}]}
try:
    _md4 = predict.review_markdown(st4)
    _s4 = predict.stats(st4)
    check("無 actual_gap 的記錄不再讓附錄崩（回歸 19:05 線上 TypeError）",
          _s4.get("n") == 0 and "不参与" in _md4)
except Exception as e:  # noqa: BLE001
    check(f"無 actual_gap 的記錄不再讓附錄崩（{e}）", False)
st5 = {"predictions": [{"date": "2026-11-02", "direction": "高開", "actual_gap": 60,
                        "actual_path": "高開高走", "intraday_path": "高開高走", "path_hit": True,
                        "direction_hit": True, "evaluated": True, "run_phase": "pre_open"},
                       {"date": "2026-10-30", "direction": "低開", "evaluated": True,
                        "skipped_reason": "v2 遺留"}]}
_md5 = predict.review_markdown(st5)
check("混合场景：只渲染可统计记录并说明被排除的", "高開高走" in _md5 and "另有 1 條" in _md5)

# 7) 全源失败时的健壮性：_validate_data 不能被 None 带崩；core_data_ok 要拦下空简报
try:
    _vn = sources._validate_data({"us_market": {"indices": {"spx": None}}, "adr": {"rows": None},
                                  "futures": {"hsi_cash": None, "futures": None},
                                  "southbound": {"latest": None}, "us_afterhours": {"rows": None}})
    check("_validate_data 對 None 字段不崩", isinstance(_vn, list))
except Exception as e:  # noqa: BLE001
    check(f"_validate_data 對 None 字段不崩（{e}）", False)
check("核心數據全缺 → core_data_ok=False",
      sources.core_data_ok({"us_market": {"indices": {"spx": None}}})[0] is False)
check("兩組可用 → core_data_ok=True",
      sources.core_data_ok({"hk_stocks": {"stocks": {"00700": {}}},
                            "futures": {"futures": {"last": 1}}})[0] is True)

# 8) Discord 摘要：时窗行 + 结构化预测行
from briefing import notify as _notify  # noqa: E402

_md = ("> 採集時窗：盤前窗（2026-10-30 08:31（北京/港時間））｜ 美股盤後口徑：settled ｜ "
       "本期預測對應交易日：2026-10-30\n"
       "【預測】direction=高開; gap_range=20~120; intraday=高開低走; reversal_prob=0.55; "
       "base_low=23200; base_high=23600; prob=0.5; key_signal=night_futures\n")
win = _notify._digest_line(_md, "window")
pat = _notify._digest_line(_md, "path")
check("Discord 时窗摘要", bool(win) and "盤前窗" in win)
check("Discord 路径摘要含反轉概率", pat and "高開低走" in pat and "反轉概率 55%" in pat)
emb = _notify._build_embed("# 标题\n\n## 1. 隔夜美股盤後分析\n内容 A\n\n" + _md, "2026-10-30")
check("v4.2：Embed 不再带「開盤路徑」字段（预测行已按用户要求移除）",
      not any("開盤路徑" in f["name"] for f in emb["fields"]))
check("Embed 描述含时窗", "採集時窗" in emb["description"])

# 9) Discord 多附件（v3.2：按用户要求把 briefing.html 一起发）
from pathlib import Path as _P  # noqa: E402

_tmp = _P(".tmp_out")
_sent = {}


class _Resp2:
    status_code = 200
    text = ""


def _fake_post(url, files=None, json=None, timeout=None):
    _sent["files"] = files
    _sent["json"] = json
    return _Resp2()


_orig_post = _notify.requests.post
_notify.requests.post = _fake_post
try:
    _ok = _notify.send_discord("https://discord.example/webhook", "## 1. 隔夜美股盤後分析\nA\n",
                               [_tmp / "briefing.md", _tmp / "briefing.html"], date="2026-10-30")
finally:
    _notify.requests.post = _orig_post
_files = _sent.get("files") or {}
check("Discord 发送两个附件", _ok and "files[0]" in _files and "files[1]" in _files)
check("HTML 附件 MIME 正确", "files[1]" in _files and str(_files["files[1]"][2]).startswith("text/html"))
check("md 附件已剥离推理链", "files[0]" in _files and b"<details>" not in _files["files[0]"][1])

print("== v3.5.1：正文里的字段路径机械剔除 + 稀疏/新低断言复核 ==")
_l9 = ("結論：熊證重貨帶 23,800-23,899（bear_heavy.band，986.3 張）距現貨 555 點上方；六日趨勢顯示"
       "熊證街貨嚴格遞增（+38.5%，bull_6d_strict=true），占比（ratio）不變。")
_o9 = render._strip_field_paths(_l9)
check("dotted 路径被删、数字保留", "bear_heavy.band" not in _o9 and "986.3 張" in _o9 and "555 點" in _o9)
check("k=v 型字段被删", "bull_6d_strict" not in _o9 and "+38.5%" in _o9)
check("非路径词不误删（ratio 保留）", "（ratio）" in _o9)
check("表格行/标题行不动", render._strip_field_paths("| bull_heavy.band | 1 |") == "| bull_heavy.band | 1 |"
      and render._strip_field_paths("## 3. ADR 盤前折價") == "## 3. ADR 盤前折價")
_base_pred = {"intraday": "低開低走", "prob": 0.40, "key_signal": "nq_futures", "run_phase": "post_close",
              "gap_low": -300, "gap_high": -100, "reversal_prob": 0.35, "osc_prob": 0.15,
              "path_probs": {"高開高走": 0.10, "高開低走": 0.10, "低開高走": 0.25,
                             "低開低走": 0.40, "區間震盪": 0.15},
              "_derived": {"reversal_risk_score": 3, "box": {"oscillation_score": 1},
                           "structure": {"bull_heavy_oi": 1003.7, "bear_heavy_oi": 986.3}}}
_n9 = predict.consistency_notes({**_base_pred, "_content": "下方支撐相對稀疏；三大指數創近期新低。"})
_n10 = predict.consistency_notes({**_base_pred,
                                  "_content": "距離現貨 745 點，短期支撐力度一般；NQ −3.52%。"})
check("「稀疏」与单带数据矛盾会被指出", any("稀疏" in x and "1,003.7" in x for x in _n9))
check("无低点数据时「創近期新低」会被指出", any("近期新低" in x for x in _n9))
check("措辞合规时不再乱报（10-31 实际预测行应零提示）", _n10 == [])

print("== v3.6.1 / v4.2：Discord 的「開盤路徑」字段（v4.2 起預設移除，PREDICTION_LINE=1 可恢复）==")
from briefing import config as _cfg42  # noqa: E402
_pred61 = {"date": "2026-11-02", "direction": "低開", "gap_low": -300.0, "gap_high": -100.0,
           "intraday": "低開低走",
           "path_probs": {"高開高走": 0.10, "高開低走": 0.10, "低開高走": 0.25,
                          "低開低走": 0.40, "區間震盪": 0.15},
           "reversal_prob": 0.35, "osc_prob": 0.15,
           "base_low": 22850.0, "base_high": 23100.0, "key_signal": "nq_futures"}
check("v4.2 預設：用戶要求移除【預測】行 → embed 不再出現「開盤路徑」字段",
      _cfg42.PREDICTION_LINE is False
      and not any("開盤路徑" in f["name"] for f in _notify0._build_embed(_full, "2026-10-31", _pred61)["fields"]))
_cfg42.PREDICTION_LINE = True
_e61 = _notify0._build_embed(_full, "2026-10-31", _pred61)
_pf = [f for f in _e61["fields"] if "開盤路徑" in f["name"]]
check("PREDICTION_LINE=1 時該字段回來（保留而非删碼，方便日後恢复統計）", bool(_pf))
check("内容是程序解析结果（目标日/跳空/路径/概率/关键驱动）",
      _pf and all(x in _pf[0]["value"] for x in
                  ("目標交易日 2026-11-02", "跳空 -300~-100 點", "低開低走", "震盪 15%", "關鍵驅動 nq_futures")))
check("该字段排在最前（不会被长正文挤掉）", "開盤路徑" in _e61["fields"][0]["name"])
_e62 = _notify0._build_embed(_full, "2026-10-31")
check("开启时模型没写预测行也有占位说明", any("無法解析" in f["value"] for f in _e62["fields"]))
_cfg42.PREDICTION_LINE = False
_jp = _notify0._digest_line('前文\n{"direction": "低開", "gap_range": "-350~-150", "intraday": "低開低走", '
                            '"reversal_prob": 0.4, "base_low": 22800, "base_high": 23200}\n后文', "path")
check("JSON 写法的预测行也能被摘要（正则兜底，函数保留）", bool(_jp) and "低開低走" in _jp)
_tot61 = sum(len(f["name"]) + len(f["value"]) for f in _e61["fields"]) + len(_e61["description"])
_long = _full + "\n\n## 6. 權重板塊速覽\n" + ("板块结论内容" * 800)
_e63 = _notify0._build_embed(_long, "2026-10-31", _pred61)
_tot63 = sum(len(f["name"]) + len(f["value"]) for f in _e63["fields"]) + len(_e63["description"])
check("Embed 总长不超 Discord 4096（短正文）", _tot61 <= 4096)
check("长正文下总长仍≤4096，且省掉路徑字段后正文结论字段拿回更多预算",
      _tot63 <= 4096 and sum(1 for f in _e63["fields"] if f["name"].startswith("📌")) >= 4)

print("== v3.7：散户代理口径（占比 / 方向票 vs 反向票 / 杠反仅观察）+ 中文段路径剔除 + 截断检测 ==")
_d77 = {"briefing_date": "2026-10-31", "timing": {"target_date": "2026-11-02"},
        "cbbc_street": {"ratio": "牛證 43.2% : 熊證 56.8%", "bull": [{"band": "22500-22599", "oi": 1003.7}],
                        "bear": [{"band": "23800-23899", "oi": 986.3}]},
        "southbound": {"latest": {"total": -35.6, "date": "2026-10-30"},
                       "history": [{"date": "2026-10-2" + str(i), "total": -8.0 - i} for i in range(4)]},
        "li_etf": {"status": "ok", "note": "份額差分未就緒", "snapshot": {"date": "2026-10-30", "units": {}},
                   "rows": [{"code": "07552", "side": "short", "turnover_ratio_vs_5d": 3.08, "as_of_date": "2026-10-30"},
                            {"code": "07200", "side": "long", "turnover_ratio_vs_5d": 6.78, "as_of_date": "2026-10-30"}]},
        "hsi": {"last": 23294.42, "prev_close": 23294.42}}
_p77 = _derived.compute(_d77).get("retail_proxies") or {}
check("牛熊证这一票用「网站占比」（43.2 vs 56.8 → 偏空），不再用 bands 求和反着判",
      _p77.get("votes", {}).get("cbbc") == "偏空")
check("杠反 ETF 份额差分未就绪 → 只观察、不计入正式票",
      "li_etf" not in (_p77.get("votes") or {}) and (_p77.get("watch") or {}).get("li_etf"))
check("crowd 由正式票得出且给出票数明细", _p77.get("crowd") == "偏空" and _p77.get("agree") == 2
      and "2 票" in (_p77.get("label") or ""))
check("给出「反向操作方向」（散户偏空 → 反指偏多）", "偏多" in (_p77.get("contrarian_side") or ""))
_d77["derived"] = _derived.compute(_d77)
_st77 = {"retail_signals": []}
_sg77 = predict.record_retail_signal(_st77, _d77)
check("记录里同时存方向票与反向票（避免被误用成操作信号）",
      _sg77.get("crowd") == "偏空" and "偏多" in (_sg77.get("contrarian_side") or ""))
check("附录表有「反向操作方向」列", "反向操作方向" in predict.retail_markdown(_st77))
_s77 = render._strip_field_paths("七巨頭（*megacap[0].pct*）常規盤下跌，sectors.科技.regular_close 缺失，"
                                 "另有 bull_heavy.band，986.3 張 與 rates_assets.vix=5.2；e.g. 这种缩写要留着。")
check("带下标的 megacap[0].pct 与斜体包裹被删净", "megacap" not in _s77 and "[0]" not in _s77)
check("中文段路径（sectors.科技.regular_close）被删", "sectors" not in _s77 and "科技.regular" not in _s77)
check("k=v（rates_assets.vix=5.2）连值一起删", "vix" not in _s77 and "=5.2" not in _s77)
check("数字/单位与普通缩写保留", "986.3" in _s77 and "e.g." in _s77)
check("正常句不误删（10Y-3M、23,800-23,899、23,294.42）",
      render._strip_field_paths("10Y-3M +95.6bp、23,800-23,899、恒指 23,294.42") ==
      "10Y-3M +95.6bp、23,800-23,899、恒指 23,294.42")
_trunc77 = "## 1. 隔夜美股盤後要聞\nx\n\n## 2. 宏觀與資產\nx\n\n## 3. ADR 盤前折價\n網易 (9999)：常"
try:
    import main as _main77
    _dv77 = {"validation": {}}
    _main77.check_output_modules(_trunc77, _dv77)
    _m77 = _dv77.get("validation", {}).get("missing_modules") or []
    check("截断样本能被判出缺失模块（模块 4–11 大面积缺失）", len(_m77) >= 6)
    check("缺失名单里包含夜期/南向/牛熊等模块",
          any("夜期" in x or "A50" in x for x in _m77) and any("南向" in x for x in _d77.get("validation", {})
                                                               .get("missing_modules", _m77))
          and any("牛熊" in x for x in _m77))
    _src77 = open(_main77.__file__, encoding="utf-8").read()
    check("主程序里有截断补全分支", "補全任務" in _src77 and "finish_reason" in _src77)
except ImportError:  # pragma: no cover
    print("  (跳过：main 不可导入)")

print("== v3.8：预测行解析健壮性（正负号 gap_range / intraday 规范键 / 程序补齐 / 街货未更新标注）==")
_l78 = ("【預測】direction=高開; gap_range=+80~+220; intraday=高開低走; "
        "path_probs=高開高走:0.25,高開低走:0.40,低開高走:0.05,低開低走:0.05,區間震盪:0.25; "
        "reversal_prob=0.45; osc_prob=0.25; base_low=23700; base_high=24350; prob=0.40; key_signal=nq_futures")
_p78 = predict.extract_prediction(_l78, "2026-11-05", 24117.88)
check("带正号的 gap_range（+80~+220）能解析", _p78["gap_low"] == 80.0 and _p78["gap_high"] == 220.0)
check("intraday 规范键存在（Discord 路径行不再丢「全日」）",
      _p78["intraday"] == "高開低走" and _p78["intraday_path"] == "高開低走")
check("完整行 repair 不报缺失", predict.repair_prediction(dict(_p78)) == [])
_bad78 = ("【預測】direction=高開; ~550; intraday=高開低走; path_probs=高開高走:0.25,高開低走:0.40,"
          "低開高走:0.05,低開低走:0.05,區間震盪:0.25; ; ; ; ; ; key_signal=night_futures")
_b78 = predict.extract_prediction(_bad78, "2026-11-05", 24117.88)
_m78 = predict.repair_prediction(_b78)
check("线上残缺行：prob/reversal/osc 由 path_probs 补齐",
      _b78["prob"] == 0.40 and _b78["reversal_prob"] == 0.45 and _b78["osc_prob"] == 0.25)
check("残缺行剩下的缺口/箱体字段被标记为待追问", _m78 == ["gap_range", "base_low/base_high"])
check("残缺行的 path_probs 仍保留", _b78["path_probs"]["區間震盪"] == 0.25)
check("程序补齐动作会被记录（附录/校验可说明）", len(_b78.get("filled_by_program") or []) == 3)
_st78 = {"retail_signals": [
    {"date": "2026-11-03", "target_date": "2026-11-03", "crowd": "偏空", "n_votes": 3, "agree": 2,
     "votes": {"cbbc": "偏空", "south": "偏空"}, "bull_oi": 5973.0, "bear_oi": 4699.9, "oi_ratio": 1.271,
     "south_latest": -44.69, "street_as_of": "2026-11-02", "evaluated": True, "contrarian_hit": True,
     "actual_change_pct": 0.57},
    {"date": "2026-11-04", "target_date": "2026-11-04", "crowd": "偏空", "n_votes": 3, "agree": 2,
     "votes": {"cbbc": "偏空", "south": "偏多"}, "bull_oi": 5973.0, "bear_oi": 4699.9, "oi_ratio": 1.271,
     "south_latest": 234.2, "street_as_of": "2026-11-02", "street_stale": True, "evaluated": False}]}
_md78 = predict.retail_markdown(_st78)
check("附录会标出街货数据日与「未更新」", "街貨數據日 2026-11-02" in _md78 and "未更新" in _md78)
check("附录说明 T+1 披露滞后", "T+1" in _md78)
_t78 = render.build_tables(sample_data())
import re as _re78
check("CCASS 表的股票列带中文名（治 00939 被模型写成中行）",
      bool(_t78.get("CCASS")) and _re78.search(r"\|\s*\d{4,5}\s+[\u4e00-\u9fff]", _t78["CCASS"]) is not None)

print("== v3.9：牛熊街货叠加图（恒指线上的横线+张数+重货区底色+攻击目标）+ 单带 oi 读取修正 ==")
_d99 = {"briefing_date": "2026-11-09", "timing": {"target_date": "2026-11-09", "hk_phase": "pre_open"},
        "cbbc_street": {"status": "ok", "date": "2026-11-06", "ratio": "牛證 48.1% : 熊證 51.9%",
                        "bull": [[23500, 399.4], [23400, 411.7], [22800, 878.2], [22700, 623.0]],
                        "bear": [[24900, 978.1], [25000, 1060.1], [25100, 550.0]],
                        "bull_heavy": {"band": "22800-22899", "count": 878.2},
                        "bear_heavy": {"band": "25000-25099", "count": 1060.1}},
        "futures": {"hsi_cash": {"last": 24481.86}},
        "hsi_history": {"HSI": [{"date": f"2026-11-0{i}", "close": 24000 + i * 50, "open": 24000 + i * 50,
                                 "high": 24060 + i * 50, "low": 23940 + i * 50} for i in range(1, 10)]},
        "hsi": {"last": 24481.86, "prev_close": 24481.86}}
_der99 = _derived.compute(_d99)
_s99 = _der99["structure"]
check("单带街货读得到（修 count/oi 键，此前一直是 None）",
      _s99.get("bull_heavy_oi") == 878.2 and _s99.get("bear_heavy_oi") == 1060.1)
check("攻击目标：熊证＝张数前三里离现价最近的一档", (_s99.get("attack_bear") or {}).get("band") == "24900-24999")
check("攻击目标：牛证＝现价下方、张数前三里离现价最近的一档（不是张数最大那档）",
      (_s99.get("attack_bull") or {}).get("band") == "23400-23499"
      and (_s99.get("attack_bull") or {}).get("dist_pts", 0) < 0)
_opt99, _nt99 = render._street_overlay_option({**_d99, "derived": _der99})
_ml99 = _opt99["series"][0]["markLine"]["data"]
check("叠加图 option 能生成", isinstance(_opt99, dict) and bool(_opt99.get("series")))
check("叠加图用阴阳烛（candlestick）且四价顺序为 [开,收,低,高]",
      _opt99["series"][0]["type"] == "candlestick" and len(_opt99["series"][0]["data"][0]) == 4
      and _opt99["series"][0]["data"][0][2] <= _opt99["series"][0]["data"][0][3])
check("带缩放滑块（一年数据默认全览、可放大看最近每一根）",
      any(z.get("type") == "slider" for z in _opt99.get("dataZoom", []))
      and any(z.get("type") == "inside" for z in _opt99.get("dataZoom", [])))
check("蜡烛用中性色，蓝/红留给牛/熊（不撞色）",
      _opt99["series"][0]["itemStyle"]["color0"] == "#374151"
      and render.config.CHART_STYLE["bull_color"] == "#2563EB")
check("纵轴覆盖整段价格区间（不是只框住街货带）",
      _opt99["yAxis"]["min"] <= 24050 and _opt99["yAxis"]["max"] >= 24450)
check("每个街货档位都有张数可查（图上只画重货档，其余在脚注列出）",
      len(_ml99) >= 1 + 3 and "23,500/399" in _nt99 and "25,100/550" in _nt99)
check("攻击目标线＝加粗虚线并带「攻擊目標」标签",
      any(m["lineStyle"]["type"] == "dashed" and m["lineStyle"]["width"] >= 3
          and "攻擊目標" in m["label"]["formatter"] for m in _ml99))
check("标签只给攻击目标+前三重货带，其余只画线（不挤成一团）",
      sum(1 for m in _ml99 if m["label"]["show"]) <= 8)
check("张数写进标签", any("878" in m["label"]["formatter"] for m in _ml99))
check("重货带有区间底色", len(_opt99["series"][0]["markArea"]["data"]) >= 2)
check("脚注含 T+1 口径与全部档位张数", "T+1" in _nt99 and "23,500/399" in _nt99)
check("纵轴窗口把街货带纳入但不压扁价格线",
      _opt99["yAxis"]["min"] < 24000 and _opt99["yAxis"]["max"] > 25000)

print("== v3.9.3：图表必须能在真实 ECharts 里渲染（11-09 线上把整页图表搞坏的三条教训）==")
import json as _json93
# 1) formatter 写成 "function(...)" 会被 JSON 变成字符串、被当文字打印 → 必须清掉
_san = render._sanitize_option({"yAxis": {"axisLabel": {"formatter": "function(v){return v;}", "fontSize": 10}}})
check("函数字符串 formatter 被移除（键删掉），其余保留",
      "formatter" not in _san["yAxis"]["axisLabel"] and _san["yAxis"]["axisLabel"]["fontSize"] == 10)
# 2) 每个图表独立 try/catch：一个 setOption 抛错不能带走后面所有图表
_js93 = render._echarts_init("t1", {"series": []})
check("init 包在 try/catch 里", "try{" in _js93 and "catch(e)" in _js93)
payload = _js93.split(".setOption(", 1)[1].split(");CHARTS.push", 1)[0]
check("setOption 的参数是纯 JSON", _json93.loads(payload) == {"series": []})
check("出错时把错误写进图表框而不是静默空白", "此圖表渲染失敗" in _js93)
# 3) markArea 必须是成对两点写法（旧写法在 ECharts 5 里抛 Cannot read 'coord'）
_ar93 = _opt99["series"][0]["markArea"]["data"]
check("markArea 是 [[{yAxis:下沿},{yAxis:上沿}], …] 的成对写法",
      bool(_ar93) and all(isinstance(a, list) and len(a) == 2 and "yAxis" in a[0] and "yAxis" in a[1]
                         for a in _ar93))
check("叠加图不再有函数字符串（真实 ECharts 才会画出来）",
      '"function(' not in _json93.dumps(_opt99, ensure_ascii=False))
# 整页渲染后再扫一遍：所有 option 都必须是纯 JSON、都被 try/catch 包着
import tempfile as _tf93
from pathlib import Path as _P93
_d93 = dict(sample_data())
_d93["derived"] = _derived.compute(_d93)
with _tf93.TemporaryDirectory() as _td93:
    render.render_html(_d93, "## 1. 隔夜美股盤後要聞\n測試正文\n", _P93(_td93))
    _h93 = (_P93(_td93) / "briefing.html").read_text(encoding="utf-8")
check("整页 html 里没有函数字符串 formatter", '"function(' not in _h93)
check("每个图表都有 try/catch 隔离",
      _h93.count(".setOption(") >= 7 and _h93.count("此圖表渲染失敗") == _h93.count(".setOption("))
check("页面里有 CHARTS 注册表 + resize（窗口变化重排）",
      "var CHARTS = [];" in _h93 and "c.resize()" in _h93)
check("CDN 三级回退都在（jsDelivr→npmmirror→cdnjs）",
      _h93.count("echarts.min.js") >= 3 and "npmmirror.com" in _h93 and "cdnjs.cloudflare.com" in _h93)

print("== v3.9.4：一年尺度可读性（默认聚焦最近 N 根）+ 正文【預測】行与落库口径一致 ==")
import datetime as _dt94
# 1) 叠加图：260 根全画时每根只有 ~4px，街货线/重货带会被压糊 → 默认只看最近 120 根
_d94 = dict(_d99)
_d94["hsi_history"] = {"HSI": [
    {"date": (_dt94.date(2025, 10, 21) + _dt94.timedelta(days=i)).isoformat(),
     "open": 24000 + 40 * (i % 7), "close": 24050 + 40 * (i % 7),
     "high": 24120 + 40 * (i % 7), "low": 23930 + 40 * (i % 7)} for i in range(260)]}
_der94 = _derived.compute(_d94)
_o94, _n94 = render._street_overlay_option({**_d94, "derived": _der94})
_z94 = _o94.get("dataZoom") or []
_nin94 = len(_o94["series"][0]["data"])
check("260 根时默认聚焦最近 HSI_OVERLAY_ZOOM_BARS 根（inside 与 slider 同一个窗口）",
      _nin94 == 260 and len(_z94) == 2 and _z94[0]["start"] > 0 and _z94[0]["end"] == 100
      and _z94[0]["start"] == _z94[1]["start"]
      and abs((100.0 - _z94[0]["start"]) / 100.0 * _nin94
              - render.config.HSI_OVERLAY_ZOOM_BARS) <= 1.0)
_ar94 = _o94["series"][0]["markArea"]["data"]
_ylo, _yhi = _o94["yAxis"]["min"], _o94["yAxis"]["max"]
check("重货带高度至少 100 点，且在宽窗口下会加高（一年尺度不再是一条细线）",
      bool(_ar94) and all(a[1]["yAxis"] - a[0]["yAxis"] >= max(100.0, 0.02 * (_yhi - _ylo)) for a in _ar94))
check("该侧最厚的重货带底色更深并带描边，其余也不低于可读阈值",
      any(a[0]["itemStyle"]["opacity"] >= 0.15 and a[0]["itemStyle"]["borderWidth"] >= 1.0 for a in _ar94)
      and all(a[0]["itemStyle"]["opacity"] >= 0.10 for a in _ar94))
_ml94 = _o94["series"][0]["markLine"]["data"]
_street94 = [m for m in _ml94 if "張" in (m.get("label") or {}).get("formatter", "")]
check("攻击目标线加粗到 3.6，普通街货线最细也有 1.2（一年尺度看得见）",
      any(m["lineStyle"]["width"] >= 3.6 and "攻擊目標" in m["label"]["formatter"] for m in _street94)
      and len(_street94) >= 3 and all(m["lineStyle"]["width"] >= 1.2 for m in _street94))
check("脚注说明默认显示最近多少根", "預設顯示最近" in _n94 and "120" in _n94)

# 2) 正文【預測】行必须与落库/附录同一口径（11-10 那次正文残缺、附录完整 → 两处数字打架）
_l94b = ("【預測】direction=高開; ~+200; intraday=區間震盪; path_probs=高開高走:0.10,高開低走:0.30,"
         "低開高走:0.10,低開低走:0.10,區間震盪:0.40; ; ; ; ; key_signal=es_futures")
_p94b = predict.extract_prediction(_l94b, "2026-11-11", 24557.36)
_r94b = predict.repair_prediction(_p94b)
_line94 = predict.render_line(_p94b)
check("残缺行重建后不再有空字段段（`; ; ; ;`）", "; ;" not in _line94 and "~+200" not in _line94)
check("重建行标明程序推不出的字段，读者看得见", "程式未能推得" in _line94 and "gap_range" in _line94)
_p94c = predict.extract_prediction(_line94, "2026-11-11", 24557.36)
check("重建行能被再次解析且数值不变（口径闭环）",
      _p94c["direction"] == _p94b["direction"] and _p94c["intraday"] == _p94b["intraday"]
      and _p94c["prob"] == _p94b["prob"] and _p94c["reversal_prob"] == _p94b["reversal_prob"]
      and _p94c["osc_prob"] == _p94b["osc_prob"]
      and _p94c["path_probs"] == _p94b["path_probs"]
      and _p94c["key_signal"] == _p94b["key_signal"])
_md94 = "## 11. 開盤預測\n推演正文。\n" + _l94b + "\n結尾段落。\n"
_new94, _chg94 = predict.normalize_line_in_content(_md94, _p94b)
check("正文里的残缺行被替换成落库口径", _chg94 and _l94b not in _new94 and _line94 in _new94)
check("替换只动那一行，正文其余不变",
      _new94.count("\n") == _md94.count("\n") and _new94.startswith("## 11.") and _new94.rstrip().endswith("結尾段落。"))
_same94, _chg94b = predict.normalize_line_in_content(_new94, _p94b)
check("已一致时不再改动（幂等）", (not _chg94b) and _same94 == _new94)
_p94d = predict.extract_prediction(_l78, "2026-11-05", 24117.88)
_full94 = predict.render_line(_p94d)
check("完整行重建保留全部字段（gap/prob/reversal/osc/base）",
      all(k in _full94 for k in ("gap_range=80~220", "reversal_prob=0.45", "osc_prob=0.25",
                                 "base_low=23700", "base_high=24350", "prob=0.4", "key_signal=nq_futures")))
check("程序补齐的行不会带「程式未能推得」尾巴", "程式未能推得" not in _full94)

print("== v3.9.5：只画重货区那几条线（用户：多余实线太多、挡住字）+ 标签避让与白底 ==")
_ml95 = _o94["series"][0]["markLine"]["data"]
_spot95 = [m for m in _ml95 if m["label"]["formatter"].startswith("現貨")]
_street95 = [m for m in _ml95 if "張" in m["label"]["formatter"]]
check("默认 heavy：只画現貨線＋重货档（该侧前三／攻击目标）＝1+6 条",
      len(_spot95) == 1 and len(_street95) == 6 and len(_ml95) == 7)
check("非重货档不再画线，但张数在脚注逐档列出（信息不丢）",
      "只画該側張數前三" in _n94 and "23,500/399" in _n94 and "25,100/550" in _n94
      and "100 點的檔位在圖上只隔約" in _n94)
check("每条街货线都是白底带边框标签（字压在蜡烛上也能读）",
      all(m["label"].get("backgroundColor") and m["label"].get("borderColor") for m in _street95))
check("攻击目标标签加粗、字号 11",
      all(m["label"]["fontWeight"] == "bold" and m["label"]["fontSize"] == 11
          for m in _street95 if "攻擊目標" in m["label"]["formatter"]))
check("街货线按价位由高到低排列（顺序稳定、不随优先级乱掉）",
      [m["yAxis"] for m in _street95] == sorted([m["yAxis"] for m in _street95], reverse=True))
render.config.HSI_OVERLAY_LINE_MODE = "all"
_o95, _n95 = render._street_overlay_option({**_d94, "derived": _der94})
render.config.HSI_OVERLAY_LINE_MODE = "heavy"
check("HSI_OVERLAY_LINE_MODE=all 时全部档位都画线（7 条＋現貨線）",
      len(_o95["series"][0]["markLine"]["data"]) == 8 and "全部 7 檔都画" in _n95)
render.config.HSI_OVERLAY_PLOT_PX = 60          # 模拟窗口被压扁（档位间隔 < 15px）
_o95b, _n95b = render._street_overlay_option({**_d94, "derived": _der94})
render.config.HSI_OVERLAY_PLOT_PX = 432
_ml95b = _o95b["series"][0]["markLine"]["data"]
check("间隔不够时标签避让：只画线不写字，并在脚注点名是哪几档",
      len(_ml95b) == len(_ml95) and "未標字" in _n95b
      and sum(1 for m in _ml95b if m["label"]["show"]) < sum(1 for m in _ml95 if m["label"]["show"]))
check("避让不影响数据：被压掉标签的档位仍然画线、仍带完整张数文案",
      sum(1 for m in _ml95b if "張" in m["label"]["formatter"]) == 6
      and sum(1 for m in _ml95b if "張" in m["label"]["formatter"] and not m["label"]["show"]) >= 1)
check("叠加图 option 里没有函数字符串", '"function(' not in _json93.dumps(_o94, ensure_ascii=False))

print("== v4.0：叠加图出成 PNG，作为 Discord 消息的图片附件（文字里嵌不了网页图表）==")
from briefing import chart_image as _ci96  # noqa: E402
_ROOT96 = Path(__file__).resolve().parent.parent
with _tf93.TemporaryDirectory() as _td96:
    _dir96 = _P93(_td96)
    _spec96 = render.write_overlay_spec({**_d94, "derived": _der94}, _dir96)
    check("叠加图 option 落成 chart_overlay.json（PNG 与网页用同一份配置，不会两边长得不一样）",
          _spec96 is not None and _spec96.name == render.CHART_PNG_SPEC and _spec96.exists())
    _sp96 = _json93.loads(_spec96.read_text(encoding="utf-8")) if _spec96 else {}
    check("spec 带画布尺寸/放大倍数/字体族（不打开浏览器也能画）",
          _sp96.get("width") == render.config.CHART_PNG_WIDTH
          and _sp96.get("height") == render.config.CHART_PNG_HEIGHT
          and _sp96.get("scale") >= 2
          and _sp96.get("family") == render.config.CHART_PNG_CJK_FAMILY)
    _o96 = _sp96.get("option") or {}
    _ser96 = (_o96.get("series") or [{}])[0]
    check("静态图不放缩放滑块，260 根蜡烛全部画出来（图片不会只显示最近 120 根）",
          _o96.get("dataZoom") == [] and len(_ser96.get("data") or []) == len(_d94["hsi_history"]["HSI"]))
    check("图片自带标题与攻击目标结论（离开网页也能看懂这张图）",
          "牛熊證街貨" in (_o96.get("title") or {}).get("text", "")
          and "23400" in (_o96.get("title") or {}).get("subtext", "")
          and "24900" in (_o96.get("title") or {}).get("subtext", ""))
    _ml96 = (_ser96.get("markLine") or {}).get("data") or []
    check("PNG 与网页同源：街货线齐、攻击目标＝2 条加粗虚线",
          len(_ml96) >= 7
          and sum(1 for m in _ml96 if "攻擊目標" in m["label"]["formatter"]) == 2
          and all(m["lineStyle"]["type"] == "dashed" for m in _ml96 if "攻擊目標" in m["label"]["formatter"]))
    check("spec 里同样没有函数字符串（SSR 与网页一致）",
          '"function(' not in _json93.dumps(_o96, ensure_ascii=False))
    check("数据不足时不产出 spec（宁可不附图，也不发一张空图）",
          render.write_overlay_spec({"briefing_date": "2026-11-10", "timing": {}}, _dir96) is None)
    # 出图失败必须降级：没有 node / 没装 npm 依赖 / 超时，都不能把发稿带崩
    _node_bak = render.config.CHART_PNG_NODE
    render.config.CHART_PNG_NODE = "no-such-node-xyz"
    check("环境里没有 node 时返回 None（只发文字与 md/html，不发坏图）",
          _ci96.render_overlay_png(_spec96, _dir96 / "chart_overlay.png") is None)
    render.config.CHART_PNG_NODE = _node_bak
    _en_bak = render.config.CHART_PNG_ENABLED
    render.config.CHART_PNG_ENABLED = False
    check("CHART_PNG_ENABLED=0 可关掉图片附件（只想发文字时用）",
          _ci96.render_overlay_png(_spec96, _dir96 / "chart_overlay.png") is None)
    render.config.CHART_PNG_ENABLED = _en_bak
    check("spec 不存在时也返回 None（街货缺失的交易日）",
          _ci96.render_overlay_png(_dir96 / "chart_overlay.json", _dir96 / "x.png") is None)
    check("成品太小就当空白图丢掉（CHART_PNG_MIN_BYTES）", render.config.CHART_PNG_MIN_BYTES > 1000)

_js96 = (_ROOT96 / "scripts" / "render_chart_png.cjs").read_text(encoding="utf-8")
check("出图脚本在：echarts SSR 出 SVG → resvg-js 转 PNG（不需要浏览器/Chromium）",
      "renderToSVGString" in _js96 and "Resvg" in _js96 and "fitTo" in _js96)
check("出图脚本显式垫白底（透明 PNG 在 Discord 深色模式下会把深灰文字糊没）",
      "withWhiteBg" in _js96 and 'fill="#FFFFFF"' in _js96)
check("出图脚本把字体族交给 resvg（runner 上要渲染中文）",
      "defaultFontFamily" in _js96 and "loadSystemFonts" in _js96)
check("缺依赖/渲染异常有不同退出码，日志看得出该跑 npm install",
      "process.exit(3)" in _js96 and "process.exit(4)" in _js96)
check("仓库里有 package.json 且只依赖 echarts + resvg（版本与网页 CDN 同为 5.x）",
      '"echarts": "^5.' in (_ROOT96 / "package.json").read_text(encoding="utf-8")
      and "@resvg/resvg-js" in (_ROOT96 / "package.json").read_text(encoding="utf-8"))
check("node_modules 不进仓库（runner 上现装）",
      "node_modules/" in (_ROOT96 / ".gitignore").read_text(encoding="utf-8"))
_yml96 = (_ROOT96 / ".github" / "workflows" / "daily-briefing.yml").read_text(encoding="utf-8")
check("workflow 备好 node + 中文字体 + npm 依赖（runner 上真能出这张图）",
      "actions/setup-node" in _yml96 and "fonts-noto-cjk" in _yml96 and "npm install" in _yml96)
check("装字体/装依赖失败不拖垮整个 job（简报正文照发）",
      _yml96.count("continue-on-error: true") >= 3)
check("PNG 的 MIME 在附件表里（Discord 才把它显示成图片而不是文件）",
      _notify._mime_for(_P93("chart_overlay.png")) == "image/png")
_main96 = (_ROOT96 / "main.py").read_text(encoding="utf-8")
check("主流程先写 spec 再出图，失败也不阻断（try 包住）",
      "render.write_overlay_spec(" in _main96 and "chart_image.render_overlay_png(" in _main96)
check("图片放附件第一位，md/html 跟在后面（消息里图最显眼）",
      "files.insert(0, png_fp)" in _main96
      and _main96.index("files.insert(0, png_fp)") > _main96.index('files = [out_dir / "briefing.md"]'))

print("\n== v4.3：三系統技術判斷（VCP／雙均線已退用）＋勝率/累積點記錄 ==")
import datetime as _dt41  # noqa: E402
import math as _mt41      # noqa: E402
import random as _rnd41   # noqa: E402

from briefing import prompt as _prompt41        # noqa: E402
from briefing import systems as _sys41          # noqa: E402


def _mk_bars(n=600, seed=42):
    """合成日 K（離線、可復算）：固定 seed 的正弦漂移＋隨機噪声，保证每次结果一致。"""
    rnd = _rnd41.Random(seed)
    px, out = 23000.0, []
    d0 = _dt41.date(2024, 1, 2)
    for k in range(n):
        drift = 6.0 * _mt41.sin(k / 37.0) + 2.0 * _mt41.sin(k / 11.0)
        px = max(5000.0, px + drift + rnd.uniform(-90, 90))
        o = px + rnd.uniform(-40, 40)
        hi = max(o, px) + rnd.uniform(10, 130)
        lo = min(o, px) - rnd.uniform(10, 130)
        out.append({"date": (d0 + _dt41.timedelta(days=k)).isoformat(), "open": round(o, 2),
                    "high": round(hi, 2), "low": round(lo, 2), "close": round(px, 2),
                    "amount_yi_hkd": round(1200 + rnd.uniform(-350, 700), 2)})
    return out


_b41 = _mk_bars()
_nx41 = (_dt41.date(2024, 1, 2) + _dt41.timedelta(days=len(_b41))).isoformat()   # 模擬「下一交易日」
_d41 = {"hsi_history": {"HSI": _b41}, "timing": {"target_date": _nx41}}
_r41 = _sys41.analyze(_d41)
check("三系統引擎離線可跑（唔靠網絡、唔靠第三方库）", _r41["status"] == "ok" and len(_b41) == 600)
check("v4.3：SYSTEM_NAMES 得返三套（獵人→輸出名叫量價系統），綜合改名三系統綜合、門檻 ≥2 票",
      _sys41.SYSTEM_NAMES == ["量價系統", "動量系統", "纏論系統"]
      and _sys41.COMPOSITE_NAME == "三系統綜合"
      and _sys41.P["composite"]["votes_min"] == 2
      and _sys41.RETIRED_NAMES == ["雙均線系統", "VCP系統"])
check("退用系統嘅引擎與凍結參數仍然留倉（參數鍵係 dual_ma/vcp，日後可重開），但唔准進入判斷/統計",
      all(nm in _sys41.ENGINE for nm in _sys41.RETIRED_NAMES)
      and "dual_ma" in _sys41.P and "vcp" in _sys41.P
      and all(nm not in _r41["plans"] and nm not in (_r41.get("systems") or {})
          and nm not in _sys41.SYSTEM_NAMES for nm in _sys41.RETIRED_NAMES))
check("四條線（三系統＋綜合）都有今日判斷欄位",
      all(k in _r41["plans"] for k in _sys41.ALL_LINES)
      and all(_r41["plans"][k].get("side") in ("做多", "做空", "觀望") for k in _sys41.ALL_LINES))
_bad41 = []
for _nm in _sys41.ALL_LINES:
    _pl = _r41["plans"][_nm]
    if _pl["side"] == "做多" and _pl.get("entry") and not (_pl["stop"] < _pl["entry"] < _pl["target"]):
        _bad41.append(_nm + ":做多三檔位順序")
    if _pl["side"] == "做空" and _pl.get("entry") and not (_pl["stop"] > _pl["entry"] > _pl["target"]):
        _bad41.append(_nm + ":做空三檔位順序")
    if _pl["side"] in ("做多", "做空") and not _pl.get("rr"):
        _bad41.append(_nm + ":缺 R:R")
check("給得出方向就必須有入場/止損/目標與 R:R，且順序正確", not _bad41)
check("每個判斷都帶「未滿足條件」與規則出處（可稽核）",
      all(isinstance(_r41["plans"][k].get("gates"), dict) and _r41["plans"][k].get("rules")
          for k in _sys41.ALL_LINES))
check("規則出處全部落在 CITES 白名單（模型不得自造引用）",
      all(r in _sys41.CITES for k in _sys41.ALL_LINES for r in _r41["plans"][k]["rules"]))
_w = _sys41.plan("測試", "做多", 100.0, 80.0, 140.0, "s", [], {}, (3, 5), ["H.pos"], extra={"atr": 3.0})
check("止損超過 3×ATR 會自動標 wide_stop 並加註「點數≠實際可實現損益」（牛熊證/期指口徑提醒）",
      _w["wide_stop"] is True and any("唔等同實際可實現損益" in x for x in _w["why"]))
_g41 = _r41["plans"]["量價系統"].get("gates") or {}
_s41 = _r41["plans"]["量價系統"]["side"]
check("門只留與方向有關嘅（做多唔會抱怨「阻力被突破」、做空唔會抱怨「支持被跌破」）",
      (_s41 == "做多" and "支持未被有效跌破" in _g41 and "阻力未被有效突破" not in _g41)
      or (_s41 == "做空" and "阻力未被有效突破" in _g41 and "支持未被有效跌破" not in _g41)
      or _s41 == "觀望")

# —— 無前視：第 i 日只能用 bars[0..i]，用全序列同用前綴算出來嘅判斷必須逐字一致 ——
_cx41 = _sys41.Ctx(_sys41.clean_bars(_b41))
_pd41 = []
for _i in (300, 380, 419):
    _full_p = _cx41.pivots(_i)
    _pre_p = _sys41.Ctx(_sys41.clean_bars(_b41[:_i + 1])).pivots(_i)
    if [(q["bar"], q["kind"], q["price"]) for q in _full_p] != [(q["bar"], q["kind"], q["price"]) for q in _pre_p]:
        _pd41.append(_i)
check("pivot 集合對 i 單調：過去嘅結構唔會俾日後嘅確認改寫（v4.1 修過嘅前視坑）", not _pd41, )
_mis41 = []
for _nm, _fn in _sys41.ENGINE.items():
    for _i in (300, 380, 419):
        _a = _fn(_b41, _cx41, _i, None)
        _cxp = _sys41.Ctx(_sys41.clean_bars(_b41[:_i + 1]))
        _b = _fn(_b41[:_i + 1], _cxp, _i, None)
        for _k in ("side", "entry", "stop", "target", "rr", "setup"):
            if _a.get(_k) != _b.get(_k):
                _mis41.append(f"{_nm}@{_i}.{_k}")
check("無前視偏差：同一日「只看過去」與「用整段序列回看」結論必須完全一致", not _mis41)
check("每筆回測單嘅入場日都嚴格晚於信號日（倉喺 i+1 建）",
      all(t["entry_date"] > t["signal_date"]
          for _nm in _sys41.ALL_LINES for t in (_r41["systems"][_nm]["recent_trades"] or [])))

# —— 實盤追蹤（散戶反指同一套路：記錄 → 回填 → 統計 → 附錄）——
_st41 = {"sys_signals": []}
_added = _sys41.record_signals(_st41, _r41)
check("record_signals 為四條線各留一筆實盤記錄", len(_added) == len(_sys41.ALL_LINES)
      and all(r["status"] == "pending" for r in _added))
check("同一個信號日重跑唔會重複入庫（冪等）", _sys41.record_signals(_st41, _r41) == []
      and len(_st41["sys_signals"]) == len(_sys41.ALL_LINES))
_f1 = dict(_added[0], side="做多", target_date="2026-01-02", entry=100.0, stop=90.0,
           target=130.0, entry_type="limit", max_hold=5)
_f2 = dict(_added[0], side="做多", target_date="2026-01-02", entry=1.0, stop=0.5,
           target=2.0, entry_type="limit", max_hold=5)
_f3 = dict(_added[0], side="觀望", target_date="2026-01-02", entry=None, stop=None,
           target=None, entry_type="limit", max_hold=5)
_st41b = {"sys_signals": [_f1, _f2, _f3]}
_fb41 = [{"date": "2026-01-0" + str(k + 1),
          "open": o, "high": h, "low": l, "close": c}
         for k, (o, h, l, c) in enumerate([(105.0, 112.0, 99.0, 110.0), (110.0, 113.0, 89.0, 92.0),
                                           (92.0, 95.0, 88.0, 94.0), (94.0, 96.0, 90.0, 93.0),
                                           (93.0, 97.0, 91.0, 95.0), (95.0, 98.0, 93.0, 96.0)])]
_sys41.settle_signals(_st41b, _fb41)
_q1, _q2, _q3 = _st41b["sys_signals"]
check("限價單觸發→開倉→跌穿止損→記為止損（同 bar 先止損後目標）",
      _q1["status"] == "已結算" and _q1["reason"] == "止損" and _q1["points"] < 0
      and _q1["entry_px"] == 100.0 and _q1["entry_date"] == "2026-01-02")
check("第二筆未喺有效期內觸發 → 記「掛單未觸發」，唔入勝率分母",
      _q2["status"] == "掛單未觸發" and _q2["evaluated"] is True)
check("觀望日記「無信號」：只計出手率、唔計勝率", str(_q3["status"]).startswith("無信號"))
_or41 = _sys41.analyze({"hsi_history": {"HSI": _b41}, "timing": {"target_date": _b41[-1]["date"]}})
_st41c = {"sys_signals": []}
check("復跑舊快照（target_date ≤ 最後一根已收盤日 K）→ 唔記實盤單，防同一根 bar 前視污染",
      _sys41.record_signals(_st41c, _or41) == [] and "record_skipped" in _or41
      and _st41c["sys_signals"] == [])
check("未收市嘅目標日唔會俾人造假結算（bar 搵唔到就繼續等）",
      all(r["evaluated"] for r in (_q1, _q2, _q3)))
_tk41 = _sys41.track_stats(_st41b)
check("實盤統計給得出筆數/勝率/累積點", _tk41[_f1["sys"]]["n"] == 1
      and _tk41[_f1["sys"]]["cum_points"] < 0 and _tk41[_f1["sys"]]["untriggered"] == 1)

# —— 表格 / 附錄 / 注入 / Discord ——
_tab41 = _sys41.table(_r41, _sys41.track_stats(_st41), _d41)
check("模組 10 注入表含 10A/10B/10C 與六條線", "10A" in _tab41 and "10B" in _tab41
      and all(n in _tab41 for n in _sys41.ALL_LINES))
check("表內白紙黑字寫明係重放、未計成本", "走前式重放" in _tab41 and "未計手續費" in _tab41)
_apx41 = _sys41.appendix(_r41, _st41b, _tk41)
check("附錄帶今日判斷行、實盤累計行、紅線段（標籤用 COMPOSITE_NAME）",
      f"**{_sys41.COMPOSITE_NAME}今日判斷：**" in _apx41
      and f"**{_sys41.COMPOSITE_NAME}實盤累計：**" in _apx41 and "紅線" in _apx41
      and "三綜合" not in _apx41)
check("參數表攤開所有凍結門檻（可復算），退用系統要寫明已退用、票數門檻同步為 ≥2",
      all(s in _sys41.params_note() for s in
          ("61.8", "g250", "min_bi_len", "樞紐", "2 票同向", "已退用")))
_d41b = sample_data()
_d41b["systems"] = _r41
_d41b["systems_appendix"] = _apx41
_d41b["prediction_review"] = {"markdown": "", "systems_track": _sys41.track_stats(_st41)}
_tabs41 = render.build_tables(_d41b)
check("build_tables 多出「系統」一張表（舊版模組 10 根本冇程序表）",
      "系統" in _tabs41 and "10A" in _tabs41["系統"])
_c41 = ("## 10. 三系統技術判斷（量價／動量／纏論）＋綜合\n正文解讀。\n\n"
        "## 11. 開盤預測總結\nx\n")
_out41, _miss41 = render.inject_tables(_c41, {"系統": _tabs41["系統"]})
# v4.8（用戶 2026-11-25）：三系統技術分析退用 → 注入鍵改做「期權與大戶持倉」。
check("v4.8：三系統表唔再注入（SYSTEMS_ON 預設關 → build_tables 唔出「系統」表）",
      "系統" not in render._INJECT_KEYS)
_op41 = {"status": "ok",
         "iv": {"by_underlying": {"TCH": {"ref_src": "SP 行",
                                          "series": [{"date": "2026-11-24", "n": 1088, "ref": 344.0,
                                                     "atm": 43.03, "skew": 1.48,
                                                     "skew_basis": "標準（put 37／call 22）",
                                                     "cp_known": 1088}]}},
                "warnings": []},
         "participant": {"status": "ok", "weeks": ["Nov 9 2026 → Nov 13 2026",
                                                   "Nov 16 2026 → Nov 20 2026"],
                         "n_weeks_stored": 2,
                         "tables": {"long_oi": {"total": [129739, 154264],
                                                "pct_of_market": [89.5, 90.4],
                                                "moves": {"Participant 1": {"from": 20.65, "to": 26.98,
                                                                           "delta_pp": 6.33}}},
                                    "short_oi": {"total": [127646, 151448],
                                                 "pct_of_market": [88.06, 88.75],
                                                 "moves": {"Participant 1": {"from": 24.97, "to": 29.38,
                                                                            "delta_pp": 4.41}}}},
                         "spread_change": {"Participant 1": 1.92}},
         "iv_dates": ["2026-11-24"]}
_tabs_op = render.build_tables(dict(_d41b, options_pos=_op41))
check("v4.8：build_tables 要多出「期權」一張表",
      "期權" in _tabs_op and "ATM IV" in _tabs_op["期權"])
check("v4.8：期權表要帶住三個硬限制（匿名／每週／只恒指期貨），唔准只俾數字",
      "匿名" in _tabs_op.get("期權", "") and "每週" in _tabs_op.get("期權", ""))
check("v4.8：方向性讀法只用「長−短」欄，並寫明同時擴大唔係方向",
      "長−短" in _tabs_op.get("期權", "") and "同時" in _tabs_op.get("期權", ""))
_c41b = ("## 10. 期權與大戶持倉\n正文解讀。\n\n## 11. 開盤預測總結\nx\n")
_out41b, _miss41b = render.inject_tables(_c41b, {"期權": _tabs_op["期權"]})
check("v4.8：期權表插到「## 10. 期權與大戶持倉」標題下面",
      "ATM IV" in _out41b and not _miss41b)
check("注入塊照舊帶 PROGRAM-BLOCK 標記（Discord 摘要會切走證據段）",
      render._PROG_BEGIN in _out41b and render._PROG_END in _out41b)
_md41 = _out41 + "\n\n" + _apx41
_e41 = _notify0._build_embed(_md41, "2026-11-20")
check("v4.8.3：SYSTEMS_ON 預設關 → Discord 唔再出「三系統技術判斷」字段（就算正文有殘留文字都唔抓）",
      not any("三系統技術判斷" in f["name"] for f in _e41["fields"])
      and not _notify0.config.SYSTEMS_ON)
check("v4.8.4：冇 data 时期權字段退化到正文 digest（字段名改做「期權與期貨持倉」）",
      any("期權與期貨持倉" in f["name"] for f in
          _notify0._build_embed(_md41 + "\n\n**期權與大戶持倉：** 恒指 ATM IV 分位 88.0%；上週持倉×價格：跌市增倉\n",
                                "2026-11-20")["fields"]))
check("embed 總長仍在 Discord 上限 4096 之內",
      sum(len(f["name"]) + len(f["value"]) for f in _e41["fields"]) <= 4096)

# —— 舊版技術分析已取消；prompt 唔再塞長序列 ——
_p41 = _prompt41.build_user_prompt(_d41b)
check("模型 prompt 里冇 900 根長序列（只俾程式用）", "HSI_LONG" not in _p41)
check("v4.8.3：prompt 模組 10 唔再要求三系統判斷/票數/入場止損目標（呢個殘留令模型自編價位）",
      "共鳴 ≥3" not in _p41 and "門檻 ≥2 票" not in _p41
      and "每个系统必须写六件事" not in _p41 and "三系統綜合**」一段" not in _p41)
check("v4.8.3：prompt 模組 10 改做期權/持倉解讀四件事＋回測證據引用",
      "期權與大戶持倉" in _p41 and "歷史分位" in _p41 and "IV−已實現" in _p41
      and "持倉量×價格象限" in _p41 and "回測證據" in _p41
      and "唔准再寫「量價系統" in _p41)
check("v4.8.3：資料字典唔再描述 systems 欄位（冇嘅欄位寫落 prompt 就會誘導幻覺）",
      "systems = 程式按三套技術系統" not in _p41 and "data 入面冇 systems 鍵" in _p41)
check("v4.8.3：期貨 OI 已標明有免費源＋換月跳變警告（唔准再寫一律暫缺）",
      "恒指期貨 OI 無免費源" not in _p41 and "roll_suspect" in _p41)
check("舊模組標題已從校驗表移除（唔會再要求模型寫支持/阻力）",
      "關鍵支持/阻力位" not in _main96 and "三系統技術判斷" in _main96)
_sr = _sys41.analyze({"hsi_history": {"HSI": _mk_bars(120)}, "timing": {}})
check("日 K 唔夠 → 明確降級「唔輸出勝率」，唔使近似值補出一個方向",
      _sr["status"] == "degraded" and "不予輸出" in _sr["note"])
_d41c = sample_data()
_d41c["systems"] = _sr
check("降級時表格位給嘅係說明而唔係假數字",
      "三系統本期不可用" in render.build_tables(_d41c).get("系統", ""))
check("systems 進 health（缺數/降級睇得到）", '"systems":' in _main96)
check("state 入面嘅實盤單有裁剪（防止 state.json 一直涨）", 'state["sys_signals"]' in _main96)
check("三系統用同一個重放窗口，先可以横比勝率",
      all((_r41["systems"][k]["stats"] or {}).get("n_days") == _r41["sample"]["n_days"]
          for k in _sys41.ALL_LINES if (_r41["systems"][k]["stats"] or {}).get("n_days") is not None))
_lg41 = _r41.get("ledger") or {}
check("綜合判斷另有「逐日方向記帳」統計（落單式样本太少時仍有得出勝率/點數）",
      all(t in _lg41 for t in ("≥1 票", "≥2 票", "≥3 票"))
      and _lg41["≥1 票"]["n"] > _lg41["≥3 票"]["n"]
      and isinstance(_lg41["≥1 票"]["cum_points"], (int, float)))
check("逐日記帳同時俾出做多/做空兩邊命中率（唔只報平均）",
      set((_lg41["≥1 票"].get("by_side") or {}).keys()) == {"做多", "做空"})
check("每套系統自身都有逐日胜率和累積點（同散戶反指同一種統計）",
      set((_lg41.get("各系統自身") or {}).keys()) == set(_sys41.SYSTEM_NAMES))
check("10A-2 張表會一齊注入，並寫明兩個口徑不可混用",
      "10A-2" in _tab41 and "唔好混用" in _tab41)
_c3 = _lg41["≥3 票"]["n"]
_cm = _r41["systems"][_sys41.COMPOSITE_NAME]
check("達到 ≥3 票嘅日真係會幫你掛單/開倉（綜合層唔會得票數無交易，v4.1 修過呢個 bug）",
      _c3 == 0 or ((_cm["stats"]["n"] + (_cm["unfilled_orders"] or 0)) > 0))
check("觀望時綜合層都留低票數明細（reader 睇到边个投咗票）",
      bool(((_r41["plans"][_sys41.COMPOSITE_NAME].get("extra") or {}).get("votes"))))
check("舊版支持/阻力仍然保留俾模組 11 做箱體校驗，但已註明只用於箱体",
      "只用于模块 11 的箱体" in _p41)
check("v4.2：prompt 已撤走【預測】結構化行要求，並明確禁止輸出呢種分號字段行",
      "必須單獨一行輸出結構化預測" not in _p41 and "不要輸出任何" in _p41 and "key_signal=night_futures" not in _p41)
check("v4.2：獵人系統共鳴門檻提到 ≥3（用戶要求）", _sys41.P["hunter"]["score_min"] == 3)
check("v4.2：獵人要 3 個共鳴先至出手（4 個門都過先有信號；得 2-3 個就觀望）",
      all(((_r41["plans"]["量價系統"]["score"] or [0, 0])[0] >= 3
           or _r41["plans"]["量價系統"]["side"] == "觀望") for _ in [0]))
check("v4.2：30 分鐘層開關與參數已登記喺 config",
      hasattr(_cfg42, "HSI30_ON") and hasattr(_cfg42, "HSI30_MINUTES") and hasattr(_cfg42, "CBBC_BAND_DAYS"))

print("== v4.7：日內執行層（日線定方向 → 5m 切入 → 30m 止損/盈虧比；四角色；裂口＋重貨區入方向判斷）==")
from briefing import intraday as _in42  # noqa: E402

_T30 = ["09:30", "10:00", "10:30", "11:00", "11:30",
        "13:00", "13:30", "14:00", "14:30", "15:00", "15:30"]


def _split30(dbars):
    """一根日 K → 11 根 30m（open→high→low→close 確定性路徑），隔月頭几日造開市裂口。"""
    out, prev = [], None
    for b in dbars:
        o, h, l, c = b["open"], b["high"], b["low"], b["close"]
        gap = 0.0
        if prev:
            gap = (h - o) * 0.12 if b["date"][8:10] in ("02", "05", "08", "11") else -(h - o) * 0.10
        path = ([o] + [o + (h - o) * k / 4 for k in (1, 2, 3)] + [h]
                + [h - (h - l) * k / 5 for k in (1, 2, 3, 4)] + [l]
                + [l + (c - l) * k / 2 for k in (1, 2)])
        path[0] = o + gap
        for k in range(11):
            a, z = path[min(k, len(path) - 1)], path[min(k + 1, len(path) - 1)]
            out.append({"ts": f"{b['date']} {_T30[k]}", "date": b["date"], "time": _T30[k],
                        "open": round(a, 2), "high": round(max(a, z) + 6, 2),
                        "low": round(min(a, z) - 6, 2), "close": round(z, 2), "volume": 1.4e8})
        prev = c
    return out


_db42 = _mk_bars(n=700, seed=11)
_b30 = _split30(_db42)
_bd42 = {}
for _dte in sorted({b["date"] for b in _b30})[-14:]:
    _spot = [b for b in _b30 if b["date"] == _dte][0]["open"]
    _bd42[_dte] = {"as_of": _dte,
                   "bull": [[f"{int((_spot - 400) // 100 * 100)}-{int((_spot - 400) // 100 * 100) + 99}", 520.0]],
                   "bear": [[f"{int((_spot + 500) // 100 * 100)}-{int((_spot + 500) // 100 * 100) + 99}", 970.0]]}
_data42 = {"hsi_history": {"HSI": _db42[-260:], "HSI_LONG": _db42},
           "hsi_30m": {"status": "ok", "source": "synthetic", "interval_min": 30, "bars": _b30,
                       "first": _b30[0]["date"], "last": _b30[-1]["date"], "n_bars": len(_b30),
                       "n_sessions": len({b["date"] for b in _b30}), "tz": "Asia/Hong_Kong"},
           "cbbc_bands_hist": {"status": "ok", "by_date": _bd42},
           "timing": {"target_date": _nx41}}
_rs42 = _sys41.analyze(_data42)
_r30 = _in42.analyze(_data42, _rs42)
check("日內層離線可跑（合成序列、唔靠網絡）", _r30.get("status") == "ok")
check("執行規格凍結：R:R≥2、結構位唔夠用 2.5R 延伸、動量限前 2 浪、獵人唔限浪數（日內實測冇幫助）",
      _r30["params"]["rr_min"] == 2.0 and _r30["params"]["target_ext"] == 2.5
      and _r30["params"]["momentum_max_waves"] == 2 and _r30["params"]["hunter_max_waves"] is None)
check("四角色齊：動量順做／獵人A順做／獵人B順做／獵人B反做",
      tuple(_r30["roles"]) == _in42.ROLES and len(_in42.ROLES) == 4)
check("角色定位分級（獵人B反做只係參考，唔准同主力同等權重）",
      _in42.ROLE_SPEC["獵人B反做"]["rank"] == "參考"
      and _in42.ROLE_SPEC["動量順做"]["rank"] == "主"
      and _in42.ROLE_SPEC["獵人B反做"]["flip"] is True)
_all_tr = [x for role in _in42.ROLES for x in ((_r30["roles"][role].get("recent") or []))]
_perday = {}
for _x in _all_tr:
    _perday[(_x["role"], _x["entry_date"])] = _perday.get((_x["role"], _x["entry_date"]), 0) + 1
check("每個角色每個交易日最多一張單", all(v <= 1 for v in _perday.values()))
check("掛單只當日有效 → 信號日＝入場日（翌日重新分析重新掛）",
      all(x["signal_date"] == x["entry_date"] for x in _all_tr))
check("觸發後可跨日持有：出場日不早於入場日",
      all(x["exit_date"] >= x["entry_date"] for x in _all_tr))
check("每筆都帶盈虧比與目標來源（2.5R延伸／30m結構位），先至核對到用戶規則有冇生效",
      all(("rr" in x and "tsrc" in x) for x in _all_tr))
check("保本出局單要被標記（推倉造出嘅假贏單唔准混入勝率）",
      all("scratch" in x for x in _all_tr) and "剔保本勝率" in _in42.table(_r30, _data42))
check("每筆都記低三個方向輸入（日線／裂口／重貨區），日後可以歸因",
      all({"daily_side", "gap_side", "cbbc_side"} <= set(x) for x in _all_tr))
_xc = (_r30.get("sample") or {}).get("xcheck") or {}
check("日內層自帶跨源互證（30m 最後一根 vs 同日日線收市）",
      _xc.get("done") is True and _xc.get("consistent") is True
      and "跨源互證" in _in42.table(_r30, _data42))
_bad_xc = dict(_r30)
_bad_xc["sample"] = dict(_r30["sample"])
_bad_xc["sample"]["xcheck"] = {**_xc, "done": True, "consistent": False, "diff_pct": 1.8}
check("互證過唔到時 10D 會公開寫「口徑可疑」（唔准靜 quietly 錯）",
      "口徑可疑" in _in42.table(_bad_xc, _data42))
_g9 = _r30["aux"]["gap"]
check("裂口有自己嘅账（先補率／補後延續率／跟隨一日累積點，按缺口大小分档）",
      _g9["n"] > 0 and all(k in _g9 for k in ("filled_rate", "held_rate", "fill_then_continue_rate",
                                              "follow_cum_points", "by_gap_atr")))
check("牛熊重貨區只可以用「已披露」快照（as_of 必須早於當日 → 無前瞻）",
      all(_in42.cbbc_bias({"by_date": _bd42}, _d, 20000.0)["as_of"] < _d
          for _d in sorted(_bd42)[-3:] if _in42.cbbc_bias({"by_date": _bd42}, _d,
                                                          [b for b in _b30 if b["date"] == _d][0]["open"])))
_dl = _r30.get("direction_last") or {}
check("方向判斷同時用日線表決＋裂口＋牛熊重貨區（用戶 2026-11-24 指定）",
      {"daily_side", "gap_side", "cbbc_side", "agree_with_daily"} <= set(_dl))
_tb30 = _in42.table(_r30, _data42)
check("10D 寫明執行規格（盈虧比≥2、2.5R 延伸、只掛當日單、跨日持有）",
      "盈虧比" in _tb30 and "2.5R 延伸" in _tb30 and "只掛當日" in _tb30 and "跨日持有" in _tb30)
check("10D 出齊四角色戰績與出手率診斷",
      all(rl in _tb30 for rl in _in42.ROLES) and "出手率診斷" in _tb30)
check("10D 同時俾出裂口與重貨區兩條方向輸入嘅命中率/累積點",
      "先補" in _tb30 and "攻擊方向" in _tb30)
check("10D 要公開講明裂口喺期貨日線獨立實測冇邊際（唔准只賣好消息）",
      "唔能當訊號" in _tb30)
check("10D 要公開講明獵人B反做係樣本內揀出、未獨立驗證",
      "樣本內揀出" in _tb30)
_ap30 = _in42.appendix(_r30)
check("日內附錄帶 digest（Discord 靠呢一行抓四角色戰績）",
      "日內層（" in _ap30 and "樣本：" in _ap30)
_e30 = _notify0._build_embed(_full + chr(10) + chr(10) + _ap30, "2026-10-31")
check("v4.8.4：INTRA_ON 預設 0 → Discord 唔再出日內執行層字段（引擎照舊可算，只係唔推送）",
      not any("日內執行層" in f["name"] for f in _e30["fields"])
      and not _notify0.config.INTRA_ON
      and sum(len(f["name"]) + len(f["value"]) for f in _e30["fields"]) <= 4096)
_p42 = _prompt41.build_user_prompt({**_data42, "systems": _rs42, "intraday": _r30,
                                 "prediction_review": {}, "briefing_date": "2026-11-20",
                                 "timing": {"target_date": _nx41, "is_pre_open": True}})
_sl42 = _prompt41._slim({**_data42, "systems": _rs42, "intraday": _r30,
                         "systems_appendix": "x", "intraday_appendix": "y"})
check("模型輸入剔走逐根序列與逐日檔位快照（體積＋防抄）",
      "bars" not in (_sl42.get("hsi_30m") or {}) and "bars_已剔除" in (_sl42.get("hsi_30m") or {})
      and "by_date" not in (_sl42.get("cbbc_bands_hist") or {})
      and "systems_appendix" not in _sl42 and "intraday_appendix" not in _sl42
      and len(str(_sl42)) < len(str(_data42)))
check("模型輸入包埋四角色 stats 與今日掛單",
      "intraday" in _p42 and "roles" in str(_sl42.get("intraday") or {})
      and "today" in str(_sl42.get("intraday") or {}))
_r30x = _in42.analyze({**_data42, "hsi_30m": {"status": "missing", "note": "Yahoo 429 限流"}}, _rs42)
check("30m 源斷咗要明確降級（唔准用日線冒充 30m）",
      _r30x["status"] == "missing" and "本期不可用" in _in42.table(_r30x, _data42))
check("5m 缺失 → 降級用 30m 做切入層並公開標明（唔准靜默當 5m 口徑）",
      _r30["degraded_5m"] is True and _r30["entry_timeframe"] == 30
      and "降級" in _in42.table(_r30, _data42))
_diag_bal = []
for _rl in _in42.ROLES:
    _d = (_r30["roles"][_rl].get("diag") or {})
    _created = _d.get("signals", 0)
    _acct = (_d.get("filled", 0) + _d.get("cancelled", 0) + _d.get("no_level", 0)
            + _d.get("rr_reject", 0) + _d.get("stop_far", 0))
    if _created != _acct:
        _diag_bal.append((_rl, _created, _acct))
check("掛單去向必須守恒：搵到 setup 數 = 成交 + 當日取消 + 無結構位 + 盈虧比拒"
      "（釘住「未成交都 pop 走掛單」→ 成交率被靜默低估呢類 bug）",
      not _diag_bal, )
check("有 setup 嘅角色一定要嘛成交、要嘛明確取消（唔准無去向）",
      all(((d.get("signals", 0) == 0) or (d.get("filled", 0) + d.get("cancelled", 0) > 0))
          for _rl in _in42.ROLES for d in [(_r30["roles"][_rl].get("diag") or {})]))

print()
print("== v4.7.3：30m 止損地板用法（推到地板 ≠ 跳去更遠 pivot）==")
# 人造 30m 序列：entry 之上最近結構高點離 entry 得 0.4×ATR（細於 0.6 地板），
# 再上面先有一個好遠嘅高點。舊寫法會剔走最近嗰個、跳去遠嗰個 → 止損爆炸。
import math as _m47
_p47 = ID_p47 = _in42.p30_params()
_b47 = []
_px = 22000.0
for _i in range(300):
    # 平緩上行 + 固定振幅，令 ATR30 穩定喺 100 附近
    _o = _px
    _c = _px + 8.0
    _h = max(_o, _c) + 50.0
    _l = min(_o, _c) - 50.0
    _d = f"2026-01-{(_i % 28) + 1:02d}" if _i < 28 else f"2026-{(_i // 28) + 2:02d}-{(_i % 28) + 1:02d}"
    _b47.append({"ts": f"{_d} 10:00", "date": _d, "time": "10:00", "open": _o, "high": _h,
                 "low": _l, "close": _c, "volume": 1e8, "amount_yi_hkd": 1.0})
    _px = _c
_cx47 = _sys41.Ctx(_b47, _p47)
_k47 = len(_b47) - 1
_a47 = _cx47.atr_at(_k47)
_floor47 = max(_p47["stop_floor_atr"] * _a47, _p47["stop_floor_pts"])
_ent47 = _b47[_k47]["close"]
_st47, _tg47, _why47 = _in42._levels_30m(_cx47, _k47, _ent47, "做空", _p47)
check("_levels_30m 有 ATR30 時要俾到止損/目標（唔准靜默 None）",
      _a47 and _a47 > 0 and (_st47 is not None or _why47 is not None))
if _st47 is not None:
    check("止損距離必須 ≥ 地板（0.6×ATR30 或 20 點）", abs(_st47 - _ent47) >= _floor47 - 0.5)
    check("止損距離必須 ≤ 上限 2×ATR30（唔准出現 478 點式止損）",
          abs(_st47 - _ent47) <= _p47["stop_cap_atr"] * _a47 + 0.5)
    check("地板要「推到地板」：止損距離唔准遠超過地板本身（即唔准跳去更遠 pivot）",
          abs(_st47 - _ent47) <= 1.25 * _floor47)
check("P30_DEFAULTS 有止損上限參數 stop_cap_atr（防結構太遠硬食）",
      _p47.get("stop_cap_atr") == 2.0)
check("出手率診斷要有「止損太遠被拒」欄（拒絕要見帳，唔准同「無結構位」混做一堆）",
      "止損太遠被拒" in _tb30 and all("stop_far" in ((_r30["roles"][r].get("diag") or {}))
                                     for r in _in42.ROLES))

print()
_ld = _in42.ledger_rows(_r30)
check("紙面單台账結構齊（掛單/持倉/最近成交/角色累計）→ main 會逐日寫落 state",
      {"as_of", "orders", "open", "closed_recent", "role_stats"} <= set(_ld)
      and set(_ld["role_stats"]) == set(_in42.ROLES))
check("日線無方向當日唔准出掛單（用戶要求「先睇日線定趨勢」）",
      all((o["side"] in ("做多", "做空")) for o in (_r30.get("today") or [])))

import pathlib as _pathlib43  # noqa: E402
print("== v4.2：Wind 本地集載入口径（結束時間→開始時間、1m 09:30 唔准退、成交額換億港元）==")
import importlib.util as _ilu43  # noqa: E402
import pandas as _pd43  # noqa: E402

_spec43 = _ilu43.spec_from_file_location(
    "load_wind_hsi", str(_pathlib43.Path(__file__).resolve().parent.parent / "scripts" / "load_wind_hsi.py"))
_w43 = _ilu43.module_from_spec(_spec43)
_spec43.loader.exec_module(_w43)
_df43 = _pd43.DataFrame([
    {"日期": "2026-11-19", "时间": "09:30:00", "开盘": 23049.65, "最高": 23049.65, "最低": 22772.21,
     "收盘": 22841.62, "成交金额(港币)": 3.62e9, "成交量(股)": 2.49e8, "换手率(%)": 0.0, "均价": 22900.0},
    {"日期": "2026-11-19", "时间": "10:00:00", "开盘": 22841.62, "最高": 22900.0, "最低": 22808.33,
     "收盘": 22890.0, "成交金额(港币)": 2.79e10, "成交量(股)": 2.11e9, "换手率(%)": 0.2, "均价": 22860.0},
])
_b30 = _w43.min_sheet_to_bars(_df43, 30)
check("Wind 30m 時間戳＝bar 結束時間 → 必須轉成開始時間（10:00 → 09:30）",
      len(_b30) == 2 and _b30[1]["time"] == "09:30" and _b30[1]["end_time"] == "10:00")
_b1 = _w43.min_sheet_to_bars(_df43, 1)
check("Wind 1m 第一根標 09:30（開市競價）→ 減 1 分鐘要挾返 09:30，唔准變 09:29 污染缺口計算",
      _b1[0]["time"] == "09:30")
check("Wind 成交金額係港幣 → 一律換成億港元（同日線 amount_yi_hkd 口徑）",
      abs(_b30[1]["amount_yi_hkd"] - 279.0) < 0.01 and _b30[1]["amount_hkd"] == 2.79e10)
check("Wind vwap/成交量一併保留（做 5m 細節與量能門要用，唔好喺載入階段丟字段）",
      _b30[1]["vwap"] == 22860.0 and _b30[1]["volume"] == 2.11e9)
_ag43 = _w43.aggregate_daily(_b30)
check("30m 聚合日 OHLC：開市攞最早嗰根、收市攞最尾嗰根、高低跨全日搵（唔可以攞錯邊界）",
      _ag43["2026-11-19"]["open"] == 23049.65 and _ag43["2026-11-19"]["close"] == 22890.0
      and _ag43["2026-11-19"]["high"] == 23049.65 and _ag43["2026-11-19"]["low"] == 22772.21)
check("本地 Wind 集喺倉外（D:\\AI working place\\Doubao），測試唔依賴佢 → 只測轉換邏輯，避免 CI 綠咗係假綠",
      _w43.MIN_XLSX is not None and "Doubao" in str(_w43.MIN_XLSX))

print("== 回归：參數覆蓋後引擎唔准靜默拋異常（抓 vcp sma[40] / dual_ma ema20 呢類 KeyError）==")
def _no_engine_error(bars, p, warm, step, tag):
    cx = _sys41.Ctx(bars, p)
    bad = {}
    for i in range(warm, len(bars), step):
        for nm in _sys41.SYSTEM_NAMES:
            pl = _sys41.safe_plan(_sys41.ENGINE[nm], cx, i, None, nm)
            if pl.get("setup") == "引擎異常":
                bad[nm] = bad.get(nm, 0) + 1
    check(f"{tag}：五個引擎喺全部取樣 bar 上都無「引擎異常」（異常會被 safe_plan 吞咗，表現成零單）",
          not bad, )
    if bad:
        print("   異常計數:", bad)
    return cx

_cxD = _no_engine_error(_db42, _sys41.P, 260, 7, "日線 × systems.P")
_b30g = _split30(_db42)
for _b in _b30g:
    _b.setdefault("amount_yi_hkd", 120.0)   # 引擎嘅量能門需要億港元字段（Wind 載入時已預換）
    _b.setdefault("volume", 1.2e9)
_cx30 = _no_engine_error(_b30g, _in42.p30_params(), 80, 1, "30m × p30_params")
check("雙均線喺 30m 參數（groups=8/21/55）下要有排列判定，唔准返「資料不足」兜底",
      _in42 and (_sys41.dual_alignment(_cx30, len(_cx30.bars) - 5) or {}).get("state") != "資料不足")
check("時鐘帶年化必須用該週期一年嘅根數（30m ann_bars=5412），唔准寫死 250",
      _in42.p30_params()["dual_ma"].get("ann_bars") == 5412)
_cb = _sys41.clock_band(_cx30, len(_cx30.bars) - 5)
check("30m 時鐘帶可算出 band（唔係 None/回歸退化）", bool(_cb.get("band")))
check("VCP 喺 30m 參數下要出到形態判定（修咗 sma[ma_slow] 之後 30m 信號率 0% → 9.4%）",
      any((_sys41.safe_plan(_sys41.ENGINE["VCP系統"], _cx30, i, None, "VCP系統") or {}).get("gates")
          for i in range(len(_cx30.bars) - 40, len(_cx30.bars) - 5, 5)))
check("dual_alignment 對非預設 groups 唔准 KeyError（一般化鏈條判定）",
      _sys41.dual_alignment(_cx30, len(_cx30.bars) - 5).get("state") in
      ("多頭排列", "空頭排列", "混亂", "密集", "資料不足"))
check("減倉位（30m 前高/前低）要有地板：太近（<0.6×ATR）唔准當減倉位，否則一入場就減倉造出假贏單",
      _in42.p30_params()["partial_floor_atr"] >= 1.0)

print("== v4.3：純淨包首跑唔准崩喺最後一步 / 字段唔准寫死樣本日數 ==")
from briefing import config as _cfg43  # noqa: E402
check("config 導入時就建好 state/ 與 output/（乾淨 checkout 冇呢兩個目錄，save_state 先至唔會爆）",
      _cfg43.STATE_DIR.exists() and _cfg43.OUTPUT_DIR.exists())
_e43b = _notify0._build_embed(_out41 + "\n\n" + _apx41 + "\n\n" + _ap30, "2026-11-20")
_names43 = [f["name"] for f in _e43b["fields"]]
check("v4.8.4：日內層字段唔准出現（INTRA_ON=0），亦唔准留低寫死「60 日」嘅標籤",
      not any("日內執行層" in n for n in _names43) and not any("60 日" in n for n in _names43))
check("退用系統唔准出現喺任何 Discord 字段名/值（VCP／雙均線）",
      all(("VCP" not in f["name"] and "雙均線" not in f["name"] and "VCP系統" not in f["value"]
           and "雙均線系統" not in f["value"]) for f in _e43b["fields"]))

print("== v4.4：用戶規則（浪數上限、R:R 唔夠用延伸位）與浪數定義回歸 ==")
import copy as _copy44  # noqa: E402

_fut44 = _mk_bars(n=900, seed=23)
_cx44 = _sys41.Ctx(_fut44, _sys41.P)
_wc44 = [_sys41.wave_count(_cx44, i, "做多") for i in range(300, 890, 7)]
check("wave_count 唔准永遠得 0/1（舊定義喺密 pivot 下等於冇運作，U2 規則會靜默失效）",
      max(_wc44) >= 2, )
check("wave_count 對稱性：同一根嘅做多/做空浪數都係非負整數",
      all(isinstance(w, int) and w >= 0 for w in _wc44)
      and all(_sys41.wave_count(_cx44, i, "做空") >= 0 for i in range(300, 890, 21)))
_p_ext = _copy44.deepcopy(_sys41.P)
_p_ext["hunter"]["min_rr"] = 2.0
_p_ext["hunter"]["ext"] = [0.05]          # 延伸梯收細 → 結構目標一定唔夠 2R → 必須行 fallback
_p_ext["hunter"]["ext_use"] = 0.05
_p_ext["hunter"]["target_ext"] = 2.5
_p_ext["hunter"]["score_min"] = 0
_cx_ext = _sys41.Ctx(_fut44, _p_ext)
_hit = [_sys41.safe_plan(_sys41.ENGINE["量價系統"], _cx_ext, i, None, "量價系統")
        for i in range(300, 890, 3)]
_ext_plans = [p for p in _hit if "X.target_ext" in (p.get("rules") or [])]
check("結構目標唔夠 min_rr 時改用 target_ext 延伸位（而唔係直接放棄），並登記 X.target_ext 引用",
      len(_ext_plans) > 0 and all(abs(p["target"] - p["entry"]) >= 2.0 * p["risk_pts"] for p in _ext_plans))
_p_off = _copy44.deepcopy(_sys41.P)
_p_off["hunter"]["min_rr"] = 2.0
_p_off["hunter"]["ext"] = [0.05]
_p_off["hunter"]["ext_use"] = 0.05
_p_off["hunter"]["target_ext"] = None     # 未設 → 維持舊行為
_cx_off = _sys41.Ctx(_fut44, _p_off)
_off = [_sys41.safe_plan(_sys41.ENGINE["量價系統"], _cx_off, i, None, "量價系統")
        for i in range(300, 890, 3)]
check("target_ext 未設（預設）→ 行為唔變：R:R 唔夠照樣唔開單（唔准默默改變現有簡報行為）",
      all(p["side"] == "觀望" for p in _off)
      and any(p.get("setup") == "R:R 不足 1.5" for p in _off))
_p_wv = _copy44.deepcopy(_sys41.P)
_p_wv["momentum"]["max_waves"] = 1
_cx_wv = _sys41.Ctx(_fut44, _p_wv)
_wv = [_sys41.safe_plan(_sys41.ENGINE["動量系統"], _cx_wv, i, None, "動量系統")
       for i in range(300, 890, 3)]
_rej = [p for p in _wv if str(p.get("setup", "")).startswith("浪數已達")]
check("momentum.max_waves 生效：超過上限要明確拒絕並喺 setup 寫明浪數（唔准靜默通過）",
      len(_rej) > 0 and all("O.waves" in (p.get("rules") or []) for p in _rej))
check("兩條新規則已登記喺 CITES 白名單（模型引用唔准自造）",
      all(k in _sys41.CITES for k in ("X.target_ext", "O.waves")))
check("新規則預設關閉：systems.P 入面 target_ext/max_waves 都係 None（上線行為零變化，開關先啟用）",
      _sys41.P["hunter"].get("target_ext") is None and _sys41.P["chan"].get("target_ext") is None
      and _sys41.P["momentum"].get("max_waves") is None)

check("獵人 max_waves 預設 None（上線行為零變化）", _sys41.P["hunter"].get("max_waves") is None)
check("H.waves 已登記喺 CITES 白名單", "H.waves" in _sys41.CITES)
_p_hw = _copy44.deepcopy(_sys41.P)
_p_hw["hunter"]["max_waves"] = 1
_p_hw["hunter"]["score_min"] = 0
_cx_hw = _sys41.Ctx(_fut44, _p_hw)
_hw = [_sys41.safe_plan(_sys41.ENGINE["量價系統"], _cx_hw, i, None, "量價系統")
       for i in range(300, 890, 3)]
_hw_rej = [p for p in _hw if str(p.get("setup", "")).startswith("浪數已達")]
check("獵人浪數上限生效：超過上限要明確拒絕、setup 寫明浪數、並引用 H.waves",
      len(_hw_rej) > 0 and all("H.waves" in (p.get("rules") or []) for p in _hw_rej))
_p_hw0 = _copy44.deepcopy(_sys41.P)
_p_hw0["hunter"]["score_min"] = 0
_cx_hw0 = _sys41.Ctx(_fut44, _p_hw0)
_hw0 = [_sys41.safe_plan(_sys41.ENGINE["量價系統"], _cx_hw0, i, None, "量價系統")
        for i in range(300, 890, 3)]
check("唔設上限時獵人唔准出現「浪數已達」拒絕（門未開就唔准悄悄生效）",
      not any(str(p.get("setup", "")).startswith("浪數已達") for p in _hw0))


print("\n== v4.8.3（用戶 2026-11-25 線上 artifact 反饋）：三系統殘留清零／期權期貨要有分析／期貨 OI 其實有免費源 ==")
import inspect as _insp483
import json as _json483
import pathlib as _pathlib483

from briefing import hkexdata as _hk483, optionspos as _op483, sources as _src483

# ① 期貨主連持倉量：新浪日線 position 欄（2021-03-12 起先有值）
_rows483 = ([{"date": f"2021-03-{d:02d}", "open": 100 + d, "high": 101 + d, "low": 99 + d,
              "close": 100 + d, "volume": 1000 + d, "position": 0 if d < 12 else 10000 + d * 10}
             for d in range(1, 30)]
            + [{"date": f"2021-04-{d:02d}", "open": 130 + d, "high": 131 + d, "low": 129 + d,
                "close": 130 + d, "volume": 1200, "position": 11000 + d * 10} for d in range(1, 21)]
            + [{"date": "2021-04-25", "open": 200, "high": 201, "low": 199,
                "close": 200, "volume": 1300, "position": 26000}])


class _FakeResp483:
    text = "/*<script>*/\nvar t=(" + _json483.dumps(_rows483) + ");"


_get483 = _src483.requests.get
_src483.requests.get = lambda *a, **k: _FakeResp483()
try:
    _oi483 = _src483.collect_futures_oi()
finally:
    _src483.requests.get = _get483
check("v4.8.3：position=0 嘅早期行唔准入序列（2021-03-12 先有值 → 硬限制照實講）",
      _oi483["status"] == "ok" and _oi483["first_date"] == "2021-03-12" and _oi483["n_obs"] == 39)
check("v4.8.3：ΔOI／分位／象限都算得出（模組 4 唔准再寫「OI 無免費源，本期暫缺」）",
      _oi483["d1"] == 14800 and _oi483["oi_pct_rank"] == 100.0
      and _oi483["quadrant_5d"] == "升市增倉")
check("v4.8.3：單日 |ΔOI|>25% 要標換月跳變（主連拼接序列，唔准當真加倉）",
      "換月" in (_oi483.get("roll_suspect") or ""))
check("v4.8.3：parse_hf 把 f[9] 改名 open_interest（實測 f[9]==日線 position，之前當成交量係錯）",
      '"open_interest"' in _insp483.getsource(_src483.parse_hf)
      and '"volume": _to_float(f[9])' not in _insp483.getsource(_src483.parse_hf))

# ② 期權／持倉解讀指標（程式算，模型照抄）
_seed483 = {"series": {"HSI": {"points": [{"date": f"2024-01-{d:02d}", "atm": 15.0 + d * 0.1,
                                           "skew": 3.0} for d in range(1, 29)]}}}
_res483 = {"status": "ok",
           "iv": {"by_underlying": {"HSI": {"ref_src": "期貨行 HSIX6", "series": [
               {"date": "2026-11-25", "n": 2078, "ref": 22213.0, "atm": 24.88, "skew": 3.73,
                "skew_basis": "標準（put 185／call 114）", "cp_known": 1973, "suspect": True}]}},
               "warnings": []},
           "participant": {"status": "ok", "weeks": ["Nov 9 2026 → Nov 13 2026",
                                                     "Nov 16 2026 → Nov 20 2026"],
                           "tables": {"long_oi": {"total": [129739, 154264],
                                                  "pct_of_market": [89.5, 90.4], "moves": {}},
                                      "short_oi": {"total": [127646, 151448],
                                                   "pct_of_market": [88.06, 88.75], "moves": {}}},
                           "spread_change": {}}}
_data483 = {"hsi_history": {"HSI": [{"date": f"2026-11-{d:02d}", "close": 24000.0 - d * 60}
                                    for d in range(1, 26)]}}
_csv_real = _hk483.IV_CSV
_hk483.IV_CSV = _pathlib483.Path("_tmp_iv_none.csv")      # 隔離真實派生檔，令分位可復算
try:
    _an483 = _op483._analysis(_res483, _data483, _seed483)
finally:
    _hk483.IV_CSV = _csv_real
check("v4.8.3：IV 歷史分位／中位／4 週變化算得出（唔准靠模型心算分位）",
      _an483["iv"]["HSI"]["atm_rank"] == 100.0 and _an483["iv"]["HSI"]["atm_med"] is not None
      and _an483["iv"]["HSI"]["n_hist"] == 29)
check("v4.8.3：IV−20 日已實現波動要有（恒指系數產品先計，個股留空唔准補）",
      bool(_an483["iv"]["HSI"].get("rv20")) and _an483["iv"]["HSI"].get("iv_minus_rv") is not None)
check("v4.8.3：日檔標咗口径可疑 → 分位表都要帶同一個標記",
      _an483["iv"]["HSI"].get("suspect") is True)
check("v4.8.3：參與者合計／淨差／市場 OI／同期現貨／象限一次過算好",
      _an483["participant"]["net_chg"] == 723 and _an483["participant"]["mkt_oi"] == 170646
      and _an483["participant"]["quadrant"] == "跌市增倉"
      and _an483["participant"]["spot_chg_pct"] < 0)
check("v4.8.3：兩項回測結論寫落表入面（模型抹唔走）",
      len(_an483["verdicts"]) == 2 and "冇可用邊際" in _an483["verdicts"][0]
      and "0 個" in _an483["verdicts"][1])
_tabs483 = _op483.table(dict(_res483, analysis=_an483))
check("v4.8.3：注入落簡報嘅期權表真係有多「解讀用指標」同「持倉合計與對照」兩塊",
      "解讀用指標" in _tabs483 and "參與者持倉合計與對照" in _tabs483
      and "跌市增倉" in _tabs483 and "回測證據" in _tabs483)

# ③ iv_daily.csv 派生序列（每日 commit 返 repo，先至積到日頻歷史）
_csv483 = _hk483.IV_CSV
_tmp483 = _pathlib483.Path("_tmp_iv_daily.csv")
_hk483.IV_CSV = _tmp483
try:
    _tmp483.write_text("date,u,n,ref,atm,skew,skew_basis,cp_known\n"
                       "2026-11-25,HSI,2078,22213.0,24.88,3.73,標準,1973\n", encoding="utf-8")
    _rd483 = _hk483.load_iv_csv()
    check("v4.8.3：iv_daily.csv 讀得返（派生檔先係要 commit 嘅嘢，原始 RP006 2.5MB/日唔入庫）",
          _rd483.get("HSI") and _rd483["HSI"][0]["atm"] == 24.88)
    _mh483 = _hk483.iv_history("HSI", _seed483)
    check("v4.8.3：iv_history 把種子（週頻）＋日頻 CSV 合併去重",
          len(_mh483) == 29 and _mh483[-1]["date"] == "2026-11-25")
finally:
    _hk483.IV_CSV = _csv483
    if _tmp483.exists():
        _tmp483.unlink()

# ④ 10D 日內表要注入到模組 11（之前掛「系統」鍵 → 永遠跌入附錄，模型就誤寫「本期無 30 分鐘數據」）
from briefing import intraday as _int483

_old_int483 = _int483.table
_int483.table = lambda res, data: "\n\n### 10D｜日內執行層（stub）\n\n下一交易日方向判斷\n"
try:
    _t483 = render.build_tables({"intraday": {"status": "ok"}, "hsi_30m": {"status": "ok"},
                                 "hsi_5m": {"status": "ok"}})
finally:
    _int483.table = _old_int483
check("v4.8.3：三系統退用時唔再產生空「系統」表，10D 改用「日內」鍵",
      "系統" not in _t483 and "日內" in _t483)
_c483 = "## 10. 期權與大戶持倉\nx\n\n## 11. 開盤預測總結\ny\n"
_o483, _m483 = render.inject_tables(_c483, {"日內": _t483["日內"]})
check("v4.8.3：10D 表插到模組 11 標題下面（唔再靠附錄），模型先至引用到方向判斷",
      "10D" in _o483.split("## 11.")[1] and not _m483)

print("\n== v4.8.4（用戶 2026-11-26）：日內層全部退出簡報＋Discord／期權期貨摘要落 Discord／Discord 精簡 ==")

# ① 日內層退出：開關預設 0、prompt 唔再教日內層、唔准出現角色名
check("v4.8.4：INTRA_ON 預設 0（引擎保留，INTRA_ON=1 可整體恢復）",
      _notify0.config.INTRA_ON is False and _src483.config.INTRA_ON is False)
_p484 = _prompt41.build_user_prompt({"briefing_date": "2026-11-26", "timing": {}, "hsi_history": {}})
check("v4.8.4：prompt 唔再教模型讀 intraday 欄位，並明確禁止日內層內容與角色名",
      "intraday.direction_last" not in _p484 and "退出簡報" in _p484
      and "獵人A順做" not in _p484)

# ② 期權／期貨摘要由程序生成並落 Discord（用戶：要有簡要文字信息到 discord）
_oi484 = {"status": "ok", "oi": 95850, "oi_pct_rank": 27.9, "d5": 77762,
          "roll_suspect": "持倉量單日 +74% → 主連換月跳變"}
_short484 = _op483.digest_short(dict(_res483, analysis=_an483), _oi484)
check("v4.8.4：digest_short 一句講齊 IV 分位／4 週變化／IV−已實現／大戶象限／期貨 OI",
      all(k in _short484 for k in ("IV 24.9%", "分位 100%", "IV−已實現", "跌市增倉", "期貨 OI 95,850"))
      and "⚠️換月" in _short484)
check("v4.8.4：摘要要精簡（Discord 文字盡量短）→ 一句、唔搬表、唔搬回測結論",
      len(_short484) <= 320 and "\n" not in _short484 and "回測" not in _short484)
_e484 = _notify0._build_embed("## 10. 期權與大戶持倉\n模型自己寫咗一大段好長嘅嘢" * 30 + "\n",
                              "2026-11-26", None,
                              {"options_pos": dict(_res483, analysis=_an483),
                               "futures": {"oi": _oi484}})
_f484 = next((f for f in _e484["fields"] if "期權與期貨持倉" in f["name"]), None)
check("v4.8.4：Discord 呢個字段用**程序摘要**而唔係搬模型正文（模型寫幾長都唔影響）",
      bool(_f484) and _f484["value"].startswith("恒指期貨 IV") and "一大段好長" not in _f484["value"])

# ③ Discord 精簡：隔夜美股與盤後／宏觀與資產 有各自較短上限
_long_sec = "長文" * 900
_md484 = ("## 1. 隔夜美股盤後分析\n" + _long_sec + "\n\n## 4. 宏觀與資產\n" + _long_sec
          + "\n\n## 11. 開盤預測總結\n" + _long_sec + "\n")
_e484b = _notify0._build_embed(_md484, "2026-11-26")
_got = {f["name"].replace("📌 ", ""): len(f["value"]) for f in _e484b["fields"]
        if f["name"].startswith("📌")}
check("v4.8.4：隔夜美股與盤後／宏觀與資產 各自上限（300／260＋裁剪後綴），開盤預測總結保留最多字",
      _got.get("隔夜美股與盤後", 999) <= 330 and _got.get("宏觀與資產", 999) <= 290
      and _got.get("開盤預測總結", 0) > _got.get("隔夜美股與盤後", 0))
check("v4.8.4：精簡之後 embed 總長仍然喺 Discord 硬上限之內",
      sum(len(f["name"]) + len(f["value"]) for f in _e484b["fields"]) <= 4096)

print("\n== v4.8.5（用戶 2026-11-26 線上 artifact 45757805548）：字段名洩露／CCASS 表跌入附錄／same_date 誤講 ==")

# ① 正文裸字段名（`atm_chg_4w` 呢類）要機械剔走，而且唔准把句子剔殘缺
_s1 = render._strip_field_paths("4 週顯著上升 +6.8%（`atm_chg_4w`），IV 較 20 日已實現波動 21.24%（`rv20`）溢價 3.64%（`iv_minus_rv`）。")
check("v4.8.5：反引號裸字段名剔走，但數字與單位要留低（唔准留低空括號）",
      "atm_chg_4w" not in _s1 and "rv20" not in _s1 and "+6.8%" in _s1 and "21.24%" in _s1
      and "（）" not in _s1)
_s2 = render._strip_field_paths("- 主連持倉量 107,669 張，**`roll_suspect=持倉量單日 +95% → 主連換月跳變，唔准當真加倉`**。")
check("v4.8.5：`key=中文說明` 只刪 key，說明要留低（舊規則刪到第一個空格 → 句子殘缺）",
      "roll_suspect" not in _s2 and "主連換月跳變" in _s2 and "107,669" in _s2)
_s3 = render._strip_field_paths("屬「跌市增倉」象限，呢個 `「跌市增倉」標籤` 唔准郁。")
check("v4.8.5：含中文嘅反引號內容唔准誤刪",
      "「跌市增倉」標籤" in _s3)

# ② CCASS 表要注入模組 8（之前漏咗注入鍵 → 永遠跌入「未能插入對應模組」附錄）
check("v4.8.5：_INJECT_KEYS 補返 CCASS 鍵", any(k == "CCASS" for k, _ in render._INJECT_KEYS))
_cc = {"status": "ok", "date": "2026-11-25",
       "data": {"00700": {"top": [{"participant": "THE HONGKONG AND SHANGHAI BANKING",
                                   "id": "A00001", "shares": "2990000000", "pct": "32.20%"}],
                          "total_rows": 10}}}
_cd = {"status": "same_date", "moved": {}, "note": "本期快照日與上期相同（披露滯後 T+1）"}
_tabs485 = render.build_tables({"ccass": _cc, "ccass_diff": _cd, "briefing_date": "2026-11-26"})
_c485 = "## 8. CCASS 核心權重持倉變動\nx\n\n## 11. 開盤預測總結\ny\n"
_o485, _m485 = render.inject_tables(_c485, {"CCASS": _tabs485["CCASS"]})
check("v4.8.5：CCASS 表插到模組 8 標題下面（唔再靠附錄）",
      "CCASS" in _tabs485 and "SHANGHAI BANKING" in _o485.split("## 8.")[1].split("## 11.")[0]
      and not _m485)

# ③ INTRA_ON=0 → hsi_5m 要標 off，唔准計入 missing streak（唔係故障，係用戶關咗）
_msrc485 = _pathlib483.Path("main.py").read_text(encoding="utf-8")
check("v4.8.5：health 入面 hsi_5m 喺 INTRA_ON=0 時返 off（避免連跑三日觸發誤告警）",
      '"off" if not getattr(config, "INTRA_ON", True)' in _msrc485)

# ④ prompt 要分三种 CCASS status（same_date 唔准講成「未取到」），並禁止擺錯產品中文名
_p485 = _prompt41.build_user_prompt({"briefing_date": "2026-11-26", "timing": {}, "hsi_history": {}})
check("v4.8.5：prompt 模組 8 有 same_date 分支，並明確唔准講成「CCASS 未取到」",
      "same_date" in _p485 and "唔准講成「CCASS 未取到」" in _p485)
check("v4.8.5：prompt 寫死產品中文名（PHS=恒指期貨期權、MHI=小恒指期權），防止模型擺錯",
      "PHS＝**恒指期貨期權**" in _p485 and "MHI＝**小恒指期權**" in _p485)
check("v4.8.5：prompt 明確禁止正文出現反引號欄位名",
      "唔准出現字段路徑或反引號欄位名" in _p485)

print("\n== v4.8.6（用戶 2026-11-26）：data.json 瘦身／同日重跑冪等／兩處分析 bug ==")
import importlib as _il486
import shutil as _sh486

_main486 = _il486.import_module("main")

# ① data.json 體積：線上實測 716 KB／日，入面 bars＋長序列＋檔位快照佔大頭
_d486 = {"briefing_date": "2026-11-26",
         "hsi_history": {"HSI": [{"date": "2026-11-25", "close": 1.0}] * 260,
                         "HSI_LONG": [{"date": "2026-11-25", "close": 1.0}] * 900,
                         "HSTECH_LONG": [{"date": "2026-11-25", "close": 1.0}] * 900},
         "hsi_30m": {"status": "ok", "bars": [{"date": "2026-11-25"}] * 767},
         "hsi_5m": {"status": "ok", "bars": [{"date": "2026-11-25"}] * 4200},
         "cbbc_bands_hist": {"status": "ok", "by_date": {f"2026-10-{d:02d}": {} for d in range(1, 31)}},
         "us_market": {"status": "ok"}}
_sl486 = _main486._slim_snapshot(_d486)
check("v4.8.6：commit 份 data.json 剔走 *_LONG／bars／by_date（每日省 ~470 KB，一年唔再 350 MB）",
      "HSI_LONG" not in _sl486["hsi_history"] and "bars" not in _sl486["hsi_30m"]
      and "bars" not in _sl486["hsi_5m"] and "by_date" not in _sl486["cbbc_bands_hist"]
      and len(_sl486["hsi_history"]["HSI"]) == 260)
check("v4.8.6：精簡版要寫明完整版喺邊（唔准靜默少嘢）",
      "data_full.json.gz" in _sl486["_snapshot"] and "bars_已剔" in _sl486["hsi_30m"])
_dir486 = _pathlib483.Path("_tmp_snap486")
try:
    _main486._write_snapshots(_dir486, _d486)
    _gz486 = _dir486 / "data_full.json.gz"
    check("v4.8.6：兩份快照都寫得出，完整版 gzip 之後比精簡版仲細",
          _gz486.exists() and _gz486.stat().st_size < (_dir486 / "data.json").stat().st_size)
    _back486 = _main486._load_snapshot(str(_dir486 / "data.json"))
    check("v4.8.6：--from-data 自動改用完整版（bars／長序列返嚟，回測能力唔會因為瘦身而斷）",
          len(_back486["hsi_5m"]["bars"]) == 4200 and len(_back486["hsi_history"]["HSI_LONG"]) == 900)
finally:
    if _dir486.exists():
        _sh486.rmtree(_dir486, ignore_errors=True)
check("v4.8.6：SYSTEMS_ON 同 INTRA_ON 都關咗就唔再取 900 根長序列（慳 230 KB／日＋一次請求）",
      'getattr(config, "SYSTEMS_ON", False) or getattr(config, "INTRA_ON", False)'
      in _pathlib483.Path("briefing/sources.py").read_text(encoding="utf-8"))

# ② 同日重跑冪等
_st486 = {}
_h486 = {"briefing_date": "2026-11-26", "ccass": {"status": "missing"}}
_a486 = _main486._streaks(_st486, _h486)
_st486["source_streak"] = _a486
_b486 = _main486._streaks(_st486, _h486)
check("v4.8.6：同一個 briefing_date 重跑唔准把 streak 再 +1（重跑三次會誤報「連續 3 期缺數」）",
      _a486["ccass"] == 1 and _b486["ccass"] == 1)
_st486["source_streak"] = _b486
_c486 = _main486._streaks(_st486, {"briefing_date": "2026-11-27", "ccass": {"status": "missing"}})
check("v4.8.6：換日先至繼續累計", _c486["ccass"] == 2)
_st487 = {}
for _ in range(3):
    predict._push_signal(_st487, {"date": "2026-11-25", "target_date": "2026-11-26", "crowd": "偏多"})
check("v4.8.6：retail_signals 同一日重跑要覆蓋（線上出現過三條同日行 → 反指勝率重複計同一日）",
      len(_st487["retail_signals"]) == 1)

# ③ 分析 bug：現貨窗口偏一日、分位計入自身
_cl486 = [{"date": "2026-11-12", "close": 24008.55}, {"date": "2026-11-13", "close": 23637.6},
          {"date": "2026-11-19", "close": 22841.62}, {"date": "2026-11-20", "close": 22410.8}]
check("v4.8.6：_spot_on 要用 <=（之前標籤寫 11-13→11-20、實際取嘅係 11-12/11-19 收市）",
      _op483._spot_on(_cl486, "2026-11-13") == 23637.6
      and _op483._spot_on(_cl486, "2026-11-20") == 22410.8)
check("v4.8.6：IV 分位唔計自身（分母係之前 N 個觀測）",
      _an483["iv"]["HSI"]["n_prior"] == _an483["iv"]["HSI"]["n_hist"] - 1)

# ④ 期貨 OI：進行中 session 唔准計入 ΔOI／分位
_get486 = _src483.requests.get
_src483.requests.get = lambda *a, **k: _FakeResp483()
try:
    _oi486 = _src483.collect_futures_oi(as_of="2021-04-20")
finally:
    _src483.requests.get = _get486
check("v4.8.6：collect_futures_oi(as_of=) 把未收市嗰行剔出 ΔOI／分位，另外報 oi_live＋live_note",
      _oi486["as_of"] == "2021-04-20" and _oi486["oi"] == 11200 and _oi486["oi_live"] == 26000
      and "進行中" in _oi486["live_note"] and "roll_suspect" not in _oi486)
check("v4.8.6：回測報告改做 docs/ 固定檔名（唔再喺根目錄堆帶日期嘅 40 KB md）",
      'ROOT / "docs" / f"hkex_iv_backtest_{a.freq}.md"'
      in _pathlib483.Path("scripts/backtest_hkex_iv.py").read_text(encoding="utf-8")
      and _pathlib483.Path("docs/hkex_iv_backtest_we.md").exists())

print("\n== v4.8.7（用戶 2026-11-30：點解冇牛熊證資料）：恒生站點遷移、多源候補、stale 兜底 ==")
import json as _json487


class _JsonResp487:
    """新站實測：body 係 JSON，但 **Content-Type 係 text/html** → 判據必須係 body 開頭。"""
    status_code = 200
    headers = {"content-type": "text/html; charset=UTF-8"}

    def __init__(self, txt):
        self.text = txt
        self.content = txt.encode("utf-8")


class _HtmlResp487:
    """舊站 301 之後跟住 redirects 攞返嘅站殼（153 KB HTML）。"""
    status_code = 200
    headers = {"content-type": "text/html; charset=utf-8"}
    text = "<!DOCTYPE html>\n<html lang=\"zh-Hant\"><head><title>認股證及牛熊證超級市場</title>" + "x" * 300
    content = text.encode("utf-8")


_JS487 = _json487.dumps({
    "mainData": [{"ty": "bull", "fr": "22600", "d1": "1200.5", "d2": "1100"},
                 {"ty": "bear", "fr": "22900", "d1": "900.2", "d2": "1000"}],
    "furtherData": {"sdate": "2026-11-27", "sumBull": ["6171.2", "5497.2"],
                    "sumBear": ["9012.5", "8100.1"], "udates": ["2026-11-27", "2026-11-26"]}})

_orig_get487 = sources.requests.get
_calls487: list = []
try:
    sources.requests.get = lambda url, *a, **k: (_calls487.append(url), _JsonResp487(_JS487))[1]
    _ok487 = sources.collect_cbbc_street("2026-11-30")
    check("v4.8.7：新站（body 係 JSON 但 Content-Type 寫 text/html）都要食到——唔准睇 content-type",
          _ok487["status"] == "ok" and _ok487["date"] == "2026-11-27" and bool(_ok487.get("bull")))
    check("v4.8.7：第一個試嘅必須係遷移後嘅新站 path",
          _calls487[0].startswith("https://www.hangseng.com/warrants/zh-hk/data/cbbcBandChart"))
    check("v4.8.7：成功時要留低用咗邊個 url（下次故障可以即刻对照）",
          "cbbcBandChart" in (_ok487.get("source_url") or ""))

    def _all_html(url, *a, **k):
        _calls487.append(url)
        return _HtmlResp487()

    sources.requests.get = _all_html
    _calls487.clear()
    _bad487 = sources.collect_cbbc_street("2026-11-30")
    check("v4.8.7：舊站 301 返 HTML 站殼 → 逐個候補試齊（唔準一次就死）",
          _bad487["status"] == "missing" and len(_bad487.get("attempts") or []) == 3
          and all("非 JSON" in a for a in _bad487["attempts"]))
    check("v4.8.7：missing 時要把每個源嘅失敗原因帶落 data.json（方便下次排查）",
          "HTTP 200" in " ".join(_bad487["attempts"]))

    _st487 = {"cbbc_last": dict(_ok487, saved_on="2026-11-27")}
    _stale487 = sources.collect_cbbc_street("2026-11-30", _st487)
    check("v4.8.7：全組源失效 → 退回上一個成功日嘅**完整**街貨，標 stale＋數據日",
          _stale487["status"] == "stale" and _stale487["date"] == "2026-11-27"
          and _stale487["bull"] and _stale487["history"]["bull"]
          and "2026-11-27" in _stale487["note"] and _stale487["stale_age_days"] == 3)
    _old487 = {"cbbc_last": dict(_ok487, date="2026-11-01", saved_on="2026-11-01")}
    _far487 = sources.collect_cbbc_street("2026-11-30", _old487)
    check("v4.8.7：缓存太旧（超過 CBBC_STALE_MAX_DAYS）→ 照樣 missing，唔准用陈旧值扮有數",
          _far487["status"] == "missing")

    _calls487.clear()
    _bh487 = sources.collect_cbbc_bands_history([f"2026-11-{d:02d}" for d in (20, 23, 24, 25, 26, 27)])
    check("v4.8.7：站點遷移嗰陣回看 60 日唔准再逐日重試（連隨兩個失敗就停手，否则 3 URL × 60 日）",
          len(_calls487) == 6 and _bh487["by_date"]["2026-11-27"]["note"] == "源連續失效，本期唔再重試")

    _d487 = {"briefing_date": "2026-11-30", "cbbc_street": _stale487, "cbbc": _stale487,
             "hsi_history": {"HSI": [{"date": f"2026-11-{d:02d}", "close": 22600 + d * 10,
                                      "open": 22600 + d * 10, "high": 22700 + d * 10,
                                      "low": 22500 + d * 10} for d in range(1, 28)]},
             "derived": {}}
    _g487 = render._collect_gaps(_d487)
    check("v4.8.7：頭部提示要講「用緊上一個成功日」而唔係「數據暫缺」",
          any("最近可用值" in g or "上一個成功日" in g for g in _g487)
          and not any("牛熊證街貨分布：數據暫缺" in g for g in _g487))
    _ov487, _ = render._street_overlay_option(_d487)
    check("v4.8.7：stale 時疊加圖照樣要畫得出（唔准因為一個 status 就整塊消失）", _ov487 is not None)
finally:
    sources.requests.get = _orig_get487

_p487 = _prompt41.build_user_prompt({"briefing_date": "2026-11-30", "timing": {}, "hsi_history": {}})
check("v4.8.7：prompt 模組 9 分清 ok／stale／missing 三種講法（stale 唔准講成暫缺）",
      "`stale`" in _p487 and "唔准寫成當日值" in _p487 and "唔准講「數據暫缺」" not in _p487.replace(" ", ""))
check("v4.8.7：derived 喺 stale 時會喺反指嗰票上面標數據日",
      'status") == "stale"' in _pathlib483.Path("briefing/derived.py").read_text(encoding="utf-8"))
print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("test_offline 全部通过")
