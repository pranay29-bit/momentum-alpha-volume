"""
scanner/nse_client.py
---------------------
Fetches market-cap, traded-value and price-band data.

Source order for market cap / traded value:
  0. data/bhavcopy_latest.csv  (NSE Bhavcopy PR zip: official mcap + traded
                                value/volume; built by
                                scripts/update_mcap_from_bhavcopy.py)
  1. yfinance        (fast_info -> info -> history)
  2. NSE quote API   (via jugaad_data.NSELive)
  3. data/market_cap_cache.csv  (last-known market cap, any age)

Why this version exists
-----------------------
On GitHub Actions / shared IPs Yahoo answers "Too Many Requests", and the
old code (a) kept hammering Yahoo for every symbol (2 attempts x 258 stocks,
which only prolongs the block), and (b) its NSE fallback silently failed
because newer jugaad-data versions return a different response layout
(`secInfo` / `tradeInfo` instead of `securityInfo` /
`marketDeptOrderBook.tradeInfo`) and every failure was logged at DEBUG.

Fixes:
  * Rate-limit circuit breaker: after a few consecutive 429s yfinance is
    switched off for the rest of the run (no pointless retries).
  * Same circuit breaker for NSE, and failures are now logged at WARNING.
  * NSE parser understands both the old and the new response layout.
  * Final fallback to market_cap_cache.csv so market cap never shows N/A
    for a symbol we have seen before. Fresh live values refresh the cache.

Note: traded_value / traded_volume are point-in-time numbers, so they are
NOT taken from the cache - they stay N/A only if both live sources fail.
"""

from __future__ import annotations

import logging
import random
import time

import numpy as np
import pandas as pd
import yfinance as yf

from .config import NSE_REQUEST_DELAY, DATA_DIR

logger = logging.getLogger(__name__)

_EMPTY = {
    "total_market_cap_cr":  np.nan,
    "traded_value_cr":      np.nan,
    "traded_volume":        np.nan,
    "traded_val_pct_mc":    np.nan,
    "price_band":           "—",
}

_CR = 10_000_000.0   # 1 Crore = 10,000,000
_PRICE_BAND_EMPTY = "—"

# ── Circuit breakers ──────────────────────────────────────────────────────────
_YF_MAX_CONSECUTIVE_BLOCKS  = 3
_NSE_MAX_CONSECUTIVE_BLOCKS = 5
_yf_blocks   = 0
_yf_disabled = False
_nse_blocks   = 0
_nse_disabled = False


def reset_circuit_breakers() -> None:
    """Re-enable both sources (call at the start of a fresh run if needed)."""
    global _yf_blocks, _yf_disabled, _nse_blocks, _nse_disabled
    _yf_blocks = _nse_blocks = 0
    _yf_disabled = _nse_disabled = False


def _is_rate_limit(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "too many requests" in msg or "rate limit" in msg or "429" in msg
        or type(exc).__name__ == "YFRateLimitError"
    )


# ── NSE client (lazy singleton — only created if actually needed) ─────────────
_nse_live = None


def _get_nse_live():
    """Lazily create (and cache) a single jugaad_data NSELive client."""
    global _nse_live
    if _nse_live is None:
        try:
            from jugaad_data.nse import NSELive
            _nse_live = NSELive()
        except Exception as exc:
            logger.warning("Could not initialize NSE client (jugaad_data): %s", exc)
            _nse_live = False   # sentinel: don't keep retrying construction
    return _nse_live or None


def _nse_quote_raw(symbol_ns: str) -> dict | None:
    """
    Single raw NSE quote fetch, shared by the market-cap fallback and the
    price-band fetch so a symbol needing both costs one request, not two.
    """
    global _nse_blocks, _nse_disabled
    if _nse_disabled:
        return None
    nse = _get_nse_live()
    if nse is None:
        _nse_disabled = True
        return None
    sym = symbol_ns.replace(".NS", "").strip().upper()
    try:
        q = nse.stock_quote(sym)
        if isinstance(q, dict) and q:
            _nse_blocks = 0
            return q
        raise ValueError("empty/non-dict quote")
    except Exception as exc:
        _nse_blocks += 1
        logger.warning("NSE quote fetch failed for %s: %s", sym, exc)
        if _nse_blocks >= _NSE_MAX_CONSECUTIVE_BLOCKS:
            _nse_disabled = True
            logger.warning(
                "NSE failed %d times in a row — disabling NSE for the rest of this run "
                "(NSE often blocks cloud/CI IPs). Falling back to cached market caps.",
                _nse_blocks,
            )
        return None


