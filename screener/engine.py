"""單一時點的完整篩選（回測與每日更新共用）。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .events import event_status
from .industries import NOT_BUYABLE, assign as assign_industry
from .metrics import add_valuation, asof_fundamentals, history_metrics
from .screen import apply_hard_filters, assign_groups, flatten_weights, rank_stocks, sector_scores


def screen_market(panel: pd.DataFrame, info: pd.DataFrame, px: pd.DataFrame,
                  ret6: pd.Series, date: pd.Timestamp, cfg: dict, market: str,
                  ret12: pd.Series | None = None, events: pd.DataFrame | None = None,
                  pledge: pd.Series | None = None, month_rev: pd.DataFrame | None = None,
                  ctx: dict | None = None) -> dict:
    """
    panel：該市場的 fundamental_panel
    info：index=id，欄位 name, industry, is_financial, yahoo（美股另有 sic）
    px：index=id，欄位 close, avg_traded_value
    ret6 / ret12：index=id 的 6 個月報酬、12 個月（扣最近 1 個月）報酬
    ctx：估值需要的資料 {"adj": 月含息還原價寬表, "close": 月收盤價寬表, "ymap": id→代號, "index": 大盤代號,
         "rf": 無風險利率（None 用設定檔）, "implied": 是否算市場隱含成長率, "valuation": 舊規則也要估值（網站顯示用）}
    回傳 {"all": 全部股票指標＋過濾結果, "ranked": 候選排名（含放寬後仍通過者）, "sectors": 產業分數}
    """
    ctx = ctx or {}
    # 景氣階段：依階段決定用哪一套規則、金融股可否買（cycle.enabled 且有階段時）
    phase = ctx.get("phase")
    if phase and (cfg.get("cycle") or {}).get("enabled"):
        from .cycle import apply_phase
        cfg = apply_phase(cfg, phase)
    ir = cfg.get("industry_rules") or {}
    use_ir = bool(ir.get("enabled"))
    pm = panel[panel["market"] == market]
    f = asof_fundamentals(pm, date)
    empty = {"all": pd.DataFrame(), "ranked": pd.DataFrame(), "sectors": pd.DataFrame()}
    if f.empty:
        return empty
    icols = [c_ for c_ in ("name", "industry", "is_financial", "sic") if c_ in info]
    f = f.join(info[icols], on="id", how="inner")
    df = add_valuation(f, px)
    df = df[df["close"].notna() & df["market_cap"].notna()].copy()
    if df.empty:
        return empty
    # 防價值陷阱：12 個月動能在市場中的百分位
    if ret12 is not None and len(ret12):
        r = df["id"].map(ret12)
        df["ret_12m"] = r
        df["mom_12m_pct"] = r.rank(pct=True)
    else:
        df["mom_12m_pct"] = np.nan
    # 重大事件
    st = event_status(events, date, cfg.get("events", {})) if events is not None else pd.DataFrame()
    if len(st):
        df["event_veto"] = df["id"].map(st["event_veto"]).map(lambda x: bool(x) if pd.notna(x) else False)
        df["event_flags"] = df["id"].map(st["event_flags"])
    else:
        df["event_veto"] = False
        df["event_flags"] = None
    df["pledge_ratio"] = df["id"].map(pledge) if pledge is not None else np.nan
    # 台股月營收動能（到上個月為止已公布的資料）
    if market == "tw" and month_rev is not None and len(month_rev):
        from .month_rev import metrics_asof
        rm = metrics_asof(month_rev, date)
        for c_ in ("rev_yoy_3m", "rev_yoy_12m", "rev_accel"):
            df[c_] = df["id"].map(rm[c_]) if c_ in rm else np.nan
    else:
        df["rev_yoy_3m"] = df["rev_yoy_12m"] = df["rev_accel"] = np.nan
    # 產業模板與同業比較群組（新舊規則都標示，網站顯示用）
    df = assign_industry(df, market, int(ir.get("min_peers", 15)))
    df["phase"] = phase
    df["buyable"] = ~df["template"].isin(NOT_BUYABLE)
    df["fin_allowed"] = (df["template"] != "financial") | bool(ir.get("financials", False))
    # 長期指標（正常化 ROE、毛利高峰、歷史股價淨值比）與估值（新規則用安全邊際篩選）
    if use_ir or ctx.get("valuation"):
        hist = history_metrics(pm, date, ctx.get("close"), ctx.get("ymap"),
                               df.set_index("id")["pb"].replace([np.inf, -np.inf], np.nan))
        df = df.join(hist, on="id")
        # 長期高 ROE＋高毛利＋高營益率 → 高品質成長模板（估值加預估本益比；不再當循環股）
        from .industries import reclassify_quality
        df = reclassify_quality(df, (cfg.get("valuation", {}) or {}).get("quality"))
        # 分析師預估（只有美股、只有每日更新有；回測沒有歷史預估 → 這兩個欄位是空的，對應模型自動略過）
        est = ctx.get("estimates")
        if est is not None and len(est):
            for c_ in ("eps_fwd", "eps_fwd_growth", "target_mean"):
                df[c_] = df["id"].map(est[c_]) if c_ in est else np.nan
        # 正常化 ROE：循環股用 10 年平均、其他用 5 年平均；年數不足時退回較短的平均或近四季
        r5 = df["roe_avg5y"].fillna(df["roe"])
        df["roe_norm"] = np.where(df["template"] == "cyclical", df["roe_avg10y"].fillna(r5), r5)
        from .valuation import betas, value_frame
        vcfg = cfg.get("valuation", {}) or {}
        bt = betas(ctx["adj"], ctx.get("ymap") or {}, ctx.get("index"), date, int(vcfg.get("beta_months", 60))) \
            if ctx.get("adj") is not None else pd.Series(dtype=float)
        vf = value_frame(df, bt, market, vcfg, rf=ctx.get("rf"), implied=bool(ctx.get("implied", False)))
        if len(vf):
            df = df.join(vf, on="id")
    df["groups_legacy"] = assign_groups(df, cfg.get("groups", {}), market)   # 舊規則的但書群組（網站比較用）
    if use_ir:
        # 新規則：依產業模板＋產業別覆寫門檻；估值與獲利條件用同業百分位
        ov = dict(ir.get("template_overrides") or {})
        for ind, o in ((ir.get("industry_overrides") or {}).get(market) or {}).items():
            ov[f"ind:{ind}"] = o
        df["groups"] = [[t_, f"ind:{i_}"] for t_, i_ in zip(df["template"], df["industry_norm"])]
        filters, icol = ir["filters"], "peer_group"
    else:
        # 舊規則：景氣循環但書群組
        df["groups"] = df["groups_legacy"]
        ov, filters, icol = cfg.get("overrides", {}), cfg["hard_filters"], "industry"
    df = apply_hard_filters(df, filters, market, industry_col=icol, overrides=ov)
    tol = cfg.get("buffer", {}).get("tolerance", 0.0)
    df = apply_hard_filters(df, filters, market, industry_col=icol, overrides=ov, tol=tol, prefix="r_")
    sectors = sector_scores(df[~df["is_financial"].astype(bool)], ret6, cfg["top_down"])
    cand = df[df["r_pass"]]
    excl = cfg["top_down"].get("exclude_bottom_sectors_pct", 0) or 0
    if excl > 0 and len(sectors):
        cutoff = sectors["score"].quantile(excl)
        bad = set(sectors.index[sectors["score"] < cutoff])
        cand = cand[~cand["industry"].isin(bad)]
    # 綜合分數：每個排名指標用「在全市場（新規則：同業群組）排第幾」的百分位加權
    # → 分數代表贏過全市場百分之幾，不會因為通過的股票少就被壓低
    if len(cand):
        cand = cand.copy()
        grp = df["peer_group"] if use_ir else pd.Series("all", index=df.index)
        fin = (cand["template"] == "financial") if use_ir else cand["is_financial"].astype(bool)
        for m_ in flatten_weights(cfg["ranking"]):
            if m_ not in df:
                continue
            pr = pd.to_numeric(df[m_], errors="coerce").replace([np.inf, -np.inf], np.nan).groupby(grp).rank(pct=True)
            cand[m_] = pr.reindex(cand.index)
            if fin.any():
                # 金融股：價值改用 E/P；現金流、毛利、流動性類指標不適用 → 中性
                if m_ == "earnings_yield" and "ep" in df:
                    prf = pd.to_numeric(df["ep"], errors="coerce").replace([np.inf, -np.inf], np.nan).groupby(grp).rank(pct=True)
                    cand.loc[fin, m_] = prf.reindex(cand.index)[fin]
                elif m_ not in ("roe", "roe_5y", "book_to_price"):
                    cand.loc[fin, m_] = np.nan
        if fin.any():
            cand.loc[fin, "cf_type"] = None
    ranked = rank_stocks(cand, cfg["ranking"], cfg["top_down"], sectors, pre_pct=True)
    if len(ranked):
        ranked["rank"] = np.arange(1, len(ranked) + 1)
    return {"all": df, "ranked": ranked, "sectors": sectors}


GROWTH_EXCLUDE = {"exclude", "biotech_research", "financial"}


def screen_growth(panel: pd.DataFrame, info: pd.DataFrame, px: pd.DataFrame,
                  ret6: pd.Series, date: pd.Timestamp, cfg: dict, market: str,
                  ret12: pd.Series | None = None, events: pd.DataFrame | None = None,
                  pledge: pd.Series | None = None, month_rev: pd.DataFrame | None = None,
                  ctx: dict | None = None) -> dict:
    """成長／動能選股（設定在 cfg["growth"]）：
    條件：本業有獲利、營收在成長、近 3 年營業現金流合計為正、借款不過高；估值只排除同業最貴的一段。
    排名：成長（營收、每股盈餘、台股月營收）、股價動能（12 個月扣最近 1 個月、6 個月）、品質、估值、
          產業內規模（龍頭），再加產業動能（由上而下）。百分位都是跟全市場比。
    回傳格式同 screen_market。"""
    g = cfg["growth"]
    pm = panel[panel["market"] == market]
    f = asof_fundamentals(pm, date)
    empty = {"all": pd.DataFrame(), "ranked": pd.DataFrame(), "sectors": pd.DataFrame()}
    if f.empty:
        return empty
    icols = [c_ for c_ in ("name", "industry", "is_financial", "sic") if c_ in info]
    f = f.join(info[icols], on="id", how="inner")
    df = add_valuation(f, px)
    df = df[df["close"].notna() & df["market_cap"].notna()].copy()
    if df.empty:
        return empty
    df["ret_12m"] = df["id"].map(ret12) if ret12 is not None and len(ret12) else np.nan
    df["mom_12m_pct"] = pd.to_numeric(df["ret_12m"], errors="coerce").rank(pct=True)
    df["ret_6m"] = df["id"].map(ret6) if ret6 is not None and len(ret6) else np.nan
    st = event_status(events, date, cfg.get("events", {})) if events is not None else pd.DataFrame()
    if len(st):
        df["event_veto"] = df["id"].map(st["event_veto"]).map(lambda x: bool(x) if pd.notna(x) else False)
        df["event_flags"] = df["id"].map(st["event_flags"])
    else:
        df["event_veto"], df["event_flags"] = False, None
    df["pledge_ratio"] = df["id"].map(pledge) if pledge is not None else np.nan
    if market == "tw" and month_rev is not None and len(month_rev):
        from .month_rev import metrics_asof
        rm = metrics_asof(month_rev, date)
        for c_ in ("rev_yoy_3m", "rev_yoy_12m", "rev_accel"):
            df[c_] = df["id"].map(rm[c_]) if c_ in rm else np.nan
    else:
        df["rev_yoy_3m"] = df["rev_yoy_12m"] = df["rev_accel"] = np.nan
    df = assign_industry(df, market, int((cfg.get("industry_rules") or {}).get("min_peers", 15)))
    df["growth_ok_template"] = ~df["template"].isin(GROWTH_EXCLUDE)
    df["size_in_industry"] = df.groupby("industry_norm")["market_cap"].rank(pct=True)
    df["groups"] = [[] for _ in range(len(df))]
    df = apply_hard_filters(df, g["filters"], market, industry_col="peer_group")
    tol = cfg.get("buffer", {}).get("tolerance", 0.0)
    df = apply_hard_filters(df, g["filters"], market, industry_col="peer_group", tol=tol, prefix="r_")
    sectors = sector_scores(df[df["template"] != "financial"], ret6,
                            {"sector_weights": g.get("sector_weights", {"momentum": 1.0, "valuation": 0.0})})
    cand = df[df["r_pass"]].copy()
    rank_cfg = g["ranking"]
    for m_ in flatten_weights(rank_cfg):
        if m_ in df:
            pr = pd.to_numeric(df[m_], errors="coerce").replace([np.inf, -np.inf], np.nan).rank(pct=True)
            cand[m_] = pr.reindex(cand.index)
    ranked = rank_stocks(cand, rank_cfg, cfg["top_down"], sectors, pre_pct=True)
    if len(ranked):
        ranked["rank"] = np.arange(1, len(ranked) + 1)
    return {"all": df, "ranked": ranked, "sectors": sectors}


def screen_momsue(panel: pd.DataFrame, info: pd.DataFrame, px: pd.DataFrame,
                  ret6: pd.Series, date: pd.Timestamp, cfg: dict, market: str,
                  ret12: pd.Series | None = None, **_ignored) -> dict:
    """動能＋財報驚喜（設定在 cfg["momsue"]；2026/11/06 依因子掃描事先定好參數，之後不依結果調整）：
    可選股：市值、流動性達門檻、排除金融股、兩個指標都有值。
    分數：12 個月股價動能（扣最近 1 個月）的百分位 ＋ 財報驚喜（SUE：最新一季淨利比去年同季多出幾個標準差）的百分位，
          百分位只跟「可選股」比。回傳格式同 screen_market。"""
    m = cfg.get("momsue") or {}
    empty = {"all": pd.DataFrame(), "ranked": pd.DataFrame(), "sectors": pd.DataFrame()}
    pm = panel[panel["market"] == market]
    f = asof_fundamentals(pm, date)
    if f.empty:
        return empty
    icols = [c_ for c_ in ("name", "industry", "is_financial", "sic") if c_ in info]
    f = f.join(info[icols], on="id", how="inner")
    df = add_valuation(f, px)
    df = df[df["close"].notna() & df["market_cap"].notna()].copy()
    if df.empty:
        return empty
    df["ret_12m"] = pd.to_numeric(df["id"].map(ret12), errors="coerce") if ret12 is not None and len(ret12) else np.nan
    cap = float((m.get("min_market_cap") or {}).get(market, 0) or 0)
    liq = float((m.get("min_traded_value") or {}).get(market, 0) or 0)
    ok = (df["market_cap"] >= cap) & (pd.to_numeric(df.get("avg_traded_value"), errors="coerce") >= liq)
    if m.get("exclude_financials", True) and "is_financial" in df:
        ok &= ~df["is_financial"].fillna(False).astype(bool)
    ok &= df["ret_12m"].notna() & pd.to_numeric(df["sue"], errors="coerce").notna()
    df["pass_all"] = ok
    cand = df[ok].copy()
    if cand.empty:
        return {"all": df, "ranked": pd.DataFrame(), "sectors": pd.DataFrame()}
    cand["score"] = cand["ret_12m"].rank(pct=True) + pd.to_numeric(cand["sue"], errors="coerce").rank(pct=True)
    ranked = cand.sort_values(["score", "market_cap"], ascending=False).reset_index(drop=True)
    ranked["rank"] = np.arange(1, len(ranked) + 1)
    return {"all": df, "ranked": ranked, "sectors": pd.DataFrame()}


def select_with_buffer(ranked: pd.DataFrame, held: list[str], n: int, mult: float = 2.0) -> list[str]:
    """換股緩衝區：已持有者放寬門檻後仍通過、且排名 ≤ n×mult 就續抱；其餘名額由完全通過者依排名補滿。"""
    if ranked is None or ranked.empty:
        return []
    keep = [i for i in ranked[ranked["rank"] <= n * mult]["id"] if i in set(held)][:n]
    pick = list(keep)
    for i in ranked[ranked["pass_all"]]["id"]:
        if len(pick) >= n:
            break
        if i not in pick:
            pick.append(i)
    return pick


def px_frame_monthly(close: pd.DataFrame, vol: pd.DataFrame, date: pd.Timestamp,
                     id_to_yahoo: dict) -> pd.DataFrame:
    """由月資料寬表取得某月的收盤價與近 3 月日均成交值。"""
    if date not in close.index:
        return pd.DataFrame(columns=["close", "avg_traded_value"])
    loc = close.index.get_loc(date)
    c = close.iloc[loc]
    tv = (vol.iloc[max(0, loc - 2):loc + 1] * close.iloc[max(0, loc - 2):loc + 1] / 21).mean()
    ids = pd.Series(id_to_yahoo)
    out = pd.DataFrame({"close": ids.map(c), "avg_traded_value": ids.map(tv)})
    out.index.name = "id"
    return out


def ret_n_months(adj: pd.DataFrame, date: pd.Timestamp, n: int, id_to_yahoo: dict,
                 skip: int = 0) -> pd.Series:
    if date not in adj.index:
        return pd.Series(dtype=float)
    loc = adj.index.get_loc(date) - skip
    if loc < n:
        return pd.Series(dtype=float)
    r = adj.iloc[loc] / adj.iloc[loc - n] - 1
    return pd.Series(id_to_yahoo).map(r)
