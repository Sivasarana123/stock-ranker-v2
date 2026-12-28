StockRanker V2
Research / forward snapshot testing only. Not paper trading, not real trading, not financial advice.

Run
pip install -r requirements.txt
streamlit run app_v2.py
First load downloads S&P 500 prices (Yahoo Finance) and earnings (SEC EDGAR), cached 1 hour.
Backtest prices and Wikipedia membership cached 24 hours. Sliders do not re-download.

What V2 adds over V1
Same core score: 50 + 20 x (40% Momentum Z + 35% Idiosyncratic Z + 25% Earnings Z + 0% Trend Z).

Point-in-time S&P 500 membership in backtest, delisted names included when Yahoo still has data,
missing % shown, survivorship warning if bias remains. Entry next trading day close, no lookahead.
Walk-forward splits 2015-2019 / 2020-2022 / 2023-present, IC, IC t-stat, hit rate,
net CAGR vs SPY, Sharpe, max drawdown. Verdict PASS only if IC > 0.02, net CAGR > SPY,
beat SPY > 55% of periods, positive in 2 of 3 splits. Otherwise FAIL / NOT PROVEN.
Transaction cost (default 0.10%/side) + slippage (default 0.05%/side) sliders,
turnover and cost drag shown, short borrow estimate (default 0.50%/yr), gross and net returns.
Portfolio tab: Top 30 long / Bottom 30 short baskets, equal or score weight,
sector cap 20%, single name cap 5%, beta, sector exposure, sector-neutral option.
Risk: correlation warning over 0.60, portfolio volatility estimate, VaR tooltip,
drawdown chart, worst period/month, ATR sizing, regime exposure.
Overfitting: combinations-tried counter, Reset to V1 defaults, weight +/-10% sensitivity table.
Execution: next-day-close entry, liquidity filters, position over 1% of daily volume warning,
earnings blackout including unknown dates.
Kill-the-model tab: survivorship, lookahead, costs, one year, sector bet, IC, concentration checks.
Snapshot compatibility
Sunday snapshot is unchanged from V1: Top10 + Bottom10 (diversified, max 2 per sector) + SPY,
same columns plus Sector, Regime, VIX. Old V1 logs upload and score Top/Bottom/SPY at 2w/4w/6w.
Duplicate SnapshotDate+Group+Ticker rows are dropped.

Honest limits
Free data only (Yahoo, SEC EDGAR, Wikipedia). Yahoo deletes many delisted tickers, so
point-in-time is less biased, not bias-free. Backtest earnings factor is OFF: free
point-in-time earnings history with filed dates is not available, and faking it is lookahead.
Do not claim the model is profitable if the verdict says FAIL / NOT PROVEN.

