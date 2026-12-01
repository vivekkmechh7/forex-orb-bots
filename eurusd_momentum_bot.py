#!/usr/bin/env python3
"""
EUR/USD Momentum 09:30 Bot  (capital.com demo trial)

Once a day, at 09:30 New York time:
  - compare the price now with the price at 08:00 New York
  - if it has moved more than 0.5 x ATR(14, 15-min), trade in that direction
  - stop = 1.5 x ATR away, target = 0.75 x the stop distance
  - anything still open is closed at 15:00 New York
Max one trade a day. Same rules as "Momentum 09:30 @ 0.75R" in gold_strategy_lab.py.

Needs gold_ny_fade_bot.py in the same folder (reuses its capital.com login and data code).
Usage:  python eurusd_momentum_bot.py                  (dry run)
        python eurusd_momentum_bot.py --place-orders   (real demo orders)
"""
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("GOLD_EPIC", os.getenv("PAIR_EPIC", "EURUSD"))
import gold_ny_fade_bot as g   # noqa: E402

STATE_FILE = os.getenv("MOMO_STATE_FILE", "eurusd_momentum_state.json")
RISK_USD = float(os.getenv("RISK_USD", "1.0"))
MAX_UNITS = float(os.getenv("MAX_UNITS", "5000"))
TP_R = float(os.getenv("TP_R", "0.75"))
MOVE_ATR = 0.5
STOP_ATR = 1.5
SIGNAL_BAR = 9 * 60 + 15          # 15-min bar that closes at 09:30 NY
OPEN_BAR = 8 * 60
FLAT = g.hm(os.getenv("FLAT_TIME_NY", "15:00"))
DECIMALS = int(os.getenv("PRICE_DECIMALS", "5"))


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=2, sort_keys=True)


def place(api, side, size, stop, tp):
    r = api.req("POST", "/api/v1/positions", json={
        "epic": g.EPIC, "direction": side, "size": size,
        "stopLevel": round(stop, DECIMALS), "profitLevel": round(tp, DECIMALS)})
    if r.status_code != 200:
        print(f"ORDER REJECTED: {r.status_code} {r.text}")
        return None
    time.sleep(1)
    c = api.req("GET", f"/api/v1/confirms/{r.json().get('dealReference')}")
    j = c.json() if c.status_code == 200 else {}
    if j.get("dealStatus") != "ACCEPTED":
        print(f"ORDER NOT ACCEPTED: {c.status_code} {c.text}")
        return None
    aff = j.get("affectedDeals") or []
    return (aff[0].get("dealId") if aff else None) or j.get("dealId")


def main(place_orders):
    api = g.Capital()
    now = datetime.now(timezone.utc)
    ny = now.astimezone(g.NY)
    ny_min = ny.hour * 60 + ny.minute
    st = load()
    st.setdefault("open", [])
    st.setdefault("log", [])

    # --- manage our open position(s)
    if st["open"]:
        live = {p["position"]["dealId"] for p in api.positions()}
        gone = [d for d in st["open"] if d not in live]
        if gone:
            print(f"Closed since last run (stop/target hit): {gone}")
        st["open"] = [d for d in st["open"] if d in live]
        if st["open"] and (ny_min >= FLAT or ny_min < OPEN_BAR):
            print("15:00 New York reached - closing open position")
            if place_orders:
                for d in st["open"]:
                    api.close_position(d)
                st["open"] = []

    # --- entry check
    bars = [b for b in api.bars(300) if b["t"] + timedelta(minutes=15) <= now]
    if len(bars) < 60:
        print("Not enough candle history")
        save(st)
        return
    g.enrich(bars)
    last = bars[-1]
    today = str(last["day"])
    late = now - (last["t"] + timedelta(minutes=15))
    print(f"New York {ny:%a %H:%M} | last closed bar {last['t']:%H:%M}Z close={last['c']:.5f} ATR={last['atr']:.5f}")

    if st.get("done_day") == today:
        print("Already handled today's signal")
    elif last["ny_min"] != SIGNAL_BAR or late > timedelta(minutes=20):
        print("Not the 09:30 New York signal time - nothing to do")
    else:
        st["done_day"] = today
        opens = [b for b in bars if b["day"] == last["day"] and b["ny_min"] == OPEN_BAR]
        if not opens:
            print("No 08:00 New York candle found today - skip")
        else:
            a = last["atr"]
            move = last["c"] - opens[0]["o"]
            print(f"08:00 open {opens[0]['o']:.5f} -> 09:30 close {last['c']:.5f}  move {move:+.5f}  (needs {MOVE_ATR * a:.5f})")
            if abs(move) <= MOVE_ATR * a:
                print("Move too small - no trade today")
                st["log"].append(f"{today} no-trade (small move)")
            else:
                side = "BUY" if move > 0 else "SELL"
                sgn = 1 if side == "BUY" else -1
                stop = last["c"] - sgn * STOP_ATR * a
                m = api.market()
                entry = m["snapshot"]["offer"] if side == "BUY" else m["snapshot"]["bid"]
                plan = g.plan_trade(dict(side=side, stop=stop, cap=None, tp_r=TP_R), entry, a)
                if plan is None:
                    print(f"Price moved too far from the signal ({entry:.5f}) - skip")
                    st["log"].append(f"{today} skipped (price ran)")
                else:
                    rules = m.get("dealingRules", {})
                    mn = float(rules.get("minDealSize", {}).get("value", 100))
                    step = float(rules.get("minSizeIncrement", {}).get("value", mn)) or mn
                    size = math.floor(RISK_USD / plan["risk"] / step) * step
                    size = round(min(max(size, mn), MAX_UNITS), 2)
                    print(f"PLAN {side} {size:g} {g.EPIC} @ ~{entry:.5f} stop {plan['stop']:.5f} target {plan['tp']:.5f} "
                          f"(risk ~${plan['risk'] * size:.2f}, reward ~${plan['reward'] * size:.2f})")
                    if place_orders:
                        deal = place(api, side, size, plan["stop"], plan["tp"])
                        if deal:
                            st["open"].append(deal)
                            print(f"ORDER PLACED dealId={deal}")
                            st["log"].append(f"{today} {side} {size:g} @ {entry:.5f} sl {plan['stop']:.5f} tp {plan['tp']:.5f}")
                    else:
                        print("(dry run - no order sent)")
    st["log"] = st["log"][-60:]
    save(st)


if __name__ == "__main__":
    main("--place-orders" in sys.argv)
