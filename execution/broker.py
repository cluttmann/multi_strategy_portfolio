"""Alpaca adapter and single-account executor. POST is deliberately never retried."""
from copy import deepcopy
from decimal import Decimal
import datetime as dt
import time
import requests
from .ledger import SafetyStop, dec, text, reconcile_state, TERMINAL
from .fees import (accrue_regulatory_fees, accrue_account_fees, settle_fee,
                   settle_account_fee, validate_daily_activity_identity)
from .timestamps import parse_timestamp
from .drift import absorb_cash_drift, PER_EVENT_CAP, WINDOW_CAP, WINDOW_DAYS


def positions_snapshot(positions):
    return sorted((p['symbol'],str(dec(p['qty']))) for p in positions)

def definitive_order_rejection(error):
    """Only a broker JSON response to the order POST proves no order was made.

    Transport exceptions, proxy/HTML errors, other endpoints, and duplicate-id
    responses remain ambiguous. Do not include headers, URLs or credentials in
    durable evidence.
    """
    from urllib.parse import urlparse
    if not isinstance(error,requests.HTTPError):return None
    response=error.response
    if response is None or response.status_code not in (400,401,403,422):return None
    request=response.request
    if request is None or request.method!='POST':return None
    url=urlparse(request.url)
    if url.scheme!='https' or url.hostname not in ('api.alpaca.markets','paper-api.alpaca.markets') or url.path!='/v2/orders':return None
    if 'application/json' not in response.headers.get('Content-Type','').lower():return None
    try:
        body=response.json();code=body['code'];message=body['message']
        if isinstance(code,bool) or not isinstance(code,int) or code//100000!=response.status_code:return None
        if not isinstance(message,str) or not message.strip():return None
        if 'client_order_id' in message.lower() or 'duplicate' in message.lower():return None
    except (ValueError,TypeError,KeyError):return None
    for name in ('APCA-API-KEY-ID','APCA-API-SECRET-KEY','Authorization'):
        secret=request.headers.get(name)
        if secret:message=message.replace(secret,'[redacted]')
    return {'http_status':response.status_code,'code':code,'message':message[:1000]}


class AlpacaBroker:
    def __init__(self, api):
        self.base=api['BASE_URL'].rstrip('/')
        self.headers={'APCA-API-KEY-ID':api['API_KEY'],'APCA-API-SECRET-KEY':api['SECRET_KEY']}

    def request(self, method, path, **kwargs):
        r=requests.request(method,self.base+path,headers=self.headers,timeout=(5,25),**kwargs)
        if r.status_code==404 and method=='GET' and path=='/v2/orders:by_client_order_id': return None
        r.raise_for_status()
        return r.json() if r.content else None

    def account(self): return self.request('GET','/v2/account')
    def positions(self): return self.request('GET','/v2/positions')
    def clock(self): return self.request('GET','/v2/clock')
    def asset(self,symbol): return self.request('GET',f'/v2/assets/{symbol}')
    def open_orders(self): return self.request('GET','/v2/orders',params={'status':'open','limit':500})
    def by_client_id(self,cid): return self.request('GET','/v2/orders:by_client_order_id',params={'client_order_id':cid})
    def submit(self,row):
        return self.request('POST','/v2/orders',json={k:row[k] for k in ('symbol','qty','side','limit_price','client_order_id')} |
                            {'type':'limit','time_in_force':'day'})
    def cancel(self,order_id): return self.request('DELETE',f'/v2/orders/{order_id}')
    def trading_days(self,start,end):
        return self.request('GET','/v2/calendar',params={'start':start,'end':end})

    def activities(self,after):
        rows=[]; token=None
        while True:
            params={'after':after,'direction':'asc','page_size':100}
            if token: params['page_token']=token
            page=self.request('GET','/v2/account/activities',params=params)
            rows.extend(page)
            if len(page)<100: return rows
            nxt=page[-1]['id']
            if token==nxt: raise SafetyStop('Activity pagination did not advance')
            token=nxt


def sweep_interest_amount(activity):
    """FDIC sweep interest: net_amount when Alpaca fills it, else qty dollars."""
    net=dec(activity.get('net_amount') or 0)
    if net!=0:return net
    if activity.get('symbol') not in (None,'SWEEPFDIC'):
        raise SafetyStop(f"Unexpected sweep symbol: {activity['id']}")
    amount=dec(activity.get('qty') or 0)
    if amount<0 or amount!=amount.quantize(Decimal('.01')):
        raise SafetyStop(f"Invalid sweep interest amount: {activity['id']}")
    return amount


