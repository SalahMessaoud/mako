# Project Review — Mako v3.0 (`solbot`)

**Date:** 2026-11-29  
**Reviewed Revision:** `26c482d` (`main`)  
**Verification:** Static audit across all 19 modules in `src/` and 9 modules in `tests/`, execution of all **172 unit tests** (`OK` in 4.0s), and targeted reproduction harness confirming each bug below against live classes.

---

## Executive Summary

Mako v3.0 is substantially better engineered than typical open-source Solana trading bots. Its standout strength is **defensive distributed-state handling**: tri-state transaction/RPC outcomes (`confirmed` / `failed` / `unknown`), idempotent retry semantics, crash-safe pending buy rows, verified-only position closes, realistic paper-trading fee/curve-liquidity deductions, and an isolated socket-blocking test suite.

At the same time:
1. **Seven verified bugs** remain across paper crash recovery, Jito bundle submission, live Jito tip / entry-price accounting, Token-2022 safety checks, configuration & creator-blacklist wiring, Telegram UI state/blocking, and RPC wallet transaction parsing.
2. **`src/bot.py` (3,109 LOC)** has grown into a God object that mixes strategy evaluation, execution state machines, wallet RPC parsing, and reporting.
3. **Trading expectancy remains unproven/negative** across recorded sessions (`-2.64 SOL` over 442 trades in Feb 2026; negative across Nov 15 paper runs), driven primarily by entry selection, stop-loss gap risk on bonding curves, and default strategy settings (`STRATEGY=multi` enabling `sniper`).

---

## 1. Architectural Strengths

- **Tri-State Outcome Model (`confirmed` / `failed` / `unknown`):**
  - `src/txutil.py:24-53`, `src/onchain.py:28-74`, and `src/wallet.py:49-72` separate *"the chain answered zero/absent"* from *"the RPC failed (`None` / `UNKNOWN`)."*
  - Unreadable RPC state is not cached (`src/onchain.py:123-126`), does not trigger false graduation grace periods (`src/bot.py:2938-2956`), and does not blacklist tokens (`src/bot.py:1974-1980`, `src/safety.py:111-120`).
- **Anti-Double-Spend & Position Accounting Invariants:**
  - **Buys never re-send on timeout:** Signatures are watched until `BLOCKHASH_EXPIRY_SEC` (`90s`) before being treated as expired (`src/pumpportal.py:86-136`, `src/jupiter.py:99-144`).
  - **Partial sells never double-fire:** `resend_on_timeout=False` plus `_partial_hold` (`src/bot.py:2857-2883`) prevents two `50%` attempts from selling `75%`.
  - **Crash-safe buy persistence & verified closes:** Live buys insert a `pending=True` row into SQLite *before* fill resolution (`src/bot.py:2227-2236`), and live positions are never closed on unconfirmed sells unless two spaced RPC reads confirm zero token balance (`src/bot.py:2693-2703`, `src/bot.py:2821-2847`).
  - **Lightning wallet mismatch guard:** `src/bot.py:2368-2381` verifies `owner_found` in `getTransaction` and disables Lightning for the session if `PUMPPORTAL_API_KEY` belongs to a different wallet than `WALLET_PRIVATE_KEY`.
- **Realistic Paper Cost & Liquidity Model:**
  - Charges size-capped priority fees, Jito tips, percentage fees, and 2x emergency-exit slippage (`src/bot.py:2041-2056`, `src/bot.py:2607-2616`).
  - Quotes pre-graduation paper sells directly from a fresh bonding-curve read (`vs * T / (vt + T)` capped at `real_sol`, `src/bot.py:2058-2086`) rather than stale DexScreener prices.
  - Enforces DB isolation between `paper` and `live` modes (`src/bot.py:232-242`).
- **Credential Hygiene & Hermetic Tests:**
  - Redacts `PUMPPORTAL_API_KEY` from logs and silences `websockets` debug handshake logging (`src/pumpportal.py:210-215`, `src/pumpportal.py:408-411`).
  - `tests/helpers.py:16-31` disables `.env` loading, scrubs credential env vars, and blocks outbound sockets so unit tests cannot touch mainnet or leak keys.

