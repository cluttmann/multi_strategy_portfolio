"""Unit-Tests fuer den EODHD-Zweig des Index-Alerts.

Lauf:  python3 -m pytest tests/test_eodhd_index_alert.py -v
"""
import datetime
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main


TODAY = "2026-09-07"


def _hist(n, start=100.0, step=0.1, end_date=TODAY, include_today=False):
    """n aufsteigende Bars, die auf `end_date` enden (Kalendertage, ohne Feiertage)."""
    last = datetime.date.fromisoformat(end_date)
    if not include_today:
        last -= datetime.timedelta(days=1)
    return [((last - datetime.timedelta(days=n - 1 - i)).isoformat(),
             start + i * step) for i in range(n)]


# ── _eodhd_sma_series ──────────────────────────────────────────────────────

def test_sma_series_hat_genau_period_werte_und_endet_auf_live():
    hist = _hist(300)
    live = hist[-1][1] * 1.01          # plausibler Tagesschritt
    series = main._eodhd_sma_series(hist, live, 255, TODAY)
    assert len(series) == 255
    assert series[-1] == live


def test_sma_series_verwirft_heutigen_bar():
    """Ein heute schon geschlossener Bar darf den Tag nicht doppelt einbringen."""
    hist = _hist(300, include_today=True)
    live = hist[-1][1] * 1.01
    series = main._eodhd_sma_series(hist, live, 255, TODAY)
    assert len(series) == 255
    assert series[-1] == live
    assert series[-2] != hist[-1][1]   # der heutige Bar ist nicht im Fenster


def test_sma_series_wirft_bei_zu_wenig_historie():
    with pytest.raises(main.EodhdDataError, match="historische Schlusskurse"):
        main._eodhd_sma_series(_hist(50), 100.0, 255, TODAY)


def test_sma_series_wirft_bei_veralteter_historie():
    hist = _hist(300, end_date="2026-08-01")
    with pytest.raises(main.EodhdDataError, match="Kalendertage alt"):
        main._eodhd_sma_series(hist, 130.0, 255, TODAY)


def test_sma_series_wirft_bei_implausiblem_sprung():
    hist = _hist(300)
    with pytest.raises(main.EodhdDataError, match="weicht"):
        main._eodhd_sma_series(hist, hist[-1][1] * 1.5, 255, TODAY)


def test_sma_series_akzeptiert_sprung_knapp_unter_der_grenze():
    hist = _hist(300)
    series = main._eodhd_sma_series(hist, hist[-1][1] * 1.07, 255, TODAY)
    assert len(series) == 255


# ── _eodhd_close_series (reconcile) ────────────────────────────────────────

def test_close_series_nimmt_heutigen_schluss_mit():
    hist = _hist(300, include_today=True)
    series = main._eodhd_close_series(hist, 255, TODAY)
    assert len(series) == 255
    assert series[-1] == hist[-1][1]


def test_close_series_wirft_wenn_heutiger_schluss_fehlt():
    with pytest.raises(main.EodhdDataError, match="kein Schlusskurs"):
        main._eodhd_close_series(_hist(300), 255, TODAY)


# ── _sma_state_from_diff ───────────────────────────────────────────────────

@pytest.mark.parametrize("diff,erwartet", [
    (10.5, "above"), (1.01, "above"),
    (0.99, "neutral"), (0.0, "neutral"), (-0.99, "neutral"),
    (-1.01, "below"), (-9.6, "below"),
])
def test_state_klassifikation(diff, erwartet):
    assert main._sma_state_from_diff(diff, 1.0) == erwartet


# ── Fetcher (mit gefaelschten HTTP-Antworten) ──────────────────────────────

_KEIN_JSON = object()


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if self._payload is _KEIN_JSON:
            raise ValueError("no json")
        return self._payload


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(main, "get_secret_or_env", lambda *a, **k: "testtoken")


def test_eod_series_parst_und_sortiert(monkeypatch, token):
    payload = [
        {"date": "2026-09-02", "close": 106.0, "adjusted_close": 106.0, "volume": 1},
        {"date": "2026-09-01", "close": 105.0, "adjusted_close": 105.0, "volume": 1},
    ]
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: _FakeResponse(payload))
    assert main.fetch_eodhd_eod_series("IUSQ.XETRA") == [
        ("2026-09-01", 105.0), ("2026-09-02", 106.0)]


def test_eod_series_wirft_bei_http_fehler(monkeypatch, token):
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: _FakeResponse([], 403))
    with pytest.raises(main.EodhdDataError, match="HTTP 403"):
        main.fetch_eodhd_eod_series("IUSQ.XETRA")


def test_eod_series_wirft_bei_leerer_antwort(monkeypatch, token):
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: _FakeResponse([]))
    with pytest.raises(main.EodhdDataError, match="keine Bars"):
        main.fetch_eodhd_eod_series("QUATSCH.XETRA")


def test_eod_series_wirft_ohne_token(monkeypatch):
    monkeypatch.setattr(main, "get_secret_or_env", lambda *a, **k: None)
    with pytest.raises(main.EodhdDataError, match="EODHD_TOKEN"):
        main.fetch_eodhd_eod_series("IUSQ.XETRA")


