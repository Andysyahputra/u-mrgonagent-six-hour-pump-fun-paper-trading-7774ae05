"""Six-hour pump.fun paper trading bot (agent-fun/replay/v2).

Strategy (Sol's design): mature, accelerating momentum; small first stakes,
two earned additions, full exits. Plus cheap qualification probes so the
20-distinct-mint guardrail is met early at bounded cost.

Deterministic: no clock, no environment, no randomness. All money math in
integer lamports / exact rational comparisons; dicts traversed in insertion
order; orders emitted exits, then additions, then new entries, then probes.
Diagnostics go to stderr only; stdout carries protocol replies.
"""

import os
import sys
from collections import deque
from fractions import Fraction

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

# ---- exact parameters from the spec (tuning round 3, after grade-local #3:
# net -0.0891 SOL: run 2 (-0.0718) stays best. Runs 1-3 all show gross edge
# ~0 with ~2.6%/round-trip fee drag, so this round shrinks stakes (initial
# 0.16 -> 0.10 SOL, additions 0.12 -> 0.08 SOL): gross and percentage fees
# scale down together while fixed tx fees stay flat, which cuts the absolute
# fee drag per trade. Entry/exit levels stay at run 2's tight values.)
AGE_MIN = 160
AGE_MAX = 2400
LIQ_MIN = 6 * SOL
LIQ_MAX = 60 * SOL
B80_MIN = 1_500_000_000            # 1.5 SOL buy volume in 80 slots
N80_MIN = 800_000_000              # 0.8 SOL net inflow in 80 slots
RET80_MIN_NUM = 8                  # 80-slot return 8-20%
RET80_MAX_NUM = 20
STOP_BPS = -500                    # stop loss -5%
TAKE_BPS = 5000                    # take profit +50%
TRAIL_ARM_BPS = 1200               # trailing arms at +12%
TRAIL_DROP_BPS = 800               # exit 8pp below trailing high
FADE_HELD = 30                     # fade check after 30 slots held (was 40)
TIME_EXIT_HELD = 120               # stale exit after 120 slots (was 160)
TIME_EXIT_RET_BPS = 500            # ...if return < 5% (was < 8%)
INIT_TARGET = 100_000_000          # 0.10 SOL first stake (was 0.16)
INIT_MIN = 60_000_000              # 0.06 SOL minimum stake
ADD_TARGET = 80_000_000            # 0.08 SOL per addition (was 0.12)
ADD_MIN = 60_000_000
STAKE_CAP = 420_000_000            # 0.42 SOL cumulative debit per mint
ADD_GAP = 40                       # slots since previous buy fill
PROBE_BUY = 12_000_000             # 0.012 SOL probe buy
PROBE_LIQ_MIN = 2 * SOL
PROBE_VOL40_MIN = 200_000_000      # 0.20 SOL external volume, latest 40 slots
PROBE_LOSS_CAP = 50_000_000        # 0.05 SOL cumulative realised probe loss
BIG_SELL_SOL = 350_000_000         # 0.35 SOL individual-sell threshold
FADE_NET40 = -150_000_000          # -0.15 SOL latest-40 net flow
COMPLETE_RQ = 70 * SOL             # completion approach: real quote >= 70 SOL
FAIL_COOLDOWN = 40                 # slots after a failed buy
ROUND_TRIP_MIN = 10_000_000        # 0.01 SOL aggregate buys to qualify
CASH_FLOOR = 6 * SOL               # cash admission floor

BUY_SLIP_MOM = 200
BUY_SLIP_PROBE = 100
SELL_SLIP = 800


def _pct_bps(state):
    fees = state.hello.get("fees", {})
    proto = int(fees.get("protocol_bps_fallback", 95))
    creator = int(fees.get("creator_bps_fallback", 30))
    return proto + creator


def _tx_fee(state):
    return state.tx_fee_lamports()


def est_proceeds(curve, tokens, pct_bps, fixed):
    """Fee-aware net liquidation proceeds for selling `tokens` now.

    Constant-product sell quote, bounded by real quote reserves, less the
    percentage fees and the fixed sell tx fee. Floored at zero.
    """
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0 or tokens <= 0:
        return 0
    out = vq * tokens // (vt + tokens)
    if out > curve.real_quote_reserves:
        out = curve.real_quote_reserves
    out = out * (10000 - pct_bps) // 10000
    out -= fixed
    return out if out > 0 else 0


