"""
=============================================================
  KALSHI AI TRADING BOT - MAIN ENTRY POINT
=============================================================
  pip install anthropic requests python-dotenv schedule colorama cryptography
  Run: python main.py
=============================================================
"""

import time
import schedule
import sys
import csv
import json
import os
import status_server
import prediction_log
import maker_orders
import release_guard
from datetime import datetime, date
from colorama import init, Fore, Style
from bot_config import BotConfig
from kalshi_client import KalshiClient
from ai_analyzer import AIAnalyzer
from logger import BotLogger

init(autoreset=True)


def print_banner(config):
    mode = "🔴 LIVE TRADING" if not config.PAPER_TRADING else "📄 PAPER TRADING"
    limit = f"${config.REAL_MONEY_LIMIT:.0f} real-money cap" if not config.PAPER_TRADING else "no real money"
    print(Fore.CYAN + f"""
╔══════════════════════════════════════════════════════╗
║         KALSHI AI TRADING BOT                        ║
║         Powered by Claude AI                         ║
║         Mode: {mode:<38}║
║         {limit:<54}║
╚══════════════════════════════════════════════════════╝
    """ + Style.RESET_ALL)


def log_trade(trade: dict, config):
    """Save trade to CSV."""
    if not config.LOG_TRADES:
        return
    is_new = not os.path.exists(config.TRADE_LOG_FILE)
    with open(config.TRADE_LOG_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(trade.keys()))
        if is_new:
            writer.writeheader()
        writer.writerow(trade)


def check_daily_loss_limit(state, config, logger) -> bool:
    if config.PAPER_TRADING:
        return True
    if state["daily_loss"] >= config.DAILY_LOSS_LIMIT:
        logger.warning(
            f"🛑 DAILY LOSS LIMIT HIT (${state['daily_loss']:.2f} >= "
            f"${config.DAILY_LOSS_LIMIT:.2f}). New trades halted for today — stop-losses still running."
        )
        return False
    return True


def reset_daily_state_if_new_day(state):
    today = date.today()
    if state.get("last_reset_date") != today:
        state["daily_loss"] = 0.0
        state["last_reset_date"] = today
        save_daily_loss(state)


# Today's realized losses live on the Railway volume so a redeploy doesn't
# reset the daily loss limit to $0.
DAILY_LOSS_FILE = "daily_loss.json"

def _daily_loss_path():
    data_dir = os.environ.get("DATA_DIR", "")
    return os.path.join(data_dir, DAILY_LOSS_FILE) if data_dir and os.path.isdir(data_dir) else None


def save_daily_loss(state):
    path = _daily_loss_path()
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"date": state["last_reset_date"].isoformat(), "daily_loss": state["daily_loss"]}, f)
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠️  Couldn't save daily loss: {e}")


# Exit memory on the volume: positions held to expiry ("dead") and recent
# stop-loss sales, so a redeploy doesn't (a) re-run the hard stop on positions
# already being held to expiry or (b) forget a market was just stopped out of.
EXIT_MEMORY_FILE = "exit_memory.json"


def _exit_memory_path():
    data_dir = os.environ.get("DATA_DIR", "")
    return os.path.join(data_dir, EXIT_MEMORY_FILE) if data_dir and os.path.isdir(data_dir) else None


def save_exit_memory(state):
    path = _exit_memory_path()
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"dead_positions": sorted(state.get("dead_positions", set())),
                       "stopped_out": state.get("stopped_out", {})}, f)
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠️  Couldn't save exit memory: {e}")


def load_exit_memory(state, logger):
    path = _exit_memory_path()
    if not path:
        logger.warning("Dead positions and stop-loss cooldowns reset on redeploy — DATA_DIR not set")
        return
    try:
        with open(path) as f:
            saved = json.load(f)
        state["dead_positions"] = set(saved.get("dead_positions", []))
        state["stopped_out"] = {t: float(ts) for t, ts in saved.get("stopped_out", {}).items()}
        logger.info(f"🧠 Exit memory: {len(state['dead_positions'])} held to expiry, "
                    f"{len(state['stopped_out'])} recent stop-loss sale(s)")
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning(f"Couldn't read exit memory ({e}) — starting without it")