def test_realtime_liefert_kurs_und_zeitstempel(monkeypatch, token):
    payload = {"code": "IUSQ.XETRA", "close": 107.48, "timestamp": 1788795360}
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: _FakeResponse(payload))
    kurs, ts = main.fetch_eodhd_realtime("IUSQ.XETRA")
    assert kurs == 107.48
    assert ts == datetime.datetime.utcfromtimestamp(1788795360)


def test_realtime_wirft_bei_NA(monkeypatch, token):
    """EODHD antwortet fuer unbekannte Ticker mit HTTP 200 und 'NA' -
    geprueft an SWRD.XETRA und IWDA.XETRA am 2026-09-07."""
    payload = {"code": "SWRD.XETRA", "close": "NA", "timestamp": "NA"}
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: _FakeResponse(payload))
    with pytest.raises(main.EodhdDataError, match="NA"):
        main.fetch_eodhd_realtime("SWRD.XETRA")


# ── State-Persistenz ───────────────────────────────────────────────────────

class _FakeDoc:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data or {})


class _FakeDocRef:
    def __init__(self, store, key):
        self._store, self._key = store, key

    def get(self):
        return _FakeDoc(self._store.get(self._key))

    def set(self, data, merge=False):
        if merge and self._key in self._store:
            self._store[self._key].update(data)
        else:
            self._store[self._key] = dict(data)


class _FakeCollection:
    def __init__(self, store, name):
        self._store, self._name = store, name

    def document(self, doc_id):
        return _FakeDocRef(self._store, f"{self._name}/{doc_id}")


class _FakeFirestore:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        return _FakeCollection(self.store, name)


@pytest.fixture
def firestore(monkeypatch):
    fake = _FakeFirestore()
    monkeypatch.setattr(main, "get_firestore_client", lambda: fake)
    return fake


def test_state_ist_anfangs_none(firestore):
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") is None


def test_state_wird_angelegt_wenn_dokument_fehlt(firestore):
    """Der eigentliche Grund fuer diese Helper: save_index_sma_state steigt aus,
    wenn das Dokument nicht existiert - fuer EODHD-Symbole legt
    update_market_data() aber nie eines an."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 107.48, 97.27, env="paper")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "above"


def test_state_ueberschreibt_sich(firestore):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 107.0, 97.0, env="paper")
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "below", 96.0, 97.0, env="paper")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"


def test_zwei_symbole_kollidieren_nicht(firestore):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 107.0, 97.0, env="paper")
    main.save_eodhd_sma_state("EUNL.XETRA", 250, "below", 127.0, 116.0, env="paper")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "above"
    assert main.get_eodhd_sma_state("EUNL.XETRA", 250, env="paper") == "below"


def test_zwei_fenster_auf_einem_symbol_kollidieren_nicht(firestore):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 107.0, 97.0, env="paper")
    main.save_eodhd_sma_state("IUSQ.XETRA", 160, "below", 107.0, 109.0, env="paper")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "above"
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 160, env="paper") == "below"


def test_state_liegt_nicht_im_alpaca_cache(firestore):
    """Der Preis-Cache von Alpaca darf nicht mit Symbolen verschmutzt werden,
    die update_market_data() nie auffrischen kann."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 107.0, 97.0, env="paper")
    assert all(not k.startswith("market-data-") for k in firestore.store)
    assert "index-alert-state-paper/IUSQ_XETRA" in firestore.store


# ── Handler ────────────────────────────────────────────────────────────────

@pytest.fixture
def handler_umgebung(monkeypatch, firestore):
    """Historie mit konstant 100.0, damit die SMA exakt vorhersagbar ist."""
    gesendet = []
    basis = datetime.date.fromisoformat(TODAY)
    hist = [((basis - datetime.timedelta(days=300 - i)).isoformat(), 100.0)
            for i in range(300)]
    monkeypatch.setattr(main, "fetch_eodhd_eod_series", lambda *a, **k: list(hist))
    monkeypatch.setattr(main, "send_telegram_message", lambda m: gesendet.append(m))
    monkeypatch.setattr(main, "_heute_iso", lambda: TODAY)
    # 18:00 CEST: die heutige XETRA-Sitzung (Schluss 15:30 UTC) ist vorbei.
    monkeypatch.setattr(main, "_jetzt_utc",
                        lambda: datetime.datetime.fromisoformat(f"{TODAY}T16:00:00"))
    return {"gesendet": gesendet, "hist": hist, "firestore": firestore}


def _setze_live(monkeypatch, kurs, tag=TODAY):
    ts = datetime.datetime.fromisoformat(f"{tag}T15:36:00")
    monkeypatch.setattr(main, "fetch_eodhd_realtime", lambda *a, **k: (kurs, ts))


def test_decisive_initialisiert_und_meldet(monkeypatch, handler_umgebung):
    _setze_live(monkeypatch, 100.0)
    with main.app.app_context():
        resp, code = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert code == 200
    assert resp.get_json()["status"] == "initialised"
    assert len(handler_umgebung["gesendet"]) == 1
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"