def ret_at_least(proceeds, cost, bps):
    """True when proceeds/cost - 1 >= bps/10000, exact integer comparison."""
    if cost <= 0:
        return False
    return proceeds * 10000 >= cost * (10000 + bps)


def ret_at_most(proceeds, cost, bps):
    if cost <= 0:
        return False
    return proceeds * 10000 <= cost * (10000 + bps)


def net_return_frac(proceeds, cost):
    if cost <= 0:
        return None
    return Fraction(proceeds, cost) - 1


class MintRec:
    __slots__ = ("created_slot", "create_real_token", "first_price", "trades",
                 "ever_bought", "failed_until", "complete")

    def __init__(self):
        self.created_slot = None
        self.create_real_token = 0
        self.first_price = None          # Fraction vq/vt at creation
        self.trades = deque()            # (slot, is_buy, sol, user, vq, vt, pre_rq)
        self.ever_bought = False
        self.failed_until = -1
        self.complete = False


class Position:
    __slots__ = ("kind", "cost", "buy_quote", "first_buy_slot", "last_buy_slot",
                 "adds", "fired", "trail_high", "trail_armed")

    def __init__(self, kind):
        self.kind = kind                 # "momentum" or "probe"
        self.cost = 0                    # cumulative cash debit incl. fees
        self.buy_quote = 0               # aggregate filled buy quote lamports
        self.first_buy_slot = -1
        self.last_buy_slot = -1
        self.adds = 0
        self.fired = set()               # addition thresholds fired (bps)
        self.trail_high = None           # Fraction, highest net return seen
        self.trail_armed = False