def stop_loss_cooldown_tickers(state, config) -> set:
    """Markets sold at a stop-loss within the cooldown — don't buy them back yet."""
    cutoff = time.time() - getattr(config, "STOP_LOSS_COOLDOWN_DAYS", 3) * 86400
    stopped = state.setdefault("stopped_out", {})
    for t in [t for t, ts in stopped.items() if ts < cutoff]:
        stopped.pop(t)
    return set(stopped)


def load_daily_loss(state, logger):
    path = _daily_loss_path()
    if not path:
        logger.warning("Daily loss resets on redeploy — DATA_DIR not set")
        return
    try:
        with open(path) as f:
            saved = json.load(f)
        if saved.get("date") == date.today().isoformat():
            state["daily_loss"] = float(saved.get("daily_loss", 0) or 0)
        logger.info(f"📉 Daily loss today: ${state['daily_loss']:.2f} (saved in {path})")
    except FileNotFoundError:
        logger.info(f"📉 Daily loss today: $0.00 (no saved file yet)")
    except Exception as e:
        logger.warning(f"Couldn't read saved daily loss ({e}) — starting today at $0.00")


# Higher cap for liquid macro series where Claude finds consistent edge
SERIES_CAP_OVERRIDES = {
    "KXPAYROLLS": 50.00,  # Jobs markets — liquid, strong edge history
    "KXU3":        50.00,  # Unemployment — same data release
    "KXGDP":       50.00,  # GDP — strong track record (+129%)
    "KXCPI":       40.00,  # CPI — good but already have positions
}


def series_spent_usd(state, series) -> float:
    """Live money in a series: open positions plus waiting buy orders."""
    return sum(
        t.get("cost_usd", 0) for t in state["open_positions"].values()
        if t.get("series", "") == series and t.get("mode") == "LIVE"
    ) + maker_orders.reserved_usd(state, series)


def capped_series(state, config) -> set:
    """Series already at their exposure cap — no point spending scan slots on them."""
    series = {t.get("series", "") for t in state["open_positions"].values()} | \
             {o["series"] for o in maker_orders.resting(state).values()}
    return {s for s in series if s and
            series_spent_usd(state, s) >= SERIES_CAP_OVERRIDES.get(s, config.MAX_EXPOSURE_PER_SERIES)}


def real_money_remaining(state, config) -> float:
    # waiting (maker) buy orders reserve their cost until they fill or expire
    return max(0.0, config.REAL_MONEY_LIMIT - state["real_money_spent"] - maker_orders.reserved_usd(state))


def kalshi_position_record(client, pos, reasoning):
    """Build an open_positions record from one Kalshi market_positions entry.
    Returns (record, kalshi_exposure) or None if it can't be priced."""
    ticker = pos.get("ticker", "")
    # market_exposure_dollars = cost of contracts held now (money at
    # risk). total_traded_dollars is lifetime volume and overcounts.
    raw_cost = abs(float(pos.get("market_exposure_dollars") or 0))
    cost = raw_cost
    # If cost is still 0, estimate from position size and avg price
    if cost == 0:
        contracts = max(1, abs(float(pos.get("position_fp", 0) or 0)))
        avg_price = 0.5
        cost = round(contracts * avg_price, 2)
    side = "Yes" if float(pos.get("position_fp", 0) or 0) > 0 else "No"
    # Use float for contracts — Kalshi V2 endpoint requires count >= 0.01
    contracts = max(1, abs(float(pos.get("position_fp", 0) or 0)))
    if not (ticker and cost > 0):
        return None
    # Fetch live market data to get accurate days_to_resolve and entry price
    days = 999
    entry_price = 0.5  # fallback
    try:
        path = f"/markets/{ticker}"
        r = client.session.get(
            client.BASE_URL + path,
            headers=client._headers("GET", path),
            timeout=10,
        )
        if r.status_code == 200:
            mkt = r.json().get("market", {})
            close_time = mkt.get("close_time", "")
            days = client._days_until(close_time)
            # Calculate real entry price from total cost / contracts
            if contracts > 0 and cost > 0:
                entry_price = round(cost / contracts, 4)
                # Clamp to valid range
                entry_price = max(0.01, min(0.99, entry_price))
    except Exception:
        pass
    return {
        "mode":            "LIVE",
        "series":          ticker.split("-")[0],
        "market_id":       ticker,
        "outcome":         side,
        "cost_usd":        cost,
        "contracts":       contracts,
        "entry_price":     entry_price,
        "days_to_resolve": days,
        "question":        ticker,
        "reasoning":       reasoning,
        "key_risks":       "",
        "edge":            0,
        "ai_confidence":   0,
        "ai_probability":  0.5,
        "timestamp":       datetime.now().isoformat(),
        "status":          "open",
    }, raw_cost


