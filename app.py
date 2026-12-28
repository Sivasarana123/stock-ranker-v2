import streamlit as st, pandas as pd, yfinance as yf, requests
from io import StringIO
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from dateutil.easter import easter
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import re

ET = ZoneInfo("America/New_York")

st.set_page_config(page_title="Stock Ranker", page_icon="📈", layout="wide")
st.markdown("""<style>
.block-container{padding-top:2rem;max-width:1200px}
h1{font-weight:800;letter-spacing:-1px}
[data-testid="stMetric"]{background:#111827;border:1px solid #374151;padding:16px;border-radius:16px}
[data-testid="stMetric"] *{color:#f9fafb !important}
</style>""", unsafe_allow_html=True)

# GICS sector -> SPDR sector ETF (for idiosyncratic / residual momentum)
SECTOR_ETF = {
    "Information Technology": "XLK",
    "Financials": "XLF",
    "Health Care": "XLV",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Industrials": "XLI",
    "Energy": "XLE",
    "Utilities": "XLU",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Communication Services": "XLC",
}
DEFENSIVE_SECTORS = {"Utilities", "Consumer Staples", "Health Care"}

def parent_key(ticker, company):
    """Same key for share classes of one company, so FOXA/FOX, GOOGL/GOOG,
    NWSA/NWS etc. collapse to a single slot (most liquid class is kept)."""
    known = {"FOXA": "fox", "FOX": "fox", "GOOGL": "alphabet", "GOOG": "alphabet",
             "NWSA": "news", "NWS": "news", "BRK-A": "berkshire", "BRK-B": "berkshire",
             "BF-A": "brown-forman", "BF-B": "brown-forman", "UA": "under armour", "UAA": "under armour"}
    if ticker in known:
        return known[ticker]
    stem = (company or "").lower()
    stem = re.sub(r"\(class [a-z]\)", "", stem)
    stem = re.sub(r",?\s+class [a-z]$", "", stem.strip())
    stem = re.sub(r"[^a-z0-9 ]", " ", stem)
    words = [w for w in stem.split() if w not in {"inc", "corp", "corporation", "company", "co", "plc", "ltd", "the"}]
    return " ".join(words) or ticker.lower()

def setup_tag(rsi, vs20, from52, above50, ma50above200):
    """Entry-location tag for a 2-6 week swing: ready now vs watchlist."""
    if rsi > 70 or vs20 > 8 or (rsi > 65 and vs20 > 5):
        return "🔴 Extended"
    if above50 and ma50above200 and -4 <= vs20 <= 1.5 and 40 <= rsi <= 62:
        return "🟢 Pullback"
    if from52 >= -2 and 55 <= rsi <= 70 and 1.5 < vs20 <= 8:
        return "🟡 Breakout"
    if above50 and abs(vs20) <= 2 and 45 <= rsi <= 62:
        return "🟢 Consolidating"
    return "⚪ Watch"

def cap(x, lo, hi):
    return max(lo, min(hi, x))

# ---------- Market hours (NYSE/Nasdaq regular session) ----------
def nth_weekday(y, m, weekday, n):
    first = date(y, m, 1)
    return first + timedelta((weekday - first.weekday()) % 7 + 7 * (n - 1))

def observed(d):
    if d.weekday() == 5: return d - timedelta(1)
    if d.weekday() == 6: return d + timedelta(1)
    return d

def holidays(y):
    may31 = date(y, 5, 31)
    days = {
        nth_weekday(y, 1, 0, 3),                # MLK Day
        nth_weekday(y, 2, 0, 3),                # Presidents Day
        easter(y) - timedelta(2),               # Good Friday
        may31 - timedelta(may31.weekday()),     # Memorial Day
        observed(date(y, 6, 19)),               # Juneteenth
        observed(date(y, 7, 4)),                # Independence Day
        nth_weekday(y, 9, 0, 1),                # Labor Day
        nth_weekday(y, 11, 3, 4),               # Thanksgiving
        observed(date(y, 12, 25)),              # Christmas
    }
    new_year = date(y, 1, 1)
    if new_year.weekday() != 5:                 # not moved back if it lands on Saturday
        days.add(observed(new_year))
    return days

def is_trading_day(d):
    return d.weekday() < 5 and d not in holidays(d.year)

def close_time(d):
    early = {nth_weekday(d.year, 11, 3, 4) + timedelta(1), date(d.year, 7, 3), date(d.year, 12, 24)}
    return time(13, 0) if d in early and is_trading_day(d) else time(16, 0)

def market_status(now):
    today, open_t = now.date(), time(9, 30)
    if is_trading_day(today) and open_t <= now.time() < close_time(today):
        closes = datetime.combine(today, close_time(today)).strftime("%I:%M %p")
        return True, f"Closes today at {closes} ET"
    d = today if is_trading_day(today) and now.time() < open_t else today + timedelta(1)
    while not is_trading_day(d):
        d += timedelta(1)
    return False, f"Next open: {d.strftime('%a, %b %d')} at 9:30 AM ET"

# ---------- Data ----------
FALLBACK = "AAPL MSFT NVDA AMZN GOOGL META AVGO BRK-B JPM LLY V MA UNH XOM COST HD PG JNJ ABBV WMT BAC NFLX CRM ORCL CVX AMD PEP KO ADBE TMUS CSCO ACN MCD ABT LIN DHR TXN WFC INTU QCOM AMGN IBM CAT GE NOW AMAT BKNG ISRG GS RTX SPGI BLK SYK LOW UNP HON T PFE ETN COP BX ADI DE MDT GILD ADP VRTX SCHW LRCX CB CI SO PLD BSX MO REGN ZTS CME EOG SLB WM AON CL ITW MMM SHW EQIX APH ICE MCK USB NOC GD FCX NSC ORLY MAR PSA AJG TGT COF AEP D FDX GM EW MRNA PLTR CHTR NDAQ".split()

@st.cache_data(ttl=3600, show_spinner=False)
@st.cache_data(ttl=86400, show_spinner=False)
def get_tickers():
    try:
        h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
        r = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", headers=h, timeout=15)
        r.raise_for_status()
        t = pd.read_html(StringIO(r.text))[0]
        tickers = t["Symbol"].astype(str).str.replace(".", "-", regex=False).tolist()
        return tickers, dict(zip(tickers, t["Security"])), dict(zip(tickers, t["GICS Sector"])), False
    except Exception:
        return FALLBACK, {}, {}, True

@st.cache_data(ttl=3600, show_spinner=False)
def load_rankings():
    tickers, names, sectors, used_fallback = get_tickers()
    extras = ["SPY", "QQQ", "^VIX"] + list(dict.fromkeys(SECTOR_ETF.values()))
    all_tickers = list(dict.fromkeys(tickers + extras))
    raw = yf.download(all_tickers, period="1y", auto_adjust=True, progress=False, threads=True)
    fetched_at = datetime.now(ET)

    def series_from(field, t):
        try:
            if raw.empty or t not in raw[field]:
                return pd.Series(dtype=float)
            return raw[field][t].dropna()
        except Exception:
            return pd.Series(dtype=float)

    def ret_n(p, n):
        return float(p.iloc[-1] / p.iloc[-(n + 1)] - 1) if len(p) > n else 0.0

    # --- Market regime: SPY vs 200-day + SPY/QQQ vs 50-day + VIX ---
    spy, qqq, vix_s = series_from("Close", "SPY"), series_from("Close", "QQQ"), series_from("Close", "^VIX")
    spy_r3 = ret_n(spy, 63)
    qqq_vs_50 = (float(qqq.iloc[-1]) / float(qqq.tail(50).mean()) - 1) * 100 if len(qqq) >= 50 else None
    spy_realized_vol = float(spy.pct_change().tail(20).std() * 252**0.5) if len(spy) >= 21 else None
    if len(spy) >= 200:
        spy_price = float(spy.iloc[-1])
        spy_vs_200 = (spy_price / float(spy.tail(200).mean()) - 1) * 100
        spy_vs_50 = (spy_price / float(spy.tail(50).mean()) - 1) * 100
        vix = float(vix_s.iloc[-1]) if not vix_s.empty else None
        # Continuous volatility targeting: exposure scales smoothly with
        # trailing 20-day realized SPY vol (15% target), no VIX cliffs.
        vol_exposure = cap(0.15 / spy_realized_vol, 0.25, 1.0) if spy_realized_vol else 1.0
        trend_exposure = cap(0.65 + spy_vs_200 / 20, 0.35, 1.0)
        exposure = round(cap(vol_exposure * trend_exposure, 0.2, 1.0), 3)
        regime_name = "Risk-On" if exposure >= 0.85 else ("Choppy" if exposure >= 0.55 else "Defensive")
        risk_mult = round(cap(1 / exposure, 1.0, 2.5), 2)
    else:
        spy_vs_200 = spy_vs_50 = vix = None
        spy_price = float(spy.iloc[-1]) if not spy.empty else None
        regime_name, risk_mult, exposure = "Unknown", 1.0, 1.0
    regime = {"name": regime_name, "risk_mult": risk_mult, "vix": vix, "exposure": exposure,
              "spy_realized_vol": spy_realized_vol,
              "spy_vs_200": spy_vs_200, "spy_vs_50": spy_vs_50, "qqq_vs_50": qqq_vs_50, "spy_r3": spy_r3,
              "spy_price": spy_price}

    spy_ret = spy.pct_change()
    # --- Sector ETF 3-month returns (for residual momentum) ---
    sector_r3 = {etf: ret_n(series_from("Close", etf), 63) for etf in set(SECTOR_ETF.values())}

    rows, failed = [], 0
    for t in tickers:
        p = series_from("Close", t)
        if p.empty:
            failed += 1
            continue
        if len(p) < 200:
            continue
        price = float(p.iloc[-1])
        ma20 = float(p.tail(20).mean())
        ma50 = float(p.tail(50).mean())
        ma200 = float(p.tail(200).mean())
        vs20 = (price / ma20 - 1) * 100
        vs50 = (price / ma50 - 1) * 100
        r1, r3, r6 = (price / float(p.iloc[-(n + 1)]) - 1 for n in (21, 63, 126))
        delta = p.diff()
        gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]
        loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]
        rsi = float(100 - 100 / (1 + gain / loss) if loss != 0 else 100)
        daily_ret = p.pct_change()
        vol = float(daily_ret.std() * 252**0.5)
        def sigma(n):
            v = float(daily_ret.tail(n).std() * 252**0.5)
            return v if pd.notna(v) and v > 0.05 else max(vol, 0.05)
        def info_ratio(ret, n):
            return ret / (sigma(n) * (n / 252) ** 0.5)   # return per unit horizon vol
        f_mom = 0.25 * info_ratio(r1, 21) + 0.35 * info_ratio(r3, 63) + 0.40 * info_ratio(r6, 126)

        vols = series_from("Volume", t)
        avg_vol = vols.tail(30).mean() if not vols.empty else float("nan")
        # 5-day average vs the 20 days before it: a single half-day session
        # (Christmas Eve, partial intraday bar) can't tank the whole column
        prior20_vol = vols.iloc[-25:-5].mean() if len(vols) >= 25 else float("nan")
        vol_ratio = float(vols.tail(5).mean() / prior20_vol) if len(vols) >= 25 and prior20_vol else float("nan")
        avg_dollar_vol_m = price * float(avg_vol) / 1e6 if pd.notna(avg_vol) else 0.0

        highs, lows = series_from("High", t), series_from("Low", t)
        high52 = float(highs.tail(252).max()) if not highs.empty else price
        # Adjusted close can sit above the adjusted intraday high (DPZ case):
        # distance from the high can never be positive
        from52 = min((price / max(high52, price) - 1) * 100, 0.0) if high52 else 0.0
        try:
            ohlc = pd.DataFrame({"High": highs, "Low": lows, "Close": p}).dropna().tail(60)
            prev_close = ohlc["Close"].shift(1)
            true_range = pd.concat([ohlc["High"] - ohlc["Low"],
                                    (ohlc["High"] - prev_close).abs(),
                                    (ohlc["Low"] - prev_close).abs()], axis=1).max(axis=1)
            atr = float(true_range.ewm(alpha=1/14, adjust=False).mean().iloc[-1])
        except Exception:
            atr = float("nan")
        atr_pct = atr / price * 100 if pd.notna(atr) and price else float("nan")

        sector = sectors.get(t, "")
        etf = SECTOR_ETF.get(sector, "SPY")
        sec_r3 = sector_r3.get(etf, spy_r3)
        resid = r3 - sec_r3          # idiosyncratic momentum: stock minus its sector
        f_idio = resid / (sigma(63) * (63 / 252) ** 0.5)
        trend_ir = (price / ma50 - 1) / (max(vol, 0.05) * (50 / 252) ** 0.5)
        f_trend = (trend_ir - 1.5 * vol - max(rsi - 70, 0) / 50
                   + (0.3 if ma50 > ma200 else -0.3) + (0.2 if price > ma50 else -0.2))
        pair = pd.concat([daily_ret.tail(126), spy_ret], axis=1).dropna()
        beta = float(pair.iloc[:, 0].cov(pair.iloc[:, 1]) / pair.iloc[:, 1].var()) if len(pair) > 60 and pair.iloc[:, 1].var() > 0 else float("nan")
        rows.append({"Ticker": t, "Company": names.get(t, ""), "Sector": sector,
                     "SectorETF": etf, "Sector3M %": round(sec_r3 * 100, 1),
                     "VsSector3M %": round(resid * 100, 1),
                     "Setup": setup_tag(rsi, vs20, from52, price > ma50, ma50 > ma200), "Beta": round(beta, 2) if pd.notna(beta) else float("nan"),
                     "Price": round(price, 2), "1M %": round(r1 * 100, 1), "3M %": round(r3 * 100, 1),
                     "6M %": round(r6 * 100, 1), "RSI": round(rsi, 1), "Volatility": round(vol * 100, 1),
                     "Vs20MA %": round(vs20, 1), "Vs50MA %": round(vs50, 1),
                     "From52WHigh %": round(from52, 1),
                     "AvgVolume": 0 if pd.isna(avg_vol) else int(avg_vol),
                     "AvgDollarVolM": round(avg_dollar_vol_m, 1),
                     "VolRatio": round(vol_ratio, 2) if pd.notna(vol_ratio) else float("nan"),
                     "ATRdollars": round(atr, 2) if pd.notna(atr) else float("nan"),
                     "ATRpct": round(atr_pct, 1) if pd.notna(atr_pct) else float("nan"),
                     "ATRstopPct": round(2 * atr_pct, 1) if pd.notna(atr_pct) else float("nan"),
                     "StopPrice": round(price - 2 * atr, 2) if pd.notna(atr) else float("nan"),
                     "Above200": price > ma200, "Above50": price > ma50, "MA50above200": ma50 > ma200,
                     "_r1": r1, "_r3": r3, "_r6": r6, "_vol": vol, "_resid": resid,
                     # fixed screen score (no sliders) so the earnings candidate list is stable
                     "_f_mom": f_mom, "_f_idio": f_idio, "_f_trend": f_trend,
                     "_screen": f_mom + 0.5 * f_idio})
    try:
        closes = raw["Close"][[t for t in tickers if t in raw["Close"]]]
        regime["_corr"] = closes.pct_change().tail(126).corr()
    except Exception:
        regime["_corr"] = None
    return pd.DataFrame(rows), fetched_at, failed, used_fallback, regime

# ---------- Earnings feed: bulk sources, not 150 Yahoo .info calls ----------
# Yahoo's .info earnings fields (earningsQuarterlyGrowth, earningsTimestamp)
# now come back empty, and firing 150 parallel .info requests invites 401/429s.
# So: EPS growth from SEC EDGAR bulk frames (~12 requests total, official, no key),
# next earnings date + P/E from ONE TradingView scanner POST for the whole batch,
# and Yahoo only as a gap-filler for the few names those two miss.

def _eps_growth(current, prior):
    """YoY EPS growth with a denominator floor, so a prior EPS near zero or
    negative (turnarounds) doesn't produce a meaningless +900%."""
    return (current - prior) / max(abs(prior), 0.10)

def _sec_headers():
    try:
        ua = st.secrets.get("SEC_USER_AGENT")
    except Exception:
        ua = None
    if not ua:
        ua = "StockRanker educational research contact@example.com"
    return {"User-Agent": ua, "Accept-Encoding": "gzip, deflate", "Host": "www.sec.gov"}

