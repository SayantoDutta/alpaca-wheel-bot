#!/usr/bin/env python3
"""
Wheel Strategy Bot — NVDA on Alpaca Paper Trading
=================================================
Stages:
  1  →  Sell cash-secured put (CSP)   ~0.25 delta, 14-28 DTE
  2  →  Sell covered call (CC)        ~0.25 delta, 14-28 DTE, above cost basis

Features:
  • Delta-based strike selection (not just % OTM)
  • IV Rank filter — only opens when IV Rank ≥ 30
  • Earnings avoidance — never hold through earnings
  • 50% profit early-close + 5-day re-entry wait
  • 2× premium max-loss cut
  • Delta-roll if short option goes deep ITM (delta ≥ 0.70)
  • US market holiday calendar
  • IST-aware scheduling (runs overnight for India)
  • Full state persistence across restarts
  • Daily summary at 3:50 PM ET
"""

import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Optional

import pytz
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ─── PATHS ────────────────────────────────────────────────────────────────────

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
STATE_FILE  = os.path.join(BASE_DIR, "state.json")
LOG_FILE    = os.path.join(BASE_DIR, "wheel_bot.log")

# ─── CONFIG (from environment) ────────────────────────────────────────────────

API_KEY    = os.getenv("ALPACA_API_KEY")
API_SECRET = os.getenv("ALPACA_API_SECRET")
BASE_URL   = os.getenv("ALPACA_ENDPOINT", "https://paper-api.alpaca.markets/v2")
DATA_URL      = "https://data.alpaca.markets/v2"        # stocks/quotes
OPT_DATA_URL  = "https://data.alpaca.markets/v1beta1"   # options snapshots

if not API_KEY or not API_SECRET:
    raise RuntimeError(
        "ALPACA_API_KEY and ALPACA_API_SECRET must be set in the environment "
        "or in a .env file. See .env.example."
    )

HEADERS = {
    "APCA-API-KEY-ID":     API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
    "Content-Type":        "application/json",
}

# ─── TIMEZONES ────────────────────────────────────────────────────────────────

ET  = pytz.timezone("America/New_York")
IST = pytz.timezone("Asia/Kolkata")

# ─── STRATEGY SYMBOL ──────────────────────────────────────────────────────────

SYMBOL = os.getenv("WHEEL_SYMBOL", "NVDA")

# ─── STRATEGY PARAMETERS ──────────────────────────────────────────────────────

PUT_DELTA_TARGET   = 0.25   # Ideal abs(delta) for cash-secured puts
CALL_DELTA_TARGET  = 0.25   # Ideal abs(delta) for covered calls
DELTA_BAND         = 0.10   # Accept deltas in [target ± band]
MIN_DTE            = 14     # Minimum days to expiration
MAX_DTE            = 28     # Maximum days to expiration
PROFIT_TAKE_PCT    = 0.50   # Close early if unrealised gain ≥ 50% of premium
MAX_LOSS_MULT      = 2.0    # Close if unrealised loss ≥ 2× premium received
ROLL_DELTA_THRESH  = 0.70   # Roll/close if abs(delta) reaches this
MIN_IV_RANK        = 30     # Don't open if IV Rank < 30 (bad risk/reward)
MIN_PREMIUM_PCT    = 0.01   # Premium must be ≥ 1% of strike (annualised filter)
ROLL_WAIT_DAYS     = 5      # Days to wait after 50%-profit early-close
EARNINGS_BUFFER    = 5      # Don't hold an option within N days of earnings

# ─── NVDA EARNINGS DATES (update each quarter) ────────────────────────────────
# NVDA reports quarterly ~Feb, May, Aug, Nov

NVDA_EARNINGS = [
    date(2026, 5, 27),    # Q1 FY2027 (estimated)
    date(2026, 8, 26),    # Q2 FY2027 (estimated)
    date(2026, 11, 18),   # Q3 FY2027 (estimated)
    date(2027, 2, 24),    # Q4 FY2027 (estimated)
]

# ─── US MARKET HOLIDAYS 2026 ──────────────────────────────────────────────────