---

## 2. Verified Bugs & Vulnerabilities

### 2.1 [High] Paper-Mode Crash Recovery Loses Invested SOL, Mints SOL at `0.0`, & Resets ROI
- **Locations:** `src/bot.py:254-260`, `src/bot.py:405`, `src/bot.py:2621-2622`, `src/bot.py:3040-3048`, `src/wallet.py:93-101`, `src/wallet.py:138-154`
- **Verified Behavior:**
  1. **Proceeds vanish on recovered positions:** On restart, `MemeBot.__init__` creates `PaperWallet` with an empty `self.wallet.positions = {}`, while `self.risk.recover_positions()` restores open positions only into `self.risk.positions` *(note: `test_same_mode_restart_recovers_positions` in `tests/test_bot_trading.py:627-636` only asserts `MINT in again.risk.positions` and never tests selling after recovery)*. When a recovered paper position sells (`src/bot.py:2621`), `PaperWallet.sell()` checks `if not pos: return 0.0` (`src/wallet.py:140-142`) **before** `self.sol_balance += sol_received` (`src/wallet.py:150`). All SOL invested in pre-restart positions is permanently lost. (`src/bot_state.db` currently holds 1 open paper position in this state.)
  2. **ROI baseline & invested value corrupt after restart:** `MemeBot._report_status()` (`src/bot.py:3041-3045`) reads `initial = self.wallet.initial_sol` (which became `saved_bal` at `src/bot.py:256`) instead of reading `paper_initial_balance` from `bot_state` (unlike `src/monitor.py:199`), and computes `invested = summary['total_value'] - balance`, which evaluates to `0.0` when `self.wallet.positions` is empty.
  3. **Falsy `0.0` balance bug:** `initial_sol=saved_bal or config.paper_balance_sol` (`src/bot.py:256`) uses `or` instead of `is not None`; if `paper_balance` was saved as `0.0`, restarting mints `config.paper_balance_sol` (`2.0 SOL`) out of thin air.
- **Recommended Fix:**
  - Hydrate `PaperWallet.positions` from `self.risk.positions` during startup recovery, use `saved_bal if saved_bal is not None else config.paper_balance_sol`, and pass `paper_initial_balance` from `bot_state` into `PaperWallet.initial_sol`.

---

### 2.2 [High] Jito `sendBundle` Acceptance Stalls Dropped Buys for 90s Without RPC Fallback
- **Locations:** `src/pumpportal.py:106-124`, `src/pumpportal.py:318-334`, `src/pumpportal.py:357-385`, `src/jupiter.py:121-136`, `src/jupiter.py:221-237` (and `tests/test_real_paths.py:135-148`)
- **Verified Behavior:**
  - `_send_jito_bundle()` submits `[trade_tx, tip_tx]` to Jito's `sendBundle` endpoint. An HTTP 200 response with a bundle UUID only means Jito's block engine **queued the bundle for auction**, not that it won the auction or reached gossip.
  - Because `_local_trade()` (`src/pumpportal.py:321-323`) and `JupiterSwap._execute_swap()` (`src/jupiter.py:224-226`) immediately return `sig` when `_send_jito_bundle()` returns truthy, the signed transaction is **never sent to standard RPC** (explicitly asserted in `test_jito_bundle_path_returns_the_same_signature`, `tests/test_real_paths.py:147`).
  - When a bundle is dropped in the auction (common at a `0.001 SOL` tip, during non-Jito leader slots, or under Jito public IP rate limits), `buy()` / `buy_token()` polls `confirm_signature(..., timeout=90)` and returns `TradeResult(FAILED)` (`PENDING` after expiry) with `0` RPC sends and `1` attempt.
- **Recommended Fix:**
  - Poll Jito's `getBundleStatuses` / `confirm_signature` for a short window (e.g., 3–5 seconds); if the bundle has not landed, fall back to `send_signed_tx` over standard RPC using the **same signed `trade_tx`** (idempotent, same signature, without paying `tip_tx`).

---