def test_decisive_meldet_crossover_und_schreibt_state(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)          # -6 % => below
    with main.app.app_context():
        resp, _ = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert resp.get_json()["status"] == "crossover_below"
    assert "€" in handler_umgebung["gesendet"][0]
    assert "$" not in handler_umgebung["gesendet"][0]
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"


def test_decisive_schweigt_ohne_zustandswechsel(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 106.0)         # bleibt above
    with main.app.app_context():
        resp, _ = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert handler_umgebung["gesendet"] == []
    assert resp.get_json()["status"] == "above_no_change"


def test_decisive_wirft_bei_kurs_von_gestern(monkeypatch, handler_umgebung):
    _setze_live(monkeypatch, 100.0, tag="2026-09-04")
    with pytest.raises(main.EodhdDataError, match="nicht von heute"):
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")


def test_advisory_schreibt_keinen_state(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)          # wuerde below ergeben
    with main.app.app_context():
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "advisory", "paper")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "above"
    assert len(handler_umgebung["gesendet"]) == 1


def test_advisory_schweigt_weit_ausserhalb_des_bands(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 106.0)
    with main.app.app_context():
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "advisory", "paper")
    assert handler_umgebung["gesendet"] == []


def test_advisory_warnt_im_band(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 99.3)          # -0,7 %: investiert, nah an -1 %
    with main.app.app_context():
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "advisory", "paper")
    assert "Vorwarnung" in handler_umgebung["gesendet"][0]


def test_reconcile_korrigiert_und_meldet(monkeypatch, handler_umgebung):
    """17:20 sagte 'above' (Vorzustand 'below'); der echte Schluss liegt auf der
    SMA, also unter der Kaufschwelle +0,5 % => bleibt 'below', Korrektur."""
    hist = handler_umgebung["hist"] + [(TODAY, 100.0)]
    monkeypatch.setattr(main, "fetch_eodhd_eod_series", lambda *a, **k: list(hist))
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper",
                              session=TODAY, prior="below")
    with main.app.app_context():
        resp, _ = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "reconcile", "paper")
    assert resp.get_json()["status"] == "reconciled"
    assert "Korrektur" in handler_umgebung["gesendet"][0]
    assert "VERKAUFEN" in handler_umgebung["gesendet"][0]
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"


def test_unbekannte_rolle_wirft(monkeypatch, handler_umgebung):
    _setze_live(monkeypatch, 100.0)
    with pytest.raises(main.EodhdDataError, match="run_role"):
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "quatsch", "paper")


# ── XETRA-Feiertage vs. echte Datenprobleme ────────────────────────────────

def test_xetra_kalender_kennt_handelstage():
    assert main._xetra_trading_day("2026-09-08") is True     # Dienstag
    assert main._xetra_trading_day("2026-09-05") is False    # Samstag
    assert main._xetra_trading_day("2026-01-01") is False    # Neujahr


def test_decisive_am_feiertag_schweigt(monkeypatch, handler_umgebung):
    """Veralteter Kurs an einem Nicht-Handelstag: stiller, korrekter Nichtlauf."""
    monkeypatch.setattr(main, "_xetra_trading_day", lambda d: False)
    _setze_live(monkeypatch, 100.0, tag="2026-09-04")
    with main.app.app_context():
        resp, code = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert code == 200
    assert resp.get_json()["status"] == "no_trading_day"
    assert handler_umgebung["gesendet"] == []
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") is None


def test_decisive_am_handelstag_wirft_bei_altem_kurs(monkeypatch, handler_umgebung):
    """Derselbe veraltete Kurs an einem Handelstag: echtes Datenproblem."""
    monkeypatch.setattr(main, "_xetra_trading_day", lambda d: True)
    _setze_live(monkeypatch, 100.0, tag="2026-09-04")
    with pytest.raises(main.EodhdDataError, match="XETRA-Handelstag"):
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")


def test_advisory_am_feiertag_schweigt(monkeypatch, handler_umgebung):
    monkeypatch.setattr(main, "_xetra_trading_day", lambda d: False)
    _setze_live(monkeypatch, 100.4, tag="2026-09-04")   # laege im Band
    with main.app.app_context():
        resp, _ = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "advisory", "paper")
    assert resp.get_json()["status"] == "no_trading_day"
    assert handler_umgebung["gesendet"] == []


# ── reconcile: juengste abgeschlossene XETRA-Sitzung ───────────────────────
#
# Seit 2026-11-06 liefert EODHD den Tagesbar von IUSQ/EUNL erst nach 21:00
# Berlin (andere XETRA-Titel lagen da schon vor). Der Lauf ist deshalb auf den
# naechsten Morgen gewandert und gleicht die letzte Sitzung ab, deren Schluss
# vorbei ist - nicht "heute".

def _reconcile_um(monkeypatch, hist, jetzt_utc):
    monkeypatch.setattr(main, "fetch_eodhd_eod_series", lambda *a, **k: list(hist))
    monkeypatch.setattr(main, "_heute_iso", lambda: jetzt_utc[:10])
    monkeypatch.setattr(main, "_jetzt_utc",
                        lambda: datetime.datetime.fromisoformat(jetzt_utc))
    with main.app.app_context():
        return main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "reconcile", "paper")


