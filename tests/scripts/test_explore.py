"""Offline tests for ``scripts/explore.py``, replaying the captured Explore response."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import urllib.parse
from datetime import date, timedelta
from pathlib import Path

import pytest

from fli.search import client as client_module
from fli.search import explore as explore_module
from fli.search.exceptions import SearchHTTPError, SearchTimeoutError

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "search" / "fixtures" / "explore_lon_southern_europe.bin"
ERROR_13 = ")]}'\n\n" + json.dumps([["wrb.fr", None, None, None, None, [13]]])


def _load_module():
    path = REPO_ROOT / "scripts" / "explore.py"
    spec = importlib.util.spec_from_file_location("explore_script", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _load_module()


class _Response:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class StubClient:
    """Answers each request with the next reply, repeating the last one."""

    def __init__(self, *replies):
        """Queue response bodies to serve, or exceptions to raise."""
        self.replies = list(replies)
        self.calls: list[dict] = []

    def post(self, url, **kwargs):
        reply = self.replies[min(len(self.calls), len(self.replies) - 1)]
        self.calls.append({"url": url, **kwargs})
        if isinstance(reply, BaseException):
            raise reply
        return _Response(reply)

    def request(self) -> list:
        """Decode the filters sent with the only request."""
        (call,) = self.calls
        wrapped = json.loads(urllib.parse.unquote(call["data"].removeprefix("f.req=")))
        return json.loads(wrapped[1])[3][13][0]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Make a real request, a real pause or a browser window impossible."""

    def refuse(*args, **kwargs):
        raise AssertionError("test tried to reach the outside world")

    monkeypatch.setattr(client_module, "Session", refuse)
    monkeypatch.setattr(script.webbrowser, "open", refuse)
    monkeypatch.setattr(explore_module, "_sleep", lambda _s: None)


