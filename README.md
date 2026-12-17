# Six-Hour Flow Rider

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![make.fun rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nguyenhuong74/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![make.fun reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nguyenhuong74/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(6-hour pump.fun bonding-curve replay, 10 SOL paper capital). No real funds,
no network, no wallet: it only answers the harness's stdin/stdout protocol.

## Strategy

Local replay on the kit's dev dataset showed that chasing broad momentum on
mid/large curves loses steadily to fees and local tops, while small clips on
young, still-small curves with broad buying had positive skew. So the bot:

- **Enters** only young curves (1–8 SOL real reserve) where the last ~160
  slots show broad net buying: at least 5 distinct buyers, net buy flow of
  0.5+ SOL, buys at least 62% of flow, price confirming (+3% to +55% over
  the window) and not already dumping from its window peak.
- **Sizes** clips at 0.10 SOL target, further capped by the harness curve
  cap (1% of real reserve) and 10% of free cash; at most 5 open positions
  and 60 entries per window to bound fee drag.
- **Exits** on a -15% stop-loss, a +100% take-profit (the rare runner pays
  for the rugs), a trailing stop armed at +50% that exits 25% below the
  best mark, a ~12-minute time stop, or when a held coin goes quiet.
- **Pace fallback:** if entries fall behind the pace needed for the
  20-round-trip guardrail, filters relax (wider reserve band, fewer buyers,
  less flow) and clips shrink, rather than failing the guardrail.

Everything is deterministic: no clock, no randomness, no environment reads,
so both graded executions produce identical action logs.

## Run

The grader runs it as `python3 -P -s main.py` (Python 3.13, standard library
only). `vendor/makefun_bot.py` is the kit's protocol shim, vendored as its
own instructions direct. To smoke-test locally, pipe newline-delimited
`hello` / `batch` / `done` JSON messages (agent-fun/replay/v2) to stdin and
read one reply line per batch on stdout:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py < messages.ndjson
```

## License

MIT — see `LICENSE`.
