import copy
from decimal import Decimal
import pytest
from execution.ledger import Ledger, SafetyStop, new_state, apply_order, reconcile_state

class MemoryStore:
    def __init__(self, state): self.state=copy.deepcopy(state); self.events=[]
    def read(self): return copy.deepcopy(self.state)
    def mutate(self, kind, fn):
        candidate=self.read(); result=fn(candidate)
        self.state=candidate; self.events.append((kind,copy.deepcopy(candidate)))
        return result

def seeded():
    return new_state('account','paper', {'aaa':{'UBT':'60'},'mix8':{'UBT':'40'}},
                     {'aaa':'0','mix8':'0','reserve':'100'}, {}, '2026-09-25T19:00:00Z')

def order(qty='15',filled='15',status='filled'):
    return dict(id='broker-1',client_order_id='cid',symbol='UBT',side='sell',qty=qty,
                filled_qty=filled,filled_avg_price='10',status=status)

def test_shared_sale_and_duplicate_fill_never_consume_other_owner():
    s=seeded(); row=dict(strategy='mix8',symbol='UBT',side='sell',qty='15',client_order_id='cid',booked_qty='0',booked_value='0')
    apply_order(s,row,order())
    apply_order(s,row,order())
    assert s['portfolios']['aaa']['positions']['UBT']=='60'
    assert s['portfolios']['mix8']['positions']['UBT']=='25'
    assert s['portfolios']['mix8']['cash']=='150'

def test_partial_then_cancel_books_only_confirmed_execution():
    s=seeded(); row=dict(strategy='mix8',symbol='UBT',side='sell',qty='15',client_order_id='cid',booked_qty='0',booked_value='0')
    apply_order(s,row,order(filled='4',status='partially_filled'))
    apply_order(s,row,order(filled='6',status='canceled'))
    assert s['portfolios']['mix8']['positions']['UBT']=='34'
    assert s['portfolios']['mix8']['cash']=='60'
    with pytest.raises(SafetyStop): apply_order(s,row,order(filled='4'))

def test_cannot_sell_another_strategys_shares():
    store=MemoryStore(seeded()); ledger=Ledger(store, clock=lambda:100)
    token=ledger.acquire()
    with pytest.raises(SafetyStop):
        ledger.start(token,dict(action='test',period='2026-09-25',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='41',limit_price='10')]))
    assert store.read()['active'] is None

def test_reconcile_fails_on_unknown_quantity_or_cash():
    s=seeded()
    reconcile_state(s,[dict(symbol='UBT',qty='100')],'100')
    with pytest.raises(SafetyStop): reconcile_state(s,[dict(symbol='UBT',qty='101')],'100')
    with pytest.raises(SafetyStop): reconcile_state(s,[dict(symbol='UBT',qty='100')],'101')


@pytest.mark.parametrize('expected,actual,accepted', [
    ('-1073.8629835556104','-1073.84',True),
    ('1073.8629835556104','1073.84',True),
    ('100.004','100.02',True), ('100.004','100.03',False),
    ('100.005','99.99',True), ('100.005','99.98',False),
    ('-100.005','-99.99',True), ('-100.005','-99.98',False),
])
def test_cash_reconciliation_uses_reported_cent_precision(expected,actual,accepted):
    s=new_state('account','live',{}, {'reserve':expected}, {}, '2026-11-02T00:00:00Z')
    before=copy.deepcopy(s)
    if accepted:
        result=reconcile_state(s,[],actual)
        assert abs(Decimal(result['cash_difference_cents']))<=Decimal('.02')
        assert Decimal(result['cash_rounding'])==Decimal(actual)-Decimal(expected)
    else:
        with pytest.raises(SafetyStop,match='Unexplained broker cash'):
            reconcile_state(s,[],actual)
    assert s==before


def test_cash_reconciliation_rejects_subcent_broker_balance():
    s=new_state('account','live',{}, {'reserve':'100'}, {}, '2026-11-02T00:00:00Z')
    with pytest.raises(SafetyStop,match='Broker cash is not cent-rounded'):
        reconcile_state(s,[],'100.001')

def test_stale_worker_is_fenced_and_active_intent_survives_takeover():
    now=[100]; store=MemoryStore(seeded()); ledger=Ledger(store,clock=lambda:now[0])
    a=ledger.acquire(); ledger.start(a,dict(action='test',period='2026-09-25',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='10')]))
    now[0]=1000; b=ledger.acquire()
    with pytest.raises(SafetyStop): ledger.mark_submitting(a,0)
    ledger.mark_submitting(b,0)
    assert store.read()['active']['orders'][0]['status']=='submitting'

