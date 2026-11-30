# -*- coding: utf-8 -*-
"""解析函数单元测试（v2）：用固定字符串断言字段映射，防「字段错位」这类最贵的 bug 回归。

v2 新增断言：
- 新浪 gb_ 的盘后字段 f[21..24]（含 OTC ADR 无盘后 → after_hours 应为 None）
- gb_ 的 f[25] 常规盘时刻 / f[26] 前收盘 / as_of_et_date
- rt_hk 的 f[17]/f[18] 数据时点（ADR 折算基准口径的关键）
- hf_ 期货的 change/pct 自算与成交量 f[9]

运行：python tests/test_parsers.py（标准库即可）
"""
import sys
from pathlib import Path

try:  # Windows 控制台默认 GBK，✓/中文会抛 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from briefing import sources  # noqa: E402

FAILED = 0


def check(name, cond):
    global FAILED
    if cond:
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}")


# 36 字段的美股串（按 2026-10-30 实测的 AAPL 结构构造；f[21..24] 为盘后）
_raw_gb_aapl = ("蘋果,348.9100,1.48,2026-10-30 12:16:07,5.0800,348.0000,351.4300,347.3000,"
                "351.7300,242.8900,42582418,41063292,5092588572243,8.30,42.030000,"
                "0.00,0.00,0.00,0.00,14598637118,63,"
                "352.0500,0.90,3.14,Oct 29 08:01PM EDT,Oct 29 04:00PM EDT,343.8300,"
                "7926033,1,2026,14880963659.0000,352.6000,348.7100,2767340536.7209,348.9100,343.8300")

print("== parse_gb：常规盘字段 + 盘后字段 ==")
g = sources.parse_gb(_raw_gb_aapl)
check("last=现价 f[1]", g and g["last"] == 348.9100)
check("pct=涨跌幅 f[2]", g and g["pct"] == 1.48)
check("prev_close=f[26]", g and g["prev_close"] == 343.8300)
check("session_end_et=f[25]", g and g["session_end_et"] == "Oct 29 04:00PM EDT")
check("as_of_et_date 解析成 2026-10-29", g and g["as_of_et_date"] == "2026-10-29")
ah = (g or {}).get("after_hours") or {}
check("after_hours.last=f[21]", ah.get("last") == 352.0500)
check("after_hours.pct=f[22]", ah.get("pct") == 0.90)
check("after_hours.change=f[23]", ah.get("change") == 3.14)
check("after_hours.as_of_et=f[24]", ah.get("as_of_et") == "Oct 29 08:01PM EDT")
check("after_hours.as_of_et_date=2026-10-29", ah.get("as_of_et_date") == "2026-10-29")

# OTC ADR（TCEHY 实测 31 字段、f[21..24] 恒为 0/空）→ 不应生成 after_hours
_raw_gb_tcehy = ("騰訊,48.6000,0.00,2026-10-30 12:16:07,0.0000,48.1400,48.8700,48.1300,"
                 "85.3930,48.8000,1261381,5487556,437508206296.2,3.65,13.32,"
                 "0.00,0.00,0.00,0.00,9002226467,0,"
                 "0.0000,0.00,0.0000,,Oct 29 04:00PM EDT,49.2400,0,1,2026,383382000")
t = sources.parse_gb(_raw_gb_tcehy)
check("OTC ADR 不生成 after_hours（盘后字段全 0/空）", t and t.get("after_hours") is None)
check("OTC ADR 仍有 prev_close", t and t["prev_close"] == 49.2400)
check("空串返回 None", sources.parse_gb("") is None)

print("== parse_rt_hk：数据时点 f[17]/f[18] ==")
_raw_hk = ("TENCENT,騰訊控股,386.000,387.600,386.400,376.800,377.600,-10.000,-2.580,"
           "377.400,377.600,7981520476.636,20983265,13.723,0.000,656.353,376.800,"
           "2026-10-29,16:08:28,100|0,N|Y|Y,377.400|358.600|396.200,0|||0.000|0.000|0.000, |0,Y")
