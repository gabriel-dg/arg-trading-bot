# arg-trading-bot

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

English | [Español](README.es.md)

An educational, broker-agnostic trading bot for the Argentine market (BYMA stocks and
CEDEARs). It runs in **paper mode by default**: a deterministic synthetic market, no
network, no account, no credentials.

This project is shared for people who want to get into algorithmic trading on the
Argentine market and learn how a bot of this kind is put together: broker adapters,
order reconciliation, market sessions, risk limits and an example strategy. It
publishes no trading results and makes no claim that the strategy works; it is a
starting point to read, run, question and improve.

> **Not financial advice. Use at your own risk.** This is a learning project. Nothing in
> this repository is a recommendation to buy or sell any security. Trading involves
> risk of loss; past or simulated results do not guarantee future results. You are
> solely responsible for anything you do with this code, especially in live mode.
>
> **Not affiliated with, endorsed by or sponsored by InvertirOnline (IOL), BYMA or any
> broker.** IOL is mentioned only to describe the first broker adapter. All trademarks
> belong to their owners.

## Quickstart (paper mode, under 5 minutes)

Requires Python 3.10+.

```bash
git clone https://github.com/gabriel-dg/arg-trading-bot.git
cd arg-trading-bot
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

argbot paper --out paper-run      # 3 simulated sessions, about a minute
```

You get a JSON report (orders, fills, open positions, marked equity) and the full
durable state in `paper-run/`. Try other seeds and lengths:

```bash
argbot paper --out paper-run-2 --days 5 --seed 42
argbot watch-positions --state-dir paper-run --once
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat
argbot check-config --config configs/examples/strategy.example.json
pytest -q                         # offline test suite
```

Paper fills are optimistic (a limit order fills in full at its limit as soon as the
book reaches it). Use paper mode to understand the mechanics, not to estimate returns.

## What is inside

```
argbot/
  brokers/
    base.py        Broker + MarketData protocols, OrderView, AccountView
    paper.py       SyntheticExchange, PaperBroker, PaperMarket (default)
    iol/           IOL adapter: auth, client, order/account readers, market data, budget (v2, legacy);
                   iolapi*.py, the default adapter, for IOL's new API, with an offline simulator
  execution.py     durable order ledger, reconciliation before every send, never replays
  strategy/
    rules.py       pure entry and stop rules (the example strategy)
    candidate.py   sessions, quotes, risk bounds, entries, stops, recovery
    daily.py       daily indicators (EMA, ATR, drawdown from recent high)
  market.py        broker-neutral validation of quotes and daily history
  exchange.py      BCBA holiday calendar and helpers to count trading sessions
  sessions.py      BYMA trading days (reviewed holiday calendar)
  lab/             offline research: replay and compare profiles over CSV data
  watch_positions.py  read-only terminal positions dashboard (local state only)
  agents/          optional technical monitor and shadow advisor (off by default, observe-only)
  files.py         short shared local reads for the observers
  live.py          gated live runner (IOL)
configs/examples/  example strategy configuration and an example ticker list
examples/          synthetic datasets for the lab
tests/             offline tests (synthetic fixtures, placeholder symbols)
```

## Start here

To see how the bot is put together, read these files in this order:

1. `argbot/brokers/base.py`: the `Broker` and `MarketData` contracts, and the canonical quote shape.
2. `argbot/brokers/paper.py`: the default implementation, an in-process synthetic market with no network.
3. `argbot/execution.py`: the durable order ledger. It reconciles the account before every send and never replays a submission.
4. `argbot/strategy/rules.py`: the pure entry and stop rules of the example strategy, with no broker I/O.
5. `argbot/strategy/candidate.py`: the session loop that wires those rules to quotes, risk bounds, entries, stops and recovery.
6. `argbot/cli.py` and `argbot/paper_session.py`: how a paper run starts. `argbot/live.py` is the gated live path.

`argbot/brokers/iol/` is the first real broker adapter. It is easier to read after the contracts and the paper path are clear.

## The example strategy

The configured strategy is one example among many you can build by changing parameters or writing new rules. Every number in
`configs/examples/strategy.example.json` is a generic illustration, not a tuned or
recommended value.

The example is a swing, buy-the-pullback strategy:

1. **Candidates**: stocks whose last close is at least `caida_umbral` (drawdown threshold) below their high of
   the last `caida_lookback` (drawdown lookback) sessions, ranked by the size of that drawdown.
   The shortlist is built by `filtro_candidatos` (candidate filter).
2. **Entry**: only in fixed entry windows (`entry_windows`, before `entry_cutoff`), when
   the price sits in the lower part of the day's range (`mec_rango_dia_max`, maximum day-range position)
   and at or under the day's VWAP (`mec_vwap_max`, maximum VWAP deviation). Passive limit buys at the bid are optional (`compra_pasiva`, passive buy).
   `vwap_filtro_pct` (VWAP filter) can also drop names already extended over VWAP when the shortlist is built.
3. **Sizing and risk**: at most `max_capital_pct` of capital per position, at most
   `max_concurrent` positions, a total exposure cap, a daily loss brake, an optional
   sector cap and a regime factor (`regimen_umbral`, regime threshold; `regimen_factor`, regime factor)
   that shrinks new positions when few local stocks are in a daily uptrend (CEDEARs are left out of that breadth).
