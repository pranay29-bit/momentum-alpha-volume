"""
update_mcap_from_bhavcopy.py
----------------------------
Ingests NSE's daily "Bhavcopy (PR)" zip (website name PRddmmyy.zip) and uses
two files inside it:

  mcapDDMMYYYY.csv -> official market cap (Rs) per symbol  -> total_market_cap_cr
  pdDDMMYYYY.csv   -> price report per symbol/series       -> traded value / volume

It writes:
  data/bhavcopy_latest.csv   symbol, series, trade_date, close, market_cap_cr,
                             traded_value_cr, traded_volume
                             (read by scanner/nse_client.py - preferred source,
                              so the scan no longer depends on Yahoo / NSE APIs)
  data/market_cap_cache.csv  total_market_cap_cr + last_updated refreshed for
                             every symbol in the file (price_band is preserved)

Usage (repo root):
    python scripts/update_mcap_from_bhavcopy.py --fetch incoming       # download newest PRddmmyy.zip
                                                                       # from NSE (last 7 days), then ingest.
                                                                       # Falls back to the newest PR*.zip
                                                                       # already in the folder if NSE is unreachable.
    python scripts/update_mcap_from_bhavcopy.py incoming/PR031226.zip
    python scripts/update_mcap_from_bhavcopy.py --latest incoming      # newest local PR*.zip only
    python scripts/update_mcap_from_bhavcopy.py mcap03122026.csv [--pd pd03122026.csv]

--fetch / --latest exit 0 quietly if nothing can be ingested, so they are safe in CI
(the scan then falls back to the existing data/ files and live sources).
"""

import argparse
import http.cookiejar
import io
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = ROOT / "data" / "market_cap_cache.csv"
BHAV_PATH = ROOT / "data" / "bhavcopy_latest.csv"
_CACHE_COLUMNS = ["symbol", "total_market_cap_cr", "price_band", "last_updated"]
_CR = 10_000_000.0
_SERIES_PREF = ["EQ", "BE", "BZ", "SM", "ST", "SZ", "IT", "RR", "IV"]


def _clean_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [str(c).strip() for c in df.columns]
    return df


def _num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.astype(str).str.strip().str.replace(",", "", regex=False), errors="coerce")