hk = sources.parse_rt_hk(_raw_hk)
check("rt_hk last=现价 f[6]", hk and hk["last"] == 377.600)
check("rt_hk prev_close=昨收 f[3]", hk and hk["prev_close"] == 387.600)
check("rt_hk as_of_date=f[17]", hk and hk["as_of_date"] == "2026-10-29")
check("rt_hk as_of_time=f[18]", hk and hk["as_of_time"] == "16:08:28")

print("== parse_hf：期货 change/pct/volume ==")
_raw_hf = ("23340.600,,23336.000,23339.000,23377.000,22952.000,11:49:36,23029.000,23005.000,"
           "16814,6,10,2026-10-30,恒生指數期貨,590")
hf = sources.parse_hf(_raw_hf)
check("hf last=f[0]", hf and hf["last"] == 23340.600)
check("hf prev=f[7] open=f[8]", hf and hf["prev"] == 23029.000 and hf["open"] == 23005.000)
check("hf high/low=f[4]/f[5]", hf and hf["high"] == 23377.000 and hf["low"] == 22952.000)
check("hf 持倉量=open_interest=f[9]（v4.8.3 更正：f[9] 唔係成交量）",
      hf and hf["open_interest"] == 16814 and "volume" not in hf)
check("hf change 自算 = 311.6", hf and abs(hf["change"] - 311.6) < 0.01)
check("hf pct 自算 = 1.35%", hf and abs(hf["pct"] - 1.35) < 0.02)
check("hf date=f[12]", hf and hf["date"] == "2026-10-30")

print("== parse_a_share（新浪 A 股：名称,今开,昨收,现价,最高,最低,...）==")
raw_a = ("上证指数,3714.4760,3713.0277,3661.6902,3714.4760,3656.4354,"
         "0,0,289287385,463515481925,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,"
         "2026-10-22,13:24:50,00,")
p = sources.parse_a_share(raw_a)
check("last=现价 f[3]", p and p["last"] == 3661.6902)
check("prev_close=昨收 f[2]", p and p["prev_close"] == 3713.0277)
check("pct 计算正确", p and abs(p["pct"] - ((3661.6902 / 3713.0277 - 1) * 100)) < 0.01)
check("空串返回 None", sources.parse_a_share("") is None)

print("== parse_fx（新浪外汇：时间,买价,卖价,昨收,...,中间价,名称,...）==")
raw_fx = ("13:24:44,7.845800,7.845900,7.846900,28,7.846600,7.847500,7.844700,7.845800,"
          "美元兑港元即期汇率,-0.010000,-0.001100,0.0003568,,7.849100,7.781500,,2026-10-22")
fx = sources.parse_fx(raw_fx)
check("fx last=中间价 f[8]（非买价 f[1]）", fx and fx["last"] == 7.845800)
check("fx name=f[9]（非 f[-1] 日期）", fx and fx["name"] == "美元兑港元即期汇率")

print("== v3.2：rt_hk 成交额/成交量（个股 f[11]=港元、f[12]=股）==")
_raw0700 = ("TENCENT,腾讯控股,376.400,377.600,387.600,375.200,383.600,6.000,1.589,383.600,"
            "383.800,8540915574.008,22269954,13.940,0.000,654.376,375.200,2026/10/30,16:08:14,"
            "100|0,N|Y,Y,383.800|364.800|402.800,0|||0.000|0.000|0.000, |0,Y")
_hk = sources.parse_rt_hk(_raw0700)
check("turnover=85.4 亿港元量级", _hk and round((_hk.get("turnover") or 0) / 1e8, 1) == 85.4)
check("volume=22,269,954 股", _hk and _hk.get("volume") == 22269954.0)
check("as_of_date=2026-10-30", _hk and _hk.get("as_of_date") == "2026-10-30")
_raw_hsi = ("HSI,恒生指数,23011.290,22958.650,23400.020,22947.960,23294.420,335.770,1.460,"
            "0.000,0.000,214317819.786,15489586636,0.000,0.000,0.000,0.000,2026/10/30,16:08:14,"
            "0|0,N|N|N,0|0|0,0|||0.000|0.000|0.000, |0,N")
