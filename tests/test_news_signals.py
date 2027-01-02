"""新聞納入選股：記錄訊號、換股前檢查（第二次查證、日期與類型規則、沒回答≠沒事）、模擬否決不能事後諸葛。

執行：python -m tests.test_news_signals（不需網路、不呼叫真的 Claude）
"""
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("SCREENER_CACHE", tempfile.mkdtemp())
os.environ["NEWS_AI_QUOTA"] = str(Path(tempfile.mkdtemp()) / "q.json")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from screener import news_signals as N  # noqa: E402

NOW = pd.Timestamp("2027-01-03 09:00", tz="Asia/Taipei")
W = {"tw": {"2603": {"name": "長榮", "tier": "hold"}, "2330": {"name": "台積電", "tier": "watch"}}, "us": {"MU": {"name": "Micron", "tier": "watch"}}}


def test_record():
    p = Path(tempfile.mkdtemp()) / "s.jsonl"
    evs = [{"_id": "p0", "key": "k", "time": "2027-01-02 20:00", "title": "t", "source": "某報"}]
    ai = {"p0": {"short": "結論", "signals": [{"code": "2603", "event": "報價", "direction": "利多", "impact": 4, "confidence": "3"},
                                             {"code": "9999", "direction": "利多"}, {"code": "MU", "direction": "買進"}, "壞資料",
                                             {"code": "mu", "event": "報價", "direction": "利空", "impact": 9, "confidence": None}]}}
    assert N.record(p, evs, ai, W, NOW, price=lambda m, c: 100.0) == 2           # 不在清單、方向不合規定的不記
    assert N.record(p, evs, {}, W, NOW, price=lambda m, c: 1.0) == 0
    r = [json.loads(x) for x in p.read_text().splitlines()]
    assert r[0]["code"] == "2603" and r[0]["price"] == 100.0 and r[0]["confidence"] == 3 and r[0]["seen"] == "2027-01-03 09:00"
    assert r[1]["code"] == "MU" and r[1]["impact"] is None                       # 超出 1～5 的分數不採用


def test_candidates():
    c = N.candidates({"orders": [{"kind": "stock", "market": "tw", "id": "2603", "name": "長榮"}, {"kind": "core", "market": "us", "id": "VT"}]},
                     {"versions": [{"holdings": {"tw": [["2330.TW", "台積電", 0.1]], "us": [["MU", "Micron", 0.1]], "etf": [["SPY", "x", 1]]}}]}, W)
    assert set(c) == {"2603", "2330", "MU"} and c["2603"]["tags"] == ["下單清單", "持股"] and c["2330"]["tags"] == ["模擬候選"]


def _flag(i, **kw):
    return {"id": i, "status": "flag", "event": "停工或重大事故", "date": "2026-12-28", "severity": 5, "confidence": 5, "short": "廠房火災停工",
            "detail": ["d"], **kw}


def news(q, lang="zh-TW", since=None, limit=10):
    if "公司1001" in q:
        return [{"date": "2026-12-28 01:00", "title": "公司1001 廠房火災"}, {"date": "2026-12-28 01:00", "title": "公司1001 營收創高"},
                {"date": "2026-12-28 01:00", "title": "別家火災"}]
    return []


def test_leads():
    got = N.leads({"1001": {"market": "tw", "name": "公司1001-KY"}, "MU": {"market": "us", "name": "Micron Technology"}}, NOW, news)
    assert got == {"1001": ["2026-12-28 公司1001 廠房火災"], "MU": []}


def test_check_verifies_and_unknown():
    cands = {str(c): {"market": "tw", "name": f"公司{c}", "tags": ["下單清單"]} for c in range(1001, 1013)}

    def ai(prompt):
        rows = json.loads(prompt.split("股票：\n", 1)[1].split("\n\n上面是", 1)[0])
        ver = "重新獨立查證" in prompt
        out = []
        for x in rows:
            i = x["id"]
            if i == "1001" or (i == "1002" and not ver):
                out.append(_flag(i))
            elif i == "1003":
                out.append(_flag(i, date="2026-06-01"))                          # 舊聞
            elif i == "1004":
                out.append(_flag(i, event="股價大跌"))                            # 不在規定類型
            elif i != "1005":                                                    # 1005：AI 漏回
                out.append({"id": i, "status": "ok", "short": "沒有查到"})
        return json.dumps({"result": json.dumps({"items": out}, ensure_ascii=False)})
    r = N.check(cands, NOW, ai, fetch=news)
    assert [c for c in r if r[c]["status"] == "flag"] == ["1001"] and N.is_veto(r["1001"])   # 1002 第二次查證推翻
    assert r["1005"]["status"] == "unknown" and r["1003"]["status"] == r["1004"]["status"] == "ok"
    subj, text = N.alert_text("2026-12", cands, r)
    assert "1 檔先看再買" in subj and "公司1001" in text and "公司1005" in text and "下單清單沒有改" in text
    assert not N.is_veto({**_flag("x"), "verified": False}) and not N.is_veto({**_flag("x", confidence=3), "verified": True})
    r = N.check(cands, NOW, lambda p: (_ for _ in ()).throw(RuntimeError("x")), fetch=news)
    assert all(x["status"] == "unknown" for x in r.values())


def test_apply_veto_no_hindsight():
    days = pd.DatetimeIndex(["2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05"])
    dec = {pd.Timestamp("2026-11-30"): {"2603.TW": 1.0}, pd.Timestamp("2026-12-31"): {"2603.TW": 0.2, "0050.TW": 0.1, "MU": 0.3}}

    def ck(at, **kw):
        return {"2026-12": {"checked_at": at, "results": {"2603": {**_flag("2603", **kw), "verified": True}, "MU": {**_flag("MU"), "verified": True}}}}
    out, notes = N.apply_veto(dec, ck("2027-01-03T09:00:00+08:00", date="2027-01-02"), days)
    assert out[pd.Timestamp("2026-12-31")] == {"0050.TW": 0.30000000000000004, "SPY": 0.3} and len(notes) == 2
    assert out[pd.Timestamp("2026-11-30")] == {"2603.TW": 1.0}                                # 沒檢查的月份不變
    late = N.apply_veto(dec, ck("2027-01-05T09:00:00+08:00", date="2027-01-04"), days)[0]
    assert late[pd.Timestamp("2026-12-31")]["2603.TW"] == 0.2 and "MU" not in late[pd.Timestamp("2026-12-31")]   # 成交後才發生的不能否決
    assert N.apply_veto(dec, {}, days)[0] == dec


def test_due():
    T = lambda s: pd.Timestamp(s, tz="Asia/Taipei")  # noqa: E731
    assert N.check_due(T("2027-01-03 09:00"), {}, None) and not N.check_due(T("2027-01-03 09:00"), {"2026-12": {}}, None)
    assert not N.check_due(T("2027-01-03 09:00"), {}, "2027-01-03 08:30:00") and not N.check_due(T("2027-01-20 09:00"), {}, None)
    assert not N.check_due(T("2027-01-03 03:00"), {}, None)


if __name__ == "__main__":
    ok = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            ok += 1
            print("✔", name)
    print(f"全部通過：{ok} 項")