### 2.3 [High] Live Jito Tip Accounting Bug Skews `entry_price` & Overstates Live Jito PnL
- **Locations:** `src/bot.py:2283-2293`, `src/bot.py:2813-2815`, `src/pumpportal.py:338-369`
- **Verified Behavior:**
  - In `_resolve_buy()` (`src/bot.py:2284-2288`):
    ```python
    sol_spent = -out.sol_delta
    fee_deduction = out.fee + self.cfg.jito_tip_sol
    sol_for_tokens = sol_spent - fee_deduction
    ```
  - **Bug A (unconditional subtraction when Jito was not used):** `self.cfg.jito_tip_sol` defaults to `0.001` even when `use_jito=False` or `result.via_lightning=True`. On a `0.02 SOL` trade without Jito, `_resolve_buy()` still subtracts `0.001 SOL`, skewing `entry_price` (`price_sol` / `price_usd`) **-5.00% below actual fill price**—which artificially inflates displayed PnL% and triggers take-profits early / stop-losses late.
  - **Bug B (`tip_tx` is a separate transaction when Jito *is* used):** `_send_jito_bundle()` (`src/pumpportal.py:360-369`) sends the Jito tip in a **second transaction (`tip_tx`)**, not inside `trade_tx`. Thus `out.sol_delta` read from `trade_tx` (`result.sig`) **never includes `jito_tip_sol`**. Subtracting `jito_tip_sol` from `trade_tx`'s `sol_delta` double-deducts a fee `trade_tx` never paid, while `sol_spent` (`pos.sol_invested`) on buy and `out.sol_delta` on sell (`src/bot.py:2815`) both omit the `0.001 SOL` transferred by `tip_tx`—overstating live PnL by `+0.002 SOL` per Jito round-trip.
- **Recommended Fix:**
  - Track whether a trade actually landed via a Jito bundle (`TradeResult.via_jito`). Do **not** subtract `jito_tip_sol` from `trade_tx`'s `sol_delta` when computing `sol_for_tokens` (`sol_for_tokens = -out.sol_delta - out.fee`); instead, when `via_jito` is confirmed, **add** `jito_tip_sol` to `sol_spent` on buys and **subtract** `jito_tip_sol` from `sol_received` on sells.

---

### 2.4 [High] Token-2022 Extension Blindspot in Layer-2 On-Chain Safety
- **Locations:** `src/onchain.py:22-23`, `src/onchain.py:447-487`
- **Verified Behavior:**
  - `TOKEN_2022` is defined at `src/onchain.py:23` (`1` hit in entire repo) and never referenced.
  - `_check_mint_account()` inspects only bytes `0..82` (`mint_authority` at `0`, `supply` at `36`, `decimals` at `44`, `freeze_authority` at `46`).
  - Verified via reproduction: a 250-byte `TOKEN_2022`-owned mint account with revoked base authorities and arbitrary extensions in bytes `165+` returns `verified=True, mint_authority_revoked=True, freeze_authority_revoked=True` with zero authority/extension warnings. Malicious Token-2022 tokens (e.g., copied on Raydium/Jupiter) carrying a **100% `TransferFeeConfig`**, **`PermanentDelegate`**, **`NonTransferable`**, or Honeypot **`TransferHook`** bypass Layer-2 safety.
- **Recommended Fix:**
  - Check `info.get("owner")` in `_check_mint_account()` (or query `jsonParsed` `extensions`). When `owner == TOKEN_2022` and `len(raw) > 82`, parse TLV extensions (after byte 165) and reject high/non-zero transfer fees, `PermanentDelegate`, `TransferHook`, `NonTransferable`, and frozen `DefaultAccountState`.

---