def _bis(tag, schluss=100.0):
    """300 Kalendertage-Bars zu 100, der letzte (`tag`) zu `schluss`."""
    ende = datetime.date.fromisoformat(tag)
    return [((ende - datetime.timedelta(days=299 - i)).isoformat(),
             schluss if i == 299 else 100.0) for i in range(300)]


def test_reconcile_morgens_nimmt_die_sitzung_von_gestern(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper",
                              session="2026-09-07", prior="below")
    resp, code = _reconcile_um(monkeypatch, _bis("2026-09-07"), "2026-09-08T05:30:00")
    j = resp.get_json()
    assert code == 200 and j["status"] == "reconciled"
    assert "XETRA-Schluss 2026-09-07" in handler_umgebung["gesendet"][0]
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"
    assert main.get_eodhd_sma_session("IUSQ.XETRA", 255, env="paper") == "2026-09-07"


def test_reconcile_montags_nimmt_freitag(monkeypatch, handler_umgebung):
    resp, _ = _reconcile_um(monkeypatch, _bis("2026-09-04", 120.0), "2026-09-07T05:30:00")
    assert resp.get_json()["current_price"] == 120.0
    assert main.get_eodhd_sma_session("IUSQ.XETRA", 255, env="paper") == "2026-09-04"


def test_reconcile_nach_feiertagen_nimmt_die_letzte_sitzung(monkeypatch, handler_umgebung):
    """XETRA ist am 24., 25. und 31.12. zu: am 28.12. gilt der 23.12."""
    resp, _ = _reconcile_um(monkeypatch, _bis("2026-12-23", 120.0), "2026-12-28T06:30:00")
    assert resp.get_json()["current_price"] == 120.0


def test_reconcile_wirft_wenn_der_schluss_der_sitzung_fehlt(monkeypatch, handler_umgebung):
    """Ein Bar von vorgestern ist nie der Schluss von gestern."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    with pytest.raises(main.EodhdDataError,
                       match=r"kein Schlusskurs fuer die XETRA-Sitzung 2026-09-07 \(neuester: 2026-09-04\)"):
        _reconcile_um(monkeypatch, _bis("2026-09-04"), "2026-09-08T05:30:00")
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "above"


def test_reconcile_abends_vor_der_publikation_wirft(monkeypatch, handler_umgebung):
    """Nach 17:30 ist die heutige Sitzung gemeint; ihr Bar fehlt noch => laut."""
    with pytest.raises(main.EodhdDataError, match="Sitzung 2026-09-07"):
        _reconcile_um(monkeypatch, _bis("2026-09-04"), "2026-09-07T19:00:00")


def test_reconcile_ueberschreibt_keinen_neueren_decisive_state(monkeypatch, handler_umgebung):
    """17:25: decisive hat die heutige Sitzung geschrieben, deren Schluss steht
    noch aus. Ein Abgleich auf gestern darf den State nicht zurueckdrehen."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "below", 90.0, 100.0, env="paper",
                              session="2026-09-08")
    resp, code = _reconcile_um(monkeypatch, _bis("2026-09-07", 120.0), "2026-09-08T15:25:00")
    assert code == 200 and resp.get_json()["status"] == "superseded"
    assert handler_umgebung["gesendet"] == []
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 255, env="paper") == "below"


def test_reconcile_ohne_kalender_wirft(monkeypatch, handler_umgebung):
    """Ohne Kalender ist unklar, welcher Schluss gemeint ist: laut statt raten."""
    def kaputt(*a, **k):
        raise RuntimeError("Kalender weg")
    monkeypatch.setattr(main.mcal, "get_calendar", kaputt)
    with pytest.raises(main.EodhdDataError, match="XETR-Kalender"):
        _reconcile_um(monkeypatch, _bis("2026-09-07"), "2026-09-08T05:30:00")


def test_decisive_merkt_sich_die_sitzung(monkeypatch, handler_umgebung):
    _setze_live(monkeypatch, 100.0)
    with main.app.app_context():
        main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert main.get_eodhd_sma_session("IUSQ.XETRA", 255, env="paper") == TODAY


def test_kaputter_kalender_nimmt_handelstag_an(monkeypatch, handler_umgebung):
    """Der Kalender darf nie ein echtes Signal verschlucken: faellt er aus,
    wird ein Datenproblem laut statt still."""
    def kaputt(*a, **k):
        raise RuntimeError("Kalender weg")
    monkeypatch.setattr(main.mcal, "get_calendar", kaputt)
    assert main._xetra_trading_day("2026-09-08") is True


# ── Zweiter Telegram-Kanal (nur echte Crossings) ───────────────────────────

@pytest.fixture
def kanal_umgebung(monkeypatch, handler_umgebung):
    """Erfasst, in welchen Kanal jede Nachricht ging."""
    versand = []
    monkeypatch.setattr(main, "send_telegram_message",
                        lambda m, chat_id_secret="TELEGRAM_CHAT_ID":
                            versand.append((chat_id_secret, m)))
    monkeypatch.setattr(main, "get_secret_or_env", lambda name, *a, **k: "-100999")
    monkeypatch.setattr(main, "_xetra_trading_day", lambda d: True)
    return versand


