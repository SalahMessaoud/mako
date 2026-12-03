"""Unit tests for:
1. Passive Signal Shadow Logger (+1m / +5m / +15m forward outcome evaluation)
2. MintPool price trajectory math (2m run-up & peak drawdown)
3. Batched Graduation Polling + GRAD_MIN_CURVE_PCT=70 + getMultipleAccounts chunking
4. Fee-Drag Position Floor (MAX_ROUNDTRIP_FEE_PCT)
5. `status.py signals` CLI subcommand
"""

import argparse
import base64
import io
import os
import struct
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import helpers
from helpers import (
    MINT,
    FakeHttp,
    FakeResp,
    fast_sleep,
    make_config,
    make_live_bot,
    rpc_method,
)
from bot import MemeBot, MintPool
from config import Config
from db import Database
from market_data import TokenData
from onchain import BondingCurveState, OnChainAnalyzer, OnChainResult
from signal_logger import SignalShadowLogger
from solders.keypair import Keypair
from strategies import Signal
import status as status_cli


def _curve_state(
    v_sol: float = 45.0,
    real_sol: float = 15.0,
    pct: float = 55.0,
    complete: bool = False,
) -> BondingCurveState:
    # Constant product k = 30 * 1.073e15 -> v_tokens = k / v_sol (raw 6-dec)
    k = 30.0 * 1.073e15
    v_tok = int(k / v_sol) if v_sol > 0 else 0
    return BondingCurveState(
        virtual_tokens=v_tok,
        virtual_sol=v_sol,
        real_tokens=max(v_tok - 200_000_000_000_000, 0),
        real_sol=real_sol,
        complete=complete,
        pct=100.0 if complete else pct,
    )


def _dex_token(
    mint: str,
    price_sol: float = 1e-6,
    liquidity_usd: float = 40_000.0,
    age_sec: float = 180.0,
    change_5m: float = -8.0,
) -> TokenData:
    return TokenData(
        mint=mint,
        symbol="GRAD",
        name="Graduated Token",
        price_usd=price_sol * 100.0,
        price_sol=price_sol,
        liquidity_usd=liquidity_usd,
        volume_24h=80_000.0,
        volume_5m=12_000.0,
        price_change_5m=change_5m,
        price_change_1h=0.0,
        price_change_24h=0.0,
        market_cap=80_000.0,
        fdv=80_000.0,
        pair_address="PAIR1",
        pair_created_at=int((time.time() - age_sec) * 1000),
        buys_5m=15,
        sells_5m=10,
        has_socials=True,
    )


