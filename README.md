```
███████╗ ██████╗ ██████╗  ██████╗███████╗██████╗ ███████╗██╗      ██████╗ ██╗    ██╗
██╔════╝██╔═══██╗██╔══██╗██╔════╝██╔════╝██╔══██╗██╔════╝██║     ██╔═══██╗██║    ██║
█████╗  ██║   ██║██████╔╝██║     █████╗  ██║  ██║█████╗  ██║     ██║   ██║██║ █╗ ██║
██╔══╝  ██║   ██║██╔══██╗██║     ██╔══╝  ██║  ██║██╔══╝  ██║     ██║   ██║██║███╗██║
██║     ╚██████╔╝██║  ██║╚██████╗███████╗██████╔╝██║     ███████╗╚██████╔╝╚███╔███╔╝
╚═╝      ╚═════╝ ╚═╝  ╚═╝ ╚═════╝╚══════╝╚═════╝ ╚═╝     ╚══════╝ ╚═════╝  ╚══╝╚══╝
```

Terminal cockpit for Hyperliquid positioning intelligence: cohort rankings,
forward-looking positioning maps, and a mechanical flow engine (liquidation
cascades, stop sweeps, cross-margin contagion) — rendered as charts directly
in your terminal with [Textual](https://textual.textualize.io) + plotext.
Installed as the `hypertui` command (the package's original working name).

![Positioning Map](assets/positioning-map.png)

**What it is.** A read-first dashboard over the engine's on-disk output. It
never trades and never touches funds — it renders `ranker_output.json`,
`data/positioning/maps/*.json`, and `flow_output.json`, and (optionally) it
can trigger the engine itself to regenerate those files.

**Why it exists.** The engine's outputs are deep — dozens of metrics, a
positioning map per coin, cascade ladders, a contagion shock matrix — and
reading them as raw JSON doesn't surface what matters (where's the crowd
trapped, which way does a forced move want to go, what's about to breach).
The TUI turns that into five screens you scan in under a minute.

## Screenshots

| Rankings | Flow Engine |
|---|---|
| [![Rankings](assets/rankings.png)](assets/rankings.png) | [![Flow Engine](assets/flow-engine.png)](assets/flow-engine.png) |

`hypertui/engine/` is a **self-contained fork** of a larger Hyperliquid
research project's positioning engine: the full `positioning` package plus
its four dependencies (`hyperliquid`, `nansen`, `storage`, `config`). It talks
to HyperTracker, Nansen, and the Hyperliquid Info API directly — this repo
has everything it needs on its own.

## Install & run

```bash
git clone git@github.com:HodlHook/ForcedFlow.git
cd ForcedFlow
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
hypertui                     # finds ./data automatically
hypertui --data-dir /path/to/data
```

## API keys

ForcedFlow needs two API keys — it runs with either or both missing (metrics
from the missing source just come back null), but you'll get the full
picture with both:

| Provider | Get a key | Where ForcedFlow looks for it |
|---|---|---|
| **HyperTracker** | [app.coinmarketman.com/hypertracker/api](https://app.coinmarketman.com/hypertracker/api) — free tier is 100 requests/day | `hypertrackerAPI.md` in the repo root (first line = the key), or env var `HYPERTRACKER_API_KEY` |
| **Nansen** | [nansen.ai](https://nansen.ai) — requires a paid plan with API access | `nansenAPIkey.md` in the repo root (first line = the key), or env var `NANSEN_API_KEY` |

Create the two `.md` files yourself after cloning — they are **not** included
in this repo and are already listed in `.gitignore`, so a normal `git add .`
will never pick them up. Environment variables always take priority over the
files if both are set.

Use a wide terminal — the charts want roughly 140×40 or more; fullscreen is
best.

## Daily workflow

**When to run what:** the engine's outputs are snapshots, not live streams.
HyperTracker refreshes every 15–20 minutes, so there is no point polling
faster than that; the normal rhythm is once a day, plus a manual rerun after
a violent move.

1. **Once a day** (cron, or by hand): `forcedflow rank --candidates
   candidates.json` → `forcedflow flow` → `forcedflow backfill`. The first
   two are exactly what pressing `g` then `f` inside the TUI does — backfill
   still needs the CLI, since it grades *past* predictions rather than
   producing new ones to look at. `candidates.json` is a JSON list of
   symbols (or `{coin, side, score}` objects) — however you generate your
   daily candidate list, feed it in here.
2. **After a big BTC move (>2%)**: rerun the flow engine (`f` in the TUI, or
   `forcedflow flow` / `forcedflow watch` in the background) — cascade
   ladders and the contagion matrix are shock-sensitive and go stale fast
   when price actually moves.
3. **Any time**: open the TUI and press `r` to pull in whatever the latest
   files say — this is free, no network calls, safe to hit constantly.
4. **Periodically**: `forcedflow calibrate` to refresh the Calibration tab's
   forward-test report (needs `forcedflow backfill` to have run first, since
   that's what grades the raw predictions this report reads).

All six `forcedflow` subcommands (`rank`, `flow`, `map`, `backfill`,
`calibrate`, `watch`) accept `--data-dir`; run `forcedflow <command> --help`
for the rest.

## Global keys

Work from any tab:

| Key | Action |
|---|---|
| `1`–`5` | Jump to Rankings / Positioning Map / Flow Engine / Calibration / Engine (reference) |
| `r` | Reload all tabs from the files on disk — no network calls |
| `g` | Run the ranker live in the background (`positioning-rank`) — spends HyperTracker/Nansen budget |
| `f` | Run the flow engine live in the background (`positioning-flow`) — spends budget |
| `q` | Quit |

`g` and `f` run on a worker thread so the UI stays responsive; a notification
appears when each finishes and the screen auto-reloads. Both cost real API
budget (HyperTracker free tier is 100 requests/day), so don't mash them —
`r` is the free, repeatable action.

## Tab 1 — Rankings

**What:** every coin the upstream screener flagged today, ranked
cross-sectionally against the others by cohort positioning, smart-money flow,
liquidation fuel, funding crowding, and two entry-basis metrics (weak hands,
spot/perp divergence).

**When to use it:** first thing, every session — it's the entry point that
tells you which candidates are even worth opening a Positioning Map for.

**Why it matters:** a single metric in isolation (e.g. "retail is short") is
noise; the ranker's edge is combining metrics that individually give one leg
of a divergence trade and only mean something in combination — crowded
positioning + opposing smart money + stretched funding + fuel stacked against
the crowd is a much stronger signal than any one of those alone.

**How to read it:**
- **coin / direction** — long, short, or neutral (gray = no edge cleared the
  neutral band; don't trade neutral rows).
- **conviction /100** — a filled bar plus the number. A red `⛔regime` badge
  means BTC's fuel imbalance capped this coin's conviction — it scored higher
  before the market-wide regime check; select the row to see the pre-cap
  number.
- **coverage** — what fraction of the 8 metrics actually had data for this
  coin. Low coverage (e.g. 29%) means most of the score rests on whatever few
  metrics *did* resolve — trust it less than a 100%-coverage row with the
  same conviction.
- **top factor** — the single biggest driver of the score, shown inline so
  you don't have to click through every row.

**How to use it:** arrow up/down through rows. Selecting a row updates the
bottom-right panel with *all* its factor contributions (not just the top
one), the raw screener hint (the pattern scanner's own side + score, useful
for sanity-checking whether positioning agrees or disagrees with the
technical setup), and the pre-cap conviction if regime-capped. The
bottom-left panel is always the BTC/ETH regime snapshot — downside fuel
ratios, retail crowding, whether longs or shorts are capped market-wide, and
any carry-unwind triggers currently firing.

## Tab 2 — Positioning Map

**What:** a forward-looking chart for one coin — where the crowd is
positioned, where smart money is positioned, and where the mechanical fuel
sits. This is the closest thing the system has to "if price moves, here's
what happens."

**When to use it:** after Rankings points you at a coin, before deciding
where to enter or place a stop — the pain/defense lines are levels the market
actually cares about, not arbitrary technical levels.

**Why it matters:** a support/resistance level drawn from candles alone
doesn't tell you *why* it might hold or break. A defense line means real
capital (smart-money cohorts) is defending that price with open size; a pain
line means retail is underwater there and more likely to capitulate than
defend. Price crossing a pain line is often acceleration, not support.

**How to read it:**
- **Top chart** — 30 days of candles with four horizontal lines: smart-money
  long/short entry price ("defense" lines — where informed money is
  positioned and, having entered there, has a reason to defend) and retail
  long/short entry price ("pain" lines — where the crowd is positioned and
  underwater if price is on the wrong side), plus an amber line for the
  current mark price.
- **Bottom-left** — liquidation fuel by price level: red bars below mark
  (longs that get force-closed on a drop), green bars above (shorts that get
  force-closed on a rally). Tall bars are cascade fuel.
- **Bottom-right** — resting stop and take-profit orders by trigger price
  (red = sell stops, green = buy stops, blue = take-profits). This is
  distinct from liquidations — these are orders traders placed themselves.
- **Text panel below** — the sweep-asymmetry verdict (which side has more
  harvestable stop+liquidation fuel within ±3% — i.e. the path of least
  resistance if someone wanted to hunt stops), underwater share of retail
  longs/shorts, the nearest defended level, HLP's own position (contrarian
  house signal), and smart-money 24h flow. A red **STALE** tag appears if the
  snapshot is older than 45 minutes — treat a stale map as a starting point,
  not a live read.

**How to use it:** pick a coin from the dropdown — only coins that got a full
Positioning Map built (BTC, ETH, plus the top few ranked candidates) appear
there; the map-building pass is budget-limited so it isn't built for every
candidate. Compare the pain/defense lines to your intended entry and stop —
placing a stop just past a pain line means you're relying on a level that's
mechanically about to accelerate against you, not hold.

## Tab 3 — Flow Engine

**What:** mechanical predictions of *forced* flows — not what traders want to
do, but what margin math will make them do.

**When to use it:** when you want to know whether a move, if it starts, is
likely to keep going (self-sustaining) or get absorbed — and whether a coin
you're not even watching could get dragged along by a BTC shock.

**Why it matters:** liquidation cascades are the mechanism behind the sharpest
moves in crypto — a small trigger forces a sale, that sale moves price
further, which triggers the next cluster. The cascade ladder and contagion
matrix exist to answer "if X happens, what MUST happen next" — the section
of the system explicitly designed around inevitabilities, not sentiment.

**How to read it:** pick a coin from the dropdown for the top two panels; the
contagion table at the bottom is market-wide and independent of the dropdown.
- **Cascade ladder chart** — walks price down and up from mark in 0.5% steps,
  plotting triggered liquidation notional per step. Gray bars are absorbed
  (not enough fuel to push price further); solid red (down) or green (up)
  bars mark a **self-sustaining cascade zone**, where the model estimates
  that step's liquidations move price into the next cluster. "ADL RISK" in
  the title means the fuel is heavy enough that Hyperliquid might
  auto-deleverage winning positions too, amplifying beyond what's visible.
- **Sweep scenarios table** — specific stop-hunt setups: "if price sweeps to
  X, $Y of stops fire, landing around Z," classified as continuation risk
  (nothing defends the landing zone) or wick-reversal candidate (the landing
  zone hits a smart-money defense band from the Positioning Map).
- **Contagion table** — for each BTC shock size (±3/5/10%), how many
  cross-margin accounts breach their maintenance margin and what gets
  force-bought/sold as a result. This is the one place a coin can appear that
  you never scanned — a coin gets hit purely because some large trader's BTC
  position blew up their whole account, not because anyone traded that coin
  directly.

**How to use it:** switch coins to compare cascade risk across your
candidates before sizing a position; scan the contagion table for coins
showing up under the larger shocks — that's exposure you wouldn't see from
the coin's own chart.

## Tab 4 — Calibration

**What:** a scorecard of how the system's own past predictions have actually
performed — the forward-test loop closing on itself.

**When to use it:** periodically, not daily — early on it will mostly say
"insufficient history," and there's nothing actionable to do with a single
day of data. Check back every week or two.

**Why it matters:** every other tab makes claims (this coin will move this
way, this level will hold, this cascade will fire) that are worthless unless
someone checks whether they came true. This tab is that check — it's what
stops the system from being a confident-sounding black box.

**How to read it:** mean return and hit rate by ranked direction (are "long"
calls actually making money?), rank-IC per metric (is `smart_bias` actually
predictive, or is it noise dressed up as signal?), and — once enough history
exists — suggested weight and impact-model adjustments. Nothing here
auto-applies; suggestions are meant to be read and, if they hold up, applied
by hand to `data/positioning/config.json`.

**How to use it:** press `r` to refresh after running `forcedflow backfill`
then `forcedflow calibrate` (backfill grades past predictions against
realized candles; calibrate turns that into this report — the TUI itself
doesn't grade anything). Weight suggestions need ~60 days of run history; impact-model
suggestions need ~10 realized events per coin — treat anything before that as
not-yet-meaningful.

## Tab 5 — Engine

**What:** a static reference page — no files read, no network calls, nothing
to go stale. It documents what feeds the Rankings tab so you don't have to
hold it all in your head or ask someone else. Scroll it with arrow keys /
mouse wheel.

**When to use it:** whenever conviction, coverage, top factor, or the regime
badge stop making intuitive sense — which is often, since they're all
relative (cross-sectional) rather than absolute numbers.

### The 8 positioning signals

| signal | what it measures | source | used as |
|---|---|---|---|
| `smart_bias` | Are large, historically-profitable trader cohorts net long or short this coin? | HyperTracker | direct |
| `sm_flow_24h` | Labeled smart-money wallets opening/closing longs vs shorts, last 24h | Nansen | direct |
| `retail_bias` | Are small/retail-size accounts net long or short? | HyperTracker | **fade** |
| `hlp_bias` | Which way is Hyperliquid's own market-making vault positioned? | Hyperliquid | **fade** |
| `fuel_asym` | Is liquidation fuel stacked more below or above price? | HyperTracker | **fade** |
| `crowding` | Is funding rate stretched in the crowd's own direction? | Hyperliquid | **fade** |
| `weak_hands` | Are retail longs or retail shorts more underwater right now? | HyperTracker | direct |
| `spot_perp_div` | Is smart money accumulating/distributing spot opposite retail's perp position? | Nansen | bonus |

"direct" = a bullish reading on the signal supports a long call directly.
"fade" = these four are contrarian — a crowded/one-sided reading argues for
the *opposite* trade (crowded retail longs, a crowded HLP book, fuel stacked
against a side, and stretched funding in the crowd's own direction all
support fading that crowd). "bonus" = adds to the score when available but
isn't counted in coverage.

### How conviction is built

Coins are never scored in isolation — every metric is ranked
cross-sectionally, this coin vs. every other candidate in today's batch, on
that one metric. The ranked positions are combined with weights into one
score from -1 (max short conviction) to +1 (max long conviction).
`conviction = |score| × 100`. So conviction reflects how extreme a coin is
relative to *today's other candidates*, not an absolute probability.

### Coverage

How many of the 7 core signals (the table above minus `spot_perp_div`)
actually had usable data for that coin. Missing data is never guessed — a
missing metric is left out and the remaining weights are renormalized. 100% =
all 7 resolved, the score rests on the full picture. 14% (1 of 7) = the whole
call rides on a single metric — treat that with far more skepticism than the
same conviction number backed by full coverage.

### Top factor

The single metric that contributed the most (by absolute weight) to that
coin's score, written as a plain sentence with the raw value in brackets,
e.g. `smart money 24h perp flow is short — supports shorts
[sm_flow_24h=-20560.609]`. Select a row on the Rankings tab to see the full
ranked list, not just the top one.

### The regime cap (`⛔regime` badge)

This is a market-wide **risk flag** on a coin's direction, never a
confirmation. It fires from BTC's own liquidation/stop fuel alone:

- BTC fuel stacked **above** price dominates (squeeze risk) → every coin's
  **SHORT** call gets conviction discounted — a BTC squeeze would tend to
  drag alts up, against the short.
- BTC fuel stacked **below** price dominates (crash risk) → every coin's
  **LONG** call gets discounted — a BTC crash would drag alts down, against
  the long.

The engine still believes the coin's own direction based on its own
cohort/flow data (that's why direction didn't flip) — it's discounting
conviction because that specific direction is the one exposed to being
overridden by a market-wide BTC move. **No badge does not mean BTC is calm —
it means the current fuel imbalance doesn't oppose this coin's particular
call.**

### Reading the BTC/ETH regime panel (bottom-left, Rankings tab)

The panel is six lines, top to bottom. Here's what each one means:

1. **`BTC/ETH regime`** — just the panel's header, no data.
2. **`BTC: downside fuel ratio X   retail crowding Y`** — and line 3 is the
   same for ETH. `ratio` = harvestable liquidation+stop notional below price
   ÷ above price, within ±3% of mark, for that coin itself. ≥1.5 → crash fuel
   dominates (this is what caps LONGS on line 4). ≤0.67 → squeeze fuel
   dominates (caps SHORTS). Between those, neither cap fires. `crowding` =
   that coin's own `retail_bias` — positive = retail net long, negative = net
   short; shown for context only, it doesn't itself trigger a cap.
3. *(ETH's version of line 2 — same fields, same meaning.)*
4. **`alt LONGS capped` / `alt SHORTS capped` / `no caps active`** — the
   direct consequence of the ratios on lines 2–3 crossing their threshold.
   This is the line that explains every `⛔regime` badge you see on
   individual Rankings rows.
5. **`carry unwind triggers: none`** (or a coin list) — a separate detector:
   it flags coins where large wallets holding spot-long + perp-short
   ("funding farmers," not directional traders) are about to be forced to
   unwind because funding just flipped negative on them. A coin showing up
   here means real mechanical buy-perp/sell-spot pressure is likely coming,
   unrelated to anyone's directional view.
6. **The caveat** — a fixed disclaimer that this whole regime read only sees
   Hyperliquid's own order flow, while BTC/ETH price discovery actually
   happens across Binance, CME, and the ETFs too — treat the ratios as a
   sample, not gospel.

### Reading the Flow Engine chart (cascade ladder, Flow Engine tab)

Axes are like the fuel chart, not the price chart: **X = price**, walked
outward from mark in fixed 0.5% steps to about ±20% (NOT time). **Y = $M** of
liquidation notional that would trigger at that one step — a step's own
number, not a running total. The amber vertical line is mark price, splitting
the chart into a down half (left) and an up half (right).

This chart isn't just showing where the fuel sits — the fuel chart already
does that — it simulates, step by step outward from mark: *"if this step's
liquidations fire, is the resulting price move big enough to also trigger the
next step?"*

- **Gray bar = absorbed** — fuel exists there, but the engine estimates the
  market has enough depth to soak up the forced flow without it reaching the
  next step. A one-off shock, not a chain reaction.
- **Solid red (down) / solid green (up) = self-sustaining** — that step's
  forced flow is estimated to move price at least 0.5% on its own, reaching
  the next step and triggering it too. Consecutive self-sustaining steps
  chain into a single cascade (the domino zone).

`— ADL RISK` in the title means fuel is heavy enough on both sides that
Hyperliquid's auto-deleverage could also force-close profitable
opposite-side positions, amplifying the move beyond what's visible in the
bars.

Below the chart: the **sweep-scenarios table** walks the same resting stop
orders shown on the Positioning Map's wall chart, but as if-thens — "sweep to
this price, $X of stops fire, landing here" — classified as continuation
risk or wick-reversal candidate depending on whether the landing zone hits a
smart-money defense band. The **contagion table** is market-wide (not tied to
the coin dropdown): for each BTC shock size, how many large cross-margin
accounts breach and what gets force-bought/sold as a result — this is where a
coin you never scanned can show up, purely because someone else's BTC
position blew up their whole account.

## Chart colors

Validated for dark terminals with the project's color-accessibility checks:
green/red = long/short book (fixed semantics per the engine spec — this
mapping never flips), blue = take-profits, amber = mark price, gray =
absorbed/neutral. Identity is always also carried by legend text or inline
labels, never by color alone.

## Engine CLI (same code, no TUI)

Every screen in the TUI is backed by a `forcedflow` subcommand that runs
headless — useful for cron, for scripting, or for running on a box you don't
want to leave a TUI open on:

```bash
forcedflow rank --candidates candidates.json   # cross-sectional ranker
forcedflow flow                                # cascades, sweeps, contagion
forcedflow map --coins BTC,ETH                 # Positioning Maps only
forcedflow backfill                            # grade past predictions
forcedflow calibrate                           # forward-test report
forcedflow watch --interval-minutes 30         # rerun flow on BTC moves
```

The engine is also directly importable for custom scripting:

```python
from hypertui.engine.positioning.pipeline import run_daily
from hypertui.engine.positioning.flow_engine import run_flow_engine
```

Engine unit tests live in `tests/test_positioning*.py`; `tests/test_hypertui.py`
covers the data hub, chart builders, and the app shell.

**History note:** the `hypertui/engine/` package started as a fork of a
larger Hyperliquid research project's positioning engine (2026-07-07). It's
fully self-contained here — no external dependency on that project — but if
you're pulling in upstream engine improvements by hand, the two copies don't
sync automatically.