def test_run_funding_is_once_and_completed_period_cannot_replay():
    store=MemoryStore(seeded()); l=Ledger(store,clock=lambda:100); t=l.acquire()
    plan=dict(action='monthly',period='2026-09',funding={'mix8':'50'},orders=[])
    l.start(t,plan); l.start(t,plan)
    assert store.read()['portfolios']['mix8']['cash']=='50'
    l.complete(t); l.start(t,plan)
    assert store.read()['portfolios']['mix8']['cash']=='50'
    assert store.read()['active'] is None

from execution.broker import Executor

class FakeBroker:
    def __init__(self): self.orders={}; self.submits=0; self.lost=False
    def clock(self): return {'is_open':True}
    def open_orders(self): return [o for o in self.orders.values() if o['status'] not in ('filled','canceled')]
    def by_client_id(self,cid): return self.orders.get(cid)
    def submit(self,row):
        self.submits+=1
        o=dict(id='broker-1',client_order_id=row['client_order_id'],symbol=row['symbol'],side=row['side'],
               qty=row['qty'],filled_qty=row['qty'],filled_avg_price='10',status='filled')
        self.orders[row['client_order_id']]=o
        if self.lost: self.lost=False; raise TimeoutError('response lost after broker acceptance')
        return o
    def positions(self): return [dict(symbol='UBT',qty=str(100-sum(Decimal(o['filled_qty']) for o in self.orders.values())))]
    def account(self): return {'cash':str(100+sum(Decimal(o['filled_qty'])*10 for o in self.orders.values())),'id':'account'}
    def activities(self,after): return []

def test_accepted_order_with_lost_response_recovers_without_second_post():
    store=MemoryStore(seeded()); broker=FakeBroker(); broker.lost=True
    ex=Executor(Ledger(store),broker)
    plan=dict(action='test',period='2026-09-25',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='9')])
    with pytest.raises(TimeoutError): ex.run(plan)
    ex.run(plan)
    assert broker.submits==1
    assert store.read()['portfolios']['mix8']['positions']['UBT']=='38'
    ex.run(plan)
    assert broker.submits==1

def test_unresolved_submission_is_never_reposted_or_skipped():
    store=MemoryStore(seeded()); broker=FakeBroker(); l=Ledger(store)
    t=l.acquire(); l.start(t,dict(action='test',period='2026-09-25',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='9')]))
    l.mark_submitting(t,0); l.release(t)
    with pytest.raises(SafetyStop,match='ambiguous'): Executor(l,broker).run(None)
    assert broker.submits==0


def test_partial_fill_at_cancel_then_late_fill_still_books_exactly_once():
    s=seeded(); row=dict(strategy='mix8',symbol='UBT',side='sell',qty='15',client_order_id='cid',booked_qty='0',booked_value='0')
    apply_order(s,row,order(filled='3',status='canceled'))
    apply_order(s,row,order(filled='5',status='canceled'))
    assert s['portfolios']['mix8']['cash']=='50'
    assert s['portfolios']['aaa']['positions']['UBT']=='60'


def test_market_closes_during_planning_does_not_reserve_money():
    store=MemoryStore(seeded()); broker=FakeBroker();broker.clock=lambda:{'is_open':False}
    ex=Executor(Ledger(store),broker)
    p=dict(action='test',period='2026-09-25',funding={'mix8':'10'},orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='9')])
    assert ex.run(p)['status']=='awaiting_market'
    assert store.read()['active'] is None
    assert store.read()['portfolios']['mix8']['cash']=='0'

from execution.broker import sync_activities

def test_cash_event_books_once_and_unknown_manual_fill_stops():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    a={'id':'div1','activity_type':'DIV','net_amount':'10','date':'2026-09-25'}
    sync_activities(l,t,[a]);sync_activities(l,t,[a])
    assert store.read()['portfolios']['reserve']['cash']=='110'
    with pytest.raises(SafetyStop,match='Unattributed'):
        sync_activities(l,t,[{'id':'fillx','activity_type':'FILL','order_id':'manual'}])