US_HOLIDAYS = {
    date(2026, 1, 1),   # New Year's Day
    date(2026, 1, 19),  # MLK Day
    date(2026, 2, 16),  # Presidents' Day
    date(2026, 4, 3),   # Good Friday
    date(2026, 5, 25),  # Memorial Day
    date(2026, 7, 3),   # Independence Day (observed)
    date(2026, 9, 7),   # Labor Day
    date(2026, 11, 26), # Thanksgiving
    date(2026, 12, 25), # Christmas Day
}

# ─── LOGGING ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("wheel")

# ─── MARKET CLOCK ─────────────────────────────────────────────────────────────

def is_market_open() -> bool:
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False
    if now.date() in US_HOLIDAYS:
        return False
    open_  = now.replace(hour=9,  minute=30, second=0, microsecond=0)
    close_ = now.replace(hour=16, minute=0,  second=0, microsecond=0)
    return open_ <= now < close_


def is_summary_window() -> bool:
    """3:50–4:00 PM ET — generate daily summary once."""
    now = datetime.now(ET)
    return now.hour == 15 and now.minute >= 50


def seconds_to_next_open() -> int:
    now = datetime.now(ET)
    for delta in range(1, 8):
        candidate = (now + timedelta(days=delta)).date()
        if candidate.weekday() < 5 and candidate not in US_HOLIDAYS:
            open_dt = ET.localize(
                datetime(candidate.year, candidate.month, candidate.day, 9, 30)
            )
            return max(0, int((open_dt - now).total_seconds()))
    return 86400

# ─── STATE ────────────────────────────────────────────────────────────────────

_DEFAULT_STATE: dict = {
    "stage": 1,                         # 1 = selling puts, 2 = selling calls
    "option_symbol":      None,         # active short option OCC symbol
    "option_type":        None,         # "put" | "call"
    "option_premium":     0.0,          # credit received per share (×100 = contract)
    "option_expiration":  None,         # ISO date string
    "shares_qty":         0,
    "shares_cost_basis":  0.0,          # avg entry price of shares
    "total_premium":      0.0,          # cumulative premium collected (realised)
    "cycle_count":        0,
    "roll_wait_until":    None,         # ISO date — wait before re-entering
    "iv_history":         [],           # [{date, iv}, ...] rolling 252 entries
    "last_summary_date":  None,
}


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        saved = json.load(open(STATE_FILE))
        return {**_DEFAULT_STATE, **saved}
    return _DEFAULT_STATE.copy()


def save_state(s: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=2, default=str)

# ─── ALPACA REST HELPERS ──────────────────────────────────────────────────────

