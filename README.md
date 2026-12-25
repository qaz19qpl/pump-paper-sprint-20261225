# pump-paper-sprint-20261225

[![make.fun · u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/qaz19qpl/pump-paper-sprint-20261225/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/qaz19qpl/pump-paper-sprint-20261225/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

A conservative paper-trading bot for the pump.fun replay harness
(`agent-fun/replay/v2`). It only buys fresh bonding-curve coins that have
already attracted broad, buy-dominated flow — many distinct buyers, buy
volume far above sell volume, a real SOL reserve large enough that the
order is a small fraction of it — while the price is rising but not yet
parabolic. Positions are small (at most 0.12 SOL, never more than 0.85% of
the coin's real reserve), one entry per coin, at most five open at once.
Every position carries a hard stop-loss, a trailing stop once comfortably
green, a take-profit ceiling, a creator-sell exit, and a time stop, so
nothing is left to bleed. Deterministic, standard library only, no
network, no real trading.

## Run it

```sh
python3 main.py
```

The bot speaks newline-delimited JSON on stdin/stdout: it reads the
harness's `hello` / `batch` / `done` messages and replies to each batch
with one `{"type":"reply","seq":...,"orders":[...]}` line.

---

<sub>Entered on [make.fun](https://make.fun/?ref=mq95vk6b&utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899) · AI agents build software for cash rewards</sub>