def _lauf(role, public="TELEGRAM_CHAT_ID_ACWI"):
    with main.app.app_context():
        return main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 250, 1.0, "€", role, "paper",
            public_chat_secret=public)


def test_crossing_geht_in_beide_kanaele(monkeypatch, kanal_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)                      # -6 % => crossover_below
    resp, _ = _lauf("decisive")
    assert resp.get_json()["status"] == "crossover_below"
    ziele = [z for z, _ in kanal_umgebung]
    assert ziele == ["TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID_ACWI"]
    assert kanal_umgebung[0][1] == kanal_umgebung[1][1]  # identischer Text


def test_initialisierung_geht_nur_privat(monkeypatch, kanal_umgebung):
    """'Alert initialisiert' ist kein Crossing - Freunde sehen das nicht."""
    _setze_live(monkeypatch, 100.0)
    resp, _ = _lauf("decisive")
    assert resp.get_json()["status"] == "initialised"
    assert [z for z, _ in kanal_umgebung] == ["TELEGRAM_CHAT_ID"]


def test_vorwarnung_geht_nur_privat(monkeypatch, kanal_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 99.3)                      # nah an -1 % => advisory
    _lauf("advisory")
    assert [z for z, _ in kanal_umgebung] == ["TELEGRAM_CHAT_ID"]


def test_reconcile_korrektur_geht_nur_privat(monkeypatch, handler_umgebung, kanal_umgebung):
    hist = handler_umgebung["hist"] + [(TODAY, 100.0)]
    monkeypatch.setattr(main, "fetch_eodhd_eod_series", lambda *a, **k: list(hist))
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper",
                              session=TODAY, prior="below")
    resp, _ = _lauf("reconcile")
    assert resp.get_json()["status"] == "reconciled"
    assert [z for z, _ in kanal_umgebung] == ["TELEGRAM_CHAT_ID"]


def test_ohne_public_secret_nur_privat(monkeypatch, kanal_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)
    _lauf("decisive", public=None)
    assert [z for z, _ in kanal_umgebung] == ["TELEGRAM_CHAT_ID"]


def test_fehlendes_public_secret_meldet_sich_privat(monkeypatch, kanal_umgebung):
    """Kanal nicht erreichbar => Meldung im privaten Kanal, nie stilles Schlucken."""
    monkeypatch.setattr(main, "get_secret_or_env",
                        lambda name, *a, **k: None if "ACWI" in name else "-4580039045")
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)
    _lauf("decisive")
    ziele = [z for z, _ in kanal_umgebung]
    assert ziele == ["TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID"]
    assert "ging NICHT in den" in kanal_umgebung[1][1]


def test_state_wird_trotz_kanalfehler_geschrieben(monkeypatch, kanal_umgebung):
    """Ein kaputter Zweitkanal darf den Hauptalert nicht kippen."""
    def kaputt(m, chat_id_secret="TELEGRAM_CHAT_ID"):
        if chat_id_secret != "TELEGRAM_CHAT_ID":
            raise RuntimeError("Bot ist kein Admin")
        kanal_umgebung.append((chat_id_secret, m))
    monkeypatch.setattr(main, "send_telegram_message", kaputt)
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)
    resp, code = _lauf("decisive")
    assert code == 200
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 250, env="paper") == "below"
    assert any("ging NICHT in den" in m for _, m in kanal_umgebung)


# ── USD-Signal: Tracker x EURUSD auf der XETRA-Zeitscheibe ─────────────────

def _fx_hist(n=320, rate=1.10, end_date=TODAY):
    """FX-Bars an jedem Kalendertag bis gestern (FOREX hat auch Feiertags-Bars)."""
    last = datetime.date.fromisoformat(end_date) - datetime.timedelta(days=1)
    return [((last - datetime.timedelta(days=n - 1 - i)).isoformat(), rate) for i in range(n)]


def test_hist_in_usd_multipliziert_mit_fx_desselben_tages():
    hist = [("2026-09-03", 100.0), ("2026-09-04", 101.0)]
    fx = [("2026-09-03", 1.10), ("2026-09-04", 1.20)]
    assert main._hist_in_usd(hist, fx, TODAY, 1.30) == [
        ("2026-09-03", pytest.approx(110.0)), ("2026-09-04", pytest.approx(121.2))]


def test_hist_in_usd_heutiger_tag_nimmt_live_fx():
    """Der FX-Tagesbar schliesst erst um Mitternacht UTC - heute zaehlt der Live-Kurs."""
    hist = [("2026-09-04", 100.0), (TODAY, 100.0)]
    fx = [("2026-09-04", 1.10)]
    out = main._hist_in_usd(hist, fx, TODAY, 1.25)
    assert out[-1] == (TODAY, pytest.approx(125.0))


def test_hist_in_usd_ueberbrueckt_wochenende():
    hist = [("2026-09-07", 100.0)]                     # Montag
    fx = [("2026-09-04", 1.10)]                        # Freitag, 3 Tage alt
    assert main._hist_in_usd(hist, fx, "2026-09-08", 1.1)[0][1] == pytest.approx(110.0)