@pytest.fixture(scope="module")
def captured() -> str:
    return FIXTURE.read_text(encoding="utf-8")


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Return a callable that runs the script against canned replies."""

    def _run(*replies, args=()):
        client = StubClient(*replies)
        monkeypatch.setattr(explore_module, "get_client", lambda: client)
        files = tmp_path / "explore.json", tmp_path / "explore.html"
        paths = ["--json", str(files[0]), "--html", str(files[1]), "--no-open"]
        return script.main([*args, *paths]), client, *files

    return _run


def _destination(**changes) -> dict:
    values = {
        "name": "Roma",
        "country": "Italy",
        "price": 30.0,
        "currency": "EUR",
        "airline": "W4",
        "airline_name": "Wizz Air",
        "stops": 0,
        "duration_minutes": 125,
        "destination_airport": "FCO",
    }
    return values | changes


def _data(*destinations: dict) -> dict:
    return {
        "searched_at": "2026-12-21T13:00:00",
        "origin": "CLJ",
        "region": "EUROPE",
        "date": "2027-03-10",
        "direct": False,
        "destinations": list(destinations),
    }


def test_defaults_are_sent_in_a_single_request(run, captured):
    code, client, *_ = run(captured)
    assert code == 0
    assert "curr=EUR" in client.calls[0]["url"]
    request = client.request()
    assert request[0] == [[["CLJ", 0]]]
    assert request[1] == [[[script.ExploreRegion.EUROPE.value, 6]]]
    assert request[3] == script.MaxStops.ANY.value
    assert request[6] == str(date.today() + timedelta(days=45))


def test_arguments_override_the_defaults(run, captured):
    day = str(date.today() + timedelta(days=80))
    args = ["--origin", "otp", "--region", "anywhere", "--date", day, "--direct"]
    _, client, *_ = run(captured, args=args)
    request = client.request()
    assert request[0] == [[["OTP", 0]]]
    assert request[1] == [[[script.ExploreRegion.ANYWHERE.value, 6]]]
    assert request[3] == script.MaxStops.NON_STOP.value
    assert request[6] == day


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--region", "MARTE"], "SOUTHERN_EUROPE"),
        (["--origin", "QQQ"], "aeroport necunoscut"),
        (["--date", "10.03.2027"], "AAAA-LL-ZZ"),
        (["--date", "2020-01-01"], "a trecut"),
    ],
)
def test_bad_arguments_make_no_request(run, captured, capsys, args, message):
    with pytest.raises(SystemExit) as exc:
        run(captured, args=args)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_json_keeps_every_destination_and_html_lists_the_priced_ones(run, captured):
    _, _, json_path, html_path = run(captured)
    destinations = json.loads(json_path.read_text(encoding="utf-8"))["destinations"]
    prices = [d["price"] for d in destinations if d["price"] is not None]
    assert len(destinations) > len(prices) >= 20
    assert prices == sorted(prices)
    assert [d["price"] for d in destinations[: len(prices)]] == prices  # unpriced ones last

    html = html_path.read_text(encoding="utf-8")
    assert html.count("<tr>") == len(prices) + 1
    assert f"nu apar în tabel: {len(destinations) - len(prices)}." in html
    assert "http" not in html  # self-contained: no external scripts, fonts or links


def test_table_is_sorted_and_readable():
    html = script.page(
        _data(
            _destination(name="Tokyo", price=1234.0, stops=2, duration_minutes=1080),
            _destination(name="Fără preț", price=None),
            _destination(name="Viena", price=24.5, stops=1, duration_minutes=45),
            _destination(country=None, airline_name=None),
        )
    )
    body = html.split("<tbody>")[1].split("</tbody>")[0]
    rows = [
        [re.sub(r"<[^>]+>", "", cell) for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row)]
        for row in body.split("</tr>")[:-1]
    ]
    assert rows == [
        ["Viena FCO", "Italy", "24,50 €", "Wizz Air", "1 escală", "45 min"],
        ["Roma FCO", "–", "30 €", "W4", "direct", "2 h 5 min"],
        ["Tokyo FCO", "Italy", "1.234 €", "Wizz Air", "2 escale", "18 h"],
    ]
    assert '<p class="pret">24,50 €</p>' in html
    assert "plecare pe 10 mar 2027" in html


def test_page_without_any_price_says_so():
    html = script.page(_data(_destination(price=None)))
    assert "niciun preț" in html
    assert "<table>" not in html


def test_names_are_escaped():
    html = script.page(_data(_destination(name="<script>x</script>", country="A&B")))
    assert "<script>" not in html
    assert "A&amp;B" in html


def test_refused_search_stops_after_one_request(run, capsys):
    attempts = explore_module.EXPLORE_ATTEMPTS
    code, client, json_path, html_path = run(ERROR_13)
    assert code == 1
    assert len(client.calls) == 1
    assert not json_path.exists() and not html_path.exists()
    error = capsys.readouterr().err
    assert "eroarea 13" in error and "Traceback" not in error
    assert explore_module.EXPLORE_ATTEMPTS == attempts


def test_retry_is_opt_in(run, captured):
    code, client, *_ = run(ERROR_13, captured, args=["--retry"])
    assert code == 0
    assert len(client.calls) == 2


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (SearchHTTPError("too many requests", status_code=429), "HTTP 429"),
        (SearchTimeoutError("timed out"), "contactat"),
        ("<html>blocked</html>", "throttling"),
    ],
)
def test_failed_search_keeps_the_previous_files(run, tmp_path, capsys, reply, message):
    (tmp_path / "explore.json").write_text("old json", encoding="utf-8")
    (tmp_path / "explore.html").write_text("old html", encoding="utf-8")
    code, client, json_path, html_path = run(reply)
    assert code == 1
    assert len(client.calls) == 1
    assert message in capsys.readouterr().err
    assert json_path.read_text(encoding="utf-8") == "old json"
    assert html_path.read_text(encoding="utf-8") == "old html"


def test_redraw_rebuilds_the_page_without_a_request(run, captured):
    _, _, _, html_path = run(captured)
    first = html_path.read_text(encoding="utf-8")
    html_path.unlink()
    code, client, *_ = run(captured, args=["--redraw"])
    assert code == 0
    assert client.calls == []
    assert html_path.read_text(encoding="utf-8") == first


@pytest.mark.parametrize(
    ("content", "message"), [(None, "nu pot citi"), ("{}", "formatul"), ("nope", "formatul")]
)
def test_redraw_without_a_usable_json_is_a_clear_error(run, tmp_path, capsys, content, message):
    if content is not None:
        (tmp_path / "explore.json").write_text(content, encoding="utf-8")
    code, _, _, html_path = run("", args=["--redraw"])
    assert code == 1
    assert message in capsys.readouterr().err
    assert not html_path.exists()
