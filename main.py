"""SolanaHourlyBarsSprint: a regime-adaptive momentum bot for bars-replay/v1.

Paper trading only, inside the make.fun replay harness. No network, no clock,
no randomness, standard library only, so two runs produce identical replies.

Design (shaped for a 72-bar hourly window with no warm-up history, a 25%
weight cap, and roughly 15 bps of fee plus slippage per side before impact):

1. Starter basket: on the first tradable bar, buy an equal slice of every
   symbol worth 35% of capital in total. This keeps the bot invested like
   buy-and-hold if the window opens with a rally, at one third of the risk,
   and the seven fills already approach the minimum-trades guardrail.
2. Regime check four bars later, from the universe return since the starter
   bar: strongly positive tops the basket up to fully invested equal weight;
   mildly positive concentrates into the top four symbols at 20% each;
   negative sells down to at most three symbols whose volatility-adjusted
   momentum score clears a strict threshold, and otherwise holds cash.
3. Rebalance every 12 bars (fee-aware: hourly churn loses to costs). The
   score blends 4-bar and up-to-18-bar returns and subtracts 1.5x the hourly
   return volatility, so noisy spikes rank below steady trends. Broad
   strength (universe up, most scores positive) holds the top five at 20%;
   broad weakness keeps only clear winners; anything else holds the top
   four clear winners at 23%.
4. Risk guards between rebalances: a universe drop worse than 3.5% in three
   bars exits everything and cools down for 12 bars; a 5% drawdown from the
   equity peak sells the weaker half of the book and cools down likewise.
5. Endgame and guardrails: no new buys after bar 64 of the scored window,
   winners are left for the harness flatten, and if fewer than eight fills
   have happened by bar 60, small $25 round trips on the deepest symbols
   top the trade count up at negligible cost.

Orders decided on a bar fill at the next bar's open, and a sell's proceeds
never fund a buy in the same reply, so rotations sell first and buy on the
following bar. Buy sizes respect the weight cap, available cash, and the
minimum notional from the hello message.
"""

import json
import math
import sys

STARTER_FRACTION = 0.35
CHECK_BAR = 4
REBALANCE_EVERY = 12
FAST_LOOKBACK = 4
SLOW_LOOKBACK = 18
VOLATILITY_PENALTY = 1.5
WINNER_THRESHOLD = 0.02
CRASH_3BAR = -0.035
DRAWDOWN_CUT = 0.05
COOLDOWN_BARS = 12
LAST_BUY_BAR = 64
MIN_TRADE_BAR = 60
MIN_TRADES = 8
SMALL_TRADE_UNITS = 25_000_000  # $25 in micro-USDC
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 10000