def _sec_eps_growth(tickers):
    """Latest quarterly diluted EPS vs same quarter a year ago, from SEC frames.
    Returns ({ticker: (growth_decimal, source_label)}, [errors])."""
    headers = _sec_headers()
    session = requests.Session()
    try:
        resp = session.get("https://www.sec.gov/files/company_tickers.json", headers=headers, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as e:
        return {}, [f"SEC ticker map failed: {e}"]
    cik_by_ticker = {}
    for row in payload.values():
        t, cik = str(row.get("ticker", "")).upper(), row.get("cik_str")
        if t and cik is not None:
            for variant in (t, t.replace("-", "."), t.replace(".", "-")):
                cik_by_ticker[variant] = int(cik)

    today = datetime.now(ET).date()
    quarters, y, q = [], today.year, (today.month - 1) // 3 + 1
    for _ in range(5):                       # current quarter back 4 more
        quarters.append((y, q))
        q -= 1
        if q == 0:
            y, q = y - 1, 4
    frame_keys = list(dict.fromkeys(quarters + [(yy - 1, qq) for yy, qq in quarters]))
    data_headers = dict(headers, Host="data.sec.gov")

    def fetch_frame(args):
        concept, yy, qq = args
        url = f"https://data.sec.gov/api/xbrl/frames/us-gaap/{concept}/USD-per-shares/CY{yy}Q{qq}.json"
        try:
            r = session.get(url, headers=data_headers, timeout=25)
            if r.status_code == 404:         # quarter not filed yet
                return concept, yy, qq, {}, None
            r.raise_for_status()
            values = {int(d["cik"]): (float(d["val"]), d.get("filed")) for d in r.json().get("data", [])
                      if d.get("cik") is not None and d.get("val") is not None}
            return concept, yy, qq, values, None
        except Exception as e:
            return concept, yy, qq, {}, f"SEC frame CY{yy}Q{qq}: {e}"

    def load_frames(concept):
        frames, errs = {}, []
        with ThreadPoolExecutor(max_workers=4) as ex:   # SEC fair access: <=10 req/sec
            for _, yy, qq, values, err in ex.map(fetch_frame, [(concept, yy, qq) for yy, qq in frame_keys]):
                frames[(yy, qq)] = values
                if err:
                    errs.append(err)
        return frames, errs

    def extract(frames, wanted):
        out = {}
        for t in wanted:
            cik = cik_by_ticker.get(t.upper()) or cik_by_ticker.get(t.upper().replace("-", "."))
            if not cik:
                continue
            for yy, qq in quarters:          # most recent quarter with a year-ago match
                cur_pair = frames.get((yy, qq), {}).get(cik)
                prior_pair = frames.get((yy - 1, qq), {}).get(cik)
                if cur_pair is not None and prior_pair is not None:
                    cur, filed = cur_pair if isinstance(cur_pair, tuple) else (cur_pair, None)
                    prior = prior_pair[0] if isinstance(prior_pair, tuple) else prior_pair
                    # Point-in-time: growth only exists from the filing date
                    out[t] = (_eps_growth(cur, prior),
                              f"SEC diluted EPS CY{yy}Q{qq}" + (f" filed {filed}" if filed else ""),
                              filed)
                    break
        return out

    frames, errors = load_frames("EarningsPerShareDiluted")
    growth = extract(frames, tickers)
    missing = [t for t in tickers if t not in growth]
    if len(missing) > 5:                     # some filers only tag basic-and-diluted combined
        basic_frames, basic_errors = load_frames("EarningsPerShareBasicAndDiluted")
        for key, values in basic_frames.items():
            for cik, val in values.items():
                frames.setdefault(key, {}).setdefault(cik, val)
        errors += basic_errors
        growth.update(extract(frames, missing))
    return growth, errors

def _tv_earnings(tickers):
    """One TradingView scanner POST for the whole batch: next earnings date,
    trailing/forward P/E, and TTM EPS change as a growth fallback."""
    columns = ["name", "earnings_release_next_date", "earnings_release_date",
               "price_earnings_ttm", "price_earnings_forward_fy", "eps_change_ttm",
               "close", "earnings_per_share_diluted_ttm", "earnings_per_share_forecast_next_fy"]
    base_columns = columns[:6]   # fallback if an extended field name is rejected
    tv_to_orig = {t.replace("-", "."): t for t in tickers}   # BRK-B -> BRK.B on TradingView
    headers = {"Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
               "Origin": "https://www.tradingview.com", "Referer": "https://www.tradingview.com/"}
    def scan(cols):
        rows_all, tv_list = [], list(tv_to_orig)
        for i in range(0, len(tv_list), 100):   # chunk: 3 exchanges x 100 < range cap
            symbols = [f"{ex}:{tv}" for tv in tv_list[i:i + 100] for ex in ("NASDAQ", "NYSE", "AMEX")]
            body = {"symbols": {"tickers": symbols, "query": {"types": []}},
                    "columns": cols, "range": [0, 1000]}
            resp = requests.post("https://scanner.tradingview.com/america/scan",
                                 json=body, headers=headers, timeout=25)
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            rows_all += resp.json().get("data", [])
        return rows_all
    try:
        rows = scan(columns)
    except Exception:
        try:
            rows, columns = scan(base_columns), base_columns   # dates still work without P/E fields
        except Exception as e:
            return {}, [f"TradingView scanner failed: {e}"]

    today = datetime.now(ET).date()
    out = {}
    for row in rows:
        d = row.get("d") or []
        if len(d) < len(columns):
            continue
        name = str(d[0] or row.get("s", "").split(":")[-1]).upper()
        orig = tv_to_orig.get(name)
        if not orig or orig in out:
            continue
        def num(x):
            """TradingView sometimes returns numbers as strings; coerce both."""
            if isinstance(x, bool) or x is None:
                return float("nan")
            try:
                return float(str(x).replace(",", "").replace("%", "").strip())
            except (TypeError, ValueError):
                return float("nan")
        next_date, ts = None, num(d[1])
        if pd.notna(ts) and ts > 0:
            try:
                nd = datetime.fromtimestamp(float(ts), tz=ET).date()
                if today - timedelta(days=3) <= nd <= today + timedelta(days=200):
                    next_date = nd.isoformat()
            except Exception:
                pass
        def pos(x):
            v = num(x)
            return v if pd.notna(v) and 0 < v < 1000 else float("nan")
        eps_change = num(d[5]) / 100 if pd.notna(num(d[5])) else float("nan")
        trailing_pe, forward_pe = pos(d[3]), pos(d[4])
        if len(d) >= 9:
            # Direct P/E fields sometimes come back empty; derive them from
            # close / EPS instead (the compression ratio is what the score uses)
            close, eps_ttm, eps_fwd = num(d[6]), num(d[7]), num(d[8])
            if pd.isna(trailing_pe) and pd.notna(close) and pd.notna(eps_ttm) and eps_ttm > 0:
                trailing_pe = pos(close / eps_ttm)
            if pd.isna(forward_pe) and pd.notna(close) and pd.notna(eps_fwd) and eps_fwd > 0:
                forward_pe = pos(close / eps_fwd)
        last_date, lts = None, num(d[2])
        if pd.notna(lts) and lts > 0:
            try:
                ld = datetime.fromtimestamp(float(lts), tz=ET).date()
                if today - timedelta(days=120) <= ld <= today:
                    last_date = ld.isoformat()
            except Exception:
                pass
        out[orig] = {"NextEarnings": next_date, "LastEarnings": last_date,
                     "TrailingPE": trailing_pe,
                     "ForwardPE": forward_pe, "TvEpsChange": eps_change}
    return out, []

def _yahoo_eps_growth(ticker):
    """Gap-filler: diluted EPS YoY from Yahoo's quarterly income statement."""
    try:
        stmt = yf.Ticker(ticker).quarterly_income_stmt
        if stmt is None or stmt.empty:
            return None
        label = next((i for i in stmt.index
                      if "diluted" in str(i).lower() and "eps" in str(i).lower()), None)
        if label is None:
            return None
        pairs = []
        for col, val in zip(stmt.columns, stmt.loc[label].tolist()):
            if isinstance(val, (int, float)) and pd.notna(val):
                pairs.append((pd.to_datetime(col, errors="coerce"), float(val)))
        pairs = sorted([p for p in pairs if pd.notna(p[0])], reverse=True)
        if len(pairs) < 5:
            return None
        return _eps_growth(pairs[0][1], pairs[4][1])
    except Exception:
        return None

def _yahoo_next_earnings_date(ticker):
    """Gap-filler: next earnings date from Yahoo's calendar."""
    try:
        cal = yf.Ticker(ticker).calendar
        dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if not dates:
            return None
        first = dates[0] if isinstance(dates, (list, tuple)) else dates
        if isinstance(first, datetime):
            return first.date().isoformat()
        if isinstance(first, date):
            return first.isoformat()
        if isinstance(first, (int, float)):
            return datetime.fromtimestamp(float(first), tz=ET).date().isoformat()
        return str(first)[:10]
    except Exception:
        return None

def _yahoo_eps_revisions(ticker):
    """Forward EPS estimate revisions: current consensus vs 30/90 days ago
    for next quarter and next year (Yahoo eps_trend). Returns decimal or None."""
    try:
        tk = yf.Ticker(ticker)
        trend = getattr(tk, "eps_trend", None)
        if trend is None or (hasattr(trend, "empty") and trend.empty):
            trend = getattr(tk, "earnings_trend", None)
        if trend is None or trend.empty:
            return None
        cols = {str(c).lower().replace(" ", "").replace("_", ""): c for c in trend.columns}
        cur_c = cols.get("current")
        if cur_c is None:
            return None
        revs = []
        for idx, row in trend.iterrows():
            if str(idx).strip() not in ("+1q", "+1y", "1q", "1y", "Next Qtr", "Next Year"):
                continue
            cur = row.get(cur_c)
            if not isinstance(cur, (int, float)) or pd.isna(cur):
                continue
            for key, weight in (("30daysago", 0.6), ("90daysago", 0.4)):
                old = row.get(cols.get(key)) if cols.get(key) is not None else None
                if isinstance(old, (int, float)) and pd.notna(old) and abs(old) > 0.05:
                    revs.append((cap((cur - old) / abs(old), -0.3, 0.3), weight))
        if not revs:
            return None
        return sum(v * w for v, w in revs) / sum(w for _, w in revs)
    except Exception:
        return None

def _pead_scores(last_dates):
    """Post-earnings drift: gap on the report session + whether price held
    above the post-earnings VWAP over the next 10 sessions. {ticker: decimal}"""
    today = datetime.now(ET).date()
    wanted = {t: d for t, d in last_dates.items()
              if d and 2 <= (today - date.fromisoformat(d[:10])).days <= 75}
    if not wanted:
        return {}
    try:
        raw = yf.download(sorted(wanted), period="6mo", auto_adjust=False,
                          progress=False, threads=True)
    except Exception:
        return {}
    if raw is None or raw.empty:
        return {}
    out = {}
    for t, dstr in wanted.items():
        try:
            def col(field):
                frame = raw[field]
                series = frame[t] if isinstance(frame, pd.DataFrame) and t in frame else frame
                if isinstance(series, pd.DataFrame):
                    series = series.iloc[:, 0]
                series = series.dropna()
                idx = pd.to_datetime(series.index)
                if getattr(idx, "tz", None) is not None:
                    idx = idx.tz_localize(None)
                series.index = idx
                return series
            o, h, l, c, v = col("Open"), col("High"), col("Low"), col("Close"), col("Volume")
            earn = pd.Timestamp(dstr[:10])
            pos = c.index.searchsorted(earn)
            if pos < 1 or pos >= len(c):
                continue
            gap_here = float(o.iloc[pos] / c.iloc[pos - 1] - 1)
            if pos + 1 < len(c):
                gap_next = float(o.iloc[pos + 1] / c.iloc[pos] - 1)
                if abs(gap_next) > abs(gap_here) * 1.5:
                    pos, gap_here = pos + 1, gap_next
            end = min(pos + 10, len(c))
            typical = (h.iloc[pos:end] + l.iloc[pos:end] + c.iloc[pos:end]) / 3
            vols = v.iloc[pos:end]
            vwap = float((typical * vols).sum() / vols.sum()) if vols.sum() > 0 else float(c.iloc[pos])
            hold = float(c.iloc[end - 1] / vwap - 1) if vwap > 0 else 0.0
            age = (today - date.fromisoformat(dstr[:10])).days
            decay = max(0.0, 1 - age / 90)
            out[t] = (cap(gap_here, -0.12, 0.12) + cap(hold, -0.12, 0.12)) * decay
        except Exception:
            continue
    return out

@st.cache_data(ttl=3600, show_spinner=False)   # 1h: a failed feed shouldn't stay cached all day
def get_earnings_batch(tickers, revision_tickers=()):
    """Earnings factor inputs: trailing EPS growth + forward estimate
    revisions + PEAD + forward P/E compression. Missing pieces are neutral,
    never a bonus. Returns (results, feed_status)."""
    sec_growth, errors = _sec_eps_growth(tickers)
    tv, tv_errors = _tv_earnings(tickers)
    errors += tv_errors

    results = {}
    for t in tickers:
        growth, source, filed = float("nan"), "", None
        if t in sec_growth:
            growth, source, filed = sec_growth[t]
        elif t in tv and pd.notna(tv[t]["TvEpsChange"]):
            growth, source = tv[t]["TvEpsChange"], "TradingView TTM EPS change"
        results[t] = {"EarnGrowthPct": round(cap(growth, -1, 3) * 100, 1) if pd.notna(growth) else float("nan"),  # display cap; score caps at +/-50%
                      "EarnSource": source,
                      "ForwardPE": round(tv[t]["ForwardPE"], 1) if t in tv and pd.notna(tv[t]["ForwardPE"]) else float("nan"),
                      "TrailingPE": round(tv[t]["TrailingPE"], 1) if t in tv and pd.notna(tv[t]["TrailingPE"]) else float("nan"),
                      "NextEarnings": tv[t]["NextEarnings"] if t in tv else None,
                      "LastEarnings": tv[t].get("LastEarnings") if t in tv else None,
                      "EarnFiledDate": filed, "EpsRevPct": float("nan"),
                      "PeadPct": float("nan"), "_earn_factor": float("nan"),
                      "_earn_pts_raw": 0.0, "EarningsChecked": True,
                      "_growth": growth, "_revision": float("nan"), "_pead": float("nan")}

    missing_growth = [t for t in tickers if pd.isna(results[t]["_growth"])]
    if missing_growth:
        with ThreadPoolExecutor(max_workers=3) as ex:
            for t, growth in zip(missing_growth, ex.map(_yahoo_eps_growth, missing_growth)):
                if growth is not None and pd.notna(growth):
                    results[t]["_growth"] = growth
                    results[t]["EarnGrowthPct"] = round(cap(growth, -1, 3) * 100, 1)
                    results[t]["EarnSource"] = "Yahoo diluted EPS"

    missing_date = [t for t in tickers if not results[t]["NextEarnings"]]
    if missing_date:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for t, next_date in zip(missing_date, ex.map(_yahoo_next_earnings_date, missing_date)):
                if next_date:
                    results[t]["NextEarnings"] = next_date

    rev_list = [t for t in revision_tickers if t in results] or list(tickers)[:200]
    with ThreadPoolExecutor(max_workers=4) as ex:
        for t, revision in zip(rev_list, ex.map(_yahoo_eps_revisions, rev_list)):
            if revision is not None and pd.notna(revision):
                results[t]["_revision"] = revision
                results[t]["EpsRevPct"] = round(revision * 100, 1)
    pead = _pead_scores({t: results[t]["LastEarnings"] for t in tickers})
    for t, val in pead.items():
        results[t]["_pead"] = val
        results[t]["PeadPct"] = round(val * 100, 1)

    for t in tickers:
        growth = results[t].pop("_growth")
        revision = results[t].pop("_revision")
        drift = results[t].pop("_pead")
        parts, weights = [], []
        if pd.notna(growth):
            parts.append(cap(growth, -0.5, 0.5)); weights.append(0.40)
        if pd.notna(revision):
            parts.append(cap(revision, -0.2, 0.2) * 2.5); weights.append(0.35)
        if pd.notna(drift):
            parts.append(cap(drift, -0.24, 0.24) * 2); weights.append(0.15)
        fwd, trail = results[t]["ForwardPE"], results[t]["TrailingPE"]
        if pd.notna(fwd) and pd.notna(trail) and fwd > 0 and trail > 0:
            parts.append(cap(trail / fwd - 1, -0.2, 0.4)); weights.append(0.10)
        if parts:
            results[t]["_earn_factor"] = sum(v * w for v, w in zip(parts, weights)) / sum(weights)
            results[t]["_earn_pts_raw"] = round(results[t]["_earn_factor"] * 40, 1)

    feed = {"total": len(tickers),
            "growth_n": sum(1 for t in tickers if pd.notna(results[t]["EarnGrowthPct"])),
            "date_n": sum(1 for t in tickers if results[t]["NextEarnings"]),
            "pe_n": sum(1 for t in tickers if pd.notna(results[t]["ForwardPE"])),
            "rev_n": sum(1 for t in tickers if pd.notna(results[t]["EpsRevPct"])), "rev_checked": len(rev_list),
            "pead_n": sum(1 for t in tickers if pd.notna(results[t]["PeadPct"])),
            "sources": dict(Counter(results[t]["EarnSource"].split(" CY")[0]
                                    for t in tickers if results[t]["EarnSource"])),
            "errors": list(dict.fromkeys(errors))[:4]}
    return results, feed

@st.cache_data(ttl=21600, show_spinner=False)
def get_earnings_detail(ticker):
    """Actual last earnings surprise + next earnings date, for one stock only."""
    out = {}
    try:
        ed = yf.Ticker(ticker).earnings_dates
        if ed is None or ed.empty:
            raise ValueError("no earnings_dates")
        ed = ed.copy()
        idx = pd.to_datetime(ed.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        ed.index = idx
        now = pd.Timestamp(datetime.now(ET).replace(tzinfo=None))
        if "Reported EPS" in ed.columns:
            reported = ed[ed["Reported EPS"].notna() & (ed.index <= now)].sort_index()
            if not reported.empty:
                out["last_date"] = reported.index[-1].date().isoformat()
                surprise = reported.iloc[-1].get("Surprise(%)")
                if pd.notna(surprise):
                    out["surprise_pct"] = round(float(surprise), 1)
        future = ed[ed.index > now].sort_index()
        if not future.empty:
            out["next_date"] = future.index[0].date().isoformat()
    except Exception:
        pass
    if "surprise_pct" not in out:      # fallback: earnings_history surprise
        try:
            hist = yf.Ticker(ticker).earnings_history
            if hist is not None and not hist.empty and "surprisePercent" in hist.columns:
                vals = hist["surprisePercent"].dropna()
                if not vals.empty:
                    out["surprise_pct"] = round(float(vals.iloc[-1]) * 100, 1)
                    out["last_date"] = pd.to_datetime(vals.index[-1]).date().isoformat()
        except Exception:
            pass
    if "next_date" not in out:
        next_date = _yahoo_next_earnings_date(ticker)
        if next_date:
            out["next_date"] = next_date
    return out

@st.cache_data(ttl=3600, show_spinner=False)
def validate_snapshots(file_bytes):
    """Score an uploaded snapshot log: 2/4/6-week forward returns and
    worst close-to-entry drawdown inside the first 6 weeks."""
    try:
        snap = pd.read_csv(StringIO(file_bytes.decode("utf-8", errors="ignore")))
    except Exception:
        return pd.DataFrame(), "Could not read that CSV."
    if not {"SnapshotDate", "Ticker"}.issubset(snap.columns):
        return pd.DataFrame(), "CSV needs at least SnapshotDate and Ticker columns (use the snapshot download format)."
    snap = snap.head(5000).copy()   # 21 rows/week adds up fast
    snap["SnapshotDate"] = pd.to_datetime(snap["SnapshotDate"], errors="coerce")
    snap = snap.dropna(subset=["SnapshotDate"])
    _dedupe_cols = [c for c in ["SnapshotDate", "Group", "Ticker"] if c in snap.columns]
    snap = snap.drop_duplicates(subset=_dedupe_cols, keep="first")   # same Sunday logged twice counts once
    if snap.empty:
        return pd.DataFrame(), "No valid SnapshotDate rows found."
    if "EntryPrice" not in snap.columns:
        snap["EntryPrice"] = float("nan")
    snap["Ticker"] = snap["Ticker"].astype(str).str.strip().str.upper()
    if "Group" not in snap.columns:
        snap["Group"] = "Top10"   # old snapshot CSVs were top picks only
    snap["Group"] = snap["Group"].fillna("Top10").astype(str).str.strip().replace("", "Top10")
    today = datetime.now(ET).date()
    start = (snap["SnapshotDate"].min().date() - timedelta(days=7)).isoformat()
    if "SectorETF" not in snap.columns:
        snap["SectorETF"] = "SPY"
    extra = ["SPY"] + sorted(set(snap.SectorETF.dropna().astype(str)))
    raw = yf.download(sorted(set(snap.Ticker.unique().tolist()) | set(extra)), start=start,
                      end=(today + timedelta(days=1)).isoformat(),
                      auto_adjust=True, progress=False, threads=True)
    if raw.empty:
        return pd.DataFrame(), "Could not download prices for those tickers."

    def close_series(t):
        try:
            close = raw["Close"]
            series = close[t] if isinstance(close, pd.DataFrame) and t in close else close
            if isinstance(series, pd.DataFrame):
                series = series.iloc[:, 0]
            series = series.dropna()
            idx = pd.to_datetime(series.index)
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_localize(None)
            series.index = idx
            return series
        except Exception:
            return pd.Series(dtype=float)

    rows = []
    for _, r in snap.iterrows():
        entry_date = r["SnapshotDate"].date()
        series = close_series(r["Ticker"])
        if series.empty:
            continue
        entry = r["EntryPrice"]
        if pd.isna(entry):
            after = series[series.index >= pd.Timestamp(entry_date)]
            if after.empty:
                continue
            entry = float(after.iloc[0])
        entry = float(entry)

        def forward_return(days, srs=None, base=None):
            srs = series if srs is None else srs
            target = entry_date + timedelta(days=days)
            if target > today or srs.empty:
                return float("nan")
            if base is None:
                at_entry = srs[srs.index >= pd.Timestamp(entry_date)]
                if at_entry.empty:
                    return float("nan")
                base = float(at_entry.iloc[0])
            after = srs[srs.index >= pd.Timestamp(target)]
            if after.empty or after.index[0].date() > target + timedelta(days=7):
                return float("nan")
            return round((float(after.iloc[0]) / base - 1) * 100, 1)
        # Attribution at 4w: market (SPY) + sector excess + stock-specific
        ret4 = forward_return(28, base=entry)
        mkt4 = forward_return(28, close_series("SPY"))
        sec4 = forward_return(28, close_series(str(r["SectorETF"])))
        sector_excess = round(sec4 - mkt4, 1) if pd.notna(sec4) and pd.notna(mkt4) else float("nan")
        specific = round(ret4 - sec4, 1) if pd.notna(ret4) and pd.notna(sec4) else float("nan")

        window = series[(series.index >= pd.Timestamp(entry_date)) &
                        (series.index <= pd.Timestamp(min(today, entry_date + timedelta(days=42))))]
        rows.append({
            "Snapshot": entry_date.isoformat(), "Group": r["Group"], "Ticker": r["Ticker"],
            "Entry $": round(entry, 2),
            "Now %": round((float(series.iloc[-1]) / entry - 1) * 100, 1),
            "Return 2w %": forward_return(14), "Return 4w %": forward_return(28),
            "Return 6w %": forward_return(42),
            "Market 4w %": mkt4, "Sector excess 4w %": sector_excess,
            "Stock-specific 4w %": specific,
            "MaxDD 6w %": round((float(window.min()) / entry - 1) * 100, 1) if not window.empty else float("nan"),
        })
    if not rows:
        return pd.DataFrame(), "No rows could be priced. Check the tickers and dates."
    return pd.DataFrame(rows), ""

@st.cache_data(ttl=3600, show_spinner=False)
def get_hist(ticker):
    return yf.Ticker(ticker).history(period="6mo")



# ---------- Point-in-time S&P 500 membership (Wikipedia) ----------
# Paste location: right before _backtest_data(). Nothing in live scoring changes.

def _clean_tickers(cell):
    """Messy Wikipedia cell -> list of Yahoo-format tickers. Handles multiple
    tickers in one cell, footnotes like [1], blanks and NaN."""
    if cell is None or (isinstance(cell, float) and pd.isna(cell)):
        return []
    text = re.sub(r"\[[^\]]*\]", " ", str(cell))          # strip footnotes
    found = re.findall(r"\b[A-Z][A-Z0-9]{0,5}(?:[.\-][A-Z])?\b", text.upper())
    bad = {"NYSE", "NASDAQ", "AMEX", "SEC", "INC", "CORP", "LTD", "PLC", "ETF"}
    return [t.replace(".", "-") for t in dict.fromkeys(found) if t not in bad]


@st.cache_data(ttl=86400, show_spinner=False)
def get_membership_history():
    """Scrape current constituents + selected changes from Wikipedia, cached a
    day. Tables found by column names, not position, so table order can change.
    Returns dict; on failure error is set and caller falls back to today's list."""
    out = {"today": [], "names": {}, "sectors": {}, "changes": pd.DataFrame(),
           "bad_rows": 0, "error": ""}
    try:
        h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
        r = None
        for attempt in range(2):
            r = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                             headers=h, timeout=20)
            if r.status_code == 200:
                break
        r.raise_for_status()
        tables = pd.read_html(StringIO(r.text))
        current = changes_raw = None
        for t in tables:
            cols = [" ".join(str(c) for c in col).lower() if isinstance(col, tuple)
                    else str(col).lower() for col in t.columns]
            if current is None and any("symbol" in c for c in cols):
                current = t
            elif changes_raw is None and any("added" in c for c in cols) and any("removed" in c for c in cols):
                changes_raw = t
        if current is None:
            raise ValueError("constituents table not found")
        sym_col = next(c for c in current.columns if "symbol" in str(c).lower())
        sec_col = next((c for c in current.columns if "security" in str(c).lower()), None)
        gics_col = next((c for c in current.columns if "gics sector" in str(c).lower()), None)
        for _, row in current.iterrows():
            ticks = _clean_tickers(row[sym_col])
            if not ticks:
                continue
            t = ticks[0]
            out["today"].append(t)
            if sec_col is not None:
                out["names"][t] = str(row[sec_col])
            if gics_col is not None:
                out["sectors"][t] = str(row[gics_col])
        if changes_raw is None:
            raise ValueError("changes table not found")
        # Flatten multi-level columns: ("Added", "Ticker") -> "added ticker"
        flat = {}
        for col in changes_raw.columns:
            flat[col] = (" ".join(str(c) for c in col) if isinstance(col, tuple)
                         else str(col)).lower()
        def find_col(*words):
            return next((c for c, name in flat.items()
                         if all(w in name for w in words)), None)
        date_c = find_col("date")
        add_t, add_n = find_col("added", "ticker"), find_col("added", "security")
        rem_t, rem_n = find_col("removed", "ticker"), find_col("removed", "security")
        reason_c = find_col("reason")
        rows = []
        for _, row in changes_raw.iterrows():
            when = pd.to_datetime(row[date_c], errors="coerce") if date_c is not None else pd.NaT
            added = _clean_tickers(row[add_t]) if add_t is not None else []
            removed = _clean_tickers(row[rem_t]) if rem_t is not None else []
            if pd.isna(when) or (not added and not removed):
                out["bad_rows"] += 1
                continue
            add_name = str(row[add_n]) if add_n is not None and pd.notna(row[add_n]) else ""
            rem_name = str(row[rem_n]) if rem_n is not None and pd.notna(row[rem_n]) else ""
            # Rename/share-class guess: very similar company names. Still
            # processed normally, just flagged for the debug table.
            toks = lambda x: set(re.findall(r"[a-z]+", x.lower())) - {"inc", "corp", "company", "ltd", "plc", "the"}
            a_toks, r_toks = toks(add_name), toks(rem_name)
            rename_like = bool(a_toks and r_toks and
                               len(a_toks & r_toks) / max(len(a_toks | r_toks), 1) >= 0.5)
            rows.append({"Date": when, "Added": ",".join(added), "Removed": ",".join(removed),
                         "AddedName": add_name, "RemovedName": rem_name,
                         "Reason": str(row[reason_c]) if reason_c is not None and pd.notna(row[reason_c]) else "",
                         "RenameLike": rename_like})
            for t in added:
                out["names"].setdefault(t, add_name)
            for t in removed:
                out["names"].setdefault(t, rem_name)
        out["changes"] = (pd.DataFrame(rows).sort_values("Date", ascending=False)
                          .reset_index(drop=True))
    except Exception as e:
        out["error"] = str(e)
    return out


def get_members_on(on_date, history=None):
    """Members on a past date: start from today, undo every change after that
    date (remove the Added ticker, add back the Removed ticker)."""
    history = history or get_membership_history()
    members = set(history["today"])
    changes = history["changes"]
    if changes is None or changes.empty:
        return members
    on_date = pd.Timestamp(on_date)
    for _, ch in changes[changes.Date > on_date].iterrows():
        for t in str(ch.Added).split(","):
            members.discard(t)
        for t in str(ch.Removed).split(","):
            if t:
                members.add(t)
    return members


@st.cache_data(ttl=86400, show_spinner=False)
def _backtest_data(point_in_time=True):
    """Download once, cache a day. auto_adjust=True = dividends/splits in prices.
    Missing tickers just become empty columns and get excluded, never filled
    with future prices."""
    tickers, names, sectors, _ = get_tickers()
    history = get_membership_history() if point_in_time else None
    pit_ok = bool(history and not history["error"] and history["today"]
                  and not history["changes"].empty)
    if pit_ok:
        # UNION of everyone who was ever a member in the backtest window:
        # today's list plus both sides of every change since 2014.
        union = set(history["today"])
        recent = history["changes"][history["changes"].Date >= "2014-01-01"]
        for cell in pd.concat([recent.Added, recent.Removed]):
            union.update(t for t in str(cell).split(",") if t)
        tickers = sorted(union)
        names = {**history["names"], **names}
        sectors = {**history["sectors"], **sectors}
    etfs = list(dict.fromkeys(SECTOR_ETF.values()))
    raw = yf.download(list(dict.fromkeys(tickers + ["SPY"] + etfs)),
                      start="2014-01-01", auto_adjust=True,
                      progress=False, threads=True)
    if raw is None or raw.empty:
        return None
    close, volume = raw["Close"], raw["Volume"]
    cols = [t for t in tickers if t in close and close[t].notna().sum() > 60]  # delisted names may be short
    spy = close["SPY"].dropna()
    px = close[cols].reindex(spy.index)          # NaN stays NaN: no forward-fill
    vol = volume[cols].reindex(spy.index)
    daily = px.pct_change(fill_method=None)

    def ir(n):  # volatility-adjusted momentum, trailing data only
        return px.pct_change(n, fill_method=None) / (daily.rolling(n).std() * 252**0.5 * (n / 252) ** 0.5)

    f_mom = 0.25 * ir(21) + 0.35 * ir(63) + 0.40 * ir(126)
    etf_r63 = {e: close[e].pct_change(63, fill_method=None).reindex(spy.index) for e in etfs if e in close}
    sector_r63 = pd.DataFrame({t: etf_r63.get(SECTOR_ETF.get(sectors.get(t, ""), "SPY"),
                                              spy.pct_change(63, fill_method=None)) for t in cols})
    f_idio = (px.pct_change(63, fill_method=None) - sector_r63) / (daily.rolling(63).std() * 252**0.5 * (63 / 252) ** 0.5)
    ma50, ma200 = px.rolling(50).mean(), px.rolling(200).mean()
    ann_vol = daily.rolling(126).std() * 252**0.5
    delta = px.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, float("nan")))
    f_trend = ((px / ma50 - 1) / (ann_vol.clip(lower=0.05) * (50 / 252) ** 0.5)
               - 1.5 * ann_vol - (rsi - 70).clip(lower=0) / 50
               + (ma50 > ma200).astype(float) * 0.6 - 0.3
               + (px > ma50).astype(float) * 0.4 - 0.2)
    # Share-class groups (FOXA/FOX etc.) using the live app's parent_key
    groups = {}
    for t in cols:
        groups.setdefault(parent_key(t, names.get(t, "")), []).append(t)
    dup_groups = [g for g in groups.values() if len(g) > 1]
    return {"px": px, "spy": spy, "f_mom": f_mom, "f_idio": f_idio, "f_trend": f_trend,
            "ma200": ma200, "dollar_vol": (px * vol).rolling(30).mean(),
            "avg_vol": vol.rolling(30).mean(),
            "sectors": {t: sectors.get(t, "Unknown") for t in cols},
            "dup_groups": dup_groups, "history": history, "pit_ok": pit_ok,
            "today_set": set(get_tickers()[0])}


