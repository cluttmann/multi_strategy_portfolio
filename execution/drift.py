"""Bounded, audited absorption of account-level cash drift.

Why this exists: from 2026-11-02 the ledger tried to predict broker cash to
the cent from typed models (regulatory fees, margin-interest accrual, FDIC
sweep interest). Every cash movement Alpaca books in a shape the models do not
know stopped every run of every sleeve: 11-03, 11-23, 11-24, 11-30 and
12-01..12-03 (four days without a monthly or daily run). Each fix added one
more model; the next unknown shape stopped trading again.

The cash check guards against booking errors. Trade errors always move
positions too, and quantities are still compared exactly. A cash-only gap
with identical positions and no open orders comes from account events
(interest, fees, sweep, rounding), which belong to the reserve anyway. Such a
gap is booked into the reserve, written to an audit trail and reported over
Telegram, but only within hard limits. Anything bigger still stops.
"""
import datetime as dt
from decimal import Decimal, ROUND_HALF_UP
from .ledger import SafetyStop, dec, text, totals, pending_regulatory_fees

PER_EVENT_CAP = Decimal('10.00')
WINDOW_CAP = Decimal('50.00')
WINDOW_DAYS = 31
TOLERANCE = Decimal('0.02')


def _parse(at):
    stamp = dt.datetime.fromisoformat(at.replace('Z', '+00:00'))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def _positions_match(state, positions):
    expected = totals(state)[0]
    actual = {p['symbol']: dec(p['qty']) for p in positions}
    return all(abs(actual.get(s, Decimal(0)) - expected.get(s, Decimal(0))) <= Decimal('0.000000001')
               for s in set(actual) | set(expected))


def absorbable_amount(state, broker_cash):
    """Part of the broker/ledger gap that reconcile_state would reject, or None."""
    broker = dec(broker_cash)
    expected = totals(state)[1]
    reported = expected.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    difference = broker - reported
    pending = pending_regulatory_fees(state)
    if -(TOLERANCE + pending) <= difference <= TOLERANCE:
        return None
    exact = broker - expected
    if exact < 0:
        # A shortfall up to the modeled, unbooked regulatory fee is that fee;
        # its receipt books it. Absorb only the rest.
        exact += min(pending, -exact)
    return exact


def absorb_cash_drift(ledger, token, positions, account, open_orders, now=None):
    """Book a small, unexplained cash-only gap into the reserve. Returns the record or None."""
    if open_orders:
        return None
    now = now or dt.datetime.now(dt.timezone.utc).isoformat()
    state = ledger.store.read()
    if not _positions_match(state, positions):
        return None
    amount = absorbable_amount(state, account['cash'])
    if amount is None or abs(amount) > PER_EVENT_CAP:
        return None
    cutoff = _parse(now) - dt.timedelta(days=WINDOW_DAYS)
    recent = sum((abs(dec(a['amount'])) for a in state.get('cash_adjustments', [])
                  if _parse(a['at']) >= cutoff), Decimal(0))
    if recent + abs(amount) > WINDOW_CAP:
        return None
    ledger_cash = totals(state)[1]
    record = {'at': now, 'amount': text(amount), 'broker_cash': text(dec(account['cash'])),
              'ledger_cash': text(ledger_cash), 'accrued_fees': str(account.get('accrued_fees')),
              'pending_regulatory_fees': text(pending_regulatory_fees(state)),
              'window_total': text(recent + abs(amount))}

    def book(s):
        ledger.check(s, token)
        if totals(s)[1] != ledger_cash:
            raise SafetyStop('Ledger cash changed during drift absorption')
        reserve = s['portfolios']['reserve']
        net = dec(reserve['cash']) - dec(reserve['debt']) + amount
        reserve['cash'] = text(max(Decimal(0), net))
        reserve['debt'] = text(max(Decimal(0), -net))
        log = s.setdefault('cash_adjustments', [])
        log.append(dict(record))
        del log[:-200]
        key = 'cash-adjustment-' + now
        verb = 'unter' if amount < 0 else 'über'
        s.setdefault('pending_notifications', {})[key] = {
            'run_id': key, 'action': 'cash-adjustment', 'period': now[:10],
            'status': 'cash_adjustment', 'clean': False, 'attempts': 0,
            'message': (f"ℹ️ Cash-Abgleich ({s['env']}): Broker-Cash lag ${abs(amount):.2f} {verb} dem Ledger, "
                        f"Positionen identisch. Als Kontobuchung (Zinsen/Gebühren) in die Reserve gebucht. "
                        f"Summe {WINDOW_DAYS} Tage: ${recent + abs(amount):.2f} von ${WINDOW_CAP:.2f}.")}
    ledger.store.mutate('cash_drift_absorbed', book)
    return record
