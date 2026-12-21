"""Tests for ``scripts/report.py``, run on ``fixtures/prices.csv`` (made-up prices)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PRICES = Path(__file__).parent / "fixtures" / "prices.csv"
HEADER = "checked_at,route,flight_date,price,currency\n"


def _load_module():
    path = REPO_ROOT / "scripts" / "report.py"
    spec = importlib.util.spec_from_file_location("report", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


report = _load_module()


def _page(tmp_path: Path, text: str) -> str:
    path = tmp_path / "prices.csv"
    path.write_text(text, encoding="utf-8")
    return report.page(report.load_prices(path))


def _charts(html: str) -> list[ElementTree.Element]:
    return [
        ElementTree.fromstring("<svg" + part.split("</svg>")[0] + "</svg>")
        for part in html.split("<svg")[1:]
    ]


def test_writes_page_without_opening_it(tmp_path, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(report.webbrowser, "open", opened.append)
    output = tmp_path / "prices.html"
    assert report.main(["--csv", str(PRICES), "--html", str(output), "--no-open"]) == 0
    assert opened == []
    assert str(output) in capsys.readouterr().out
    html = output.read_text(encoding="utf-8")
    assert "Cluj → Londra" in html and "Cluj → Barcelona" in html
    assert "http" not in html  # self-contained: no external scripts, fonts or links


def test_one_chart_per_route_with_the_cheapest_fare_of_each_check():
    charts = _charts(report.page(report.load_prices(PRICES)))
    assert len(charts) == 2
    labels = [
        [g.get("aria-label").split(" · ")[0] for g in svg.iter("g") if g.get("class") == "point"]
        for svg in charts
    ]
    assert labels == [["39 €", "24 €", "33 €"], ["72 €", "64,50 €", "81 €"]]


def test_shows_lowest_price_and_when_it_was_seen():
    html = report.page(report.load_prices(PRICES))
    assert '<p class="pret">24 €</p>' in html
    assert '<div class="suma">24 €</div>' in html
    assert "văzut pe 6 ian 2026, 09:00, pentru zborul din 2 mar 2026" in html
    assert '<div class="suma">64,50 €</div>' in html


def test_single_check_and_flat_prices_still_draw(tmp_path):
    row = "2026-01-05T09:00:00,CLJ-LTN,2026-03-02,45,EUR\n"
    assert len(_charts(_page(tmp_path, HEADER + row))) == 1
    later = row.replace("01-05", "01-06")
    assert len(_charts(_page(tmp_path, HEADER + row + later))) == 1


def test_currencies_never_share_a_chart(tmp_path):
    rows = (
        "2026-01-05T09:00:00,CLJ-LTN,2026-03-02,45,EUR\n"
        "2026-01-06T09:00:00,CLJ-LTN,2026-03-02,210,RON\n"
    )
    html = _page(tmp_path, HEADER + rows)
    assert len(_charts(html)) == 2
    assert 'class="pret"' not in html


def test_threshold_draws_a_line_and_marks_only_routes_below_it(tmp_path):
    routes = tmp_path / "routes.json"
    routes.write_text(
        '[{"origin": "clj", "destination": "LTN", "alert_below": 35},'
        ' {"origin": "CLJ", "destination": "BCN", "alert_below": 50}]',
        encoding="utf-8",
    )
    html = report.page(report.load_prices(PRICES), report.load_thresholds(routes))
    london, barcelona = html.split('<article class="card">')[1:]
    assert "sub prag" in london and "prag 35 €" in london
    assert "sub prag" not in barcelona and "prag 50 €" in barcelona
    assert len(_charts(html)) == 2


@pytest.mark.parametrize("content", [None, "nope", "{}", "[1]", '[{"origin": "CLJ"}]'])
def test_report_works_without_thresholds(tmp_path, content):
    path = tmp_path / "routes.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert report.load_thresholds(path) == {}
    assert 'class="prag"' not in report.page(report.load_prices(PRICES), {})


def test_threshold_is_not_applied_to_another_currency(tmp_path):
    path = tmp_path / "prices.csv"
    path.write_text(HEADER + "2026-01-05T09:00:00,CLJ-LTN,2026-03-02,45,RON\n", encoding="utf-8")
    assert 'class="prag"' not in report.page(report.load_prices(path), {"CLJ-LTN": 50})


def test_csv_text_is_escaped(tmp_path):
    html = _page(tmp_path, HEADER + "2026-01-05T09:00:00,<script>,2026-03-02,45,EUR\n")
    assert "<script>" not in html


@pytest.mark.parametrize(("low", "high"), [(39, 45), (45, 45), (0.5, 0.5), (12, 3400), (99.5, 100)])
def test_axis_encloses_the_data(low, high):
    ticks = report.price_ticks(low, high)
    assert ticks[0] <= low <= high <= ticks[-1]
    assert ticks[0] >= 0
    assert 2 <= len(ticks) <= 6


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "antetul"),
        ("a,b\n1,2\n", "antetul"),
        (HEADER, "niciun preț"),
        (HEADER + "2026-01-05T09:00:00,CLJ-LTN,2026-03-02,ieftin,EUR\n", "linia 2"),
        (HEADER + "2026-01-05T09:00:00,CLJ-LTN,2026-03-02,nan,EUR\n", "linia 2"),
        (HEADER + "2026-01-05T09:00:00,CLJ-LTN\n", "linia 2"),
    ],
)
def test_unusable_csv_is_a_clear_error(tmp_path, capsys, text, message):
    path = tmp_path / "prices.csv"
    path.write_text(text, encoding="utf-8")
    output = tmp_path / "prices.html"
    assert report.main(["--csv", str(path), "--html", str(output), "--no-open"]) == 1
    assert message in capsys.readouterr().err
    assert not output.exists()


def test_missing_csv_is_a_clear_error(tmp_path, capsys):
    assert report.main(["--csv", str(tmp_path / "none.csv"), "--no-open"]) == 1
    assert "Nu pot citi" in capsys.readouterr().err
