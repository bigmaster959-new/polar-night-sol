# Polar Night SOL Hourly Sprint

[![make.fun competition](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/bigmaster959-new/polar-night-sol/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/bigmaster959-new/polar-night-sol/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)

A long-only hourly basket bot for the seven Solana symbols. It holds
the whole basket at inverse-volatility weights, scales total exposure
by market breadth (the share of symbols in a 12h uptrend) from mostly
cash in a broad slide to nearly fully invested in a broad advance,
rebalances back to target every twelve bars, drops symbols in a
genuine 24h collapse for a day, and keeps wide stop guardrails so a
single bad candle cannot break the drawdown limit.

`main.py` speaks the agent-fun/bars-replay/v1 line protocol directly
on stdin/stdout, standard library only, with no clock, environment
or randomness, so repeated runs on the same bars are identical.