def _bt_metrics(rets, spy_rets, rebalance):
    """All risk numbers from one series of period returns."""
    rets, spy_rets = rets.dropna(), spy_rets.reindex(rets.index).dropna()
    if len(rets) < 5:
        return {}
    ppy = 252 / rebalance
    eq = (1 + rets).cumprod()
    years = len(rets) / ppy
    downside = rets[rets < 0].std()
    beta = float(rets.cov(spy_rets) / spy_rets.var()) if spy_rets.var() > 0 else float("nan")
    return {"Total %": float(eq.iloc[-1] - 1) * 100,
            "CAGR %": float(eq.iloc[-1] ** (1 / years) - 1) * 100,
            "Vol %/yr": float(rets.std() * ppy**0.5) * 100,
            "Sharpe": float(rets.mean() / rets.std() * ppy**0.5) if rets.std() else float("nan"),
            "Sortino": float(rets.mean() / downside * ppy**0.5) if downside else float("nan"),
            "Max DD %": float((eq / eq.cummax() - 1).min()) * 100,
            "Beta": beta,
            "Win %": float((rets > 0).mean()) * 100,
            "Beat SPY %": float((rets > spy_rets).mean()) * 100}


def run_backtest(top_n_bt=20, rebalance=20, cost_pct=0.10,
                 sector_cap=True, max_per_sector_bt=3,
                 weights=(0.53, 0.47, 0.0), buffer_mult=2.0, point_in_time=True):
    """Honest walk-forward backtest.
    - Rank at rebalance close using only data up to that day.
    - BUY next trading day's close, sell rebalance sessions later.
      Hold period = rebalance period, so IC periods never overlap.
    - Price factors only. Earnings is NOT faked with today's data; adding it
      later requires SEC filed dates (when the market could know), not
      quarter-end dates.
    - point_in_time=True: only rank stocks that were S&P 500 members on the
      rebalance date. False: today's list for all dates (survivorship-biased)."""
    data = _backtest_data(point_in_time)
    if data is None:
        return None, "Could not download price history."
    px, spy = data["px"], data["spy"]
    # Forward return: buy next close (i+1), sell at i+1+rebalance
    fwd = px.shift(-(rebalance + 1)) / px.shift(-1) - 1
    spy_fwd = spy.shift(-(rebalance + 1)) / spy.shift(-1) - 1
    w_mom, w_idio, w_trend = weights
    w_sum = (w_mom + w_idio + w_trend) or 1.0

    def zrow(frame, i, mask):
        vals = frame.iloc[i][mask]
        sd = vals.std()
        if len(vals) < 30 or not sd or pd.isna(sd):
            return None
        return ((frame.iloc[i] - vals.mean()) / sd).clip(-3, 3)

    dates = [i for i, d in enumerate(px.index)
             if d >= pd.Timestamp("2015-01-01") and i + rebalance + 1 < len(px)][::rebalance]
    # Membership per rebalance date, computed once (no lookahead: date only)
    members_by_i = {}
    if point_in_time and data["pit_ok"]:
        for i in dates:
            members_by_i[i] = get_members_on(px.index[i], data["history"])
    rows, prev_w, prev_w_nb = [], pd.Series(dtype=float), pd.Series(dtype=float)
    ics = {"Composite": [], "Momentum": [], "Idiosyncratic": [], "Trend": []}
    for i in dates:
        # Filters using only data up to day i. Liquidity is a PERCENTILE here,
        # not fixed $50M: $50M in 2015 was a much stricter bar than in 2026
        # and shrank the old universe to ~186 names. Keep top 80% most liquid
        # that period, minimum $10M. Live app keeps fixed $50M (that is today).
        # Universe that date: point-in-time members, or today's list if off
        if point_in_time and data["pit_ok"]:
            members = members_by_i[i]
        else:
            members = data["today_set"]
        is_member = pd.Series(px.columns.isin(members), index=px.columns)
        members_n = len(members)
        members_with_price = int((is_member & px.iloc[i].notna()).sum())
        members_missing = members_n - members_with_price
        base = (is_member & data["f_mom"].iloc[i].notna() & data["f_idio"].iloc[i].notna()
                & data["f_trend"].iloc[i].notna() & fwd.iloc[i].notna()
                & (data["avg_vol"].iloc[i] >= 200_000))
        dv = data["dollar_vol"].iloc[i]
        liquid = base & (dv >= 10e6) & (dv[base].rank(pct=True).reindex(dv.index) >= 0.20)
        above200 = px.iloc[i] > data["ma200"].iloc[i]
        liquidity_cut = int((base & ~liquid).sum())
        above200_cut = int((liquid & ~above200).sum())
        mask = liquid & above200
        # Share-class dedupe: keep most liquid class that day, like live
        for group in data["dup_groups"]:
            live = [t for t in group if mask.get(t, False)]
            if len(live) > 1:
                keep = data["dollar_vol"].iloc[i][live].idxmax()
                for t in live:
                    if t != keep:
                        mask[t] = False
        if mask.sum() < 30:
            continue
        z_m = zrow(data["f_mom"], i, mask)
        z_i = zrow(data["f_idio"], i, mask)
        z_t = zrow(data["f_trend"], i, mask)
        if z_m is None:
            continue
        score = (w_mom * z_m + w_idio * z_i + w_trend * z_t) / w_sum
        universe = score[mask].dropna().sort_values(ascending=False)
        # Picks with HOLD BUFFER: keep existing holdings still in top
        # top_n*buffer_mult, then fill empty slots with best new names.
        # Hard filters already applied via mask (below 200-day = out).
        def greedy(candidates, counts, picks):
            for t in candidates:
                if t in picks:
                    continue
                sec = data["sectors"].get(t, "Unknown")
                if sector_cap and sec and counts.get(sec, 0) >= max_per_sector_bt:
                    continue
                picks.append(t)
                counts[sec] = counts.get(sec, 0) + 1
                if len(picks) >= top_n_bt:
                    break
            return picks
        hold_zone = set(universe.index[:int(top_n_bt * buffer_mult)])
        kept = [t for t in universe.index if t in prev_w.index and t in hold_zone]
        picks, counts = [], {}
        greedy(kept, counts, picks)                 # keep first
        n_kept = len(picks)
        greedy(universe.index, counts, picks)       # then fill
        picks_nb = greedy(universe.index, {}, [])   # old behavior, for comparison
        w = pd.Series(1 / len(picks), index=picks)
        # Turnover = half the total weight change (one-way). Cost charged on
        # both sides of what actually traded, incl. weight changes.
        all_names = w.index.union(prev_w.index)
        turnover = 0.5 * float((w.reindex(all_names, fill_value=0)
                                - prev_w.reindex(all_names, fill_value=0)).abs().sum())
        cost = (cost_pct / 100) * (1.0 if prev_w.empty else 2 * turnover)
        gross = float((fwd.iloc[i][picks] * w).sum())
        w_nb = pd.Series(1 / len(picks_nb), index=picks_nb)
        all_nb = w_nb.index.union(prev_w_nb.index)
        turnover_nb = 0.5 * float((w_nb.reindex(all_nb, fill_value=0)
                                   - prev_w_nb.reindex(all_nb, fill_value=0)).abs().sum())
        cost_nb = (cost_pct / 100) * (1.0 if prev_w_nb.empty else 2 * turnover_nb)
        gross_nb = float((fwd.iloc[i][picks_nb] * w_nb).sum())
        sector_w = {}
        for t in picks:
            sector_w[data["sectors"].get(t, "Unknown")] = sector_w.get(data["sectors"].get(t, "Unknown"), 0) + w[t]
        rows.append({"Date": px.index[i], "Gross": gross, "Net": gross - cost,
                     "SPY": float(spy_fwd.iloc[i]),
                     "UniverseEW": float(fwd.iloc[i][universe.index].mean()),
                     "Turnover": turnover, "Cost": cost, "Kept": n_kept,
                     "TurnoverNoBuffer": turnover_nb, "CostNoBuffer": cost_nb,
                     "NetNoBuffer": gross_nb - cost_nb,
                     "LiquidityCut": liquidity_cut, "Above200Cut": above200_cut,
                     "Members": members_n, "MembersWithPrice": members_with_price,
                     "MembersMissing": members_missing,
                     "MissingPct": members_missing / members_n * 100 if members_n else float("nan"),
                     "Available": int(mask.sum()),
                     "TopSectorPct": max(sector_w.values()) * 100 if sector_w else float("nan")})
        prev_w, prev_w_nb = w, w_nb
        # IC across ALL ranked stocks, hold = rebalance, no overlap.
        # Rank-then-Pearson = Spearman, no scipy needed.
        fut = fwd.iloc[i]
        for key, series in (("Composite", score), ("Momentum", z_m),
                            ("Idiosyncratic", z_i), ("Trend", z_t)):
            pair = pd.concat([series[mask], fut[mask]], axis=1).dropna()
            if len(pair) > 30:
                ics[key].append(pair.iloc[:, 0].rank().corr(pair.iloc[:, 1].rank()))
    if len(rows) < 10:
        return None, "Not enough backtest periods came back."
    bt = pd.DataFrame(rows).set_index("Date")
    ic_table = {}
    for k, v in ics.items():
        if v:
            s = pd.Series(v)
            ic_table[k] = {"Mean IC": float(s.mean()), "IC std": float(s.std()),
                           "IC/std": float(s.mean() / s.std()) if s.std() else float("nan"),
                           "% periods IC>0": float((s > 0).mean()) * 100, "Periods": len(s)}
    summary = {"metrics": {"Strategy (net)": _bt_metrics(bt.Net, bt.SPY, rebalance),
                           "Strategy (gross)": _bt_metrics(bt.Gross, bt.SPY, rebalance),
                           "SPY": _bt_metrics(bt.SPY, bt.SPY, rebalance),
                           "Universe equal-weight": _bt_metrics(bt.UniverseEW, bt.SPY, rebalance)},
               "ic": ic_table, "periods": len(bt),
               "avg_turnover": float(bt.Turnover.iloc[1:].mean()) if len(bt) > 1 else 0.0,
               "avg_turnover_nb": float(bt.TurnoverNoBuffer.iloc[1:].mean()) if len(bt) > 1 else 0.0,
               "avg_kept": float(bt.Kept.iloc[1:].mean()) if len(bt) > 1 else 0.0,
               "cum_cost_drag": float(1 - (1 - bt.Cost).prod()) * 100,
               "cum_cost_drag_nb": float(1 - (1 - bt.CostNoBuffer).prod()) * 100,
               "avg_top_sector": float(bt.TopSectorPct.mean()),
               "avg_missing_pct": float(bt.MissingPct.mean()),
               "pit_ok": bool(point_in_time and data["pit_ok"]),
               "pit_failed": bool(point_in_time and not data["pit_ok"]),
               "bad_rows": int(data["history"]["bad_rows"]) if data.get("history") else 0,
               "universe_cols": int(px.shape[1]),
               "overlap_first_pct": float(
                   len(members_by_i[dates[0]] & data["today_set"])
                   / max(len(members_by_i[dates[0]]), 1) * 100)
               if members_by_i else 100.0,
               "pit_error": (data["history"] or {}).get("error", "") if data.get("history") else "",
               "changes_parsed": int(len(data["history"]["changes"]))
               if data.get("history") and data["history"]["changes"] is not None else 0}
    return (bt, summary), ""