# Named account cash events: dividends, interest, fees, deposits and fund
# distributions. CGD = capital gain distribution (USFR STCG/LTCG, 2026-12-11):
# Alpaca books it as CGD, not DIVCGS/DIVCGL, and it stopped every run.
CASH_EVENT_TYPES={'DIV','INT','FEE','CFEE','CSD','CSW','DIVNRA','DIVFT','DIVTX','DIVCGL','DIVCGS','CGD'}

# Types that move or rename positions. These are never booked as cash.
POSITION_EVENT_TYPES={'FILL','JNLS','MA','NC','SC','SSO','SSP','SPIN','SPLIT','REORG','ACATS',
                      'OPASN','OPEXP','OPXRC','OPCA','OPTRD','PTC','PTR'}


def _unmodeled_window_total(state,at):
    """Absolute dollars absorbed without a model in the last WINDOW_DAYS days."""
    cutoff=parse_timestamp(at)-dt.timedelta(days=WINDOW_DAYS)
    logs=state.get('cash_adjustments',[])+state.get('unmodeled_cash_events',[])
    return sum((abs(dec(e['amount'])) for e in logs if parse_timestamp(e['at'])>=cutoff),Decimal(0))


def _activity_at(activity):
    return activity.get('transaction_time') or (activity.get('date','')+'T00:00:00Z')


def unmodeled_cash_event(state,activity):
    """A cash-only activity of a type we have no model for, within the drift caps.

    Every new Alpaca cash shape (sweep interest, fee cycles, CGD) used to stop
    every sleeve, daily risk exits included, for cents. A cash-only event with
    no order, no share quantity and no position-changing type belongs to the
    reserve like any other account cash event. Larger or position-affecting
    events still stop.
    """
    typ=activity.get('activity_type')
    if not typ or typ in POSITION_EVENT_TYPES or activity.get('order_id'):return False
    if dec(activity.get('qty') or 0)!=0 or activity.get('net_amount') in (None,''):return False
    try:amount=dec(activity['net_amount'])
    except Exception:return False
    if amount==0 or abs(amount)>PER_EVENT_CAP:return False
    return _unmodeled_window_total(state,_activity_at(activity))+abs(amount)<=WINDOW_CAP


def book_unmodeled_cash_event(state,activity):
    """Audit and report an unmodeled cash event; the caller books it to the reserve."""
    amount=dec(activity['net_amount']);at=_activity_at(activity)
    total=_unmodeled_window_total(state,at)+abs(amount)
    log=state.setdefault('unmodeled_cash_events',[])
    log.append({'at':at,'id':activity['id'],'activity_type':activity.get('activity_type'),
                'activity_sub_type':activity.get('activity_sub_type'),'symbol':activity.get('symbol'),
                'amount':text(amount),'window_total':text(total)})
    del log[:-200]
    key='unmodeled-cash-'+activity['id']
    state.setdefault('pending_notifications',{})[key]={
        'run_id':key,'action':'cash-adjustment','period':at[:10],'status':'cash_adjustment',
        'clean':False,'attempts':0,
        'message':(f"ℹ️ Unbekannte Alpaca-Buchung ({state['env']}): {activity.get('activity_type')}"
                   f"/{activity.get('activity_sub_type') or '-'} {activity.get('symbol') or ''} "
                   f"${amount:.2f} als Kontobuchung in die Reserve gebucht, Trading läuft weiter. "
                   f"Summe {WINDOW_DAYS} Tage: ${total:.2f} von ${WINDOW_CAP:.2f}.")}
    return amount


