# Cash drift: typed models first, bounded absorption second (2026-12-03)

Quantities are reconciled exactly; cash is not predicted to the cent any more.
From 2026-11-02 every Alpaca cash event in an unmodeled shape (regulatory-fee
rounding, daily margin-interest withholding, FDIC sweep interest in `qty`, the
accrual restarting after the monthly `INT/MGN` charge) stopped every run of
every sleeve: 11-03, 11-23, 11-24, 11-30 and 12-01..12-03, four days without a
monthly or daily run and one Telegram message for 400 failures.

`Executor.recover` now runs the typed models (`execution/fees.py`), then
`execution/drift.py`: a cash-only gap with identical positions (read before
and after the account snapshot) and no open broker order is booked to the
reserve, appended to `cash_adjustments` and reported over Telegram. Limits:
10 USD per event and 50 USD per rolling 31 days. Any larger gap, any position
difference or any open order still raises `Unexplained broker cash` as before.
A persisting incident is re-reported every six hours.

The margin-interest tracker treats `accrued_fees` falling below its baseline
as a new monthly cycle counted from zero (`account_fee_tracker.cycles`).
Fills and fee receipts after `DAILY_END` (2026-12-31) are not modeled and no
longer stop trading; receipts book as plain cash, withholding is drift.