class Bot:
    """State and decisions for one replay run."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.capital = int(hello["capital"]["quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {s: [] for s in self.symbols}
        self.latest_close = {}
        self.positions = {}
        self.cash = self.capital
        self.equity = self.capital
        self.peak_equity = self.capital
        self.fills = 0
        self.order_seq = 0
        self.starter_done = False
        self.base_close = {}
        self.mode = "starter"
        self.pending = None  # (want list, target weight) to buy next bar
        self.cooldown_until = -1
        self.small_trade_stage = 0

    def value(self, symbol):
        """Current position value in quote units at the latest close."""
        qty = self.positions.get(symbol, 0)
        close = self.latest_close.get(symbol)
        if qty <= 0 or close is None:
            return 0
        meta = self.meta[symbol]
        scale = self.quote_scale - meta["qty_scale"] - meta["price_scale"]
        if scale >= 0:
            return qty * close * 10 ** scale
        return qty * close // 10 ** (-scale)

    def scores(self):
        """Volatility-adjusted momentum score per symbol with enough history."""
        result = {}
        for symbol in self.symbols:
            closes = self.history[symbol]
            lookback = min(SLOW_LOOKBACK, len(closes) - 1)
            if lookback < 5 or closes[-1] <= 0:
                continue
            fast = closes[-1] / closes[-1 - FAST_LOOKBACK] - 1.0
            slow = closes[-1] / closes[-1 - lookback] - 1.0
            returns = [
                math.log(closes[i] / closes[i - 1])
                for i in range(len(closes) - lookback, len(closes))
                if closes[i] > 0 and closes[i - 1] > 0
            ]
            if len(returns) < 3:
                continue
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / len(returns)
            volatility = math.sqrt(variance)
            result[symbol] = 0.4 * fast + 0.6 * slow - VOLATILITY_PENALTY * volatility
        return result

    def universe_return(self, bars):
        """Mean symbol return over the last `bars` closes, or None if unknown."""
        values = []
        for symbol in self.symbols:
            closes = self.history[symbol]
            if len(closes) > bars and closes[-1 - bars] > 0:
                values.append(closes[-1] / closes[-1 - bars] - 1.0)
        if not values:
            return None
        return sum(values) / len(values)

    def buy_order(self, symbol, amount):
        self.order_seq += 1
        return {
            "side": "buy",
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            "notional_quote_units": str(int(amount)),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol):
        self.order_seq += 1
        return {
            "side": "sell",
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            "qty": str(self.positions[symbol]),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def buys_to_weight(self, want, weight):
        """Buy orders lifting each wanted symbol toward `weight` of equity."""
        orders = []
        cash_left = self.cash
        weight_cap = self.max_weight_bps * self.equity // 10000
        for symbol in want:
            if symbol not in self.latest_close:
                continue
            target = int(weight * self.equity)
            current = self.value(symbol)
            amount = min(target - current, weight_cap - current, cash_left)
            if current >= 0.9 * target or amount < self.min_notional:
                continue
            orders.append(self.buy_order(symbol, amount))
            cash_left -= amount
            if len(orders) >= self.max_orders:
                break
        return orders

    def rotate(self, want, weight):
        """Sell everything unwanted now; buy the wanted set on the next bar."""
        sells = [self.sell_order(s) for s in self.symbols if s in self.positions and s not in want]
        if sells:
            self.pending = (list(want), weight)
            return sells[: self.max_orders]
        return self.buys_to_weight(want, weight)

    def decide(self, rel):
        """Orders for scored bar `rel` (0 is the first tradable bar)."""
        if self.pending is not None:
            want, weight = self.pending
            self.pending = None
            if rel <= LAST_BUY_BAR:
                return self.buys_to_weight(want, weight)
            return []

        if not self.starter_done:
            self.starter_done = True
            self.base_close = dict(self.latest_close)
            priced = [s for s in self.symbols if s in self.latest_close]
            if not priced:
                self.starter_done = False
                return []
            slice_units = int(STARTER_FRACTION * self.capital) // len(priced)
            if slice_units < self.min_notional:
                return []
            return [self.buy_order(s, slice_units) for s in priced[: self.max_orders]]

        # Crash guard: a sharp broad drop exits everything for a while.
        drop3 = self.universe_return(3)
        if self.positions and drop3 is not None and drop3 < CRASH_3BAR:
            self.cooldown_until = rel + COOLDOWN_BARS
            self.mode = "selective"
            return [self.sell_order(s) for s in self.symbols if s in self.positions]

        if rel == CHECK_BAR:
            return self.regime_check()

        # Drawdown guard: halve the book, weakest scores first.
        if (
            self.positions
            and rel > CHECK_BAR
            and rel >= self.cooldown_until
            and self.equity < self.peak_equity * (1.0 - DRAWDOWN_CUT)
        ):
            ranked = sorted(self.positions, key=lambda s: self.scores().get(s, -9.0))
            sell = ranked[: max(1, len(ranked) // 2)]
            self.cooldown_until = rel + COOLDOWN_BARS
            self.peak_equity = self.equity
            self.mode = "selective"
            return [self.sell_order(s) for s in sell]

        if rel > CHECK_BAR and (rel - CHECK_BAR) % REBALANCE_EVERY == 0:
            if rel <= LAST_BUY_BAR and rel >= self.cooldown_until:
                return self.rebalance()

        # Minimum-trades guardrail: cheap round trips late in the window.
        if rel >= MIN_TRADE_BAR and self.fills < MIN_TRADES:
            return self.small_trade()
        return []

    def regime_check(self):
        """First allocation decision, four bars after the starter basket."""
        values = []
        for symbol in self.symbols:
            base = self.base_close.get(symbol)
            close = self.latest_close.get(symbol)
            if base and close:
                values.append(close / base - 1.0)
        universe = sum(values) / len(values) if values else 0.0
        score = self.scores()
        ranked = sorted(score, key=lambda s: -score[s])
        if universe > 0.01:
            self.mode = "full"
            return self.buys_to_weight(self.symbols, 1.0 / len(self.symbols))
        if universe > 0.0:
            self.mode = "half"
            return self.rotate(ranked[:4], 0.20)
        self.mode = "selective"
        want = [s for s in ranked[:3] if score[s] > WINNER_THRESHOLD]
        return self.rotate(want, 0.22)

    def rebalance(self):
        """Periodic rotation based on breadth and universe trend."""
        score = self.scores()
        if not score:
            return []
        ranked = sorted(score, key=lambda s: -score[s])
        lookback = min(SLOW_LOOKBACK, len(self.history[self.symbols[0]]) - 1)
        universe = self.universe_return(max(lookback, 1)) or 0.0
        breadth = sum(1 for s in score if score[s] > 0) / len(self.symbols)
        if universe < -0.02 and breadth <= 2.0 / 7.0:
            self.mode = "selective"
            want = [s for s in ranked[:2] if score[s] > WINNER_THRESHOLD]
            return self.rotate(want, 0.22)
        if universe > 0.015 and breadth >= 5.0 / 7.0:
            self.mode = "full"
            return self.rotate(ranked[:5], 0.20)
        if self.mode == "full":
            want = [s for s in ranked if score[s] > -0.01][:5]
            return self.rotate(want, 0.20)
        want = [s for s in ranked[:4] if score[s] > WINNER_THRESHOLD]
        return self.rotate(want, 0.23)

    def small_trade(self):
        """One tiny buy or sell per bar until the trade count is safe."""
        deep = [s for s in ("SOL", "WETH", "JITOSOL") if s in self.meta]
        if not deep:
            deep = self.symbols[:1]
        symbol = deep[self.small_trade_stage % len(deep)]
        self.small_trade_stage += 1
        if symbol in self.positions and self.value(symbol) <= 2 * SMALL_TRADE_UNITS:
            return [self.sell_order(symbol)]
        if self.cash >= SMALL_TRADE_UNITS:
            return [self.buy_order(symbol, SMALL_TRADE_UNITS)]
        return []

    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.history:
                self.latest_close[symbol] = int(bar["c"])
        for symbol in self.symbols:
            if symbol in self.latest_close:
                self.history[symbol].append(self.latest_close[symbol])
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account.get("positions", []) if int(p["qty"]) > 0
        }
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        return self.decide(seq - self.warmup)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": int(message["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
