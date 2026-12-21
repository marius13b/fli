"""Offline tests for ``scripts/track.py``: every page comes from a stub client."""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from fli.search import _concurrency, _tfs
from fli.search import client as client_module
from fli.search import dates as dates_module
from fli.search.exceptions import SearchHTTPError, SearchTimeoutError
from tests.search._pages import as_search_page

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_PAGE = REPO_ROOT / "tests" / "search" / "fixtures" / "search_page_jfk_lhr_nonstop_ds1.html"
THROTTLE_STUB = as_search_page([[None, None, 0, "id"], [[8, None, None]]])
EMPTY_PAGE = as_search_page([None, None, [[]], None])


def _load_module():
    sys.path.insert(0, str(REPO_ROOT / "scripts"))  # as when run as a script
    path = REPO_ROOT / "scripts" / "track.py"
    spec = importlib.util.spec_from_file_location("track", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


track = _load_module()


class _Response:
    url = "https://www.google.com/travel/flights"

    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class StubClient:
    """Answers each page request with the next reply, repeating the last one."""

    def __init__(self, *replies):
        """Queue page bodies to serve, or exceptions to raise."""
        self.replies = list(replies)
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        reply = self.replies[min(len(self.urls), len(self.replies) - 1)]
        self.urls.append(url)
        if isinstance(reply, BaseException):
            raise reply
        return _Response(reply)

    def _reset_cookies(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Make a real request or notification impossible and restore the shared worker cap."""

    def refuse(*args, **kwargs):
        raise AssertionError("test tried to reach the outside world")

    monkeypatch.setattr(client_module, "Session", refuse)
    monkeypatch.setattr(_tfs, "_sleep", lambda _s: None)
    monkeypatch.setattr(track.subprocess, "run", refuse)
    workers = _concurrency._executor_max_workers
    yield
    _concurrency.configure_concurrency(workers)


@pytest.fixture
def pauses(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(track.time, "sleep", recorded.append)
    return recorded


@pytest.fixture
def alerts(monkeypatch):
    """Record notifications instead of showing them."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(track, "notify", lambda title, body: sent.append((title, body)))
    return sent


@pytest.fixture
def run(monkeypatch, tmp_path, pauses):
    """Return a callable that runs the tracker against canned replies."""
    csv_path = tmp_path / "prices.csv"

    def _run(*replies, routes=None):
        client = StubClient(*replies)
        monkeypatch.setattr(dates_module, "get_client", lambda: client)
        path = tmp_path / "routes.json"
        path.write_text(json.dumps(_routes() if routes is None else routes), encoding="utf-8")
        code = track.main(["--routes", str(path), "--csv", str(csv_path)])
        return code, client, csv_path

    return _run


def _routes(days: int = 2, **extra) -> list[dict]:
    start = date.today() + timedelta(days=30)
    dates = {"from": str(start), "to": str(start + timedelta(days=days - 1))}
    return [
        {"origin": "CLJ", "destination": destination, **dates, **extra}
        for destination in ("LTN", "BCN")
    ]


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.reader(file))


@pytest.fixture(scope="module")
def real_page() -> str:
    return REAL_PAGE.read_text(encoding="utf-8")


def test_saves_every_priced_date_in_eur(run, real_page):
    code, client, path = run(real_page)

    assert code == 0
    header, *rows = _rows(path)
    assert header == ["checked_at", "route", "flight_date", "price", "currency"]
    assert [r[1] for r in rows] == ["CLJ-LTN", "CLJ-LTN", "CLJ-BCN", "CLJ-BCN"]
    start = date.today() + timedelta(days=30)
    assert [r[2] for r in rows[:2]] == [str(start), str(start + timedelta(days=1))]
    assert all(float(r[3]) > 0 and r[4] == "EUR" for r in rows)
    assert len(client.urls) == 4
    assert all("curr=EUR" in url for url in client.urls)


def test_one_search_per_route_with_a_pause_only_between_routes(run, real_page, pauses, monkeypatch):
    searches = []
    original = dates_module.SearchDates.search

    def counting(self, filters, **kwargs):
        searches.append(filters)
        return original(self, filters, **kwargs)

    monkeypatch.setattr(dates_module.SearchDates, "search", counting)
    run(real_page)

    assert len(searches) == 2
    assert all(f.stops == track.MaxStops.NON_STOP for f in searches)
    assert len(pauses) == 1
    assert 5 <= pauses[0] <= 10
    assert _concurrency._executor_max_workers == 1


def test_second_run_keeps_old_rows_and_a_single_header(run, real_page):
    _, _, path = run(real_page)
    before = path.read_bytes()
    run(real_page)

    assert path.read_bytes().startswith(before)
    rows = _rows(path)
    assert len(rows) == 1 + 4 + 4
    assert rows.count(track.FIELDS) == 1


def test_file_without_trailing_newline_is_not_corrupted(run, real_page, tmp_path):
    old = "2026-01-01T09:00:00,CLJ-LTN,2026-03-01,40,EUR"
    (tmp_path / "prices.csv").write_text(",".join(track.FIELDS) + "\n" + old, encoding="utf-8")
    _, _, path = run(real_page)
    rows = _rows(path)
    assert rows[1] == old.split(",")
    assert all(len(r) == 5 for r in rows)


def test_rate_limit_stops_the_run_without_retrying(run, pauses, capsys):
    code, client, path = run(SearchHTTPError("too many requests", status_code=429))

    assert code == 1
    assert len(client.urls) == 2  # one per date of the first route, none for the second
    assert pauses == []
    assert _rows(path) == [track.FIELDS]
    error = capsys.readouterr().err
    assert "HTTP 429" in error and "CLJ-LTN" in error
    assert "Traceback" not in error


def test_blocked_page_stops_the_run(run, pauses, capsys):
    code, _, _ = run("<html></html>")
    assert code == 1
    assert pauses == []
    assert "throttling" in capsys.readouterr().err


@pytest.mark.parametrize("page", [THROTTLE_STUB, EMPTY_PAGE])
def test_no_prices_stops_the_run(run, pauses, capsys, page):
    code, _, path = run(page)
    assert code == 1
    assert pauses == []
    assert _rows(path) == [track.FIELDS]
    assert "throttling" in capsys.readouterr().err


def test_partial_failure_saves_prices_then_stops(run, real_page, pauses, capsys):
    code, client, path = run(real_page, SearchHTTPError("slow down", status_code=429))

    assert code == 1
    assert len(client.urls) == 2
    assert pauses == []
    assert len(_rows(path)) == 2
    output = capsys.readouterr()
    assert "1 din 2 zile" in output.out
    assert "au fost salvate" in output.err


def test_dates_without_flights_are_not_an_error(run, real_page, capsys):
    code, _, path = run(real_page, EMPTY_PAGE, real_page)
    assert code == 0
    assert len(_rows(path)) == 1 + 1 + 2
    assert "1 din 2 zile" in capsys.readouterr().out


def test_failure_on_second_route_keeps_the_first(run, real_page, capsys):
    code, _, path = run(real_page, real_page, SearchTimeoutError("timed out"))
    assert code == 1
    assert {r[1] for r in _rows(path)[1:]} == {"CLJ-LTN"}
    assert "CLJ-BCN" in capsys.readouterr().err


def test_past_dates_are_clamped_and_finished_routes_skipped(run, real_page, pauses, capsys):
    today = date.today()
    finished, running = _routes()
    finished |= {"from": str(today - timedelta(days=9)), "to": str(today - timedelta(days=3))}
    running |= {"from": str(today - timedelta(days=9)), "to": str(today + timedelta(days=1))}
    code, client, _ = run(real_page, routes=[finished, running])
    assert code == 0
    assert len(client.urls) == 2
    assert pauses == []
    assert "CLJ-LTN: intervalul a trecut" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        ([], "cel puțin o rută"),
        (["CLJ-LTN"], "Ruta 1"),
        ([{"origin": "CLJ"}], "destination"),
        ([_routes()[0], {**_routes()[1], "destination": "QQQ"}], "Ruta 2"),
        (_routes(days=32), "limita de 31"),
        ([{**_routes()[0], "from": "2999-01-01"}], "după"),
        ([{**_routes()[0], "from": "01.02.2027"}], "Ruta 1"),
        (_routes(max_stops="SEVEN"), "Ruta 1"),
        (_routes(alert_below="50"), "alert_below"),
        (_routes(alert_below=0), "alert_below"),
        (_routes(alert_below=True), "alert_below"),
        (_routes(alert_below=float("nan")), "alert_below"),
    ],
)
def test_invalid_routes_make_no_request(run, real_page, capsys, routes, message):
    code, client, path = run(real_page, routes=routes)
    assert code == 2
    assert client.urls == []
    assert not path.exists()
    assert message in capsys.readouterr().err


