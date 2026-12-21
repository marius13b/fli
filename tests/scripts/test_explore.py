"""Offline tests for ``scripts/explore.py``, replaying the captured Explore response."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time as clock
import urllib.parse
from datetime import date, timedelta
from pathlib import Path

import pytest

from fli.search import client as client_module
from fli.search import explore as explore_module
from fli.search import flights as flights_module
from fli.search.exceptions import SearchHTTPError, SearchTimeoutError
from tests.search.test_search_explore import (
    _body,
    _dest_chunk,
    _dest_record,
    _price_chunk,
    _price_record,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "search" / "fixtures" / "explore_lon_southern_europe.bin"
FLIGHTS_PAGE = FIXTURE.with_name("search_page_jfk_lhr_nonstop_ds1.html")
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
    """Serves Explore replies to POSTs and flight pages to GETs, repeating the last one."""

    def __init__(self, replies, pages):
        """Queue response bodies to serve, or exceptions to raise."""
        self.queues = {"post": list(replies), "get": list(pages)}
        self.posts: list[dict] = []
        self.gets: list[str] = []

    def _next(self, kind, count):
        queue = self.queues[kind]
        reply = queue[min(count, len(queue)) - 1]
        if isinstance(reply, BaseException):
            raise reply
        return _Response(reply)

    def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return self._next("post", len(self.posts))

    def get(self, url, **kwargs):
        self.gets.append(url)
        return self._next("get", len(self.gets))

    def requests(self) -> list[list]:
        """Decode the filters of every Explore request."""
        bodies = [urllib.parse.unquote(p["data"].removeprefix("f.req=")) for p in self.posts]
        return [json.loads(json.loads(body)[1])[3] for body in bodies]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Make a real request, a real pause or a browser window impossible."""

    def refuse(*args, **kwargs):
        raise AssertionError("test tried to reach the outside world")

    monkeypatch.setattr(client_module, "Session", refuse)
    monkeypatch.setattr(script.webbrowser, "open", refuse)
    monkeypatch.setattr(explore_module, "_sleep", lambda _s: None)


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(script.time, "sleep", recorded.append)
    return recorded


@pytest.fixture(scope="module")
def captured() -> str:
    return FIXTURE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def flights_page() -> str:
    return FLIGHTS_PAGE.read_text(encoding="utf-8")


@pytest.fixture
def run(monkeypatch, tmp_path, flights_page):
    """Return a callable that runs the script against canned replies."""

    def _run(*replies, args=(), pages=None):
        client = StubClient(replies, pages or [flights_page])
        for module in (explore_module, flights_module):
            monkeypatch.setattr(module, "get_client", lambda: client)
        files = tmp_path / "explore.json", tmp_path / "explore.html"
        paths = ["--json", str(files[0]), "--html", str(files[1]), "--no-open"]
        return script.main([*args, *paths]), client, *files

    return _run


def _reply(**prices: float | None) -> str:
    """Build an Explore reply with one destination per airport code."""
    records = [_dest_record(f"/m/{code}", code.title(), "Italy") for code in prices]
    fares = [_price_record(f"/m/{c}", p, airport=c) for c, p in prices.items() if p is not None]
    return _body(_dest_chunk(records), _price_chunk(fares))


def _saved(path: Path) -> dict[str, dict]:
    return {d["name"]: d for d in json.loads(path.read_text(encoding="utf-8"))["destinations"]}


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
        "nights": 3,
        "return_date": "2027-03-13",
        "out": None,
        "back": None,
        "usual": None,
    }
    return values | changes


def _data(*destinations: dict) -> dict:
    return {
        "searched_at": "2026-12-21T13:00:00",
        "origin": "CLJ",
        "region": "EUROPE",
        "date": "2027-03-10",
        "direct": False,
        "skipped_nights": [],
        "problem": None,
        "destinations": list(destinations),
    }


def test_defaults_search_every_trip_length_once(run, captured):
    code, client, *_ = run(captured)
    assert code == 0
    assert all("curr=EUR" in post["url"] for post in client.posts)
    requests = client.requests()
    slices = [r[13][0] for r in requests]
    assert [s[2] for s in slices] == [[4, 23, n, n] for n in script.NIGHTS]
    for request, part in zip(requests, slices, strict=True):
        assert request[2] == script.TripType.ROUND_TRIP.value
        assert part[0] == [[["CLJ", 0]]]
        assert part[1] == [[[script.ExploreRegion.EUROPE.value, 6]]]
        assert part[3] == script.MaxStops.ANY.value
        assert part[6] == str(date.today() + timedelta(days=45))
    assert len(client.gets) == 2 * script.WITH_TIMES


