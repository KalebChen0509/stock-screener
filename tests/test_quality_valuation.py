"""高品質成長模板與預估本益比估值（2026-11-28）。python -m tests.test_quality_valuation"""
import numpy as np
import pandas as pd

from screener.industries import reclassify_quality
from screener.valuation import value_frame


def _df():
    # NVDA 風格（數字取自 2026-11-26 網站資料）＋ 6 家普通半導體同業（有分析師預估）
    rows = [dict(id="NVDA", template="cyclical", close=149.3, adj_shares=24.1e9, equity=9.5014 * 24.1e9,
                 net_income=192.879e9, roe=1.17, roe_avg5y=0.85, roe_avg10y=0.624, gross_margin_avg3y=0.72,
                 op_margin_avg3y=0.60, profitable_3y=True, revenue_cagr_3y=1.10, fcf_3y_avg=90e9,
                 fcf_3y_avg_adj=85e9, op_income=200e9, revenue=303e9, cash_total=60e9, debt=10e9,
                 equity_lag4=7.5 * 24.1e9, equity_ratio=0.7, pb_hist_median=21.6, peer_group="semis",
                 eps_fwd=11.0, eps_fwd_growth=0.35, target_mean=229.0)]
    for i in range(6):
        rows.append(dict(id=f"P{i}", template="cyclical", close=50.0, adj_shares=1e9, equity=20e9, net_income=2.5e9,
                         roe=0.12, roe_avg5y=0.12, roe_avg10y=0.11, gross_margin_avg3y=0.35, op_margin_avg3y=0.12,
                         profitable_3y=True, revenue_cagr_3y=0.05, fcf_3y_avg=2e9, op_income=3e9, revenue=20e9,
                         cash_total=3e9, debt=2e9, equity_lag4=19e9, equity_ratio=0.6, pb_hist_median=2.5,
                         peer_group="semis", eps_fwd=2.8 + 0.1 * i, eps_fwd_growth=0.10, target_mean=55.0))
    d = pd.DataFrame(rows)
    mcap = d["close"] * d["adj_shares"]
    d["pe"], d["pb"] = mcap / d["net_income"], mcap / d["equity"]
    d["ev"] = mcap - d["cash_total"] + d["debt"]
    return d


def test_reclassify():
    d = reclassify_quality(_df())
    assert d.loc[d.id == "NVDA", "template"].item() == "quality"
    assert (d.loc[d.id != "NVDA", "template"] == "cyclical").all()
    assert d.loc[d.id == "NVDA", "template_orig"].item() == "cyclical"


def test_models():
    d = reclassify_quality(_df())
    beta = pd.Series({"NVDA": 1.8})
    v = value_frame(d, beta, "us", rf=0.049, implied=False).loc["NVDA"]
    assert np.isfinite(v["val_fpe"]) and np.isfinite(v["val_fpef"]) and np.isfinite(v["val_dcf"])
    assert v["val_target"] == 229.0
    assert "同業預估本益比" in v["val_models"] and "合理本益比" in v["val_models"]
    assert "歷史P/B" not in v["val_models"]
    # 目標價不進中位數
    vals = [v[k] for k in ("val_rim", "val_dcf", "val_rel", "val_fpe", "val_fpef") if np.isfinite(v[k])]
    assert abs(v["fair_base"] - np.median(vals)) < 1e-6
    assert v["fair_base"] > 60, v["fair_base"]          # 舊算法只有 24
    # 同業（循環股）不受影響：沒有預估本益比模型
    p = value_frame(d, beta, "us", rf=0.049, implied=False).loc["P0"]
    assert not np.isfinite(p["val_fpe"]) and not np.isfinite(p["val_fpef"])
    print({k: round(float(v[k]), 1) for k in ("val_rim", "val_dcf", "val_rel", "val_fpe", "val_fpef", "fair_base",
                                               "fair_pe", "peer_fpe", "val_target")})


def test_no_estimates():
    # 回測或台股：沒有分析師預估 → 預估本益比模型略過，合理本益比改用近四季 EPS
    d = reclassify_quality(_df().drop(columns=["eps_fwd", "eps_fwd_growth", "target_mean"]))
    v = value_frame(d, pd.Series({"NVDA": 1.8}), "us", rf=0.049, implied=False).loc["NVDA"]
    assert not np.isfinite(v["val_fpe"]) and np.isfinite(v["val_fpef"]) and not np.isfinite(v["val_target"])


if __name__ == "__main__":
    test_reclassify(); test_models(); test_no_estimates()
    print("ok")
