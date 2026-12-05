"""
scanner/sector_returns.py
-------------------------
Sector leaderboard for the home page: top-N Industry Groups and Industries by
average % price return over 1D / 1W / 1M / 3M / 6M / 1Y.

Method
  * Universe  : every scanned stock with market cap >= MIN_MCAP_CR (default
                Rs 1,000 Cr). Market cap comes from data/market_cap_cache.csv
                (refreshed daily from the NSE bhavcopy). Stocks with no known
                market cap are excluded (we cannot confirm they qualify).
  * Return    : each stock's own price return (see data_loader._period_returns).
  * Aggregate : equal-weighted average of the stocks' returns in the group
                (every stock counts the same, regardless of size).
  * Ranking   : highest average return first. Groups with fewer than
                MIN_STOCKS eligible stocks are skipped so a single stock cannot
                top the table.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from .config import DATA_DIR

logger = logging.getLogger(__name__)

MIN_MCAP_CR = 1_000.0
MIN_STOCKS = 3
TOP_N = 5

# (key used in dataframe/JSON, label shown on the page)
PERIODS = [("1d", "1D"), ("1w", "1W"), ("1m", "1M"), ("3m", "3M"), ("6m", "6M"), ("1y", "1Y")]


def _load_mcap_map() -> dict:
    path = Path(DATA_DIR) / "market_cap_cache.csv"
    if not path.exists():
        return {}
    try:
        c = pd.read_csv(path).dropna(subset=["total_market_cap_cr"])
        return c.drop_duplicates("symbol", keep="last").set_index("symbol")["total_market_cap_cr"].to_dict()
    except Exception as exc:
        logger.warning("Sector returns: could not read market-cap cache: %s", exc)
        return {}


def _rank(df: pd.DataFrame, level_col: str, min_stocks: int, top_n: int) -> tuple[dict, pd.DataFrame]:
    """Return ({period: top-N list}, full table of every group for the CSV)."""
    top: dict[str, list[dict]] = {}
    full = None
    for key, _label in PERIODS:
        col = f"ret_{key}_pct"
        if col not in df.columns:
            top[key] = []
            continue
        sub = df.dropna(subset=[col, level_col])
        agg = (sub.groupby(level_col)[col]
                  .agg(ret="mean", n="count").reset_index()
                  .rename(columns={level_col: "name"}))
        agg = agg[agg["n"] >= min_stocks].sort_values("ret", ascending=False)
        top[key] = [
            {"name": r["name"], "ret": round(float(r["ret"]), 2), "n": int(r["n"])}
            for _, r in agg.head(top_n).iterrows()
        ]
        piece = agg.rename(columns={"ret": f"avg_ret_{key}_pct", "n": f"n_{key}"}).set_index("name")
        full = piece if full is None else full.join(piece, how="outer")
    return top, (full.reset_index() if full is not None else pd.DataFrame())


def run(df: pd.DataFrame, out_dir: Path | None = None, date_str: str = "",
        min_mcap_cr: float = MIN_MCAP_CR, min_stocks: int = MIN_STOCKS, top_n: int = TOP_N) -> dict | None:
    """Compute the leaderboard from the full-universe dataframe. None if not possible."""
    needed = [f"ret_{k}_pct" for k, _ in PERIODS]
    if df is None or df.empty or not any(c in df.columns for c in needed):
        logger.warning("Sector returns: no period-return columns in data - skipping.")
        return None

    work = df.copy()
    mcap_map = _load_mcap_map()
    if "total_market_cap_cr" in work.columns:
        own = pd.to_numeric(work["total_market_cap_cr"], errors="coerce")
    else:
        own = pd.Series(np.nan, index=work.index)
    work["_mcap"] = own.fillna(work["symbol"].map(mcap_map))

    work = work[work["_mcap"] >= min_mcap_cr]
    for c in ("industry_group", "industry"):
        work[c] = work[c].astype(str).str.strip() if c in work.columns else ""
        work.loc[work[c].isin(["", "nan", "None", "—"]), c] = np.nan

    n_eligible = int(work["symbol"].nunique())
    if n_eligible == 0:
        logger.warning("Sector returns: no stocks above Rs %.0f Cr (is data/market_cap_cache.csv present?).", min_mcap_cr)
        return None

    groups, groups_full = _rank(work, "industry_group", min_stocks, top_n)
    inds, inds_full = _rank(work, "industry", min_stocks, top_n)

    if out_dir is not None and date_str:
        try:
            parts = []
            for level, tbl in (("industry_group", groups_full), ("industry", inds_full)):
                if not tbl.empty:
                    t = tbl.copy()
                    t.insert(0, "level", level)
                    parts.append(t)
            if parts:
                pd.concat(parts, ignore_index=True).to_csv(Path(out_dir) / f"sector_returns_{date_str}.csv", index=False)
        except Exception as exc:
            logger.warning("Sector returns: could not write CSV: %s", exc)

    as_of = str(pd.to_datetime(work["date"]).max().date()) if "date" in work.columns else date_str
    logger.info("Sector returns: %d stocks >= Rs %.0f Cr; top 1M group: %s", n_eligible, min_mcap_cr,
                groups.get("1m", [{}])[0].get("name") if groups.get("1m") else "n/a")
    return {
        "as_of": as_of,
        "min_mcap_cr": min_mcap_cr,
        "min_stocks": min_stocks,
        "n_eligible": n_eligible,
        "groups": groups,
        "industries": inds,
    }