# ---------- Page top ----------
st.title("📈 Stock Ranker V2")
st.caption("Research / forward snapshot testing only. Not paper trading, not real trading, not financial advice. "
           "V2 = same V1 score, honest validation first: point-in-time data, real costs, walk-forward splits, kill-the-model checks.")

is_open, market_note = market_status(datetime.now(ET))
if is_open:
    st.success(f"🟢 **Market is open.** {market_note}. Free price data may be delayed.")
else:
    st.error(f"🔴 **Market is closed.** {market_note}. Prices are from the last session.")

with st.sidebar:
    st.header("Change how we grade")
    w_momentum = st.slider("Care about recent gains", 0.0, 2.0, 1.0, 0.1, key="w_momentum", help="Higher = recent winners rank higher.")
    w_trend = st.slider("Trend (IC was negative, default off)", 0.0, 2.0, 0.0, 0.1, key="w_trend",
                        help="Backtest Trend IC was -0.026: it hurt. Z_trend still calculated and shown, weight 0.")
    w_idio = st.slider("Care about beating its sector", 0.0, 2.0, 1.0, 0.1, key="w_idio",
                       help="Rewards true sector leaders, not passengers riding a hot sector.")
    use_earnings = st.checkbox("Add earnings bonus (slower first load)", value=True,
                               help="EPS growth + earnings dates for ALL liquid stocks (bulk SEC/TradingView); estimate revisions for the top 200. Cached 1 hour.")
    w_earnings = st.slider("Care about earnings growth", 0.0, 2.0, 1.0, 0.1, key="w_earnings")
    w_risk = st.slider("Punish jumpy stocks", 0.0, 2.0, 1.0, 0.1, key="w_risk",
                       help="Extra tilt toward calm stocks inside the trend factor.")
    if st.button("Reset to V1 defaults", use_container_width=True,
                 help="Momentum 40 / Idiosyncratic 35 / Earnings 25 / Trend 0."):
        for _k, _v in {"w_momentum": 1.0, "w_idio": 1.0, "w_earnings": 1.0,
                       "w_trend": 0.0, "w_risk": 1.0}.items():
            st.session_state[_k] = _v
        st.rerun()
    _combo = (round(w_momentum, 1), round(w_idio, 1), round(w_earnings, 1), round(w_trend, 1))
    _tried = st.session_state.setdefault("combos_tried", set())
    _tried.add(_combo)
    st.caption(f"Weight combinations tried this session: **{len(_tried)}**. "
               "Changing sliders until the backtest looks good is overfitting: "
               "you are fitting noise, not finding truth.",
               help="Overfitting = tuning knobs until past data looks great. "
                    "It usually fails on future data. Fewer tries = more honest.")
    top_n = st.slider("How many to show", 5, 50, 20)
    only_uptrend = st.checkbox("Only show stocks going up overall", value=True, help="Above their 200-day average price.")
    hide_thin = st.checkbox("Hide hard-to-trade stocks", value=True)
    min_dollar_vol = st.slider("Min $ volume per day ($M)", 0, 200, 50, 10,
                               help="Average daily dollar volume. $50M+ means institutions can actually get in and out.")
    defensive_only = st.checkbox("Defensive mode: only defensive sectors", value=False,
                                 help="Only does anything in Defensive regime. Utilities, Consumer Staples, Health Care.")
    diversify = st.checkbox("Spread across types of business", value=True)
    hold_buffer = st.slider("Hold buffer multiplier", 1.0, 3.0, 2.0, 0.5,
                            help="Buy top 20, keep holding until it falls out of top 20 x this. "
                                 "2.0 = hold until out of top 40. 1.0 = old behavior, no buffer. "
                                 "Cuts turnover and costs.")
    max_per_sector = st.slider("Max per type of business", 1, 5, 3, help="Sector neutrality cap. Extras are pushed down, not deleted.")
    st.divider()
    st.caption("**Position sizing** (used in Look closer)")
    paper_account = st.number_input("Paper account ($)", min_value=100, max_value=1000000, value=10000, step=500)
    risk_pct = st.slider("Risk per trade", 0.25, 2.0, 0.5, 0.25, format="%.2f%%",
                         help="Share of the account you lose if the 2xATR stop is hit. Position Size $ = account x risk% / stop%, scaled by regime exposure.")
    earnings_blackout = st.checkbox("Earnings blackout filter", value=True,
                                    help="Hide stocks reporting inside your holding window AND stocks with unknown earnings dates. One report can gap a 2-6 week trade either way.")
    blackout_days = st.slider("Blackout window (days)", 7, 42, 21, 7)
    hide_unknown_earn = st.checkbox("Hide unknown earnings dates in blackout", value=True,
                                    help="Checked but no date found = hidden when blackout is on. "
                                         "Unknown date is gap risk you cannot see.")
    allow_fractional = st.checkbox("Allow fractional shares", value=False,
                                   help="Off: Shares rounds down to whole shares, and positions "
                                        "smaller than 1 share show 0 with a warning tag.")
    if st.button("🔄 Get fresh prices", use_container_width=True):
        load_rankings.clear()
        get_tickers.clear()
        get_hist.clear()
    if st.button("🧾 Refresh earnings feed", use_container_width=True):
        get_earnings_batch.clear()
        get_earnings_detail.clear()
        load_rankings.clear()

with st.spinner("Getting prices..."):
    df, fetched_at, failed, used_fallback, regime = load_rankings()

if df.empty:
    load_rankings.clear()
    st.error("Could not get prices. Wait a minute, then press Get fresh prices.")
    st.stop()
if used_fallback:
    st.warning("Could not load the S&P 500 list, so this is a shorter backup list without company names or business types. Sector comparison falls back to SPY.")
if failed:
    st.warning(f"{failed} stocks returned no price data and are missing from the rankings.")