def _curve_account_b64(v_sol_lamports: int, real_sol_lamports: int, complete: bool = False) -> str:
    # Pump.fun bonding curve layout: 8B disc + 5*u64 (v_tok, v_sol, r_tok, r_sol, supply) + 1B complete
    v_tok = int((30 * 10**9 * 1_073_000_000_000_000) // max(v_sol_lamports, 1))
    r_tok = 500_000_000_000_000 if not complete else 0
    supply = 1_000_000_000_000_000
    raw = struct.pack(
        "<8sQQQQQB",
        b"\x17\xb7\xf8\x37\x60\xd8\xac\x60",
        v_tok,
        v_sol_lamports,
        r_tok,
        real_sol_lamports,
        supply,
        1 if complete else 0,
    )
    return base64.b64encode(raw).decode()


class MintPoolTrajectoryTests(unittest.TestCase):
    def test_constant_product_runup_and_peak_drawdown(self):
        pool = MintPool(max_age_sec=1200)
        t0 = 1_700_000_000.0
        with mock.patch("bot.time.time", return_value=t0):
            pool.add({
                "mint": MINT,
                "symbol": "RUN",
                "traderPublicKey": "Creator111",
                "initialBuy": 500_000_000,
                "marketCapSol": 30.0,
                "vSolInBondingCurve": 30.0,
            })

        # At t0 + 60s, curve reaches peak v_sol = 60.0 (4x launch price)
        pool.record_curve_sample(MINT, 60.0, now=t0 + 60.0)
        # At t0 + 120s, curve pulls back to v_sol = 45.0:
        # - 2m price run-up vs t0 (v_sol=30): (45/30)^2 - 1 = 2.25 - 1 = +125.0%
        # - drawdown from peak (v_sol=60): 1 - (45/60)^2 = 1 - 0.5625 = 43.75%
        # - sec_since_peak: 120 - 60 = 60s
        pool.record_curve_sample(MINT, 45.0, now=t0 + 120.0)
        runup_2m, dd_pct, sec_peak = pool.get_price_trajectory(MINT, 45.0, now=t0 + 120.0)

        self.assertIsNotNone(runup_2m)
        self.assertAlmostEqual(runup_2m, 125.0, places=3)
        self.assertAlmostEqual(dd_pct, 43.75, places=3)
        self.assertAlmostEqual(sec_peak, 60.0, places=3)


class SignalShadowLoggerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "shadow.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    async def test_throttling_gate_updates_and_batched_horizon_eval(self):
        logger = SignalShadowLogger(self.db, enabled=True)
        m_curve = "MintCurve1111111111111111111111111111111pump"
        m_grad = "MintGrad11111111111111111111111111111111pump"
        m_stale = "MintStale1111111111111111111111111111111pump"

        st0 = _curve_state(v_sol=40.0, real_sol=10.0, pct=40.0)
        p0 = st0.virtual_sol / (st0.virtual_tokens / 1e6)

        # 1. Filtered candidate is throttled within 180s, but an emitted signal
        #    for the same mint uses its own bucket and still records immediately.
        r_filt1 = logger.record_candidate(
            mint=m_curve, symbol="CRV", strategy="momentum",
            outcome_kind="filtered_sol", price_sol_0=p0, age_sec=150.0,
        )
        r_filt2 = logger.record_candidate(
            mint=m_curve, symbol="CRV", strategy="momentum",
            outcome_kind="filtered_sol", price_sol_0=p0, age_sec=153.0,
        )
        self.assertIsNotNone(r_filt1)
        self.assertIsNone(r_filt2)

        r_sig = logger.record_candidate(
            mint=m_curve, symbol="CRV", strategy="momentum",
            outcome_kind="emitted", price_sol_0=p0, age_sec=180.0,
            is_emitted_signal=True,
        )
        self.assertIsNotNone(r_sig)
        self.assertNotEqual(r_sig, r_filt1)

        # Gate outcome updates the emitted row from 'emitted' -> 'blocked_safety'
        logger.note_gate_outcome(m_curve, "blocked_safety", "top holder 62%")

        # Record a second token that will graduate by +5m, and a third stale row
        # from 2 hours ago (simulating bot downtime)
        r_grad = logger.record_candidate(
            mint=m_grad, symbol="GRD", strategy="momentum",
            outcome_kind="near_miss", price_sol_0=p0, age_sec=240.0,
        )
        r_stale = self.db.log_signal_outcome(
            mint=m_stale, symbol="OLD", strategy="momentum",
            outcome_kind="near_miss", detail="",
            timestamp=time.time() - 7200,  # 2h ago -> overdue for all 3 horizons
            age_sec=200.0, v_sol_0=40.0, real_sol_0=10.0, curve_pct_0=40.0,
            price_sol_0=p0, curve_growth_pct=33.0, price_mult_launch=1.77,
            runup_2m_pct=80.0, drawdown_peak_pct=0.0, sec_since_peak=0.0,
            growth_rate=10.0, tx_count_5m=40, confidence=0.7,
        )

        # Age m_curve (emitted + filtered) to +65s (1m due) and m_grad to +320s
        # (+1m is >300s overdue so skipped, +5m is fresh & due)
        now = time.time()
        self.db.conn.execute(
            "UPDATE signal_outcomes SET timestamp = ? WHERE mint = ?",
            (now - 65.0, m_curve),
        )
        self.db.conn.execute(
            "UPDATE signal_outcomes SET timestamp = ? WHERE id = ?",
            (now - 320.0, r_grad),
        )
        self.db.conn.commit()

        onchain = helpers.FakeOnchain()
        # m_curve rises from v_sol=40 -> v_sol=60 => price scales by (60/40)^2 = 2.25x (+125%)
        onchain.curve_states[m_curve] = _curve_state(v_sol=60.0, real_sol=30.0, pct=70.0)
        # m_grad completed bonding curve and now trades on DEX at 3.0 * p0 (+200%)
        onchain.curve_states[m_grad] = _curve_state(v_sol=115.0, real_sol=0.0, pct=100.0, complete=True)

        market = helpers.FakeMarket()
        market.tokens_by_mint[m_grad] = _dex_token(m_grad, price_sol=p0 * 3.0)

        updated = await logger.evaluate_due(onchain, market)
        # m_curve has 2 rows due at 1m; m_grad has 1 row due at 5m (1m overdue -> skipped) => 3 updates
        self.assertEqual(updated, 3)
        self.assertEqual(len(onchain.batch_calls), 1)

        rows = {r["id"]: r for r in self.db.get_signal_outcomes(hours=48)}
        self.assertEqual(rows[r_sig]["outcome_kind"], "blocked_safety")
        self.assertAlmostEqual(rows[r_sig]["ret_1m_pct"], 125.0, places=1)
        self.assertIsNone(rows[r_sig]["ret_5m_pct"])

        self.assertEqual(rows[r_grad]["eval_1m_at"], -1.0)
        self.assertEqual(rows[r_grad]["grad_5m"], 1)
        self.assertAlmostEqual(rows[r_grad]["ret_5m_pct"], 200.0, places=1)

        # Stale downtime row was marked skipped (-1) and NOT polluted with 2h-late prices
        self.assertEqual(rows[r_stale]["eval_1m_at"], -1.0)
        self.assertEqual(rows[r_stale]["eval_5m_at"], -1.0)
        self.assertEqual(rows[r_stale]["eval_15m_at"], -1.0)
        self.assertIsNone(rows[r_stale]["ret_1m_pct"])

    async def test_momentum_pipeline_populates_shadow_log_and_traded_gate(self):
        cfg = make_config(
            paper_trading=True,
            strategy="momentum",
            min_momentum_curve_growth=30.0,
            min_momentum_growth_rate=8.0,
            min_momentum_sol_in_curve=15.0,
            min_momentum_txns=30,
            min_momentum_confidence=0.65,
        )
        bot = MemeBot(cfg, db_path=os.path.join(self.tmp.name, "bot.db"))
        try:
            bot.onchain = helpers.FakeOnchain()
            bot.market = helpers.FakeMarket()
            bot.notify = helpers.FakeNotify()

            m_near = "MintNear11111111111111111111111111111111pump"
            m_win = "MintWin111111111111111111111111111111111pump"
            now = time.time()

            for m, sym in ((m_near, "NEAR"), (m_win, "WIN")):
                bot.mint_pool.add({
                    "mint": m,
                    "symbol": sym,
                    "traderPublicKey": "CreatorAAA",
                    "initialBuy": 1_000_000_000,
                    "marketCapSol": 30.0,
                    "vSolInBondingCurve": 30.0,
                })
                bot.mint_pool.candidates[m].time = now - 200.0  # >3m old
                bot.mint_pool._curve_history[m] = [(now - 200.0, 30.0)]

            # m_near: +15% curve growth (<30% min) -> logged as near_miss
            bot.onchain.curve_states[m_near] = _curve_state(v_sol=34.5, real_sol=4.5, pct=15.0)
            # m_win: +60% curve growth, 18 SOL, seeded prior observation -> emits signal
            bot.onchain.curve_states[m_win] = _curve_state(v_sol=48.0, real_sol=18.0, pct=50.0)
            bot._curve_obs[m_win] = (now - 10.0, 44.0)

            with mock.patch("bot.asyncio.sleep", new=fast_sleep):
                sigs = await bot._evaluate_onchain_momentum([(m_near, 45), (m_win, 50)])
                self.assertEqual(len(sigs), 1)
                self.assertEqual(sigs[0].mint, m_win)
                await bot._execute_buy(sigs[0])

            outcomes = {r["mint"]: r for r in bot.db.get_signal_outcomes(hours=48)}
            self.assertEqual(outcomes[m_near]["outcome_kind"], "near_miss")
            self.assertEqual(outcomes[m_win]["outcome_kind"], "traded")
            self.assertIn(m_win, bot.risk.positions)
        finally:
            bot.db.close()


class BatchedGraduationAndRpcChunkingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_grad_min_curve_pct_defaults_to_70(self):
        self.assertEqual(Config().grad_min_curve_pct, 70.0)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GRAD_MIN_CURVE_PCT", None)
            self.assertEqual(Config.from_env().grad_min_curve_pct, 70.0)

    async def test_fast_runner_caught_via_batched_polls_without_single_mint_rpc(self):
        cfg = make_config(paper_trading=True, strategy="graduation")
        bot = MemeBot(cfg, db_path=os.path.join(self.tmp.name, "grad.db"))
        try:
            bot.onchain = helpers.FakeOnchain()
            bot.safety.onchain = bot.onchain
            bot.market = helpers.FakeMarket()
            bot.notify = helpers.FakeNotify()
            alerts = []
            bot.notify.graduation_alert = lambda sym, m, pct: alerts.append((sym, m, pct))

            fast_mint = "FastGrad11111111111111111111111111111111pump"
            bot.mint_pool.add({
                "mint": fast_mint,
                "symbol": "FAST",
                "traderPublicKey": "FastCreator111",
                "initialBuy": 2_000_000_000,
                "marketCapSol": 35.0,
                "vSolInBondingCurve": 32.0,
            })
            # Only 40s old (previously skipped by min_age=120) and at 74% (previously <85%)
            bot.mint_pool.candidates[fast_mint].time = time.time() - 40.0
            bot.onchain.curve_states[fast_mint] = _curve_state(v_sol=82.0, real_sol=52.0, pct=74.0)

            await bot._run_graduation_poll()
            self.assertEqual(bot.onchain.pct_calls, [])  # 0 single-mint RPC calls!
            self.assertEqual(len(bot.onchain.batch_calls), 1)
            self.assertIn(fast_mint, bot.graduation._seen_below)
            self.assertEqual(bot.graduation.watching.get(fast_mint), 74.0)

            # Next poll: climbs to 84% -> enters hot list (>=80%)
            bot.onchain.curve_states[fast_mint] = _curve_state(v_sol=92.0, real_sol=62.0, pct=84.0)
            await bot._run_graduation_poll()
            self.assertIn(fast_mint, bot.graduation.get_hot_list())

            # Hot poll: completes bonding curve (100%) -> graduation detected & queued
            bot.onchain.curve_states[fast_mint] = _curve_state(
                v_sol=115.0, real_sol=0.0, pct=100.0, complete=True
            )
            await bot._run_graduation_hot_poll()
            self.assertIn(fast_mint, bot.graduation._graduated_at)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0][0], "FAST")

            # Subsequent hot poll does NOT re-query already-graduated curve on RPC,
            # and still executes post-graduation buy once settle wait passes!
            batch_count_before = len(bot.onchain.batch_calls)
            bot.graduation._graduated_at[fast_mint] = time.time() - 95.0
            bot.market.tokens_by_mint[fast_mint] = _dex_token(fast_mint, age_sec=90.0, change_5m=-10.0)

            await bot._run_graduation_hot_poll()
            self.assertEqual(len(bot.onchain.batch_calls), batch_count_before)
            # Drain spawned background buy task
            if bot._bg_tasks:
                await list(bot._bg_tasks)[0]
            self.assertIn(fast_mint, bot.risk.positions)
            self.assertEqual(bot.risk.positions[fast_mint].creator, "FastCreator111")
        finally:
            bot.db.close()

    async def test_get_bonding_curve_states_batch_chunks_over_100_pubkeys(self):
        oc = OnChainAnalyzer("http://rpc.invalid")
        mints = [str(Keypair().pubkey()) for _ in range(135)]
        chunk_sizes = []

        def handler(method, url, kw):
            self.assertEqual(rpc_method(kw), "getMultipleAccounts")
            body = kw.get("json", {})
            pubkeys = body["params"][0]
            chunk_sizes.append(len(pubkeys))
            self.assertLessEqual(len(pubkeys), 100)
            vals = [
                {"data": [_curve_account_b64(45_000_000_000, 15_000_000_000), "base64"]}
                for _ in pubkeys
            ]
            return FakeResp(200, {"jsonrpc": "2.0", "id": 1, "result": {"value": vals}})

        oc.http = FakeHttp(handler)
        # Pass duplicates too to verify deduplication before chunking
        res = await oc.get_bonding_curve_states_batch(mints + mints[:10])
        self.assertEqual(chunk_sizes, [100, 35])
        self.assertEqual(len(res), 135)


class FeeDragFloorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    async def test_loss_streak_shrunk_position_blocked_by_fee_drag_floor(self):
        bot = make_live_bot(
            self.tmp.name,
            strategy="momentum,copy_trade,graduation",
            momentum_max_buy_sol=0.03,
            copy_max_buy_sol=0.02,
            graduation_max_buy_sol=0.04,
            use_jito=True,
            jito_tip_sol=0.001,
            priority_fee_sol=0.005,
            max_fee_pct_of_trade=5.0,
            max_roundtrip_fee_pct=22.0,
        )
        try:
            bot.pump.buy_result = helpers.TradeResult("confirmed", "SigBuy1")
            bot.wallet.script[MINT] = [0.0, 500.0]

            # 1. Healthy 0.03 SOL momentum buy (16.7% round-trip fixed fee <= 22%) succeeds
            sig_ok = Signal(
                mint=MINT, symbol="OK", strategy="momentum",
                confidence=0.80, reason="healthy", creator="Creator1",
            )
            await bot._execute_buy(sig_ok)
            self.assertIn(MINT, bot.risk.positions)

            # 2. Simulate 5 consecutive momentum losses (<35% 24h win rate)
            #    after cooldown has already expired -> calc_size shrinks 0.03 SOL
            #    down to 0.0108 SOL ($GENPEPE scenario: 28.5% fixed fee drag > 22%)
            now = time.time()
            for i in range(5):
                bot.db.log_trade(
                    mint=f"LossMint{i}", symbol=f"L{i}", action="sell",
                    sol_amount=0.02, tokens=100, price_usd=0.001,
                    pnl_sol=-0.01, pnl_pct=-33.0, strategy="momentum",
                    reason="stop_loss",
                )
            bot.db.conn.execute(
                "INSERT OR REPLACE INTO loss_streaks (strategy, consecutive_losses, last_loss_time, cooldown_until) "
                "VALUES ('momentum', 5, ?, ?)",
                (now - 300, now - 60),
            )
            bot.db.conn.commit()

            m_shrunk = "ShrunkMint111111111111111111111111111111pump"
            bot.wallet.script[m_shrunk] = [0.0, 500.0]
            bot.shadow_logger.record_candidate(
                mint=m_shrunk, symbol="GENPEPE", strategy="momentum",
                outcome_kind="emitted", price_sol_0=1e-7, is_emitted_signal=True,
            )
            sig_shrunk = Signal(
                mint=m_shrunk, symbol="GENPEPE", strategy="momentum",
                confidence=1.0, reason="shrunk", creator="Creator2",
            )
            buy_calls_before = len(bot.pump.buy_calls)
            await bot._execute_buy(sig_shrunk)

            self.assertNotIn(m_shrunk, bot.risk.positions)
            self.assertEqual(len(bot.pump.buy_calls), buy_calls_before)
            outcomes = {r["mint"]: r for r in bot.db.get_signal_outcomes(hours=48)}
            self.assertEqual(outcomes[m_shrunk]["outcome_kind"], "blocked_fee")

            # 3. Disabling max_roundtrip_fee_pct=0 allows the buy through
            bot.cfg.max_roundtrip_fee_pct = 0.0
            await bot._execute_buy(sig_shrunk)
            self.assertIn(m_shrunk, bot.risk.positions)
        finally:
            bot.db.close()