_idx = sources.parse_rt_hk(_raw_hsi)
check("指数 turnover 为千元口径（不当亿港元用）", _idx and abs(_idx["turnover"] - 214317819.786) < 1e-6)
check("指数 last/pct 正常", _idx and _idx["last"] == 23294.42 and _idx["pct"] == 1.46)

print("== v3.2.2：_gb_session_window 支持 ISO 24 小时时间戳（stockanalysis 兜底源）==")
check("ISO 19:55 → after_hours", sources._gb_session_window("2026-10-29 19:55:00-04:00") == "after_hours")
check("ISO 07:36 → pre_market", sources._gb_session_window("2026-10-30T07:36:00-04:00") == "pre_market")
check("ISO 10:42 → regular", sources._gb_session_window("2026-10-30 10:42:00-04:00") == "regular")
check("AM/PM 仍生效 08:01PM → after_hours", sources._gb_session_window("Oct 29 08:01PM EDT") == "after_hours")
check("AM/PM 07:36AM → pre_market", sources._gb_session_window("Oct 30 07:36AM EDT") == "pre_market")
check("空串 → None", sources._gb_session_window("") is None)

print("== v3.6：杠反 ETF 方向识别 + 份额/净值解析（实测 07552/07500/07200）==")
check("XI2 = 每日(-2x) → short", sources._li_side("ＸＩ二南方恒科 \")XI2CSOPHSTECH") == "short")
check("FI2 = 每日反向(-2x) → short", sources._li_side("ＦＩ二南方恒指 \")FI2 CSOP HSI") == "short")
check("FL2 = 每日(+2x) → long", sources._li_side("ＦＬ二南方恒指 \")FL2 CSOP HSI") == "long")
check("普通 ETF 不误判", sources._li_side("南方港韩科技 \")SOUTHERN PORT KOREA TECH") == "unknown")
# 实测腾讯尾段（07552）：GP-FUND ... 814600000.00~814600000.00 ... 2.509 ... 68.32~HKD
_raw = ("v_hk07552=\"100~南方2倍做空恒科~07552~2.518~2.544~2.574~263899800.0~0~0~2.518~0~0~0~0~0~0~0~0~0"
        "~2.518~0~0~0~0~0~0~0~0~0~263899800.0~2026/10/30 16:08:15~-0.026~-1.02~2.598~2.456~2.518~263899800.0"
        "~662165693.000~0~0.00~~0~0~5.58~20.5116~20.5116~XI2CSOPHSTECH~0.00~2.598~1.206~1.10~14.19~0~0~0~0~0"
        "~0.00~0.00~32.40~100~74.14~5.53~GP-FUND~~~14.56~24.41~64.15~814600000.00~814600000.00~0.00~0.000"
        "~2.509~68.32~HKD~1\"")
import re as _re
mm = _re.match(r'v_hk(\d+)="(.*)"', _raw)
f = mm.group(2).split("~")
gp = next((i for i, v in enumerate(f) if str(v).startswith("GP-")), None)
seg = f[gp:]
nums = [(sources._to_float(v) or 0.0) for v in seg]
price = sources._to_float(f[3])
big = [v for v in nums if v > 1e7]
cand = [v for v in nums if 0 < v < 1e6 and abs(v / price - 1) < 0.6]
nav = min(cand, key=lambda v: abs(v / price - 1)) if cand else None
check("份额=814,600,000", bool(big) and max(big) == 814600000.0)
check("净值取到 2.509（不是 50/68.32 这类面值）", nav == 2.509)
check("溢价率合理", nav and abs((price / nav - 1) * 100) < 5.0)

print("== _parse_et_stamp（美东时间戳 → 日期）==")
check("'Oct 29 04:00PM EDT' → 2026-10-29",
      sources._parse_et_stamp("Oct 29 04:00PM EDT") is not None
      and sources._parse_et_stamp("Oct 29 04:00PM EDT").isoformat().startswith("2026-10-29"))
