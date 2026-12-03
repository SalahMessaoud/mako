"""Regression & behavior tests for the data-driven profitability upgrades:
1. Trailing-stop arms on peak gain (`trailing_activate_pct`), catching +35..+49% winners
2. Custom-virtual-reserve ("Mayhem") curve baseline + zero-SOL shadow filter
3. Momentum <3m age gate, 2m parabolic run-up cap, >35% collapse filter, pullback bonus
4. Post-graduation serial-deployer hard block + buy/sell orderflow gate
"""

import os
import tempfile
import time
import unittest
from unittest import mock

import helpers
from helpers import MINT, fast_sleep, make_config, make_live_bot
from bot import MemeBot
from db import Database
from market_data import TokenData
from onchain import BondingCurveState, OnChainResult
from risk_manager import RiskManager
from strategies import Signal


def _curve(v_sol: float, real_sol: float, pct: float = 50.0) -> BondingCurveState:
    k = 30.0 * 1.073e15
    v_tok = int(k / max(v_sol, 1.0))
    return BondingCurveState(
        virtual_tokens=v_tok,
        virtual_sol=v_sol,
        real_tokens=max(v_tok - 200_000_000_000_000, 0),
        real_sol=real_sol,
        complete=False,
        pct=pct,
    )


def _grad_token(mint: str, buys: int = 15, sells: int = 10, age_sec: float = 180.0) -> TokenData:
    return TokenData(
        mint=mint,
        symbol="GRAD",
        name="Grad Token",
        price_usd=0.003,
        price_sol=3e-5,
        liquidity_usd=25_000.0,
        volume_24h=90_000.0,
        volume_5m=15_000.0,
        price_change_5m=-6.0,
        price_change_1h=0.0,
        price_change_24h=0.0,
        market_cap=60_000.0,
        fdv=60_000.0,
        pair_address="PAIR_GRAD",
        pair_created_at=int((time.time() - age_sec) * 1000),
        buys_5m=buys,
        sells_5m=sells,
        has_socials=True,
    )


class TrailingStopFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "risk.db"))
        self.cfg = make_config(
            stop_loss_pct=15.0,
            momentum_stop_loss_pct=15.0,
            take_profit_pct=60.0,
            trailing_activate_pct=30.0,
            trailing_stop_pct=20.0,
        )
        self.risk = RiskManager(self.cfg, db=self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_40pct_peak_pulling_back_20pct_triggers_trailing_stop(self):
        # Reproduction of GRUFFLE (+40.7%) and RINGS (+40.6%):
        # Peak = 1.407, 20% pullback = 1.1256 (+12.56% PnL).
        # Old `pnl > 20` check missed this completely and rode down to -26%.
        pos = self.risk.open(MINT, "RINGS", 1.0, 0.01, 1000.0, 0.04, "momentum")
        pos.entry_time = time.time() - 300

        self.assertEqual(self.risk.check_exits(MINT, 1.407), ("none", 0))
        self.assertEqual(self.risk.check_exits(MINT, 1.125), ("trailing_stop", 100))

    def test_sub_activation_peak_does_not_fire_trailing_stop_early(self):
        pos = self.risk.open(MINT, "NOISE", 1.0, 0.01, 1000.0, 0.04, "momentum")
        pos.entry_time = time.time() - 300

        # +18% peak (< 30% activation) pulling back 20% to -5.6% should NOT trail out
        self.assertEqual(self.risk.check_exits(MINT, 1.18), ("none", 0))
        self.assertEqual(self.risk.check_exits(MINT, 0.944)[0], "none")

    def test_tight_trailing_after_tp1_fires_even_when_pnl_dips_below_10pct(self):
        pos = self.risk.open(MINT, "RUNNER", 1.0, 0.01, 1000.0, 0.04, "momentum")
        pos.entry_time = time.time() - 300
        pos.partial_taken = True
        pos.peak_price = 1.60  # hit +60% TP1 earlier

        # Fast wick drops price to 1.05 (+5% PnL, -34% from peak <= -12% tight_trail)
        self.assertEqual(self.risk.check_exits(MINT, 1.05), ("trailing_stop_tight", 100))


class MomentumEntryGuardsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(
            paper_trading=True,
            strategy="momentum",
            momentum_min_age_sec=180.0,
            max_momentum_runup_2m_pct=135.0,
            max_momentum_drawdown_pct=35.0,
            min_momentum_curve_growth=30.0,
            min_momentum_growth_rate=8.0,
            min_momentum_sol_in_curve=15.0,
            min_momentum_txns=30,
            min_momentum_confidence=0.65,
        )
        self.bot = MemeBot(self.cfg, db_path=os.path.join(self.tmp.name, "mom.db"))
        self.bot.onchain = helpers.FakeOnchain()
        self.bot.market = helpers.FakeMarket()
        self.bot.notify = helpers.FakeNotify()

    def tearDown(self):
        self.bot.db.close()
        self.tmp.cleanup()

    def _seed(self, mint: str, sym: str, age_sec: float, ws_vsol: float = 30.0):
        now = time.time()
        self.bot.mint_pool.add({
            "mint": mint,
            "symbol": sym,
            "traderPublicKey": "CreatorGood111",
            "initialBuy": 1_000_000_000,
            "marketCapSol": 30.0,
            "vSolInBondingCurve": ws_vsol,
        })
        self.bot.mint_pool.candidates[mint].time = now - age_sec
        self.bot.mint_pool._curve_history[mint] = [(now - age_sec, ws_vsol)]
        self.bot.mint_pool._peak_vsol[mint] = (ws_vsol, now - age_sec)
        return now

    async def test_custom_virtual_reserve_zero_sol_curve_not_misread_as_pump(self):
        # FERAL / KYC reproduction: WS says 30 SOL, on-chain has 234 SOL virtual + 0 real SOL
        m_dead = "DeadCustom111111111111111111111111111111pump"
        self._seed(m_dead, "FERAL", age_sec=220.0, ws_vsol=30.5)
        self.bot.onchain.curve_states[m_dead] = _curve(v_sol=234.08, real_sol=0.0, pct=0.0)

        sigs = await self.bot._evaluate_onchain_momentum([(m_dead, 80)])
        self.assertEqual(sigs, [])
        # Zero-SOL dead curve is excluded from shadow outcomes too
        self.assertEqual(self.bot.db.get_signal_outcomes(hours=24), [])
        # And the bogus 30.5 WS sample was purged from _curve_history
        runup, dd, _ = self.bot.mint_pool.get_price_trajectory(m_dead, 234.08)
        self.assertIsNone(runup)
        self.assertEqual(dd, 0.0)

    async def test_young_spike_and_collapsed_rejected_while_healthy_pullback_passes(self):
        m_young = "MintYoung1111111111111111111111111111111pump"
        m_spike = "MintSpike1111111111111111111111111111111pump"
        m_dump = "MintDump11111111111111111111111111111111pump"
        m_good = "MintGood11111111111111111111111111111111pump"

        # 1. Young (<180s): Advent scenario (110s old) -> skipped before Stage-3 gates
        now = self._seed(m_young, "ADVENT", age_sec=110.0)
        self.bot.onchain.curve_states[m_young] = _curve(v_sol=48.0, real_sol=18.0, pct=45.0)
        self.bot._curve_obs[m_young] = (now - 10.0, 45.0)

        # 2. Parabolic 2m spike on a 5m-old coin that sat quiet then exploded:
        #    age=300s (age_cap=100% allows +83% curve growth), but 2m price run-up
        #    is (55/31)^2 - 1 = +215% > 135% -> uniquely caught by filtered_runup!
        self._seed(m_spike, "RESERVE", age_sec=300.0)
        self.bot.mint_pool.record_curve_sample(m_spike, 31.0, now=now - 120.0, real_sol=1.0)
        self.bot.onchain.curve_states[m_spike] = _curve(v_sol=55.0, real_sol=25.0, pct=50.0)
        self.bot._curve_obs[m_spike] = (now - 10.0, 52.0)

        # 3. Collapsed off peak (>35% price drawdown: peak v_sol=65 -> current v_sol=48 => -45.4% dd)
        self._seed(m_dump, "DUMPED", age_sec=240.0)
        self.bot.mint_pool.record_curve_sample(m_dump, 42.0, now=now - 120.0, real_sol=12.0)
        self.bot.mint_pool.record_curve_sample(m_dump, 65.0, now=now - 45.0, real_sol=35.0)
        self.bot.onchain.curve_states[m_dump] = _curve(v_sol=48.0, real_sol=18.0, pct=45.0)
        self.bot._curve_obs[m_dump] = (now - 10.0, 46.0)

        # 4. Healthy shake-out consolidation: 4m old, +69% 2m run-up (v_sol 36 -> 46.8),
        #    holding -13% off peak v_sol=50.2 from 30s ago, now resuming upward (45.5 -> 46.8)
        self._seed(m_good, "PRIME", age_sec=240.0)
        self.bot.mint_pool.record_curve_sample(m_good, 36.0, now=now - 120.0, real_sol=6.0)
        self.bot.mint_pool.record_curve_sample(m_good, 50.2, now=now - 30.0, real_sol=20.2)
        self.bot.onchain.curve_states[m_good] = _curve(v_sol=46.8, real_sol=16.8, pct=42.0)
        self.bot._curve_obs[m_good] = (now - 10.0, 45.5)

        with mock.patch("bot.asyncio.sleep", new=fast_sleep):
            sigs = await self.bot._evaluate_onchain_momentum([
                (m_young, 50),
                (m_spike, 60),
                (m_dump, 60),
                (m_good, 55),
            ])

        self.assertEqual([s.mint for s in sigs], [m_good])
        self.assertIn("Pullback -", sigs[0].reason)

        by_mint = {r["mint"]: r["outcome_kind"] for r in self.bot.db.get_signal_outcomes(hours=24)}
        self.assertNotIn(m_young, by_mint)
        self.assertEqual(by_mint[m_spike], "filtered_runup")
        self.assertEqual(by_mint[m_dump], "filtered_collapsed")
        self.assertEqual(by_mint[m_good], "emitted")


class GraduationSafetyAndOrderflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    async def test_serial_deployer_blocked_on_graduated_buy_but_not_copy_trade(self):
        bot = make_live_bot(
            self.tmp.name,
            strategy="graduation,copy_trade",
            max_creator_tx_count=80,
        )
        try:
            bot.safety.onchain = bot.onchain
            bot.onchain.result = OnChainResult(
                mint_authority_revoked=True,
                freeze_authority_revoked=True,
                holder_count=40,
                top_holder_pct=12.0,
                creator_token_count=100,  # serial deployer!
                mint_read_ok=True,
                holders_read_ok=True,
                creator_read_ok=True,
            )

            serial_dev = "SerialDeployer11111111111111111111111111111"
            grad_sig = Signal(
                mint=MINT,
                symbol="NAT",
                strategy="graduation",
                confidence=0.80,
                reason="Post-grad",
                token_data=_grad_token(MINT),
                creator=serial_dev,
            )
            self.assertFalse(await bot._safety_gate(grad_sig))
            self.assertTrue(bot.db.is_creator_blacklisted(serial_dev))

            # A copy_trade signal passes the copied wallet in `creator`; active smart-money
            # wallets naturally have >80 txs and must NOT be blocked as serial deployers!
            smart_wallet = "SmartTrader11111111111111111111111111111111"
            m_copy = "CopyMint11111111111111111111111111111111pump"
            copy_sig = Signal(
                mint=m_copy,
                symbol="CPY",
                strategy="copy_trade",
                confidence=0.80,
                reason="Copy",
                token_data=_grad_token(m_copy),
                creator=smart_wallet,
            )
            self.assertTrue(await bot._safety_gate(copy_sig))
            self.assertFalse(bot.db.is_creator_blacklisted(smart_wallet))
        finally:
            bot.db.close()

    async def test_post_graduation_waits_out_heavy_sell_waterfall(self):
        cfg = make_config(
            paper_trading=True,
            strategy="graduation",
            grad_min_wait_sec=90.0,
            grad_min_buy_sell_ratio=0.85,
        )
        bot = MemeBot(cfg, db_path=os.path.join(self.tmp.name, "grad_flow.db"))
        try:
            bot.onchain = helpers.FakeOnchain()
            bot.safety.onchain = bot.onchain
            bot.market = helpers.FakeMarket()
            bot.notify = helpers.FakeNotify()

            bot.graduation._graduated_at[MINT] = time.time() - 120.0
            bot.graduation._ready_to_buy[MINT] = {
                "mint": MINT,
                "symbol": "FLOW",
                "creator": "GoodDev111",
            }

            # 1. Heavy sell waterfall (4 buys vs 16 sells = 0.25 < 0.85) -> waits, not bought
            bot.market.tokens_by_mint[MINT] = _grad_token(MINT, buys=4, sells=16)
            await bot._run_post_graduation_buy()
            self.assertNotIn(MINT, bot.risk.positions)
            self.assertNotIn(MINT, bot.graduation.bought)

            # 2. Orderflow stabilizes (12 buys vs 10 sells = 1.20 >= 0.85) -> bought!
            bot.market.tokens_by_mint[MINT] = _grad_token(MINT, buys=12, sells=10)
            await bot._run_post_graduation_buy()
            if bot._bg_tasks:
                await list(bot._bg_tasks)[0]
            self.assertIn(MINT, bot.risk.positions)
        finally:
            bot.db.close()


if __name__ == "__main__":
    unittest.main()
