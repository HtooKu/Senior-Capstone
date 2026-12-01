
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd
from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetCalendarRequest, MarketOrderRequest, GetOrdersRequest
from alpaca.trading.enums import OrderSide, TimeInForce, AccountStatus, QueryOrderStatus
from Risk import AccountState, Position, check_order, stops_to_execute
from Strategy import generate_signals
from Data import load_price_data, refresh_live_prices, is_fresh, LIVE_TICKERS
from alpaca.trading.requests import GetPortfolioHistoryRequest




def place_order(client, symbol, side, qty, ref_price, dry_run=True):
    """Build a market order and submit it, or just log it if dry_run is True."""
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")

    order_data = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
    )

    if dry_run:
        est_value = qty * ref_price
        print(f"[DRY RUN] Would {side.upper()} {qty} {symbol} "
              f"@ ~${ref_price:,.2f} = ~${est_value:,.2f} (market, DAY)")
        return None

    order = client.submit_order(order_data=order_data)
    print(f"[LIVE] Submitted {side.upper()} {qty} {symbol} | id={order.id}")
    return order

   


def ready_to_trade(client):
    """Gate: account must be healthy, market closed, and today a trading day."""
    account = client.get_account()
    if account.status != AccountStatus.ACTIVE:
        return False, f"Account is not active (status: {account.status})."
    if account.trading_blocked or account.account_blocked:
        return False, "Trading or account is blocked by Alpaca."

    clock = client.get_clock()
    if clock.is_open:
        return False, "Market is open. Wait until it closes to trade."

    today = clock.timestamp.date()
    calendar = client.get_calendar(GetCalendarRequest(start=today, end=today))
    if not calendar:
        return False, "No trading session today (weekend or holiday)."

    if clock.next_open.date() <= today:
        return False, "Market hasn't opened yet today. Wait until after the close."

    return True, "Account OK and market has closed for today. Ready to trade."



def get_trading_client():
    """Load keys from .env and return a paper-trading client."""
    load_dotenv()
    api_key = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")

    if not api_key or not secret_key:
        raise RuntimeError(
            "Missing ALPACA_API_KEY or ALPACA_SECRET_KEY in .env"
        )

    # paper=True points the client at Alpaca's paper endpoint
    return TradingClient(api_key, secret_key, paper=True)


def show_account(client):
    account = client.get_account()
    # Alpaca returns these as strings, so convert before doing math
    equity = float(account.equity)
    buying_power = float(account.buying_power)
    print(f"Account status: {account.status}")
    print(f"Equity:         ${equity:,.2f}")
    print(f"Buying power:   ${buying_power:,.2f}")
    account = client.get_account()
    print("equity:     ", account.equity)
    print("last_equity:", account.last_equity)

    history = client.get_portfolio_history(
        GetPortfolioHistoryRequest(period="1W", timeframe="1D")
    )
    for ts, eq in zip(history.timestamp, history.equity):
        print(ts, eq)


def show_positions(client):
    positions = client.get_all_positions()
    if not positions:
        print("No open positions.")
        return
    print(f"{'Symbol':<8}{'Qty':>8}{'Avg Entry':>12}{'Mkt Value':>12}{'Unreal P/L':>12}")
    for p in positions:
        print(
            f"{p.symbol:<8}{float(p.qty):>8.2f}"
            f"{float(p.avg_entry_price):>12.2f}"
            f"{float(p.market_value):>12.2f}"
            f"{float(p.unrealized_pl):>12.2f}"
        )
def get_open_order_symbols(client):
    """Symbols that already have an unfilled order waiting at Alpaca."""
    orders = client.get_orders(
        filter=GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
    )
    return {o.symbol for o in orders}

def is_dry_run():
    """Default to dry-run unless .env explicitly says DRY_RUN=false."""
    load_dotenv()
    return os.getenv("DRY_RUN", "true").strip().lower() != "false"



def decide_action(last_row, symbol, positions):
    """Return 'buy', 'sell', or None based on the latest SMAs and current holdings."""
    if pd.isna(last_row["sma_short"]) or pd.isna(last_row["sma_long"]):
        return None  # not enough history for an opinion

    should_hold = last_row["sma_short"] > last_row["sma_long"]
    do_hold = symbol in positions

    if should_hold and not do_hold:
        return "buy"
    if not should_hold and do_hold:
        return "sell"
    return None


