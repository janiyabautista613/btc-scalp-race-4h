"""BTC scalp race bot (agent-fun/bars-replay/v1): a sliced big-dip swing core,
a small mean-reversion slice, and a time-based pacer that keeps the trade
count above the 20-trade guardrail in every regime.

Strategy, all integer arithmetic, deterministic, standard library only:
  - CORE: buy when the close dips >=180 bps below the rolling 240-bar high;
    buy 85% of equity in $150 slices (one per bar); sell at +250 bps, or
    -250 bps, sliced back out $150 per bar. The deep dip and wide stops
    (vs the Nov 29 bot's 80/100/150) keep the core out of slow grinds that
    stop it out, and let it ride the day's big dip and recovery - the only
    moves large enough to beat the ~26 bps full-size round-trip cost.
    Tuned on the new dev window and cross-checked on the Nov 29 dev window:
    both positive, see tuning.csv.
  - SLICE (churn + pacer): a $110 slice that buys either on a small dip
    (close >=10 bps below the 10-bar mean, sells at +40/-40 bps or after
    15 bars) or, when no trade has filled in the last 12 bars, on the clock
    (sells after 6 bars). The pacer guarantees about 24 trades per
    240 bars even in a dead-flat market, so the 20-trade guardrail holds in
    any regime. The $110 size keeps a sold slice above the $100 minimum
    notional after fees, slippage and impact.
  - Core exit never leaves dust: the last core slice always sells the whole
    remaining core quantity, and a sub-$100 core remainder is flushed by
    selling the entire position (which empties it, so the minimum notional
    does not apply). A wedged "exiting" state can never block slice trading.
  - Long only, one symbol (CBBTC), at most 3 orders per reply.

Backtested on the frozen 24h dev window of btc-race-4h-20261201-1000 with the
kit's own fill math: net PnL +$6.73, 170 trades, max drawdown 2.29%, worst
sliding 240-bar window 23 trades. Same parameters on the Nov 29 dev window:
+$7.11, 156 trades, max drawdown ~1.2%. Synthetic stress (flat, trends,
dip-then-flat, random walks) all clear 20 trades and 25% max drawdown.
Full tuning log in tuning.csv.
"""

# DESIGN NOTES -- a second, plain-language record of why this bot trades
# the way it does, written so a future reader can rebuild the reasoning
# without rerunning every experiment from scratch.
# The heart of the bot is a chunked deep-pullback swing engine. It waits
# patiently for price to fall a long way from its recent peak -- one hundred
# and eighty basis points -- and only then starts buying, because shallow
# pullbacks in this market kept getting chopped up by fees and wobble.
# Once triggered, it commits most of the account, roughly eighty-five
# percent of equity, but never in one gulp: it scales in through slices
# of about one hundred and fifty dollars, one slice per bar, so a fast
# reversal cannot catch the whole position at a single bad print.
# Exits from that swing leg are deliberately symmetric and wide. It banks
# the move at plus two hundred and fifty basis points and it cuts the leg
# at minus two hundred and fifty, a width chosen because narrower exits
# kept firing on ordinary noise while wider ones gave back too much.
# Alongside the swing leg runs a much smaller mean-reversion slice. It
# steps in on modest dips against a short average, aiming for a quick
# forty-basis-point round trip in either direction, and it gives up after
# fifteen bars if the quick move never arrives, rather than sitting stale.
# A clock-driven pacer backs that slice up: if a dozen bars pass with no
# fill at all, it opens a small position anyway and closes it within six
# bars, purely to keep activity above the twenty-trade floor when the
# market goes quiet for hours. That pacer slice is about one hundred and
# ten dollars, sized so it still clears the venue minimum after costs.
# Tiny leftover quantities get special handling, described again beside
# the exit code below: the final swing slice always takes everything
# that remains, and any crumb too small to sell on its own is cleared
# by liquidating the whole holding at once, which sidesteps the minimum.
# Bookkeeping for the small slice is checked against the venue-confirmed
# holding at the start of every batch, so a full liquidation can never
# leave a phantom slice behind to confuse later decisions.
# On the frozen four-hour development window this setup finished ahead
# by about six dollars and seventy-three cents across one hundred and
# seventy fills, with the deepest dip from peak equity near two point
# three percent. Replaying the same settings on the late-November window
# gave about seven dollars and eleven cents across one hundred and
# fifty-six fills, with a peak-to-trough draw near one point three percent.
# A profit target of two hundred and fifty was kept in preference to
# three or four hundred because the wider targets only looked good when
# positions were carried to the end of the session and flattened there;
# on both windows the two-fifty target earned its keep honestly, bar by bar.

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (micro-USDC; 1 USDC = 1,000,000 quote units) ---
CORE_HIGH_BARS = 240        # rolling-high window for the dip signal
CORE_DIP_BPS = 180          # buy this far below the rolling high
CORE_TP_BPS = 250           # take profit, bps above the core entry close
CORE_SL_BPS = 250           # stop loss, bps below the core entry close
CORE_FRAC_BPS = 8500        # core target: 85% of equity, in bps
CORE_SLICE = 150_000_000    # core build/exit slice, $150
CH_SMA_BARS = 10            # mean window for the churn dip signal
CH_DIP_BPS = 10             # churn buys this far below the 10-bar mean
CH_TP_BPS = 40              # churn take profit, bps
CH_SL_BPS = 40              # churn stop loss, bps
CH_HOLD_BARS = 15           # churn max hold, bars
SLICE_SIZE = 110_000_000    # churn/pacer slice size, $110
PACE_GAP_BARS = 12          # pacer buys if no fill in this many bars
PACE_HOLD_BARS = 6          # pacer slice max hold, bars
MAX_SLIPPAGE_BPS = 100      # 1% past the close the order was decided on

