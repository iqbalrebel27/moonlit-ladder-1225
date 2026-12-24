#!/usr/bin/env python3
"""Moonlit Let-Run Ladder — pumpfun-replay/v2 paper trader.

Protocol: read hello, then batch messages (seq/slot/events/marks/fills/
account) as JSON lines on stdin; answer every batch with one reply line
carrying orders. Deterministic, stdlib only, no clock/random/network.

Idea: only buy confirmed momentum that has pulled back and reclaimed,
add size only after the position has earned it (green), bank small
slices on the way up and let the rest run under a wide trailing stop,
cut losers fast, and brake on drawdown. A time-paced round-trip quota
(target ~32 distinct mints by window end) runs from the first slot:
whenever completed round trips fall behind the pace curve, graded
urgency loosens the gate for small fast quota probes on fresh active
mints and rotates stale non-winner slots out, so the >=20 distinct
mint guardrail is earned early instead of chased late.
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
        """(ok, strength): pullback 4-30% from a prior peak, then recovery
        back near/above that peak; or a clean breakout at the highs."""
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
            if 0.04 <= pullback <= 0.32 and cur >= peak * 0.93 and recovery >= 0.05:
                return True, _clamp(recovery, 0.0, 0.6)
        # breakout: at/near highs with the reserve still climbing
        ago = self.reserve_ago(self.last_slot, 140)
        if cur >= peak * 0.995 and ago > 0 and cur >= ago * 1.18:
            return True, 0.25
        return False, 0.0


class Position:
    __slots__ = ("mint", "entry_slot", "peak_price", "peak_reserve",
                 "adds", "last_add_slot", "banked", "door_banked",
                 "bought_lamports", "quota", "quota_timeout")

    def __init__(self, mint, slot):
        self.mint = mint
        self.entry_slot = slot
        self.peak_price = 0.0
        self.peak_reserve = 0
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.banked = 0          # ladder stages already taken
        self.door_banked = False
        self.bought_lamports = 0
        self.quota = False       # small fast round-trip probe
        self.quota_timeout = 400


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
        self.last_normal_probe = -10 ** 9
        self.last_quota_probe = -10 ** 9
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
        elif side == "sell":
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
        bps = min(self.max_order_bps, 100)
        return int(m.real_reserve * bps / 10_000 * 0.84)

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
        urgency = self._urgency(prog)
        slots_full = len(self.account_pos) >= self.max_positions

        # ---- exits first ----
        for name in sorted(self.account_pos):
            if len(orders) >= self.max_orders:
                break
            tokens, cost = self.account_pos[name]
            m = self.mints.get(name)
            pos = self.positions.get(name) or Position(name, slot)
            price = m.price if m else 0.0
            mark = tokens * price * 0.9875 if price > 0 else 0.0
            pnl = mark / cost - 1.0 if cost > 0 and mark > 0 else 0.0
            if price > pos.peak_price:
                pos.peak_price = price
            if m and m.real_reserve > pos.peak_reserve:
                pos.peak_reserve = m.real_reserve
            if self._has_pending(name, "sell"):
                continue
            sell_frac = 0.0
            if flatten or (m and m.complete):
                sell_frac = 1.0
            elif pos.quota and (pnl >= 0.10 or pnl <= -0.09
                                or slot - pos.entry_slot >= pos.quota_timeout):
                sell_frac = 1.0                     # quota probe: fast RT
            elif (slots_full and urgency >= 1
                  and slot - pos.entry_slot > 900 and pnl < 0.15):
                sell_frac = 1.0                     # rotate stale slot out
            elif m and m.real_reserve >= 81 * LAMPORTS:
                sell_frac = 1.0
            elif m and m.real_reserve >= 76 * LAMPORTS and not pos.door_banked:
                sell_frac = 0.5
                pos.door_banked = True
            elif cost > 0 and mark > 0 and pnl <= -0.13:
                sell_frac = 1.0
            elif (m and pos.peak_reserve > 0
                  and m.real_reserve < pos.peak_reserve * 0.88
                  and pnl < 0.8):
                sell_frac = 1.0                     # reclaim failed
            elif m and slot - m.creator_sold_slot <= 30 \
                    and m.creator_sold_sol >= 300_000_000 and pnl < 0.8:
                sell_frac = 1.0                     # creator heading out
            elif m and self._flow_flip(m, slot) and pnl < 0.35:
                sell_frac = 1.0
            elif pos.peak_price > 0 and price > 0 and pnl >= 0.35 \
                    and price <= pos.peak_price * 0.74:
                sell_frac = 1.0                     # trailing let-run stop
            elif slot - pos.entry_slot > (2_600 if urgency >= 1 else 6_000) \
                    and pnl < 0.35:
                sell_frac = 1.0                     # ordinary age cap
            elif slot - pos.entry_slot > (1_400 if urgency >= 1 else 3_000) \
                    and pnl < 0.12 and m and self._flow_weak(m, slot):
                sell_frac = 1.0                     # recycle dead slot
            elif slot - pos.entry_slot > (1_800 if urgency >= 1 else 3_600) \
                    and pnl < 0.05:
                sell_frac = 1.0                     # flat too long
            else:
                # bank small slices, keep the runner alive
                ladder = ((0.80, 0.15), (1.80, 0.20), (3.60, 0.25))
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

        if stop_buys or flatten or dd > 0.28:
            return orders[:self.max_orders]

        size_scale = 0.5 if dd > 0.15 else 1.0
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
            if pos.adds >= 8 or slot - pos.last_add_slot < 10:
                continue
            if self._has_pending(name, "buy") or self._has_pending(name, "sell"):
                continue
            price = m.price
            if price <= 0:
                continue
            mark = tokens * price * 0.9875
            pnl = mark / cost - 1.0
            if urgency >= 2 and pnl < 0.5:
                continue      # behind pace: cash goes to fresh mints
            buy_flow, sell_flow, _ = m.flow(slot, 240)
            # earned adds: clearly green, or mildly green with surging flow
            if pnl < 0.12 and not (pnl >= 0.04 and buy_flow > sell_flow * 2.2):
                continue
            if buy_flow < sell_flow * 1.2:
                continue
            exposure_cap = eq * (0.55 if pnl >= 0.5 else 0.35)
            if mark >= exposure_cap:
                continue
            cap = self.order_cap(m)
            want = int(min(cap, eq * 0.14 * size_scale,
                           exposure_cap - mark, self.cash * 0.45))
            if want >= max(MIN_RT_LAMPORTS, 40_000_000):
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)

        # ---- new probes: normal momentum + quota breadth ----
        # Scan every slot while behind pace, every 2nd slot otherwise.
        if open_count >= self.max_positions:
            return orders[:self.max_orders]
        if urgency == 0 and slot % 2 != 0:
            return orders[:self.max_orders]
        tier = urgency

        def place_quota():
            nonlocal open_count
            if slot - self.last_quota_probe < (5 if urgency >= 3 else 20):
                return
            qcands = []
            for name in sorted(self.mints):
                if (name in self.account_pos or name in self.bought_mints
                        or self._has_pending(name, "buy")):
                    continue
                m0 = self.mints[name]
                if slot - m0.last_slot > 60 or len(m0.buyers) < 6:
                    continue
                score = self._quota_score(m0, slot)
                if score is not None:
                    qcands.append((score, name))
            qcands.sort(key=lambda x: (-x[0], x[1]))
            size = (0.0, 0.03, 0.05, 0.08)[urgency] * LAMPORTS
            size = max(0.03 * LAMPORTS, size * size_scale)
            for _score, name in qcands:
                if len(orders) >= self.max_orders:
                    break
                if open_count >= self.max_positions:
                    break
                m = self.mints[name]
                want = int(min(self.order_cap(m), size, self.cash * 0.20))
                if want < 25_000_000:
                    continue
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)
                self.quota_pending[name] = (400, 400, 320, 240)[urgency]
                self.last_quota_probe = slot
                open_count += 1
                if urgency < 3:
                    break       # one quota probe per scan unless desperate

        def place_normal():
            nonlocal open_count
            if slot - self.last_normal_probe < (20 if urgency >= 1 else 45):
                return
            cands = []
            for name in sorted(self.mints):
                if name in self.account_pos or self._has_pending(name, "buy"):
                    continue
                m0 = self.mints[name]
                if slot - m0.last_slot > 120 or len(m0.buyers) < 6:
                    continue
                score = self._entry_score(m0, slot, tier,
                                          strict=len(self.rt_mints) >= 28)
                if score is None:
                    continue
                # breadth first while behind pace: fresh mints win ties
                if name not in self.bought_mints:
                    score += 0.05 + 0.20 * urgency
                elif name in self.rt_mints:
                    score -= 0.10 + 0.15 * urgency
                cands.append((score, name))
            cands.sort(key=lambda x: (-x[0], x[1]))
            placed = 0
            for score, name in cands:
                if len(orders) >= self.max_orders or placed >= 2:
                    break
                if open_count >= self.max_positions:
                    break
                m = self.mints[name]
                cap = self.order_cap(m)
                target = _clamp(eq * 0.14, 0.70 * LAMPORTS, 1.60 * LAMPORTS)
                target *= (0.75 + 0.45 * _clamp(score, 0.0, 1.0)) * size_scale
                target *= (1.0, 0.85, 0.70, 0.55)[tier]
                want = int(min(cap, target, self.cash * 0.35))
                if want < max(MIN_RT_LAMPORTS, 30_000_000):
                    continue
                cid = self.next_id()
                orders.append({"side": "buy", "client_id": cid, "mint": name,
                               "quote_lamports": str(want),
                               "max_slippage_bps": 1800})
                self.pending[cid] = (name, "buy", slot, want)
                self.last_normal_probe = slot
                open_count += 1
                placed += 1

        if urgency >= 2:
            place_quota()       # breadth cycles fast; normal fills rest
            place_normal()
            if open_count < self.max_positions:
                place_quota()
        elif urgency == 1:
            place_normal()
            if open_count < self.max_positions:
                place_quota()
        else:
            place_normal()
        return orders[:self.max_orders]

    def _urgency(self, prog):
        """Graded pace pressure: completed RTs (+ held fresh mints at
        0.75, they bank on exit) vs a front-loaded curve to 32 RTs."""
        held_fresh = sum(1 for n in self.account_pos
                         if n in self.bought_mints and n not in self.rt_mints)
        pending_fresh = sum(1 for v in self.pending.values()
                            if v[1] == "buy" and v[0] not in self.bought_mints
                            and v[0] not in self.account_pos)
        effective = len(self.rt_mints) + 0.75 * (held_fresh + pending_fresh)
        expected = 32.0 * (prog ** 0.92) if prog > 0 else 0.0
        deficit = expected - effective
        if deficit > 6.0 or (prog > 0.80 and effective < 24) \
                or (prog > 0.65 and effective < 16):
            return 3
        if deficit > 3.0 or (prog > 0.55 and effective < 13):
            return 2
        if deficit > 1.2:
            return 1
        return 0

    def _quota_score(self, m, slot):
        """Loose-but-sane gate for a tiny fast round-trip probe on the
        most active fresh mint: buyers>=6, top<=35%, reserve 6-85."""
        if m.complete or m.real_reserve <= 0 or m.price <= 0:
            return None
        reserve_sol = m.real_reserve / LAMPORTS
        if not (6.0 <= reserve_sol <= 85.0):
            return None
        if slot - m.last_slot > 60:
            return None
        buyers = len(m.buyers)
        if buyers < 6 or m.total_buy <= 0:
            return None
        top_share = m.max_buy / m.total_buy if m.buyers else 1.0
        if top_share > 0.35 or m.creator_buy / m.total_buy > 0.22:
            return None
        if slot - m.creator_sold_slot <= 240 and m.creator_sold_sol >= 200_000_000:
            return None
        buy_flow, sell_flow, _ = m.flow(slot, 240)
        if buy_flow < 0.25 * LAMPORTS:
            return None
        if buy_flow / max(sell_flow, 1) < 0.85:
            return None
        return (buy_flow / LAMPORTS + 0.05 * buyers
                - 2.0 * top_share
                + 0.5 * _clamp(buy_flow / max(sell_flow, 1), 0.0, 3.0))

    def _flow_flip(self, m, slot):
        buy, sell, _ = m.flow(slot, 120)
        return sell > LAMPORTS and sell > buy * 1.8

    def _flow_weak(self, m, slot):
        buy, sell, _ = m.flow(slot, 240)
        return buy < sell * 1.1 or buy < LAMPORTS // 2

    def _entry_score(self, m, slot, tier, strict=False):
        # strict: quota already banked (>=28 RT) -> original tight gate
        if strict:
            tier = 0
        if m.complete or m.real_reserve <= 0 or m.price <= 0:
            return None
        reserve_sol = m.real_reserve / LAMPORTS
        lo, hi = ((10, 74), (7, 80), (6, 83), (6, 85))[tier] \
            if strict else ((8, 78), (7, 80), (6, 83), (6, 85))[tier]
        if not (lo <= reserve_sol <= hi):
            return None
        if slot - m.last_slot > 120:
            return None
        # (buyers, top, creator, flow, ratio, vwap, momentum-ratio)
        gate = (14, 0.24, 0.12, 1.2, 1.45, 0.99, 2.4) if strict else (
            (10, 0.28, 0.16, 0.8, 1.25, 0.97, 1.9),
            (8, 0.31, 0.18, 0.6, 1.15, 0.95, 1.6),
            (7, 0.35, 0.20, 0.4, 1.00, 0.92, 1.3),
            (6, 0.35, 0.22, 0.25, 0.85, 0.88, 1.0))[tier]
        buyers = len(m.buyers)
        if buyers < gate[0] or m.total_buy <= 0:
            return None
        top_share = m.max_buy / m.total_buy if m.buyers else 1.0
        creator_share = m.creator_buy / m.total_buy
        if top_share > gate[1] or creator_share > gate[2]:
            return None
        if slot - m.creator_sold_slot <= 240 and m.creator_sold_sol >= 200_000_000:
            return None
        buy_flow, sell_flow, buy_tokens = m.flow(slot, 240)
        if buy_flow < gate[3] * LAMPORTS:
            return None
        ratio = buy_flow / max(sell_flow, 1)
        if ratio < gate[4]:
            return None
        # price at/above the flow's own buy VWAP: buyers are in profit
        if buy_tokens > 0:
            vwap = buy_flow / buy_tokens
            if m.price < vwap * gate[5]:
                return None
        ok, strength = m.reclaim()
        if not ok:
            # strong fresh momentum may substitute for a reclaim
            ago = m.reserve_ago(slot, 200)
            momentum = ago > 0 and m.real_reserve >= ago * (1.35 if strict else 1.25)
            if not (momentum and ratio >= gate[6]):
                return None
            strength = 0.15
        age = slot - m.first_slot
        if age < 40 and tier == 0:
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