def test_foreign_csv_is_refused_untouched(run, real_page, tmp_path):
    (tmp_path / "prices.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    code, client, path = run(real_page)
    assert code == 2
    assert client.urls == []
    assert path.read_text(encoding="utf-8") == "a,b\n1,2\n"


@pytest.mark.parametrize(
    ("price", "history", "threshold", "expected"),
    [
        (50, [], 50, "pragul tău: 50 €"),  # exactly at the threshold, first check
        (51, [], 50, None),
        (45, [60], 50, "pragul tău"),  # crossed it
        (45, [45], 50, None),  # still there: already announced
        (47, [45], 50, None),
        (44, [45], 50, "pragul tău"),  # dropped further
        (48, [40, 60], 50, "pragul tău"),  # came back from above
        (45, [60, 80], None, "înainte: 60 €"),  # no threshold: lowest so far
        (60, [60, 80], None, None),
        (45, [], None, None),  # nothing to compare with yet
    ],
)
def test_alert_rules(price, history, threshold, expected):
    reason = track.alert_reason(price, history, threshold)
    assert (expected in reason) if expected else reason is None


def test_alert_names_the_route_price_and_threshold_after_saving(
    run, real_page, tmp_path, monkeypatch, capsys
):
    saved = []
    monkeypatch.setattr(
        track, "notify", lambda *text: saved.append((text, len(_rows(tmp_path / "prices.csv"))))
    )
    run(real_page, routes=_routes(alert_below=100000)[:1])
    ((title, body), rows_on_disk) = saved[0]
    assert len(saved) == 1
    assert rows_on_disk == 3
    assert title.startswith("Cluj → Londra: ") and title.endswith("€")
    assert "pragul tău: 100.000 €" in body
    assert f"ALERTĂ: {title}. {body}" in capsys.readouterr().out


def test_unchanged_price_below_threshold_alerts_once(run, real_page, alerts):
    routes = _routes(alert_below=100000)[:1]
    run(real_page, routes=routes)
    run(real_page, routes=routes)
    assert len(alerts) == 1


def test_history_ignores_other_routes_currencies_and_broken_rows(tmp_path):
    path = tmp_path / "prices.csv"
    rows = [
        "2026-01-02T09:00:00,CLJ-LTN,2026-03-01,70,EUR",
        "2026-01-01T09:00:00,CLJ-LTN,2026-03-01,90,EUR",
        "2026-01-01T09:00:00,CLJ-LTN,2026-03-02,80,EUR",
        "2026-01-01T09:00:00,CLJ-BCN,2026-03-01,10,EUR",
        "2026-01-01T09:00:00,CLJ-LTN,2026-03-01,10,RON",
        "ieri,CLJ-LTN,2026-03-01,10,EUR",
    ]
    path.write_text("\n".join([",".join(track.FIELDS), *rows]), encoding="utf-8")
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps(_routes()), encoding="utf-8")
    assert track.past_lows(path, track.load_routes(routes)[0]) == [80, 70]