def sync_positions(client, logger, state):
    """Match tracked positions to what Kalshi says we hold right now.
    Drops ones that settled or were sold elsewhere, adds ones opened elsewhere,
    refreshes contracts/cost, and resets money at risk to Kalshi's total.
    If the lookup fails, changes nothing."""
    positions = client.get_positions_checked()
    if positions is None:
        logger.warning("Couldn't sync positions with Kalshi — keeping last known positions")
        return
    held = {p.get("ticker"): p for p in positions
            if p.get("ticker") and float(p.get("position_fp", 0) or 0) != 0}
    dead = state.setdefault("dead_positions", set())
    tracked = state["open_positions"]
    if not held and any(rec.get("mode") == "LIVE" for rec in tracked.values()):
        logger.warning("Kalshi reports no positions held but the bot tracks some — "
                       "likely a glitch, keeping last known positions")
        return

    removed = [t for t, rec in tracked.items() if rec.get("mode") == "LIVE" and t not in held]
    for t in removed:
        tracked.pop(t)
        logger.info(f"  🔄 {t} no longer held on Kalshi (settled or sold) — removed")
    dead &= set(held)   # forget dead positions once they're gone

    added = []
    for t, pos in held.items():
        if t in dead:
            continue   # held to expiry; don't re-track it every cycle
        if t in tracked:
            rec = tracked[t]
            contracts = abs(float(pos.get("position_fp", 0) or 0))
            exposure = abs(float(pos.get("market_exposure_dollars") or 0))
            if exposure > 0 and abs(contracts - float(rec.get("contracts", 0))) > 1e-9:
                logger.info(f"  🔄 {t}: {rec.get('contracts', 0):g} → {contracts:g} contracts per Kalshi")
                rec["contracts"]   = contracts
                rec["cost_usd"]    = exposure
                rec["entry_price"] = max(0.01, min(0.99, round(exposure / contracts, 4)))
            continue
        built = kalshi_position_record(client, pos, "opened outside the bot (found on sync)")
        if built:
            tracked[t] = built[0]
            added.append(t)
            logger.info(f"  🔄 {t} found on Kalshi but not tracked — added")

    # Money at risk = everything held, including dead positions held to expiry
    state["real_money_spent"] = round(sum(
        abs(float(p.get("market_exposure_dollars") or 0)) for p in held.values()), 2)
    logger.info(f"🔄 Synced with Kalshi: {len(held)} held, {len(tracked)} tracked, "
                f"${state['real_money_spent']:.2f} at risk"
                + (f"  (removed {len(removed)}, added {len(added)})" if removed or added else ""))