def test_firestore_write_failure_prevents_order_submission():
    store=MemoryStore(seeded());broker=FakeBroker();l=Ledger(store)
    original=store.mutate
    def broken(kind,fn):
        if kind=='intent':raise RuntimeError('database offline')
        return original(kind,fn)
    store.mutate=broken
    p=dict(action='test',period='2026-09-25',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='9')])
    with pytest.raises(RuntimeError,match='database offline'):Executor(l,broker).run(p)
    assert broker.submits==0

def test_competing_executor_cannot_acquire_a_live_lease():
    store=MemoryStore(seeded());first=Ledger(store);second=Ledger(store)
    first.acquire()
    with pytest.raises(SafetyStop,match='Another executor'):second.acquire()


def test_deposit_pays_attributed_debt_and_preserves_drawdown_ratio():
    s=seeded();s['portfolios']['reserve']['cash']='0'
    s['portfolios']['mix8']['debt']='100'
    s['portfolios']['mix8']['metadata']['peak_nav']='400'
    # Mix8 40 shares * 10 - 100 debt = 300 NAV, 25% below peak.
    st=MemoryStore(s);l=Ledger(st);t=l.acquire()
    sync_activities(l,t,[{'id':'deposit','activity_type':'CSD','date':'2026-09-25','net_amount':'50'}],marks={'UBT':'10'})
    assert st.read()['portfolios']['mix8']['debt']=='50'
    assert st.read()['portfolios']['reserve']['cash']=='0'
    peak=Decimal(st.read()['portfolios']['mix8']['metadata']['peak_nav'])
    assert abs(Decimal('350')/peak-Decimal('.75'))<Decimal('.00000001')


def test_stale_persisted_plan_cannot_submit_new_orders():
    store=MemoryStore(seeded());broker=FakeBroker();l=Ledger(store)
    t=l.acquire();l.start(t,dict(action='old',period='2026-09-24',planned_at='2026-09-24T12:00:00Z',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='2',limit_price='9')]))
    l.release(t)
    # Since 2026-11-23 the stale rows are dropped (never submitted) instead of
    # blocking every later run.
    assert Executor(l,broker).run()=={'status':'reconciled'}
    assert broker.submits==0
    s=store.read()
    assert s['active'] is None and s['abandoned_plans'][-1]['dropped'][0]['symbol']=='UBT'


def test_partly_filled_stale_daily_plan_is_abandoned_and_rebuilt_with_new_order_ids():
    store=MemoryStore(seeded());broker=FakeBroker();l=Ledger(store)
    t=l.acquire()
    l.start(t,dict(action='daily',period='2026-11-23',planned_at='2026-11-23T20:52:00Z',
                   orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='1',limit_price='9'),
                           dict(strategy='aaa',symbol='UBT',side='sell',qty='2',limit_price='9')]))
    def fill_first(s):
        s['active']['orders'][0]['status']='filled'
    store.mutate('test_fill',fill_first)
    old_id=store.read()['active']['id']
    log=l.abandon_unsubmitted(t,'test')
    assert log['dropped']==[{'strategy':'aaa','symbol':'UBT','side':'sell','qty':'2'}]
    assert store.read()['active'] is None
    l.start(t,dict(action='daily',period='2026-11-23',planned_at='2026-11-23T20:56:00Z',
                   orders=[dict(strategy='aaa',symbol='UBT',side='sell',qty='2',limit_price='9')]))
    new=store.read()['active']
    assert new['id']!=old_id and new['orders'][0]['client_order_id'].startswith(f"se-{new['id']}")


def test_abandon_refuses_plan_with_submitted_orders():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    l.start(t,dict(action='daily',period='2026-11-23',orders=[dict(strategy='mix8',symbol='UBT',side='sell',qty='1',limit_price='9')]))
    l.mark_submitting(t,0)
    with pytest.raises(SafetyStop,match='submitted'):l.abandon_unsubmitted(t,'test')