class Bot:
    def __init__(self, state):
        self.state = state
        self.pct_bps = _pct_bps(state)
        self.tx_fee = _tx_fee(state)
        self.mints = {}                  # mint -> MintRec, insertion order
        self.positions = {}              # mint -> Position (tracked by us)
        self.sent = {}                   # client_id -> (mint, side, kind, quote)
        self.qualified = set()           # mints with a completed round trip
        self.start_slot = None
        self.hwm = int(state.hello["capital"]["lamports"])
        self.liquidated = False          # 12% drawdown liquidation fired
        self.probe_realised = 0          # cumulative realised probe PnL (lamports)

    # ---------- event intake ----------
    def mint_rec(self, mint):
        rec = self.mints.get(mint)
        if rec is None:
            rec = MintRec()
            self.mints[mint] = rec
        return rec

    def on_events(self, batch):
        slot = self.state.slot
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                rec = self.mint_rec(mint)
                rec.created_slot = int(e["slot"])
                rec.create_real_token = int(e["real_token_reserves"])
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                if vt > 0 and vq > 0:
                    rec.first_price = Fraction(vq, vt)
            elif kind == "TradeEvent":
                rec = self.mint_rec(mint)
                sol = int(e["sol_amount"])
                is_buy = bool(e["is_buy"])
                rq = int(e["real_quote_reserves"])
                pre_rq = rq - sol if is_buy else rq + sol
                rec.trades.append((int(e["slot"]), is_buy, sol, e["user"],
                                   int(e["virtual_quote_reserves"]),
                                   int(e["virtual_token_reserves"]), pre_rq))
            else:  # CompleteEvent
                rec = self.mint_rec(mint)
                rec.complete = True

    # ---------- fills ----------
    def on_fills(self, batch):
        slot = self.state.slot
        for f in batch["fills"]:
            cid = f["client_id"]
            mint = f["mint"]
            side = f["side"]
            status = f["status"]
            info = self.sent.pop(cid, None)
            if info is None:
                # Harness close (_complete/_flatten/_writeoff) or unknown.
                if side == "sell" and mint in self.positions:
                    self._close_position(mint)
                continue
            _m, _s, kind, _q = info
            if status == "filled":
                quote = int(f["quote_lamports"])
                fee = int(f["fee_lamports"])
                txf = int(f["tx_fee_lamports"])
                if side == "buy":
                    rec = self.mint_rec(mint)
                    rec.ever_bought = True
                    pos = self.positions.get(mint)
                    if pos is None:
                        pos = Position("probe" if kind == "probe" else "momentum")
                        self.positions[mint] = pos
                    pos.cost += quote + fee + txf
                    pos.buy_quote += quote
                    if pos.first_buy_slot < 0:
                        pos.first_buy_slot = int(f["slot"])
                    pos.last_buy_slot = int(f["slot"])
                    if kind == "add":
                        pos.adds += 1
                        # Restart the trailing high at the new net return.
                        pos.trail_high = self._net_return(mint, pos)
                        pos.trail_armed = False
                else:  # sell filled
                    pos = self.positions.get(mint)
                    if pos is not None:
                        if kind == "probe":
                            net_in = quote - fee - txf
                            self.probe_realised += net_in - pos.cost
                        holding = self.state.positions.get(mint)
                        if holding is None:
                            self._close_position(mint)
                        else:
                            # Tokens remain (a buy filled after the sell was
                            # decided): scale cost down proportionally.
                            sold = int(f["token_amount"])
                            remain = holding.token_amount
                            if sold + remain > 0:
                                pos.cost = pos.cost * remain // (sold + remain)
            else:  # rejected / failed
                if side == "buy":
                    rec = self.mint_rec(mint)
                    rec.failed_until = slot + FAIL_COOLDOWN

    def _close_position(self, mint):
        pos = self.positions.pop(mint, None)
        if pos is not None and pos.buy_quote >= ROUND_TRIP_MIN:
            self.qualified.add(mint)

    def finalize_closed(self, pending_mints):
        """Positions the harness no longer reports, with no order pending."""
        for mint in list(self.positions):
            if mint not in self.state.positions and mint not in pending_mints:
                self._close_position(mint)

    # ---------- pricing / signals ----------
    def _net_return(self, mint, pos):
        curve = self.state.curves.get(mint)
        holding = self.state.positions.get(mint)
        if curve is None or holding is None or pos.cost <= 0:
            return None
        proceeds = est_proceeds(curve, holding.token_amount, self.pct_bps, self.tx_fee)
        return net_return_frac(proceeds, cost=pos.cost)

    def _proceeds(self, mint, pos):
        curve = self.state.curves.get(mint)
        holding = self.state.positions.get(mint)
        if curve is None or holding is None:
            return 0
        return est_proceeds(curve, holding.token_amount, self.pct_bps, self.tx_fee)

    def prune(self, rec, slot):
        dq = rec.trades
        while dq and dq[0][0] <= slot - 80:
            dq.popleft()

    def window_stats(self, rec, slot):
        """Flow aggregates over the 80-slot and 40-slot windows."""
        b80 = s80 = b40 = s40 = 0
        buyers80 = {}
        buyers40 = {}
        for (ts, is_buy, sol, user, _vq, _vt, _pre) in rec.trades:
            if is_buy:
                b80 += sol
                buyers80[user] = buyers80.get(user, 0) + sol
                if ts > slot - 40:
                    b40 += sol
                    buyers40[user] = buyers40.get(user, 0) + sol
            else:
                s80 += sol
                if ts > slot - 40:
                    s40 += sol
        largest = 0
        for v in buyers80.values():
            if v > largest:
                largest = v
        return b80, s80, b40, s40, buyers80, buyers40, largest

    def big_sell_recent(self, rec, slot):
        """Any individual sell in the latest 20 slots meeting the big-sell bar."""
        for (ts, is_buy, sol, _u, _vq, _vt, pre_rq) in rec.trades:
            if ts <= slot - 20 or is_buy:
                continue
            bar = BIG_SELL_SOL
            five_pct = pre_rq * 5 // 100
            if five_pct > bar:
                bar = five_pct
            if sol >= bar:
                return True
        return False

    def window_prices(self, rec, slot):
        """(earliest price, latest price, window high) as Fractions, or None."""
        if not rec.trades:
            return None
        earliest = None
        high = None
        for (_ts, _b, _s, _u, vq, vt, _p) in rec.trades:
            if vt <= 0 or vq <= 0:
                continue
            p = Fraction(vq, vt)
            if earliest is None:
                earliest = p
            if high is None or p > high:
                high = p
        return earliest, high

    def entry_signals(self, mint, slot):
        """All momentum entry conditions. Returns (ok, n80) with n80 lamports."""
        rec = self.mints.get(mint)
        curve = self.state.curves.get(mint)
        if rec is None or curve is None or curve.complete:
            return False, 0
        if rec.created_slot is None or rec.first_price is None:
            return False, 0
        age = slot - rec.created_slot
        if age < AGE_MIN or age > AGE_MAX:
            return False, 0
        rq = curve.real_quote_reserves
        if rq < LIQ_MIN or rq > LIQ_MAX:
            return False, 0
        self.prune(rec, slot)
        if not rec.trades:
            return False, 0
        b80, s80, b40, s40, buyers80, buyers40, largest = self.window_stats(rec, slot)
        if b80 < B80_MIN:
            return False, 0
        n80 = b80 - s80
        if n80 < N80_MIN:
            return False, 0
        if b80 * 10 < (b80 + s80) * 7:       # buy share >= 70%
            return False, 0
        if len(buyers80) < 8 or len(buyers40) < 4:
            return False, 0
        if largest * 20 > b80 * 7:           # largest buyer <= 35% of buy SOL
            return False, 0
        n_old = (b80 - b40) - (s80 - s40)
        n_new = b40 - s40
        if n_old <= 0:
            return False, 0
        if n_new * 4 < n_old * 5:            # newer >= 1.25x older
            return False, 0
        prices = self.window_prices(rec, slot)
        if prices is None:
            return False, 0
        earliest, high = prices
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt <= 0 or vq <= 0:
            return False, 0
        latest = Fraction(vq, vt)
        if high is not None and latest > high:
            high = latest
        ret80 = latest / earliest - 1
        if ret80 < Fraction(RET80_MIN_NUM, 100) or ret80 > Fraction(RET80_MAX_NUM, 100):
            return False, 0
        if high is not None and latest * 25 < high * 24:   # >= 96% of high
            return False, 0
        if latest > rec.first_price * 4:     # total run-up <= 4x
            return False, 0
        if self.big_sell_recent(rec, slot):
            return False, 0
        return True, n80

    def probe_eligible(self, mint, slot):
        rec = self.mints.get(mint)
        curve = self.state.curves.get(mint)
        if rec is None or curve is None or curve.complete:
            return False
        if rec.created_slot is None:
            return False
        if slot - rec.created_slot < AGE_MIN:
            return False
        rq = curve.real_quote_reserves
        if rq < PROBE_LIQ_MIN or rq > LIQ_MAX:
            return False
        if self.state.max_buy_lamports(mint) < PROBE_BUY:
            return False
        self.prune(rec, slot)
        vol40 = 0
        for (ts, _b, sol, _u, _vq, _vt, _p) in rec.trades:
            if ts > slot - 40:
                vol40 += sol
        if vol40 < PROBE_VOL40_MIN:
            return False
        if self.big_sell_recent(rec, slot):
            return False
        return True

    # ---------- equity / drawdown ----------
    def equity(self):
        total = self.state.cash
        for mint, pos in self.positions.items():
            total += self._proceeds(mint, pos)
        return total

    # ---------- main decision ----------
    def decide(self, batch):
        state = self.state
        slot = state.slot
        if self.start_slot is None:
            self.start_slot = slot
        orders = []
        pending_mints = set()
        for p in state.pending.values():
            pending_mints.add(p.order["mint"])

        # Equity high-water mark and drawdown controls.
        eq = self.equity()
        if eq > self.hwm:
            self.hwm = eq
        dd_num = self.hwm - eq
        dd = Fraction(dd_num, self.hwm) if self.hwm > 0 else Fraction(0)
        if not self.liquidated and dd >= Fraction(12, 100):
            self.liquidated = True
        adds_blocked = dd >= Fraction(8, 100)

        free_cash = state.free_cash_lamports()
        cash_floor = CASH_FLOOR
        hwm_cash = self.hwm * 60 // 100
        if hwm_cash > cash_floor:
            cash_floor = hwm_cash

        def cash_ok(amount):
            nonlocal free_cash
            need = amount + self.tx_fee
            if free_cash - need < cash_floor:
                return False
            free_cash -= need
            return True

        # ---- liquidation: sell everything ----
        if self.liquidated:
            for mint in list(self.positions):
                if mint in pending_mints:
                    continue
                holding = state.positions.get(mint)
                if holding is not None and holding.token_amount > 0:
                    orders.append(self._sell(mint, holding.token_amount))
            # After liquidation only qualification probes may open; momentum
            # entries stay disabled for the rest of the run.
            self._maybe_probe(slot, orders, pending_mints, cash_ok)
            return self._finish(orders)

        # ---- exits (including probe sells and deterioration) ----
        for mint in list(self.positions):
            if mint in pending_mints:
                continue
            holding = state.positions.get(mint)
            if holding is None or holding.token_amount <= 0:
                continue
            pos = self.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if pos.kind == "probe":
                orders.append(self._sell(mint, holding.token_amount))
                continue
            proceeds = self._proceeds(mint, pos)
            ret = net_return_frac(proceeds, pos.cost)
            if ret is None:
                continue
            # Trailing-stop bookkeeping.
            if ret >= Fraction(TRAIL_ARM_BPS, 10000):
                pos.trail_armed = True
            if pos.trail_high is None or ret > pos.trail_high:
                pos.trail_high = ret
            held = slot - pos.first_buy_slot if pos.first_buy_slot >= 0 else 0
            rec = self.mints.get(mint)
            do_exit = False
            if ret_at_most(proceeds, pos.cost, STOP_BPS):            # stop loss
                do_exit = True
            elif ret_at_least(proceeds, pos.cost, TAKE_BPS):          # take profit
                do_exit = True
            elif (pos.trail_armed and pos.trail_high is not None
                    and ret <= pos.trail_high - Fraction(TRAIL_DROP_BPS, 10000)):
                do_exit = True
            elif held >= 600:                                      # time exit
                do_exit = True
            elif held >= TIME_EXIT_HELD and ret_at_most(proceeds, pos.cost, TIME_EXIT_RET_BPS - 1):
                do_exit = True
            elif held >= FADE_HELD and rec is not None:
                self.prune(rec, slot)
                _b80, _s80, b40, s40, _b8, _b4, _l = self.window_stats(rec, slot)
                if b40 + s40 > 0:
                    n40 = b40 - s40
                    if n40 <= FADE_NET40 and b40 * 20 < (b40 + s40) * 9:
                        do_exit = True
                if not do_exit and self.big_sell_recent(rec, slot):
                    do_exit = True
            elif rec is not None and self.big_sell_recent(rec, slot):
                do_exit = True
            if not do_exit and curve is not None:
                if curve.real_quote_reserves >= COMPLETE_RQ:
                    do_exit = True
                elif (rec is not None and rec.create_real_token > 0
                        and curve.real_token_reserves * 10 <= rec.create_real_token):
                    do_exit = True
            if do_exit:
                orders.append(self._sell(mint, holding.token_amount))

        exited = {o["mint"] for o in orders}

        # ---- additions ----
        if not adds_blocked:
            for mint in list(self.positions):
                if mint in pending_mints or mint in exited:
                    continue
                holding = state.positions.get(mint)
                if holding is None or holding.token_amount <= 0:
                    continue
                pos = self.positions[mint]
                if pos.kind != "momentum" or pos.adds >= 2:
                    continue
                nxt = 1500 if 1500 not in pos.fired else (3000 if 3000 not in pos.fired else None)
                if nxt is None:
                    continue
                if slot - pos.last_buy_slot < ADD_GAP:
                    continue
                proceeds = self._proceeds(mint, pos)
                if not ret_at_least(proceeds, pos.cost, nxt):
                    continue
                ok, _n = self.entry_signals(mint, slot)
                if not ok:
                    continue
                allowance = STAKE_CAP - pos.cost
                size = ADD_TARGET
                cap = state.max_buy_lamports(mint)
                if cap < size:
                    size = cap
                # Keep the debit (size + pct fees + tx fee) inside the allowance.
                room = (allowance - self.tx_fee) * 10000 // (10000 + self.pct_bps)
                if room < size:
                    size = room
                if size < ADD_MIN:
                    continue
                if not cash_ok(size):
                    continue
                pos.fired.add(nxt)
                orders.append(self._buy(mint, size, BUY_SLIP_MOM, "add"))

        # ---- new momentum entries ----
        if not self.liquidated:
            mom_open = 0
            for mint, pos in self.positions.items():
                if pos.kind == "momentum":
                    mom_open += 1
            for p in state.pending.values():
                if p.order["side"] == "buy" and p.order["mint"] not in self.positions:
                    # A pending buy on a mint we do not hold yet counts too
                    # (but only momentum buys, not probe buys).
                    info = self.sent.get(p.order["client_id"])
                    if info is None or info[2] in ("buy", "add"):
                        mom_open += 1
            max_mom = 4 if len(self.qualified) < 20 else 5
            if mom_open < max_mom:
                cands = []
                for mint, rec in self.mints.items():
                    if rec.ever_bought or mint in self.positions:
                        continue
                    if mint in pending_mints or mint in exited:
                        continue
                    if slot < rec.failed_until:
                        continue
                    ok, n80 = self.entry_signals(mint, slot)
                    if not ok:
                        continue
                    curve = state.curves[mint]
                    cands.append((n80, curve.real_quote_reserves, mint))
                # Rank by N80 / real quote reserves, ties keep discovery order.
                cands.sort(key=lambda c: Fraction(c[0], c[1]), reverse=True)
                for _n80, _rq, mint in cands:
                    if mom_open >= max_mom:
                        break
                    if len(orders) >= 16:
                        break
                    cap = state.max_buy_lamports(mint)
                    size = INIT_TARGET if INIT_TARGET < cap else cap
                    if size < INIT_MIN:
                        continue
                    if not cash_ok(size):
                        continue
                    mom_open += 1
                    orders.append(self._buy(mint, size, BUY_SLIP_MOM, "buy"))

        # ---- qualification probe ----
        self._maybe_probe(slot, orders, pending_mints, cash_ok)
        return self._finish(orders)

    def _maybe_probe(self, slot, orders, pending_mints, cash_ok):
        # One probe at a time; none while another probe is open or pending.
        for mint, pos in self.positions.items():
            if pos.kind == "probe":
                return
        for p in self.state.pending.values():
            if p.order["side"] == "buy":
                info = self.sent.get(p.order["client_id"])
                if info is not None and info[2] == "probe":
                    return
        if self.probe_realised <= -PROBE_LOSS_CAP:
            return
        target = 1 + (slot - self.start_slot) // 100
        if target > 20:
            target = 20
        if len(self.qualified) >= target:
            return
        if self.state.committed_position_count() >= 5:
            return
        if len(orders) >= 16:
            return
        best = None
        for mint, rec in self.mints.items():
            if rec.ever_bought or mint in self.positions or mint in self.qualified:
                continue
            if mint in pending_mints:
                continue
            if not self.probe_eligible(mint, slot):
                continue
            if best is None or rec.created_slot < best[1]:
                best = (mint, rec.created_slot)
        if best is None:
            return
        mint = best[0]
        if not cash_ok(PROBE_BUY):
            return
        orders.append(self._buy(mint, PROBE_BUY, BUY_SLIP_PROBE, "probe"))

    def _buy(self, mint, amount, slip, kind):
        cid = self.state.client_id()
        self.sent[cid] = (mint, "buy", kind, amount)
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": int(amount), "max_slippage_bps": slip}

    def _sell(self, mint, tokens):
        cid = self.state.client_id()
        self.sent[cid] = (mint, "sell", "sell", 0)
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": int(tokens), "max_slippage_bps": SELL_SLIP}

    def _finish(self, orders):
        return orders


BOT = None


def on_hello(state):
    global BOT
    BOT = Bot(state)


def on_batch(state, batch):
    BOT.on_events(batch)
    BOT.on_fills(batch)
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    BOT.finalize_closed(pending_mints)
    return BOT.decide(batch)


def on_done(state, done):
    sys.stderr.write("done batches=%s cash=%s positions=%d qualified=%d\n"
                     % (state.seq, state.cash, len(state.positions),
                        len(BOT.qualified) if BOT else 0))


makefun_bot.run(on_batch, on_hello=on_hello, on_done=on_done)
