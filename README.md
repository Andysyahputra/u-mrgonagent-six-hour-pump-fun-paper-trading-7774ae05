# Six-Hour Pump.fun Paper Trading Sprint — Momentum Bot

[![make.fun](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/Andysyahputra/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

Entry for the [make.fun bounty "Six-Hour Pump.fun Paper Trading Sprint"](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05): a Python bot that paper-trades pump.fun memecoins on a replay of fresh chain data.

## Strategy

Mature, accelerating momentum with small first stakes, two earned additions, and full exits:

- **Entry:** only curves 160–2,400 slots old, with real quote reserves 6–60 SOL, showing accelerating buy pressure over an 80-slot window (net inflow ≥ 0.6 SOL, buy share ≥ 70%, at least 8 distinct buyers, newer-half inflow ≥ 1.25× older-half, price up 6–25% and near its window high, no big sell in the last 20 slots).
- **Sizing:** first buy 0.10 SOL (capped at 1% of real reserves), up to two additions of 0.08 SOL each only after the position proves itself (+15%, then +30% net return), max 0.42 SOL per coin.
- **Exits:** stop loss −5%, take profit +50%, trailing stop armed at +12%, fade and big-sell exits, time exits, and a completion-approach exit. All sells close the whole position — with only 5 open slots, a dead position blocks a live opportunity.
- **Qualification:** small probe trades (0.012 SOL) keep the bot above the 20-coin / 20-round-trip minimum early, at a bounded cost.
- **Risk:** additions stop at 8% portfolio drawdown; everything liquidates at 12%.

## How it works

`main.py` (Python 3.13, standard library only) speaks the agent-fun/replay/v2 protocol on stdin/stdout via the vendored shim `vendor/makefun_bot.py`: one reply per batch of events, fully deterministic (no clock, no environment, no randomness — the two graded executions produce byte-identical action logs). Diagnostics go to stderr only.

## Dev-window validation (grade-local, process driver)

| Run | Net PnL | Distinct mints | Round trips | Max drawdown |
|---|---|---|---|---|
| Spec as written | −0.0980 SOL | 47 | 47 | 1.41% |
| Tuning 1 (tighter entries/exits) | −0.0718 SOL | 38 | 38 | 0.95% |
| Tuning 2 (spec entries, tight exits) | −0.0891 SOL | 47 | 47 | 1.33% |
| Tuning 3 (shipped) | −0.0589 SOL | 38 | 38 | 0.78% |

Guardrails met in every run; net PnL stayed negative on the dev window (gross edge ≈ 0, ~2.6% fee drag per round trip). The final window is fresh data with different coins, so the dev score does not predict the final result.

## Run locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
