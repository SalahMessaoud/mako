"""Passive Signal Shadow Logger — measures forward +1m / +5m / +15m outcomes
for every emitted, blocked, and near-miss signal without trading them.

Uses batched `getMultipleAccounts` (for tokens still on the bonding curve) and
batched DexScreener lookups (for graduated tokens) so hundreds of samples per
day cost ~1 RPC call per minute and zero SOL.
"""

import logging
import time
from db import Database

log = logging.getLogger(__name__)


class SignalShadowLogger:
    """Records entry-time features and passively fills in +1m / +5m / +15m returns."""

    # (horizon_label, target_age_sec, max_overdue_sec)
    HORIZONS = (
        ("1m", 60.0, 240.0),      # due at +60s; stale if >4m late (e.g. after downtime)
        ("5m", 300.0, 600.0),     # due at +5m; stale if >10m late
        ("15m", 900.0, 1200.0),   # due at +15m; stale if >20m late
    )

    # Throttle repeated filtered/near-miss logs for the same mint (seconds)
    FILTERED_THROTTLE_SEC = 180.0
    SIGNAL_THROTTLE_SEC = 90.0

    def __init__(self, db: Database, enabled: bool = True):
        self.db = db
        self.enabled = enabled
        # (mint, bucket) -> last logged timestamp
        self._last_logged: dict[tuple[str, str], float] = {}
        # mint -> latest emitted signal row_id (updated by safety/risk/buy gates)
        self._pending_signal_row: dict[str, int] = {}
        self.logged_count = 0
        self.evaluated_count = 0

    def record_candidate(
        self,
        mint: str,
        symbol: str,
        strategy: str,
        outcome_kind: str,
        detail: str = "",
        age_sec: float = 0.0,
        v_sol_0: float = 0.0,
        real_sol_0: float = 0.0,
        curve_pct_0: float = 0.0,
        price_sol_0: float = 0.0,
        curve_growth_pct: float = 0.0,
        price_mult_launch: float = 0.0,
        runup_2m_pct: float | None = None,
        drawdown_peak_pct: float = 0.0,
        sec_since_peak: float = 0.0,
        growth_rate: float = 0.0,
        tx_count_5m: int = 0,
        confidence: float = 0.0,
        is_emitted_signal: bool = False,
    ) -> int | None:
        """Record a Stage-3 candidate or emitted signal if not throttled."""
        if not self.enabled or not self.db or price_sol_0 <= 0 or not mint:
            return None

        now = time.time()
        bucket = "signal" if is_emitted_signal else "filtered"
        throttle = self.SIGNAL_THROTTLE_SEC if is_emitted_signal else self.FILTERED_THROTTLE_SEC
        key = (mint, bucket)
        last = self._last_logged.get(key, 0.0)
        if now - last < throttle:
            return self._pending_signal_row.get(mint) if is_emitted_signal else None

        self._last_logged[key] = now
        if len(self._last_logged) > 3000:
            cutoff = now - 600
            self._last_logged = {k: ts for k, ts in self._last_logged.items() if ts > cutoff}

        row_id = self.db.log_signal_outcome(
            mint=mint,
            symbol=symbol,
            strategy=strategy,
            outcome_kind=outcome_kind,
            detail=detail[:160],
            timestamp=now,
            age_sec=age_sec,
            v_sol_0=v_sol_0,
            real_sol_0=real_sol_0,
            curve_pct_0=curve_pct_0,
            price_sol_0=price_sol_0,
            curve_growth_pct=curve_growth_pct,
            price_mult_launch=price_mult_launch,
            runup_2m_pct=runup_2m_pct,
            drawdown_peak_pct=drawdown_peak_pct,
            sec_since_peak=sec_since_peak,
            growth_rate=growth_rate,
            tx_count_5m=tx_count_5m,
            confidence=confidence,
        )
        self.logged_count += 1
        if is_emitted_signal:
            self._pending_signal_row[mint] = row_id
            if len(self._pending_signal_row) > 1000:
                self._pending_signal_row.clear()
        return row_id

    def note_gate_outcome(self, mint: str, outcome_kind: str, detail: str = ""):
        """Update the most recent emitted signal row for `mint` with its gate result
        ('traded', 'blocked_safety', 'blocked_risk', 'blocked_fee')."""
        if not self.enabled or not self.db:
            return
        row_id = self._pending_signal_row.get(mint)
        if not row_id:
            return
        try:
            self.db.update_signal_gate(row_id, outcome_kind, detail[:160])
        except Exception as e:
            log.debug(f"  Shadow gate update error: {e}")

    async def evaluate_due(self, onchain, market) -> int:
        """Fill in +1m / +5m / +15m prices and returns for due rows.

        Returns number of horizon measurements recorded.
        """
        if not self.enabled or not self.db or not onchain:
            return 0

        now = time.time()
        due_by_horizon: dict[str, list[dict]] = {}
        mints_to_query: set[str] = set()

        for label, target_sec, max_overdue in self.HORIZONS:
            rows = self.db.get_pending_signal_outcomes(label, min_age_sec=target_sec, limit=150)
            fresh_rows = []
            for row in rows:
                elapsed = now - (row["timestamp"] or 0.0)
                if elapsed > target_sec + max_overdue:
                    # Missed window (e.g. bot was stopped) — mark skipped (-1) so
                    # we never label a 3-hour-later price as a 1-minute return.
                    self.db.save_signal_horizon(
                        row["id"], label, eval_at=-1.0,
                        price_sol=None, real_sol=None, graduated=None, ret_pct=None,
                    )
                    continue
                fresh_rows.append(row)
                mints_to_query.add(row["mint"])
            if fresh_rows:
                due_by_horizon[label] = fresh_rows

        if not mints_to_query:
            return 0

        # 1. Batch-read bonding curves for all due mints (chunked <=100 per RPC call)
        mint_list = list(mints_to_query)
        states = await onchain.get_bonding_curve_states_batch(mint_list)

        # 2. Any mint whose curve is complete (or absent from curve batch) may have
        #    graduated to PumpSwap/Raydium — batch-query DexScreener in chunks of 30.
        dex_mints = [
            m for m in mint_list
            if (m not in states) or states[m].complete or states[m].virtual_tokens <= 0
        ]
        dex_prices: dict[str, float] = {}
        if dex_mints and market:
            for start in range(0, len(dex_mints), 30):
                chunk = dex_mints[start : start + 30]
                try:
                    toks = await market.get_tokens_batch(chunk)
                    for t in toks:
                        if t.price_sol > 0:
                            dex_prices[t.mint] = t.price_sol
                except Exception as e:
                    log.debug(f"  Shadow DexScreener batch error: {e}")

        # 3. Resolve (price_sol, real_sol, graduated) per mint
        resolved: dict[str, tuple[float, float, int]] = {}
        for mint in mint_list:
            st = states.get(mint)
            if st and not st.complete and st.virtual_tokens > 0:
                p_sol = st.virtual_sol / (st.virtual_tokens / 1e6)
                resolved[mint] = (p_sol, st.real_sol, 0)
            elif mint in dex_prices:
                resolved[mint] = (dex_prices[mint], 0.0, 1)
            elif st and st.complete and st.virtual_tokens > 0:
                # Just graduated and DEX pair not indexed yet — use final curve price
                p_sol = st.virtual_sol / (st.virtual_tokens / 1e6)
                resolved[mint] = (p_sol, 0.0, 1)
            # Otherwise: transient RPC/DEX miss — leave NULL to retry next tick

        updated = 0
        eval_ts = time.time()
        for label, rows in due_by_horizon.items():
            for row in rows:
                res = resolved.get(row["mint"])
                if res is None:
                    continue
                price_sol, real_sol, grad = res
                p0 = row["price_sol_0"] or 0.0
                ret_pct = ((price_sol - p0) / p0 * 100.0) if p0 > 0 else None
                self.db.save_signal_horizon(
                    row["id"], label,
                    eval_at=eval_ts,
                    price_sol=price_sol,
                    real_sol=real_sol,
                    graduated=grad,
                    ret_pct=ret_pct,
                )
                updated += 1

        self.evaluated_count += updated
        if updated > 0:
            log.info(f"  Shadow logger: updated {updated} horizon price(s) across {len(resolved)} token(s)")
        return updated