def _first_dict(*candidates) -> dict:
    for c in candidates:
        if isinstance(c, dict) and c:
            return c
    return {}


def _extract_price_band(quote: dict) -> str:
    """
    Circuit price band out of an NSE quote, e.g. "5%", "10%", "20%" or
    "No Band". Looks in priceInfo and (new layout) metaData.
    """
    try:
        price_info = quote.get("priceInfo", {}) or {}
        meta       = quote.get("metaData", {}) or {}
        band = price_info.get("pPriceBand") or meta.get("pPriceBand") or price_info.get("priceBand")
        if not band:
            return _PRICE_BAND_EMPTY
        band = str(band).strip()
        if band.lower() in ("no band", "none", ""):
            return "No Band"
        return band
    except Exception:
        return _PRICE_BAND_EMPTY


def _rnd(v, n=2):
    try:
        f = float(v)
        return round(f, n) if not np.isnan(f) else np.nan
    except Exception:
        return np.nan


def _is_missing(v) -> bool:
    return v is None or (isinstance(v, float) and np.isnan(v))


def _is_complete(caps: dict) -> bool:
    """True if we already have both market cap and traded value."""
    return not _is_missing(caps.get("total_market_cap_cr")) and \
           not _is_missing(caps.get("traded_value_cr"))


# ── 0. NSE Bhavcopy (PR zip) — preferred, no network needed ──────────────────
_BHAV_PATH = DATA_DIR / "bhavcopy_latest.csv"
_BHAV_MAX_AGE_DAYS = 5          # ignore the file if its trade date is older than this
_bhav_lookup: dict | None = None


def _load_bhavcopy() -> dict:
    """Load data/bhavcopy_latest.csv once into {symbol: row-dict}. Empty if absent/stale."""
    global _bhav_lookup
    if _bhav_lookup is not None:
        return _bhav_lookup
    _bhav_lookup = {}
    try:
        if not _BHAV_PATH.exists():
            logger.info("No %s — run scripts/update_mcap_from_bhavcopy.py to use NSE bhavcopy data.",
                        _BHAV_PATH.name)
            return _bhav_lookup
        df = pd.read_csv(_BHAV_PATH)
        if df.empty:
            return _bhav_lookup
        trade_date = pd.to_datetime(df["trade_date"].iloc[0])
        age = (pd.Timestamp.now().normalize() - trade_date.normalize()).days
        if age > _BHAV_MAX_AGE_DAYS:
            logger.warning("Bhavcopy data is from %s (%d days old, limit %d) — ignoring it. "
                           "Upload a fresh PR zip to incoming/.",
                           trade_date.date(), age, _BHAV_MAX_AGE_DAYS)
            return _bhav_lookup
        _bhav_lookup = df.drop_duplicates("symbol").set_index("symbol").to_dict("index")
        logger.info("Loaded NSE bhavcopy for %s: %d symbols.", trade_date.date(), len(_bhav_lookup))
    except Exception as exc:
        logger.warning("Could not load bhavcopy file: %s", exc)
    return _bhav_lookup


def _fetch_from_bhavcopy(symbol_ns: str) -> dict:
    row = _load_bhavcopy().get(symbol_ns)
    if not row:
        return _EMPTY.copy()
    mc = _rnd(row.get("market_cap_cr"))
    tv = _rnd(row.get("traded_value_cr"))
    vol = row.get("traded_volume")
    pct = np.nan
    if not _is_missing(tv) and not _is_missing(mc) and mc > 0:
        pct = _rnd(tv / mc * 100.0, 4)
    return {
        "total_market_cap_cr": mc,
        "traded_value_cr":     tv,
        "traded_volume":       int(vol) if not _is_missing(vol) and not pd.isna(vol) else np.nan,
        "traded_val_pct_mc":   pct,
        "price_band":          _PRICE_BAND_EMPTY,   # filled later from the price-band cache overlay
    }


# ── 1. yfinance (primary) ──────────────────────────────────────────────────────