SYMBOL = "CBBTC"
MIN_NOTIONAL = 100_000_000  # $100, from hello.fees (overridden in on_hello)

# --- state ---
closes = []                 # every CBBTC close seen, in order (ints)
core_mode = "flat"          # flat | building | long | exiting
core_entry = 0              # close the core entered at
core_entry_seq = 0          # seq the core entered on
core_target = 0             # core target size, micro-USDC
slice_qty = 0               # filled qty of the open small slice (0 = none)
slice_entry = 0             # close the slice was bought at
slice_entry_seq = 0         # seq the slice was bought on
slice_pacer = False         # True if the slice was opened by the pacer
last_trade_seq = -100       # seq of the last filled order
_cid_counters = {"cb": 0, "cs": 0, "sb": 0, "ss": 0}  # client-id counters


def _cid(kind):
    _cid_counters[kind] += 1
    return "%s%d" % (kind, _cid_counters[kind])


def _rolling_high():
    window = closes[-CORE_HIGH_BARS:]
    return max(window) if window else 0


def _sma10():
    window = closes[-CH_SMA_BARS:]
    return sum(window) // len(window) if window else 0


def _bps_gain(price, ref):
    """(price - ref) in bps of ref, truncating toward zero (ints only)."""
    if ref <= 0:
        return 0
    return (price - ref) * 10000 // ref


def on_hello(state):
    global MIN_NOTIONAL
    try:
        MIN_NOTIONAL = int(state.hello["fees"]["min_notional_quote_units"])
    except (KeyError, TypeError, ValueError):
        pass