### 2.5 [Medium] Disconnected Configuration Parameters & Creator Blacklist Bypass
- **Locations:** `src/config.py:58`, `src/config.py:85-88`, `src/config.py:97`, `src/config.py:143-146`, `src/strategies.py:41-76`, `src/bot.py:1013`, `src/bot.py:1953-2039`, `src/main.py:68-69`
- **Verified Behavior:**
  1. **`db.is_creator_blacklisted()` is only checked in Momentum:** Across the entire codebase, `self.db.is_creator_blacklisted()` is called in **one place** (`src/bot.py:1013`, inside `_evaluate_onchain_momentum`). Neither `SniperStrategy.evaluate_new_token()` (`src/strategies.py:61-63`), nor `GraduationStrategy`, nor `_safety_gate()` (`src/bot.py:1953-2039`) checks `db.is_creator_blacklisted()`. A creator blacklisted in SQLite (from an earlier session or a Momentum rug) still passes `SniperStrategy` and `_safety_gate()` (if `< 80` recent txs).
  2. **Dead `.env` config fields (0 references outside `src/config.py`):**
     - `MIN_LIQUIDITY_USD` (`cfg.min_liquidity_usd`) — `safety.py:125` and `bot.py:1609` hardcode `$5,000`.
     - `MIN_TOKEN_AGE_SEC` (`cfg.min_token_age_sec`) — `safety.py:127-128` hardcodes `3s` / `60s`.
     - `REQUIRE_SOCIAL` (`cfg.require_social`) — never checked anywhere.
     - `SNIPER_MIN_DEV_BUY_SOL` (`cfg.sniper_min_dev_buy_sol`) — never passed to `SniperStrategy`; `src/strategies.py:75` hardcodes `if initial_buy_sol < 0.5:`.
     - `SOLANA_WSS_URL` (`cfg.wss_url`) — never used anywhere.
  3. **`--max-sol` CLI flag & Telegram `"Max Buy"` only affect Sniper:** `main.py:68-69` (`--max-sol`) and `telegram_ui.py:17` (`mb`) mutate `cfg.max_buy_sol`, whereas `RiskManager.calc_size()` (`src/risk_manager.py:251-258`) uses `momentum_max_buy_sol`, `graduation_max_buy_sol`, and `copy_max_buy_sol`.
- **Recommended Fix:**
  - Check `self.db.is_creator_blacklisted(signal.creator)` inside `_safety_gate()` (for non-`copy_trade` signals) and `SniperStrategy.evaluate_new_token()`.
  - Wire `min_liquidity_usd`, `min_token_age_sec`, `require_social`, and `sniper_min_dev_buy_sol` into `SafetyChecker` / `SniperStrategy` / `_run_post_graduation_buy` (or remove unused knobs from `Config` and docs).
  - Apply `--max-sol` as an upper ceiling across all strategy caps (or document it as sniper-only and expose per-strategy caps in Telegram UI).

---

### 2.6 [Medium] Telegram UI Strategy-Toggle Bug, Event-Loop Blocking & Sell Bypass
- **Locations:** `src/telegram_ui.py:227`, `src/telegram_ui.py:442-480`, `src/telegram_ui.py:649-710`, `src/notifications.py:52-110`
- **Verified Behavior:**
  1. **Momentum cannot be toggled (or re-enabled) in Telegram UI:** `_render_strategies()` (`src/telegram_ui.py:449-454`) and `_toggle_strategy()` (`src/telegram_ui.py:475-478`) check `hasattr(self.bot, "momentum")`. Because Momentum lives in `MemeBot._run_momentum()` with no `self.momentum` attribute, Telegram UI always renders `Momentum (not loaded)`, and if `momentum` is disabled, `_toggle_strategy("momentum")` refuses to re-enable it.
  2. **Synchronous I/O on the `asyncio` event loop:** While `poll_events()` runs via `asyncio.to_thread()` (`src/bot.py:2973`), `TelegramUI.handle_event()` executes on the main event loop and calls synchronous `self.bot.wallet.get_sol_balance()` (`src/telegram_ui.py:227`) plus synchronous `httpx.Client` methods (`send_with_keyboard`, `edit_message`, `answer_callback` in `src/notifications.py:52-110`), blocking WebSocket processing and the 500ms fast stop-loss loop during UI interactions.
  3. **Manual sells bypass `_spawn_sell`:** `_handle_sell()` and `_execute_sell_all()` (`src/telegram_ui.py:679-704`) `await self.bot._execute_sell(...)` inline inside `_poll_loop` (blocking poll ticks for up to 30–90s per position) without setting `self.bot._selling[mint]`.
