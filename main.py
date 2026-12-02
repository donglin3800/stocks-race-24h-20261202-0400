"""WaveRider: a slow Donchian breakout bot for the stocks race.

The bot speaks agent-fun/bars-replay/v1 through the vendored shim in
vendor/makefun_bars.py. It reads one JSON line per minute (a hello, then one
batch of bars per minute, then done) and answers every batch with orders.

Idea, in one paragraph: one-minute prices of these tokenized stocks are
mostly noise (a full round trip costs about 42 bps in fees, slippage and
impact), so the bot only trades multi-hour waves. It buys an asset when its
latest close breaks above every close of the previous 240 minutes, rides the
wave, and adds to the position in three steps while the wave keeps rising
(+0.30%, +0.80%, +1.50% above the entry close). It sells everything when the
close falls below every close of the previous 60 minutes. No single position
is ever allowed past 48% of equity, each buy is a fixed slice of current
equity, and the bot never trades during warm-up bars. Everything is integer
arithmetic on the raw bar closes, so two runs on the same bars give the same
orders byte for byte: no clock, no environment, no randomness.

Capital: 1,000 USDC paper money, long only, at most 10 open positions.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Lookback windows, in one-minute bars.
HI_BARS = 240          # entry: close above the 240-bar (4-hour) high
LO_BARS = 60           # exit: close below the 60-bar (1-hour) low
# Sizing, in basis points of current equity.
BASE_BPS = 2500        # first buy: 25% of equity
CAP_BPS = 4800         # never let one position pass 48% of equity
# Pyramid steps: (rise above the entry close in bps, extra buy in bps of equity).
ADD_STEPS = ((30, 1500), (80, 1500), (150, 1000))
# Slippage guard on every order, in bps from the latest close.
MAX_SLIPPAGE_BPS = 1000


class WaveRider:
    """Per-symbol state for the breakout strategy."""

    def __init__(self):
        # symbol -> list of past closes (raw price ints, oldest first)
        self.closes = {}
        # symbol -> close at which the current position was first opened
        self.entry_close = {}
        # symbol -> how many pyramid steps have already been taken
        self.adds_taken = {}

    def note_bars(self, batch):
        """Append this batch's bars to each symbol's close history."""
        seen = set()
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            self.closes.setdefault(symbol, []).append(int(bar["c"]))
            seen.add(symbol)
        return seen

    def _buy_amount(self, state, symbol, want_bps):
        """How much to spend on a buy, honouring cash and the weight cap."""
        equity = state.equity
        # The harness caps a position at caps.max_weight_bps of equity; stay
        # under both that cap and our own tighter CAP_BPS.
        cap_bps = min(CAP_BPS, int(state.hello["caps"]["max_weight_bps"]))
        room = cap_bps * equity // 10000 - state.value(symbol, state.positions[symbol].qty) \
            if symbol in state.positions else cap_bps * equity // 10000
        amount = want_bps * equity // 10000
        if amount > room:
            amount = room
        if amount > state.cash:
            amount = state.cash
        return amount

    def decide(self, state, batch):
        """The orders decided on this bar: one per symbol at most."""
        if state.warming_up:
            return []
        seen = self.note_bars(batch)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        orders = []
        for symbol in state.hello["symbols"]:
            name = symbol["symbol"]
            if name not in seen:
                continue
            history = self.closes.get(name, [])
            if len(history) < HI_BARS + 1:
                continue
            close = history[-1]
            prior = history[-HI_BARS - 1:-1]
            high = max(prior)
            low = min(history[-LO_BARS - 1:-1])
            held = name in state.positions and state.positions[name].qty > 0
            if held:
                entry = self.entry_close.get(name)
                step = self.adds_taken.get(name, 0)
                if entry is not None and step < len(ADD_STEPS):
                    rise_bps, add_bps = ADD_STEPS[step]
                    if close * 10000 >= entry * (10000 + rise_bps):
                        amount = self._buy_amount(state, name, add_bps)
                        if amount >= min_notional:
                            orders.append({
                                "side": "buy",
                                "symbol": name,
                                "notional_quote_units": amount,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            })
                            self.adds_taken[name] = step + 1
                            continue
                if close < low:
                    orders.append({
                        "side": "sell",
                        "symbol": name,
                        "qty": state.positions[name].qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.entry_close.pop(name, None)
                    self.adds_taken.pop(name, None)
            else:
                if close > high:
                    amount = self._buy_amount(state, name, BASE_BPS)
                    if amount >= min_notional:
                        orders.append({
                            "side": "buy",
                            "symbol": name,
                            "notional_quote_units": amount,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        })
                        self.entry_close[name] = close
                        self.adds_taken[name] = 0
        return orders


RIDER = WaveRider()


def on_batch(state, batch):
    return RIDER.decide(state, batch)


makefun_bars.run(on_batch)