def check_exit_positions(client, logger, config, state):
    """Exit positions that have moved strongly in our favor (lock in profit)
    or are deep losers near expiry (stop loss)."""
    if config.PAPER_TRADING:
        return

    to_remove = []
    for market_id, pos in state["open_positions"].items():
        if pos.get("mode") != "LIVE":
            continue
        try:
            path = f"/markets/{market_id}"
            r = client.session.get(
                client.BASE_URL + path,
                headers=client._headers("GET", path),
                timeout=10,
            )
            if r.status_code != 200:
                continue
            m = r.json().get("market", {})

            side = pos.get("outcome", "Yes").lower()
            # Value the position at the midpoint of bid and ask. The bid alone can
            # collapse overnight when market makers pull their quotes (Nov 4: jobs
            # positions bid at 15c while fair value was ~70c).
            bid = client._sell_price(m, side)
            ask = client._side_ask(m, side)
            if bid is not None and ask is not None:
                current_price = round((bid + ask) / 2, 4)
                spread = ask - bid
            else:
                spread = None
                last = client._price_field(m, "last_price_dollars")
                if bid is not None:
                    current_price = bid
                elif last is not None:
                    current_price = last if side == "yes" else round(1 - last, 4)
                else:
                    continue
            max_spread = getattr(config, "MAX_SELL_SPREAD", 0.10)
            book_ok = spread is not None and spread <= max_spread
            book_desc = (f"bid {bid:.2f} / ask {ask:.2f}" if bid is not None and ask is not None
                         else f"bid {bid if bid is not None else '—'} / ask {ask if ask is not None else '—'}")

            entry_price = float(pos.get("entry_price", 0.5))
            contracts   = max(1, float(pos.get("contracts", 1)))
            gain_pct    = (current_price - entry_price) / entry_price if entry_price > 0 else 0
            # Use live close_time for accurate days remaining
            try:
                close_time = m.get("close_time", "")
                from datetime import timezone as tz
                end = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                days_left = max(0, (end - datetime.now(tz.utc)).days)
            except Exception:
                days_left = pos.get("days_to_resolve", 999)

            # Take profit: up 40%+ OR trading above 85¢ while in profit
            take_profit_min_price = getattr(config, "TAKE_PROFIT_MIN_PRICE", 0.85)
            exit_triggered = (gain_pct >= config.TAKE_PROFIT_PCT
                              or (current_price >= take_profit_min_price and gain_pct > 0)
                              or (gain_pct <= -config.STOP_LOSS_PCT and days_left < 10)
                              or (gain_pct <= -0.70 and current_price >= 0.10))
            if exit_triggered and not book_ok:
                # Selling into a thin book sells far below fair value; hold and re-check next cycle
                logger.info(f"  ⏸️  Exit signal on {market_id} ({gain_pct:+.0%}, valued at {current_price:.2f}) "
                            f"but book too thin ({book_desc}) — holding")
            elif gain_pct >= config.TAKE_PROFIT_PCT or (current_price >= take_profit_min_price and gain_pct > 0):
                logger.info(
                    Fore.GREEN +
                    f"  💰 TAKE PROFIT: {market_id} up {gain_pct:.0%} "
                    f"(entry {entry_price:.2f} → now {current_price:.2f})"
                    + Style.RESET_ALL
                )
                success = client.sell_position(market_id, side, contracts)
                if success:
                    profit = (current_price - entry_price) * contracts
                    state["real_money_spent"] = max(0, state["real_money_spent"] - pos.get("cost_usd", 0))
                    to_remove.append(market_id)
                    logger.info(f"  ✅ Exited {market_id} for ~${profit:.2f} profit")

            # Stop loss: down STOP_LOSS_PCT with fewer than 10 days left — cut losses
            elif gain_pct <= -config.STOP_LOSS_PCT and days_left < 10:
                logger.info(
                    Fore.RED +
                    f"  🛑 STOP LOSS: {market_id} down {abs(gain_pct):.0%} "
                    f"with {days_left} days left — exiting"
                    + Style.RESET_ALL
                )
                success = client.sell_position(market_id, side, contracts)
                if success:
                    loss = (entry_price - current_price) * contracts
                    state["daily_loss"] += max(0, loss)
                    state["real_money_spent"] = max(0, state["real_money_spent"] - pos.get("cost_usd", 0))
                    state.setdefault("stopped_out", {})[market_id] = time.time()
                    to_remove.append(market_id)

            # Hard stop: down 70%+ regardless of time — position has gone very wrong
            elif gain_pct <= -0.70:
                if current_price < 0.10:
                    # Position is essentially worthless — no buyers, just mark as dead
                    logger.info(
                        Fore.RED +
                        f"  💀 DEAD POSITION: {market_id} down {abs(gain_pct):.0%} "
                        f"at {current_price:.2f}¢ — no liquidity, holding to expiry"
                        + Style.RESET_ALL
                    )
                    # Remove from active tracking so we stop checking it every cycle
                    to_remove.append(market_id)
                    state.setdefault("dead_positions", set()).add(market_id)
                else:
                    logger.info(
                        Fore.RED +
                        f"  🛑 HARD STOP: {market_id} down {abs(gain_pct):.0%} — exiting regardless of expiry"
                        + Style.RESET_ALL
                    )
                    success = client.sell_position(market_id, side, contracts)
                    if success:
                        loss = (entry_price - current_price) * contracts
                        state["daily_loss"] += max(0, loss)
                        state["real_money_spent"] = max(0, state["real_money_spent"] - pos.get("cost_usd", 0))
                        state.setdefault("stopped_out", {})[market_id] = time.time()
                        to_remove.append(market_id)

        except Exception as e:
            logger.error(f"Error checking exit for {market_id}: {e}")

    for market_id in to_remove:
        state["open_positions"].pop(market_id, None)
        logger.info(f"  🗑️  Removed {market_id} from open positions")


