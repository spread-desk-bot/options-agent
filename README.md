# Options agent

A credit spread desk that runs on a schedule, messages you on Telegram and
**paper trades by itself** in your Tradier sandbox (fake money). Real-money trades on
Robinhood stay manual.

- **Scanner** narrows the watchlist to setups worth trading (liquidity, trend, HTF levels, IV rank, earnings)
- **Greeks analyst** builds the spread: strikes, width, credit, size, Greeks
- **Risk and journal** watches open positions, fires stop, target and 21-DTE alerts, keeps the journal
- **Main agent** runs the six-check gate and writes the Telegram reports

## Schedule (Eastern time, trading days)

| Run | Time | What you get |
| --- | --- | --- |
| Pre-market | 8:45 AM | Positions, alerts, last night's tickets |
| Lunch | 12:15 PM | A message only if a stop, target or exit date hits |
| After close | 4:30 PM | Full review, scanner results and up to 3 ranked tickets |
| Replies | every 30 min in market hours | Answers to your Telegram messages |

GitHub's scheduler can run a few minutes late. That's expected.

## One-time setup

All keys go in **Settings › Secrets and variables › Actions** in this repo. Never paste them anywhere else.

1. **Telegram bot.** In Telegram, message @BotFather, send `/newbot`, follow the prompts and copy the token.
   Add it as a secret named `TELEGRAM_BOT_TOKEN`.
2. **Your chat ID.** Send your new bot any message. Then go to **Actions › Setup: find my Telegram chat ID › Run workflow**.
   Open the finished run, read the number in its log and add it as a secret named `TELEGRAM_CHAT_ID`.
3. **Tradier.** Copy your sandbox API token and add it as a secret named `TRADIER_TOKEN`.
   Sandbox data is 15 minutes delayed, which is fine for 30 to 45 day spreads.
   To switch to live data later, add a variable (Variables tab) named `TRADIER_ENV` with the value `production`.
4. **Claude (optional).** Add your Anthropic API key as a secret named `ANTHROPIC_API_KEY`.
   Claude then adds a short plain-English read to the top of each report. Without it, reports still go out.
5. **Test it.** Go to **Actions › Options agent › Run workflow**, pick `close` and run it. You should get a Telegram message within a couple of minutes.

## Strategies

Each strategy trades only its own qualifying setups, with its own risk per trade and slots.
Total max loss of everything open can't exceed 60% of the account.

| Strategy | Trades when | Risk per trade | Max open | Exits |
| --- | --- | --- | --- | --- |
| Credit spreads and iron condors | Trend (or flat for condors) with IV rank 30+ (50+ for condors) | 20% | 2 | Stop at -50% of max loss, target 50% of credit, out by 21 DTE |
| Debit spreads | Trend on 1.5x+ volume with IV rank under 50; debit at most half the width | 10% | 1 (shared) | Stop at -50% of debit, target 50% of max profit, out by 21 DTE |
| Butterflies | Sideways with IV rank 30+; debit at most 30% of the wing | 10% | (shared) | Stop at -50% of debit, target +50% of debit, out by 7 DTE |
| Calls and puts | Trend on 1.5x+ volume with IV rank under 50; 0.30 to 0.45 delta; price capped by risk | 10% | 2 | Stop at -50% of premium, target a double, out by 14 DTE |
| Momentum stocks | Listed $1 to $5 stocks, 3x+ volume, $5M+ traded, up 5% to 40%, closed near the high, above the 20-day average | 5% (position capped at 25% of the account) | 2 | Hard stop 4% to 10% under entry, 2R target, out within a week |

Volume and bid/ask rules apply to all of them: 1M+ shares a day on the underlying, open interest and
traded volume on the key option leg, and each leg's bid/ask within $0.05 or 10% of its price (20% under $0.50).

## Paper mode (default)

Set by the `TRADING_MODE` variable (Settings › Secrets and variables › Actions › Variables). Default is `paper`.

- After the close, the desk ranks tickets that pass all six checks.
- At the 12:15 PM run the next day it re-prices them with fresh data and places the best ones
  in the Tradier sandbox as limit orders good for the day, up to the 2-position limit.
- Every 30 minutes in market hours it checks fills, stops, targets and the 21-DTE exit, and
  places closing orders on its own. Every fill and close is messaged to you and logged in the journal.
- Size is based on your real account (starting capital + deposits + realized P&L), not the sandbox's $100,000.
- Paper mode refuses to run against anything but the sandbox. Set `TRADING_MODE` to `alerts` for recommend-only.
- Run **Actions › Options agent › Run workflow › paper-check** to confirm the sandbox accepts orders
  (preview only, nothing is placed).

## Website

The workflow publishes `site/index.html` plus the latest `docs/state.json` to the public repo
`options-desk-site` after every run, served by GitHub Pages. It needs a secret named
`SITE_DEPLOY_TOKEN`: a fine-grained GitHub token with Contents read/write on `options-desk-site` only.
The site shows dashboard numbers only. Code, keys and the database stay in this private repo.

## Telegram commands

```
status                                   open positions, P&L and risk
filled IWM 213/212 put 0.32              log a bull put fill (add x2 for 2 contracts)
filled PLTR 205/206 call 0.36            log a bear call fill
filled SPY condor 555/560/590/595 1.10   log an iron condor fill
closed IWM 0.16                          log a close at that debit (or: closed 3 0.16 by id)
deposit 100                              add money to the account
QQQ                                      quick read on any ticker
help                                     this list
```