def _get(path: str, params: dict = None, base: str = BASE_URL) -> dict:
    r = requests.get(f"{base}{path}", headers=HEADERS, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def _post(path: str, body: dict) -> dict:
    r = requests.post(f"{BASE_URL}{path}", headers=HEADERS, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def get_account() -> dict:
    return _get("/account")


def get_positions() -> list:
    return _get("/positions")


def get_open_orders() -> list:
    return _get("/orders", {"status": "open", "limit": 100})


def get_position(symbol: str) -> Optional[dict]:
    try:
        return _get(f"/positions/{symbol}")
    except requests.HTTPError as e:
        if e.response.status_code == 404:
            return None
        raise


def get_nvda_price() -> float:
    data = _get(f"/stocks/{SYMBOL}/quotes/latest", base=DATA_URL)
    q = data["quote"]
    return round((q["ap"] + q["bp"]) / 2, 2)

# ─── OPTIONS CHAIN ────────────────────────────────────────────────────────────

def get_options_chain(opt_type: str) -> list:
    """
    Returns list of option snapshots filtered by DTE and basic validity.
    Each entry: {symbol, strike, expiration, dte, delta, iv, bid, ask, mid}
    """
    today = date.today()
    exp_min = (today + timedelta(days=MIN_DTE)).isoformat()
    exp_max = (today + timedelta(days=MAX_DTE)).isoformat()

    contracts_resp = _get("/options/contracts", {
        "underlying_symbols": SYMBOL,
        "type":               opt_type,
        "expiration_date_gte": exp_min,
        "expiration_date_lte": exp_max,
        "status":             "active",
        "limit":              1000,
    })
    contracts = contracts_resp.get("option_contracts", [])
    if not contracts:
        return []

    sym_list = [c["symbol"] for c in contracts]
    snapshots: dict = {}
    for i in range(0, len(sym_list), 100):
        batch = sym_list[i:i + 100]
        snap = _get(
            "/options/snapshots",
            {"symbols": ",".join(batch), "feed": "indicative", "limit": 100},
            base=OPT_DATA_URL,
        ).get("snapshots", {})
        snapshots.update(snap)

    result = []
    for c in contracts:
        sym  = c["symbol"]
        snap = snapshots.get(sym, {})
        g    = snap.get("greeks", {})
        q    = snap.get("latestQuote", {})

        delta = g.get("delta")
        iv    = snap.get("impliedVolatility")
        bid   = q.get("bp", 0) or 0
        ask   = q.get("ap", 0) or 0

        if delta is None or iv is None or bid <= 0:
            continue

        exp_date = date.fromisoformat(c["expiration_date"])
        dte = (exp_date - today).days
        mid = round((bid + ask) / 2, 2)

        result.append({
            "symbol":     sym,
            "strike":     float(c["strike_price"]),
            "expiration": c["expiration_date"],
            "dte":        dte,
            "delta":      float(delta),
            "iv":         float(iv),
            "bid":        float(bid),
            "ask":        float(ask),
            "mid":        mid,
        })

    return result


def get_option_snapshot(occ_symbol: str) -> dict:
    """Fetch live greeks + quote for a single option."""
    data = _get(
        "/options/snapshots",
        {"symbols": occ_symbol, "feed": "indicative"},
        base=OPT_DATA_URL,
    )
    return data.get("snapshots", {}).get(occ_symbol, {})

# ─── IV RANK ──────────────────────────────────────────────────────────────────

def iv_rank(current_iv: float, history: list) -> float:
    """
    IV Rank = (current − 52w_low) / (52w_high − 52w_low) × 100
    Returns −1 if fewer than 10 data points.
    """
    if len(history) < 10:
        return -1.0
    ivs   = [h["iv"] for h in history[-252:]]
    lo, hi = min(ivs), max(ivs)
    if hi == lo:
        return 50.0
    return round(((current_iv - lo) / (hi - lo)) * 100, 1)


def record_iv(state: dict, chain: list) -> None:
    """Store today's average IV from the near-term options chain."""
    if not chain:
        return
    sample  = chain[:min(10, len(chain))]
    avg_iv  = sum(c["iv"] for c in sample) / len(sample)
    today   = date.today().isoformat()
    history = state["iv_history"]
    if not history or history[-1]["date"] != today:
        history.append({"date": today, "iv": round(avg_iv, 4)})
        state["iv_history"] = history[-252:]

# ─── EARNINGS GUARD ───────────────────────────────────────────────────────────

def crosses_earnings(expiration_str: str) -> bool:
    """True if any earnings date falls within EARNINGS_BUFFER days before expiry."""
    exp = date.fromisoformat(expiration_str)
    today = date.today()
    for e in NVDA_EARNINGS:
        if today <= e <= exp + timedelta(days=EARNINGS_BUFFER):
            return True
    return False

# ─── STRIKE SELECTION ────────────────────────────────────────────────────────

def find_best_put(state: dict, cash: float) -> Optional[dict]:
    chain = get_options_chain("put")
    valid = []
    for opt in chain:
        delta_abs = abs(opt["delta"])
        if not (PUT_DELTA_TARGET - DELTA_BAND <= delta_abs <= PUT_DELTA_TARGET + DELTA_BAND):
            continue
        if opt["strike"] * 100 > cash:
            continue
        if crosses_earnings(opt["expiration"]):
            continue
        if opt["mid"] < opt["strike"] * MIN_PREMIUM_PCT:
            continue
        valid.append(opt)

    if not valid:
        return None
    valid.sort(key=lambda x: abs(abs(x["delta"]) - PUT_DELTA_TARGET))
    return valid[0]


def find_best_call(state: dict) -> Optional[dict]:
    cost_basis = state["shares_cost_basis"]
    chain = get_options_chain("call")
    valid = []
    for opt in chain:
        delta_abs = abs(opt["delta"])
        if not (CALL_DELTA_TARGET - DELTA_BAND <= delta_abs <= CALL_DELTA_TARGET + DELTA_BAND):
            continue
        if opt["strike"] < cost_basis:
            continue
        if crosses_earnings(opt["expiration"]):
            continue
        if opt["mid"] < opt["strike"] * MIN_PREMIUM_PCT:
            continue
        valid.append(opt)

    if not valid:
        return None
    valid.sort(key=lambda x: abs(abs(x["delta"]) - CALL_DELTA_TARGET))
    return valid[0]

# ─── ORDER HELPERS ────────────────────────────────────────────────────────────

def sell_to_open(opt: dict) -> dict:
    limit = round(opt["bid"] * 0.97, 2)
    limit = max(limit, round(opt["mid"] - 0.05, 2))
    body  = {
        "symbol":      opt["symbol"],
        "qty":         "1",
        "side":        "sell",
        "type":        "limit",
        "limit_price": str(limit),
        "time_in_force": "day",
    }
    log.info(f"STO  {opt['symbol']}  limit=${limit}  delta={opt['delta']:.2f}  "
             f"DTE={opt['dte']}  IV={opt['iv']:.1%}")
    return _post("/orders", body)


def buy_to_close(occ_symbol: str, snap: dict) -> dict:
    q   = snap.get("latestQuote", {})
    bid = q.get("bp", 0) or 0
    ask = q.get("ap", bid * 1.5) or bid * 1.5
    limit = round(min(ask, (bid + ask) / 2 * 1.05), 2)
    limit = max(limit, 0.01)
    body  = {
        "symbol":      occ_symbol,
        "qty":         "1",
        "side":        "buy",
        "type":        "limit",
        "limit_price": str(limit),
        "time_in_force": "day",
    }
    log.info(f"BTC  {occ_symbol}  limit=${limit}")
    return _post("/orders", body)

# ─── DAILY SUMMARY ───────────────────────────────────────────────────────────

def daily_summary(state: dict) -> None:
    acc    = get_account()
    equity = float(acc["equity"])
    cash   = float(acc["cash"])
    start  = float(os.getenv("WHEEL_STARTING_EQUITY", "10000"))
    ret_pct = (equity - start) / start * 100

    now_et  = datetime.now(ET)
    now_ist = datetime.now(IST)

    stage_label = "Stage 1 — Selling Cash-Secured Puts" if state["stage"] == 1 \
                  else "Stage 2 — Selling Covered Calls"

    lines = [
        "",
        "╔══════════════════════════════════════════════════════════╗",
        "║          WHEEL STRATEGY — DAILY SUMMARY                 ║",
        "╠══════════════════════════════════════════════════════════╣",
        f"  Date (ET)  : {now_et.strftime('%Y-%m-%d %H:%M')}",
        f"  Date (IST) : {now_ist.strftime('%Y-%m-%d %H:%M')}",
        f"  Symbol     : {SYMBOL}",
        f"  Stage      : {stage_label}",
        f"  Cycle #    : {state['cycle_count']}",
        "──────────────────────────────────────────────────────────",
        f"  Account Equity       : ${equity:>10,.2f}",
        f"  Cash Available       : ${cash:>10,.2f}",
        f"  Total Premium Earned : ${state['total_premium']:>10,.2f}",
        f"  Net Return           : {ret_pct:>+.2f}%",
    ]

    if state["stage"] == 2 and state["shares_qty"]:
        adj = state["shares_cost_basis"] - (state["total_premium"] / state["shares_qty"])
        lines += [
            "──────────────────────────────────────────────────────────",
            f"  Shares Held  : {state['shares_qty']} × {SYMBOL}",
            f"  Cost Basis   : ${state['shares_cost_basis']:.2f} / share",
            f"  Adj. Basis   : ${adj:.2f} / share  (after premiums)",
        ]

    if state["option_symbol"]:
        lines += [
            "──────────────────────────────────────────────────────────",
            f"  Active Option   : {state['option_symbol']}",
            f"  Type            : {state['option_type'].upper()}",
            f"  Premium Received: ${state['option_premium']:.2f} / share  (${state['option_premium']*100:.2f} / contract)",
            f"  Expiration      : {state['option_expiration']}",
        ]

    lines += ["╚══════════════════════════════════════════════════════════╝", ""]
    log.info("\n".join(lines))

    state["last_summary_date"] = date.today().isoformat()

# ─── CORE STRATEGY TICK ───────────────────────────────────────────────────────

def run_tick() -> None:
    """
    Called every 15 minutes during market hours.
    Loads state → checks positions → acts → saves state.
    """
    state = load_state()
    log.info(f"Tick | Stage={state['stage']} | {datetime.now(ET).strftime('%H:%M ET')} / {datetime.now(IST).strftime('%H:%M IST')}")

    try:
        sample_chain = get_options_chain("put")
        record_iv(state, sample_chain)
    except Exception as ex:
        log.warning(f"IV history update failed: {ex}")

    open_orders = get_open_orders()
    pending_option_orders = [
        o for o in open_orders
        if SYMBOL in o.get("symbol", "") and o.get("asset_class") == "us_option"
    ]
    if pending_option_orders:
        log.info(f"Pending option order exists — {pending_option_orders[0]['symbol']}. Skipping tick.")
        save_state(state)
        return

    if state["option_symbol"]:
        pos  = get_position(state["option_symbol"])

        if pos is None:
            prem = state["option_premium"]
            log.info(f"Option position gone: {state['option_symbol']}. Locking premium ${prem:.2f}/sh.")

            if state["stage"] == 1:
                share_pos = get_position(SYMBOL)
                if share_pos and int(float(share_pos.get("qty", 0))) >= 100:
                    state["stage"]             = 2
                    state["shares_qty"]        = int(float(share_pos["qty"]))
                    state["shares_cost_basis"] = float(share_pos["avg_entry_price"])
                    state["option_symbol"]     = None
                    state["option_premium"]    = 0.0
                    log.info(f"ASSIGNED → {state['shares_qty']} shares @ ${state['shares_cost_basis']:.2f}. Now Stage 2.")
                else:
                    state["total_premium"]  += prem * 100
                    state["option_symbol"]   = None
                    state["option_premium"]  = 0.0
                    log.info(f"Put expired worthless. Total premium: ${state['total_premium']:.2f}")

            elif state["stage"] == 2:
                share_pos = get_position(SYMBOL)
                if share_pos is None:
                    state["total_premium"] += prem * 100
                    state["stage"]          = 1
                    state["shares_qty"]     = 0
                    state["shares_cost_basis"] = 0.0
                    state["option_symbol"]  = None
                    state["option_premium"] = 0.0
                    state["cycle_count"]   += 1
                    log.info(f"Shares CALLED AWAY. Cycle #{state['cycle_count']} complete. Back to Stage 1.")
                else:
                    state["total_premium"] += prem * 100
                    state["option_symbol"]  = None
                    state["option_premium"] = 0.0
                    log.info(f"Call expired worthless. Total premium: ${state['total_premium']:.2f}")

        else:
            snap         = get_option_snapshot(state["option_symbol"])
            greeks       = snap.get("greeks", {})
            quote        = snap.get("latestQuote", {})
            curr_delta   = abs(greeks.get("delta", 0.5))
            curr_bid     = quote.get("bp", 0) or 0
            curr_ask     = quote.get("ap", curr_bid * 2) or curr_bid * 2
            curr_mid     = (curr_bid + curr_ask) / 2

            entry_prem   = state["option_premium"]
            unrealised_pl = (entry_prem - curr_mid) * 100
            profit_pct    = (entry_prem - curr_mid) / entry_prem if entry_prem > 0 else 0
            dte           = (date.fromisoformat(state["option_expiration"]) - date.today()).days

            log.info(
                f"  {state['option_symbol']} | mid=${curr_mid:.2f}  "
                f"P&L=${unrealised_pl:+.2f}  ({profit_pct*100:+.1f}%)  "
                f"delta={curr_delta:.2f}  DTE={dte}"
            )

            close_reason = None

            if profit_pct >= PROFIT_TAKE_PCT:
                close_reason = f"50% profit target hit ({profit_pct*100:.1f}%)"
            elif profit_pct <= -MAX_LOSS_MULT:
                close_reason = f"Max-loss cut ({profit_pct*100:.1f}% — {MAX_LOSS_MULT}× premium)"
            elif curr_delta >= ROLL_DELTA_THRESH:
                close_reason = f"Delta roll — delta {curr_delta:.2f} ≥ {ROLL_DELTA_THRESH}"

            if close_reason:
                log.info(f"Closing position: {close_reason}")
                buy_to_close(state["option_symbol"], snap)

                if profit_pct >= PROFIT_TAKE_PCT:
                    partial = entry_prem * PROFIT_TAKE_PCT * 100
                    state["total_premium"] += partial
                    state["roll_wait_until"] = (
                        date.today() + timedelta(days=ROLL_WAIT_DAYS)
                    ).isoformat()
                    log.info(f"Re-entry wait until {state['roll_wait_until']}")

                state["option_symbol"]  = None
                state["option_premium"] = 0.0
                save_state(state)
                return

            save_state(state)
            return

    if state.get("roll_wait_until"):
        wait_until = date.fromisoformat(state["roll_wait_until"])
        if date.today() < wait_until:
            log.info(f"Re-entry wait active until {wait_until}. Skipping.")
            save_state(state)
            return
        state["roll_wait_until"] = None

    history = state.get("iv_history", [])
    if history:
        current_iv = history[-1]["iv"]
        rank = iv_rank(current_iv, history)
        if rank == -1:
            log.info(f"IV history building ({len(history)} pts). Rank not yet available. Proceeding anyway.")
        elif rank < MIN_IV_RANK:
            log.info(f"IV Rank {rank:.1f} < {MIN_IV_RANK}. Low premium environment. Skipping.")
            save_state(state)
            return
        else:
            log.info(f"IV Rank: {rank:.1f}  |  IV: {current_iv:.1%}  — OK to sell.")

    acc  = get_account()
    cash = float(acc["cash"])

    if state["stage"] == 1:
        best = find_best_put(state, cash)
        if best is None:
            log.info("No suitable CSP found (delta, cash, earnings, premium filters).")
        else:
            order = sell_to_open(best)
            state["option_symbol"]    = best["symbol"]
            state["option_type"]      = "put"
            state["option_premium"]   = best["mid"]
            state["option_expiration"] = best["expiration"]
            log.info(f"CSP opened: {best['symbol']} | ${best['mid']:.2f}/sh | order {order['id']}")

    elif state["stage"] == 2:
        share_pos = get_position(SYMBOL)
        if share_pos is None:
            log.warning("Stage 2 but no share position found. Resetting to Stage 1.")
            state["stage"]           = 1
            state["shares_qty"]      = 0
            state["shares_cost_basis"] = 0.0
        else:
            state["shares_cost_basis"] = float(share_pos["avg_entry_price"])
            state["shares_qty"]        = int(float(share_pos["qty"]))
            best = find_best_call(state)
            if best is None:
                log.info("No suitable CC found (delta, cost-basis, earnings, premium filters).")
            else:
                order = sell_to_open(best)
                state["option_symbol"]    = best["symbol"]
                state["option_type"]      = "call"
                state["option_premium"]   = best["mid"]
                state["option_expiration"] = best["expiration"]
                log.info(f"CC opened: {best['symbol']} | ${best['mid']:.2f}/sh | order {order['id']}")

    save_state(state)


# ─── MAIN LOOP ────────────────────────────────────────────────────────────────

CHECK_INTERVAL = 15 * 60   # 15 minutes

def main() -> None:
    log.info("=" * 62)
    log.info(f"  {SYMBOL} WHEEL STRATEGY BOT — Alpaca Paper Trading")
    log.info(f"  Started : {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}")
    log.info(f"  Symbol  : {SYMBOL}  |  Account: paper")
    log.info("=" * 62)

    summary_done_today = False

    while True:
        now_et = datetime.now(ET)

        if is_market_open():
            if now_et.hour == 9 and now_et.minute < 45:
                summary_done_today = False

            if is_summary_window() and not summary_done_today:
                st = load_state()
                daily_summary(st)
                save_state(st)
                summary_done_today = True

            try:
                run_tick()
            except requests.HTTPError as e:
                log.error(f"API error: {e.response.status_code} — {e.response.text[:200]}")
            except Exception as e:
                log.exception(f"Unexpected error in tick: {e}")

            log.info(f"Next check in 15 min. ET={now_et.strftime('%H:%M')} | IST={datetime.now(IST).strftime('%H:%M')}")
            time.sleep(CHECK_INTERVAL)

        else:
            secs = seconds_to_next_open()
            h, m = divmod(secs // 60, 60)
            log.info(
                f"Market closed. Next open in {h}h {m}m. "
                f"IST now: {datetime.now(IST).strftime('%H:%M')}. "
                f"Sleeping up to 30 min."
            )
            time.sleep(min(secs, 1800))


if __name__ == "__main__":
    main()