def test_arguments_override_the_defaults(run, captured):
    day = str(date.today() + timedelta(days=80))
    args = ["--origin", "otp", "--region", "anywhere", "--date", day, "--direct", "--nights", "2,6"]
    _, client, *_ = run(captured, args=args)
    slices = [r[13][0] for r in client.requests()]
    assert [s[2] for s in slices] == [[4, 23, 2, 2], [4, 23, 6, 6]]
    for part in slices:
        assert part[0] == [[["OTP", 0]]]
        assert part[1] == [[[script.ExploreRegion.ANYWHERE.value, 6]]]
        assert part[3] == script.MaxStops.NON_STOP.value
        assert part[6] == day


def test_keeps_the_cheapest_trip_length_of_each_destination(run):
    replies = [_reply(FCO=50, VIE=30, OSL=None), _reply(FCO=40, VIE=30), _reply(FCO=45, BCN=70)]
    error = SearchHTTPError("stop before times", status_code=429)
    _, _, path, _ = run(*replies, args=["--nights", "2,3,7"], pages=[error])
    saved = _saved(path)
    assert {n: (d["price"], d["nights"]) for n, d in saved.items()} == {
        "Vie": (30, 3),  # same price, so the longer stay wins
        "Fco": (40, 3),
        "Bcn": (70, 7),
        "Osl": (None, 2),
    }
    assert list(saved) == ["Vie", "Fco", "Bcn", "Osl"]
    start = date.today() + timedelta(days=45)
    assert saved["Bcn"]["return_date"] == str(start + timedelta(days=7))


def test_times_come_from_the_flight_search(run, capsys):
    _, client, path, html_path = run(_reply(FCO=50), args=["--nights", "3"])
    assert len(client.gets) == 2
    deal = _saved(path)["Fco"]
    assert deal["price"] != 50  # replaced by the fare the times belong to
    for flight in (deal["out"], deal["back"]):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", flight["departs"])
        assert flight["via"] == []
        assert flight["airlines"]
    html = html_path.read_text(encoding="utf-8")
    assert html.count('<div class="zbor">') == 2
    assert deal["out"]["departs"][11:] in html
    assert f"dus {deal['out']['departs'][11:]}" in capsys.readouterr().out


def test_rating_uses_the_range_from_the_same_page(run, capsys):
    fetch = flights_module.fetch_payload
    _, client, path, html_path = run(_reply(FCO=50), args=["--nights", "3"])
    assert len(client.gets) == 2  # no request beyond the ones for the times
    assert _saved(path)["Fco"]["usual"] == {"low": 280, "high": 295}
    assert "preț obișnuit" in html_path.read_text(encoding="utf-8")
    assert "Preț obișnuit, de obicei 280 USD – 295 USD" in capsys.readouterr().out
    assert flights_module.fetch_payload is fetch


def _insight(current=100, low=80, high=120) -> list:
    pairs = [[None, v] for v in (current, 100, 0, low, high)]
    return [None] * 5 + [[4, *pairs, 1]]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_insight(), {"low": 80, "high": 120}),
        (_insight(current=60), None),  # rates some other fare, e.g. one way
        (_insight(low=130), None),
        (_insight(low=None), None),
        ([None] * 6, None),
        ([], None),
        (None, None),
    ],
)
def test_usual_range_is_dropped_when_in_doubt(payload, expected):
    assert script.usual_range(payload, 100) == expected


@pytest.mark.parametrize(
    ("price", "label"),
    [(79, "preț bun"), (80, "preț obișnuit"), (120, "preț obișnuit"), (121, "preț mare")],
)
def test_verdict(price, label):
    deal = _destination(price=price, usual={"low": 80, "high": 120})
    assert script.verdict(deal)[1] == label
    html = script.page(_data(deal))
    assert f">{label}</span>" in html
    assert f"{label.capitalize()}, de obicei 80 € – 120 €" in html


def test_files_from_before_ratings_still_draw():
    deal = _destination()
    del deal["usual"]
    html = script.page(_data(deal))
    assert 'class="nota' not in html
    assert "Preț bun" not in html