# One slot per company: keep only the most liquid share class (FOXA over FOX, etc.)
df["ParentKey"] = [parent_key(t, c) for t, c in zip(df.Ticker, df.Company)]
_kept = df.sort_values("AvgDollarVolM", ascending=False).drop_duplicates("ParentKey", keep="first")
_removed_classes = sorted(set(df.Ticker) - set(_kept.Ticker))
df = _kept.drop(columns=["ParentKey"])
if _removed_classes:
    st.caption(f"Share classes deduplicated, kept the most liquid class of each company. Removed: {', '.join(_removed_classes)}.")

# ---------- Market regime banner ----------
spy_txt = f"{regime['spy_vs_200']:+.1f}%" if regime["spy_vs_200"] is not None else "?"
spy50_txt = f"{regime['spy_vs_50']:+.1f}%" if regime["spy_vs_50"] is not None else "?"
qqq50_txt = f"{regime['qqq_vs_50']:+.1f}%" if regime["qqq_vs_50"] is not None else "?"
vix_txt = f"{regime['vix']:.1f}" if regime["vix"] is not None else "?"
rv_txt = f"{regime['spy_realized_vol'] * 100:.0f}%" if regime.get("spy_realized_vol") else "?"
regime_line = (f"SPY {spy_txt} vs 200-day, SPY {spy50_txt} vs 50-day, "
               f"QQQ {qqq50_txt} vs 50-day, VIX {vix_txt}, SPY 20-day realized vol {rv_txt}. "
               f"Vol-target exposure: {regime['exposure']:.0%} of normal size.")
if regime["name"] == "Risk-On":
    st.success(f"🟢 **Risk-On regime.** {regime_line} Play offense at the exposure shown; it scales smoothly, no cliff.")
elif regime["name"] == "Choppy":
    st.warning(f"🟡 **Choppy regime.** {regime_line} Position sizes are already scaled down by the exposure factor.")
elif regime["name"] == "Defensive":
    st.error(f"🔴 **Defensive / crash mode.** {regime_line} Sit mostly in cash: sizes are scaled to the exposure shown.")
else:
    st.info("⚪ **Market regime unknown.** Could not load SPY/QQQ/VIX, so no regime adjustment was applied.")

with st.sidebar:
    st.divider()
    st.caption(f"Regime: **{regime['name']}** · VIX {vix_txt} · SPY vs 50-day {spy50_txt} · "
               f"QQQ vs 50-day {qqq50_txt} · exposure {regime['exposure']:.0%}")

helps = [
    ("❓ Stock code", "**Stock code (ticker)**\n\nShort nickname. Apple=AAPL, Nvidia=NVDA. One share class per company: FOXA/FOX counts once."),
    ("❓ Score", "**Overall score**\n\n50 is average. Each factor is z-scored across liquid stocks, then weighted 35/25/25/15, so no single number can dominate."),
    ("❓ Gains %", "**Last 1/3/6 months %**\n\n+10% means $100 became about $110. For scoring, gains are capped at 30% (1 month), 60% (3 months) and 100% (6 months)."),
    ("❓ Heat meter", "**Heat meter (RSI), 0-100**\n\n50-70 healthy, small bonus\n\nOver 70 getting hot, penalty grows above 75 and 80\n\nUnder 35 fell hard recently, penalty"),
    ("❓ How jumpy", "**How jumpy % (volatility)**\n\nRoughly how much it might swing in a year.\n\n15-25% calm, 30-45% normal for growth stocks, 60%+ rollercoaster."),
    ("❓ Vs sector", "**Vs sector 3M %**\n\nStock's 3-month gain minus its sector ETF's (Tech=XLK, Financials=XLF, Health Care=XLV...). Positive = true leader. Negative while the stock is up = passenger."),
    ("❓ Earnings", "**Earnings growth %**\n\nDiluted EPS vs the same quarter a year ago, from SEC filings, capped at +50% in the score so a +114% easy-comp quarter can't distort it. Missing data scores 0 and is tagged 'No earn data'. Only checked for the top 150."),
    ("❓ Setup", "**Setup (entry location)**\n\n🟢 Pullback / Consolidating: ready now\n\n🟡 Breakout: near 52-week high, not yet extended\n\n🔴 Extended: RSI over 70 or 8%+ above its 20-day average, watchlist only\n\n⚪ Watch: neither"),
    ("❓ Earn date", "**Next earn**\n\nNext earnings date and days away. Tagged in Heads up when within 21 days: on a 2-6 week hold, that report is your biggest gap risk."),
    ("❓ Liquidity", "**$Vol/day and Vol x**\n\n$Vol/day = average dollars traded daily (filter defaults to $50M+). Vol x = last 5 sessions' average volume vs the prior 20-day average, so one half-day session can't distort it. 1.3x+ means institutions are stepping in."),
    ("❓ Where price is", "**vs 20MA % and 52W hi %**\n\nvs 20MA: how stretched price is above its 20-day average. Near 0% = clean entry, 8%+ = extended.\n\n52W hi: distance below the 52-week high. Near 0% = breaking out, -20% = fighting overhead resistance."),
    ("❓ ATR stop", "**2xATR stop %**\n\nATR = typical daily move over 14 days. A stop 2xATR below price, as a %. Look closer turns it into an exact share count for your risk-per-trade setting."),
]
for i in range(0, len(helps), 4):
    for col, (label, text) in zip(st.columns(4), helps[i:i + 4]):
        with col:
            with st.popover(label, use_container_width=True):
                st.markdown(text)

with st.expander("🧮 Show me exactly how the score is calculated"):
    st.markdown(f"""
**Score = 50 + 20 x (40% Momentum Z + 35% Idiosyncratic Z + 25% Earnings Z + 0% Trend Z)**

Every factor is first converted to a **z-score across the liquid universe** (how many standard deviations above average, capped at ±3), so no factor can dominate just because its raw numbers are bigger. Sliders tilt the weights, then they renormalize.

- **Momentum (40%):** volatility-adjusted returns: 1M/3M/6M return divided by that window's realized volatility. +40% on 18% vol beats +40% on 60% vol
- **Idiosyncratic alpha (35%):** 3M return minus its sector ETF, also divided by volatility. True leaders, not passengers
- **Earnings (25%, all liquid stocks checked; revisions top 200):** trailing SEC EPS growth (capped ±50%) + forward estimate revisions (consensus now vs 30/90 days ago) + PEAD (post-earnings gap and hold above VWAP) + forward P/E compression. Missing pieces are neutral
- **Trend quality (0%, removed):** backtest IC was **-0.026** (negative = backwards) and removing it raised CAGR 14.3% → 16.4%. Still calculated and shown in the breakdown, weight 0 unless you turn the slider up
- **Regime exposure (currently {regime['exposure']:.0%}):** continuous volatility targeting from SPY's trailing 20-day realized vol (15% target) plus a smooth 200-day trend scaler. It scales **position size**, not the score, so no VIX cliff flips the list
- **Position Size $** = account x risk% x exposure / 2xATR stop%. Every trade risks the same dollars; calm stocks get bigger allocations
- **Earnings blackout:** names reporting inside your blackout window are hidden, and so are names with **unknown** earnings dates
- Setup, liquidity, vs 20MA, 52-week high and ATR are **filters/tags**: whether a high score is buyable this week
""")

# ---------- Earnings for the top 150 (stable list, so sliders don't re-fetch) ----------
df["EarnGrowthPct"] = float("nan")
df["ForwardPE"] = float("nan")
df["TrailingPE"] = float("nan")
df["NextEarnings"] = None
df["LastEarnings"] = None
df["EarnFiledDate"] = None
df["EpsRevPct"] = float("nan")
df["PeadPct"] = float("nan")
df["EarnSource"] = ""
df["_earn_factor"] = float("nan")
df["_earn_pts_raw"] = 0.0
df["EarningsChecked"] = False
if use_earnings:
    liquid_df = df[(df.AvgDollarVolM >= 50) & (df.AvgVolume >= 200_000)]
    eligible = liquid_df.sort_values("_screen", ascending=False)
    candidates = tuple(sorted(eligible.Ticker.tolist()))
    revision_candidates = tuple(eligible.head(200).Ticker.tolist())
    with st.spinner(f"Loading earnings feed for all {len(candidates)} liquid stocks (SEC + TradingView bulk)..."):
        earnings, feed = get_earnings_batch(candidates, revision_candidates)
    for ticker, vals in earnings.items():
        mask = df.Ticker == ticker
        for col_name, value in vals.items():
            df.loc[mask, col_name] = value
    source_txt = ", ".join(f"{k}: {v}" for k, v in feed["sources"].items()) or "none"
    feed_line = (f"growth for {feed['growth_n']}/{feed['total']} liquid stocks, estimate revisions for "
                 f"{feed.get('rev_n', 0)}/{feed.get('rev_checked', 0)} checked (top 200), PEAD for {feed.get('pead_n', 0)}/{feed['total']}, "
                 f"next earnings dates for {feed['date_n']}/{feed['total']}, "
                 f"forward P/E for {feed['pe_n']}/{feed['total']} (sources: {source_txt})")
    if feed["growth_n"] >= 0.8 * feed["total"] and feed["date_n"] >= 0.5 * feed["total"]:
        st.caption(f"✅ Earnings feed connected: {feed_line}.")
    elif feed["growth_n"] > 0:
        st.warning(f"⚠ Earnings feed partially connected: {feed_line}. "
                   "Names without data get a neutral earnings factor, not a bonus.")
    else:
        st.error("🔴 Earnings feed is down: no growth data came back, so the score is "
                 "price momentum only right now. Try the Refresh earnings button in the sidebar.")
    for err in feed["errors"]:
        st.caption(f"Feed note: {err}")

today_et = datetime.now(ET).date()
df["DaysToEarn"] = float("nan")
df["EarnLabel"] = "—"
for idx, row in df.iterrows():
    if isinstance(row.NextEarnings, str) and row.NextEarnings:
        try:
            earn_date = date.fromisoformat(row.NextEarnings[:10])
            days = (earn_date - today_et).days
            df.at[idx, "DaysToEarn"] = days
            df.at[idx, "EarnLabel"] = f"{earn_date.strftime('%b %d')} · {days}d" if days >= 0 else f"{earn_date.strftime('%b %d')} · past"
        except Exception:
            pass
    elif row.EarningsChecked:
        df.at[idx, "EarnLabel"] = "?"

# ---------- Scoring: cross-sectional z-scores, winsorized at +/-3 ----------
# Every factor is standardized across the liquid universe first, so a factor
# with a wide raw spread (6M return) can't drown the others. Weights:
# 35% vol-adjusted momentum, 25% idiosyncratic alpha, 25% earnings
# (growth + revisions + PEAD + P/E), 15% volatility-adjusted trend.
# Sliders tilt the base weights, then they are renormalized to sum to 1.
_liquid = (df.AvgDollarVolM >= 50) & (df.AvgVolume >= 200_000)
if _liquid.sum() < 30:
    _liquid = pd.Series(True, index=df.index)

def zscore(series):
    vals = series[_liquid].dropna()
    if len(vals) < 10 or vals.std() == 0 or pd.isna(vals.std()):
        return pd.Series(0.0, index=df.index)
    z = (series - vals.mean()) / vals.std()
    return z.clip(-3, 3).fillna(0.0)   # missing = universe average, never a bonus

df["Z_mom"] = zscore(df["_f_mom"])
df["Z_idio"] = zscore(df["_f_idio"])
df["Z_trend"] = zscore(df["_f_trend"] - 0.5 * (w_risk - 1) * df["_vol"])
df["Z_earn"] = zscore(df["_earn_factor"]) if use_earnings else 0.0
_base_w = {"mom": 0.40 * w_momentum, "idio": 0.35 * w_idio,
           "earn": 0.25 * w_earnings, "trend": 0.15 * w_trend}  # trend default 0
_wsum = sum(_base_w.values()) or 1.0
FACTOR_W = {k: v / _wsum for k, v in _base_w.items()}

def score_parts(row):
    mom = 20 * FACTOR_W["mom"] * row.Z_mom
    idio = 20 * FACTOR_W["idio"] * row.Z_idio
    earn = 20 * FACTOR_W["earn"] * row.Z_earn
    trend = 20 * FACTOR_W["trend"] * row.Z_trend
    total = 50 + mom + idio + earn + trend
    return pd.Series({"GainsPts": round(mom, 1), "IdioPts": round(idio, 1),
                      "EarningsPts": round(earn, 1), "TrendPts": round(trend, 1),
                      "HeatPts": 0, "JumpPts": 0, "RegimePts": 0,
                      "Score": round(total, 1)})

def warning(row):
    w = []
    if pd.notna(row.DaysToEarn) and 0 <= row.DaysToEarn <= 21:
        w.append(f"{'🔴' if row.DaysToEarn <= 7 else '⚠'} Earn {int(row.DaysToEarn)}d")
    elif use_earnings and row.EarningsChecked and pd.isna(row.DaysToEarn):
        w.append("⚠ Earn date ?")
    if not allow_fractional and pd.notna(row.PositionSize) and row.PositionSize < row.Price:
        w.append("Too expensive for size")
    if row.RSI > 75: w.append("🔥 Hot")
    elif row.RSI > 70: w.append("Warm")
    if row.RSI < 35: w.append("Fell hard")
    if row.Volatility > 60: w.append("🎢 Roller")
    if row["6M %"] > 100: w.append("🚀 6M spike")
    if row["VsSector3M %"] < -10 and row["3M %"] > 0: w.append("Passenger")
    if pd.notna(row.EarnGrowthPct) and row.EarnGrowthPct < 0 and row["3M %"] > 20:
        w.append("Price↑/EPS↓")
    if pd.notna(row.EarnGrowthPct) and row.EarnGrowthPct > 100:
        w.append("EPS +100%: easy comp?")
    if row.Sector == "Real Estate" and pd.notna(row.EarnGrowthPct):
        w.append("REIT: check FFO")
    if pd.notna(row.VolRatio) and row.VolRatio >= 1.3: w.append(f"Vol {row.VolRatio:.1f}x")  # 5d avg, so 1.3x is a real pickup
    if pd.notna(row.ATRstopPct) and row.ATRstopPct > 12: w.append("Wide stop")
    if use_earnings and row.EarningsChecked and pd.isna(row.EarnGrowthPct): w.append("No earn data")
    elif use_earnings and not row.EarningsChecked: w.append("Earn ?")
    return " · ".join(w) if w else "—"

checked = len(df)
df = pd.concat([df, df.apply(score_parts, axis=1)], axis=1)
scored_universe = df.copy()   # full scored universe, before uptrend/setup filters
if only_uptrend: df = df[df.Above200]
if hide_thin: df = df[df.AvgVolume >= 200_000]
if min_dollar_vol > 0: df = df[df.AvgDollarVolM >= min_dollar_vol]
if defensive_only and regime["name"] == "Defensive": df = df[df.Sector.isin(DEFENSIVE_SECTORS)]
if earnings_blackout and use_earnings:
    known_ok = df.DaysToEarn.notna() & ~df.DaysToEarn.between(0, blackout_days)
    unknown = df.DaysToEarn.isna()
    df = df[known_ok | (unknown & ~hide_unknown_earn)]
elif earnings_blackout and not use_earnings:
    st.warning("Earnings blackout is on but the earnings feed is off, so no dates are known and the blackout cannot filter anything.")
if df.empty:
    st.info("No stocks pass your filters. Untick a filter in the sidebar.")
    st.stop()
df = df.sort_values("Score", ascending=False).reset_index(drop=True)
# Inverse-ATR sizing: every trade risks the same dollars at its 2xATR stop,
# scaled by continuous regime exposure, capped at the full account
df["PositionSize"] = (paper_account * risk_pct / 100 * regime["exposure"]
                      / (df.ATRstopPct / 100)).clip(upper=paper_account)