def sync_activities(ledger,token,activities,marks=None):
    """Account cash events go to an explicit reserve, never guessed sleeve income.

    Splits, corrections and unknown/manual trades stop for evidence-based repair.
    Fills are already booked from cumulative order executions, not booked twice.
    """
    def ingest(s):
        ledger.check(s,token)
        seen=set(s.get('activity_ids',[])); owners=s.get('order_owners',{})
        for a in activities:
            validate_daily_activity_identity(s,a)
            aid=a['id']
            typ=a.get('activity_type')
            sweep=typ=='INT' and a.get('activity_sub_type')=='SWP'
            if aid in seen and not sweep: continue
            if sweep:
                # Alpaca posts FDIC sweep interest with net_amount "0" and the
                # dollars in qty (2026-11-30: qty 0.18, cash +0.18). Book the
                # increment once; earlier syncs booked these as 0.
                booked=s.setdefault('sweep_interest',{})
                prior=dec(booked.get(aid,a['net_amount'] if aid in seen else 0))
                amt=sweep_interest_amount(a)-prior
                if amt<0:raise SafetyStop(f'Sweep interest reversed: {aid}')
                booked[aid]=text(prior+amt)
                if amt==0:
                    if aid not in seen:seen.add(aid);s.setdefault('activity_ids',[]).append(aid)
                    continue
            if typ=='FILL':
                if a.get('order_id') not in owners:
                    raise SafetyStop(f"Unattributed broker fill: {aid}")
            elif typ in CASH_EVENT_TYPES or unmodeled_cash_event(s,a):
                # Named account cash events remain in reserve; this is explicit
                # centralized cash attribution, not fabricated record-date shares.
                if typ in {'FEE','CFEE'}:amt=settle_fee(s,a)
                elif sweep:pass
                elif typ=='INT':amt=settle_account_fee(s,a)
                elif typ not in CASH_EVENT_TYPES:amt=book_unmodeled_cash_event(s,a)
                else:amt=dec(a['net_amount'])
                r=s['portfolios']['reserve']; net=dec(r['cash'])-dec(r['debt'])+amt
                r['cash']=text(max(Decimal(0),net));r['debt']=text(max(Decimal(0),-net))
                # Positive account cash income first repays attributed debt;
                # only the reserve left afterwards is new allocation money.
                if amt>0 and dec(r['cash'])>0:
                    debtors={k:dec(p['debt']) for k,p in s['portfolios'].items() if dec(p['debt'])>0}
                    total=sum(debtors.values());pay=min(dec(r['cash']),total);left=pay
                    for i,(key,debt) in enumerate(debtors.items()):
                        repay=pay*debt/total if i<len(debtors)-1 else left;left-=repay
                        port=s['portfolios'][key]
                        if typ=='CSD':
                            if not marks or any(sym not in marks for sym,q in port['positions'].items() if dec(q)>0):
                                raise SafetyStop('Deposit allocation needs current NAV marks')
                            nav=sum(dec(q)*dec(marks[sym]) for sym,q in port['positions'].items() if dec(q)>0)+dec(port['cash'])-debt
                            peak=dec(port['metadata'].get('peak_nav',nav))
                            if nav>0:port['metadata']['peak_nav']=text(peak*(nav+repay)/nav)
                            port['net_contributions']=text(dec(port['net_contributions'])+repay)
                        port['debt']=text(debt-repay)
                    r['cash']=text(dec(r['cash'])-pay)

            else:
                raise SafetyStop(f"Unresolved broker activity {typ}: {aid}")
            if aid not in seen:
                seen.add(aid)
                s.setdefault('activity_ids',[]).append(aid)
        # Keep an overlap window. Older history is retained in immutable events.
        if activities:
            dated=[a.get('transaction_time') or (a.get('date','')+'T00:00:00Z') for a in activities]
            newest=max(dated)
            if newest>s.get('activity_through',''): s['activity_through']=newest
        s['activity_ids']=s['activity_ids'][-2000:]
    if activities: ledger.store.mutate('activities',ingest)


