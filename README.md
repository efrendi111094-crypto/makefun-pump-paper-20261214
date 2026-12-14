# Sabar Sprint — patient confirmation bot for the pump.fun 6H paper replay

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/efrendi111094-crypto/makefun-pump-paper-20261214/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/efrendi111094-crypto/makefun-pump-paper-20261214/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic, standard-library-only Python bot for make.fun's
`pumpfun-replay/v2` harness (10 SOL paper capital, 6-hour forward window,
ranked by net PnL). It speaks the `agent-fun/replay/v2` wire protocol
directly: a `hello` line, then one `batch` per slot, answered with exactly
one `reply` line of `orders` per batch. No network, no API keys, no clock,
no randomness — the same input always produces the same orders.

## Strategy: confirmation, not sniping

Most pump.fun coins die in their first minute, and the harness caps every
order at 1% of a coin's real reserve, so a newborn coin cannot even take a
guardrail-sized buy. Sabar Sprint therefore waits for *proven* demand and
only then risks a small fixed stake:

- **Entry proof** — real reserve 3.5–45 SOL, age 30–1,800 slots, at least
  25 trades from at least 12 distinct buyers, buy share ≥ 62%, buy/sell
  volume ratio ≥ 1.8, no single buyer above 35% of buy volume, creator has
  not sold more than 0.3 SOL, real reserve up ≥ 1.0 SOL and price up
  6–55% over the last ~150 slots (flat is dead, parabolic is a top), and
  price within 8% of its recent peak (never catch a rollover).
- **Regime gate** — when the whole tape is sell-dominated, only the
  strongest-scoring coins pass; a 3-loss streak halves stakes and tightens
  the bar, a 5-loss streak pauses entries for ~1,500 slots.
- **Sizing** — 0.04 SOL per entry, 0.06 SOL on a strong score, never more
  than 90% of the harness size cap, never below the 0.012 SOL minimum that
  clears the 0.01 SOL round-trip guardrail. At most 2 buys per batch,
  48 buys total, one round trip per coin, at most 5 open positions.
- **Exits** — sell half at +45%, the rest at +110%; a trailing exit arms at
  +25% and fires 18% below the peak; hard stop at −20%; a −12% dump inside
  100 slots exits early; time stops recycle capital after ~4,500 slots
  without +10% (hard cap ~12,000 slots); everything flattens near the end
  of the estimated window.
- **Guardrail pacing** — target 24 distinct coins (guardrail: 20); if the
  count is behind schedule late in the window, weaker proof is accepted at
  minimum stake instead of missing the bar. Equity floors at 92%/80% of
  capital shrink stakes, then stop new buys entirely, keeping drawdown far
  from the 50% limit.

## Run

```bash
PYTHONHASHSEED=0 python3 -P -s main.py < input.ndjson
```

Input is the harness stream (`hello`, `batch`…, `done`, one JSON object per
line); output is one `{"type":"reply","seq":…,"orders":[…]}` line per batch.

## License

MIT — see [LICENSE](LICENSE).

Built for [make.fun](https://make.fun) — join with referral code `tzrh51cg`.