df["Shares"] = ((df.PositionSize / df.Price).round(2) if allow_fractional
                else (df.PositionSize // df.Price).astype(float))  # whole shares default
df["Heads up"] = df.apply(warning, axis=1)

regime_icon = {"Risk-On": "🟢", "Choppy": "🟡", "Defensive": "🔴"}.get(regime["name"], "⚪")
c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Market", "Open" if is_open else "Closed")
c2.metric("Regime", f"{regime_icon} {regime['name']}")
c3.metric("VIX (fear)", vix_txt)
c4.metric("QQQ vs 50-day", qqq50_txt)
c5.metric("Passing filters", f"{len(df)} of {checked}")
c6.metric("Highest score", df.iloc[0].Ticker)
st.caption(f"Prices last fetched {fetched_at.strftime('%A, %b %d, %Y at %I:%M %p')} ET. {regime_line}")
_miss = {c: float(scored_universe[c].isna().mean() * 100) if c in scored_universe else float("nan")
         for c in ["EarnGrowthPct", "EpsRevPct", "PeadPct", "DaysToEarn", "Beta"]}
st.caption("Data freshness: cached downloads show their fetch time above; universe cached, "
               "sliders do not re-download. Missing data % (missing = neutral, never filled with future data): "
               + " · ".join(f"{k} {v:.0f}%" for k, v in _miss.items())
               + ". Free sources only: Yahoo Finance, SEC EDGAR, Wikipedia. "
                 "No FMP/Alpha Vantage key needed; missing feeds are labeled, not faked.")

search = st.text_input("🔍 Search by stock code or company", placeholder="NVDA, Apple, MRNA...")

# ---------- Tables ----------
def tv_url(ticker):
    return "https://www.tradingview.com/chart/?symbol=" + ticker.replace("-", ".")

def diversify_frame(frame):
    if not diversify or frame.empty: return frame
    kept, pushed, counts = [], [], {}
    for _, row in frame.iterrows():
        sector = row.Sector
        if not sector or counts.get(sector, 0) < max_per_sector:
            kept.append(row)
            counts[sector] = counts.get(sector, 0) + 1
        else:
            pushed.append(row)
    return pd.DataFrame(kept + pushed)

def sector_summary(frame):
    top = frame.head(top_n)
    counts = top.Sector[top.Sector != ""].value_counts() if not top.empty else pd.Series(dtype=int)
    if counts.empty: return
    st.caption(f"**Types of business in this top {len(top)}:** " + ", ".join(f"{s}: {c}" for s, c in counts.items()))
    if diversify and counts.iloc[0] > max_per_sector:
        st.info("Not enough different business types to fill this list within your limit, so extras appear at the bottom.")
    if counts.iloc[0] >= max(5, len(top) * 0.3):
        st.warning(f"{counts.iloc[0]} of these {len(top)} are {counts.index[0]}. If that sector has a bad month, much of this list may drop together.")

def show(frame):
    if search and not frame.empty:
        frame = frame[frame.Ticker.str.contains(search, case=False, regex=False)
                      | frame.Company.str.contains(search, case=False, regex=False)]
    view = frame.head(top_n)
    if view.empty:
        st.info("Nothing matches here.")
        return
    view = view.copy()
    view["TradingView"] = view.Ticker.map(tv_url)
    display = view.rename(columns={"Ticker": "Stock code", "Sector": "Type of business", "Price": "Price ($)",
        "Score": "Score", "1M %": "1M %", "3M %": "3M %", "6M %": "6M %",
        "VsSector3M %": "Vs sector %", "EarnGrowthPct": "Earn growth %", "EpsRevPct": "EPS rev %", "EarningsPts": "Earn pts", "PositionSize": "Position $",
        "EarnLabel": "Next earn", "AvgDollarVolM": "$Vol/day $M", "VolRatio": "Vol x",
        "Vs20MA %": "vs 20MA %", "From52WHigh %": "52W hi %", "ATRstopPct": "2xATR stop %",
        "RSI": "RSI", "Volatility": "Jumpy %/yr", "Beta": "Beta"})
    order = ["Stock code", "Company", "Setup", "Type of business", "Price ($)", "Score", "1M %",
             "3M %", "6M %", "Vs sector %", "Earn growth %", "EPS rev %", "Earn pts", "Next earn",
             "Position $", "Shares", "$Vol/day $M", "Vol x", "vs 20MA %", "52W hi %", "2xATR stop %",
             "RSI", "Jumpy %/yr", "Beta", "Heads up", "TradingView"]
    pct = st.column_config.NumberColumn(format="%.1f%%", width=78)
    st.dataframe(display[order], use_container_width=True, height=550, hide_index=True,
        column_config={
            "Stock code": st.column_config.TextColumn(width=78),
            "Company": st.column_config.TextColumn(width=170),
            "Setup": st.column_config.TextColumn(width=135),
            "Type of business": st.column_config.TextColumn(width=140),
            "Price ($)": st.column_config.NumberColumn(format="$%.2f", width=85),
            "Score": st.column_config.NumberColumn(format="%.1f", width=70),
            "1M %": pct, "3M %": pct, "6M %": pct, "Vs sector %": pct,
            "Earn growth %": pct, "EPS rev %": pct, "vs 20MA %": pct, "52W hi %": pct,
            "2xATR stop %": pct, "Jumpy %/yr": pct,
            "Earn pts": st.column_config.NumberColumn(format="%.1f", width=72),
            "Position $": st.column_config.NumberColumn(format="$%.0f", width=92),
            "Shares": st.column_config.NumberColumn(format="%.2f" if allow_fractional else "%d", width=68),
            "Next earn": st.column_config.TextColumn(width=105),
            "$Vol/day $M": st.column_config.NumberColumn(format="$%.0fM", width=92),
            "Vol x": st.column_config.NumberColumn(format="%.2fx", width=68),
            "RSI": st.column_config.NumberColumn(format="%.1f", width=62),
            "Beta": st.column_config.NumberColumn(format="%.2f", width=62),
            "Heads up": st.column_config.TextColumn(width=250),
            "TradingView": st.column_config.LinkColumn("Open chart", display_text="TradingView", width=105),
        })

steady = diversify_frame(df[(df.Volatility <= 45) & df.RSI.between(40, 72)])
hot = diversify_frame(df[(df.RSI > 70) | (df.Volatility > 55) | (df["6M %"] > 80)])
ranked = diversify_frame(df)

ready = diversify_frame(df[df.Setup.isin(["🟢 Pullback", "🟢 Consolidating", "🟡 Breakout"])])
tabs = st.tabs(["🟢 Steady climbers (start here)", "🎯 Ready now (entry location)",
                "🔥 Hot breakouts (risky to chase)", "📋 All ranked",
                "🧺 Portfolio (Top30 / Bottom30)", "☠ Kill-the-model review"])
notes = ["Calmer stocks. They can still drop.",
         "RULE: only buy Pullback/Consolidating/Breakout from this tab. Sell if RSI > 80, close below 50-day, 2xATR stop hit, or 6-week time stop. Earnings blackout already applied.",
         "Big moves, hot heat meter or big swings. Don't buy just because it's #1.",
         "Everything that passes your filters."]
for tab, note, frame in zip(tabs[:4], notes, [steady, ready, hot, ranked]):
    with tab:
        st.caption(note)
        sector_summary(frame)
        show(frame)

with tabs[4]:
    st.caption("Portfolio construction, not just top 10. Research baskets only, you are not trading these. "
               "Long = highest scores, short basket = lowest scores (control group).",
               help="Basket = a group of stocks treated as one bet. Long = bet it goes up. "
                    "Short basket here is just a measuring stick for what the score hates.")
    _wmode = st.radio("Basket weighting", ["Equal weight", "Score weight"], horizontal=True, key="pf_wmode",
                      help="Equal = every stock same %. Score = higher score, bigger %. "
                           "Single name capped at 5%, sector capped at 20%.")
    _neutral = st.toggle("Sector-neutral (long/short within each sector)", value=False, key="pf_neutral",
                         help="Picks best and worst inside every sector, so the result is not "
                              "secretly one sector bet.")
    _borrow = st.slider("Short borrow cost estimate (% per year)", 0.0, 5.0, 0.50, 0.25, key="pf_borrow",
                        help="Renting shares to short costs money every year. "
                             "Hard-to-borrow names cost way more or cannot be shorted at all.")
    _liquid = scored_universe[(scored_universe.AvgDollarVolM >= 50)
                              & (scored_universe.AvgVolume >= 200_000)].copy()
    def _basket(frame, ascending, n=30):
        pool = frame.sort_values("Score", ascending=ascending)
        picked, counts = [], {}
        for idx, r in pool.iterrows():
            if counts.get(r.Sector, 0) >= max(1, int(0.20 * n)):
                continue   # sector cap 20%
            picked.append(idx); counts[r.Sector] = counts.get(r.Sector, 0) + 1
            if len(picked) >= n:
                break
        out = pool.loc[picked].copy()
        if _wmode == "Equal weight" or out.empty:
            out["Weight %"] = 100 / max(len(out), 1)
        else:
            raw = (out.Score - out.Score.min() + 5) if not ascending else (out.Score.max() - out.Score + 5)
            w = (raw / raw.sum() * 100).clip(upper=5)   # single name cap 5%
            out["Weight %"] = w / w.sum() * 100
        return out
    if _neutral:
        _long_parts, _short_parts = [], []
        for _sec, _g in _liquid.groupby("Sector"):
            _long_parts.append(_g.nlargest(3, "Score")); _short_parts.append(_g.nsmallest(3, "Score"))
        long_b = _basket(pd.concat(_long_parts), False) if _long_parts else _liquid.head(0)
        short_b = _basket(pd.concat(_short_parts), True) if _short_parts else _liquid.head(0)
    else:
        long_b, short_b = _basket(_liquid, False), _basket(_liquid, True)
    for _label, _b in [("Top 30 long basket", long_b), ("Bottom 30 short basket (control)", short_b)]:
        st.subheader(_label)
        if _b.empty:
            st.info("No stocks pass liquidity filters."); continue
        _beta = float((_b.Beta * _b["Weight %"]).sum() / 100)
        st.caption(f"Beta vs SPY {_beta:.2f} · biggest sector "
                   f"{_b.groupby('Sector')['Weight %'].sum().max():.0f}% · biggest name {_b['Weight %'].max():.1f}%",
                   help="Beta = how much it swings vs SPY. 1.0 = same as market, 1.5 = 50% jumpier.")
        st.dataframe(_b[["Ticker", "Company", "Sector", "Score", "Price", "Weight %", "Beta",
                         "AvgDollarVolM"]].round(2), hide_index=True, use_container_width=True)
        st.dataframe(_b.groupby("Sector")["Weight %"].sum().sort_values(ascending=False)
                     .rename("Sector exposure %").round(1), use_container_width=True)
    _htb = short_b[short_b.AvgDollarVolM < 100] if not short_b.empty else short_b
    if len(_htb):
        st.warning(f"⚠ Hard-to-borrow warning: {', '.join(_htb.Ticker)} trade under $100M/day. "
                   f"Real borrow cost may be far above your {_borrow:.2f}%/yr estimate.")
    st.caption(f"Borrow drag on short basket: about {_borrow:.2f}% per year, "
               f"{_borrow * 20 / 252:.3f}% per 20-session hold, before any price move.")

with tabs[5]:
    st.caption("Auto checklist trying to disprove the model. Run the backtest below first; "
               "checks fill in from its point-in-time results.")
    _bt = st.session_state.get("v2_bt"); _summ = st.session_state.get("v2_summ")
    if _bt is None or _summ is None:
        st.info("No backtest results yet this session. Scroll to the backtest, press Run, then come back.")
    else:
        _ic = _summ["ic"].get("Composite", {}).get("Mean IC", float("nan"))
        _yearly = _bt.groupby(_bt.index.year).Net.apply(lambda g: (1 + g).prod() - 1)
        _best_year_share = float(_yearly.max() / _yearly[_yearly > 0].sum() * 100) if (_yearly > 0).any() else float("nan")
        _recent_ic_note = "see yearly table; IC by year needs the snapshot log"
        _checks = [
            ("Survivorship bias?", "PASS" if _summ.get("pit_ok") and _summ.get("avg_missing_pct", 99) <= 15 else "WARN",
             f"Point-in-time universe, avg missing delisted {_summ.get('avg_missing_pct', float('nan')):.0f}%. "
             "Over 15% missing = still biased, not bias-free."),
            ("Lookahead?", "PASS", "Rank at close T, buy next trading day close. Earnings after close count next day. "
             "Backtest earnings factor is OFF because point-in-time earnings history is not available free."),
            ("Cost kills edge?", "FAIL" if _summ["metrics"]["Strategy (net)"]["CAGR %"] <= _summ["metrics"]["SPY"]["CAGR %"] else "WARN",
             f"Gross total {_summ['metrics']['Strategy (gross)']['Total %']:+.0f}% vs net "
             f"{_summ['metrics']['Strategy (net)']['Total %']:+.0f}%, cost drag {_summ['cum_cost_drag']:.1f}%."),
            ("One year drives profit?", "FAIL" if _best_year_share > 50 else "WARN" if _best_year_share > 35 else "PASS",
             f"Best year is {_best_year_share:.0f}% of all positive years' profit. "
             "Concentration check: % profit from best year."),
            ("Sector bet drives profit?", "WARN" if _summ.get("avg_top_sector", 0) > 30 else "PASS",
             f"Average biggest sector {_summ.get('avg_top_sector', float('nan')):.0f}% of portfolio."),
            ("IC decay / weak IC?", "FAIL" if not (_ic > 0.02) else "PASS",
             f"Composite IC {_ic:+.3f}. Under 0.02 = score barely predicts. {_recent_ic_note}."),
            ("One stock drives profit?", "WARN",
             "Needs pick-level log: use Sunday snapshot Top10 vs Bottom10. "
             "Concentration check: % profit from top 5 picks is in the snapshot summary once you have weeks of data."),
        ]
        for _name, _status, _why in _checks:
            _icon = {"PASS": "✅", "WARN": "⚠", "FAIL": "🔴"}[_status]
            st.write(f"{_icon} **{_name} {_status}** — {_why}")

export = df.drop(columns=[c for c in df.columns if c.startswith("_")], errors="ignore")
st.download_button("⬇ Download full list as spreadsheet", export.to_csv(index=False), "rankings.csv", "text/csv")
st.caption("Earnings factor = SEC EPS growth + forward estimate revisions (top 200) + PEAD + forward P/E, checked for every liquid stock; "
           "missing pieces are neutral. Position $ uses inverse-ATR sizing at your risk setting, scaled by regime exposure.")


# ---------- Portfolio risk: does the top 10 crash together? ----------
with st.expander("🧯 Portfolio risk & factor exposure (diversified top 10)"):
    top10 = ranked.head(10).copy()
    weights = top10.PositionSize / top10.PositionSize.sum() if top10.PositionSize.sum() > 0 else None
    port_beta = float((top10.Beta * weights).sum()) if weights is not None else float("nan")
    corr = regime.get("_corr")
    avg_corr = float("nan")
    if corr is not None:
        names10 = [t for t in top10.Ticker if t in corr]
        if len(names10) > 1:
            sub = corr.loc[names10, names10]
            avg_corr = float(sub.where(~pd.DataFrame(
                [[i == j for j in range(len(names10))] for i in range(len(names10))],
                index=names10, columns=names10)).stack().mean())
    sector_w = top10.groupby("Sector").PositionSize.sum() / top10.PositionSize.sum() * 100
    _big = top10[top10.PositionSize > 0.01 * top10.AvgDollarVolM * 1e6]
    if len(_big):
        st.warning(f"⚠ Position over 1% of daily volume: {', '.join(_big.Ticker)}. "
                   "You would move the price getting in/out; slippage will be worse than modeled.")
    uni_vol = float(df.Volatility.median())
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Portfolio beta", f"{port_beta:.2f}", help="Position-weighted beta to SPY. Target near 1.0.")
    m2.metric("Avg pairwise correlation", f"{avg_corr:.2f}" if pd.notna(avg_corr) else "?",
              help="126-day daily returns. Above ~0.50 the top 10 is one trade in 10 costumes.")
    m3.metric("Top-10 median vol", f"{top10.Volatility.median():.0f}%", f"universe {uni_vol:.0f}%")
    m4.metric("Biggest sector", f"{sector_w.max():.0f}%", sector_w.idxmax() if len(sector_w) else "")
    if pd.notna(avg_corr) and avg_corr > 0.60:
        st.error("🔴 Picks move together, not diversified (avg correlation above 0.60).")
    elif pd.notna(avg_corr) and avg_corr > 0.5:
        st.warning("⚠ These 10 move together (avg correlation above 0.50). Diversification is thinner than the ticker count suggests.")
    _pv = float(top10.Volatility.median()) / 100
    _port_vol = _pv * ((1 + 9 * max(avg_corr, 0)) / 10) ** 0.5 if pd.notna(avg_corr) else _pv
    _var_1w = 1.645 * _port_vol / 52 ** 0.5 * 100
    st.caption(f"Portfolio volatility estimate {_port_vol * 100:.0f}%/yr · VaR (95%, 1 week) about {_var_1w:.1f}%",
               help="VaR = Value at Risk. Simple version: in a bad-but-normal week (worst 5%), "
                    "expect to lose about this much. It is an estimate, not a worst case. "
                    "Real crashes lose more.")
    _bt_hist = st.session_state.get("v2_bt")
    if _bt_hist is not None:
        _eq = (1 + _bt_hist.Net).cumprod()
        st.line_chart((_eq / _eq.cummax() - 1) * 100)
        st.caption(f"Drawdown chart above (peak-to-bottom fall %). Worst period {_bt_hist.Net.min() * 100:.1f}% · "
                   f"worst month approx {_bt_hist.Net.resample('ME').apply(lambda g: (1 + g).prod() - 1).min() * 100:.1f}%.",
                   help="Drawdown = how far below the previous peak you are. "
                        "Max drawdown is the worst peak-to-bottom fall in the whole test.")
    if pd.notna(port_beta) and not 0.8 <= port_beta <= 1.2:
        st.warning(f"⚠ Portfolio beta {port_beta:.2f} is away from the 1.0 target: "
                   + ("this list will swing harder than SPY." if port_beta > 1.2 else "this list is defensive vs SPY, expect to lag in rallies."))
    if len(sector_w) and sector_w.max() > 30:
        st.warning(f"⚠ {sector_w.idxmax()} is {sector_w.max():.0f}% of position dollars.")
    st.write("**Factor exposure (mean z of top 10):** "
             f"momentum {top10.Z_mom.mean():+.2f} · idiosyncratic {top10.Z_idio.mean():+.2f} · "
             f"earnings {top10.Z_earn.mean():+.2f} · trend {top10.Z_trend.mean():+.2f}")
    if top10.Volatility.median() < 0.75 * uni_vol:
        st.info("This list leans **low-volatility in disguise**: median vol is well under the universe. "
                "Part of the 'alpha' is just calm stocks. The backtest IC by factor tells you if momentum adds anything beyond that.")
    st.caption("Sector weights: " + ", ".join(f"{k} {v:.0f}%" for k, v in sector_w.sort_values(ascending=False).items()))

with st.expander("📓 Weekly snapshot & forward-return validation"):
    st.markdown("Every weekend, download the snapshot and **append it to one spreadsheet you keep** "
                "(this app can't save files between restarts). After a few weeks, upload that log here and "
                "it scores every pick's 2-week, 4-week and 6-week return plus worst drawdown, so you can "
                "see whether the score weights actually have an edge on your holding window. "
                "Walk-forward discipline: the snapshot date is the decision date, factor z-scores and the SEC "
                "filing date are frozen as known that day, so uploading it later can't inject lookahead bias. "
                "Bottom 10 is your control group, you are not trading it, it shows if your score predicted anything.")
    snap_n = st.selectbox("Snapshot size (top N and bottom N)", [5, 10], index=1, key="snap_n")
    top_group = ranked.head(snap_n)   # diversified list you actually see
    # Bottom group: lowest scores in the full scored universe BEFORE the
    # only-uptrend / setup filters, AFTER liquidity filters. Diversified:
    # max 2 per sector, so it is not just 5 banks in a row.
    _bottom_pool = (scored_universe[(scored_universe.AvgDollarVolM >= 50)
                                    & (scored_universe.AvgVolume >= 200_000)]
                    .sort_values("Score", ascending=True))
    _picked, _sector_counts = [], {}
    for _idx, _row in _bottom_pool.iterrows():
        if _sector_counts.get(_row.Sector, 0) >= 2:
            continue   # sector already has 2, skip to next lowest
        _picked.append(_idx)
        _sector_counts[_row.Sector] = _sector_counts.get(_row.Sector, 0) + 1
        if len(_picked) >= snap_n:
            break
    bottom_group = _bottom_pool.loc[_picked]   # Rank 1-10 in order picked

    def snap_rows(frame, group, source):
        def col(name, default=float("nan")):
            return frame[name].values if name in frame else [default] * len(frame)
        return pd.DataFrame({
            "SnapshotDate": [today_et.isoformat()] * len(frame),
            "Group": group,
            "Rank": list(range(1, len(frame) + 1)),
            "Ticker": col("Ticker", ""), "Score": col("Score"),
            "Setup": col("Setup", ""), "EntryPrice": col("Price"),
            "Regime": regime["name"],
            "SnapshotSource": source,
            "Company": col("Company", ""), "Sector": col("Sector", ""),
            "SectorETF": col("SectorETF", "SPY"), "Beta": col("Beta"),
            "VIX": regime["vix"], "DaysToEarn": col("DaysToEarn"),
            "Vs20MA %": col("Vs20MA %"), "From52WHigh %": col("From52WHigh %"),
            "ATRstopPct": col("ATRstopPct"), "PositionSize": col("PositionSize"),
            "Exposure": regime["exposure"],
            "Z_mom": col("Z_mom"), "Z_idio": col("Z_idio"),
            "Z_earn": col("Z_earn"), "Z_trend": col("Z_trend"),
            "EpsRevPct": col("EpsRevPct"), "PeadPct": col("PeadPct"),
            "EarnFiledDate": col("EarnFiledDate", ""),
            "Return_2w_%": "", "Return_4w_%": "", "Return_6w_%": "", "MaxDD_%": "",
        })

    spy_row = snap_rows(pd.DataFrame([{"Ticker": "SPY", "Company": "SPDR S&P 500 ETF",
                                       "SectorETF": "SPY",
                                       "Price": regime.get("spy_price")}]), "SPY", "benchmark")
    spy_row["Score"] = ""   # SPY has no score, it is the yardstick
    spy_row["Setup"] = ""
    snapshot_out = pd.concat([snap_rows(top_group, "Top10", "diversified"),
                              snap_rows(bottom_group, "Bottom10", "lowest-score"),
                              spy_row], ignore_index=True)
    st.caption(f"Snapshot has {len(top_group)} top + {len(bottom_group)} bottom + 1 SPY row. "
               f"Bottom scores {bottom_group.Score.min():.0f} to {bottom_group.Score.max():.0f}, "
               f"top scores {top_group.Score.min():.0f} to {top_group.Score.max():.0f}.")
    st.caption("Bottom 10 is diversified, max 2 per sector, so it is not just one sector bet.")
    st.caption("Bottom picks: " + " · ".join(
        f"{r.Ticker} ({r.Sector}, {r.Score:.0f})" for r in bottom_group.itertuples()))
    st.download_button(f"⬇ Download this week's top {snap_n} + bottom {snap_n} snapshot",
                       snapshot_out.to_csv(index=False),
                       f"snapshot_{today_et.isoformat()}.csv", "text/csv", key="download_snapshot")
    uploaded = st.file_uploader("Upload your snapshot log CSV to score it", type=["csv"], key="snapshot_upload")
    if uploaded is not None:
        with st.spinner("Scoring your past snapshots..."):
            result, error = validate_snapshots(uploaded.getvalue())
        if error:
            st.warning(error)
        else:
            # Summary split by Group: did the score separate winners from losers?
            if "Group" not in result.columns:
                result["Group"] = "Top10"
            summary = (result.groupby("Group")
                       .agg(Picks=("Ticker", "count"),
                            **{"Avg Return 2w %": ("Return 2w %", "mean"),
                               "Avg Return 4w %": ("Return 4w %", "mean"),
                               "Avg Return 6w %": ("Return 6w %", "mean"),
                               "Avg MaxDD 6w %": ("MaxDD 6w %", "mean")})
                       .reindex(["Top10", "Bottom10", "SPY"]).dropna(how="all"))
            st.dataframe(summary.round(1), use_container_width=True)
            def group_avg(group, col_name="Return 4w %"):
                vals = result.loc[result.Group == group, col_name].dropna()
                return float(vals.mean()) if len(vals) else float("nan")
            top4, bot4, spy4 = group_avg("Top10"), group_avg("Bottom10"), group_avg("SPY")
            if pd.isna(spy4):   # old CSVs have no SPY row; use market column
                mkt = result.loc[result.Group == "Top10", "Market 4w %"].dropna()
                spy4 = float(mkt.mean()) if len(mkt) else float("nan")
            # Win rate vs SPY from the same snapshot date (fair comparison)
            spy_by_date = result[result.Group == "SPY"].groupby("Snapshot")["Return 4w %"].mean()
            wins = []
            for _, r in result[result.Group == "Top10"].iterrows():
                bench = spy_by_date.get(r["Snapshot"], r.get("Market 4w %"))
                if pd.notna(r["Return 4w %"]) and pd.notna(bench):
                    wins.append(r["Return 4w %"] > bench)
            m1, m2, m3 = st.columns(3)
            m1.metric("Top10 minus SPY at 4w",
                      f"{top4 - spy4:+.1f}%" if pd.notna(top4 - spy4) else "not yet",
                      help="Your top picks' average 4-week return minus SPY's. "
                           "Positive means picks beat just holding the market. "
                           "Near zero means the score added nothing over SPY.")
            m2.metric("Top10 minus Bottom10 at 4w",
                      f"{top4 - bot4:+.1f}%" if pd.notna(top4 - bot4) else "not yet",
                      help="Top picks minus the lowest-scored stocks. This is the "
                           "cleanest test of the score itself: if the score works, "
                           "top should beat bottom by a lot. Near zero or negative "
                           "means high score did not mean better return.")
            m3.metric("Top10 win rate vs SPY at 4w",
                      f"{sum(wins) / len(wins) * 100:.0f}% ({sum(wins)}/{len(wins)})" if wins else "not yet",
                      help="Share of top picks that beat SPY over their own 4 weeks. "
                           "50% is coin-flip. You want clearly above 50% over many "
                           "weeks, not just one lucky snapshot.")
            st.dataframe(result, use_container_width=True, hide_index=True)
            st.caption("Attribution: Return 4w = Market (SPY) + Sector excess + Stock-specific. If stock-specific is near 0, the pick added nothing. MaxDD is close-based, so it understates intraday drawdown a bit.")


# ---------------- PART B: UI (replace old backtest expander) ----------------

with st.expander("🧪 Backtest 2015-now + Information Coefficient"):
    st.warning("⚠ **Survivorship bias:** testing only today's winners makes returns look better "
               "than reality, because kicked-out and bankrupt companies are missing. "
               "**Point-in-time** fixes most of it: at each rebalance date, only rank stocks that "
               "were actually in the S&P 500 that day, rebuilt from Wikipedia's changes table. "
               "Yahoo still deletes price data for many delisted stocks, so this is "
               "**less biased, not bias-free**.")
    st.info("**Live score** = Momentum + Idiosyncratic + **Earnings** + Trend. "
            "**This backtest** = Momentum + Idiosyncratic + Trend only, renormalized. "
            "It does **not** test your full live score.")
    earn_bt = st.toggle("Backtest with earnings factor OFF (price factors only)",
                        value=True, key="bt_earn_off",
                        help="Default and only honest option right now. Historical earnings "
                             "would need SEC filed dates, not today's data.")
    if not earn_bt:
        st.error("Earnings backtest is not available: there is no point-in-time earnings "
                 "history here, and using today's earnings in 2016 would be lookahead. "
                 "Turn the toggle back on to run the price-factor backtest.")
    bt_top = st.selectbox("Top N stocks", [10, 20, 30], index=1, key="bt_top")
    bt_reb = st.selectbox("Rebalance every (sessions) = hold period", [10, 20, 40],
                          index=1, key="bt_reb",
                          help="Hold period always equals rebalance period, so IC periods "
                               "never overlap and double-count the same returns.")
    bt_cost_pct = st.number_input("Transaction cost per buy AND per sell (%)",
                                  min_value=0.0, max_value=1.0, value=0.10, step=0.05,
                                  key="bt_cost_pct",
                                  help="Charged only on turnover: names entering/leaving "
                                       "plus weight changes.")
    bt_slippage = st.slider("Slippage per buy AND per sell (%)", 0.0, 0.50, 0.05, 0.01, key="bt_slippage",
                            help="Slippage = you never get the exact closing price. "
                                 "This adds to transaction cost on every trade.")
    bt_borrow = st.slider("Short borrow cost, bottom basket (% per year)", 0.0, 5.0, 0.50, 0.25, key="bt_borrow",
                          help="Cost of renting shares for the short/control basket. "
                               "Hard-to-borrow names cost far more.")
    bt_cost_eff = bt_cost_pct + bt_slippage
    st.caption(f"Effective cost per side: {bt_cost_eff:.2f}% (cost {bt_cost_pct:.2f}% + slippage {bt_slippage:.2f}%). "
               f"Borrow drag on bottom basket: {bt_borrow * bt_reb / 252:.3f}% per {bt_reb}-session hold. "
               "Entry = next trading day close after signal, never same-day close. "
               "Liquidity: AvgDollarVol >= $50M and AvgVolume >= 200k in live/snapshot; "
               "warn if a position would be over 1% of daily volume.",
               help="Turnover = % replaced each rebalance. Cost drag = total return eaten by trading costs.")
    bt_pit = st.toggle("Point-in-time universe (reduce survivorship bias)", value=True,
                       key="bt_pit",
                       help="On: rank only stocks that were S&P 500 members on each rebalance "
                            "date. Off: today's list for all dates (survivorship-biased). "
                            "Both versions run anyway so you can see the bias size.")
    bt_cap = st.toggle("Sector cap (same as live)", value=True, key="bt_cap")
    bt_max_sector = st.slider("Max per sector in backtest", 1, 10, 3, key="bt_max_sector")
    st.caption("**IC** = does higher score actually mean higher future return? "
               "Under 0.01 = no signal, 0.02-0.05 = decent, over 0.05 = strong, negative = backwards. "
               "**Sharpe** = return per unit of jumpiness. **Max drawdown** = worst peak-to-bottom fall. "
               "**Turnover** = % of the portfolio replaced each rebalance; high turnover means costs eat you.")
    if st.button("Run backtest", key="run_bt", disabled=not earn_bt):
        setups = {"Composite (new: Mom 53 / Idio 47 / Trend 0)": (0.53, 0.47, 0),
                  "Momentum only": (1, 0, 0),
                  "Idiosyncratic only": (0, 1, 0),
                  "Trend only": (0, 0, 1),
                  "Old composite (with Trend)": (0.35, 0.25, 0.15)}
        results = {}
        with st.spinner("Walking forward from 2015... first run downloads prices, then cached a day."):
            for label, wts in setups.items():
                res, err = run_backtest(bt_top, bt_reb, bt_cost_eff, bt_cap,
                                        bt_max_sector, wts, hold_buffer, bt_pit)
                if err:
                    st.error(err)
                    break
                results[label] = res
        if results:
            # Always run composite BOTH ways: biased vs point-in-time.
            comp_w = (0.53, 0.47, 0)
            (bt_pit_df, summ_pit), _e1 = run_backtest(bt_top, bt_reb, bt_cost_eff, bt_cap,
                                                      bt_max_sector, comp_w, hold_buffer, True)
            (bt_bias_df, summ_bias), _e2 = run_backtest(bt_top, bt_reb, bt_cost_eff, bt_cap,
                                                        bt_max_sector, comp_w, hold_buffer, False)
            if summ_pit.get("pit_failed"):
                st.error("🔴 Point-in-time failed, results are survivorship-biased. "
                         "Wikipedia scrape did not work; showing today's-list universe. "
                         f"Error: {summ_pit.get('pit_error') or 'unknown'}")
            st.caption(f"PIT diagnostics: {summ_pit.get('changes_parsed', 0)} membership changes parsed · "
                       f"{summ_pit.get('universe_cols', 0)} tickers downloaded (union) vs "
                       f"{summ_bias.get('universe_cols', 0)} (today only) · "
                       f"2015 members overlapping today's list: {summ_pit.get('overlap_first_pct', 100):.0f}% "
                       "(should be well under 100%; 100% means PIT is not actually changing the universe).")
            if summ_pit.get("pit_ok") and summ_pit.get("overlap_first_pct", 100) > 98:
                st.error("🔴 Point-in-time universe is ~identical to today's list in 2015. "
                         "Membership reconstruction is broken; do not trust the comparison.")
            st.subheader("Survivorship bias check: same strategy, two universes")
            def _cmp_row(label, sm):
                m = sm["metrics"]["Strategy (net)"]
                return {"Universe": label, "CAGR %": round(m["CAGR %"], 1),
                        "Sharpe": round(m["Sharpe"], 2), "Max DD %": round(m["Max DD %"], 1),
                        "IC": round(sm["ic"].get("Composite", {}).get("Mean IC", float("nan")), 3),
                        "Turnover %": round(sm["avg_turnover"] * 100),
                        "Beat SPY %": round(m["Beat SPY %"]),
                        "Total %": round(m["Total %"])}
            st.dataframe(pd.DataFrame([
                _cmp_row("A) Today's list only (survivorship-biased)", summ_bias),
                _cmp_row("B) Point-in-time list", summ_pit)]),
                hide_index=True, use_container_width=True)
            bias_cagr = (summ_bias["metrics"]["Strategy (net)"]["CAGR %"]
                         - summ_pit["metrics"]["Strategy (net)"]["CAGR %"])
            st.write(f"**Survivorship bias inflated CAGR by {bias_cagr:+.1f}% per year** "
                     f"(A minus B). IC biased {summ_bias['ic'].get('Composite', {}).get('Mean IC', float('nan')):+.3f} "
                     f"vs point-in-time {summ_pit['ic'].get('Composite', {}).get('Mean IC', float('nan')):+.3f}.")
            miss = bt_pit_df.groupby(bt_pit_df.index.year).agg(
                Members=("Members", "mean"), WithPrice=("MembersWithPrice", "mean"),
                Missing=("MembersMissing", "mean"), MissingPct=("MissingPct", "mean"))
            st.write("**Missing delisted tickers per year** (members Yahoo has no price for):")
            st.dataframe(miss.round(1), use_container_width=True)
            if summ_pit["avg_missing_pct"] > 15:
                st.warning(f"⚠ Still biased: Yahoo deleted price data for many delisted stocks "
                           f"({summ_pit['avg_missing_pct']:.0f}% missing on average). "
                           "This is less biased, not bias-free.")
            hist = get_membership_history()
            if hist["bad_rows"]:
                st.caption(f"Wikipedia changes table: {hist['bad_rows']} messy rows skipped "
                           "(bad date or no tickers).")
            with st.expander("Membership changes debug table (recent + rename-like)"):
                ch = hist["changes"]
                if ch is not None and not ch.empty:
                    st.dataframe(pd.concat([ch.head(20), ch[ch.RenameLike].head(20)])
                                 .drop_duplicates(), hide_index=True, use_container_width=True)
            if not bt_pit:
                st.warning("Toggle is OFF: ablation below uses the survivorship-biased universe. "
                           "Yearly, splits and verdict still use point-in-time.")
            # Everything below (yearly, splits, verdict) uses POINT-IN-TIME.
            bt, summ = bt_pit_df, summ_pit
            st.session_state["v2_bt"], st.session_state["v2_summ"] = bt, summ
            st.subheader("Composite vs benchmarks (net of costs)")
            st.dataframe(pd.DataFrame(summ["metrics"]).T.round(2),
                         use_container_width=True)
            st.write(f"**Turnover:** {summ['avg_turnover_nb'] * 100:.0f}% before buffer → "
                     f"{summ['avg_turnover'] * 100:.0f}% after buffer "
                     f"(avg {summ['avg_kept']:.0f} holdings kept) · "
                     f"**cost drag:** {summ['cum_cost_drag_nb']:.1f}% → {summ['cum_cost_drag']:.1f}% · "
                     f"**gross vs net total:** {summ['metrics']['Strategy (gross)']['Total %']:+.0f}% → "
                     f"{summ['metrics']['Strategy (net)']['Total %']:+.0f}% · "
                     f"**avg % in top sector:** {summ['avg_top_sector']:.0f}% · "
                     f"**periods:** {summ['periods']}")
            st.line_chart(pd.DataFrame({
                "Strategy net": (1 + bt.Net).cumprod(),
                "SPY": (1 + bt.SPY).cumprod(),
                "Universe equal-weight": (1 + bt.UniverseEW).cumprod()}))
            st.subheader("IC: does the score predict anything?")
            st.dataframe(pd.DataFrame(summ["ic"]).T.round(3), use_container_width=True)
            _ci = summ["ic"].get("Composite", {})
            _tstat = _ci.get("IC/std", float("nan")) * (_ci.get("Periods", 0) ** 0.5)
            st.caption(f"IC t-stat {_tstat:.1f} (above 2 = probably not luck) · "
                       f"hit rate {_ci.get('% periods IC>0', float('nan')):.0f}% of periods IC positive · "
                       "Top-Bottom spread is measured live by your Sunday snapshot log (Top10 minus Bottom10 at 4w).",
                       help="IC = does higher score mean higher future return? t-stat = IC strength "
                            "adjusted for sample size. Hit rate = how often it worked at all.")
            st.subheader("Factor ablation (same Top N, costs, dates)")
            abl = []
            for label, (b, s) in results.items():
                m = s["metrics"]["Strategy (net)"]
                ic = s["ic"].get("Composite", {})
                abl.append({"Setup": label, "CAGR %": round(m["CAGR %"], 1),
                            "Sharpe": round(m["Sharpe"], 2), "Max DD %": round(m["Max DD %"], 1),
                            "IC": round(ic.get("Mean IC", float("nan")), 3),
                            "IC/std": round(ic.get("IC/std", float("nan")), 2),
                            "Beat SPY %": round(m["Beat SPY %"], 0)})
            st.dataframe(pd.DataFrame(abl), hide_index=True, use_container_width=True)
            st.caption("If removing a factor raises IC, that factor is hurting. Delete it or cut its weight.")
            st.subheader("Rebalance frequency test (same composite, buffer on)")
            freq_rows = []
            for reb in (10, 20, 40):
                if reb == bt_reb:
                    fb, fs = bt, summ
                else:
                    (fb, fs), ferr = run_backtest(bt_top, reb, bt_cost_eff, bt_cap,
                                                  bt_max_sector, (0.53, 0.47, 0), hold_buffer, bt_pit)
                    if ferr:
                        continue
                fm = fs["metrics"]["Strategy (net)"]
                freq_rows.append({"Rebalance": f"{reb} sessions",
                                  "Turnover %/rebalance": round(fs["avg_turnover"] * 100),
                                  "Turnover %/year": round(fs["avg_turnover"] * 252 / reb * 100),
                                  "Net CAGR %": round(fm["CAGR %"], 1),
                                  "Sharpe": round(fm["Sharpe"], 2),
                                  "Max DD %": round(fm["Max DD %"], 1),
                                  "Cost drag %": round(fs["cum_cost_drag"], 1)})
            st.dataframe(pd.DataFrame(freq_rows), hide_index=True, use_container_width=True)
            st.caption("Turnover per rebalance rises when you hold longer (more names drift out), "
                       "but turnover per YEAR and cost drag fall. "
                       "2020 carried the old backtest (+26.8% diff) and 2015-2019 underperformed: "
                       "check the splits below before believing any of this.")
            st.subheader("Year by year (no hiding bad years)")
            yearly = bt.groupby(bt.index.year).apply(
                lambda g: pd.Series({
                    "Strategy %": ((1 + g.Net).prod() - 1) * 100,
                    "SPY %": ((1 + g.SPY).prod() - 1) * 100,
                    "Diff %": ((1 + g.Net).prod() - (1 + g.SPY).prod()) * 100,
                    "Tickers available (avg)": g.Available.mean(),
                    "Cut by liquidity": g.LiquidityCut.mean(),
                    "Cut by below-200-day": g.Above200Cut.mean()}),
                include_groups=False)
            st.dataframe(yearly.round(1), use_container_width=True)
            st.subheader("Sensitivity: each weight +/-10% (does a small change break it?)")
            _sens = []
            for _label, _w in [("Base 53/47/0", (0.53, 0.47, 0)), ("Momentum +10%", (0.58, 0.42, 0)),
                               ("Momentum -10%", (0.48, 0.52, 0)), ("Idiosyncratic +10%", (0.48, 0.52, 0)),
                               ("Idiosyncratic -10%", (0.58, 0.42, 0))]:
                if _label.startswith("Base"):
                    _sb, _ss = bt, summ
                else:
                    (_sb, _ss), _se = run_backtest(bt_top, bt_reb, bt_cost_eff, bt_cap,
                                                   bt_max_sector, _w, hold_buffer, True)
                    if _se:
                        continue
                _sens.append({"Weights": _label,
                              "IC": round(_ss["ic"].get("Composite", {}).get("Mean IC", float("nan")), 3),
                              "Net CAGR %": round(_ss["metrics"]["Strategy (net)"]["CAGR %"], 1)})
            st.dataframe(pd.DataFrame(_sens).drop_duplicates(), hide_index=True, use_container_width=True)
            st.caption("If IC flips sign with a 10% weight change, the model is fragile. "
                       "No factor gets added unless its IC is positive out-of-sample (later years it was not tuned on).",
                       help="Out-of-sample = data the model was not tuned on. "
                            "Walk-forward = tune on old years, test on newer untouched years.")
            st.subheader("Walk-forward splits (train/tune earlier, test later untouched)")
            split_rows, splits_positive = [], 0
            for label, lo, hi in [("2015-2019", "2015", "2019"),
                                  ("2020-2022", "2020", "2022"),
                                  ("2023-present", "2023", "2100")]:
                g = bt.loc[lo:hi]
                if len(g) < 3:
                    continue
                m, ms = _bt_metrics(g.Net, g.SPY, bt_reb), _bt_metrics(g.SPY, g.SPY, bt_reb)
                if m["CAGR %"] > ms["CAGR %"]:
                    splits_positive += 1
                split_rows.append({"Split": label, "Strategy CAGR %": round(m["CAGR %"], 1),
                                   "SPY CAGR %": round(ms["CAGR %"], 1),
                                   "Sharpe": round(m["Sharpe"], 2),
                                   "Max DD %": round(m["Max DD %"], 1),
                                   "Beat SPY %": round(m["Beat SPY %"], 0)})
            st.dataframe(pd.DataFrame(split_rows), hide_index=True, use_container_width=True)
            # Verdict: all four must pass, otherwise weak/unproven. No exceptions.
            comp_ic = summ["ic"].get("Composite", {}).get("Mean IC", 0)
            net_m, spy_m = summ["metrics"]["Strategy (net)"], summ["metrics"]["SPY"]
            checks = {"IC > 0.02": comp_ic > 0.02,
                      "Net CAGR > SPY": net_m["CAGR %"] > spy_m["CAGR %"],
                      "Beat SPY > 55% of periods": net_m["Beat SPY %"] > 55,
                      "Positive in 2 of 3 splits": splits_positive >= 2}
            st.write("**Verdict checks:** " + " · ".join(
                f"{'✅' if v else '❌'} {k}" for k, v in checks.items()))
            if all(checks.values()):
                st.success("🟢 **Verdict: PASS** (still an upper bound due to survivorship bias).")
            elif comp_ic < 0.01 and net_m["CAGR %"] > spy_m["CAGR %"]:
                st.error("🔴 **Verdict: likely bias / concentration luck.** It beat SPY but IC is near 0, "
                         "so the score does not predict returns across all stocks. A few lucky top picks "
                         "plus survivorship bias can explain the win. Do not claim it beats the market.")
            else:
                st.warning("🟡 **Verdict: FAIL / NOT PROVEN.** Not all checks pass. "
                           "Treat the score as a sorting tool, not a proven edge.")

st.divider()
pick = st.selectbox("👀 Look closer at one stock", df.head(50).Ticker.tolist())
row = df[df.Ticker == pick].iloc[0]
st.subheader(f"{pick} {row.Company}")
st.write(f"**Score:** {row.Score} · **Setup:** {row.Setup} · **Last 3 months:** {row['3M %']}% · "
         f"**Vs {row.SectorETF} (its sector):** {row['VsSector3M %']:+.1f}% (sector did {row['Sector3M %']:+.1f}%) · "
         f"**Heat meter:** {row.RSI} · **How jumpy:** {row.Volatility}%/yr · **Heads up:** {row['Heads up']}")
vol_txt = f"{row.VolRatio:.2f}x" if pd.notna(row.VolRatio) else "?"
st.write(f"**Entry location:** {row['Vs20MA %']:+.1f}% vs 20-day average · {row['Vs50MA %']:+.1f}% vs 50-day · "
         f"{row['From52WHigh %']:.1f}% from 52-week high · **$ volume:** ${row.AvgDollarVolM:,.0f}M/day · "
         f"**Volume ratio (5d vs prior 20d):** {vol_txt} · **Next earnings:** {row.EarnLabel}")
if pd.notna(row.EarnGrowthPct):
    pe_txt = ""
    if pd.notna(row.ForwardPE) and pd.notna(row.TrailingPE):
        pe_txt = f" · **P/E:** {row.TrailingPE} trailing → {row.ForwardPE} forward"
    cap_txt = " (capped at +50% in the score)" if row.EarnGrowthPct > 50 else ""
    source_txt = f" · Source: {row.EarnSource}" if isinstance(row.EarnSource, str) and row.EarnSource else ""
    rev_txt = f" · **Estimate revisions:** {row.EpsRevPct:+.1f}% (30/90d)" if pd.notna(row.EpsRevPct) else ""
    pead_txt = f" · **PEAD:** {row.PeadPct:+.1f}%" if pd.notna(row.PeadPct) else ""
    st.write(f"**Earnings growth:** {row.EarnGrowthPct:+.1f}% vs a year ago{cap_txt}{pe_txt}{rev_txt}{pead_txt} · **Earnings pts:** {row.EarningsPts:+.1f}{source_txt}")
elif row.EarningsChecked:
    st.write("**Earnings:** checked, but no EPS growth data came back from SEC/TradingView/Yahoo, so its earnings factor is neutral (universe average).")
elif use_earnings:
    st.write("**Earnings:** not in the liquid universe, so its earnings factor is neutral. Bias admitted: illiquid names are excluded from earnings checking.")

detail = get_earnings_detail(pick)
if detail.get("surprise_pct") is not None:
    st.write(f"**Last earnings surprise:** {detail['surprise_pct']:+.1f}% vs Wall Street's guess "
             f"on {detail.get('last_date', '?')}. Big positive surprises often keep drifting up for 60-90 days (PEAD).")
next_earn_str = detail.get("next_date") or (row.NextEarnings if isinstance(row.NextEarnings, str) else None)
if next_earn_str:
    days = (date.fromisoformat(next_earn_str[:10]) - today_et).days
    if 0 <= days <= 21:
        st.warning(f"⚠ **Earnings in {days} day(s)** ({next_earn_str[:10]}). On a 2-6 week hold that report can gap the stock hard either way.")
    elif days > 21:
        st.caption(f"Next earnings: {next_earn_str[:10]} ({days} days away).")

breakdown = pd.DataFrame([
    (f"Momentum 35% (Z {row.Z_mom:+.2f})", row.GainsPts),
    (f"Idiosyncratic alpha 25% (Z {row.Z_idio:+.2f})", row.IdioPts),
    (f"Earnings 25% (Z {row.Z_earn:+.2f})", row.EarningsPts),
    (f"Trend quality 0% default (Z {row.Z_trend:+.2f})", row.TrendPts),
    ("Base", 50), ("TOTAL", row.Score),
], columns=["Part of score", "Points"])
st.dataframe(breakdown, hide_index=True)

if pd.notna(row.ATRdollars) and row.ATRdollars > 0:
    stop_dist = 2 * row.ATRdollars
    risk_dollars = paper_account * risk_pct / 100 * regime["exposure"]
    shares_by_risk = risk_dollars / stop_dist
    shares_by_cash = paper_account / row.Price
    shares = (round(min(shares_by_risk, shares_by_cash), 2) if allow_fractional
              else int(min(shares_by_risk, shares_by_cash) // 1))
    position = shares * row.Price
    st.write(f"**Sizing helper:** 14-day ATR is ${row.ATRdollars:.2f} ({row.ATRpct:.1f}%/day). "
             f"A 2xATR stop sits at **${row.StopPrice:.2f}** ({row.ATRstopPct:.1f}% below). "
             f"Risking {risk_pct:.2f}% (${risk_dollars:,.0f}) of a ${paper_account:,.0f} account = "
             f"**{shares} shares** (~${position:,.0f}, {position / paper_account * 100:.1f}% of account).")
    st.caption("**Exit rules:** sell if RSI > 80, close below the 50-day average, stop hit, or 6 weeks pass. No praying.")
    if shares == 0:
        st.warning("Position is smaller than 1 share at your risk setting, so whole-share buying "
                   "cannot take this trade. Raise risk %, raise account size, or turn on fractional shares.")
    st.caption(f"**Hold buffer rule:** buy top 20, keep holding until it falls out of top "
               f"{int(20 * hold_buffer)}, fails hard filters (below 200-day, earnings blackout), "
               "or sector cap forces it out. This is what cuts turnover.")
    if shares_by_risk > shares_by_cash:
        st.caption("Share count was capped by account size (no leverage), so actual risk is below your target.")

b1, b2 = st.columns(2)
b1.link_button("Open in TradingView", tv_url(pick), use_container_width=True)
b2.link_button("Read recent news", f"https://finance.yahoo.com/quote/{pick}/news", use_container_width=True)
hist = get_hist(pick)
if not hist.empty:
    st.line_chart(hist["Close"])