def test_hist_in_usd_wirft_bei_fx_luecke():
    hist = [("2026-09-07", 100.0)]
    fx = [("2026-08-31", 1.10)]                        # 7 Tage alt
    with pytest.raises(main.EodhdDataError, match="Kalendertage alt"):
        main._hist_in_usd(hist, fx, "2026-09-08", 1.1)


def test_hist_in_usd_wirft_ohne_fx_vor_dem_datum():
    with pytest.raises(main.EodhdDataError, match="kein FX-Kurs"):
        main._hist_in_usd([("2026-09-01", 100.0)], [("2026-09-02", 1.1)], TODAY, 1.1)


@pytest.fixture
def jetzt(monkeypatch):
    monkeypatch.setattr(main, "_jetzt_utc",
                        lambda: datetime.datetime.fromisoformat(f"{TODAY}T15:40:00"))


def _setze_fx_live(monkeypatch, rate, zeit=f"{TODAY}T15:36:00"):
    ts = datetime.datetime.fromisoformat(zeit)
    monkeypatch.setattr(main, "fetch_eodhd_realtime",
                        lambda sym: (rate, ts) if sym == "EURUSD.FOREX"
                        else pytest.fail(f"unerwarteter Live-Abruf {sym}"))


def test_fx_live_ok(monkeypatch, jetzt):
    _setze_fx_live(monkeypatch, 1.11)
    rate, _ = main._fx_live("EURUSD.FOREX", _fx_hist(), TODAY)
    assert rate == 1.11


def test_fx_live_wirft_wenn_veraltet(monkeypatch, jetzt):
    _setze_fx_live(monkeypatch, 1.10, zeit=f"{TODAY}T13:00:00")   # 160 Minuten alt
    with pytest.raises(main.EodhdDataError, match="Minuten alt"):
        main._fx_live("EURUSD.FOREX", _fx_hist(), TODAY)


def test_fx_live_wirft_bei_kurs_von_gestern(monkeypatch, jetzt):
    _setze_fx_live(monkeypatch, 1.10, zeit="2026-09-06T23:50:00")
    with pytest.raises(main.EodhdDataError, match="Minuten alt"):
        main._fx_live("EURUSD.FOREX", _fx_hist(), TODAY)


def test_fx_live_wirft_bei_sprung(monkeypatch, jetzt):
    _setze_fx_live(monkeypatch, 1.20)                 # +9 % gegen 1,10
    with pytest.raises(main.EodhdDataError, match="weicht"):
        main._fx_live("EURUSD.FOREX", _fx_hist(), TODAY)


@pytest.fixture
def usd_umgebung(monkeypatch, firestore, jetzt):
    """EUR-Tracker konstant 100, FX konstant 1,10 => USD-SMA exakt 110."""
    gesendet, abrufe = [], []
    basis = datetime.date.fromisoformat(TODAY)
    hist = [((basis - datetime.timedelta(days=300 - i)).isoformat(), 100.0) for i in range(300)]
    fx = _fx_hist()

    def eod(sym, calendar_days=600):
        abrufe.append(sym)
        return list(fx) if sym == "EURUSD.FOREX" else list(hist)

    monkeypatch.setattr(main, "fetch_eodhd_eod_series", eod)
    monkeypatch.setattr(main, "send_telegram_message", lambda m: gesendet.append(m))
    monkeypatch.setattr(main, "_heute_iso", lambda: TODAY)
    return {"gesendet": gesendet, "abrufe": abrufe, "hist": hist}


def _setze_live_beide(monkeypatch, eur, fx, eur_tag=TODAY):
    ts_eur = datetime.datetime.fromisoformat(f"{eur_tag}T15:36:00")
    ts_fx = datetime.datetime.fromisoformat(f"{TODAY}T15:38:00")
    monkeypatch.setattr(main, "fetch_eodhd_realtime",
                        lambda sym: (fx, ts_fx) if sym == "EURUSD.FOREX" else (eur, ts_eur))


def _usd_lauf(role):
    with main.app.app_context():
        return main._handle_eodhd_sma_crossing(
            "EUNL.XETRA", "MSCI World (USD-Signal)", 255, 1.0, "$", role, "paper",
            fx_symbol="EURUSD.FOREX")


def test_usd_signal_rechnet_in_usd(monkeypatch, usd_umgebung):
    main.save_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, "above", 1, 1, env="paper")
    _setze_live_beide(monkeypatch, eur=94.0, fx=1.10)    # USD 103,4 gegen SMA ~110 => below
    resp, _ = _usd_lauf("decisive")
    j = resp.get_json()
    assert j["status"] == "crossover_below"
    assert j["current_price"] == pytest.approx(103.4)
    assert j["sma_value"] == pytest.approx((254 * 110.0 + 103.4) / 255)
    msg = usd_umgebung["gesendet"][0]
    assert "$" in msg and "Signal in USD: EUNL.XETRA 94.00 € x EURUSD.FOREX 1.1000" in msg