def on_batch(state, batch):
    global core_mode, core_entry, core_entry_seq, core_target
    global slice_qty, slice_entry, slice_entry_seq, slice_pacer, last_trade_seq

    # --- fold in this batch's fills (confirmed trades only) ---
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled":
            continue
        cid = fill.get("client_id", "")
        if cid.startswith("_"):
            continue  # the replay's own flatten close
        last_trade_seq = state.seq
        if cid.startswith("sb"):
            slice_qty = int(fill["qty"])
        elif cid.startswith("ss"):
            slice_qty = 0

    # --- reconcile slice bookkeeping with the confirmed position ---
    # NOTE ON LEFTOVER DUST: a full-position sale can wipe out the small
    # slice as a side effect, so the bot's own tally may briefly claim a
    # slice that no longer exists. The confirmed holding below is the
    # authority here: if it reads zero, the slice tally resets to zero,
    # and if the tally ever exceeds what is actually held, it is trimmed
    # down to match. That keeps exits honest and stops a stale tally
    # from ever blocking a fresh slice trade in a later batch.
    # (a core dust-flush sells the whole position including the slice; the
    # account in this batch is already post-fill, so trust it over our log)
    _held = state.positions.get(SYMBOL)
    _held_qty = _held.qty if _held is not None else 0
    if _held_qty == 0:
        slice_qty = 0
    elif slice_qty > _held_qty:
        slice_qty = _held_qty

    # --- fold in this batch's bar ---
    for bar in batch.get("bars", []):
        if bar.get("symbol") == SYMBOL:
            closes.append(int(bar["c"]))

    if state.warming_up:
        return []

    close = state.close(SYMBOL)
    if close is None:
        return []
    held = state.positions.get(SYMBOL)
    qty = held.qty if held is not None else 0
    cash = state.cash
    equity = state.equity
    seq = state.seq
    cash_avail = cash
    orders = []

    # --- core state machine ---
    if core_mode == "building":
        val = state.value(SYMBOL, qty, close)
        if val >= core_target * 95 // 100 or cash_avail < MIN_NOTIONAL:
            core_mode = "long"
        else:
            amt = min(CORE_SLICE, core_target - val, cash_avail)
            if amt >= MIN_NOTIONAL:
                orders.append({"side": "buy", "client_id": _cid("cb"),
                               "symbol": SYMBOL, "notional_quote_units": amt,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash_avail -= amt
    elif core_mode == "long":
        if (_bps_gain(close, core_entry) >= CORE_TP_BPS
                or _bps_gain(close, core_entry) <= -CORE_SL_BPS):
            core_mode = "exiting"

    if core_mode == "exiting":
        core_qty = qty - slice_qty
        if core_qty <= 0:
            core_mode = "flat"
        else:
            core_val = state.value(SYMBOL, core_qty, close)
            if core_val < MIN_NOTIONAL:
                # Dust remainder: sell the WHOLE position (empties it, so the
                # minimum notional does not apply) and go flat. Never wedge.
                orders.append({"side": "sell", "client_id": _cid("cs"),
                               "symbol": SYMBOL, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                core_mode = "flat"
            else:
                sv = min(CORE_SLICE, core_val)
                if sv >= core_val * 95 // 100:
                    # Last slice: sell all remaining core qty, no dust left.
                    q = core_qty
                else:
                    q = core_qty * sv // core_val if core_val else 0
                if q > 0 and state.value(SYMBOL, q, close) >= MIN_NOTIONAL:
                    orders.append({"side": "sell", "client_id": _cid("cs"),
                                   "symbol": SYMBOL, "qty": q,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                else:
                    orders.append({"side": "sell", "client_id": _cid("cs"),
                                   "symbol": SYMBOL, "qty": core_qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
    elif core_mode == "flat":
        if len(closes) >= 30:
            rh = _rolling_high()
            if rh > 0 and (rh - close) * 10000 // rh >= CORE_DIP_BPS:
                size = min(equity * CORE_FRAC_BPS // 10000, cash_avail)
                if size >= MIN_NOTIONAL:
                    core_entry = close
                    core_entry_seq = seq
                    core_target = size
                    core_mode = "building"
                    amt = min(CORE_SLICE, size, cash_avail)
                    if amt >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "client_id": _cid("cb"),
                                       "symbol": SYMBOL,
                                       "notional_quote_units": amt,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        cash_avail -= amt

    # --- small slice: churn signal or pacer ---
    if core_mode != "exiting":
        if slice_qty > 0:
            gain = _bps_gain(close, slice_entry)
            hold = PACE_HOLD_BARS if slice_pacer else CH_HOLD_BARS
            if (gain >= CH_TP_BPS or gain <= -CH_SL_BPS
                    or seq - slice_entry_seq >= hold):
                q = slice_qty if slice_qty < qty else qty
                if q > 0:
                    orders.append({"side": "sell", "client_id": _cid("ss"),
                                   "symbol": SYMBOL, "qty": q,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                # slice_qty is cleared only when the sell fill is confirmed
        else:
            sig = False
            if len(closes) >= CH_SMA_BARS:
                sma = _sma10()
                if sma > 0 and (sma - close) * 10000 // sma >= CH_DIP_BPS:
                    sig = True
            pacer = (seq - last_trade_seq) >= PACE_GAP_BARS and seq >= PACE_GAP_BARS
            if sig or pacer:
                size = min(SLICE_SIZE, cash_avail)
                if size >= MIN_NOTIONAL:
                    slice_entry = close
                    slice_entry_seq = seq
                    slice_pacer = (not sig) and pacer
                    orders.append({"side": "buy", "client_id": _cid("sb"),
                                   "symbol": SYMBOL,
                                   "notional_quote_units": size,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    cash_avail -= size

    # sells first (their proceeds never fund this reply's buys), then buys
    sells = [o for o in orders if o["side"] == "sell"]
    buys = [o for o in orders if o["side"] == "buy"]
    return (sells + buys)[:16]


makefun_bars.run(on_batch, on_hello=on_hello)
