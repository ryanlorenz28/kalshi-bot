---
name: kalshi-bot
description: Working rules, architecture, deploy workflow, and past-bug lessons for Ryan's live Kalshi trading bot (ryanlorenz28/kalshi-bot). Use this skill for ANY work in this repo — editing main.py, kalshi_client.py, ai_analyzer.py, bot_config.py or status_server.py, debugging orders or Railway deploys, changing market selection, reviewing trades or positions, adding signals (including whale/leaderboard tracking), or answering questions about how the bot works. This bot trades real money, so load this before touching any file.
---

# Kalshi Bot

This bot places **real-money trades**. A push to `main` goes live on Railway within minutes. Treat every change as a production change.

Ryan owns the bot and has no prior coding experience. He approves changes; you explain them in plain English.

---

## 1. What the bot does

A Python bot that uses Claude (`claude-sonnet-4-6`) to analyze binary Kalshi macro prediction markets (jobs, Fed, GDP, CPI, crypto, equities, commodities, a few misc events) and place trades when it finds enough edge. Sizing (`bot_config.bet_size`, v2.4+) is 10% Kelly on the real edge: Claude's probability for the side being bought versus that side's price plus the 3¢ fill buffer plus Kalshi's taker fee (`KALSHI_FEE_RATE` 0.07 × cost × (1 − cost), v2.12; 0.07 is applied to every series, which is conservative if some series are cheaper). The bet is capped at 10% of balance and $15, and the trade is skipped when the math says under $3.

| File | Role |
|---|---|
| `main.py` | Main loop: fetch markets, analyze, size, trade, manage positions, stop losses |
| `kalshi_client.py` | Kalshi Trade API v2: auth/signing, market fetch, `place_order`, `sell_position`, `_to_book_order` |
| `ai_analyzer.py` | Builds context (live FRED + CoinGecko data) and asks Claude for a probability |
| `bot_config.py` | Limits, sizing, edge threshold, series list, per-series caps |
| `status_server.py` | `/status` endpoint for Ryan's dashboard; must read `PORT` from env |
| `auto_blacklist.txt` | Persisted list of zero-fill tickers |

External data: FRED (`DFEDTARU`, `UNRATE`, `PAYEMS`, plus last released real GDP, labeled as lagging), CoinGecko for crypto prices.

Hosting: Railway, auto-deploys from the `main` branch. In-process state resets on every redeploy.

Series list: verified tickers only, in `macro_tickers` inside `kalshi_client.get_markets` (the order only breaks ties since v2.20; the soonest-settling markets are analyzed first). `KXMVE` combo/parlay tickers are filtered out on both the targeted and fallback fetch paths. Tesla (`KXTSLA`) and Nvidia (`KXNVDA`) are removed on purpose.

---

## 2. Hard rules

These are not suggestions. If a task seems to require breaking one, stop and ask Ryan.

1. **Protected settings need Ryan's explicit "yes" in this session.** Do not change, even "temporarily":
   - Money limits: `REAL_MONEY_LIMIT`, `TOTAL_EXPOSURE_LIMIT`, daily loss limit, `MAX_OPEN_POSITIONS`
   - Sizing: `MIN_BET_SIZE`, `MAX_BET_SIZE`, Kelly fraction, `MIN_EDGE_TO_TRADE`, `MAX_EXPOSURE_PER_SERIES` and its overrides
   - Stop-loss thresholds and dead-position rules
   - Anything that switches the bot between paper/dry-run and live
   - Order logic in `place_order`, `sell_position`, `_to_book_order`
   Show Ryan the exact before/after values and wait for approval.
