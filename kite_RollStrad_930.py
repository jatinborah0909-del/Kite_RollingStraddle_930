"""
AUTO-ROLLING ATM STRADDLE (Post-9:30 Start + Profit Target + Separate Table)
============================================================================
✅ Detects new ATM near ±4 pts of 50-pt strike
✅ Closes old straddle & logs realized PnL
✅ Opens new straddle automatically
✅ Closes straddle when total PnL ≥ ₹700 (book profit)
✅ No trades before 09:30 AM
✅ Tracks live M2M every second
✅ Writes trade data to `kite_trade_930`  ← 🆕 changed from kite_trade
✅ Writes all events to `kite_log`
✅ Auto-stop at 15:25 IST (no carry positions)
✅ Skips weekends automatically
"""

import os, time, psycopg2, pandas as pd, pytz
from datetime import datetime, timedelta, time as dt_time
from kiteconnect import KiteConnect

# =========================================================
# CONFIGURATION
# =========================================================
API_KEY        = os.getenv("KITE_API_KEY")
ACCESS_TOKEN   = os.getenv("KITE_ACCESS_TOKEN")
DATABASE_URL   = os.getenv("DATABASE_URL")
WRITE_INTERVAL = int(os.getenv("WRITE_INTERVAL", 30))  # seconds

if not API_KEY or not ACCESS_TOKEN or not DATABASE_URL:
    raise RuntimeError("Missing required env vars (KITE_API_KEY, ACCESS_TOKEN, DATABASE_URL)")

EXCH_OPT      = "NFO"
EXCH_IDX      = "NSE"
STRIKE_STEP   = 50
ENTRY_TOL     = 4
QTY_PER_LEG   = 65
TICK_INTERVAL = 1
IST           = pytz.timezone("Asia/Kolkata")
MARKET_START  = dt_time(9, 0)
ENTRY_START   = dt_time(9, 30)
MARKET_CLOSE  = dt_time(15, 25)
PROFIT_TARGET = 700.0

# =========================================================
# HELPERS
# =========================================================
def nowts():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

def is_market_open():
    t = datetime.now(IST).time()
    return MARKET_START <= t <= MARKET_CLOSE

def is_weekend():
    return datetime.now(IST).weekday() >= 5

def get_connection():
    return psycopg2.connect(DATABASE_URL, sslmode="require")