class Executor:
    def __init__(self,ledger,broker,poll_seconds=2,timeout=90,quote_getter=None,margin_validator=None,now=None):
        self.ledger=ledger;self.broker=broker;self.poll_seconds=poll_seconds;self.timeout=timeout
        self.quote_getter=quote_getter;self.margin_validator=margin_validator
        self.now=now or (lambda:dt.datetime.now(dt.timezone.utc))

    def recover(self,token):
        s=self.ledger.store.read(); active=s.get('active')
        if active:
            for i,row in enumerate(active['orders']):
                if row['status']=='planned' or row.get('never_submitted') or row.get('no_order_proven'): continue
                order=self.broker.by_client_id(row['client_order_id'])
                if order is None:
                    raise SafetyStop(f"Submission ambiguous; no second POST: {row['client_order_id']}")
                self.ledger.record(token,i,order)
        s=self.ledger.store.read()
        active_cids={r['client_order_id'] for r in (s.get('active') or {}).get('orders',[]) if not r.get('never_submitted') and not r.get('no_order_proven')}
        open_now=self.broker.open_orders()
        unknown=[o['id'] for o in open_now if o['client_order_id'] not in active_cids]
        if unknown: raise SafetyStop(f'Unmanaged open broker orders: {unknown}')
        # Replay with overlap to catch late same-day settlement/cash entries.
        through=parse_timestamp(s['activity_through'])
        # Fee activity dates are midnight UTC, even when the broker clock that
        # seeded the ledger carried a New York offset.
        floor=parse_timestamp(s['started_at']).astimezone(dt.timezone.utc).replace(hour=0,minute=0,second=0,microsecond=0)
        after=max(floor,through-dt.timedelta(days=7)).isoformat()
        activities=self.broker.activities(after)
        positions=self.broker.positions()
        marks={p['symbol']:p['current_price'] for p in positions if p.get('current_price')}
        sync_activities(self.ledger,token,activities,marks=marks)
        s=self.ledger.store.read(); account=self.broker.account()
        if account['id']!=s['account_id']: raise SafetyStop('Wrong broker account')
        accrue_regulatory_fees(self.ledger,token,activities,account['cash'])
        accrue_account_fees(self.ledger,token,account)
        final_positions=self.broker.positions()
        # Typed models first; whatever cent-level cash-only drift remains with
        # identical positions and no open orders is booked to the reserve
        # within hard caps (execution/drift.py). Bigger gaps still stop below.
        if positions_snapshot(final_positions)==positions_snapshot(positions):
            absorb_cash_drift(self.ledger,token,final_positions,account,open_orders=open_now)
        return reconcile_state(self.ledger.store.read(),final_positions,account['cash'])

    def run(self,plan=None,builder=None,interrupt_builder=None):
        t=self.ledger.acquire()
        try:
            try:self.recover(t)
            except Exception as exc:
                failed=self.ledger.store.read().get('active')
                if failed and failed.get('execution_policy')=='monthly-iex-v1':
                    def error(s):self.ledger.check(s,t);s['active']['last_error']=str(exc)
                    self.ledger.store.mutate('monthly_recovery_error',error)
                    return {'status':'data_error','run_id':failed['id'],'errors':[str(exc)]}
                raise
            state=self.ledger.store.read()
            if not state['active'] and state.get('suspended_monthly') and plan is None:
                def resume_before_signals(s):
                    self.ledger.check(s,t);s['active']=s.pop('suspended_monthly')
                self.ledger.store.mutate('monthly_resume',resume_before_signals)
                state=self.ledger.store.read()
            if state.get('active',{} ) and state['active'].get('execution_policy')=='monthly-iex-v1' and interrupt_builder:
                daily=interrupt_builder(state,self.broker)
                if daily is not None:
                    from .monthly import cancel_open
                    def remember_interruption(s):
                        self.ledger.check(s,t)
                        monthly=s['active']
                        latest={(key,sym):bool(on) for key,meta in daily.get('metadata',{}).items() for sym,on in meta.get('leg_states',{}).items()}
                        monthly['daily_interruption']={'status':'needs_recovery','period':daily['period'],'observed_at':self.now().isoformat()}
                        for intent in monthly['intents']:
                            signal=latest.get((intent['strategy'],intent['symbol']))
                            if intent['side']=='buy' and signal is False:intent.update(status='invalidated',reason='daily_risk_off')
                            elif intent['side']=='sell' and intent.get('risk_exit') and signal is True:intent.update(status='invalidated',reason='daily_risk_on')
                        for key,meta in daily.get('metadata',{}).items():monthly.setdefault('metadata',{})[key]=deepcopy(meta)
                    self.ledger.store.mutate('daily_interruption_observed',remember_interruption)
                    if not cancel_open(self,t):return {'status':'pending','reason':'daily_risk_cancel_unconfirmed','run_id':state['active']['id']}
                    self.recover(t)
                    # Cancels can carry late fills. Rebuild daily quantities from
                    # those confirmed holdings, never the pre-cancel snapshot.
                    daily=interrupt_builder(self.ledger.store.read(),self.broker)
                    if daily is None:return {'status':'pending','reason':'daily_already_complete','run_id':state['active']['id']}
                    def suspend(s):
                        self.ledger.check(s,t)
                        monthly=s['active']
                        states={(key,sym):bool(on) for key,meta in daily.get('metadata',{}).items() for sym,on in meta.get('leg_states',{}).items()}
                        for intent in monthly['intents']:
                            signal=states.get((intent['strategy'],intent['symbol']))
                            if intent['side']=='buy' and signal is False:
                                intent.update(status='invalidated',reason='daily_risk_off')
                            elif intent['side']=='sell' and intent.get('risk_exit') and signal is True:
                                intent.update(status='invalidated',reason='daily_risk_on')
                        for key,meta in daily.get('metadata',{}).items():monthly['metadata'][key]=deepcopy(meta)
                        s['suspended_monthly']=monthly;s['active']=None
                    self.ledger.store.mutate('monthly_suspend_for_daily',suspend)
                    plan=daily;builder=None
            state=self.ledger.store.read()
            stale=state.get('active')
            if (stale and stale.get('execution_policy')!='monthly-iex-v1'
                    and any(r['status']!='filled' for r in stale['orders'])
                    and all(r['status'] in ('filled','planned') for r in stale['orders'])
                    and stale.get('planned_at')
                    and (self.now()-parse_timestamp(stale['planned_at'])).total_seconds()>300):
                # Never-submitted rows priced minutes ago must not trade, and must
                # not block every later run either: drop them and replan below.
                self.ledger.abandon_unsubmitted(t,'stale_unsubmitted_rows')
                state=self.ledger.store.read()
            if not state['active']:
                if builder: plan=builder(state,self.broker)
                if plan is None: return {'status':'reconciled'}
                if plan.get('execution_policy')!='monthly-iex-v1' and plan['orders'] and not self.broker.clock()['is_open']:
                    return {'status':'awaiting_market'}
                self.ledger.start(t,plan)
            active=self.ledger.store.read()['active']
            if active is None: return {'status':'already_complete'}
            if active.get('execution_policy')=='monthly-iex-v1':
                from .monthly import run_monthly
                return run_monthly(self,t)
            if not self.broker.clock()['is_open'] and active['orders']:
                return {'status':'awaiting_market','run_id':active['id']}
            for i in range(len(active['orders'])):
                row=self.ledger.store.read()['active']['orders'][i]
                if row['side']=='buy': self.ledger.transfer(t)
                if row['status']=='filled': continue
                if row['status'] in TERMINAL:
                    raise SafetyStop(f"Order {row['client_order_id']} {row['status']}; partial fills booked, plan needs repair")
                if row['status']=='planned':
                    planned_at=active.get('planned_at')
                    if planned_at:
                        age=(dt.datetime.now(dt.timezone.utc)-parse_timestamp(planned_at)).total_seconds()
                        if age>300: raise SafetyStop('Remaining plan is stale; reconcile and refresh before submitting')
                    # Persist claim BEFORE POST. A crash here blocks until explicit
                    # resolution, rather than risking a duplicate order.
                    row=self.ledger.mark_submitting(t,i)
                    try:order=self.broker.submit(row)
                    except Exception as error:
                        evidence=definitive_order_rejection(error)
                        if evidence is not None:
                            self.ledger.reject(t,i,evidence)
                            raise SafetyStop(f"Broker rejected order: {evidence['http_status']} code {evidence['code']}: {evidence['message']}") from error
                        raise
                    self.ledger.record(t,i,order)
                deadline=time.monotonic()+self.timeout
                while True:
                    row=self.ledger.store.read()['active']['orders'][i]
                    if row['status']=='filled': break
                    if row['status'] in TERMINAL: raise SafetyStop(f"Order ended {row['status']}; review remaining plan")
                    if time.monotonic()>=deadline: raise SafetyStop('Order remains open; resume the SAME persisted plan')
                    time.sleep(self.poll_seconds)
                    order=self.broker.by_client_id(row['client_order_id'])
                    if order is None: raise SafetyStop('Submitted broker order disappeared')
                    self.ledger.record(t,i,order)
                self.recover(t)
            self.recover(t)
            self.ledger.transfer(t)
            result=self.ledger.complete(t)
            return {'status':'complete','run':result}
        finally:
            self.ledger.release(t)
