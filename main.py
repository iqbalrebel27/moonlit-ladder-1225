#!/usr/bin/env python3
"""Moonlit Let-Run Ladder — pumpfun-replay/v2 paper trader.

Protocol: read hello, then batch messages (seq/slot/events/marks/fills/
account) as JSON lines on stdin; answer every batch with one reply line
carrying orders. Deterministic, stdlib only, no clock/random/network.

Idea: crowd-dip ladder press. R6 (dev R5: +1.308 SOL, rank ~188,
compliant, but paid ranks were an order of magnitude larger with
far more fills/mints): a wider main gate (11+ buyers, flow
ratio >= 1.25, reserve 7-82, pullback-then-reclaim, crowd-dip
reclaim, or fresh momentum), scout probes at a 0.95%-of-reserve
per-order cap, and a two-sided ladder of up to 40 adds per mint --
strength adds while green and dip adds on healthy pullbacks with
flow reclaim (including harvest-rebuy after a bank) -- so a proven
winner can reach 85-95% of equity while an unproven mint stays
near 25%. Large banks near +90%/+200%/+350%/+600% (30-35% each),
trailing keep ~80-82% of peak price after a big green peak, fast
slot recycling for stale non-winners (age caps 900-2600 slots),
cuts on stop/reserve collapse/creator sell/flow flip, and a looser
drawdown brake (size half past 18%, no new probes past 30%).
Breadth is a
separate, more assertive sleeve, untouched in R5: from
5% of the window, completed round trips plus open quota probes are
paced against a front-loaded curve to 27 distinct mints, and fixed
0.03 SOL quota probes (max 3 open, no adds, exit +8%/-7%/240 slots,
6-slot gap, 0.9 SOL cumulative buy cap) cycle through moderately
screened fresh mints (reserve 10-80, 7+ buyers, top <=30%, creator
<=20%, net flow >= -0.1 SOL), stopping for good at 27 round trips.
While the pace deficit exceeds 2, main probes may hold at most 3 of
the 5 slots so 2 stay reserved for the sleeve (earned adds to green
main positions are never blocked); a full book with deficit > 4
closes one stale non-winner to free a quota slot.
"""
import sys
import json

LAMPORTS = 1_000_000_000
MIN_RT_LAMPORTS = 10_000_000          # 0.01 SOL round-trip floor
WINDOW_SLOTS = 54_000                 # ~6h at 0.4s/slot
WINDOW_SECONDS = 21_600               # 6h