def test_reconcile_tolerates_cash_shortfall_up_to_pending_regulatory_fee():
    from execution.ledger import reconcile_state
    s=seeded();s['portfolios']['reserve']['cash']='42.4573'
    s['regulatory_fee_days']={'2026-11-23':{'target':{'REG':'0.03','TAF':'0.02','CAT':'0.01'},
                                            'charged':{'REG':'0','TAF':'0','CAT':'0'}}}
    pos=[{'symbol':'UBT','qty':'100'}]
    reconcile_state(s,pos,'42.42')           # 2026-11-23 live: -0.037 with 0.06 pending
    with pytest.raises(SafetyStop,match='Unexplained broker cash'):
        reconcile_state(s,pos,'42.37')       # beyond pending + 2 cents
    with pytest.raises(SafetyStop,match='Unexplained broker cash'):
        reconcile_state(s,pos,'42.49')       # surplus is never a fee
    s['regulatory_fee_days']['2026-11-23']['charged']={'REG':'0.03','TAF':'0.02','CAT':'0.01'}
    with pytest.raises(SafetyStop,match='Unexplained broker cash'):
        reconcile_state(s,pos,'42.42')       # nothing pending: old 2-cent rule


def test_broker_nanosecond_migration_timestamp_replays_utc_midnight_fees():
    s=seeded()
    s['started_at']='2026-09-25T15:55:42.978124906-04:00'
    s['activity_through']='2026-09-25T19:58:59.123456789Z'
    broker=FakeBroker();queries=[]
    broker.activities=lambda after:queries.append(after) or []
    result=Executor(Ledger(MemoryStore(s)),broker).run()
    assert result=={'status':'reconciled'}
    assert queries==['2026-09-25T00:00:00+00:00']
    assert broker.submits==0


def test_live_recover_reconciles_daily_accrued_fee_without_order():
    state=seeded();state['env']='live'
    state['account_fee_tracker']={'accrued_fees':'5.23','pending':'5.23'}
    broker=FakeBroker()
    broker.account=lambda:{'id':'account','cash':'99.76','accrued_fees':'5.47'}
    store=MemoryStore(state);executor=Executor(Ledger(store),broker)
    assert executor.run()=={'status':'reconciled'}
    assert executor.run()=={'status':'reconciled'}
    assert store.read()['portfolios']['reserve']['cash']=='99.76'
    assert broker.submits==0


def test_account_interest_matches_despite_cent_drift_from_fee_model():
    """2026-11-24 live: broker debited 0.71 interest (accrual +0.7125); the
    ledger sat 1.7 cents below broker cash, saw 0.69, and every run stopped."""
    from execution.ledger import totals
    state=seeded();state['env']='live'
    state['portfolios']['reserve']['cash']='1924.3428'
    state['account_fee_tracker']={'accrued_fees':'4.5586','pending':'4.54'}
    broker=FakeBroker()
    broker.account=lambda:{'id':'account','cash':'1923.65','accrued_fees':'5.2711'}
    store=MemoryStore(state);executor=Executor(Ledger(store),broker)
    assert executor.run()=={'status':'reconciled'}
    assert abs(totals(store.read())[1]-Decimal('1923.65'))<Decimal('0.01')


def test_account_interest_gap_beyond_three_cents_is_absorbed_and_reported():
    # Until 2026-12-03 this stopped every run. Positions match and no order is
    # open, so the cash-only drift is booked to the reserve and reported.
    state=seeded();state['env']='live'
    state['portfolios']['reserve']['cash']='1924.3428'
    state['account_fee_tracker']={'accrued_fees':'4.5586','pending':'4.54'}
    broker=FakeBroker()
    broker.account=lambda:{'id':'account','cash':'1923.55','accrued_fees':'5.2711'}
    store=MemoryStore(state)
    Executor(Ledger(store),broker).run()
    assert store.read()['cash_adjustments'][-1]['amount']=='-0.7928'


def test_account_cash_gap_above_the_drift_cap_still_stops():
    state=seeded();state['env']='live'
    state['portfolios']['reserve']['cash']='1924.3428'
    state['account_fee_tracker']={'accrued_fees':'4.5586','pending':'4.54'}
    broker=FakeBroker()
    broker.account=lambda:{'id':'account','cash':'1900.00','accrued_fees':'5.2711'}
    with pytest.raises(SafetyStop,match='Unexplained broker cash'):
        Executor(Ledger(MemoryStore(state)),broker).run()


def _sweep(net='0',qty='0.18'):
    return {'id':'swp-nov','activity_type':'INT','activity_sub_type':'SWP','date':'2026-11-30',
            'net_amount':net,'qty':qty,'symbol':'SWEEPFDIC','description':'November 2026 Sweep'}