def _fetch_from_yfinance(symbol_ns: str, attempts: int = 2) -> dict:
    """
    Market-cap and traded-value for one NSE symbol via yfinance.
    Rate-limit errors are NOT retried; after several in a row yfinance is
    disabled for the rest of the run.
    """
    global _yf_blocks, _yf_disabled
    if _yf_disabled:
        return _EMPTY.copy()

    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            ticker = yf.Ticker(symbol_ns)

            fi = ticker.fast_info
            market_cap_raw = getattr(fi, "market_cap", None)
            current_price  = getattr(fi, "last_price", None) or getattr(fi, "regular_market_price", None)
            volume         = getattr(fi, "three_month_average_volume", None)
            day_volume     = getattr(fi, "regular_market_volume", None) or getattr(fi, "volume", None)
            if day_volume:
                volume = day_volume

            if not market_cap_raw or not current_price:
                try:
                    info = ticker.info
                    market_cap_raw = market_cap_raw or info.get("marketCap")
                    current_price  = current_price  or info.get("currentPrice") or info.get("regularMarketPrice")
                    volume         = volume         or info.get("volume") or info.get("regularMarketVolume")
                except Exception as info_exc:
                    if _is_rate_limit(info_exc):
                        raise
                    logger.debug("info fallback failed for %s: %s", symbol_ns, info_exc)

            if not market_cap_raw or not current_price:
                try:
                    hist = ticker.history(period="5d", auto_adjust=True)
                    if not hist.empty:
                        current_price = current_price or float(hist["Close"].iloc[-1])
                        volume        = volume        or int(hist["Volume"].iloc[-1])
                except Exception as h_exc:
                    if _is_rate_limit(h_exc):
                        raise

            total_mc_cr = (float(market_cap_raw) / _CR) if market_cap_raw else np.nan

            traded_value_cr = np.nan
            if volume and current_price:
                traded_value_cr = (float(volume) * float(current_price)) / _CR

            traded_val_pct_mc = np.nan
            if not np.isnan(traded_value_cr) and not np.isnan(total_mc_cr) and total_mc_cr > 0:
                traded_val_pct_mc = (traded_value_cr / total_mc_cr) * 100.0

            result = {
                "total_market_cap_cr": _rnd(total_mc_cr),
                "traded_value_cr":     _rnd(traded_value_cr),
                "traded_volume":       int(volume) if volume else np.nan,
                "traded_val_pct_mc":   _rnd(traded_val_pct_mc, 4),
            }
            _yf_blocks = 0   # Yahoo answered without being blocked
            if _is_complete(result) or attempt == attempts:
                return result

        except Exception as exc:
            last_exc = exc
            if _is_rate_limit(exc):
                _yf_blocks += 1
                logger.warning("yfinance rate-limited on %s (%d/%d)", symbol_ns,
                               _yf_blocks, _YF_MAX_CONSECUTIVE_BLOCKS)
                if _yf_blocks >= _YF_MAX_CONSECUTIVE_BLOCKS:
                    _yf_disabled = True
                    logger.warning(
                        "Yahoo Finance is rate-limiting this IP — disabling yfinance for the "
                        "rest of this run and using NSE / cached market caps instead."
                    )
                return _EMPTY.copy()      # never retry a 429
            logger.debug("yfinance fetch error for %s (attempt %d/%d): %s",
                         symbol_ns, attempt, attempts, exc)

        if attempt < attempts:
            time.sleep(0.6 * attempt + random.uniform(0, 0.4))

    if last_exc:
        logger.warning("yfinance fetch failed for %s after %d attempts: %s", symbol_ns, attempts, last_exc)
    return _EMPTY.copy()


# ── 2. NSE quote API (fallback for market cap, primary for price band) ────────