- **Recommended Fix:**
  - Treat `"momentum"` as always initialized in `TelegramUI`.
  - Use `await self.bot._sol_balance()` in `_render_home()` and move `Notifier` UI HTTP calls off the event loop (`httpx.AsyncClient` or `asyncio.to_thread`).
  - Route manual Telegram sells through `self.bot._spawn_sell(...)`.

---

### 2.7 [Medium] Duplicate, Less-Capable Tx Parser in RPC Wallet Poller
- **Locations:** `src/bot.py:1387-1435` vs. `src/txutil.py:66-118`
- **Verified Behavior:**
  - `_parse_wallet_tx()` re-implements account-key and token-balance parsing instead of reusing `txutil._account_keys()` and `txutil._token_total()`.
  - Verified via reproduction: on a valid `jsonParsed` transaction where `uiTokenAmount.uiAmount` is `None` (with `amount: "500000000", decimals: 6`), `txutil.parse_tx_outcome()` correctly parses `token_delta = 500.0`, whereas `_parse_wallet_tx()` evaluates `amount = 0.0` and silently drops the copy-trade event. `_parse_wallet_tx()` also ignores `meta.loadedAddresses` (v0 Address Lookup Tables).
- **Recommended Fix:**
  - Refactor `_parse_wallet_tx()` to reuse `_account_keys()` and token-amount extraction in `src/txutil.py`.

---

## 3. Code Health & Maintainability Findings

1. **`src/bot.py` God Object (3,109 LOC):**
   - Houses ~38% of `src/` across `MintPool`, the 3-stage Momentum pipeline, RPC wallet polling, graduation polling, live/paper trade execution, reconciliation, and reporting.
   - **Recommendation:** Split into `momentum.py` (`MintPool` + Stage 1–3 pipeline), `executor.py` (buy/sell execution, verification, stuck-sell backoff, paper quotes), and `wallet_poller.py` (RPC copy-trade poller).
2. **Legacy `solana-py < 0.40` Pin (`requirements.txt:2`):**
   - Pinned solely for two synchronous RPC methods in `src/wallet.py:41-62` (`get_balance` and `get_token_accounts_by_owner_json_parsed`), requiring `asyncio.to_thread` wrappers in `bot.py`.
   - **Recommendation:** Replace those calls with direct async `httpx` JSON-RPC calls (matching `onchain.py` and `txutil.py`) and drop the `solana` package pin.
3. **SQLite Concurrency & Hot-Path Commits (`src/db.py:23-27`, `src/risk_manager.py:439-440`):**
   - `Database` uses `self._lock` on writes, but `SELECT` queries run unlocked on the same `check_same_thread=False` connection.
   - `RiskManager.check_exits()` runs a synchronous `UPDATE ... COMMIT` on the event loop every time `current_price >= pos.peak_price` (including noisy WebSocket trade ticks). Throttle peak-price DB writes (e.g., >2% new high or every few seconds).
4. **Packaging, Linting & CI:**
   - Modules use flat `src/` imports (`from config import Config`), requiring `cd src` or `sys.path` mutation in `tests/helpers.py`.
   - Adding a `pyproject.toml`, `ruff` configuration, and a GitHub Actions workflow running `python -m unittest` will catch regressions automatically.

---

## 4. Trading & Domain Assessment

- **Strong Exits, Unproven Entry Alpha:**
  - Recorded sessions (`analysis/overnight_analysis_feb17.md`: 375 trades, `-2.52 SOL`; `analysis/session_analysis_feb17_daytime.md`: 67 trades; Nov 15 `paper015*.db` runs: `-0.35 SOL` combined) show exit timing (`trailing_stop_tight`, `take_profit_full`, `trailing_stop_graduated`, copy-sell mirroring, and rug exits) consistently captures local tops before tokens die, while overall expectancy remains negative due to entry false positives and stop-loss slippage.