def test_throttled_flight_search_stops_and_keeps_the_table(run, capsys):
    error = SearchHTTPError("too many requests", status_code=429)
    code, client, path, html_path = run(
        _reply(FCO=50, VIE=30, BCN=70), args=["--nights", "3"], pages=[error]
    )
    assert code == 0
    assert len(client.gets) == 1
    assert [d["price"] for d in _saved(path).values()] == [30, 50, 70]
    assert "HTTP 429" in capsys.readouterr().err
    html = html_path.read_text(encoding="utf-8")
    assert "s-a oprit mai devreme" in html
    assert '<div class="zbor">' not in html


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--region", "MARTE"], "SOUTHERN_EUROPE"),
        (["--origin", "QQQ"], "aeroport necunoscut"),
        (["--date", "10.03.2027"], "AAAA-LL-ZZ"),
        (["--date", "2020-01-01"], "a trecut"),
        (["--nights", "două"], "nopți invalide"),
        (["--nights", "2,30"], "între 1 și 23"),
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
            _destination(country=None, airline_name=None, nights=1, return_date="2027-03-11"),
        )
    )
    body = html.split("<tbody>")[1].split("</tbody>")[0]
    rows = [
        [
            " ".join(re.sub(r"<[^>]+>", " ", cell).split())
            for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row)
        ]
        for row in body.split("</tr>")[:-1]
    ]
    when = "miercuri 10 mar – sâmbătă 13 mar 4 zile, 3 nopți"
    short = "miercuri 10 mar – joi 11 mar 2 zile, 1 noapte"
    assert rows == [
        ["Viena FCO", "Italy", "24,50 €", when, "Wizz Air", "1 escală", "45 min"],
        ["Roma FCO", "–", "30 €", short, "W4", "direct", "2 h 5 min"],
        ["Tokyo FCO", "Italy", "1.234 €", when, "Wizz Air", "2 escale", "18 h"],
    ]
    assert '<p class="pret">24,50 €</p>' in html


def test_page_without_any_price_says_so():
    html = script.page(_data(_destination(price=None)))
    assert "niciun preț" in html
    assert "<table>" not in html


def test_names_are_escaped():
    html = script.page(_data(_destination(name="<script>x</script>", country="A&B")))
    assert "<script>" not in html
    assert "A&amp;B" in html


def test_refused_trip_length_is_skipped_not_retried(run, captured):
    code, client, path, html_path = run(captured, ERROR_13, captured, args=["--nights", "2,3,4"])
    assert code == 0
    assert len(client.posts) == 3
    assert json.loads(path.read_text(encoding="utf-8"))["skipped_nights"] == [3]
    assert "duratele de: 3 nopți" in html_path.read_text(encoding="utf-8")


def test_repeated_refusals_end_the_run(run, capsys):
    attempts = explore_module.EXPLORE_ATTEMPTS
    code, client, json_path, html_path = run(ERROR_13)
    assert code == 1
    assert len(client.posts) == script.MAX_REFUSALS
    assert client.gets == []
    assert not json_path.exists() and not html_path.exists()
    error = capsys.readouterr().err
    assert "eroarea 13" in error and "Traceback" not in error
    assert explore_module.EXPLORE_ATTEMPTS == attempts


def test_every_length_refused_is_an_error(run):
    code, client, *_ = run(ERROR_13, args=["--nights", "2,3"])
    assert code == 1
    assert len(client.posts) == 2


def test_throttling_midway_keeps_what_was_found(run, captured):
    error = SearchHTTPError("too many requests", status_code=429)
    code, client, path, _ = run(captured, error)
    assert code == 0
    assert len(client.posts) == 2
    assert client.gets == []
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["skipped_nights"] == list(script.NIGHTS[1:])
    assert "429" in data["problem"]


def test_retry_is_opt_in(run, captured):
    code, client, *_ = run(ERROR_13, captured, args=["--retry", "--nights", "3"])
    assert code == 0
    assert len(client.posts) == 2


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
    assert len(client.posts) == 1
    assert client.gets == []
    assert message in capsys.readouterr().err
    assert json_path.read_text(encoding="utf-8") == "old json"
    assert html_path.read_text(encoding="utf-8") == "old html"


def test_redraw_rebuilds_the_page_without_a_request(run, captured):
    _, _, _, html_path = run(captured)
    first = html_path.read_text(encoding="utf-8")
    html_path.unlink()
    code, client, *_ = run(captured, args=["--redraw"])
    assert code == 0
    assert client.posts == client.gets == []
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


