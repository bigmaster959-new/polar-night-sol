"""Polar Night SOL Hourly Sprint bot.

Original strategy, written for this competition: a long-only hourly
rotation over the seven Solana symbols.  The idea is deliberately
boring, because the final window is only three days of hourly bars
and the bar to clear is buy-and-hold:

* From the first bar, hold the whole seven-symbol basket, weighted
  in inverse proportion to recent volatility and capped under the
  25% weight limit, so no rally is watched from cash and no single
  memecoin can dominate the book.
* Total exposure follows breadth: the share of symbols in an uptrend
  (positive 12h return, price above its 12h EMA) scales the book
  from mostly cash in a broad slide to nearly fully invested in a
  broad advance.  That is how a long-only bot beats buy-and-hold
  in a falling window instead of merely falling more slowly, while
  still tracking it when the window rises.
* Rebalancing back to target weights trims what ran and tops up
  what lagged, harvesting the chop between hourly bars instead of
  chasing it; a symbol in a genuine collapse (down hard over 24h
  and below trend) is dropped from the basket for a day.
* Positions carry a wide hard stop and trailing stop, checked every
  bar, purely as guardrails so one bad hourly candle cannot turn
  into a drawdown that breaks the 25% limit.
* Rebalancing ignores small drifts, to keep the 10bp fee plus
  slippage and pool impact from eating the edge.

The bot speaks agent-fun/bars-replay/v1 directly on stdin/stdout:
one JSON hello, then batches, one reply per batch echoing its seq.
It reads no clock, no environment and no randomness, so two runs on
the same bars produce byte-identical replies.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
OPEN_EXPOSURE = 0.75                  # invested share before trends form
MIN_HISTORY = 13                      # bars before breadth is measured
REBALANCE_EVERY = 12                  # bars between basket rebalances
WEIGHT_CAP = 0.245                    # stay just under the 25% cap
MIN_TRADE_FRAC = 0.04                 # ignore drifts under 4% of equity
EXPOSURE_STEP = 1.0                   # move straight to target exposure
FLOOR_EXPOSURE = 0.05                 # invested share when breadth is zero
FULL_EXPOSURE = 0.97                  # invested share when breadth is full
COLLAPSE_RET24 = -0.09                # drop a symbol down 9% in 24h ...
COOLDOWN_BARS = 24                    # ... and keep it out for a day
HARD_STOP = -0.08                     # guardrail exit, down 8% from cost
TRAIL_STOP = 0.07                     # guardrail exit, 7% below peak close
MAX_SLIPPAGE_BPS = 400                # bound on next-open move plus impact


class Bot:
    """State for one replay: price history, peaks, and the wire facts."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest = {}
        self.peaks = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.seq = -1
        self.next_id = 1
        self.opened = False
        self.cooldown_until = {}
        self.exposure = OPEN_EXPOSURE

    # -- accounting helpers ------------------------------------------------
    def price(self, symbol):
        """Latest close as a float in quote currency, or None."""
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        return int(bar["c"]) / 10 ** self.scale[symbol]["price_scale"]

    def held_value(self, symbol):
        """Current value of a position in quote units (integer)."""
        pos = self.positions.get(symbol)
        bar = self.latest.get(symbol)
        if pos is None or bar is None:
            return 0
        meta = self.scale[symbol]
        return (pos["qty"] * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def order_id(self):
        cid = "p%d" % self.next_id
        self.next_id += 1
        return cid

    def buy(self, symbol, notional):
        return {"side": "buy", "client_id": self.order_id(),
                "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell(self, symbol, qty):
        return {"side": "sell", "client_id": self.order_id(),
                "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- signal pieces -------------------------------------------------------
    def log_return(self, symbol, hours):
        closes = self.closes[symbol]
        if len(closes) <= hours or closes[-1 - hours] <= 0:
            return None
        return math.log(closes[-1] / closes[-1 - hours])

    def hourly_vol(self, symbol, window=24):
        closes = self.closes[symbol][-(window + 1):]
        if len(closes) < 4:
            return 0.01
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(1, len(closes)) if closes[i - 1] > 0]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def ema(self, symbol, span=12):
        closes = self.closes[symbol]
        if not closes:
            return None
        k = 2.0 / (span + 1)
        value = closes[0]
        for close in closes[1:]:
            value = close * k + value * (1.0 - k)
        return value

    def trending_up(self, symbol):
        """True when the 12h return is positive and price beats its EMA."""
        ret12 = self.log_return(symbol, 12)
        trend = self.ema(symbol)
        closes = self.closes[symbol]
        if ret12 is None or trend is None or not closes:
            return False
        return ret12 > 0 and closes[-1] > trend

    def collapsed(self, symbol):
        """True for a symbol in a genuine 24h collapse below trend."""
        ret24 = self.log_return(symbol, 24)
        trend = self.ema(symbol)
        closes = self.closes[symbol]
        if ret24 is None or trend is None or not closes:
            return False
        return ret24 <= COLLAPSE_RET24 and closes[-1] < trend

    # -- decisions ------------------------------------------------------------
    def stop_orders(self):
        """Exits for positions that broke a stop; also refresh peaks."""
        orders = []
        stopped = set()
        for symbol, pos in sorted(self.positions.items()):
            price = self.price(symbol)
            if price is None or pos["qty"] <= 0:
                continue
            peak = max(self.peaks.get(symbol, price), price)
            self.peaks[symbol] = peak
            cost = pos["cost"]
            value = self.held_value(symbol)
            pnl = (value - cost) / cost if cost > 0 else 0.0
            if pnl <= HARD_STOP or price <= peak * (1.0 - TRAIL_STOP):
                orders.append(self.sell(symbol, pos["qty"]))
                stopped.add(symbol)
                self.peaks.pop(symbol, None)
                self.cooldown_until[symbol] = self.seq + COOLDOWN_BARS
        return orders, stopped

    def target_weights(self):
        """Basket weights: inverse-volatility, scaled by breadth."""
        members = []
        for symbol in self.symbols:
            if symbol not in self.latest:
                continue
            if self.collapsed(symbol):
                self.cooldown_until[symbol] = self.seq + COOLDOWN_BARS
            if self.seq < self.cooldown_until.get(symbol, -1):
                continue
            members.append(symbol)
        if not members:
            return {}
        breadth = (sum(1 for s in self.symbols if self.trending_up(s))
                   / max(len(self.symbols), 1))
        wanted = FLOOR_EXPOSURE + (FULL_EXPOSURE - FLOOR_EXPOSURE) * breadth
        # Rebalances are twelve bars apart, so breadth has time to
        # mean something; exposure moves to the wanted level at once
        # rather than trailing a slide for another half day.
        self.exposure += EXPOSURE_STEP * (wanted - self.exposure)
        exposure = self.exposure
        inverse_vol = {symbol: 1.0 / self.hourly_vol(symbol)
                       for symbol in members}
        total = sum(inverse_vol.values())
        return {symbol: min(exposure * inverse_vol[symbol] / total,
                            WEIGHT_CAP)
                for symbol in members}

    def rebalance_orders(self, stopped):
        weights = self.target_weights()
        orders = []
        # Sells first in the list; their proceeds still cannot fund a
        # buy in the same reply, so buys are sized against cash only.
        for symbol, pos in sorted(self.positions.items()):
            if symbol in stopped or pos["qty"] <= 0:
                continue
            target = weights.get(symbol, 0.0) * self.equity
            value = self.held_value(symbol)
            excess = value - target
            if excess > MIN_TRADE_FRAC * self.equity and value > 0:
                if target <= 0:
                    qty = pos["qty"]
                    self.peaks.pop(symbol, None)
                    self.cooldown_until[symbol] = self.seq + COOLDOWN_BARS
                else:
                    qty = int(pos["qty"] * excess / value)
                if qty > 0:
                    orders.append(self.sell(symbol, qty))
        cash = self.cash
        for symbol in sorted(weights, key=lambda s: -weights[s]):
            if symbol in stopped:
                continue
            target = weights[symbol] * self.equity
            shortfall = target - self.held_value(symbol)
            spend = min(shortfall, cash)
            if spend > MIN_TRADE_FRAC * self.equity:
                orders.append(self.buy(symbol, int(spend)))
                cash -= int(spend)
        return orders

    def opening_orders(self):
        """First basket: equal slices at the opening exposure."""
        members = [s for s in self.symbols if s in self.latest]
        if not members:
            return []
        orders = []
        cash = self.cash
        slice_value = min(OPEN_EXPOSURE / len(members), WEIGHT_CAP)
        slice_value *= self.equity
        for symbol in members:
            spend = min(slice_value, cash)
            if spend > 0:
                orders.append(self.buy(symbol, int(spend)))
                cash -= int(spend)
        return orders

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            self.latest[symbol] = bar
            price = self.price(symbol)
            if price is not None and price > 0:
                self.closes.setdefault(symbol, []).append(price)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]),
                          "cost": int(p["cost_quote_units"])}
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in list(self.peaks):
            if symbol not in self.positions:
                del self.peaks[symbol]
        if self.seq < self.warmup:
            return []
        orders, stopped = self.stop_orders()
        history = max((len(v) for v in self.closes.values()), default=0)
        if not self.opened and not self.positions:
            self.opened = True
            orders.extend(self.opening_orders())
        elif history >= MIN_HISTORY and self.seq % REBALANCE_EVERY == 0:
            orders.extend(self.rebalance_orders(stopped))
        return orders[:16]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