# =========================================================
# DATABASE INIT
# =========================================================
def init_db():
    """Create tables kite_trade_930 and kite_log if they don't exist"""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS kite_trade_930 (
                    id SERIAL PRIMARY KEY,
                    timestamp TIMESTAMP,
                    spot NUMERIC,
                    strike NUMERIC,
                    ce_symbol TEXT,
                    pe_symbol TEXT,
                    ce_entry NUMERIC,
                    pe_entry NUMERIC,
                    ce_ltp NUMERIC,
                    pe_ltp NUMERIC,
                    straddle NUMERIC,
                    m2m NUMERIC,
                    status TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS kite_log (
                    id SERIAL PRIMARY KEY,
                    timestamp TIMESTAMP,
                    message TEXT
                )
            """)
            conn.commit()
    print(f"[INIT] ✅ Tables 'kite_trade_930' and 'kite_log' ready")

def log_event(msg):
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO kite_log (timestamp, message) VALUES (%s,%s)",
                            (datetime.now(IST), msg))
                conn.commit()
    except Exception as e:
        print(f"[{nowts()}] ⚠️ Log insert failed: {e}")

# =========================================================
# MARKET HELPERS
# =========================================================
def sleep_until_market_open():
    now = datetime.now(IST)
    next_open = IST.localize(datetime.combine(now.date(), MARKET_START))
    if now.time() > MARKET_CLOSE:
        next_open += timedelta(days=1)
    while next_open.weekday() >= 5:
        next_open += timedelta(days=1)
    secs = (next_open - now).total_seconds()
    hrs, mins = int(secs // 3600), int((secs % 3600) // 60)
    msg = f"💤 Market closed/weekend. Sleeping {hrs}h {mins}m until next open (09:00 IST)..."
    print(f"[{nowts()}] {msg}")
    log_event(msg)
    time.sleep(max(0, secs))

kite = KiteConnect(api_key=API_KEY)
kite.set_access_token(ACCESS_TOKEN)

def get_spot_and_strike():
    q = kite.quote([f"{EXCH_IDX}:NIFTY 50"])
    spot = q[f"{EXCH_IDX}:NIFTY 50"]["last_price"]
    atm = round(spot / STRIKE_STEP) * STRIKE_STEP
    return spot, atm

def get_option_symbols(strike):
    inst = kite.instruments(EXCH_OPT)
    df = pd.DataFrame(inst)
    df = df[df["name"] == "NIFTY"].copy()
    df["expiry"] = pd.to_datetime(df["expiry"])
    nearest = df["expiry"].min()
    ce = df[(df["expiry"] == nearest) & (df["strike"] == strike) & (df["instrument_type"] == "CE")].iloc[0]
    pe = df[(df["expiry"] == nearest) & (df["strike"] == strike) & (df["instrument_type"] == "PE")].iloc[0]
    return ce["tradingsymbol"], pe["tradingsymbol"]

def insert_trade_row(ts, spot, strike, ce_sym, pe_sym, ce_entry, pe_entry,
                     ce_ltp, pe_ltp, straddle, m2m, status):
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO kite_trade_930 (
                        timestamp, spot, strike, ce_symbol, pe_symbol,
                        ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, m2m, status
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (ts, spot, strike, ce_sym, pe_sym,
                      ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, m2m, status))
                conn.commit()
    except Exception as e:
        log_event(f"⚠️ DB insert error: {e}")

# =========================================================
# MAIN LOOP
# =========================================================
if __name__ == "__main__":
    init_db()
    log_event("🚀 Script started (kite_trade_930 mode)")

    current_strike = None
    ce_sym = pe_sym = None
    ce_entry = pe_entry = None
    m2m = realized_pnl = 0
    last_write_time = 0

    print(f"[{nowts()}] 🚀 Starting AUTO-ROLLING ATM Straddle Tracker...")

    while True:
        try:
            # ---- MARKET CONTROL ----
            if not is_market_open() or is_weekend():
                if current_strike:
                    spot, _ = get_spot_and_strike()
                    q = kite.quote([f"{EXCH_OPT}:{ce_sym}", f"{EXCH_OPT}:{pe_sym}"])
                    ce_ltp = q[f"{EXCH_OPT}:{ce_sym}"]["last_price"]
                    pe_ltp = q[f"{EXCH_OPT}:{pe_sym}"]["last_price"]
                    straddle = ce_ltp + pe_ltp
                    m2m = (ce_entry - ce_ltp) * QTY_PER_LEG + (pe_entry - pe_ltp) * QTY_PER_LEG
                    insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                     ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, m2m, "CLOSED")
                    msg = f"🛑 Market close reached. Closed straddle {current_strike}."
                    print(f"[{nowts()}] {msg}")
                    log_event(msg)
                    current_strike = None
                sleep_until_market_open()
                continue

            # ---- ENTRY GATE 9:30 ----
            now_ist = datetime.now(IST).time()
            if now_ist < ENTRY_START:
                msg = "⏳ Waiting for 09:30 AM to start trading..."
                print(f"[{nowts()}] {msg}")
                log_event(msg)
                time.sleep(30)
                continue

            # ---- SPOT & STRIKE ----
            spot, nearest_strike = get_spot_and_strike()
            diff = abs(spot - nearest_strike)

            # ---- ENTRY ----
            if current_strike is None and diff <= ENTRY_TOL:
                ce_sym, pe_sym = get_option_symbols(nearest_strike)
                q = kite.quote([f"{EXCH_OPT}:{ce_sym}", f"{EXCH_OPT}:{pe_sym}"])
                ce_entry = q[f"{EXCH_OPT}:{ce_sym}"]["last_price"]
                pe_entry = q[f"{EXCH_OPT}:{pe_sym}"]["last_price"]
                current_strike = nearest_strike
                realized_pnl = 0
                straddle = ce_entry + pe_entry
                insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                 ce_entry, pe_entry, ce_entry, pe_entry, straddle, 0, "OPEN")
                msg = f"💰 ENTRY: Strike={current_strike} | CE={ce_entry:.2f} | PE={pe_entry:.2f}"
                print(f"[{nowts()}] {msg}")
                log_event(msg)
                last_write_time = time.time()

            # ---- ACTIVE STRADDLE ----
            if current_strike:
                q = kite.quote([f"{EXCH_OPT}:{ce_sym}", f"{EXCH_OPT}:{pe_sym}"])
                ce_ltp = q[f"{EXCH_OPT}:{ce_sym}"]["last_price"]
                pe_ltp = q[f"{EXCH_OPT}:{pe_sym}"]["last_price"]
                straddle = ce_ltp + pe_ltp
                m2m = (ce_entry - ce_ltp) * QTY_PER_LEG + (pe_entry - pe_ltp) * QTY_PER_LEG
                total_pnl = realized_pnl + m2m

                print(f"[{nowts()}] Spot={spot:.2f} | Strike={current_strike} | "
                      f"CE={ce_ltp:.2f} | PE={pe_ltp:.2f} | M2M={m2m:.2f} | TotalPnL={total_pnl:.2f}")

                # ---- PROFIT TARGET ----
                if total_pnl >= PROFIT_TARGET:
                    msg = f"✅ PROFIT TARGET HIT ₹{total_pnl:.2f} | Closing straddle {current_strike}"
                    print(f"[{nowts()}] {msg}")
                    log_event(msg)
                    insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                     ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, total_pnl, "CLOSED")
                    current_strike = None
                    realized_pnl = 0
                    time.sleep(5)
                    continue

                # ---- ROLL LOGIC ----
                if nearest_strike != current_strike and diff <= ENTRY_TOL:
                    realized_pnl += m2m
                    msg = f"🔁 ROLL: Exit {current_strike} (PnL={realized_pnl:.2f}) → New {nearest_strike}"
                    print(f"[{nowts()}] {msg}")
                    log_event(msg)
                    insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                     ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, realized_pnl, "CLOSED")

                    ce_sym, pe_sym = get_option_symbols(nearest_strike)
                    q = kite.quote([f"{EXCH_OPT}:{ce_sym}", f"{EXCH_OPT}:{pe_sym}"])
                    ce_entry = q[f"{EXCH_OPT}:{ce_sym}"]["last_price"]
                    pe_entry = q[f"{EXCH_OPT}:{pe_sym}"]["last_price"]
                    current_strike = nearest_strike
                    realized_pnl = 0
                    straddle = ce_entry + pe_entry
                    insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                     ce_entry, pe_entry, ce_entry, pe_entry, straddle, 0, "OPEN")
                    msg = f"🆕 NEW ENTRY: Strike={current_strike} | CE={ce_entry:.2f} | PE={pe_entry:.2f}"
                    print(f"[{nowts()}] {msg}")
                    log_event(msg)
                    last_write_time = time.time()

                # ---- PERIODIC SNAPSHOT ----
                if time.time() - last_write_time >= WRITE_INTERVAL:
                    insert_trade_row(nowts(), spot, current_strike, ce_sym, pe_sym,
                                     ce_entry, pe_entry, ce_ltp, pe_ltp, straddle, m2m, "OPEN")
                    last_write_time = time.time()
                    msg = "💾 Logged OPEN snapshot to kite_trade_930"
                    print(f"[{nowts()}] {msg}")
                    log_event(msg)

            time.sleep(TICK_INTERVAL)

        except Exception as e:
            err_msg = f"⚠️ Runtime error: {e}"
            print(f"[{nowts()}] {err_msg}")
            log_event(err_msg)
            time.sleep(5)