class _December(date):
    """A fixed today, so that the month under test never becomes the past."""

    @classmethod
    def today(cls):
        return cls(2026, 12, 21)


@pytest.fixture
def december(monkeypatch):
    monkeypatch.setattr(script, "date", _December)


BLOCKED = SearchHTTPError("stop before times", status_code=429)
APRIL = ["--month", "2027-04", "--nights", "3"]


def _asked_days(client) -> list[str]:
    return [r[13][0][6] for r in client.requests()]


@pytest.mark.parametrize(
    ("day", "nights", "expected"),
    [
        ("2027-04-01", 3, True),  # Thursday to Sunday
        ("2027-04-03", 1, True),  # Saturday to Sunday
        ("2027-04-04", 3, False),  # Sunday to Wednesday
        ("2027-04-07", 3, False),  # Wednesday to Saturday, home before the night
        ("2027-04-05", 7, True),
    ],
)
def test_is_weekend(day, nights, expected):
    assert script.is_weekend(date.fromisoformat(day), nights) is expected


def test_month_asks_every_day_once_weekends_first(run, december):
    code, client, *_ = run(_reply(FCO=50), args=[*APRIL, "--direct"], pages=[BLOCKED])
    days = _asked_days(client)
    assert code == 0
    assert sorted(days) == [f"2027-04-{n:02}" for n in range(1, 31)]
    weekend = [script.is_weekend(date.fromisoformat(d), 3) for d in days]
    assert weekend == sorted(weekend, reverse=True) and sum(weekend) == 14
    assert {tuple(r[13][0][2]) for r in client.requests()} == {(4, 23, 3, 3)}


def test_month_keeps_the_best_weekend_and_the_best_other_day(run, december, capsys):
    weekend = [_reply(FCO=90, OSL=None)] * 5 + [_reply(FCO=60)] + [_reply(FCO=80)] * 8
    others = [_reply(FCO=55)] * 3 + [_reply(FCO=40, VIE=20)] + [_reply(FCO=70)] * 12
    code, client, path, html_path = run(*weekend, *others, args=APRIL, pages=[BLOCKED])
    assert code == 0
    days = _asked_days(client)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [(d["name"], d["price"], d["date"]) for d in data["destinations"]] == [
        ("Fco", 60, days[5]),  # the weekend comes first, though other days are cheaper
        ("Vie", 20, days[17]),
        ("Fco", 40, days[17]),
        ("Osl", None, days[0]),
    ]
    html = html_path.read_text(encoding="utf-8")
    assert html.index("Oferte de weekend") < html.index("Oferte în alte zile")
    assert "în aprilie 2027</h1>" in html and "ofertă de weekend</p>" in html
    assert "nu apar în tabel: 1." in html
    out = capsys.readouterr().out
    assert out.index("Oferte de weekend") < out.index("60 ") < out.index("Oferte în alte zile")


def test_month_looks_up_times_on_each_deals_own_day(run, december):
    _, client, path, _ = run(_reply(FCO=50), args=APRIL)
    deals = json.loads(path.read_text(encoding="utf-8"))["destinations"]
    assert len(client.gets) == 2 * len(deals) == 4
    assert all(d["out"] and d["back"] for d in deals)


def test_month_tries_refused_days_again(run, december):
    replies = [ERROR_13, ERROR_13, _reply(FCO=50)]
    code, client, path, _ = run(*replies, args=APRIL, pages=[BLOCKED])
    days = _asked_days(client)
    assert code == 0
    assert len(days) == 32 and days[30:] == days[:2]
    assert json.loads(path.read_text(encoding="utf-8"))["skipped_days"] == []


def test_month_stops_on_throttling_and_names_the_missing_days(run, december, capsys, pauses):
    replies = [_reply(FCO=50)] * 14 + [ERROR_13]
    code, client, path, html_path = run(*replies, args=APRIL)
    assert code == 0
    assert len(client.posts) == 14 + script.RANGE_REFUSALS
    assert client.gets == []
    assert pauses.count(script.RANGE_COOLDOWN) == 1
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["skipped_days"]) == 16
    assert "eroarea 13" in data["problem"]
    missing = "neverificate: 4, 5, 6, 7, 11,"
    assert missing in html_path.read_text(encoding="utf-8")
    assert missing in capsys.readouterr().out


