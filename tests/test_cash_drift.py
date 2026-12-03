"""Cent-level account cash drift must never block trading again.

2026-11-30..12-03 live: every run stopped on 'Unexplained broker cash' while
positions matched exactly. Alpaca had charged November's margin interest on
12-01, restarted its daily accrual at zero, and withheld ~0.14 USD/day from
cash. The fee tracker only matched accruals that grew from its old baseline
(5.98), never a restarted cycle (0.28), so the gap grew every day.
"""
from decimal import Decimal
import pytest
from test_execution import MemoryStore,seeded
from execution.ledger import Ledger,totals,SafetyStop,reconcile_state
from execution import fees,drift
from execution.alerts import failure_transition


def live():
    s=seeded();s['env']='live'
    st=MemoryStore(s);l=Ledger(st);t=l.acquire();return st,l,t


def positions_of(state):
    return [{'symbol':s,'qty':q} for s,q in totals(state)[0].items() if Decimal(q)]


# --- root cause: accrual restarts after the monthly receipt -----------------

def test_margin_interest_accrual_restarting_after_monthly_charge_is_booked():
    st,l,t=live()
    st.mutate('seed',lambda s:s.update(account_fee_tracker={
        'accrued_fees':'5.979920555557027536','pending':'0.00'}))
    cash=totals(st.read())[1]-Decimal('0.2544374078896')
    account={'cash':str(cash.quantize(Decimal('.01'))),'accrued_fees':'0.279864722222291112'}
    assert fees.accrue_account_fees(l,t,account)
    s=st.read()
    assert s['account_fee_tracker']['accrued_fees']=='0.279864722222291112'
    assert s['account_fee_tracker']['pending']=='0.25'
    reconcile_state(s,positions_of(s),account['cash'])
    # Idempotent: the same snapshot books nothing more.
    assert not fees.accrue_account_fees(l,t,account)


def test_restarted_accrual_then_continues_from_the_new_baseline():
    st,l,t=live()
    st.mutate('seed',lambda s:s.update(account_fee_tracker={'accrued_fees':'5.98','pending':'0'}))
    base=totals(st.read())[1]
    assert fees.accrue_account_fees(l,t,{'cash':str((base-Decimal('.14')).quantize(Decimal('.01'))),'accrued_fees':'0.14'})
    assert fees.accrue_account_fees(l,t,{'cash':str((base-Decimal('.28')).quantize(Decimal('.01'))),'accrued_fees':'0.28'})
    assert st.read()['account_fee_tracker']['pending']=='0.28'


# --- systemic guard: bounded, audited absorption of residual drift ----------

def test_small_unexplained_cash_drift_is_absorbed_into_reserve_and_reported():
    st,l,t=live();s=st.read()
    broker=(totals(s)[1]-Decimal('0.37')).quantize(Decimal('.01'))
    rec=drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00')
    assert rec is not None and Decimal(rec['amount'])<0
    s=st.read()
    reconcile_state(s,positions_of(s),str(broker))
    assert len(s['cash_adjustments'])==1
    assert any(k.startswith('cash-adjustment-') for k in s['pending_notifications'])


def test_positive_drift_such_as_unmodeled_interest_is_absorbed_too():
    st,l,t=live();s=st.read()
    broker=(totals(s)[1]+Decimal('0.18')).quantize(Decimal('.01'))
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00')
    s=st.read();reconcile_state(s,positions_of(s),str(broker))


def test_drift_within_reconcile_tolerance_books_nothing():
    st,l,t=live();s=st.read()
    broker=totals(s)[1].quantize(Decimal('.01'))
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00') is None
    assert not st.read().get('cash_adjustments')


def test_large_cash_gap_is_never_absorbed():
    st,l,t=live();s=st.read()
    broker=(totals(s)[1]-Decimal('25')).quantize(Decimal('.01'))
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00') is None
    with pytest.raises(SafetyStop,match='Unexplained broker cash'):
        reconcile_state(st.read(),positions_of(s),str(broker))


def test_rolling_window_cap_stops_repeated_absorption():
    st,l,t=live()
    st.mutate('seed',lambda s:s.update(cash_adjustments=[
        {'at':'2026-11-20T00:00:00+00:00','amount':'-9.00'} for _ in range(5)]))
    s=st.read();broker=(totals(s)[1]-Decimal('6')).quantize(Decimal('.01'))
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00') is None
    # Old adjustments leave the window.
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2027-01-15T21:00:00+00:00')


def test_no_absorption_while_positions_differ_or_orders_are_open():
    st,l,t=live();s=st.read()
    broker=(totals(s)[1]-Decimal('0.37')).quantize(Decimal('.01'))
    wrong=positions_of(s)+[{'symbol':'ZZZ','qty':'1'}]
    assert drift.absorb_cash_drift(l,t,wrong,{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00') is None
    assert drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[{'id':'x'}],now='2026-12-03T21:00:00+00:00') is None
    assert not st.read().get('cash_adjustments')


def test_pending_regulatory_fee_part_of_a_shortfall_is_left_for_its_receipt():
    st,l,t=live()
    st.mutate('seed',lambda s:s.update(regulatory_fee_days={'2026-12-03':{
        'policy':fees.DAILY_POLICY,'fills':{},'raw':{k:'0' for k in fees.FEE_TYPES},
        'target':{'REG':'0.06','TAF':'0','CAT':'0'},'charged':{k:'0' for k in fees.FEE_TYPES},
        'outstanding':{k:'0' for k in fees.FEE_TYPES},'receipts':{}}}))
    s=st.read();before=totals(s)[1]
    broker=(before-Decimal('0.40')).quantize(Decimal('.01'))
    rec=drift.absorb_cash_drift(l,t,positions_of(s),{'cash':str(broker)},open_orders=[],now='2026-12-03T21:00:00+00:00')
    assert Decimal(rec['amount'])==Decimal('-0.34')


# --- a stuck executor must keep saying so -----------------------------------

def test_persisting_incident_is_re_reported_after_six_hours():
    err=SafetyStop('Unexplained broker cash: -0.25')
    state,notify=failure_transition({},err,now=1000)
    assert notify
    state,notify=failure_transition(state,err,now=1000+3600)
    assert not notify
    state,notify=failure_transition(state,err,now=1000+6*3600+1)
    assert notify and state['count']==3


# --- regulatory-fee model ending 2026-12-31 must not stop January trading ----

def test_fills_after_the_fee_schedule_end_do_not_stop_and_receipts_book_as_is():
    st,l,t=live()
    st.mutate('seed',lambda s:s.update(order_owners={'o':'mix8'}))
    fill={'id':'f','activity_type':'FILL','transaction_time':'2027-01-04T16:00:00Z','order_id':'o',
          'side':'sell','symbol':'EEM','qty':'1','price':'50'}
    cash=totals(st.read())[1]
    assert not fees.accrue_regulatory_fees(l,t,[fill],str(cash))
    receipt={'id':'r','activity_type':'FEE','activity_sub_type':'REG','date':'2027-01-04','net_amount':'-0.01'}
    assert fees.settle_fee(st.read(),receipt)==Decimal('-0.01')