def _fetch_from_nse(symbol_ns: str, quote: dict | None = None) -> dict:
    """
    Market cap / traded value / price band from NSE's quote response.
    Handles both layouts:
      old: priceInfo, securityInfo, marketDeptOrderBook.tradeInfo
      new: priceInfo, secInfo,      tradeInfo, metaData
    Market cap = last price x issued shares (only if issued size is present).
    """
    q = quote if quote is not None else _nse_quote_raw(symbol_ns)
    if q is None:
        return _EMPTY.copy()

    try:
        price_info = q.get("priceInfo", {}) or {}
        meta       = q.get("metaData", {}) or {}
        sec        = _first_dict(q.get("secInfo"), q.get("securityInfo"))
        trade      = _first_dict(q.get("tradeInfo"),
                                 (q.get("marketDeptOrderBook", {}) or {}).get("tradeInfo"))

        last_price   = price_info.get("lastPrice")
        issued_size  = sec.get("issuedSize") or meta.get("issuedSize") or trade.get("issuedSize")
        total_value  = trade.get("totalTradedValue")    # ₹ Lakhs
        total_volume = trade.get("totalTradedVolume")

        total_mc_cr = np.nan
        try:
            if last_price and issued_size:
                total_mc_cr = (float(last_price) * float(issued_size)) / _CR
        except (TypeError, ValueError):
            pass

        traded_value_cr = np.nan
        try:
            if total_value:
                traded_value_cr = float(total_value) / 100.0   # Lakhs -> Crores
        except (TypeError, ValueError):
            pass

        traded_val_pct_mc = np.nan
        if not np.isnan(traded_value_cr) and not np.isnan(total_mc_cr) and total_mc_cr > 0:
            traded_val_pct_mc = (traded_value_cr / total_mc_cr) * 100.0

        out = {
            "total_market_cap_cr": _rnd(total_mc_cr),
            "traded_value_cr":     _rnd(traded_value_cr),
            "traded_volume":       int(float(total_volume)) if total_volume else np.nan,
            "traded_val_pct_mc":   _rnd(traded_val_pct_mc, 4),
            "price_band":          _extract_price_band(q),
        }
        if _is_missing(out["total_market_cap_cr"]) and _is_missing(out["traded_value_cr"]):
            logger.warning(
                "NSE quote for %s parsed but had no usable fields (top-level keys: %s)",
                symbol_ns, sorted(q.keys())[:12],
            )
        return out

    except Exception as exc:
        logger.warning("NSE quote parsing failed for %s: %s", symbol_ns, exc)
        return _EMPTY.copy()


# ── Public API ──────────────────────────────────────────────────────────────────

def fetch_market_cap(symbol_ns: str) -> dict:
    """
    Market-cap, traded-value and price-band for one NSE symbol.
    Bhavcopy first (no network). Only if something is still missing do we
    try yfinance, then NSE, merging just the missing fields.
    """
    result = _fetch_from_bhavcopy(symbol_ns)
    if _is_complete(result):
        return result

    live = _fetch_from_yfinance(symbol_ns)
    for key, val in live.items():
        if _is_missing(result.get(key)) and not _is_missing(val):
            result[key] = val

    if not _is_complete(result) or result.get("price_band", _PRICE_BAND_EMPTY) == _PRICE_BAND_EMPTY:
        quote = _nse_quote_raw(symbol_ns)
        if quote is not None:
            nse_result = _fetch_from_nse(symbol_ns, quote=quote)
            for key, val in nse_result.items():
                cur = result.get(key)
                if (_is_missing(cur) or cur == _PRICE_BAND_EMPTY) and not _is_missing(val) and val != _PRICE_BAND_EMPTY:
                    result[key] = val
            time.sleep(NSE_REQUEST_DELAY)   # be polite to NSE

    result.setdefault("price_band", _PRICE_BAND_EMPTY)
    return result


def enrich_with_market_caps(passing_df: pd.DataFrame) -> pd.DataFrame:
    """
    Add market-cap / liquidity / price-band columns to *passing_df*.
    Live sources first (yfinance, then NSE); any symbol still without a
    market cap is filled from data/market_cap_cache.csv. Fresh live market
    caps are written back to the cache. Returns an enriched copy.
    """
    if passing_df.empty:
        return passing_df

    reset_circuit_breakers()
    logger.info("Fetching market-cap and price-band data for %d stocks…", len(passing_df))

    cols: dict[str, list] = {
        "total_market_cap_cr": [],
        "traded_value_cr":     [],
        "traded_volume":       [],
        "traded_val_pct_mc":   [],
        "price_band":          [],
    }

    for i, sym in enumerate(passing_df["symbol"], start=1):
        caps = fetch_market_cap(sym)
        if _is_complete(caps):
            logger.info("  [%d/%d] %s ✓ (band: %s)", i, len(passing_df), sym, caps.get("price_band", "—"))
        else:
            logger.debug("  [%d/%d] %s — incomplete after live sources", i, len(passing_df), sym)
        for key in cols:
            cols[key].append(caps.get(key, np.nan if key != "price_band" else _PRICE_BAND_EMPTY))
        if _load_bhavcopy().get(sym) is None and not (_yf_disabled and _nse_disabled):
            time.sleep(0.3)

    out = passing_df.copy()
    for key, values in cols.items():
        out[key] = values

    # ── persist fresh live caps, then fill the gaps from the cache ───────────
    _upsert_cache_market_caps(out)
    n_before = int(out["total_market_cap_cr"].isna().sum())
    if n_before:
        cache = _load_cache()
        if not cache.empty:
            lookup = (cache.dropna(subset=["total_market_cap_cr"])
                           .drop_duplicates(subset="symbol", keep="last")
                           .set_index("symbol")["total_market_cap_cr"])
            out["total_market_cap_cr"] = out["total_market_cap_cr"].fillna(out["symbol"].map(lookup))
        n_filled = n_before - int(out["total_market_cap_cr"].isna().sum())
        logger.info("Filled %d/%d missing market caps from data/market_cap_cache.csv", n_filled, n_before)

    n_missing = int(out["total_market_cap_cr"].isna().sum())
    if n_missing:
        logger.warning("%d/%d stocks still missing market-cap data (not in cache, live sources blocked).",
                       n_missing, len(out))
    n_tv_missing = int(out["traded_value_cr"].isna().sum())
    if n_tv_missing:
        logger.warning("%d/%d stocks have no traded value (live sources blocked; not cacheable).",
                       n_tv_missing, len(out))
    n_missing_band = (out["price_band"] == _PRICE_BAND_EMPTY).sum()
    if n_missing_band:
        logger.info("%d/%d stocks have no price band yet (cache overlay fills these afterwards).",
                       n_missing_band, len(out))

    return out


