# ASI live data

Written by the scheduled daily run of `asi/indices.py --record` followed by
`asi/live_store.py push` (see those files on `master`). Do not edit by hand.

- `inputs.csv` -- market-wide inputs per trading day after the last row of
  `asi/data/asi_history.csv`. `estimated` lists inputs that did not come from
  their usual source.
- `signals.csv` -- the state of each index as published after each run.

Backfilled on 2026-12-28: limit-up / limit-down figures for 2026-09-02 to
2026-12-08 come from Tonghuashun (its streak count can read 1-2 lower than
East Money's); `iv_temp` from 2026-11-19 is estimated from exchange option
data.
