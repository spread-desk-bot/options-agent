"""All the rules and settings in one place.

Hard trading rules live here as plain numbers. The AI never changes them;
it only explains and summarizes what these rules already decided.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Rules:
    # Account
    starting_capital: float = 500.0
    # Share of account equity a single trade may risk (max loss).
    # The owner chose 20%. At $500, 10% ($50) blocks almost every 1-wide spread,
    # since those usually risk $65 to $80.
    risk_per_trade_pct: float = field(default_factory=lambda: _env_float("RISK_PER_TRADE_PCT", 0.20))
    max_open_positions: int = 2
    drawdown_alert_level: float = 350.0  # alert only, trading continues at normal size

    # Exits
    stop_loss_pct_of_max_loss: float = 0.50  # close when down 50% of max loss...
    stop_loss_mult_of_credit: float = 1.0    # ...or when down 1x the credit (spread costs 2x), whichever comes first
    profit_target_pct_of_credit: float = 0.50  # close at 50% of credit collected
    exit_dte: int = 21  # exit or roll by 21 days to expiration

    # Entry
    min_dte: int = 30
    max_dte: int = 45
    target_dte: int = 38
    short_delta_min: float = 0.20
    short_delta_max: float = 0.30
    allowed_widths: tuple = (0.5, 1.0, 2.0, 2.5, 5.0)
    # Collect at least 25% of the width. The 1x-credit stop is what fixes the math: a 50% target
    # against a 1x-credit loss breaks even at a 67% win rate, whatever the credit, against about
    # 82% under the old half-max-loss stop. 30% was tested but blocks most strikes at 0.20-0.30 delta.
    min_credit_to_width: float = 0.25
    # Short strike must sit at least this many expected moves (1 standard deviation) away.
    # A 0.20 to 0.30 delta strike sits roughly 0.5 to 0.85 expected moves out, so "fully
    # outside the expected move" (1.0) would contradict the delta band. 0.6 keeps both.
    min_em_multiple: float = 0.6

    # Volatility
    min_iv_rank: float = 30.0  # sell premium only when IV is elevated
    condor_min_iv_rank: float = 50.0  # iron condors need IV this high and a neutral bias

    # Liquidity (starting values; tune once paper trading shows real fills)
    min_underlying_price: float = 15.0
    min_avg_volume: float = 1_000_000
    min_short_leg_oi: int = 100
    min_long_leg_oi: int = 50
    min_natural_to_mid: float = 0.70  # natural credit must be at least 70% of mid credit


RULES = Rules()


# Strategy sleeves. Each trades only its own setups, with its own risk per trade and slots.
SLEEVES: dict[str, dict] = {
    # Only the backtested setup: QQQ/IWM bear call spreads when overbought in a downtrend.
    "credit": {"label": "Bear call spreads", "risk_pct": _env_float("CREDIT_RISK_PCT", 0.20), "max_positions": 1},
    "debit": {"label": "Debit spreads and butterflies", "risk_pct": _env_float("DEBIT_RISK_PCT", 0.15),
              "max_positions": 2},
    "options": {"label": "Calls and puts", "risk_pct": _env_float("OPTIONS_RISK_PCT", 0.10), "max_positions": 2},
    "momentum": {"label": "Momentum stocks", "risk_pct": _env_float("MOMENTUM_RISK_PCT", 0.05), "max_positions": 2,
                 "max_position_pct": 0.25},
    # Same-day SPY/QQQ opening range breakout. 10% so one $1-wide near-the-money spread fits at ~$500.
    # $150 each of the ~$475 account goes to the ORB and the swing spreads (about 32% apiece).
    # One SPY and one QQQ trade can be open together, each up to the budget (sized down to fit
    # the total-risk limit when other trades are open).
    "zerodte": {"label": "SPY/QQQ ORB", "risk_pct": _env_float("ZERODTE_RISK_PCT", 0.32), "max_positions": 2},
    # SPY/QQQ swing call spreads, about 45 days out. A $3-wide spread costs ~$150; the stop is -50%.
    # The same ORB signal on SPY with one same-day call or put: bigger wins, fewer winners.
    "orblong": {"label": "SPY ORB calls/puts", "risk_pct": _env_float("ORBLONG_RISK_PCT", 0.30), "max_positions": 1},
    # The ORB signal on 3x ETF shares (UPRO/SPXU, TQQQ/SQQQ). Risk is the 3% stop, so this is small.
    "lev3x": {"label": "3x ETF ORB", "risk_pct": _env_float("LEV3X_RISK_PCT", 0.05), "max_positions": 2},
    "swing": {"label": "Swing call spreads", "risk_pct": _env_float("SWING_RISK_PCT", 0.32), "max_positions": 1},
}
# Which sleeves open new trades. Open positions in other sleeves are still managed to their exits.
# Backtest (Dec 2026): momentum, bearish swings and single-stock spreads showed no edge.
# 3x ETF ORB (lev3x) paused Dec 26: about +0.7% a trading day in the account backtest, not worth it.
ACTIVE_SLEEVES = set(os.environ.get("ACTIVE_SLEEVES", "zerodte,orblong,swing,credit").replace(" ", "").split(","))
TOTAL_RISK_PCT = _env_float("TOTAL_RISK_PCT", 0.40)  # max loss of everything open, as a share of the account

# Same-day ORB limits (account backtest, Oct 21 to Dec 22 2026: the old 65%-total rules had four days
# of -24% to -29% and a 98% chance of a 40% drawdown in six months at half the modeled edge; these
# limits: worst day -11%, 15%).
SAMEDAY_SLEEVES = ("zerodte", "orblong", "lev3x")
SIGNAL_RISK_PCT = _env_float("SIGNAL_RISK_PCT", 0.20)      # one breakout: spread + call + 3x ETF together
SAME_DIR_RISK_PCT = _env_float("SAME_DIR_RISK_PCT", 0.30)  # SPY and QQQ breaking the same way, together
MAX_SAMEDAY_OPEN = int(_env_float("MAX_SAMEDAY_OPEN", 3))  # same-day trades open at once
DAY_STOP_PCT = _env_float("DAY_STOP_PCT", 0.10)            # down this much today: no new trades until tomorrow


@dataclass(frozen=True)
class Liquidity:
    """Volume and bid/ask rules that apply to every strategy."""
    min_avg_volume: float = 1_000_000          # underlying, 20-day average shares
    min_rel_volume_directional: float = 1.5    # today's volume vs average, for debit spreads and calls/puts
    min_rel_volume_momentum: float = 3.0
    min_leg_oi: int = 100                      # key option leg
    min_other_leg_oi: int = 50
    min_key_leg_volume: int = 10               # contracts traded today on the key leg
    max_leg_spread_abs: float = 0.05           # a leg passes if its bid/ask is within $0.05...
    max_leg_spread_pct: float = 0.10           # ...or within 10% of its mid
    max_leg_spread_pct_cheap: float = 0.20     # options under $0.50 get 20%
    max_debit_natural_to_mid: float = 1.30     # paying the ask on a debit trade can cost at most 30% over mid
    momentum_min_dollar_volume: float = 5_000_000
    momentum_max_stock_spread_pct: float = 0.01


LIQ = Liquidity()


# Watchlist: liquid ETFs plus the movers universe.
# sector groups drive the correlation check (same sector + same direction is blocked).
WATCHLIST: dict[str, str] = {
    # ETFs
    "SPY": "index",
    "QQQ": "index",
    "IWM": "index",
    "DIA": "index",
    "XLF": "financials",
    "XLE": "energy",
    "XLK": "tech",
    # AI and semis
    "NVDA": "semis",
    "AMD": "semis",
    "SMCI": "semis",
    "PLTR": "ai_software",
    # Quantum
    "IONQ": "quantum",
    "RGTI": "quantum",
    # Crypto and miners
    "COIN": "crypto",
    "MSTR": "crypto",
    "MARA": "crypto",
    "RIOT": "crypto",
    # Nuclear and power
    "OKLO": "nuclear",
    "SMR": "nuclear",
    "CEG": "nuclear",
    # EV and autonomy
    "TSLA": "ev",
    "RIVN": "ev",
}

ETFS = {"SPY", "QQQ", "IWM", "DIA", "XLF", "XLE", "XLK"}


@dataclass(frozen=True)
class Secrets:
    tradier_token: str = os.environ.get("TRADIER_TOKEN", "")
    tradier_env: str = os.environ.get("TRADIER_ENV", "sandbox")  # sandbox or production
    tradier_data_token: str = ""  # live brokerage token, used read-only for real-time prices
    telegram_bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = os.environ.get("TELEGRAM_CHAT_ID", "")
    anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "")
    anthropic_model: str = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    finnhub_key: str = os.environ.get("FINNHUB_KEY", "")


def secrets() -> Secrets:
    return Secrets(
        tradier_token=os.environ.get("TRADIER_TOKEN", ""),
        tradier_env=os.environ.get("TRADIER_ENV", "sandbox"),
        tradier_data_token=os.environ.get("TRADIER_DATA_TOKEN", ""),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        anthropic_model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
        finnhub_key=os.environ.get("FINNHUB_KEY", ""),
    )


DB_PATH = os.environ.get("AGENT_DB", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "agent.db"))
STATE_PATH = os.environ.get("AGENT_STATE", os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs", "state.json"))