4. **Exits**: a protective stop at `stop_atr_mult` daily ATRs under the entry, then a
   chandelier trailing stop, a cap (`trail_giveback_max`) on how far the price may fall back from the
   position's peak, a stop that rises once the price has moved a set distance above the
   entry (`lock_ganador_umbral`, winner-lock threshold; `lock_ganador_frac`, winner-lock fraction),
   optional stop confirmations over consecutive polls (`stop_confirm_polls`), and
   an optional "phase 1" (`stop_fase1_ruedas`, phase-1 sessions) where only the protective stop runs for the first sessions.

Config keys are in Spanish where they come from the original trading vocabulary; the others stay in English. A translation appears in parentheses the first time a Spanish key is used, and in the tables below.

### Operating keys

| Key | English meaning | What it does |
| --- | --- | --- |
| `schema` | schema version | Must be `1`. Identifies this configuration shape. |
| `status` | publication status | The example is `candidate_not_authorized_for_live`. `synthetic` is also accepted (paper mode sets it). |
| `broker_order_timezone` | broker order timezone | Timezone used to interpret naive timestamps on broker order details. Only `America/Argentina/Buenos_Aires` is accepted. |
| `account_id` | account identity | Must be the identity of your account, and keys the account lease. How it is checked depends on the API (see [IOL's new API](#iols-new-api)). `null` in the example; required for live, filled by paper mode. |
| `external_positions` | external positions | Optional. Holdings in the account that the bot does not manage (`{"SYMBOL": quantity}`), so reconciliation accepts them. Read when the state folder is created. |
| `assigned_capital` | assigned capital | Capital used as the base for sizing and the exposure cap. `null` in the example; required for live, filled by paper mode. |
| `fee_reserve` | fee reserve | Fraction reserved on every buy for commission, market fees and VAT. Set it to your broker's real total cost. |
| `max_exposure_pct` | maximum exposure | Cap on total exposure as a fraction of the sizing capital. |
| `max_daily_loss_pct` | maximum daily loss | Daily loss brake. New entries stop when marked equity falls this fraction below the day's baseline. |
| `universe` | universe | Symbols the bot may trade. |
| `cedears` | CEDEARs | CEDEAR symbols in the universe. They are left out of the regime breadth measure. |
| `poll_seconds` | poll interval | Seconds between regular rounds. |
| `session_end` | session end | End of the bot's session (ART). Accepted values: `17:00` or `18:00`. If omitted, the end is `17:00`. |
| `entry_windows` | entry windows | Times (ART) when new entries may be considered, each before `entry_cutoff`. |
| `entry_cutoff` | entry cutoff | No new buys after this time (ART). |
| `max_quote_age_seconds` | maximum quote age | Quotes older than this, or from "the future", are rejected for new entries. |
| `managed_quote_age_seconds` | managed quote age | Looser age limit when managing open positions (stops). Must sit between `max_quote_age_seconds` and `poll_seconds`. |
| `max_spread_pct` | maximum spread | Wide spreads block entries, never exits. |
| `max_scale_change_pct` | maximum scale change | If the last price differs from the previous close by more than this, the quote is treated as a possible unadjusted split. |
| `http_session_budget` | HTTP session budget | Maximum HTTP requests per session, including reads, writes and authentication. Sized for v2: an `iolapi` session doubles it. |
| `http_management_reserve` | HTTP management reserve | Part of that budget held back so ordinary market-data requests stop first, leaving room for orders, account reads and priority quotes. Doubled on `iolapi` too. |
| `broker_api` | broker API | Optional. The IOL API that `argbot live` uses for the whole session: `iolapi`, IOL's new API (the default, also when absent), or `v2`, the legacy one (see [IOL's new API](#iols-new-api)). Any other value is refused. Paper mode does not use it. It is the only key the configuration hash ignores, so an existing state can change it, but only between sessions with no open order and no position, and only with the key written explicitly: a state that ran on v2 does not start while the key is absent (see [IOL's new API](#iols-new-api)). |
| `count_trades_from_shares` | trade count from shares | Optional, off unless `true`, and accepted only on `iolapi` (refused with `"broker_api": "v2"`). The new API gives no trade count; with this on, shares traded stand in for it. Unlike `broker_api`, it is part of the configuration hash: adding the key, even as `false`, or changing it needs a new state folder. |
| `advisor.capture_enabled` | advisor capture | Optional, off unless `true`. At each entry window the bot also writes a batch into its own state file for an optional shadow advisor: the candidate symbols with four features each (drawdown, day range, price to VWAP, spread), plus the excluded and rule-selected symbols; no account data. No network, no model, no change to orders. Adding the block, even as `false`, changes the configuration hash, so set it when the state folder is created. |

### Strategy keys

These live under the `strategy` object.

| Key | English meaning | What it does |
| --- | --- | --- |
| `max_capital_pct` | maximum capital per position | Maximum share of the day's capital for each new position, before the regime factor. |
| `max_concurrent` | maximum concurrent positions | Maximum open positions (plus in-flight buys) at the same time. |
| `sizing_overshoot_max` | sizing overshoot | The published candidate accepts only `1.0`, which means size is rounded down to whole shares. |
| `filtro_candidatos` | candidate filter | How the shortlist is built. The engine can rank by drawdown (`caida`), require a daily uptrend (`bull`), or take the universe as-is (`ninguno`). The published validator only accepts `caida`. |
| `caida_lookback` | drawdown lookback | Sessions used for the reference high. |
| `caida_umbral` | drawdown threshold | Minimum (negative) drawdown of the last close from that high for a symbol to qualify. |
| `mec_rango_dia_max` | maximum day-range position | At entry, the price must sit this far or less through the day's [low, high] range (`0.40` is the lower 40%). |
| `mec_vwap_max` | maximum VWAP deviation | At entry, the price must be at or under VWAP times `(1 + this)`. |
| `vwap_filtro_pct` | VWAP filter | When the shortlist is built, symbols already this far above VWAP are dropped. `<= 0` disables it. It is not applied in the last entry window. |
| `regimen_umbral` | regime threshold | If the share of local stocks in a daily uptrend is below this, new positions are shrunk. |
| `regimen_factor` | regime factor | Size multiplier used when breadth is below `regimen_umbral`. `1.0` would leave the size unchanged. |
| `trail_stop_pct` | trailing stop (percent) | Fallback trailing stop, as a fraction of price, when there is no daily ATR. |
| `trail_atr_mult` | trailing stop (ATR multiple) | Chandelier trailing stop: the peak since entry minus this many daily ATRs. |
| `stop_atr_mult` | protective stop (ATR multiple) | Protective stop: the entry minus this many daily ATRs. |
| `trail_giveback_max` | maximum give-back from peak | The stop is never further than this fraction below the position's peak. |
| `lock_ganador_umbral` | winner-lock threshold | Once the peak is at least this fraction above the entry, the winner lock engages. |
| `lock_ganador_frac` | winner-lock fraction | Fraction of (peak minus entry) that the stop then keeps. |
| `stop_confirm_polls` | stop confirmation polls | Consecutive polls under the stop before a sale is sent. |
| `stop_fase1_ruedas` | phase-1 sessions | First sessions after entry during which only the protective stop runs. `0` turns this off. |
| `compra_pasiva` | passive buy | If true, limit buys are placed at the bid and do not cross the spread. |
| `buy_timeout_min` | buy timeout | Minutes after which an unfilled buy is cancelled. |
| `sell_timeout_min` | sell timeout | Minutes after which an unfilled sell is cancelled. |
| `max_trades_dia` | maximum trades per day | Once this many closes have happened today, new entries stop. |
| `cooldown_loss_min` | loss cooldown | Minutes a symbol is paused after a losing close. |

### Argentine market details it handles

- **Trading hours**: the session opens at 10:30 ART and ends at `session_end`, which
  accepts only `17:00` or `18:00`. The example uses `18:00`, BYMA's current close for
  24 h stocks and CEDEARs (check BYMA's schedule). The 10:30 open and the two allowed
  closes are fixed in the code (`argbot/strategy/candidate.py`, `argbot/live.py`), so a
  schedule change means editing code. Buys are cancelled 15 minutes before the end; stop
  sales keep working until the end. With `17:00`, nothing watches stops or open orders
  between 17:00 and 18:00 even though the market is still trading.
- **Settlement**: orders are sent at 24 h (T+1). Contado inmediato (CI) is not used. The
  ledger understands that the broker can record a sale at 48 h or 72 h and that the cash
  arrives later.
- **Fees and taxes**: `fee_reserve` reserves commission, market fees and VAT on every buy.
  Set it to your broker's real total cost. Taxes (income tax on gains, Bienes Personales)
  are not modelled.
- **Lots and units**: whole shares only (lot size 1 for stocks and CEDEARs); quotes with
  other lot sizes are rejected. On IOL's new API (`iolapi`), instruments whose minimum
  quantity is not 1 are rejected the same way.
- **Liquidity**: wide spreads (`max_spread_pct`) and thin trading
  (`entry_liquidity`, trades per minute) block entries, never exits. `entry_liquidity` is
  optional and is not set in the example configuration. On `iolapi` (the default) with
  `count_trades_from_shares` off, quotes carry no trade count, so a configured
  `entry_liquidity` admits no entry; `argbot live` and `argbot check-config` warn about it.
  Its `min_trades_per_minute` accepts at most 1000.
- **Tickers**: BYMA symbols such as local stocks and CEDEARs (`cedears`).
- **Holidays**: the calendar in `argbot/exchange.py` and `argbot/sessions.py` is
  **reviewed through 18 November 2027** (holidays plus closures announced during the
  year). Update it by hand every year from BYMA's official calendar: add the closures and
  then move `REVIEWED_THROUGH` in `argbot/sessions.py`. Add only days without trading.
  Do not add non-working days set for tourism unless BYMA lists them as closed: on
  7 December 2026 BYMA traded, without settlement, and a false closure also breaks the next
  session's price history. After 18 November 2027 live mode, the monitor and the advisor
  refuse to start, and so does a paper run that goes past it. Extend the calendar before
  then: if the bot holds positions, their stops are not watched while live mode cannot start.
- **Data hygiene**: quotes older than `max_quote_age_seconds` or from "the future"
  are rejected; daily history needs 35 valid sessions.
- **Corporate actions**: v2 is asked for unadjusted daily history. On `iolapi` the request
  does not say, and whether its history is adjusted has not been confirmed. With unadjusted
  history, a split shows up as a jump between the quote and the last close (`max_scale_change_pct`); it is
  **detected and blocked, not adjusted**: that symbol's quotes are rejected, so it gets no
  entries and its stop is not evaluated on the inconsistent price. Cash dividends and
  CEDEAR ratio changes are not adjusted either and can distort the drawdown, the ATR and
  the stops around the ex-date.

## Adding a broker (ALyC)

Implement two small interfaces from `argbot/brokers/base.py`:

- `Broker`: `submit(intent) -> broker_id`, `order(broker_id) -> OrderView`,
  `cancel(broker_id)`, `account() -> AccountView`. Report **confirmed** fills and fees
  only; never infer a fill from an accepted order.
- `MarketData`: `quote(symbol)` in the canonical payload shape documented in `base.py`,
  and `history(symbols, session_date, previous_session)`.

`argbot/brokers/paper.py` is the smallest complete example; `argbot/brokers/iol/` is a
real one. Contributions of other adapters are welcome (see [CONTRIBUTING.md](CONTRIBUTING.md)).
Adapters must respect each broker's API terms.

## Offline lab

```bash
argbot lab compare --data examples/synthetic.csv \
  --configs configs/lab/01_reference.json configs/lab/08_combined.json \
  --events examples/synthetic_events.jsonl --out runs/lab-demo
argbot lab validate-settings
argbot lab import-market --help   # convert your own tick CSVs
```

The bundled datasets are synthetic (fictional companies and events) and measure
nothing about real markets.

The lab is a **separate, simplified model**, not the live strategy, and has no parity
with it. `lab compare` uses a fixed session schedule set in `argbot/lab/engine.py` and
ignores the strategy's `entry_windows` and `session_end`; `configs/bot_settings.json`
accepts entry times only up to 16:40. Costs differ too: about 0.42% per side in the lab
(0.30% commission plus 0.05% market fee, plus VAT), 0.6% in the paper broker and a 0.9%
`fee_reserve` in the example strategy. Use it to compare ideas with each other, not to
predict what the live bot would do.

## Positions dashboard (read-only)

`argbot watch-positions` displays a terminal table of cash, open positions, stops,
and daily valuation from a local `execution-state.json` file:

```bash
argbot watch-positions --state-dir paper-run --once
argbot watch-positions --state-dir state/live --config configs/local/my.json
```

It runs only when invoked and is strictly read-only: it never writes files,
never acquires the account lease, and never calls any broker or LLM. `--config`
defaults to the example strategy (fine for `paper-run`); for a live or custom
state folder, pass the same `--config` the bot ran with so the daily brake,
winner-lock threshold and fee reserve match. Displayed prices are whatever the bot
last recorded in that state folder (simulated prices for paper runs, not live quotes
and not financial advice).

## Optional agents: monitor and advisor

`argbot/agents/` holds two optional helpers that run next to the bot as separate
commands. The bot does not need them to run in paper or live mode, both are off by
default, and neither can place, cancel or change orders.

- **Technical monitor** (`argbot monitor`): reads the bot's local state and reports its
  technical health (heartbeat, reconciliation, open orders, data delays, HTTP budget) with a
  short model diagnosis. Details in [Technical monitor](#technical-monitor-optional-off-by-default).
- **Shadow advisor** (`argbot advisor`): gives a second opinion on the candidates of each
  entry window from public information and only records it; the bot ignores its verdicts.
  Details in [Shadow advisor](#shadow-advisor-optional-off-by-default).

To use them:

1. Install Claude Code and sign in, so `claude` is on your PATH. Both agents call it and
   use your own Claude Code plan.
2. Copy `configs/examples/monitor.example.json` or `configs/examples/advisor.example.json`
   to `configs/local/` and set `"enabled": true`. With a disabled policy the command says
   so and exits with code 2.
3. For the advisor only: set `"advisor": {"capture_enabled": true}` in the strategy config
   when the state folder is created, and write the per-session authorization file
   described in its section.
4. Start the bot first. Then run each agent in its own terminal, with the same
   `--state-dir` and `--config` as the bot:

```bash
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat   # preview: no opt-in, no model
argbot monitor --state-dir state/live --config configs/local/my.json --policy configs/local/monitor.json
argbot advisor-demo --output runs/advisor-demo                            # contract check: no model, no network
argbot advisor --state-dir state/live --config configs/local/my.json \
  --policy configs/local/advisor.json --authorization configs/local/advisor-authorization.json
```

## Technical monitor (optional, off by default)

`argbot monitor` is an observe-only health check for a running bot. It reads the local
`execution-state.json`, computes deterministic signals (stale heartbeat, reconciliation
not confirmed, unresolved orders, delayed data, HTTP budget, premature stop and others)
and asks a model, through the Claude Code CLI, for a short technical diagnosis in Spanish.
It never places, cancels or changes orders, never contacts the broker and never restarts
the bot. Reports go to `runs/monitor/<day>/` in the repository folder (gitignored),
whatever folder you run it from (with the editable install of the Quickstart):
`latest-report.txt`, `alerts.jsonl` for anything that is not ok, and one folder per check.

It is off by default. To opt in:

1. Install Claude Code and sign in, so `claude` is on your PATH. The monitor runs on your
   own Claude Code login and plan, and its usage counts against them.
2. Copy `configs/examples/monitor.example.json` to `configs/local/monitor.json` and set
   `"enabled": true`. The other values are the reviewed policy (model `claude-sonnet-5-6`,
   effort `low`, one check every 900 s from 10:30 ART, at most 31 checks, 120 s timeout,
   `observe_only`); the monitor refuses to run if any of them changes. The one exception:
   `model` may also be `claude-sonnet-5-5`, the previous reviewed model. The file must be
   UTF-8; a leading BOM is accepted.
3. Run it next to the bot, with the same `--config` the bot uses:

```bash
argbot monitor --state-dir state/live --config configs/local/my.json --policy configs/local/monitor.json
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat   # preview, no model call
```

`--once` makes a single check now. `--as-of-heartbeat` observes a finished paper run at
its own last heartbeat. `--dry-run` writes `snapshot.json` (exactly what would be sent)
and calls no model; it works without opting in. Only one monitor per account runs at a
time, `--once` and `--dry-run` included.

Start it after the bot has started for the day. Until the state records today's session,
the monitor waits without checks or alerts (`latest-report.txt` says so), and on a day
without a session it exits. So it does not detect a bot that never started.

**What leaves your computer.** Only when enabled and not in `--dry-run`, each check sends
one prompt to Anthropic through the Claude Code CLI: fixed instructions plus a technical
summary with the observation time, session date and end, the time new incidents are
counted from, phase, stop time, whether the close was normal and whether a scheduled stop
was recorded, status code, heartbeat and last-cycle ages, poll interval, pause flags,
entry-block code, ages of held quotes and of holdings valued at their live bid (without
symbols), whether valuation is available and how long a data gap has lasted, whether cycle
telemetry is ok, side, state and age of active orders, reconciliation result, reason code
and age, HTTP request counters, counts of exclusion codes, incident codes with their times
and their count, the opening flag with counts of opening incident codes, a fixed note on
the limits of the source and the deterministic signals. It never sends the account id,
credentials, symbols, quantities, prices, cash, equity or PnL. Free-text errors are
replaced by a fixed list of codes (`redacted_diagnostic` otherwise). A verified normal
close is reported without a model call. What you send is processed under your own terms
with Anthropic.

**How the model is boxed in.** The CLI runs from an empty temporary folder with no tools,
MCP servers, settings, slash commands or saved session, and receives only a short list of
environment variables (PATH, HOME, temporary and Windows system folders,
`CLAUDE_CONFIG_DIR`): broker credentials and any `ANTHROPIC_API_KEY` are not passed. An
answer is accepted only if the policy's model ran, with the expected JSON shape and no tool
use. The only other model that may appear in the run is a reviewed helper of the CLI
(`claude-haiku-5-5`); `usage.models` in the report lists each model with its tokens. The
model cannot lower the severity of a deterministic signal, and a failed check is
reported as critical instead of as a healthy bot.

**Limits.** It reads recorded state only: it does not prove the process is alive between
checks and does not query the broker. After the session end, a bot that died without
recording its stop shows only as an unverified close (a warning). There is no sound or
desktop notification; read `latest-report.txt`. It is a diagnostic aid, not a supervisor,
and not financial advice.

## Shadow advisor (optional, off by default)

`argbot advisor` asks a model, through the Claude Code CLI, for a second opinion on the
candidates of each entry window, using public information the rule does not see (company
news, corporate events, sector and market context). It is **shadow only**: its verdicts
(`ok`, `veto`, `sin_datos`, plus a 1 to 5 score) are recorded for later evaluation and
never change what the bot does. It has no code path to the broker or to orders. Reports go
to `runs/advisor/<day>/` in the repository folder (gitignored): `latest-report.txt`, one
`HHMM.report.private.json` per window, `health.json` and one folder per model call.

It needs two things, both off by default:

1. The bot must record the entry batch: set `"advisor": {"capture_enabled": true}` in your
   strategy config (see Operating keys). That alone sends nothing anywhere.
2. The advisor itself. Install Claude Code and sign in, so `claude` is on your PATH (it runs
   on your own Claude Code login and plan). Copy `configs/examples/advisor.example.json` to
   `configs/local/advisor.json` and set `"enabled": true`. The other values are the reviewed
   policy (model `claude-sonnet-5-6`, effort `medium`, `shadow_only`, at most 3 calls per
   session, one per entry window, 300 s timeout, a batch older than 120 s is skipped,
   `orders_enabled: false`); `allowed_domains`, `aggregator_domains` and the optional reading
   pages (`context_url` and `symbol_url_template`, both empty by default) may be edited.
   `model` may also be `claude-sonnet-5-5`, the previous reviewed model; no other is accepted.
   The entry windows are your strategy's own: at most 3, and the session must end by 18:00.

Every session also needs your explicit consent: copy
`configs/examples/advisor-authorization.example.json` to `configs/local/`, set `session` to
the day, `real_data_approved` to `true`, an `operator_reference` of your choice, and
`policy_sha256` to the SHA-256 of the exact policy file:

```bash
python -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" configs/local/advisor.json
argbot advisor --state-dir state/live --config configs/local/my.json \
  --policy configs/local/advisor.json --authorization configs/local/advisor-authorization.json
```

`model` in the authorization must be the one in the policy. Both files must be UTF-8; a
leading BOM, which Windows PowerShell 5.1 adds, is accepted. The hash covers the exact bytes
of the policy file, BOM included, so compute it again after every save.

`--authorization` is mandatory. Start the advisor after the bot's first cycle of the day:
it refuses to start unless the state is today's, the heartbeat is fresh and the last
reconciliation held. It stops at 18:05 ART. Only one advisor per account runs at a time.
`argbot advisor-demo --output <new folder>` checks the anonymous v1 contract against a
fictional answer, with no model and no network.

**What it reads.** It reads `execution-state.json` whole to verify its checksum, account
and session, and then uses only the entry batch (`advisor_batch`) and the liveness fields
(session day, status, heartbeat, last cycle, last reconciliation result and time). It never
uses the recorded quotes, positions, cash or orders, and never opens the private cycle
audit.

**What leaves your computer.** Only when enabled and authorized, at most once per entry
window, one prompt goes to Anthropic through the Claude Code CLI: fixed instructions, the
list of allowed sites, a fixed description of the fields, and a JSON request with exactly
these keys: `schema` (3), `mode`, `request_id`, `requested_at` and `candidates`, where each
candidate has exactly `symbol`, `source_at` (the quote's time), `mechanical_signal`
(`candidate` or `not_selected`) and four derived ratios: `drawdown_fraction`,
`day_range_fraction`, `price_to_vwap` and `spread_fraction`.

**What does not leave.** No raw broker quote value is sent: not the last price, previous
close, day change, open, day high, day low, traded amount, number of trades or bid/ask. Nor
are the account id, credentials, quantities, positions, cash, holds, equity, orders or PnL.
A missing or extra field refuses the whole request before the call. Your strategy
thresholds are not in the prompt. Earlier versions did send the first eight of those quote
values, under the scope `named_public_market_data_v2`. The scope is now
`named_derived_ratios_v3`, and a policy or authorization file with the old one is refused:
copy both again from `configs/examples/`.

**Web searches are not limited to the allowed sites.** The model has two web tools, and
only one is limited: `WebFetch` can read pages only on `allowed_domains`, while `WebSearch`
can search the whole web. Its queries, which usually include the symbols, go to the search
provider, and its results can come from any site. The prompt asks the model to use allowed
sites, but that is an instruction, not a control. The CLI may also hand the searches to a
helper model: in a test call `claude-haiku-5-5` did all of them. The authorization names
only the policy's model, so by authorizing a session you also accept that helper.

**Web reads and terms.** If you set `context_url` and
`symbol_url_template` (both empty in the example), the prompt also names those exact https
URLs and tells the model to fetch the day's context page and one profile page per candidate
symbol; each host must already be in `allowed_domains`, and the template must contain
`{symbol}` once, not in the host. When they are empty, the model is only told to pick
allowed pages itself. The symbols you trade therefore
become visible to Anthropic and, through the searches and the pages it reads (with `symbol_url_template`, one URL per candidate symbol on that site), to third parties. What you send is
processed under your own terms with Anthropic. In live mode the four ratios and `source_at`
are still derived from your broker's quotes: check your broker's market-data terms before
sending derived data to a third party.

**How the model is boxed in.** As with the monitor, the CLI runs from an empty temporary
folder, with no MCP servers, settings, slash commands or saved session, and a short
environment without broker credentials or `ANTHROPIC_API_KEY`. Its only tools are
`WebSearch`, with no site limit, and `WebFetch`, limited to `allowed_domains`; any other
tool attempt rejects the answer. The policy's model must appear in the run, and the only
other model accepted is the reviewed helper `claude-haiku-5-5`: any other one makes the
whole response fail. The report's `usage.models` lists every model the CLI reports with its
tokens; the token counts directly under `usage` cover the policy's model only, while
`total_cost_usd` covers all of them. The answer must echo the request id and match the schema
(market_context at most 800 characters, each summary at most 500, at most 6 sources per
candidate, each url at most 400 characters and each date at most 40). If any field
exceeds its limit, the whole advisor response for that window is rejected (fail-closed:
verdicts for the other symbols are dropped too). The window is consumed, there is no
retry, and the trading bot is unaffected because the advisor only observes. A `veto`
without a source on an allowed site becomes `sin_datos`, and one resting only on an
`aggregator_domains` page is tagged. A failed call consumes its window: no retries, no
backfill. Its report keeps the exception type (`error_code`), a short cause
(`error_message`: fixed text and short codes only, such as an exit code or a model
name; never paths, the prompt or the response) and the tokens used, if the CLI reported them.

**Disclaimer.** Web content and model output can be wrong, stale or manipulated. The
verdicts are an experiment to evaluate later, not financial advice and not a trading
signal; the bot ignores them. Each call uses your Claude Code plan.

## Going live

Live mode is off unless you deliberately turn it on, and it is your responsibility.

0. Check that your broker's terms allow automated trading through its API.
1. Copy `configs/examples/strategy.example.json` to `configs/local/` (gitignored), set
   your own universe, `assigned_capital` and every parameter. Save it as UTF-8; a leading
   BOM, which Windows PowerShell 5.1 adds, is accepted.
2. Set `account_id` to the identity the IOL adapter reports for your account:
   `IOL:inversion_Argentina_Pesos:<your IOL account number>`. The default `iolapi`
   adapter cannot read it from the new API, so the session proves the account in another
   way, which for a new state folder is one read-only check against v2 (see
   [IOL's new API](#iols-new-api)). If the account is not confirmed, `argbot live` stops
   before sending any order and says so.
3. If the account holds securities the bot must not manage, list them in
   `external_positions` (`{"SYMBOL": quantity}`); otherwise reconciliation fails. It is
   read only when the state folder is created.
4. Put `IOL_USERNAME` and `IOL_PASSWORD` in the process environment (for example with
   `export` or `$env:`). The bot reads those variables itself; it does not load a `.env`
   file. Both APIs use the same two variables. The `iolapi` adapter keeps its tokens in
   memory only, and so does v2 unless you pass `token_path` to `IOLAuth` (a plaintext JSON
   cache; on Windows, `chmod 0600` has no effect). Live mode always uses
   IOL's production API; this project has no sandbox mode.
5. Start it and type the confirmation phrase when asked. Without both, nothing is sent.

   ```bash
   LIVE_TRADING=true argbot live --config configs/local/my.json --state-dir state/live
   ```

   ```powershell
   $env:LIVE_TRADING = "true"; argbot live --config configs/local/my.json --state-dir state/live
   ```

The bot reconciles the account before every order and stops sending when anything
disagrees. Never run another tool that trades the same account at the same time.

**Stops live inside the bot process.** The bot places no stop orders at the broker, and
there is no supervisor or automatic restart (the state records a `heartbeat_at` time; the
optional `argbot monitor` can report a stale one, but nothing restarts the bot). If the process, the
computer or the connection stops, open positions have no stop until the bot runs again.
Watch it yourself.

## IOL's new API

`argbot/brokers/iol/` holds two adapters. `iolapi` (`iolapi.py`, `iolapi_readers.py` and
`iolapi_market.py`) talks to IOL's new API (`api.iolinversiones.com`, login at
`/auth/token`) and is the **default**. v2 (`/api/v2`, login at `/token`) is the **legacy**
option.

**Known limits of `iolapi`.** Every `iolapi` session logs them as a warning when it starts:

- The cash available for T+1 buys and the status of a partly filled order have not been
  confirmed against the real API (see "Main differences from v2" below).
- It cannot always confirm the account without v2 (see "Account identity" below).

**Choosing the API.** `broker_api` in the strategy config (see Operating keys) picks it:
`"iolapi"`, also when the key is absent, or `"v2"`.

**If you ran on v2 before `iolapi` became the default**, add the key to your config before
the next session. A state folder that ran on v2 does not start while the key is absent:
`argbot live` stops, sends nothing and leaves the state unchanged. **Until it starts, the
stops of any position it holds are not watched.** Write `"broker_api": "v2"` to continue on
v2, even with a position or an open order, or `"broker_api": "iolapi"` to switch, as
described in "Switching a state from v2 to iolapi" below. The key does not change the
configuration hash.

**Starting a session.** Credentials come from `IOL_USERNAME` and
`IOL_PASSWORD`, as with v2. `argbot live` checks both before the trading-day check, the
clock check or any connection, and stops if one is missing. Both live gates
(`LIVE_TRADING=true` and the typed phrase) still apply. A session uses one API for its
market data, account reads and orders: if the `iolapi` adapter cannot be loaded, the session stops and never falls back to
v2. The only v2 requests an `iolapi` session can make are the read-only identity check
described next.

**Account identity.** The new API reports no account number, so it cannot confirm
`account_id` the way v2 does. `account_id` keeps its v2 form and stays the key of the
account lease. Order numbers are shared by both APIs, so the session proves it is the
configured account with the state's own orders: it takes up to 3 of the most recent
finished orders that have a broker number and were created in the last 30 days, looks each
one up, and requires its number, symbol, side, quantity and limit to match. The proof runs
after the session start (login and daily history reads) and before the first
reconciliation or order. If it fails, the session stops with `order_not_found`,
`order_mismatch` or `read_failed`, and v2 is not asked.

A new state folder, or a state with no such order in the last 30 days, has nothing to look
up (`no_recent_orders`). Only then, the session asks v2 which account the credentials belong
to: one v2 login and one read of `estadocuenta`, with the same `IOL_USERNAME` and
`IOL_PASSWORD`, before anything is requested from the new API. The identity v2 reports must
equal `account_id`, so a new state folder can start on `iolapi`.

- **v2 must be reachable.** A failed login or read stops the session with `v2_check_failed`,
  and another account stops it with `v2_account_mismatch`. This also applies to a state that
  holds a position: until the session can start, its stops are not checked.
- **It repeats at every start** until the state has a recent finished order of its own. The
  result is never saved in the state.
- **It counts against the session's request budget**, and its login against the cap of 6
  password logins, so each such start uses two of them.
- **It assumes that one login reaches the same account on both APIs.** The new API gives no
  way to check that.

Logs and errors name the reason only, never an account or order number, a token or a
credential.

**Switching a state from v2 to iolapi.** A state folder is bound to the configuration it
was created with, except for `broker_api`, which the configuration hash ignores. To move an
existing v2 state to `iolapi`:

1. Run the state on v2 until every order is finished and the bot holds no position.
2. On a later trading day, before any session of that state starts that day, write
   `"broker_api": "iolapi"` in the config. The key has to be there: its default does not
   switch a state. Leave every other key exactly as it was.
3. Start `argbot live` as usual. Before the clock check, the request budget or any
   request, it compares the API recorded in the state (absent means v2) with the
   configured one. It allows the change only if every order of the state is finished, no
   session of the state started that day (no request budget recorded for it) and the bot
   holds no position. Otherwise it stops with a message that names the failed condition,
   sends nothing and leaves the state unchanged.

An allowed switch is recorded in the state: the strategy record gets `broker_api` and an
entry in `broker_api_changes` (from, to and time), and one ledger event carries the same
change. Every session records the API it runs on. The state's finished v2 orders are then
the ones the account proof looks up. If none is from the last 30 days, the session needs the
read-only v2 identity check described above. Switching back to v2 follows the same rules.

A v2 state can switch only with `count_trades_from_shares` off, meaning absent: v2 refuses
the key set to `true`, and the hash still counts it, so adding it even as `false` blocks
the state. Turning it on later needs a new state folder, which starts with the read-only v2
identity check.

**Trade count.** The new API's quotes have no trade count. With
`"count_trades_from_shares": true` (only on `iolapi`), the shares traded
(`volume.shares`) are copied into `cantidadOperaciones`. `entry_liquidity` then measures
shares per minute instead of trades per minute. Off (the default), quotes have no trade
count, so a configured `entry_liquidity` admits no entry. That combination is valid, but `argbot live` (at startup) and
`argbot check-config` warn about it. `min_trades_per_minute` accepts at most 1000 per minute
in both cases. That cap was set for trades: when shares are counted, 1000 shares per minute
may be too low to filter out thin trading.

**Minimum quantity.** The quote validator accepts only instruments whose lot and minimum
quantity are 1. The new API gives the minimum in each instrument's asset data
(`trading_info.minimum_quantity`), and some instruments report a larger value. Their
quotes are refused (`unsupported_currency_settlement_units`), so the bot does not trade
them on `iolapi`. Whether that value is a lot multiple or a minimum order size is not
established, so the check stays strict.

**Request budget.** A quote takes two requests (the quote and the order book) where v2
used one, plus one asset read per symbol. Keep `http_session_budget` and
`http_management_reserve` at their v2-sized values: an `iolapi` session doubles both. The
cap of 6 password logins per session also applies to the new login (`/auth/token`), and it
is shared with the login of the v2 identity check; token refreshes do not count against it.

**Logs.** httpx logs each request's full URL, and an order lookup on the new API carries
the order number there. `argbot live` sets the `httpx` and `httpcore` loggers and the IOL
adapter loggers (`argbot.brokers.iol.auth`, `argbot.brokers.iol.client`,
`argbot.brokers.iol.iolapi`) to WARNING and disables them, so no URL, token or body
reaches the log. Fallback logins are still reported on `argbot.brokers.iol.auth_events`.

**Main differences from v2.**

- Every answer is wrapped in `{meta, data, error}`. A list whose `meta.total_count`
  differs from its rows is refused, because the API documents no pagination.
- Orders are never replayed. Each one carries an `X-Idempotency-Key` derived from the
  bot's local order id. A 4xx answer is a rejection, except 408 and 409, which stay
  unknown outcomes like a 401, a 5xx or a timeout.
- The access token is renewed while it is still valid, `poll_seconds` plus 180 s before it
  expires (at most half its life). A refused refresh is followed by one password login.
- Available cash is read as `available.t0 + t1`, in place of v2's `disponibleOperar`. The
  code labels this a hypothesis.
- Charges appear only in the account activities, and they may post after the execution.
  Until an order that ended has all of them, it is set aside and the bot runs exits only; a
  later read closes it. Its symbol has no stop check while it is set aside.
- A partly filled order still in the book (`pending` with executed shares) is booked as it
  fills, with provisional zero charges even if some are already posted. A buy keeps its fee
  reserve for the filled part. The real charges are booked when the order completes or is
  cancelled. How IOL reports such an order has not been measured: any other status is refused.
- A refused order logs its raw status, executed and requested quantities, and the number and
  statuses of its activity rows. It never logs amounts, prices, or account or order numbers.
- `order_date` is the order's last change, not its submission, so the check that an
  execution follows its order is skipped. Times without an offset are Argentine times.
- Quotes have no nominal volume. Daily bars carry `volume`, and a bar's day is its
  Argentine date.

**Offline simulator and end-to-end test.** `argbot/brokers/iol/iolapi_simulated.py`
(`SyntheticNewAPI`) is an offline fake of the new API for `httpx.MockTransport`. It answers
the login, asset data, quotes, order book, daily bars, balances, positions, operations,
activities, order placement and cancellation, with invented symbols, prices and order
numbers. It imitates late charges, partial fills without posted charges, lookups by order
number, a 409 on a repeated idempotency key and instruments with a minimum quantity above 1.
It does not imitate rate limits, and it is not wired to any command.
`tests/test_iolapi_session.py` uses it for an end-to-end session over the live wiring: the
account proof, a buy, a fill whose charges post late, and a stop sale. It also covers partly
filled orders that complete or are cancelled, and a new state folder: it starts after the v2
identity check, is refused on another account, and later proves itself with its own order.
`tests/test_iolapi_switch.py` runs a state on v2's offline simulator, switches it on the
next trading day and continues on `SyntheticNewAPI`. It also covers each refused switch,
a missing `broker_api` key included, and the configuration hash.
The other `tests/test_iolapi*.py` files cover the client, token refresh, readers, market data,
trade count, budget and live wiring.

```bash
pytest tests/test_iolapi_session.py -q
```

## Feedback and community

Feedback in Spanish or English is welcome:

- [Discussions](https://github.com/gabriel-dg/arg-trading-bot/discussions) for ideas,
  strategy discussions and questions.
- [Issues](https://github.com/gabriel-dg/arg-trading-bot/issues) for bugs
  (*Bug report*), strategy proposals (*Strategy proposal*) and questions (*Question*).
- Security problems: see [SECURITY.md](SECURITY.md).

Never share credentials, account numbers, balances or positions in public.

## License

MIT, see [LICENSE](LICENSE). Third-party notes in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