check("'Oct 29, 2026, 7:59 PM EDT' → 2026-10-29",
      str(sources._parse_et_stamp("Oct 29, 2026, 7:59 PM EDT")) == "2026-10-29")
check("空/None → None", sources._parse_et_stamp("") is None and sources._parse_et_stamp(None) is None)

print("== v3：_gb_session_window（gb_ 的 f[21..24] 到底是盘后还是盘前）==")
check("08:01PM EDT → after_hours", sources._gb_session_window("Oct 29 08:01PM EDT") == "after_hours")
check("04:32PM EDT → after_hours", sources._gb_session_window("Oct 29 04:32PM EDT") == "after_hours")
check("08:33AM EDT → pre_market", sources._gb_session_window("Oct 30 08:33AM EDT") == "pre_market")
check("11:00AM EDT → regular", sources._gb_session_window("Oct 30 11:00AM EDT") == "regular")
check("02:00AM EDT → other", sources._gb_session_window("Oct 30 02:00AM EDT") == "other")
check("空串 → None", sources._gb_session_window("") is None)
_parts = (["騰訊", "210.09", "-0.80", "06:33", "-1.72", "211.00", "213.00", "209.00",
           "0", "0", "12345"] + [""] * 10
          + ["210.09", "-1.67", "-3.57", "Oct 30 08:33AM EDT", "Oct 29 04:00PM EDT", "213.66"])
_pg = sources.parse_gb(",".join(_parts))
check("parse_gb 带出 window=pre_market",
      (_pg.get("after_hours") or {}).get("window") == "pre_market")
_parts2 = list(_parts)
_parts2[24] = "Oct 29 07:59PM EDT"
_pg2 = sources.parse_gb(",".join(_parts2))
check("parse_gb 带出 window=after_hours",
      (_pg2.get("after_hours") or {}).get("window") == "after_hours")

print("== volume 单位标注（防模型把 4258 万股写成 4.2 万亿）==")
check("gb volume_unit=股", g and g.get("volume_unit") == "股" and g["volume"] == 42582418)

print("== _pct_sanity（单日幅度合理性校验：VIX>12%、DXY>3% 标 suspect）==")
suspect, note = sources._pct_sanity(14.09, 12.0)
check("VIX +14.09% 超 12% → suspect", suspect and "異常" in (note or ""))
suspect2, note2 = sources._pct_sanity(-6.3, 12.0)
check("VIX -6.3% 在阈值内 → 正常", not suspect2 and note2 is None)
suspect3, _ = sources._pct_sanity(0.07, 3.0)
check("DXY +0.07% 在阈值内 → 正常", not suspect3)

print("== v3.8.1：利率默认走 yfinance（FRED 停用）+ 财政部 CSV 解析（可选 2Y 源）==")
check("默认配置不再调用 FRED", sources.config.RATES_USE_FRED is False and sources.config.RATES_PRIMARY == "yfinance")
check("财政部 CSV 默认关闭（要 2Y 时手动开）", sources.config.RATES_USE_TREASURY is False)
_ust_csv = ('Date,"1 Mo","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr","7 Yr","10 Yr","20 Yr","30 Yr"\n'
            '11/03/2026,3.95,3.90,3.85,3.80,3.75,3.70,3.65,3.70,3.80,4.00,4.20,4.45,4.60\n'
            '11/04/2026,3.92,3.88,3.83,3.79,3.74,3.69,3.62,3.68,3.78,3.98,4.18,4.43,4.58\n')
_ust = sources.parse_treasury_csv(_ust_csv)
check("取到最近一行", _ust.get("date") == "11/04/2026")
check("2Y/10Y/5Y/3M 都解析出来（百分点口径与 yfinance 一致）",
      _ust.get("y2") == 3.62 and _ust.get("y10") == 4.18 and _ust.get("y5") == 3.78 and _ust.get("y3m") == 3.83)
check("乱码/HTML 变体不会崩", sources.parse_treasury_csv("<html>nope</html>") == {}
      and sources.parse_treasury_csv("") == {})

print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("test_parsers 全部通过")
