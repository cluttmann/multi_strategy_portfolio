import datetime as dt
import pytest
from execution.quotes import quote_price
from execution.ledger import SafetyStop

NOW=dt.datetime(2026,9,25,19,50,tzinfo=dt.timezone.utc)

def test_stale_quote_is_rejected_even_if_recently_downloaded():
    with pytest.raises(SafetyStop): quote_price({'bp':100,'ap':101,'t':'2026-09-24T19:50:00Z'},NOW,True)

def test_crossed_wide_or_missing_market_is_rejected():
    for bid,ask in [(100,99),(100,110),(0,100)]:
        with pytest.raises(SafetyStop): quote_price({'bp':bid,'ap':ask,'t':'2026-09-25T19:50:00Z'},NOW,True)

def test_current_quote_midpoint_preserves_decimal_precision():
    assert str(quote_price({'bp':111.75,'ap':112.26,'t':'2026-09-25T19:49:55Z'},NOW,True))=='112.005'


def test_quote_uses_existing_five_minute_cache_window_for_quiet_etfs():
    assert quote_price({'bp':100,'ap':100.1,'t':'2026-09-25T19:46:00Z'},NOW,True)>100
    with pytest.raises(SafetyStop): quote_price({'bp':100,'ap':100.1,'t':'2026-09-25T19:44:59Z'},NOW,True)


class _QuoteBot:
    """Real get_price/get_quote path; only the HTTP response and cache are fakes."""
    def __init__(self,cached=None):self.cached=cached;self.writes=[]
    def get_all_market_data(self,symbol,env):return {'execution_quote':self.cached} if self.cached else {}
    def get_auth_headers(self,api):return {}
    def normalize_symbol(self,symbol):return symbol
    def get_firestore_client(self):
        bot=self
        class Db:
            def collection(self,name):return self
            def document(self,symbol):return self
            def set(self,data,merge=False):bot.writes.append(data)
        return Db()


def _serve_iex_quote(monkeypatch,age_seconds,calls=None):
    import requests
    def latest(url,**kwargs):
        if calls is not None:calls.append(url)
        stamp=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=age_seconds)).isoformat()
        class Response:
            def raise_for_status(self):pass
            def json(self):return {'quote':{'bp':'50.51','ap':'50.52','bs':100,'as':100,'t':stamp}}
        return Response()
    monkeypatch.setattr(requests,'get',latest)


@pytest.mark.parametrize('age',[34,137,239])
def test_daily_planning_price_accepts_quiet_etf_within_five_minutes(monkeypatch,age):
    """The 2026-11-18..20 BIL/USFR ages that blocked the daily risk exits."""
    from execution.quotes import get_price
    _serve_iex_quote(monkeypatch,age)
    assert str(get_price(_QuoteBot(),{},'USFR','live',require_fresh=True))=='50.515'


@pytest.mark.parametrize('age',[301,67515])
def test_old_iex_quote_is_a_reference_price_not_a_stop(monkeypatch,age):
    # 2026-12-07: NTSD's newest IEX quote was 18 h old on a normal trading day.
    from execution.quotes import get_price
    _serve_iex_quote(monkeypatch,age)
    assert str(get_price(_QuoteBot(),{},'WLDU','live',require_fresh=True))=='50.515'


@pytest.mark.parametrize('symbol',['USFR','BIL'])
@pytest.mark.parametrize('age',[401,899])
def test_daily_planning_accepts_tbill_quote_within_fifteen_minutes(monkeypatch,symbol,age):
    """BIL was 401 s old at 13:20 ET on 2026-11-23."""
    from execution.quotes import get_price
    _serve_iex_quote(monkeypatch,age)
    assert str(get_price(_QuoteBot(),{},symbol,'live',require_fresh=True))=='50.515'


@pytest.mark.parametrize('symbol',['USFR','BIL'])
def test_tbill_quote_older_than_fifteen_minutes_is_still_a_reference(monkeypatch,symbol):
    from execution.quotes import get_price
    _serve_iex_quote(monkeypatch,983)
    assert str(get_price(_QuoteBot(),{},symbol,'live',require_fresh=True))=='50.515'


def test_execution_quote_download_has_no_age_stop(monkeypatch):
    from execution.quotes import get_quote
    _serve_iex_quote(monkeypatch,983)
    assert get_quote(_QuoteBot(),{},'BIL','live')['source'] in ('iex','delayed_sip')


def test_daily_planning_refetches_instead_of_reusing_cache_older_than_30s(monkeypatch):
    from execution.quotes import get_price
    calls=[]
    _serve_iex_quote(monkeypatch,0,calls)
    old=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=120)).isoformat()
    cached={'bp':'1','ap':'1.001','bs':1,'as':1,'t':old,'source':'iex'}
    assert str(get_price(_QuoteBot(cached),{},'USFR','live',require_fresh=True))=='50.515'
    assert len(calls)==2  # one IEX and one delayed SIP download, no cache reuse


def test_wide_iex_quote_gives_a_capped_limit_not_a_stop():
    from execution.quotes import execution_limit
    from decimal import Decimal
    wide={'bp':'66.86','ap':'68.18','bs':1,'as':1,'t':NOW.isoformat(),'source':'iex'}  # EFO 2026-12-04, 2 %
    assert execution_limit(wide,'EFO','buy',0,NOW)==Decimal('68.53')
    assert execution_limit(wide,'EFO','sell',0,NOW)==Decimal('66.51')


@pytest.mark.parametrize('stamp',['2026-09-25T19:49:55.978124906Z','2026-09-25T15:49:55.9-04:00'])
def test_alpaca_fractional_timestamp_precision_on_cloud_python(stamp):
    assert str(quote_price({'bp':111.75,'ap':112.26,'t':stamp},NOW,True))=='112.005'


def _serve_two_feeds(monkeypatch,iex_age,sip_age,sip_fails=False):
    import requests
    def latest(url,params=None,**kwargs):
        feed=(params or {}).get('feed')
        if feed=='delayed_sip' and sip_fails:raise requests.ConnectionError('down')
        age=iex_age if feed=='iex' else sip_age
        book=('64.93','67.79') if feed=='iex' else ('67.10','67.23')
        stamp=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=age)).isoformat()
        class Response:
            def raise_for_status(self):pass
            def json(self):return {'quote':{'bp':book[0],'ap':book[1],'bs':1,'as':1,'t':stamp}}
        return Response()
    monkeypatch.setattr(requests,'get',latest)


@pytest.mark.parametrize('iex_age',[61,692,1800])
def test_delayed_sip_replaces_an_iex_quote_older_than_a_minute(monkeypatch,iex_age):
    # EFO on 2026-12-07: IEX 692 s old and 4.4 % wide, delayed SIP 0.2 % wide.
    from execution.quotes import get_quote
    _serve_two_feeds(monkeypatch,iex_age=iex_age,sip_age=900)
    quote=get_quote(_QuoteBot(),{},'EFO','live')
    assert quote['source']=='delayed_sip' and quote['bp']=='67.10'


def test_fresh_iex_quote_is_kept_over_delayed_sip(monkeypatch):
    from execution.quotes import get_quote
    _serve_two_feeds(monkeypatch,iex_age=20,sip_age=900)
    assert get_quote(_QuoteBot(),{},'EFO','live')['source']=='iex'


def test_unavailable_delayed_sip_falls_back_to_iex(monkeypatch):
    from execution.quotes import get_quote
    _serve_two_feeds(monkeypatch,iex_age=1800,sip_age=900,sip_fails=True)
    assert get_quote(_QuoteBot(),{},'EFO','live')['source']=='iex'