def _int(value, default=0):
    try:
        if value is None:
            return default
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Mint:
    __slots__ = ("mint", "creator", "first_slot", "last_slot", "real_reserve",
                 "virt_quote", "virt_token", "complete", "buyers", "total_buy",
                 "creator_buy", "trades", "hist", "peak_reserve",
                 "creator_sold_slot", "creator_sold_sol", "max_buy")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = ""
        self.first_slot = slot
        self.last_slot = slot
        self.real_reserve = 0
        self.virt_quote = 0
        self.virt_token = 0
        self.complete = False
        self.buyers = {}
        self.total_buy = 0
        self.creator_buy = 0
        self.trades = []        # (slot, buy_sol, sell_sol, buy_tokens)
        self.hist = []          # (slot, real_reserve)
        self.peak_reserve = 0
        self.creator_sold_slot = -10 ** 9
        self.creator_sold_sol = 0
        self.max_buy = 0         # largest single-buyer cumulative buy

    @property
    def price(self):
        # lamports per raw token unit
        if self.virt_token > 0 and self.virt_quote > 0:
            return self.virt_quote / self.virt_token
        return 0.0

    def set_reserves(self, slot, real, vq, vt):
        if real > 0:
            self.real_reserve = real
            if real > self.peak_reserve:
                self.peak_reserve = real
            if not self.hist or self.hist[-1][1] != real:
                self.hist.append((slot, real))
                if len(self.hist) > 900:
                    del self.hist[:300]
        if vq > 0:
            self.virt_quote = vq
        if vt > 0:
            self.virt_token = vt
        self.last_slot = slot

    def flow(self, slot, window):
        buy = sell = 0
        buy_tokens = 0
        cutoff = slot - window
        for s, b, x, t in reversed(self.trades):
            if s < cutoff:
                break
            buy += b
            sell += x
            buy_tokens += t
        return buy, sell, buy_tokens

    def reserve_ago(self, slot, back):
        target = slot - back
        found = 0
        for s, r in self.hist:
            if s > target:
                break
            found = r
        return found

    def reclaim(self):
        """(ok, strength): pullback 3-45% from a prior peak, then recovery
        toward that peak; or a clean breakout at the highs."""
        if len(self.hist) < 6 or self.real_reserve <= 0:
            return False, 0.0
        recent = self.hist[-420:]
        peak_i = 0
        for i, (_, r) in enumerate(recent):
            if r >= recent[peak_i][1]:
                peak_i = i
        peak = recent[peak_i][1]
        cur = self.real_reserve
        if peak <= 0:
            return False, 0.0
        if peak_i < len(recent) - 1:
            trough = min(r for _, r in recent[peak_i:])
            pullback = 1.0 - trough / peak
            recovery = cur / trough - 1.0 if trough > 0 else 0.0
            if 0.03 <= pullback <= 0.45 and cur >= peak * 0.88 and recovery >= 0.04:
                return True, _clamp(recovery, 0.0, 0.6)
        # breakout: at/near highs with the reserve still climbing
        ago = self.reserve_ago(self.last_slot, 140)
        if cur >= peak * 0.985 and ago > 0 and cur >= ago * 1.10:
            return True, 0.25
        return False, 0.0

    def dip_reclaim(self, slot):
        """Crowd dip: reserve well below its recent peak but turning
        back up off the trough (the ladder's preferred entry zone)."""
        if len(self.hist) < 6 or self.real_reserve <= 0:
            return False, 0.0
        recent = self.hist[-600:]
        peak = max(r for _, r in recent)
        trough = min(r for _, r in recent[-300:])
        cur = self.real_reserve
        if peak <= 0 or trough <= 0:
            return False, 0.0
        depth = 1.0 - cur / peak
        bounce = cur / trough - 1.0
        ago = self.reserve_ago(slot, 60)
        rising = ago > 0 and cur >= ago * 1.05
        if 0.10 <= depth <= 0.42 and bounce >= 0.06 and rising:
            return True, _clamp(depth, 0.0, 0.45)
        return False, 0.0


class Position:
    __slots__ = ("mint", "entry_slot", "peak_price", "peak_reserve",
                 "adds", "last_add_slot", "banked", "door_banked",
                 "bought_lamports", "quota", "quota_timeout", "peak_pnl",
                 "last_buy_price")

    def __init__(self, mint, slot):
        self.mint = mint
        self.entry_slot = slot
        self.peak_price = 0.0
        self.peak_pnl = 0.0
        self.peak_reserve = 0
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.banked = 0          # ladder stages already taken
        self.door_banked = False
        self.bought_lamports = 0
        self.quota = False       # small fast round-trip probe
        self.quota_timeout = 240
        self.last_buy_price = 0.0  # ladder rung reference (main only)