# ── Persistent market-cap cache ────────────────────────────────────────────────
#
# enrich_with_market_caps() above is fine for small, already-curated sets
# (like the Stage 1 Trend Template `passing` stocks — typically tens of
# names). It becomes a serious bottleneck for any dashboard that might
# match hundreds of stocks (e.g. Stage 4 Breakdown, which just checks
# "below MA50" across the full universe and can match 500-1000+ stocks on
# a weak market day) — fetching market cap fresh for every one of them,
# every single day, is what previously blew up a ~10-15 min daily workflow
# into ~1 hour.
#
# Market cap barely moves day to day for an already-large stock (shares
# outstanding is stable; price moves a few percent at most), so there's no
# need to re-fetch it daily. This cache stores each symbol's last-known
# market cap + price band on disk, and only re-fetches symbols that are
# missing or older than `max_age_days`. After the first run repopulates
# the cache, day-to-day runs only pay the network cost for genuinely new
# or stale symbols — typically a small fraction of the candidate set.
#
# IMPORTANT: only `total_market_cap_cr` and `price_band` are safe to reuse
# across days this way — both change slowly. `traded_value_cr`,
# `traded_volume`, and `traded_val_pct_mc` are point-in-time figures for
# THAT specific trading day, so they are intentionally NOT served from
# this cache (always NaN from the cached path) — any caller that needs
# today's actual traded value/volume should use enrich_with_market_caps()
# directly, not this cached wrapper.

CACHE_PATH = DATA_DIR / "market_cap_cache.csv"
CACHE_MAX_AGE_DAYS = 14  # market cap / price band are slow-changing — safe to reuse for ~2 weeks

_CACHE_COLUMNS = ["symbol", "total_market_cap_cr", "price_band", "last_updated"]


def _load_cache() -> pd.DataFrame:
    if CACHE_PATH.exists():
        try:
            cache = pd.read_csv(CACHE_PATH)
            cache["last_updated"] = pd.to_datetime(cache["last_updated"])
            return cache
        except Exception as exc:
            logger.warning("Could not read market-cap cache (%s) — starting fresh.", exc)
    empty = pd.DataFrame(columns=_CACHE_COLUMNS)
    empty["last_updated"] = pd.to_datetime(empty["last_updated"])
    return empty


def _save_cache(cache: pd.DataFrame) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cache.to_csv(CACHE_PATH, index=False)


def _upsert_cache_market_caps(enriched: pd.DataFrame) -> None:
    """
    Write freshly fetched LIVE market caps back into the cache (date = today).
    Existing price_band values in the cache are preserved (they come from the
    daily sec_list upload); the live band is only used for brand-new symbols.
    """
    try:
        fresh = enriched.dropna(subset=["total_market_cap_cr"])
        if fresh.empty:
            return
        cache = _load_cache()
        now = pd.Timestamp.now().normalize()
        existing_band = (cache.drop_duplicates("symbol", keep="last")
                              .set_index("symbol")["price_band"].to_dict()) if not cache.empty else {}
        rows = pd.DataFrame({
            "symbol": fresh["symbol"].values,
            "total_market_cap_cr": fresh["total_market_cap_cr"].values,
            "price_band": [
                existing_band.get(s) if existing_band.get(s) not in (None, "", _PRICE_BAND_EMPTY)
                and not pd.isna(existing_band.get(s)) else b
                for s, b in zip(fresh["symbol"], fresh["price_band"])
            ],
            "last_updated": now,
        })
        cache = cache[~cache["symbol"].isin(rows["symbol"])]
        _save_cache(pd.concat([cache, rows], ignore_index=True))
        logger.info("Market-cap cache refreshed for %d symbols.", len(rows))
    except Exception as exc:
        logger.warning("Could not refresh market-cap cache: %s", exc)