def read_inputs(path: Path, pd_path: Path | None):
    """Return (mcap_df, pd_df_or_None) from a PR zip or a raw mcap csv."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            names = {Path(n).name.lower(): n for n in z.namelist()}
            mcap_name = next((n for k, n in names.items() if k.startswith("mcap") and k.endswith(".csv")), None)
            if mcap_name is None:
                raise FileNotFoundError(f"No mcap*.csv inside {path.name}")
            pd_name = next((n for k, n in names.items()
                            if re.fullmatch(r"pd\d+\.csv", k)), None)
            mcap = pd.read_csv(io.BytesIO(z.read(mcap_name)))
            pdf = pd.read_csv(io.BytesIO(z.read(pd_name)), dtype=str) if pd_name else None
    else:
        mcap = pd.read_csv(path)
        pdf = pd.read_csv(pd_path, dtype=str) if pd_path else None
    return _clean_cols(mcap), (_clean_cols(pdf) if pdf is not None else None)


def build_bhavcopy(mcap: pd.DataFrame, pdf: pd.DataFrame | None) -> pd.DataFrame:
    m = mcap.copy()
    m["Symbol"] = m["Symbol"].astype(str).str.strip()
    m["Series"] = m["Series"].astype(str).str.strip()
    m["market_cap_rs"] = _num(m["Market Cap(Rs.)"])
    m["close"] = _num(m["Close Price/Paid up value(Rs.)"])
    m["trade_date"] = pd.to_datetime(m["Trade Date"].astype(str).str.strip(),
                                     format="%d %b %Y", errors="coerce")
    m = m[(m["Symbol"] != "") & m["market_cap_rs"].notna() & (m["market_cap_rs"] > 0)]

    # one row per symbol: prefer EQ, then other series
    m["_rank"] = m["Series"].map({s: i for i, s in enumerate(_SERIES_PREF)}).fillna(99)
    m = m.sort_values(["Symbol", "_rank"]).drop_duplicates("Symbol", keep="first")

    out = pd.DataFrame({
        "symbol": m["Symbol"] + ".NS",
        "series": m["Series"],
        "trade_date": m["trade_date"].dt.strftime("%Y-%m-%d"),
        "close": m["close"],
        "market_cap_cr": (m["market_cap_rs"] / _CR).round(2),
    })
    out["traded_value_cr"] = np.nan
    out["traded_volume"] = np.nan

    if pdf is not None and {"SYMBOL", "SERIES", "NET_TRDVAL", "NET_TRDQTY"} <= set(pdf.columns):
        p = pdf.copy()
        p["SYMBOL"] = p["SYMBOL"].astype(str).str.strip()
        p["SERIES"] = p["SERIES"].astype(str).str.strip()
        p["tv"] = _num(p["NET_TRDVAL"])
        p["tq"] = _num(p["NET_TRDQTY"])
        p = p[p["SYMBOL"] != ""].drop_duplicates(["SYMBOL", "SERIES"], keep="first")
        j = out.assign(_sym=out["symbol"].str.replace(".NS", "", regex=False)).merge(
            p[["SYMBOL", "SERIES", "tv", "tq"]],
            left_on=["_sym", "series"], right_on=["SYMBOL", "SERIES"], how="left")
        out["traded_value_cr"] = (j["tv"] / _CR).round(2).values
        out["traded_volume"] = j["tq"].values
    return out.reset_index(drop=True)


def update_cache(bhav: pd.DataFrame) -> int:
    if CACHE_PATH.exists():
        cache = pd.read_csv(CACHE_PATH)
    else:
        cache = pd.DataFrame(columns=_CACHE_COLUMNS)
    cache = cache.reindex(columns=_CACHE_COLUMNS)
    band = cache.drop_duplicates("symbol", keep="last").set_index("symbol")["price_band"].to_dict()

    rows = pd.DataFrame({
        "symbol": bhav["symbol"],
        "total_market_cap_cr": bhav["market_cap_cr"],
        "price_band": bhav["symbol"].map(band),      # preserved; NaN for brand-new symbols
        "last_updated": bhav["trade_date"],
    })
    cache = cache[~cache["symbol"].isin(rows["symbol"])]
    cache = pd.concat([cache, rows], ignore_index=True)
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cache.to_csv(CACHE_PATH, index=False)
    return len(rows)


def _zip_date_key(p: Path):
    m = re.search(r"(\d{2})(\d{2})(\d{2})", p.stem)
    return (m.group(3), m.group(2), m.group(1)) if m else ("00", "00", "00")



# Candidate locations of the daily Bhavcopy (PR) zip, tried in order.
#  1. the link on nseindia.in/all-reports (confirmed from the page's data-link)
#  2./3. same path on the older nseindia.com host, and the legacy "historical" layout
# Override / prepend your own with env var NSE_PR_URL_TEMPLATE, using
# {ddmmyy}, {yyyy}, {mon} placeholders.
_PR_URLS = [
    "https://nsearchives.nseindia.in/archives/equities/bhavcopy/pr/PR{ddmmyy}.zip",
    "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{ddmmyy}.zip",
    "https://nsearchives.nseindia.com/content/historical/EQUITIES/{yyyy}/{mon}/PR{ddmmyy}.zip",
]
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/zip,application/octet-stream,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.in/all-reports",
}

_opener = None


def _get_opener():
    """urllib opener with a cookie jar, primed once by visiting the NSE reports page."""
    global _opener
    if _opener is None:
        jar = http.cookiejar.CookieJar()
        _opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            req = urllib.request.Request("https://www.nseindia.in/all-reports", headers={
                **_HEADERS, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
            _opener.open(req, timeout=20).read(2048)
            print("  (primed NSE session cookies)")
        except Exception as e:
            print(f"  (could not prime NSE cookies - continuing without: {e})")
    return _opener


def _open(url: str, timeout: int) -> bytes:
    req = urllib.request.Request(url, headers=_HEADERS)
    with _get_opener().open(req, timeout=timeout) as r:
        return r.read()


def _today_ist() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata"))
    except Exception:
        return datetime.utcnow() + timedelta(hours=5, minutes=30)


def fetch_latest_pr(save_dir: Path, days_back: int = 7, timeout: int = 40) -> Path | None:
    """
    Walk back from today (IST) up to *days_back* days and download the newest
    PRddmmyy.zip that exists. Weekends / holidays / not-yet-published days
    return 404 and are skipped. Returns the saved path, or None.
    """
    save_dir.mkdir(parents=True, exist_ok=True)
    today = _today_ist()
    for back in range(days_back + 1):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:            # Sat/Sun: no trading
            continue
        name = f"PR{d:%d%m%y}.zip"
        dest = save_dir / name
        if dest.exists() and zipfile.is_zipfile(dest):
            print(f"{name} already in {save_dir} - using it.")
            return dest
        templates = ([os.getenv("NSE_PR_URL_TEMPLATE")] if os.getenv("NSE_PR_URL_TEMPLATE") else []) + _PR_URLS
        data = None
        for tpl in templates:
            url = tpl.format(yyyy=f"{d:%Y}", mon=f"{d:%b}".upper(), ddmmyy=f"{d:%d%m%y}")
            try:
                data = _open(url, timeout)
                break
            except urllib.error.HTTPError as e:
                print(f"  {name}: HTTP {e.code} at {url}")
            except Exception as e:
                print(f"  {name}: download failed at {url}: {e}")
        if data is None:
            continue
        if data[:2] != b"PK":
            print(f"  {name}: response was not a zip (got {len(data)} bytes) - skipping")
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if not any(Path(n).name.lower().startswith("mcap") for n in z.namelist()):
                    print(f"  {name}: zip has no mcap file - skipping")
                    continue
        except zipfile.BadZipFile:
            print(f"  {name}: corrupt zip - skipping")
            continue
        dest.write_bytes(data)
        print(f"Downloaded {name} ({len(data)/1024:.0f} KB) from NSE")
        return dest
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", nargs="?", default="incoming",
                    help="PR zip, mcap csv, or (with --fetch/--latest) a folder for PR*.zip (default: incoming)")
    ap.add_argument("--pd", help="pdDDMMYYYY.csv (only when input is a raw mcap csv)")
    ap.add_argument("--latest", action="store_true", help="treat input as a folder; use newest local PR*.zip")
    ap.add_argument("--fetch", action="store_true",
                    help="download the newest PR zip from NSE into the folder first (falls back to --latest)")
    ap.add_argument("--days", type=int, default=7, help="how many days back --fetch will look (default 7)")
    args = ap.parse_args()

    path = Path(args.input)
    if args.fetch:
        got = fetch_latest_pr(path, days_back=args.days)
        if got is None:
            print("WARNING: could not download a PR zip from NSE - trying a local one.")
        else:
            path = got
    if args.latest or (args.fetch and path.is_dir()):
        zips = sorted(path.glob("PR*.zip"), key=_zip_date_key) + sorted(path.glob("pr*.zip"), key=_zip_date_key)
        if not zips:
            print(f"No PR*.zip in {path} - nothing to ingest "
                  "(scan will use existing data/ files and live sources).")
            return 0
        path = max(zips, key=_zip_date_key)

    print(f"Reading {path}")
    mcap, pdf = read_inputs(path, Path(args.pd) if args.pd else None)
    bhav = build_bhavcopy(mcap, pdf)
    if bhav.empty:
        print("ERROR: no usable rows in mcap file", file=sys.stderr)
        return 1

    BHAV_PATH.parent.mkdir(parents=True, exist_ok=True)
    bhav.to_csv(BHAV_PATH, index=False)
    n = update_cache(bhav)
    print(f"Trade date {bhav['trade_date'].iloc[0]}: {len(bhav)} symbols "
          f"({bhav['traded_value_cr'].notna().sum()} with traded value)")
    print(f"Wrote {BHAV_PATH.relative_to(ROOT)} and refreshed {n} rows in {CACHE_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