class StatusSignalsCliTests(unittest.TestCase):
    def test_status_signals_renders_all_four_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "cli.db")
            db = Database(db_path)
            now = time.time()
            r1 = db.log_signal_outcome(
                mint=MINT, symbol="ALPHA", strategy="momentum",
                outcome_kind="traded", detail="size=0.0300",
                timestamp=now - 1000, age_sec=210.0,
                v_sol_0=48.0, real_sol_0=18.0, curve_pct_0=52.0,
                price_sol_0=1e-6, curve_growth_pct=60.0, price_mult_launch=2.56,
                runup_2m_pct=180.0, drawdown_peak_pct=12.0, sec_since_peak=35.0,
                growth_rate=20.0, tx_count_5m=55, confidence=0.80,
            )
            db.save_signal_horizon(r1, "1m", now - 940, 1.1e-6, 20.0, 0, 10.0)
            db.save_signal_horizon(r1, "5m", now - 700, 1.4e-6, 28.0, 0, 40.0)
            db.save_signal_horizon(r1, "15m", now - 100, 2.2e-6, 0.0, 1, 120.0)

            r2 = db.log_signal_outcome(
                mint="MintBeta11111111111111111111111111111111pump",
                symbol="BETA", strategy="momentum",
                outcome_kind="near_miss", detail="growth=14%<30%",
                timestamp=now - 950, age_sec=420.0,
                v_sol_0=34.0, real_sol_0=4.0, curve_pct_0=14.0,
                price_sol_0=1e-6, curve_growth_pct=13.3, price_mult_launch=1.28,
                runup_2m_pct=25.0, drawdown_peak_pct=2.0, sec_since_peak=0.0,
                growth_rate=2.0, tx_count_5m=18, confidence=0.0,
            )
            db.save_signal_horizon(r2, "1m", now - 890, 0.8e-6, 2.0, 0, -20.0)
            db.save_signal_horizon(r2, "5m", now - 650, 0.3e-6, 0.2, 0, -70.0)
            db.close()

            buf = io.StringIO()
            args = argparse.Namespace(db=db_path, hours=24, strategy="")
            with redirect_stdout(buf):
                status_cli.cmd_signals(args)
            out = buf.getvalue()

            self.assertIn("Shadow Signal Outcomes", out)
            self.assertIn("1. By Gate / Filter Outcome", out)
            self.assertIn("2. By Token Age", out)
            self.assertIn("3. By Recent 2m Price Run-Up", out)
            self.assertIn("4. By Pullback from Curve Peak", out)
            self.assertIn("traded", out)
            self.assertIn("near_miss", out)


if __name__ == "__main__":
    unittest.main()