def test_sweep_interest_with_zero_net_amount_books_qty_once():
    # 2026-11-30: Alpaca credited 0.18 sweep interest as net_amount 0, qty 0.18.
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    sync_activities(l,t,[_sweep()]);sync_activities(l,t,[_sweep()])
    assert Decimal(store.read()['portfolios']['reserve']['cash'])==Decimal('100.18')
    # Alpaca later filling net_amount with the same dollars is not new cash.
    sync_activities(l,t,[_sweep(net='0.18')])
    assert Decimal(store.read()['portfolios']['reserve']['cash'])==Decimal('100.18')

def test_sweep_interest_already_ingested_as_zero_is_repaired():
    s=seeded();s['activity_ids']=['swp-nov']
    store=MemoryStore(s);l=Ledger(store);t=l.acquire()
    sync_activities(l,t,[_sweep()])
    assert Decimal(store.read()['portfolios']['reserve']['cash'])==Decimal('100.18')
    assert store.read()['activity_ids'].count('swp-nov')==1

def test_sweep_interest_repays_reserve_debt_and_zero_sweep_is_noop():
    s=seeded();s['portfolios']['reserve'].update(cash='0',debt='0.67')
    store=MemoryStore(s);l=Ledger(store);t=l.acquire()
    sync_activities(l,t,[_sweep(qty='0')])
    assert store.read()['portfolios']['reserve']['debt']=='0.67'
    sync_activities(l,t,[_sweep()])
    assert Decimal(store.read()['portfolios']['reserve']['debt'])==Decimal('0.49')

def test_sweep_interest_reversal_or_subcent_stops():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    sync_activities(l,t,[_sweep()])
    with pytest.raises(SafetyStop,match='reversed'):sync_activities(l,t,[_sweep(qty='0.10')])
    with pytest.raises(SafetyStop,match='Invalid sweep'):
        sync_activities(l,t,[dict(_sweep(qty='0.005'),id='swp-2')])


def _cgd(aid='cgd-st',sub='STCG',net='1.38'):
    # 2026-12-11 live: USFR capital gain distribution, booked by Alpaca as CGD.
    return {'id':aid,'activity_type':'CGD','activity_sub_type':sub,'symbol':'USFR','net_amount':net,
            'qty':None,'per_share_amount':'0.02274','date':'2026-12-11','status':'executed'}

def test_capital_gain_distribution_books_to_reserve_once():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    events=[_cgd(),_cgd('cgd-lt','LTCG','0.08')]
    sync_activities(l,t,events);sync_activities(l,t,events)
    assert Decimal(store.read()['portfolios']['reserve']['cash'])==Decimal('101.46')
    assert not store.read().get('unmodeled_cash_events')

def test_unknown_small_cash_event_books_to_reserve_and_reports():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    a={'id':'new1','activity_type':'XYZ','net_amount':'2.50','date':'2026-12-14'}
    sync_activities(l,t,[a]);sync_activities(l,t,[a])
    s=store.read()
    assert Decimal(s['portfolios']['reserve']['cash'])==Decimal('102.50')
    assert [e['id'] for e in s['unmodeled_cash_events']]==['new1']
    assert 'unmodeled-cash-new1' in s['pending_notifications']

def test_unknown_cash_event_over_caps_or_touching_positions_still_stops():
    store=MemoryStore(seeded());l=Ledger(store);t=l.acquire()
    with pytest.raises(SafetyStop,match='Unresolved'):
        sync_activities(l,t,[{'id':'big','activity_type':'XYZ','net_amount':'10.01','date':'2026-12-14'}])
    for a in ({'id':'split','activity_type':'SSP','net_amount':'1','date':'2026-12-14'},
              {'id':'qty','activity_type':'XYZ','net_amount':'1','qty':'3','date':'2026-12-14'},
              {'id':'ord','activity_type':'XYZ','net_amount':'1','order_id':'o1','date':'2026-12-14'}):
        with pytest.raises(SafetyStop,match='Unresolved'):sync_activities(l,t,[a])
    for i in range(5):
        sync_activities(l,t,[{'id':f'u{i}','activity_type':'XYZ','net_amount':'9.99','date':'2026-12-14'}])
    with pytest.raises(SafetyStop,match='Unresolved'):
        sync_activities(l,t,[{'id':'u5','activity_type':'XYZ','net_amount':'0.10','date':'2026-12-14'}])
    assert Decimal(store.read()['portfolios']['reserve']['cash'])==Decimal('149.95')