2. **Never touch secrets.** Never print, log, echo, commit, or paste API keys, the Kalshi private key, the Anthropic key, FRED keys, or GitHub tokens. Never hardcode them. Never `cat` `.env` files. If a key looks wrong, tell Ryan which env var to check in Railway; don't ask him to paste it.
3. **Paper/dry-run first.** Any change to trading behavior runs in dry-run before it reaches `main`. First check `bot_config.py` and `main.py` for an existing paper/dry-run flag (grep for `PAPER`, `DRY_RUN`, `SIMULATE`). If none exists, propose adding a `DRY_RUN` env var that makes `place_order` and `sell_position` log the order they *would* send and return without calling Kalshi. Adding that flag is itself an order-logic change, so get approval.
4. **Plan before editing.** Before changing code, write a short plan: which files, which functions, what changes, what could go wrong, how you'll test it. Wait for Ryan's OK on anything touching rule 1 or deployment.
5. **Check your work after editing.** Re-read the changed lines, compile every changed file, and confirm the change does what the plan said and nothing more. Small, targeted edits only; no drive-by refactors.
6. **Pushing to `main` is a deploy.** Don't push without telling Ryan it will go live and getting a go-ahead.
7. **Never invent "live" data.** If a data source isn't available, say so in the analyzer context. Don't hardcode snapshot numbers.
8. **Never add a series ticker you haven't verified** against Kalshi's official fee schedule or a live API call that returns markets.

---

## 3. Workflow, step by step

1. **Sync.** `git pull origin main`. Confirm you're on `main` and the remote is `ryanlorenz28/kalshi-bot`.
2. **Locate before editing.** Use `grep -n "<pattern>" <file>.py` to find the spot, then view only that line range. Don't rewrite whole files.
3. **Plan** (rule 4). Get approval if needed.
4. **Edit** with targeted replacements.
5. **Compile every changed file:** `python3 -m py_compile <file>.py && echo OK`. Fix anything that fails before going further.
6. **Dry-run test** (rule 3) for any trading-behavior change: run one cycle locally with `DRY_RUN` on and check the logs for the expected decisions and order payloads. Never run locally in live mode.
7. **Bump the version marker** in the startup log for significant changes (e.g. `[v2.2 — <short description>]`).
8. **Commit** with a plain message describing what changed and why.
9. **Push** to `main` only after Ryan's go-ahead.
10. **Confirm the deploy.** Ask Ryan to check Railway logs for the new version marker. If the old marker still shows, Railway served a cached build: make a trivial commit to a non-Python file (e.g. `nixpacks.toml`) and push again.
11. **Confirm health.** First live cycle should show markets fetched, analysis running, and no 4xx errors. `/status` should respond.

---

## 4. Past bugs and lessons

Check this list before working in any of these areas.

**Kalshi API**
- The v1 order endpoint was deprecated and returned a quiet 410 for ~3 months before anyone noticed. Orders now go to V2 `/portfolio/events/orders`. Treat any 404/410 from Kalshi as a possible deprecation and say so loudly.
- V2 order shape: prices and counts are **strings**, orders are `bid`/`ask` on the **YES leg only**. `_to_book_order` maps yes/no + buy/sell onto that. Don't bypass it.
- `count` must be a float (V2 requires `>= 0.01`), not an int.
- Don't send `time_in_force`; it caused repeated 400/409s and was removed. (Note: `_submit_order_v2` currently sends `"time_in_force": "immediate_or_cancel"`, and that has been working live. Leave it unless orders start failing.)
- Sells (v2.7+) are priced off the side's **bid** (NO bid = 1 − YES ask) minus `SELL_BUFFER` (2¢). Before v2.7, sells were priced off the ask, so they almost never filled ("Sell order not filled").
- `sell_position` first checks Kalshi holdings and only sells the side actually held, capped at the contracts held. On the YES-only book, "selling" a side you don't hold *opens* the opposite position: that's how a 1-contract Gemini YES got bought. If the holdings lookup fails, it doesn't sell. `reduce_only` in the payload is still `False`; its behavior on NO positions hasn't been verified.
- Signing: RSA-PSS with DIGEST_LENGTH salt (not PKCS1v15), and the signed path must include the full `/trade-api/v2` prefix.
- Private key from Railway env must go through the normalization function (handles literal `\n`, missing PEM headers, single-line base64). Don't remove it.
- Authenticated endpoints fail on an unfunded account. Rule this out before debugging auth.
- Waiting (maker) buys, v2.18, `maker_orders.py`, off unless `MAKER_ORDERS = True`: a post-only `good_till_canceled` order with `expiration_time` (Unix seconds), priced 1¢ above the side's bid when the spread is 3¢ or more, else at the bid. `client_order_id` starts with `kbot-`. Cancel is `DELETE /portfolio/events/orders/{id}?market_ticker=...`, single-order lookup is `GET /portfolio/orders/{id}` (`fill_count_fp`, `remaining_count_fp`, `status` resting/canceled/executed, `maker_fill_cost_dollars`), and the list is `GET /portfolio/orders?status=resting`. Waiting orders reserve their cost against every limit, are saved to `$DATA_DIR/resting_orders.json`, and startup cancels any `kbot-` order the bot doesn't recognise (Ryan's manual orders are never touched). Sells stay immediate. `reduce_only=true` is only accepted with `immediate_or_cancel`.
- Fees per series come from `GET /series/{ticker}` (`fee_type`, `fee_multiplier`; public). As of Nov 2026, `quadratic_with_maker_fees` charges resting orders 0.25× the taker fee: all core macro series (KXPAYROLLS, KXU3, KXCPI, KXFED, KXGDP, KXRATECUTCOUNT) are this type. Multiplier 0 means no fees (e.g. KXBTCY, KXETHY). `KXNDAQ` in the series list returns no series and no markets, so it's an unverified ticker to remove (needs Ryan's OK).