def run_cycle(client, analyzer, logger, config, state):
    reset_daily_state_if_new_day(state)

    logger.info("=" * 55)
    logger.info("🔄 Starting new trading cycle...")

    # Pick up fills on waiting (maker) buy orders before syncing positions
    if not config.PAPER_TRADING:
        maker_orders.manage(client, state, logger, config)

    # Match tracked positions and money at risk to what Kalshi says we hold
    if not config.PAPER_TRADING:
        sync_positions(client, logger, state)

    # Check if any existing positions should be exited
    check_exit_positions(client, logger, config, state)
    save_daily_loss(state)
    save_exit_memory(state)

    # Score settled predictions (every 6h; read-only, never blocks trading)
    prediction_log.score(client, logger)

    # Daily loss limit stops new trades only — sync, stop-losses and
    # take-profits above keep running so open positions are still managed.
    if not check_daily_loss_limit(state, config, logger):
        if not config.PAPER_TRADING:
            maker_orders.cancel_all(client, state, logger, "daily loss limit")
        return

    # Pause: no new buys. A waiting buy that fills would be a new bet, so cancel
    # those too (a failed cancel stays tracked and is retried next cycle).
    if config.PAUSE_NEW_BUYS:
        logger.info("⏸️  New bets are PAUSED — open positions are still managed")
        if not config.PAPER_TRADING:
            maker_orders.cancel_all(client, state, logger, "new bets paused")

    if not config.PAPER_TRADING:
        remaining = real_money_remaining(state, config)
        logger.info(
            f"💰 Real money: ${state['real_money_spent']:.2f} spent / "
            f"${config.REAL_MONEY_LIMIT:.2f} limit  |  "
            f"Daily loss: ${state['daily_loss']:.2f} / ${config.DAILY_LOSS_LIMIT:.2f}"
        )

    # Data release guard: no new buys around jobs / CPI / Fed / GDP releases
    release_blocked = release_guard.blocked_series(client, config)
    for reason in sorted(set(release_blocked.values())):
        logger.info(f"📅 {reason}")
    if not config.PAPER_TRADING:
        for ticker, o in list(maker_orders.resting(state).items()):
            if o["series"] in release_blocked:
                maker_orders.cancel(client, state, logger, ticker, "data release window")

    # Cache live balance once per cycle — avoids a live API call per trade
    cached_live_balance = client.get_balance() if not config.PAPER_TRADING else None

    logger.info("📡 Scanning Kalshi for active markets...")
    markets = client.get_markets(
        limit=config.MARKETS_TO_SCAN,
        skip_tickers=set(state["open_positions"])
                     | state.get("dead_positions", set())   # held to expiry: don't buy more
                     | stop_loss_cooldown_tickers(state, config),   # just stopped out: don't buy back
        skip_series=capped_series(state, config),
        # waiting buys get re-checked first so a stale one is canceled
        include_tickers=maker_orders.waiting_tickers(state) - set(state["open_positions"]),
    )

    if not markets:
        logger.warning("No markets found. Retrying next cycle.")
        return

    markets = [m for m in markets if m]
    logger.info(f"✅ Found {len(markets)} markets to analyze")

    for i, market in enumerate(markets):
        waiting_only = maker_orders.waiting_tickers(state) - set(state["open_positions"])
        if len(state["open_positions"]) + len(waiting_only) >= config.MAX_OPEN_POSITIONS:
            logger.info(f"⛔ Position limit ({config.MAX_OPEN_POSITIONS}) reached.")
            break

        if market["id"] in state["open_positions"]:
            continue

        # Use ticker prefix as series key (e.g. "KXGDP" from "KXGDP-26Q2-T2")
        series = market["id"].split("-")[0]
        series_cap = SERIES_CAP_OVERRIDES.get(series, config.MAX_EXPOSURE_PER_SERIES)
        if series_spent_usd(state, series) >= series_cap:
            logger.info(f"  ⛔ Series cap (${series_cap:.0f}) reached for {series}")
            continue

        if not check_daily_loss_limit(state, config, logger):
            return

        logger.info(f"\n🤖 [{i+1}/{len(markets)}] {market['question'][:65]}...")
        analysis = analyzer.analyze_market(market)
        if "my_probability" in analysis and not analysis.get("cached"):   # fresh Claude answers only
            prediction_log.record("analysis", market, analysis)

        waiting = maker_orders.resting(state).get(market["id"])
        if waiting:
            if not analysis.get("should_trade") or analysis.get("outcome_to_buy") != waiting["outcome"]:
                maker_orders.cancel(client, state, logger, market["id"], "Claude no longer wants this trade")
            else:
                logger.info(f"  📌 Waiting buy still on the book @ {waiting['price']:.2f}")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        if not analysis.get("should_trade"):
            cached_tag = " (cached)" if analysis.get("cached") else ""
            logger.info(f"  ⏭️  Skip: {analysis.get('reason', 'low confidence')}{cached_tag}")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        if config.PAUSE_NEW_BUYS:
            logger.info(f"  ⏸️  Would buy {analysis['outcome_to_buy']}, but new bets are paused")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        if series in release_blocked:
            logger.info(f"  ⏭️  Skip: {release_blocked[series]}")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        outcome     = analysis["outcome_to_buy"]
        confidence  = analysis["confidence"]
        side        = outcome.lower()

        entry_price = (
            market["outcomes"][0]["price"] if outcome == "Yes"
            else market["outcomes"][1]["price"]
        )

        # analysis["my_probability"] and analysis["edge"] are always expressed
        # relative to YES (per the AI prompt: "your probability minus market
        # price"). When the trade is on NO, flip both so sizing and the log use
        # the side actually being bought instead of comparing mismatched sides.
        if outcome == "Yes":
            side_probability = analysis["my_probability"]
            side_edge        = analysis["edge"]
        else:
            side_probability = 1 - analysis["my_probability"]
            side_edge        = side_probability - entry_price

        # Resting (maker) buy: size on the limit price at/near the bid, no fill buffer
        use_maker, size_price, size_buffer = False, entry_price, None
        if config.MAKER_ORDERS and not config.PAPER_TRADING:
            if len(maker_orders.resting(state)) >= config.MAKER_MAX_RESTING:
                logger.info(f"  ⏭️  Skip: already {len(maker_orders.resting(state))} waiting buy order(s) "
                            f"(max {config.MAKER_MAX_RESTING})")
                time.sleep(config.DELAY_BETWEEN_ANALYSES)
                continue
            limit_price = client.maker_quote(market["id"], side, config.MAKER_IMPROVE_MIN_SPREAD)
            if limit_price is None:
                logger.info(f"  ⏭️  Skip: no usable bid/ask on {market['id']} for a waiting buy")
                time.sleep(config.DELAY_BETWEEN_ANALYSES)
                continue
            use_maker, size_price, size_buffer = True, limit_price, 0.0

        if not config.PAPER_TRADING:
            # Hard total exposure limit
            if state["real_money_spent"] + maker_orders.reserved_usd(state) >= config.TOTAL_EXPOSURE_LIMIT:
                logger.info(Fore.RED + f"  🛑 Total exposure limit (${config.TOTAL_EXPOSURE_LIMIT:.0f}) reached — no new trades" + Style.RESET_ALL)
                break
            remaining = real_money_remaining(state, config)
            if remaining <= 0:
                bet_amount = config.bet_size(side_probability, entry_price, config.PAPER_STARTING_BALANCE)
                use_real   = False
                logger.info(
                    Fore.YELLOW +
                    f"  ℹ️  Real money cap reached (${config.REAL_MONEY_LIMIT:.0f}). "
                    f"Falling back to paper trade." + Style.RESET_ALL
                )
            else:
                # Use cached live balance for bet sizing
                live_balance = cached_live_balance or remaining
                bet_amount = min(
                    config.bet_size(side_probability, size_price, live_balance, size_buffer),
                    remaining,
                    live_balance * 0.25,   # never bet more than 25% of available cash
                )
                use_real = True
        else:
            bet_amount = config.bet_size(side_probability, entry_price, config.PAPER_STARTING_BALANCE)
            use_real   = False

        if bet_amount < config.MIN_BET_SIZE:
            logger.info(f"  ⏭️  Skip: bet size ${bet_amount:.2f} under ${config.MIN_BET_SIZE:.0f} minimum "
                        f"({side_probability:.0%} vs {entry_price:.2f} {outcome} price)")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        if use_maker and use_real:
            maker_orders.place(client, state, logger, config, market, analysis, outcome, size_price, bet_amount)
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        order_result = client.place_order(
            ticker    = market["id"],
            side      = side,
            amount_usd= bet_amount,
            price     = entry_price,
            dry_run   = not use_real,
        )

        if order_result is None:
            logger.error(f"  ❌ Order failed for {market['id']} — skipping.")
            time.sleep(config.DELAY_BETWEEN_ANALYSES)
            continue

        actual_cost = order_result.get("cost_usd", bet_amount)
        trade_mode  = "LIVE" if use_real else "PAPER"
        color       = Fore.GREEN if use_real else Fore.CYAN

        logger.info(
            color +
            f"\n  ✅ {trade_mode} TRADE PLACED\n"
            f"     Market:    {market['question'][:55]}\n"
            f"     Bet:       BUY '{outcome}'  x{order_result.get('count', '?')} contracts\n"
            f"     Cost:      ${actual_cost:.2f} @ {entry_price:.3f}\n"
            f"     AI says:   {side_probability:.0%} true prob vs {entry_price:.0%} market\n"
            f"     Edge:      {side_edge:+.1%}\n"
            f"     Reasoning: {analysis['reasoning'][:100]}"
            + Style.RESET_ALL
        )

        if use_real:
            state["real_money_spent"] += actual_cost
            # daily_loss tracks realized losses only, not new spend
            # (new spend is not a loss until a position resolves against us)

        trade_record = {
            "timestamp":      datetime.now().isoformat(),
            "mode":           trade_mode,
            "series":         market["id"].split("-")[0],
            "market_id":      market["id"],
            "question":       market["question"],
            "outcome":        outcome,
            "contracts":      order_result.get("count", "?"),
            "entry_price":    entry_price,
            "cost_usd":       actual_cost,
            "ai_confidence":  confidence,
            "ai_probability": analysis["my_probability"],
            "edge":           analysis["edge"],
            "reasoning":      analysis["reasoning"],
            "key_risks":      analysis["key_risks"],
            "status":         "open",
            "url":            market.get("url", ""),
        }

        state["open_positions"][market["id"]] = trade_record
        log_trade(trade_record, config)
        prediction_log.record("trade", market, analysis, side=outcome, price=entry_price,
                              bet_usd=actual_cost, mode=trade_mode)

        time.sleep(config.DELAY_BETWEEN_ANALYSES)

    open_count = len(state["open_positions"])
    if not config.PAPER_TRADING:
        logger.info(
            f"\n📊 Real spent: ${state['real_money_spent']:.2f} / ${config.REAL_MONEY_LIMIT:.2f}"
            f"  |  Daily loss: ${state['daily_loss']:.2f} / ${config.DAILY_LOSS_LIMIT:.2f}"
            f"  |  Open positions: {open_count}"
        )
    else:
        logger.info(f"\n📊 Open positions: {open_count}")
    if hasattr(analyzer, "pop_stats"):
        s = analyzer.pop_stats()
        logger.info(
            f"🧮 Claude calls this cycle: {s['calls']}  |  answered from cache: {s['hits']}  |  "
            f"tokens in/out: {s['in_tokens']:,}/{s['out_tokens']:,}  |  "
            f"since start: {s['total_calls']} calls, {s['total_hits']} cached"
        )
    logger.info(f"⏰ Next cycle in {config.CYCLE_INTERVAL_MINUTES} minutes...\n")


