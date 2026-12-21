"""Offline tests for ``scripts/explore_email.py``: no search and no email is real."""

from __future__ import annotations

import json
import smtplib
import sys
from pathlib import Path

import pytest

from fli.search.exceptions import SearchHTTPError, SearchTimeoutError

if sys.platform != "win32":
    pytest.skip("reads Windows Credential Manager", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import explore_email as script  # noqa: E402


def _data(**changes):
    deal = {
        "name": "Milano <b>",
        "country": "Italia",
        "price": 190,
        "currency": "RON",
        "nights": 3,
        "return_date": "2027-02-07",
        "usual": {"low": 225, "high": 400},
        "out": {"departs": "2027-02-04T06:10", "arrives": "2027-02-04T07:05"},
        "back": {"departs": "2027-02-07T21:30", "arrives": "2027-02-08T00:15"},
    }
    return {
        "date": "2027-02-04",
        "direct": True,
        "skipped_nights": [],
        "problem": None,
        "destinations": [deal],
    } | changes


def _bodies(message):
    return [message.get_body((kind,)).get_content() for kind in ("plain", "html")]


@pytest.fixture
def outbox(monkeypatch):
    """Collect emails instead of sending them."""
    sent = []
    monkeypatch.setattr(script, "read_credential", lambda: ("me@example.com", "secret"))
    monkeypatch.setattr(script, "send", lambda message, address, key: sent.append(message))
    return sent


def test_deals_message_shows_price_times_and_rating():
    message = script.deals_message(_data())
    assert message["Subject"] == "Zboruri din Cluj: Milano <b> la 190 lei"
    for body in _bodies(message):
        assert "190 lei" in body and "06:10 → 07:05" in body and "Preț bun" in body
    html = _bodies(message)[1]
    assert "Milano &lt;b&gt;" in html and "Milano <b>" not in html
    assert "(luni 8 feb)" in html


def test_deals_message_without_times_or_prices():
    bare = _data()["destinations"][0] | {"out": None, "back": None, "usual": None}
    assert "Dus:" not in _bodies(script.deals_message(_data(destinations=[bare])))[1]
    empty = script.deals_message(_data(destinations=[bare | {"price": None}]))
    assert "fără prețuri" in empty["Subject"]


def _range_data(**changes):
    milano = _data()["destinations"][0] | {"name": "Milano", "date": "2027-02-04"}
    other = {"date": "2027-02-09", "return_date": "2027-02-12", "out": None, "back": None}
    cheap = [milano | other | {"name": f"Oraș {n}", "price": 100 + n} for n in range(7)]
    return _data(days=90, skipped_days=[], destinations=[*cheap, milano]) | changes


def test_range_lists_every_deal_weekends_first():
    message = script.deals_message(_range_data())
    assert message["Subject"] == "Zboruri din Cluj: Milano la 190 lei"  # not the cheaper Tuesday
    html = _bodies(message)[1]
    assert html.index("Oferte de weekend") < html.index("Milano, Italia")
    assert html.index("Milano, Italia") < html.index("Oferte în alte zile") < html.index("Oraș 0")
    assert "Oraș 6" in html and "următoarele 90 de zile" in html
    assert "marți 9 feb – vineri 12 feb" in html


def test_range_names_the_days_not_searched():
    message = script.deals_message(_range_data(skipped_days=["2027-02-10", "2027-03-02"]))
    for body in _bodies(message):
        assert body.count("neverificate: 10 februarie; 2 martie.") == 1


def test_partial_search_is_named():
    message = script.deals_message(_data(problem="Oprit de Google.", skipped_nights=[5, 7]))
    for body in _bodies(message):
        assert "Oprit de Google." in body and "5, 7 nopți" in body


def test_passing_failure_is_retried_in_ron(monkeypatch):
    replies = [SearchTimeoutError("slow"), _data()]
    waits = []

    def search(*args, **kwargs):
        assert script.explore.CURRENCY == "RON" and kwargs["direct"] is True
        assert len(args[2]) == 90 and args[3] == 3 and kwargs["period"] == {"days": 90}
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(script.explore, "CURRENCY", "EUR")
    monkeypatch.setattr(script.explore, "search_days", search)
    monkeypatch.setattr(script.time, "sleep", waits.append)
    assert script.find_deals() == _data()
    assert waits == [script.SEARCH_PAUSE]


@pytest.mark.parametrize(
    "error", [SearchHTTPError("slow down", status_code=429), RuntimeError("bug")]
)
def test_failure_is_emailed_without_retry(monkeypatch, outbox, error):
    calls = []

    def search(*args, **kwargs):
        calls.append(1)
        raise error

    monkeypatch.setattr(script.explore, "CURRENCY", "EUR")
    monkeypatch.setattr(script.explore, "search_days", search)
    assert script.main([]) == 1
    assert len(calls) == 1 and len(outbox) == 1
    assert "nu a reușit" in outbox[0]["Subject"]


def test_preview_needs_no_password_and_sends_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(script, "read_credential", lambda: pytest.fail("read the password"))
    monkeypatch.setattr(script, "send", lambda *args: pytest.fail("sent an email"))
    (tmp_path / "data.json").write_text(json.dumps(_data()), encoding="utf-8")
    argv = ["--data", str(tmp_path / "data.json"), "--preview", str(tmp_path / "mail.html")]
    assert script.main(argv) == 0
    assert "190 lei" in (tmp_path / "mail.html").read_text(encoding="utf-8")


def test_missing_password_stops_before_searching(monkeypatch, capsys):
    monkeypatch.setattr(script, "CREDENTIAL", "unused")
    read = script.read_credential
    monkeypatch.setattr(script, "read_credential", lambda: read("fli-test-does-not-exist"))
    monkeypatch.setattr(script, "find_deals", lambda: pytest.fail("searched"))
    assert script.main([]) == 1
    assert "Credential Manager" in capsys.readouterr().err


def test_send_goes_through_resend_to_the_stored_address(monkeypatch):
    log = []

    class Server:
        def __init__(self, host, port, timeout):
            log.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def login(self, user, password):
            log.append((user, password))

        def send_message(self, message):
            log.append((message["From"], message["To"]))

    monkeypatch.setattr(smtplib, "SMTP_SSL", Server)
    script.send(script.failure_message("x"), "me@example.com", "secret")
    assert log == [
        ("smtp.resend.com", 465),
        ("resend", "secret"),
        (script.SENDER, "me@example.com"),
    ]