def build_account_state(client):
    """Snapshot of the Alpaca account in the shape Risk.py expects."""
    account = client.get_account()
    state = AccountState(
        cash=float(account.cash),                     # not buying_power (margin inflates it)
        day_start_equity=float(account.last_equity),  # equity at the previous close
    )
    for p in client.get_all_positions():
        state.positions[p.symbol] = Position(
            shares=int(float(p.qty)),                 # Alpaca returns qty as a string
            entry_price=float(p.avg_entry_price),
            last_price=float(p.current_price),
        )
    return state
def apply_to_state(state, side, symbol, qty, price):
    """Update the snapshot after an approved order so later checks see it."""
    if side == "buy":
        state.cash -= qty * price
        state.positions[symbol] = Position(qty, price, price)
    else:
        state.cash += qty * price
        state.positions.pop(symbol, None)


def main():
    client = get_trading_client()
    dry_run = is_dry_run()
    print(f"Mode: {'DRY RUN' if dry_run else 'LIVE (paper)'}")

    show_account(client)
    show_positions(client)

    ok, reason = ready_to_trade(client)
    print(f"\nGate: {reason}")
    if not ok:
        return

    try:
        refresh_live_prices()
    except Exception as e:
        print(f"Price refresh failed: {e}. Not trading.")
        return

    trading_date = client.get_clock().timestamp.date()

    try:
        pending = get_open_order_symbols(client)
    except Exception as e:
        print(f"Could not check open orders: {e}. Not trading.")
        return

    # Build one account snapshot for all risk decisions.
    state = build_account_state(client)
    stopped = set()

    # 1. Check stop-losses first.
    for symbol in stops_to_execute(state):
        # Only allow stop-losses on tickers managed by this bot.
        if symbol not in LIVE_TICKERS or symbol in pending:
            continue

        price = state.positions[symbol].last_price
        decision = check_order("sell", symbol, price, state)

        print(decision.reason)

        if decision.allowed:
            place_order(
                client, symbol, "sell",
                decision.shares, price, dry_run=dry_run
            )
            apply_to_state(
                state, "sell", symbol, decision.shares, price
            )
            stopped.add(symbol)

    # 2. Process the strategy signals.
    for symbol in LIVE_TICKERS:

        if symbol in stopped:
            print(f"{symbol}: stopped out this run. Skipping.")
            continue

        if symbol in pending:
            print(f"{symbol}: open order already pending. Skipping.")
            continue

        try:
            df = load_price_data(symbol)
        except FileNotFoundError:
            print(f"{symbol}: no price file. Skipping.")
            continue

        if not is_fresh(df, trading_date):
            print(
                f"{symbol}: latest bar is {df.index[-1].date()}, "
                f"expected {trading_date}. Skipping."
            )
            continue

        df = generate_signals(df, ticker=symbol)
        last = df.iloc[-1]
        price = float(last["raw_close"])

        action = decide_action(last, symbol, state.positions)

        if action is None:
            print(f"{symbol}: no action")
            continue

        # Risk.py determines whether the order is allowed and its size.
        decision = check_order(action, symbol, price, state)
        print(decision.reason)

        if not decision.allowed:
            continue

        # Use the quantity approved by Risk.py, not a placeholder.
        place_order(
            client,
            symbol,
            action,
            decision.shares,
            price,
            dry_run=dry_run,
        )

        # Update our snapshot before evaluating the next ticker.
        apply_to_state(
            state, action, symbol, decision.shares, price
        )


if __name__ == "__main__":
    main()



# if __name__ == "__main__":
#     client = get_trading_client()
#     state = build_account_state(client)

#     for symbol in LIVE_TICKERS:
#         df = load_price_data(symbol)
#         price = float(df["raw_close"].iloc[-1])

#         decision = check_order("buy", symbol, price, state)
#         print(f"{symbol} @ ${price:,.2f} -> {decision.reason}")

#         if decision.allowed:
#             apply_to_state(state, "buy", symbol, decision.shares, price)

#         print(f"   cash ${state.cash:,.0f} | exposure ${state.exposure:,.0f} "
#               f"({state.exposure / state.equity:.1%} of equity) | "
#               f"{len(state.positions)} positions")


# Test for Equity and Cash calculations
# if __name__ == "__main__":
#     client = get_trading_client()
#     state = build_account_state(client)
#     account = client.get_account()

#     print("state.cash:     ", state.cash)
#     print("state.equity:   ", state.equity)
#     print("account.equity: ", float(account.equity))
#     for sym, pos in state.positions.items():
#         print(sym, pos.shares, pos.entry_price, pos.last_price)




# if __name__ == "__main__":
#     main()