def main():
    config = BotConfig()
    print_banner(config)

    if not config.validate():
        print(Fore.RED + "\n❌ Fix your .env / Railway variables before continuing.")
        sys.exit(1)

    logger   = BotLogger(config.LOG_FILE, config.LOG_TO_FILE)
    client   = KalshiClient(config)
    analyzer = AIAnalyzer(config, logger)

    if not config.PAPER_TRADING:
        live_balance = client.get_balance()
        if live_balance is not None:
            logger.info(Fore.GREEN + f"💳 Kalshi account balance: ${live_balance:.2f}" + Style.RESET_ALL)
        else:
            logger.warning("Could not fetch Kalshi balance — check API credentials.")

    state = {
        "open_positions":   {},
        "real_money_spent": 0.0,
        "daily_loss":       0.0,
        "last_reset_date":  date.today(),
    }
    load_daily_loss(state, logger)
    load_exit_memory(state, logger)
    if not config.PAPER_TRADING:
        maker_orders.load(state, logger)
        maker_orders.reconcile_at_startup(client, state, logger, config)
        logger.info(f"📌 Waiting (maker) buy orders: {'ON' if config.MAKER_ORDERS else 'off'}")

    # ── Load existing Kalshi positions into state on startup ───
    # This prevents the series cap from resetting on every redeploy
    if not config.PAPER_TRADING:
        existing = client.get_positions()
        if existing:
            # Log first position's raw fields so we can verify cost field name
            logger.info(f"🔍 Sample position fields: {list(existing[0].keys())}")
        skipped_closed = 0
        for pos in existing:
            # Kalshi also lists markets we've fully exited or that settled
            # (0 contracts held). Those aren't open — don't count them.
            if float(pos.get("position_fp", 0) or 0) == 0:
                skipped_closed += 1
                continue
            built = kalshi_position_record(client, pos, "loaded from Kalshi on startup")
            if built:
                rec, raw_cost = built
                ticker = rec["market_id"]
                if ticker in state.get("dead_positions", set()):
                    # held to expiry: count the money, don't re-run exits on it
                    state["real_money_spent"] += rec["cost_usd"]
                    logger.info(f"   • {ticker}: held to expiry (dead) — cost ${rec['cost_usd']:.2f}")
                    continue
                state["open_positions"][ticker] = rec
                state["real_money_spent"] += rec["cost_usd"]
                logger.info(f"   • {ticker}: {rec['outcome']} x{rec['contracts']:g}  cost ${rec['cost_usd']:.2f}  "
                            f"(Kalshi exposure ${raw_cost:.2f})")
        if existing:
            logger.info(f"📂 Loaded {len(state['open_positions'])} open positions from Kalshi "
                        f"(${state['real_money_spent']:.2f} at risk) — skipped {skipped_closed} closed "
                        f"of {len(existing)} listed")
        else:
            logger.info("📂 No existing positions found on Kalshi")

    # ── Load persisted auto-blacklist ──────────────────────────
    blacklist_file = "auto_blacklist.txt"
    if os.path.exists(blacklist_file):
        with open(blacklist_file) as f:
            for line in f:
                ticker = line.strip()
                if ticker:
                    client.BLACKLIST.add(ticker)
        logger.info(f"📋 Loaded {len(client.BLACKLIST)} blacklisted tickers")

    # ── Start status server for the dashboard ──────────────────
    status_server.start(state, client, config)
    logger.info(prediction_log.startup_message())
    if not config.FRED_API_KEY:
        logger.warning("FRED_API_KEY not set — jobs/Fed/GDP/CPI live data will show as unavailable")

    mode_str = "LIVE" if not config.PAPER_TRADING else "PAPER"
    logger.info(f"🚀 Bot started in {mode_str} mode [v2.25 — pause switch for new bets]")
    logger.info(f"⏸️  New bets: {'PAUSED' if config.PAUSE_NEW_BUYS else 'on'}")
    logger.info(f"📡 Scanning {config.MARKETS_TO_SCAN} markets every {config.CYCLE_INTERVAL_MINUTES} min")
    if not config.PAPER_TRADING:
        logger.info(f"💵 Real money cap: ${config.REAL_MONEY_LIMIT:.0f}")
        logger.info(f"🛑 Daily loss limit: ${config.DAILY_LOSS_LIMIT:.0f}")
    logger.info(f"🎯 Min confidence: {config.MIN_CONFIDENCE_TO_TRADE:.0%}  |  Max bet: ${config.MAX_BET_SIZE:.0f}\n")

    run_cycle(client, analyzer, logger, config, state)

    schedule.every(config.CYCLE_INTERVAL_MINUTES).minutes.do(
        run_cycle, client, analyzer, logger, config, state
    )

    print(Fore.GREEN + "\n✅ Bot is running! Press Ctrl+C to stop.\n")

    try:
        while True:
            schedule.run_pending()
            time.sleep(30)
    except KeyboardInterrupt:
        print(Fore.YELLOW + "\n👋 Bot stopped.")
        if not config.PAPER_TRADING:
            print(f"Total real money spent: ${state['real_money_spent']:.2f}")
            print(f"Daily loss tracked:     ${state['daily_loss']:.2f}")


if __name__ == "__main__":
    main()