If a fill doesn't match a recent ticket, add the expiration at the end: `filled IWM 213/212 put 0.32 2027-01-08`.

## Rules (agent/config.py)

| Rule | Setting |
| --- | --- |
| Risk per trade | 20% of book equity (starting capital + deposits + realized P&L). Change with the `RISK_PER_TRADE_PCT` variable |
| Open positions | 2 max, not the same sector and direction |
| Stop | Close when down 50% of max loss |
| Target | Close at 50% of the credit |
| Time exit | By 21 days to expiration |
| Entry | 30 to 45 DTE, short strike 0.20 to 0.30 delta |
| Strike buffer | Beyond the nearest weekly support (puts) or resistance (calls), and at least 0.6x the expected move away |
| Credit | At least 20% of the spread width |
| IV | IV rank 30+ to sell; iron condors need 50+ and a neutral trend |
| Earnings | No position through earnings. A stock with an unknown earnings date is blocked |
| Drawdown | Alert below $350, trading continues at normal size |

IV rank needs about 30 trading days of stored IV readings. Until then the desk uses
historical volatility rank as a stand-in and labels it "HV proxy".

## Data

`data/agent.db` holds positions, tickets and the journal. `docs/state.json` is a snapshot for the dashboard.
Both are committed back to this repo after each run, so the history is saved.

## Running tests

```
pip install -r requirements-dev.txt
python -m pytest
```

Analysis only, not financial advice.


## Strategy updates (Dec 15)

- **Scorecard:** every strategy shows win rate, the win rate it needs to break even, per-trade average, profit factor and average slippage (fill vs planned price). The overview has the side-by-side table.
- **Credit spreads:** credit at least 25% of the width; stop when down 1x the credit or 50% of max loss, whichever comes first; target 50% of the credit. Break-even win rate about 67%.
- **Momentum:** watchlist at 8:30 AM from yesterday's strongest closers, plus gappers at the open. Entries only on a break above the 9:30-10:00 opening-range high, above VWAP, volume pace 2x+, no more than 3% past the break, 10:00 AM to 2:30 PM. Stop under the range low (4-10%), a resting stop order at the broker, 2R target.
- **Debit spreads:** 15% risk per trade, 2 slots.
- **0DTE (paper):** SPY/QQQ $1-wide debit spreads expiring today, 10:00 AM-1:30 PM, after an opening-range break with VWAP and the daily trend. 10% risk, 1 slot, +50%/-50% of the debit, flat by 3:30 PM.

- **Extended hours (stocks only):** from 7:00 to 9:24 AM and 4:00 to 7:55 PM the bot checks open momentum stocks. If one reaches its target or falls through its stop, it pulls the resting stop and sells with a limit order sent to that session (extended sessions take limit orders only, and stop orders don't fire outside 9:30 to 4:00). An unfilled order expires at the end of the session and the resting stop goes back in.

- **Paper fills on live prices:** the sandbox fills orders against its own 15-minute-old prices, so its fill prices are ignored. An entry fills when the live market reaches the limit (at the market if the far side crosses it, at the limit after two minutes if only the mid does) and an exit fills at the live bid or ask when it's sent. Orders still go to the sandbox as a mirror. Trades filled the old way are left out of the scorecard.

- **Scaled exits (agent/ladder.py):** R = initial risk. Sell 40% at +1R and move the stop to breakeven, 20% at +2R (stop to +1R), 20% at +3R (stop to +2R); the last 20% trails 1R under its best level up to a cap (+5R stocks, 95% of max profit for spreads, +300% for long options). One or two contracts can't be split, so they get the stop steps only. Credit spreads: stop to breakeven at +25% of the credit (40% closed if 3+ contracts), the 50% target closes the rest. Banked partial P&L counts in the account and the scorecard.

### Scaled exits by % gain (Dec 16)
Take-profits are now set by how much the trade is up, not by its initial risk. Stocks sell 40% at +10%, 20% at +20% and 20% at +30%, with the stop stepping to breakeven, then +10%, then +20%. The last 20% trails 10% under its high, capped at +50%. Options use the same split at +25%, +50% and +75% of the premium paid; spread stages never go past 35/60/85% of max profit. Open positions from the old R ladder were moved over on the next run.

### Strategy rebuild from the backtests (Dec 17)
The backtester in `backtest/` pulls Tradier history (daily since 2005, 40 days of 5- and 15-minute bars, 20 days of 1-minute bars) and tests every strategy with a range of rule changes. What changed in the bot:
- **SPY/QQQ ORB** replaces the old 0DTE rules: 10:00 to 11:30 AM, only when the 5-minute break past the 30-minute opening range (on the VWAP side), the 15-minute trend (close vs 20 EMA) and the daily trend (close vs 20-day average) all agree. $1-wide same-day debit spread, stop -50%, no profit cap, out by 3:30 PM, one per ticker per day.
- **Swing call spreads** on SPY/QQQ: above the 200-day average, on a 2-day RSI under 10 or a 20-day high in an uptrend. About 45 days out, long strike just under the price, $2 to $3 wide. Stop -50%, target +100%, out after about 20 trading days.
- **Paused** (no edge in the tests): momentum stocks, credit spreads, debit spreads and calls/puts on single stocks, bearish swing trades. `ACTIVE_SLEEVES` turns sleeves back on.