class Trader:
    def __init__(self):
        self.mints = {}
        self.positions = {}      # mint -> Position (our bookkeeping)
        self.account_pos = {}    # mint -> (token_amount, cost_lamports)
        self.cash = 10 * LAMPORTS
        self.capital = 10 * LAMPORTS
        self.counter = 0
        self.pending = {}        # client_id -> (mint, side, slot, amount)
        self.bought_mints = set()   # cumulative buy >= 0.01 SOL
        self.rt_mints = set()       # completed (fully sold) round trips
        self.buy_lamports = {}      # mint -> cumulative filled buy lamports
        self.buy_tokens = {}        # mint -> cumulative filled buy tokens
        self.sell_tokens = {}       # mint -> cumulative filled sell tokens
        self.quota_pending = {}     # mint -> timeout slots for quota probe
        self.last_quota_probe = -10 ** 9
        self.quota_buy_lamports = 0  # cumulative filled quota buys (cap 0.9 SOL)
        self.first_slot = None
        self.first_ts = None
        self.last_ts = None
        self.peak_equity = float(10 * LAMPORTS)
        self.realised = 0
        self.max_positions = 5
        self.max_order_bps = 100
        self.max_orders = 16

    # ---------- ingest ----------
    def _mint(self, name, slot):
        m = self.mints.get(name)
        if m is None:
            m = Mint(name, slot)
            self.mints[name] = m
        return m

    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        self.capital = _int(cap.get("lamports"), self.capital) or self.capital
        self.cash = self.capital
        self.peak_equity = float(self.capital)
        caps = msg.get("caps") or {}
        self.max_positions = _int(caps.get("max_open_positions"), 5) or 5
        self.max_order_bps = _int(caps.get("max_order_bps_of_real_reserve"), 100) or 100
        self.max_orders = _int(caps.get("max_orders_per_batch"), 16) or 16

    def on_event(self, ev, slot):
        if not isinstance(ev, dict):
            return
        name = ev.get("mint")
        if not isinstance(name, str) or not name:
            return
        m = self._mint(name, slot)
        creator = ev.get("creator")
        if isinstance(creator, str) and creator:
            m.creator = creator
        ts = _int(ev.get("block_time") or ev.get("timestamp"))
        if ts > 0:
            if self.first_ts is None:
                self.first_ts = ts
            self.last_ts = ts
        real = _int(ev.get("real_quote_reserves") or ev.get("real_sol_reserves"))
        vq = _int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves"))
        vt = _int(ev.get("virtual_token_reserves"))
        if real or vq or vt:
            m.set_reserves(slot, real, vq, vt)
        kind = str(ev.get("type") or ev.get("kind") or "")
        if "Complete" in kind or ev.get("complete"):
            m.complete = True
            return
        # trade-shaped event
        sol = _int(ev.get("quote_amount") or ev.get("sol_amount"))
        tokens = _int(ev.get("token_amount"))
        if sol <= 0 or "is_buy" not in ev:
            return
        user = ev.get("user") if isinstance(ev.get("user"), str) else ""
        if ev.get("is_buy"):
            if user:
                m.buyers[user] = m.buyers.get(user, 0) + sol
                if m.buyers[user] > m.max_buy:
                    m.max_buy = m.buyers[user]
            m.total_buy += sol
            if user and m.creator and user == m.creator:
                m.creator_buy += sol
            m.trades.append((slot, sol, 0, tokens))
        else:
            m.trades.append((slot, 0, sol, 0))
            if user and m.creator and user == m.creator:
                m.creator_sold_slot = slot
                m.creator_sold_sol = sol
        if len(m.trades) > 1600:
            del m.trades[:600]

    def on_mark(self, mark, slot):
        if not isinstance(mark, dict):
            return
        name = mark.get("mint")
        if not isinstance(name, str) or not name:
            return
        m = self._mint(name, slot)
        real = _int(mark.get("real_quote_reserves") or mark.get("real_sol_reserves"))
        vq = _int(mark.get("virtual_quote_reserves") or mark.get("virtual_sol_reserves"))
        vt = _int(mark.get("virtual_token_reserves"))
        if real or vq or vt:
            m.set_reserves(slot, real, vq, vt)

    def on_fill(self, fill, slot):
        if not isinstance(fill, dict):
            return
        cid = fill.get("client_id")
        pend = self.pending.pop(cid, None) if isinstance(cid, str) else None
        if str(fill.get("status")) != "filled":
            if pend and pend[1] == "buy":
                self.quota_pending.pop(pend[0], None)
            return
        name = fill.get("mint")
        if not isinstance(name, str) or not name:
            return
        side = str(fill.get("side") or (pend[1] if pend else ""))
        quote = _int(fill.get("quote_lamports"))
        tokens = _int(fill.get("token_amount"))
        if side == "buy":
            existing = self.positions.get(name)
            if name in self.quota_pending or (existing and existing.quota):
                self.quota_buy_lamports += quote
            self.buy_lamports[name] = self.buy_lamports.get(name, 0) + quote
            if tokens > 0:
                self.buy_tokens[name] = self.buy_tokens.get(name, 0) + tokens
            if self.buy_lamports[name] >= MIN_RT_LAMPORTS:
                self.bought_mints.add(name)
            pos = self.positions.get(name)
            if pos is None:
                pos = Position(name, slot)
                self.positions[name] = pos
                if name in self.quota_pending:
                    pos.quota = True
                    pos.quota_timeout = self.quota_pending.pop(name)
            else:
                pos.adds += 1
            pos.bought_lamports += quote
            pos.last_add_slot = slot
            _m = self.mints.get(name)
            if _m and _m.price > 0:
                pos.last_buy_price = _m.price
        elif side == "sell":
            # realised PnL bookkeeping (R5 exposure gate): proceeds
            # minus average cost of the tokens sold, from the last
            # account snapshot; approximate under latency, sign is
            # what matters
            held = self.account_pos.get(name)
            if held and held[0] > 0 and tokens > 0:
                avg_cost = held[1] / held[0]
                self.realised += quote - avg_cost * min(tokens, held[0])
            # A round trip counts only when the sell side is complete:
            # cumulative sold tokens cover the bought tokens (partial
            # banks do not count). Account closure is the fallback in
            # on_account when token amounts are absent from fills.
            if tokens > 0:
                self.sell_tokens[name] = self.sell_tokens.get(name, 0) + tokens
            bought_tok = self.buy_tokens.get(name, 0)
            if (name in self.bought_mints and bought_tok > 0
                    and self.sell_tokens.get(name, 0) >= bought_tok * 0.98):
                self.rt_mints.add(name)

    def on_account(self, account, slot):
        if not isinstance(account, dict):
            return
        cash = _int(account.get("cash_lamports"), -1)
        if cash >= 0:
            self.cash = cash
        seen = {}
        for p in account.get("positions") or []:
            if not isinstance(p, dict):
                continue
            name = p.get("mint")
            tokens = _int(p.get("token_amount"))
            if isinstance(name, str) and name and tokens > 0:
                seen[name] = (tokens, _int(p.get("cost_lamports")))
        # closed positions: round trip banked if we had bought >= floor
        for name in list(self.positions):
            if name not in seen and name in self.bought_mints:
                self.rt_mints.add(name)
        self.account_pos = seen
        for name in seen:
            if name not in self.positions:
                self.positions[name] = Position(name, slot)
        for name in list(self.positions):
            if name not in seen and not self._has_pending(name, "buy"):
                del self.positions[name]

    def _has_pending(self, mint, side):
        return any(v[0] == mint and v[1] == side for v in self.pending.values())

    # ---------- helpers ----------
    def progress(self, slot):
        p = 0.0
        if self.first_slot is not None:
            p = max(p, (slot - self.first_slot) / WINDOW_SLOTS)
        if self.first_ts and self.last_ts and self.last_ts > self.first_ts:
            p = max(p, (self.last_ts - self.first_ts) / WINDOW_SECONDS)
        return _clamp(p, 0.0, 1.0)

    def equity(self):
        total = float(self.cash)
        for name, (tokens, _cost) in self.account_pos.items():
            m = self.mints.get(name)
            if m and m.price > 0:
                total += tokens * m.price * 0.9875
        return total

    def order_cap(self, m):
        # stay inside max_order_bps of real reserve, with headroom
        # (quota sleeve sizing; unchanged in R5)
        bps = min(self.max_order_bps, 100)
        return int(m.real_reserve * bps / 10_000 * 0.84)

    def main_cap(self, m):
        # R6 main-strategy per-order cap: 0.95% of real reserve,
        # still inside the 100bps harness cap with latency headroom
        bps = min(self.max_order_bps, 100)
        return int(m.real_reserve * bps / 10_000 * 0.95)

    def next_id(self):
        self.counter += 1
        return "m%d" % self.counter

    # ---------- decision ----------
    def decide(self, slot):
        orders = []
        prog = self.progress(slot)
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        dd = 1.0 - eq / self.peak_equity if self.peak_equity > 0 else 0.0

        # expire stale pending (latency 2; give generous slack)
        for cid in [c for c, v in self.pending.items() if slot - v[2] > 14]:
            if self.pending[cid][1] == "buy":
                self.quota_pending.pop(self.pending[cid][0], None)
            del self.pending[cid]

        if slot % 1000 == 0:
            for name in [n for n, m in self.mints.items()
                         if slot - m.last_slot > 8000
                         and n not in self.account_pos]:
                del self.mints[name]
        flatten = prog >= 0.975
        stop_buys = prog >= 0.955
        deficit = self._quota_deficit(prog)
        slots_full = len(self.account_pos) >= self.max_positions

        # ---- exits first ----
        rotated = False
        for name in sorted(self.account_pos):
            if len(orders) >= self.max_orders:
                break
            tokens, cost = self.account_pos[name]
            m = self.mints.get(name)
            pos = self.positions.get(name) or Position(name, slot)
            price = m.price if m else 0.0
            mark = tokens * price * 0.9875 if price > 0 else 0.0
            pnl = mark / cost - 1.0 if cost > 0 and mark > 0 else 0.0
            if pnl > pos.peak_pnl:
                pos.peak_pnl = pnl
            if price > pos.peak_price:
                pos.peak_price = price
            if m and m.real_reserve > pos.peak_reserve:
                pos.peak_reserve = m.real_reserve
            if self._has_pending(name, "sell"):
                continue
            sell_frac = 0.0
            if flatten or (m and m.complete):
                sell_frac = 1.0
            elif pos.quota and (pnl >= 0.08 or pnl <= -0.07
                                or slot - pos.entry_slot >= pos.quota_timeout):
                sell_frac = 1.0                     # quota probe: fast RT
            elif (slots_full and not rotated and not pos.quota
                  and deficit > 4.0
                  and slot - pos.entry_slot > 900 and pnl < 0.15):
                # full book + pace deficit > 4: close one stale
                # non-winner to free a quota slot, never a runner
                sell_frac = 1.0
                rotated = True
            elif m and m.real_reserve >= 82 * LAMPORTS:
                sell_frac = 1.0
            elif m and m.real_reserve >= 76 * LAMPORTS and not pos.door_banked:
                sell_frac = 0.40
                pos.door_banked = True
            elif cost > 0 and mark > 0 and pnl <= -0.12:
                sell_frac = 1.0                     # stop loss
            elif (m and pos.peak_reserve > 0
                  and m.real_reserve < pos.peak_reserve * 0.78
                  and pnl < 0.8):
                sell_frac = 1.0                     # reserve collapse
            elif m and slot - m.creator_sold_slot <= 30 \
                    and m.creator_sold_sol >= 250_000_000 and pnl < 0.5:
                sell_frac = 1.0                     # creator heading out
            elif m and self._flow_flip(m, slot) and pnl < 0.5:
                sell_frac = 1.0
            elif pos.peak_price > 0 and price > 0 and pos.peak_pnl >= 1.0 \
                    and price <= pos.peak_price * 0.82:
                # R6 trailing: keep ~83% of peak price after a
                # +100% peak (harvest-rebuy may re-enter the dip)
                sell_frac = 1.0
            elif pos.peak_price > 0 and price > 0 and pos.peak_pnl >= 0.5 \
                    and price <= pos.peak_price * 0.80:
                sell_frac = 1.0                     # keep ~80% of peak
            elif slot - pos.entry_slot > 2_600 and pnl < 0.4:
                sell_frac = 1.0                     # fast age cap
            elif slot - pos.entry_slot > 1_800 and pnl < 0.15:
                sell_frac = 1.0                     # stale non-winner
            elif slot - pos.entry_slot > 900 and pnl < 0.02 \
                    and m and self._flow_weak(m, slot):
                sell_frac = 1.0                     # recycle dead slot
            elif slot - pos.entry_slot > 600 and -0.05 < pnl < 0.05 \
                    and m and self._flow_weak(m, slot):
                sell_frac = 1.0                     # flat + no flow
            else:
                # R6 harvest: bank a large fraction near +85%,
                # again at each further multiple, keep a runner
                ladder = ((0.90, 0.35), (2.00, 0.30),
                          (3.50, 0.30), (6.00, 0.35))
                while pos.banked < len(ladder) and pnl >= ladder[pos.banked][0]:
                    sell_frac = max(sell_frac, ladder[pos.banked][1])
                    pos.banked += 1
            if sell_frac > 0:
                amount = tokens if sell_frac >= 1.0 else max(1, int(tokens * sell_frac))
                cid = self.next_id()
                orders.append({"side": "sell", "client_id": cid, "mint": name,
                               "token_amount": str(amount),
                               "max_slippage_bps": 2000})
                self.pending[cid] = (name, "sell", slot, amount)

        if stop_buys or flatten or dd > 0.30:
            return orders[:self.max_orders]

        # R6 DD brake, looser than R5 but far under the 50% guardrail
        size_scale = 0.5 if dd > 0.18 else 0.75 if dd > 0.12 else 1.0
        open_count = len(self.account_pos) + sum(
            1 for v in self.pending.values()
            if v[1] == "buy" and v[0] not in self.account_pos)

        # ---- earned adds to green positions ----
        for name in sorted(self.account_pos):
            if len(orders) >= self.max_orders:
                break
            tokens, cost = self.account_pos[name]
            m = self.mints.get(name)
            pos = self.positions.get(name)
            if not m or not pos or m.complete or cost <= 0 or pos.quota:
                continue
            if self._has_pending(name, "buy") or self._has_pending(name, "sell"):
                continue
            price = m.price
            if price <= 0:
                continue
            mark = tokens * price * 0.9875
            pnl = mark / cost - 1.0
            # R6 ladder: up to 40 adds, short spacing. Two rungs:
            # strength adds while green, dip adds on a healthy
            # pullback from the position peak with flow reclaim
            # (harvest-rebuy after a bank is the same rung deeper).
            if pos.adds >= 40:
                continue
            if slot - pos.last_add_slot < (3 if pnl > 0.30 else 5):
                continue
            buy_flow, sell_flow, _ = m.flow(slot, 240)
            ratio = buy_flow / max(sell_flow, 1)
            dip = (pos.peak_price > 0
                   and price <= pos.peak_price * 0.88)
            deep_dip = (pos.peak_price > 0
                        and price <= pos.peak_price * 0.82)
            strength = pnl >= 0.08 and ratio >= 1.50
            # dip rung only on a mint already proven green: an
            # unproven dip is a falling knife, not a ladder rung
            dip_add = (dip and pnl >= -0.05 and pos.peak_pnl >= 0.25
                       and ratio >= 1.25 and buy_flow >= 400_000_000
                       and m.real_reserve >= pos.peak_reserve * 0.75)
            rebuy = (pos.banked > 0 and deep_dip and pnl >= -0.05
                     and ratio >= 1.20 and buy_flow >= 300_000_000)
            if not (strength or dip_add or rebuy):
                continue
            # ladder rung spacing in price: next rung at least
            # ~6% below or ~8% above the last buy, or 40 slots on
            if pos.last_buy_price > 0 and slot - pos.last_add_slot < 40:
                if not (price <= pos.last_buy_price * 0.94
                        or price >= pos.last_buy_price * 1.08):
                    continue
            # R6 exposure: proven winner 85-95% of equity, green
            # 60%, unproven/dip-only 40% (cash cap still binds)
            if pnl >= 0.5 or pos.banked > 0:
                exposure_cap = eq * 0.95
            elif pnl >= 0.20 or pos.peak_pnl >= 0.5:
                exposure_cap = eq * 0.85
            elif pnl >= 0.0:
                exposure_cap = eq * 0.45
            else:
                exposure_cap = eq * 0.25
            if mark >= exposure_cap:
                continue
            cap = self.main_cap(m)
            want = int(min(cap, eq * 0.22 * size_scale,
                           exposure_cap - mark, self.cash * 0.75))
            if want >= max(MIN_RT_LAMPORTS, 40_000_000):
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)
                pos.last_buy_price = price

        # ---- new probes: main strategy (v1 gate, never loosened) ----
        # plus a separate quota sleeve that only runs behind pace.
        if open_count >= self.max_positions:
            return orders[:self.max_orders]
        quota_active = deficit > 0.0 and len(self.rt_mints) < 27

        def place_quota():
            nonlocal open_count
            if not quota_active:
                return
            if slot - self.last_quota_probe < 6:
                return
            open_quota = sum(1 for n, p in self.positions.items()
                             if p.quota and n in self.account_pos)
            open_quota += len(self.quota_pending)
            if open_quota >= 3:
                return
            # cumulative quota buy budget: filled + pending <= 0.9 SOL
            pending_quota = sum(v[3] for v in self.pending.values()
                                if v[1] == "buy" and v[0] in self.quota_pending)
            if self.quota_buy_lamports + pending_quota + 30_000_000 \
                    > 900_000_000:
                return
            qcands = []
            for name in sorted(self.mints):
                if (name in self.account_pos or name in self.bought_mints
                        or self._has_pending(name, "buy")):
                    continue
                m0 = self.mints[name]
                if slot - m0.last_slot > 120 or len(m0.buyers) < 5:
                    continue
                score = self._quota_score(m0, slot, prog)
                if score is not None:
                    qcands.append((score, name))
            if not qcands:
                return          # no moderate mint right now: next scan
            qcands.sort(key=lambda x: (-x[0], x[1]))
            for _score, name in qcands:
                if len(orders) >= self.max_orders:
                    break
                if open_count >= self.max_positions or open_quota >= 3:
                    break
                m = self.mints[name]
                # fixed small size, reserve cap still binds
                want = int(min(self.order_cap(m), 30_000_000))
                if want < 15_000_000 or want > self.cash:
                    continue
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)
                self.quota_pending[name] = 240
                self.last_quota_probe = slot
                open_count += 1
                open_quota += 1
                break           # one quota probe per scan

        def place_normal():
            nonlocal open_count
            if slot % 2 != 0:   # R6 scan cadence
                return
            cands = []
            for name in sorted(self.mints):
                if name in self.account_pos or self._has_pending(name, "buy"):
                    continue
                m0 = self.mints[name]
                score = self._entry_score(m0, slot)
                if score is None:
                    continue
                # tiny tie-break only: fresh mint over a repeat
                if name not in self.bought_mints:
                    score += 0.02
                elif name in self.rt_mints:
                    score -= 0.02
                cands.append((score, name))
            cands.sort(key=lambda x: (-x[0], x[1]))
            # reserve up to 2 slots for the quota sleeve while pace
            # deficit > 2: new main probes stop at 3 main positions
            # (earned adds above are unaffected)
            main_count = sum(1 for n in self.account_pos
                             if not (self.positions.get(n)
                                     and self.positions[n].quota))
            main_count += sum(1 for v in self.pending.values()
                              if v[1] == "buy"
                              and v[0] not in self.account_pos
                              and v[0] not in self.quota_pending)
            for score, name in cands:
                if len(orders) >= self.max_orders:
                    break
                if open_count >= self.max_positions:
                    break
                if deficit > 2.0 and main_count >= 3:
                    break
                m = self.mints[name]
                cap = self.main_cap(m)
                # R6 scout probe: bigger target, but the 0.95%-of-
                # reserve per-order cap binds on most mints; the
                # ladder adds are what build real exposure
                target = _clamp(eq * 0.34, 1.80 * LAMPORTS, 4.50 * LAMPORTS)
                target *= (0.75 + 0.45 * _clamp(score, 0.0, 1.0)) * size_scale
                want = int(min(cap, target, self.cash * 0.60))
                if want < max(MIN_RT_LAMPORTS, 30_000_000):
                    continue
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)
                open_count += 1
                main_count += 1

        place_quota()       # sleeve first when a slot is free
        place_normal()
        return orders[:self.max_orders]

    def _quota_deficit(self, prog):
        """Pace shortfall vs a front-loaded curve to 27 completed RTs,
        starting at prog 0.05. Deficit counts only completed RTs plus
        open quota probes (held/pending) — main positions no longer
        dilute the pace signal. Stops for good at 27 RTs."""
        if len(self.rt_mints) >= 27 or prog <= 0.05:
            return 0.0
        quota_open = sum(1 for n, p in self.positions.items()
                         if p.quota and n in self.account_pos
                         and n not in self.rt_mints)
        quota_open += len(self.quota_pending)
        effective = len(self.rt_mints) + quota_open
        # front-loaded: full 27 expected by prog 0.95 (stop-buys)
        frac = _clamp((prog - 0.05) / 0.90, 0.0, 1.0)
        expected = 27.0 * (frac ** 0.75)
        return expected - effective

    def _quota_score(self, m, slot, prog):
        """Moderate gate for a quota probe, from the start: reserve
        10-80, buyers>=7, top<=30%, creator<=20%, net flow (240 slots)
        >= -0.1 SOL. Loosened after prog 0.7: buyers>=5, top<=40%.
        Ranked by activity + flow so the liveliest mint wins."""
        if m.complete or m.real_reserve <= 0 or m.price <= 0:
            return None
        late = prog > 0.7
        reserve_sol = m.real_reserve / LAMPORTS
        if not (10.0 <= reserve_sol <= 80.0):
            return None
        if slot - m.last_slot > 120:
            return None
        buyers = len(m.buyers)
        if buyers < (5 if late else 7) or m.total_buy <= 0:
            return None
        top_share = m.max_buy / m.total_buy if m.buyers else 1.0
        creator_share = m.creator_buy / m.total_buy
        if top_share > (0.40 if late else 0.30):
            return None
        if creator_share > 0.20:
            return None
        buy_flow, sell_flow, _ = m.flow(slot, 240)
        net_flow = buy_flow - sell_flow
        if net_flow < -100_000_000:            # net >= -0.1 SOL
            return None
        recent = sum(1 for s, _b, _x, _t in reversed(m.trades)
                     if s >= slot - 240)
        ratio = buy_flow / max(sell_flow, 1)
        return (0.30 * _clamp(buyers / 40.0, 0.0, 1.0)
                + 0.25 * _clamp(buy_flow / (3 * LAMPORTS), 0.0, 1.0)
                + 0.20 * _clamp(net_flow / LAMPORTS, -0.1, 1.0)
                + 0.15 * _clamp(recent / 60.0, 0.0, 1.0)
                + 0.10 * _clamp((ratio - 1.0) / 2.0, 0.0, 1.0)
                - 0.30 * top_share - 0.20 * creator_share)

    def _flow_flip(self, m, slot):
        buy, sell, _ = m.flow(slot, 120)
        return sell > 1.5 * LAMPORTS and sell > buy * 2.2

    def _flow_weak(self, m, slot):
        buy, sell, _ = m.flow(slot, 240)
        return buy < sell * 1.1 or buy < LAMPORTS // 2

    def _entry_score(self, m, slot):
        # R6 main gate, wider: buyers>=11, reserve 7-82,
        # top<=30%, creator<=16%, buy flow>=1.0 SOL, ratio>=1.25.
        # Three entry shapes: pullback-reclaim, crowd-dip reclaim
        # (deeper, ratio>=1.10 suffices), fresh momentum.
        if m.complete or m.real_reserve <= 0 or m.price <= 0:
            return None
        reserve_sol = m.real_reserve / LAMPORTS
        if not (7.0 <= reserve_sol <= 82.0):
            return None
        if slot - m.last_slot > 60:
            return None
        buyers = len(m.buyers)
        if buyers < 11 or m.total_buy <= 0:
            return None
        top_share = m.max_buy / m.total_buy if m.buyers else 1.0
        creator_share = m.creator_buy / m.total_buy
        if top_share > 0.30 or creator_share > 0.16:
            return None
        if slot - m.creator_sold_slot <= 240 and m.creator_sold_sol >= 200_000_000:
            return None
        buy_flow, sell_flow, buy_tokens = m.flow(slot, 240)
        if buy_flow < 1.0 * LAMPORTS:
            return None
        ratio = buy_flow / max(sell_flow, 1)
        # price near/above the flow's own buy VWAP: buyers not buried
        if buy_tokens > 0:
            vwap = buy_flow / buy_tokens
            if m.price < vwap * 0.92:
                return None
        ok, strength = m.reclaim()
        if ok:
            if ratio < 1.25:
                return None
        else:
            dip_ok, depth = m.dip_reclaim(slot)
            if dip_ok and ratio >= 1.10:
                strength = depth
            else:
                # fresh momentum may substitute for a reclaim/dip
                ago = m.reserve_ago(slot, 200)
                momentum = ago > 0 and m.real_reserve >= ago * 1.18
                if not (momentum and ratio >= 1.6):
                    return None
                strength = 0.15
        if slot - m.first_slot < 35:
            return None
        sweet = 1.0 - _clamp(abs(reserve_sol - 34.0) / 48.0, 0.0, 1.0)
        score = (0.30 * _clamp((ratio - 1.0) / 2.5, 0.0, 1.0)
                 + 0.22 * _clamp(buyers / 60.0, 0.0, 1.0)
                 + 0.20 * _clamp(strength / 0.4, 0.0, 1.0)
                 + 0.16 * sweet
                 + 0.12 * _clamp(buy_flow / (6 * LAMPORTS), 0.0, 1.0)
                 - 0.15 * top_share)
        return score

    # ---------- main loop ----------
    def run(self, instream, outstream):
        for line in instream:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "hello":
                self.on_hello(msg)
                continue
            if kind == "done":
                break
            if kind != "batch":
                continue
            seq = msg.get("seq")
            slot = _int(msg.get("slot"))
            if self.first_slot is None:
                self.first_slot = slot
            try:
                for ev in msg.get("events") or []:
                    self.on_event(ev, slot)
                for mark in msg.get("marks") or []:
                    self.on_mark(mark, slot)
                for fill in msg.get("fills") or []:
                    self.on_fill(fill, slot)
                self.on_account(msg.get("account"), slot)
                orders = self.decide(slot)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": seq, "orders": orders}
            outstream.write(json.dumps(reply, separators=(",", ":")) + "\n")
            outstream.flush()


if __name__ == "__main__":
    Trader().run(sys.stdin, sys.stdout)