**YES/NO asymmetry** (the most repeated bug source)
- The price to buy NO is the NO ask, which equals `1 - yes_bid`. It is **not** `1 - yes_ask`, which understates NO's cost by the spread and overstated NO edge until v2.3. `_normalize` uses `_no_buy_price` for this; don't reintroduce `1 - yes_price`.
- `my_probability` is always relative to YES. When logging, computing edge, or sizing a NO trade, use `1 - my_probability` and the NO price. The analyzer re-checks NO-trade edge against the real NO price.

**Bet sizing**
- Before v2.4, size came from Claude's *confidence* versus 50%, ignoring the market price, so nearly every trade hit the $15 max. Size must come from the side's probability versus the price actually paid.
- With a ~$160 balance, 10% Kelly needs roughly 12+ points of edge (after the 3¢ buffer) to clear the $3 minimum. Few trades placed is expected, not a bug.
- `place_order` rounds contracts down, so actual cost can land a few cents under the sized amount.
- `MIN_EDGE_TO_TRADE` is 8% (v2.16, raised from 5% with Ryan's approval) because fees plus the 3¢ buffer ate most of a 5% edge. The prompt reads the value from config, so Claude is told the same threshold. At a ~$160 balance the $3 minimum bet already needs 7–18 points of edge, so this mostly matters once the balance grows. The dollar caps still ignore fees.
- Any change touching side logic needs a dry-run check of one YES trade and one NO trade.

**Risk logic**
- `daily_loss` counts **realized losses only** (stop-loss exits), never new trade spend. It used to trip the daily limit on busy days.
- Hard -70% stop loss fires regardless of days to expiry.
- Exits value positions at the **midpoint** of bid and ask, and never sell when the spread is over `MAX_SELL_SPREAD` (10¢) or the bid or ask is missing (v2.21). They log `book too thin ... holding` and re-check next cycle. Why: on Nov 4 overnight, market makers pulled their bids on the November jobs markets. The bot valued its YES positions at a lone 15¢ bid, hit the −70% hard stop and sold 58 + 22 contracts at 15¢ while fair value was ~60–75¢ (bids back at 72¢ days later), costing about $40. This only started costing money after v2.7 made sells actually fill. Kalshi's public `GET /markets/trades?ticker=...` shows the fills and is the quickest way to audit a suspicious exit.
- Dead positions (down 70%+ and price < $0.10) are removed from active tracking and never sold. Since v2.24 the dead list is saved in `$DATA_DIR/exit_memory.json`, so a redeploy doesn't re-run the hard stop on them (on Nov 8 a restart forgot the Fed April 4.25% NO was being held to expiry and sold it). Repeated sells on illiquid near-zero contracts just waste cycles. `KXFED-27APR-T4.00` is a known dead position; leave it.
- The per-series cap exists because one Tesla series once absorbed $110+ and lost it all. Never weaken it without approval.
- `fill_count=0` tickers are auto-blacklisted to `auto_blacklist.txt`.
- Stop-loss cooldown (v2.24): a market sold at a stop-loss or hard stop isn't bought again for `STOP_LOSS_COOLDOWN_DAYS` (3). The market scan skips it, and the list is saved in `exit_memory.json`. Before this, the bot could sell at a stop-loss and buy the same market back in the same cycle. Take-profit sales don't start a cooldown.
- The $450 `REAL_MONEY_LIMIT` means **money at risk at once** (Ryan's choice), not lifetime spend. On startup, positions load from Kalshi using `market_exposure_dollars` (cost of contracts held now). Before v2.5 the bot used `total_traded_dollars` (lifetime volume) and also loaded markets with 0 contracts held (sold or settled). That kept the position limit and money caps maxed, so no new trades ran. Take-profit and stop-loss sales both subtract their cost from `real_money_spent`. Dead positions stay counted because they're still held.
- Each live cycle (v2.10) starts with `sync_positions`. It drops tracked positions Kalshi no longer shows (settled or sold elsewhere), adds ones opened elsewhere, refreshes contract counts and cost, and resets `real_money_spent` to Kalshi's total exposure, dead positions included. A failed lookup, or an empty list while positions are tracked, changes nothing. Dead tickers are remembered in `state['dead_positions']` so they aren't re-added every cycle. Use `get_positions_checked()` (None on failure) for anything that must not mistake a failed call for an empty portfolio.

- Pause switch (v2.25): `PAUSE_NEW_BUYS = True` in `bot_config.py` stops all new buys and cancels the bot's waiting buys each cycle. Sync, exits and prediction logging keep running, so Claude API costs continue. `/status` shows `new_bets_paused`. Turning it off needs Ryan's yes.

**Market selection**
- Guessed tickers (`KXAAPL`, `KXCLIM`, `KXVIX`) silently return nothing and waste the fetch budget.
- Market selection (v2.20+): `get_markets` fetches up to 100 markets per series (Kalshi lists many untradeable ones first; 10 per series hid about 60% of tradeable markets, including Fed decisions, GDP and near-term CPI), then analyzes the **soonest-settling** 20 so the prediction log fills faster. Series order only breaks ties. Held and dead-position markets, and series at their cap, are passed in as skips so they don't waste slots. Waiting-order markets are passed as `include_tickers` and analyzed first, so a stale waiting buy gets canceled when Claude changes its mind (v2.22; v2.20 wrongly skipped them, which silently disabled that cancel). When testing changes to market selection, use the real `get_markets` against a snapshot: fake `get_markets` stubs hid that bug (before v2.20, CPI was put last because its cap crowded out slots). A failed series fetch (e.g. 429) is now logged instead of silently dropped. Dead positions are skipped so the bot never buys more of a market it's holding to expiry; their cost still isn't counted toward the series cap (known gap).
- `KXMVE` combo bundles must stay filtered on both fetch paths.

**Data**
- Hardcoded "live data" is worse than no data. It once fed the AI June figures labeled as current.
- No free live feed exists for Tesla deliveries/production, which is why that series is out.
- A mid-cycle "likely losing" read can be wrong (a GDP position called a loser paid +115%). Don't recommend selling on a hunch.
- Don't hardcode release dates (a stale CPI date was removed from the analyzer).
- Release schedule = Kalshi's own close times: the economic-data markets close one minute before the release (jobs and CPI 8:29 AM ET, Fed 1:59 PM ET). `release_guard.py` (v2.23) blocks new buys and cancels waiting buys in the jobs / CPI (incl. eggs) / Fed / GDP groups from 12h before to 6h after a release (`RELEASE_GUARD_*` in `bot_config.py`). If the lookup fails it blocks rather than allows; exits are unaffected. Why: on Nov 6 the bot's waiting bids on unemployment >4.2% and jobs >80K were filled within hours of the jobs report, right before prices fell further (adverse selection), while FRED hadn't updated yet.
- Decision cache (v2.13+, `ai_analyzer.py`): Claude is only re-asked when the YES price moves 3¢+, the answer ages out (30 min within 1 day of resolution, 2h within a week, else 6h; 24h for a SKIP with under 2% edge on a market more than a week out, v2.17), or, for macro series, the FRED data changes (a new release). Cached answers are re-run through `_apply_rules` against today's prices, so stale trades get blocked, and they are not re-logged to the prediction log. An "unavailable this cycle" FRED fallback counts as no data, so outages keep the cached answer (v2.14). `CACHE_ENABLED = False` in `bot_config.py` turns it off. Each cycle logs `🧮 Claude calls this cycle: ...` with token counts.

**Railway**
- Railway once watched `master` while edits went to `main`, so deploys silently didn't happen. If changes don't show up, check the deploy branch first.
- Cached builds: see workflow step 10.
- `status_server.py` must use `int(os.environ.get("PORT", 8080))`; a hardcoded port gave a 404.
- Redeploys wipe in-process state. Anything that must survive goes in a file or external store.
- Durable storage is a Railway volume at `$DATA_DIR` (`/data`). `prediction_log.py` (v2.8) writes every Claude prediction to `$DATA_DIR/predictions.jsonl` and settlements to `results.json`, then scores Claude vs the market mid price every 6h (logs + `/status` → `predictions`). Today's realized losses (`daily_loss`) are saved to `$DATA_DIR/daily_loss.json` (v2.9) and restored on startup if the date matches, so redeploys don't reset the $50 limit. The day is the container's date (UTC). `trades.csv` is still in-container and gets wiped on redeploy.
- When the daily loss limit is hit (v2.11+), only new trades stop. Sync, stop-losses and take-profits still run every cycle, and realized losses can push `daily_loss` past $50. Before v2.11 the whole cycle stopped, exits included.

---

## 5. Reporting back to Ryan

- Short and plain. No filler, no preamble, no pep talk.
- Lead with the result: what changed, whether it's live, whether anything needs his action.
- Explain technical terms in one plain sentence if you must use them.
- Give exact steps when he has to do something (e.g. "In Railway → Deployments → View logs, look for `[v2.2`").
- Say clearly when something failed or you're unsure. Never call something fixed until it's confirmed in logs.
- Ask for approval as a direct yes/no question with the exact values involved.

Example:
> Fixed: NO trades were logging the wrong edge. Changed 2 lines in `main.py`, compiled OK, dry-run showed correct edge on 1 YES and 1 NO trade. Not pushed yet. Push to `main` and go live? (yes/no)

---

## 6. Paper-testing a whale-tracking signal

Goal: find out whether copying top Polymarket/Kalshi leaderboard traders would have made money, **without placing a single real order**.

**Isolation (non-negotiable)**
- Build it as a separate module (e.g. `whale_signal.py`) that never imports or calls `place_order` or `sell_position`.
- It records "shadow trades" only. It does not feed the live sizing, edge, or trade decision until Ryan explicitly approves after reviewing results.
- Gate it behind its own env flag (e.g. `WHALE_SHADOW=on`), off by default.

**Before writing code, verify data sources**
- Confirm which leaderboard and per-trader trade data is actually available and allowed (Polymarket's public data and on-chain activity; whatever Kalshi publicly exposes, which may be limited). Check current docs and terms; don't assume endpoints exist. Report findings to Ryan before building.
- Polymarket markets won't map cleanly to Kalshi markets. Only shadow-trade cases where the event, resolution source, and date clearly match, or keep Polymarket shadow trades scored on Polymarket's own resolution.

**What to record for each shadow trade**
- Time the whale's trade was detected (not when it happened), trader ID, market, side, whale's price, and **the price you could have gotten at detection time**. Copy-traders always arrive late; scoring at the whale's price overstates results.
- Hypothetical size using the bot's normal sizing rules, with Kalshi fees included.
- Final resolution and P&L once the market settles.

**Persistence**
- Railway state resets on redeploy, so shadow trades must be written somewhere durable (a Railway volume, or a small external store). Ask Ryan which before building.
- Add a read-only section to `/status` so shadow results show on the dashboard.

**Deciding whether it works**
- Compare against two baselines on the same markets: the bot's own picks, and simply doing nothing.
- Wait for a meaningful number of **resolved** shadow trades across several series and weeks before drawing conclusions. A handful of wins is noise.
- Watch for the signal only working on one trader or one series; that's concentration risk, not an edge.
- Present Ryan a plain summary: number resolved, win rate, net P&L after fees and slippage, versus baselines.

**Going live (only after all of the above)**
- Requires Ryan's explicit approval, as a separate change.
- Start as a small input to the existing analysis (e.g. context for the AI) or with its own tiny dollar cap, inside all existing limits. Never as a way around them.
