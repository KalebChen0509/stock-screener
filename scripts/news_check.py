"""換股前新聞檢查（只在 Mac 上跑）：新的月決策出來後，查候選股與持股近 45 天的嚴重利空，寄一封提醒。不改下單清單、不下單。

由 scripts/mac_events.py 在月初自動叫起來（獨立執行，約幾分鐘，不擋盤中提醒）；也可以手動：
    .venv/bin/python scripts/news_check.py          # 這個月還沒檢查過才跑
    .venv/bin/python scripts/news_check.py --dry    # 只印出來：不寄信、不存檔
結果：~/.stock-screener/news_checks.json（模擬帳本的「系統線＋新聞否決」會讀）
"""
import argparse
import fcntl
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pandas as pd  # noqa: E402
import requests  # noqa: E402

from screener import news_brief, news_signals as NS, stock_news  # noqa: E402

HOME = Path.home() / ".stock-screener"
CHECKS = HOME / "news_checks.json"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args(argv)
    import mac_events
    HOME.mkdir(parents=True, exist_ok=True)
    lock = open(HOME / "news_check.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    now = pd.Timestamp.now(tz="Asia/Taipei")
    dm = (now.tz_localize(None).to_period("M") - 1).strftime("%Y-%m")
    checks = NS.load_checks(CHECKS)
    if dm in checks and not a.dry:
        return 0
    orders, paper = (requests.get(f"{mac_events.PAGES}/data/{f}.json", timeout=60).json() for f in ("orders", "paper"))
    ready = orders.get("month") == now.strftime("%Y-%m") and any(v.get("decision_month") == dm for v in paper.get("versions") or [])
    if not ready:
        print(f"{now:%m-%d %H:%M} 換股前檢查：{dm} 的月決策還沒產生，晚點再試", flush=True)
        return 0
    cands = NS.candidates(orders, paper, stock_news.build_watchlist(mac_events.PAGES, mac_events.REPO))
    res = NS.check(cands, now)
    unk = sum(r["status"] == "unknown" for r in res.values())
    if unk > len(cands) * 0.3:                              # 一大半沒查到＝AI 出問題，不能當成「沒有利空」
        print(f"{now:%m-%d %H:%M} 換股前檢查沒完成：{unk}/{len(cands)} 檔沒有結果（{news_brief.ai_problem() or '原因不明'}），晚點再試", flush=True)
        return 1
    subj, text = NS.alert_text(dm, cands, res)
    done = pd.Timestamp.now(tz="Asia/Taipei")
    print(f"{done:%m-%d %H:%M} 換股前檢查 {dm}：{len(cands)} 檔、警報 {sum(r['status'] == 'flag' for r in res.values())}、"
          f"模擬否決 {sum(NS.is_veto(r) for r in res.values())}、查不到 {unk}、花 {(done - now).seconds} 秒", flush=True)
    if a.dry:
        print(subj + "\n" + text)
        return 0
    checks[dm] = {"checked_at": done.isoformat(), "results": res}
    tmp = CHECKS.with_suffix(".tmp")
    tmp.write_text(json.dumps(checks, ensure_ascii=False, indent=1))
    tmp.replace(CHECKS)
    mac_events.load_secrets()
    from screener.notify import notify
    print("換股前檢查寄出：", notify(subj, text, scope="events", line_text=f"{subj}\n{text}"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