def enrich_with_market_caps_cached(
    df: pd.DataFrame,
    max_age_days: float = CACHE_MAX_AGE_DAYS,
) -> pd.DataFrame:
    """
    Like enrich_with_market_caps(), but backed by a persistent on-disk
    cache (data/market_cap_cache.csv). Only symbols missing from the
    cache, or whose cached value is older than `max_age_days`, are
    actually fetched over the network this run — everyone else reuses
    their last-known market cap / price band.

    Adds `total_market_cap_cr` and `price_band` columns only (NOT
    traded_value_cr/traded_volume/traded_val_pct_mc — see module notes
    above for why). Use enrich_with_market_caps() directly if you need
    today's actual traded value/volume, or need a fully fresh fetch for a
    small, already-curated set of stocks.
    """
    if df is None or df.empty:
        return df

    cache = _load_cache()
    now = pd.Timestamp.now().normalize()

    symbols_needed = set(df["symbol"].dropna().unique())
    cached_symbols = set(cache["symbol"]) if not cache.empty else set()

    stale_or_missing = []
    cache_by_symbol = cache.set_index("symbol") if not cache.empty else cache
    for sym in symbols_needed:
        if sym not in cached_symbols:
            stale_or_missing.append(sym)
            continue
        last_updated = cache_by_symbol.loc[sym, "last_updated"]
        if pd.isna(last_updated) or (now - last_updated).days >= max_age_days:
            stale_or_missing.append(sym)

    n_reused = len(symbols_needed) - len(stale_or_missing)
    logger.info(
        "Market-cap cache: %d/%d symbols need a fresh fetch (missing or older than %.0f days) — %d reused from cache.",
        len(stale_or_missing), len(symbols_needed), max_age_days, n_reused,
    )

    if stale_or_missing:
        to_fetch = df[df["symbol"].isin(stale_or_missing)]
        freshly_enriched = enrich_with_market_caps(to_fetch)
        fresh_rows = freshly_enriched[["symbol", "total_market_cap_cr", "price_band"]].copy()
        fresh_rows["last_updated"] = now

        cache = cache[~cache["symbol"].isin(stale_or_missing)]
        cache = pd.concat([cache, fresh_rows], ignore_index=True)
        _save_cache(cache)

    cache_lookup = cache.set_index("symbol")
    out = df.copy()
    out["total_market_cap_cr"] = out["symbol"].map(cache_lookup.get("total_market_cap_cr", pd.Series(dtype=float)))
    out["price_band"] = out["symbol"].map(cache_lookup.get("price_band", pd.Series(dtype=object))).fillna(_PRICE_BAND_EMPTY)

    return out


def overlay_price_band_from_cache(df: pd.DataFrame) -> pd.DataFrame:
    """
    Overwrite `price_band` in *df* using whatever is currently in
    data/market_cap_cache.csv, for any symbol present there — without
    touching total_market_cap_cr, traded_value_cr, traded_volume, or
    traded_val_pct_mc.

    Intended to run AFTER enrich_with_market_caps(), so a daily manual
    upload (via scripts/update_price_band_cache.py) takes priority over
    whatever price_band the live NSE fetch happened to return, while
    still keeping the live traded-value/volume figures from that call.

    Symbols not present in the cache are left with whatever price_band
    they already had (e.g. from the live fetch, or "—" if that was empty
    too).
    """
    if df is None or df.empty:
        return df

    out = df.copy()
    # DataFrames that never went through enrich_with_market_caps() (e.g. the
    # Volume Action list, which is cut straight from the full-universe scan)
    # have no price_band column at all — create it so the overlay below can
    # fill it, instead of the dashboard rendering "—" for every row.
    if "price_band" not in out.columns:
        out["price_band"] = _PRICE_BAND_EMPTY

    cache = _load_cache()
    if cache.empty:
        return out

    band_lookup = (
        cache.dropna(subset=["price_band"])
             .drop_duplicates(subset="symbol", keep="last")
             .set_index("symbol")["price_band"]
             .astype(str)
    )
    overlay = out["symbol"].map(band_lookup)
    out["price_band"] = overlay.fillna(out["price_band"])
    return out