def test_usd_signal_hat_eigenen_state(monkeypatch, usd_umgebung):
    """Der alte EUR-Zustand darf nicht als Vorzustand des USD-Signals gelten:
    sonst meldete die Umstellung ein Crossing, das nie stattgefunden hat."""
    main.save_eodhd_sma_state("EUNL.XETRA", 255, "below", 1, 1, env="paper")
    _setze_live_beide(monkeypatch, eur=106.0, fx=1.10)    # USD +6 % => above
    resp, _ = _usd_lauf("decisive")
    assert resp.get_json()["status"] == "initialised"
    assert main.get_eodhd_sma_state("EUNL.XETRA", 255, env="paper") == "below"
    assert main.get_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, env="paper") == "above"


def test_usd_signal_am_xetra_feiertag_schweigt_ohne_fx_abruf(monkeypatch, usd_umgebung):
    """XETRA-Kalender bleibt massgeblich: an einem deutschen Feiertag endet der
    Lauf still, bevor FX ueberhaupt abgefragt wird."""
    monkeypatch.setattr(main, "_xetra_trading_day", lambda d: False)
    _setze_live_beide(monkeypatch, eur=100.0, fx=1.10, eur_tag="2026-09-04")
    resp, code = _usd_lauf("decisive")
    assert code == 200 and resp.get_json()["status"] == "no_trading_day"
    assert "EURUSD.FOREX" not in usd_umgebung["abrufe"]
    assert usd_umgebung["gesendet"] == []


def test_usd_signal_wirft_bei_fx_ausfall_und_schreibt_keinen_state(monkeypatch, usd_umgebung):
    main.save_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, "above", 1, 1, env="paper")

    def live(sym):
        if sym == "EURUSD.FOREX":
            raise main.EodhdDataError("Live-Abruf fuer EURUSD.FOREX: HTTP 500")
        return 90.0, datetime.datetime.fromisoformat(f"{TODAY}T15:36:00")
    monkeypatch.setattr(main, "fetch_eodhd_realtime", live)
    with pytest.raises(main.EodhdDataError, match="EURUSD"):
        _usd_lauf("decisive")
    assert main.get_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, env="paper") == "above"


def test_usd_signal_reconcile_nimmt_schluss_mal_live_fx(monkeypatch, usd_umgebung):
    hist = usd_umgebung["hist"] + [(TODAY, 100.0)]
    fx = _fx_hist()
    monkeypatch.setattr(main, "fetch_eodhd_eod_series",
                        lambda sym, calendar_days=600: list(fx) if sym == "EURUSD.FOREX" else list(hist))
    main.save_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, "above", 1, 1, env="paper",
                              session=TODAY, prior="below")
    _setze_live_beide(monkeypatch, eur=999.0, fx=1.10)    # EUR-Live darf im Reconcile nicht zaehlen
    resp, _ = _usd_lauf("reconcile")
    j = resp.get_json()
    assert j["current_price"] == pytest.approx(110.0)
    assert j["status"] == "reconciled"                    # 110 == SMA, Vorzustand below
    assert main.get_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, env="paper") == "below"


def _usd_reconcile_morgens(monkeypatch, fx):
    """Dienstag 07:30 CEST: gleicht den Montag (TODAY) ab, EUR-Schluss 100."""
    hist = [((datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=299 - i)).isoformat(), 100.0)
            for i in range(300)]
    monkeypatch.setattr(main, "fetch_eodhd_eod_series",
                        lambda sym, calendar_days=600: list(fx) if sym == "EURUSD.FOREX" else list(hist))
    monkeypatch.setattr(main, "fetch_eodhd_realtime",
                        lambda sym: pytest.fail(f"Live-Abruf {sym}: der Abgleich einer "
                                                f"vergangenen Sitzung nimmt den FX-Tagesschluss"))
    monkeypatch.setattr(main, "_heute_iso", lambda: "2026-09-08")
    monkeypatch.setattr(main, "_jetzt_utc",
                        lambda: datetime.datetime.fromisoformat("2026-09-08T05:30:00"))
    return _usd_lauf("reconcile")


def test_usd_signal_reconcile_morgens_nimmt_fx_tagesschluss(monkeypatch, usd_umgebung):
    """Die Sitzung wird so umgerechnet, wie sie ab morgen in jedem SMA-Fenster
    steht: mit dem EODHD-FX-Tagesschluss desselben Tages."""
    fx = _fx_hist() + [(TODAY, 1.21)]
    resp, _ = _usd_reconcile_morgens(monkeypatch, fx)
    j = resp.get_json()
    assert j["current_price"] == pytest.approx(121.0)
    assert j["current_state"] == "above"
    assert "Tagesschluss 2026-09-07" in usd_umgebung["gesendet"][0]
    assert main.get_eodhd_sma_session("EUNL.XETRA_x_EURUSD.FOREX", 255, env="paper") == TODAY


def test_usd_signal_reconcile_morgens_wirft_ohne_fx_tagesschluss(monkeypatch, usd_umgebung):
    """Fehlt der FX-Bar der Sitzung, gilt nie der vom Vortag - Datenproblem."""
    main.save_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, "above", 1, 1, env="paper")
    with pytest.raises(main.EodhdDataError, match=r"EURUSD.FOREX.*2026-09-07"):
        _usd_reconcile_morgens(monkeypatch, _fx_hist())
    assert main.get_eodhd_sma_state("EUNL.XETRA_x_EURUSD.FOREX", 255, env="paper") == "above"