def test_month_fully_refused_is_an_error(run, december):
    code, client, json_path, _ = run(ERROR_13, args=APRIL)
    assert code == 1
    assert len(client.posts) == script.RANGE_REFUSALS
    assert not json_path.exists()


def test_current_month_skips_the_days_already_gone(run, december):
    args = ["--month", "2026-12"]
    _, client, *_ = run(_reply(FCO=50), args=args, pages=[BLOCKED])
    assert sorted(_asked_days(client)) == [f"2026-12-{n}" for n in range(22, 32)]


def test_month_redraws_the_same_page(run, december):
    _, _, _, html_path = run(_reply(FCO=50), args=APRIL)
    first = html_path.read_text(encoding="utf-8")
    code, client, *_ = run("", args=["--redraw"])
    assert code == 0 and client.posts == []
    assert html_path.read_text(encoding="utf-8") == first


def test_currency_reaches_both_searches(run):
    _, client, *_ = run(_reply(FCO=50), args=["--nights", "3", "--currency", "RON"])
    assert all("curr=RON" in url for url in [client.posts[0]["url"], *client.gets])


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--month", "aprilie"], "AAAA-LL"),
        (["--month", "2020-04"], "a trecut"),
        (["--month", "2027-04", "--nights", "2,3"], "o singură durată"),
        (["--month", "2027-04", "--retry"], "--retry"),
        (["--month", "2027-04", "--date", "2027-04-02"], "not allowed"),
    ],
)
def test_bad_month_arguments_make_no_request(run, december, capsys, args, message):
    with pytest.raises(SystemExit) as exc:
        run("", args=args)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_next_days_are_searched_weekends_first(run, december, capsys):
    replies = [_reply(FCO=50)] * 38 + [ERROR_13]
    args = ["--days", "90"]
    code, client, path, html_path = run(*replies, args=args)
    assert code == 0
    days = _asked_days(client)
    everything = [str(date(2026, 12, 21) + timedelta(days=n)) for n in range(1, 91)]
    assert len(days) == 38 + script.RANGE_REFUSALS
    assert all(script.is_weekend(date.fromisoformat(d), 3) for d in days[:38])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["skipped_days"] == sorted(set(everything) - set(days[:38]))
    html = html_path.read_text(encoding="utf-8")
    assert "în următoarele 90 de zile</h1>" in html
    assert re.search(r"neverificate: 22, 23, [\d, ]+ decembrie; [\d, ]+ ianuarie; ", html)
    assert "Oferte de weekend" in capsys.readouterr().out


def test_next_days_ask_each_day_once(run, december):
    _, client, *_ = run(_reply(FCO=50), args=["--days", "90"], pages=[BLOCKED])
    days = _asked_days(client)
    assert len(days) == len(set(days)) == 90
    assert (min(days), max(days)) == ("2026-12-22", "2027-03-21")


@pytest.mark.parametrize("value", ["0", "91", "-3", "multe"])
def test_bad_day_count_makes_no_request(run, capsys, value):
    with pytest.raises(SystemExit):
        run("", args=[f"--days={value}"])
    assert "între 1 și 90" in capsys.readouterr().err


def test_at_most_four_requests_a_minute():
    assert 60 / script.REQUEST_INTERVAL <= 4


@pytest.mark.parametrize("args", [["--nights", "2,3"], ["--days", "2"]])
def test_every_request_waits_its_turn(monkeypatch, tmp_path, flights_page, args):
    """Run the library's real client, with only the network and the interval replaced."""
    sent: list[float] = []

    class Session:
        def _send(self, reply):
            sent.append(clock.monotonic())
            return _Response(reply)

        def post(self, url, **kwargs):
            return self._send(_reply(FCO=50))

        def get(self, url, **kwargs):
            return self._send(flights_page)

    client = client_module.Client()
    monkeypatch.setattr(client, "_session", Session)
    for module in (explore_module, flights_module):
        monkeypatch.setattr(module, "get_client", lambda: client)
    monkeypatch.setattr(script, "REQUEST_INTERVAL", 0.1)
    paths = ["--json", str(tmp_path / "a.json"), "--html", str(tmp_path / "a.html"), "--no-open"]
    assert script.main([*args, *paths]) == 0
    assert len(sent) >= 4  # two Explore searches, then two pages for the times
    assert min(b - a for a, b in zip(sent, sent[1:], strict=False)) >= 0.09