- **Default Strategy Footgun (`STRATEGY=multi`):**
  - `src/config.py:81` defaults `STRATEGY` to `multi`, enabling `sniper` by default despite empirical `15.7%` win rate and heavy wipeout rate against sub-slot Rust/shred bots. Defaulting to `momentum,graduation` (or `copy_trade,graduation`) aligns code defaults with `PAPER_TEST.md`.
- **Bonding-Curve Stop Gap Risk:**
  - Combining `NOSTOP_WINDOW_SEC=180` (`NOSTOP_MAX_STOP_PCT=40`) with an **8-second stop confirmation window** (`src/bot.py:747-751`, `src/risk_manager.py:486-491`) filters single-trade noise, but on a pump.fun bonding curve where coordinated dumps drain liquidity in 1–2 slots (`400–800ms`), waiting 8 seconds causes `fast_stop_loss` exits to realize `-40%` to `-60%` losses. Consider triggering immediate exit when on-chain `real_sol` drops sharply alongside price, rather than waiting 8 seconds on price alone.
- **Unaccounted Trade-Feed Data Burn (`PUMPPORTAL_TRADE_FEED`):**
  - With `PUMPPORTAL_TRADE_FEED=false`, creator-sell rug exits, buyer-uniqueness Sybil checks, real-time copy-trade WS events, and wallet discovery receive zero WebSocket events.
  - With `PUMPPORTAL_TRADE_FEED=true`, subscribing up to 50 buyer-tracking mints + 30 discovery mints + held positions (~80 concurrent tokens) consumes billed events (`0.01 SOL` per 10,000 events). Tracking `stream.trade_events * 1e-6 SOL` in status reports and subtracting it from net session ROI will give a truer picture of profitability.

---

## Prioritized Action Checklist

- [x] **P0:** Fix `PaperWallet` crash-recovery position hydration, `0.0` balance falsy check, and `paper_initial_balance` ROI calculation (`src/wallet.py`, `src/bot.py`).
- [x] **P0:** Add short Jito bundle status check + idempotent standard-RPC fallback so dropped bundles do not stall buys for 90s (`src/pumpportal.py`, `src/jupiter.py`, `src/txutil.py`).
- [x] **P0:** Fix live Jito tip accounting in `_resolve_buy` and `_verify_sell` so `jito_tip_sol` is not subtracted from non-Jito/trade-tx `sol_delta` and actual Jito tips are reflected in PnL (`src/bot.py`, `src/txutil.py`).
- [x] **P1:** Reject dangerous Token-2022 mint extensions (`TransferFeeConfig`, `PermanentDelegate`, `TransferHook`, `NonTransferable`, `DefaultAccountState=Frozen`, `ConfidentialTransferMint`, `PausableConfig`) in `src/onchain.py` and `src/safety.py`.
- [x] **P1:** Check `db.is_creator_blacklisted` in `_safety_gate` / `SniperStrategy` / `GraduationStrategy` and wire dead config fields (`MIN_LIQUIDITY_USD`, `MIN_TOKEN_AGE_SEC`, `REQUIRE_SOCIAL`, `SNIPER_MIN_DEV_BUY_SOL`, `--max-sol` scope).
- [x] **P1:** Fix Telegram UI `momentum` toggle, replace sync balance/HTTP calls on the event loop, and route manual sells through `_spawn_sell` (`src/telegram_ui.py`).
- [x] **P2:** Unify `_parse_wallet_tx` with `src/txutil.py` helpers (`loadedAddresses` + `uiAmount` fallback).
- [x] **P2:** Change default `STRATEGY` in `src/config.py` to `momentum,graduation` (excluding `sniper`), throttle peak-price SQLite writes, add `RLock` around SQLite reads/writes, and report estimated PumpPortal trade-feed SOL cost.
- [x] **P3 (partial):** Replace sync `solana-py < 0.40` client in `src/wallet.py` with lightweight `httpx` JSON-RPC client, add `pyproject.toml` (`ruff` config), fix dusted SystemProgram PDA handling in `OnChainAnalyzer.is_graduated()` (discovered during live mainnet testing on `BONK`), and add 19 regression tests in `tests/test_review_fixes.py` (191 total tests passing). Remaining optional refactor: splitting `src/bot.py` into smaller modules.