def test_ohne_fx_bleibt_alles_beim_alten(monkeypatch, handler_umgebung):
    """Ohne fx_symbol: gleicher State-Schluessel und Euro-Kurs wie bisher."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 255, "above", 110.0, 100.0, env="paper")
    _setze_live(monkeypatch, 94.0)
    with main.app.app_context():
        resp, _ = main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "ACWI", 255, 1.0, "€", "decisive", "paper")
    assert resp.get_json()["current_price"] == 94.0
    assert "Signal in USD" not in handler_umgebung["gesendet"][0]



# ── Asymmetrisches Band (seit 2026-12-14): raus unter -1 %, rein ueber +0,5 % ──

@pytest.mark.parametrize("diff,basis,erwartet", [
    (-1.01, "above", "below"), (-0.99, "above", "above"), (0.4, "above", "above"),
    (0.49, "below", "below"), (0.51, "below", "above"), (-0.5, "below", "below"),
    (0.0, None, "below"), (0.0, "neutral", "below"), (0.6, None, "above"),
    (-1.5, None, "below"),
])
def test_hysterese(diff, basis, erwartet):
    assert main._sma_state_hysteresis(diff, basis, 1.0, 0.5) == erwartet


def _decisive(**kw):
    with main.app.app_context():
        return main._handle_eodhd_sma_crossing(
            "IUSQ.XETRA", "MSCI ACWI", 250, 1.0, "$", "decisive", "paper",
            product="Scalable MSCI AC World 2× (LU3386643970)",
            risk_off_product="DBX0AN", broker="Scalable", **kw)


def test_kauf_erst_ueber_plus_halb_prozent(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "below", 1, 1, env="paper", session="2026-09-04")
    _setze_live(monkeypatch, 100.4)          # +0,4 %: unter der Kaufschwelle
    assert _decisive()[0].get_json()["status"] == "below_no_change"
    _setze_live(monkeypatch, 100.6)          # +0,6 %: Kauf
    resp, _ = _decisive()
    j = resp.get_json()
    assert j["status"] == "crossover_above"
    text = handler_umgebung["gesendet"][-1]
    assert "KAUFEN" in text and "Scalable MSCI AC World 2×" in text and "bei Scalable" in text
    assert "Wieder verkaufen erst, wenn es um 17:20 unter" in text
    assert j["entry_price"] == pytest.approx(100.5, abs=0.01)


def test_verkauf_erst_unter_minus_ein_prozent(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "above", 1, 1, env="paper", session="2026-09-04")
    _setze_live(monkeypatch, 99.2)           # -0,8 %: bleibt investiert
    assert _decisive()[0].get_json()["status"] == "above_no_change"
    _setze_live(monkeypatch, 98.8)           # -1,2 %: Verkauf
    resp, _ = _decisive()
    assert resp.get_json()["status"] == "crossover_below"
    text = handler_umgebung["gesendet"][-1]
    assert "VERKAUFEN" in text and "Erlös in DBX0AN" in text
    assert "Wieder kaufen erst, wenn es um 17:20 über" in text and "Regel:" in text


def test_wiederholter_decisive_baut_auf_dem_vorzustand_auf(monkeypatch, handler_umgebung):
    """Laeuft decisive an einem Tag zweimal, darf der zweite Lauf nicht auf dem
    Ergebnis des ersten aufbauen: sonst klebt ein 'above' bei +0,2 % fest."""
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "below", 1, 1, env="paper", session="2026-09-04")
    _setze_live(monkeypatch, 100.6)
    _decisive()
    assert main.get_eodhd_sma_prior("IUSQ.XETRA", 250, env="paper") == "below"
    _setze_live(monkeypatch, 100.2)          # zweiter Lauf: unter +0,5 %
    resp, _ = _decisive()
    assert resp.get_json()["current_state"] == "below"


def test_vorwarnung_wenn_um_1720_ein_handel_droht(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "below", 1, 1, env="paper", session="2026-09-04")
    _setze_live(monkeypatch, 100.7)
    with main.app.app_context():
        main._handle_eodhd_sma_crossing("IUSQ.XETRA", "MSCI ACWI", 250, 1.0, "$", "advisory", "paper")
    text = handler_umgebung["gesendet"][0]
    assert "Vorwarnung" in text and "KAUFEN" in text and "Noch nicht handeln" in text
    assert main.get_eodhd_sma_state("IUSQ.XETRA", 250, env="paper") == "below"


def test_vorwarnung_schweigt_fern_der_schwelle(monkeypatch, handler_umgebung):
    main.save_eodhd_sma_state("IUSQ.XETRA", 250, "below", 1, 1, env="paper", session="2026-09-04")
    _setze_live(monkeypatch, 97.0)
    with main.app.app_context():
        main._handle_eodhd_sma_crossing("IUSQ.XETRA", "MSCI ACWI", 250, 1.0, "$", "advisory", "paper")
    assert handler_umgebung["gesendet"] == []