def test_notification_text_is_passed_as_data(monkeypatch):
    calls = []
    monkeypatch.setattr(track.sys, "platform", "win32")
    monkeypatch.setattr(track.subprocess, "run", lambda args, **kw: calls.append((args, kw)))
    track.notify("Cluj → Londra: 24 €", "'; Remove-Item x")
    ((args, options),) = calls
    assert args[-1] == track.TOAST_SCRIPT
    assert options["env"]["FLI_ALERT_TITLE"] == "Cluj → Londra: 24 €"
    assert options["env"]["FLI_ALERT_BODY"] == "'; Remove-Item x"


def test_failed_notification_does_not_stop_the_run(run, real_page, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise track.subprocess.TimeoutExpired("powershell.exe", 15)

    monkeypatch.setattr(track.sys, "platform", "win32")
    monkeypatch.setattr(track.subprocess, "run", fail)
    code, _, path = run(real_page, routes=_routes(alert_below=100000))
    assert code == 0
    assert len(_rows(path)) == 5
    output = capsys.readouterr()
    assert output.out.count("ALERTĂ") == 2
    assert "nu a putut fi afișată" in output.err


def test_shipped_routes_file_is_valid():
    names = [r.name for r in track.load_routes(REPO_ROOT / "routes.json")]
    assert names == ["CLJ-LTN", "CLJ-BCN"]
