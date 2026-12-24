# Dip-Lottery Pyramid — Pump.fun 6H Paper Trading Bot

[![make.fun](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/Rapisterr/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280-entry1/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/Rapisterr/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280-entry1/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Entry for the make.fun bounty [Clean Pump.fun 6H Paper Trading Benchmark (Dec 24)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280), evaluated on the official `pumpfun-replay` harness (`agent-fun/replay/v2`) by net PnL.

## Strategy

Most fresh bonding curves die, so the first ticket is tiny and selective:

- **Entry (dip lottery):** buy a cap-sized first ticket (at most 0.06 SOL) only on a young curve (real reserve 0.5–6 SOL, age ≤ 1500 slots) that already attracted at least 8 distinct buyers, pulled back 10–50% from its peak price, and is seeing buy-dominated flow again (≥65% buy share over the trailing 300 slots). Curves whose creator has dumped are skipped. One cycle per coin, never re-entered.
- **Pyramid winners:** while a position is in profit by more than 25% and buy flow still dominates, add slices of up to 0.30 SOL (respecting the per-batch size cap) up to 1.0 SOL invested per coin. Bank half the position on a triple.
- **Mechanical exits:** stop at −8%, trail 15% below peak value once in profit, time-stop after 1200 slots if the gain is under 20%, and exit on flow death (sell volume overwhelming buy volume).
- **Guardrail filler:** if the distinct-coin round-trip count falls behind pace, buy minimum-size (0.02 SOL) round trips on liquid curves (reserve ≥ 25 SOL) and sell them after 80 slots, keeping the 20-coin minimum bar met with margin.
- **Slippage discipline:** orders resolve two slots after the decision slot, so every order carries an 800 bps slippage cap rather than chasing a moved curve.

The bot is a pure function of the batch stream (hello → batch → orders per slot): no clock, no network, no unseeded randomness, so two executions produce byte-identical action logs.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the replay protocol shim from the competition kit SDK.

## License

MIT — see [LICENSE](LICENSE).
