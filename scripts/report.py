#!/usr/bin/env python3
"""Draw ``prices.csv`` (written by ``scripts/track.py``) as a standalone ``prices.html``.

One card per route: the lowest price ever seen and when, plus a chart of the
cheapest fare found at each check, with the alert price from ``routes.json`` if
the route has one. Makes no network requests.

Usage::

    uv run python scripts/report.py
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import webbrowser
from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIELDS = ["checked_at", "route", "flight_date", "price", "currency"]
ALERT_CURRENCY = "EUR"  # what scripts/track.py searches and compares in
MONTHS = ["ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "nov", "dec"]
CITIES = {
    "CLJ": "Cluj", "OTP": "București", "LTN": "Londra", "STN": "Londra", "LHR": "Londra",
    "LGW": "Londra", "BCN": "Barcelona", "MAD": "Madrid", "FCO": "Roma", "CIA": "Roma",
    "BGY": "Milano", "MXP": "Milano", "VIE": "Viena", "MUC": "München", "FRA": "Frankfurt",
    "BUD": "Budapesta", "WAW": "Varșovia", "IST": "Istanbul", "CDG": "Paris", "BVA": "Paris",
    "AMS": "Amsterdam", "BER": "Berlin", "ATH": "Atena", "BRU": "Bruxelles",
}  # fmt: skip

# Chart geometry, in SVG units.
WIDTH, HEIGHT = 800, 270
LEFT, RIGHT, TOP, BOTTOM = 64, 780, 46, 232


class ReportError(ValueError):
    """The prices file is missing, empty or malformed."""


@dataclass(frozen=True)
class Price:
    """One CSV row."""

    checked_at: datetime
    route: str
    flight_date: date
    price: float
    currency: str


def _parse_row(row: dict[str, str]) -> Price:
    price = float(row["price"])
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"preț invalid: {row['price']}")
    if not row["route"] or not row["currency"]:
        raise ValueError("ruta sau moneda lipsește")
    return Price(
        checked_at=datetime.fromisoformat(row["checked_at"]),
        route=row["route"],
        flight_date=date.fromisoformat(row["flight_date"]),
        price=price,
        currency=row["currency"],
    )


def load_prices(path: Path) -> list[Price]:
    """Read every row, naming the line of the first one that is malformed."""
    rows = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            if reader.fieldnames != FIELDS:
                raise ReportError(f"{path} trebuie să aibă antetul {','.join(FIELDS)}.")
            for row in reader:
                try:
                    rows.append(_parse_row(row))
                except (TypeError, ValueError) as exc:
                    raise ReportError(f"{path}, linia {reader.line_num}: {exc}") from exc
    except OSError as exc:
        raise ReportError(f"Nu pot citi {path}: {exc.strerror}") from exc
    if not rows:
        raise ReportError(f"{path} nu conține încă niciun preț.")
    return rows


def load_thresholds(path: Path) -> dict[str, float]:
    """Read each route's ``alert_below``; the report still works without any."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8-sig"))
        return {
            f"{entry['origin']}-{entry['destination']}".upper(): float(entry["alert_below"])
            for entry in entries
            if entry.get("alert_below")
        }
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        return {}  # scripts/track.py is the one that reports a broken routes file


def cheapest_per_check(rows: list[Price]) -> list[Price]:
    """Reduce one route's rows to the cheapest fare of each check, oldest first."""
    best: dict[datetime, Price] = {}
    for row in rows:
        if row.checked_at not in best or row.price < best[row.checked_at].price:
            best[row.checked_at] = row
    return [best[checked_at] for checked_at in sorted(best)]


def money(price: float, currency: str) -> str:
    """Format a price the Romanian way, e.g. ``1.234 €``."""
    text = f"{price:,.0f}" if price == int(price) else f"{price:,.2f}"
    text = text.translate(str.maketrans(",.", ".,"))
    return f"{text} {({'EUR': '€', 'RON': 'lei'}).get(currency, currency)}"


def day(value: date) -> str:
    """Format a date as ``21 dec 2026``."""
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def moment(value: datetime) -> str:
    """Format a check time as ``21 dec 2026, 09:30``."""
    return f"{day(value)}, {value:%H:%M}"


def route_title(route: str) -> str:
    """Turn ``CLJ-LTN`` into ``Cluj → Londra``."""
    return " → ".join(CITIES.get(code, code) for code in route.split("-"))


def price_ticks(low: float, high: float) -> list[float]:
    """Return round axis values that enclose ``low``..``high``."""
    span = (high - low) or max(high * 0.2, 1)
    magnitude = 10 ** math.floor(math.log10(span / 3))
    step = next(m * magnitude for m in (1, 2, 5, 10) if m * magnitude >= span / 3)
    first = math.floor(low / step)
    last = math.ceil(high / step)
    if first == last:
        first, last = max(first - 1, 0), last + 1
    return [round(i * step, 6) for i in range(first, last + 1)]


def chart(points: list[Price], threshold: float | None = None) -> str:
    """Draw the price history of one route as an inline SVG line chart."""
    currency = points[0].currency
    values = [p.price for p in points] + ([threshold] if threshold else [])
    ticks = price_ticks(min(values), max(values))
    begin = points[0].checked_at
    duration = (points[-1].checked_at - begin).total_seconds()

    def x(p: Price) -> float:
        if not duration:
            return (LEFT + RIGHT) / 2
        # Inset so the first and last dots and labels stay clear of the edges.
        share = (p.checked_at - begin).total_seconds() / duration
        return LEFT + 30 + share * (RIGHT - LEFT - 60)

    def y(price: float) -> float:
        return BOTTOM - (price - ticks[0]) / (ticks[-1] - ticks[0]) * (BOTTOM - TOP)

    parts = []
    for tick in ticks:
        parts.append(
            f'<line class="grid" x1="{LEFT}" x2="{RIGHT}" y1="{y(tick):.1f}" y2="{y(tick):.1f}"/>'
            f'<text class="axis" x="{LEFT - 10}" y="{y(tick) + 5:.1f}" text-anchor="end">'
            f"{escape(money(tick, currency))}</text>"
        )

    same_day = begin.date() == points[-1].checked_at.date()
    last_x, last_label = -math.inf, ""
    for p in points:
        when = p.checked_at
        label = f"{when:%H:%M}" if same_day else f"{when.day} {MONTHS[when.month - 1]}"
        if x(p) - last_x >= 80 and label != last_label:
            parts.append(
                f'<text class="axis" x="{x(p):.1f}" y="{BOTTOM + 25}" text-anchor="middle">'
                f"{label}</text>"
            )
            last_x, last_label = x(p), label

    if threshold:
        parts.append(
            f'<line class="prag" x1="{LEFT}" x2="{RIGHT}" y1="{y(threshold):.1f}" '
            f'y2="{y(threshold):.1f}"/>'
        )

    path = " ".join(f"{x(p):.1f},{y(p.price):.1f}" for p in points)
    parts.append(f'<polyline class="trend" points="{path}"/>')

    if threshold:
        parts.append(
            f'<text class="eticheta" x="{RIGHT}" y="{y(threshold) - 6:.1f}" text-anchor="end">'
            f"prag {escape(money(threshold, currency))}</text>"
        )

    # Each check owns the strip of plot nearest to it, so hovering or tabbing
    # anywhere in that strip shows its details without any JavaScript.
    lowest = min(points, key=lambda p: p.price)
    for i, p in enumerate(points):
        left = LEFT if i == 0 else (x(points[i - 1]) + x(p)) / 2
        right = RIGHT if i == len(points) - 1 else (x(p) + x(points[i + 1])) / 2
        text = (
            f"{money(p.price, currency)} · verificat {moment(p.checked_at)}"
            f" · zbor pe {day(p.flight_date)}"
        )
        kind, radius = ("dot low", 6) if p is lowest else ("dot", 4)
        parts.append(
            f'<g class="point" tabindex="0" role="img" aria-label="{escape(text)}">'
            f'<rect x="{left:.1f}" y="0" width="{right - left:.1f}" height="{BOTTOM}"/>'
            f'<line class="cross" x1="{x(p):.1f}" x2="{x(p):.1f}" y1="{TOP - 14}" y2="{BOTTOM}"/>'
            f'<circle class="{kind}" cx="{x(p):.1f}" cy="{y(p.price):.1f}" r="{radius}"/>'
            f'<text class="tip" x="{LEFT}" y="20">{escape(text)}</text></g>'
        )
    return (
        f'<div class="grafic"><svg viewBox="0 0 {WIDTH} {HEIGHT}" role="group" '
        f'aria-label="Cel mai mic preț la fiecare verificare">{"".join(parts)}</svg></div>'
    )


# Same palette, hero and cards as the page made by the /weekend command.
CSS = """
:root{--bg:#eef3f6;--card:#fff;--ink:#12303f;--mut:#5a7280;--line:#d5e0e6;--dus:#0b6e99;
--ok:#17663f;--okbg:#dff3e7;--hero:#0d3b52}
@media(prefers-color-scheme:dark){:root{--bg:#0c1a22;--card:#142833;--ink:#e6f0f5;--mut:#9db3bf;
--line:#294250;--dus:#6cc4ea;--ok:#8fe0b0;--okbg:#163d2a;--hero:#10465f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:17px/1.5 "Segoe UI",system-ui,sans-serif}
main{max-width:860px;margin:auto;padding:28px 18px 48px}
.hero{background:var(--hero);color:#fff;border-radius:18px;padding:28px}
.hero h1{font-size:30px;line-height:1.2;margin:0 0 14px;text-wrap:balance}
.hero p{margin:0}.hero .pret{font-size:46px;font-weight:700;line-height:1.1;margin:2px 0 6px}
h2{font-size:21px;margin:32px 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;
margin:0 0 14px}
.sus{display:flex;justify-content:space-between;gap:8px 20px;flex-wrap:wrap;align-items:baseline}
.cand{font-size:20px;font-weight:600}.mut{color:var(--mut);font-size:15px}
.suma{font-size:27px;font-weight:700;color:var(--ok);white-space:nowrap}
.grafic{overflow-x:auto;margin:14px 0 6px}
svg{display:block;width:100%;min-width:600px}svg text{font-size:14px;fill:var(--mut)}
.grid{stroke:var(--line)}.axis{font-variant-numeric:tabular-nums}
.trend{fill:none;stroke:var(--dus);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.prag{stroke:var(--mut);stroke-width:1.5;stroke-dasharray:6 4}
.eticheta{paint-order:stroke;stroke:var(--card);stroke-width:4px}
.sub{background:var(--okbg);color:var(--ok);border-radius:9px;padding:2px 9px;font-size:15px;
font-weight:600}
.dot{fill:var(--dus);stroke:var(--card);stroke-width:2}.dot.low{fill:var(--ok)}
.point{outline:none}.point rect{fill:transparent}.cross{stroke:var(--mut);visibility:hidden}
svg .tip{fill:var(--ink);font-weight:600;font-size:15px;visibility:hidden}
.point:hover .cross,.point:hover .tip{visibility:visible}
.point:focus-visible .cross,.point:focus-visible .tip{visibility:visible}
svg:has(.point:hover) .point:not(:hover) :is(.tip,.cross){visibility:hidden}
summary{cursor:pointer;color:var(--mut);font-size:15px}
.tabel{overflow-x:auto}table{border-collapse:collapse;width:100%;margin-top:10px;font-size:15px}
th,td{text-align:left;padding:7px 12px 7px 0;border-top:1px solid var(--line)}
td{font-variant-numeric:tabular-nums}li{margin:5px 0}
"""


def card(points: list[Price], threshold: float | None = None) -> str:
    """Render one route: lowest price, chart, and the same data as a table."""
    low = min(points, key=lambda p: p.price)
    last = points[-1]
    badge = ' <span class="sub">sub prag</span>' if threshold and last.price <= threshold else ""
    checks = "o verificare" if len(points) == 1 else f"{len(points)} verificări"
    table = "".join(
        f"<tr><td>{moment(p.checked_at)}</td><td>{escape(money(p.price, p.currency))}</td>"
        f"<td>{day(p.flight_date)}</td></tr>"
        for p in reversed(points)
    )
    return (
        f'<article class="card"><div class="sus"><div>'
        f'<div class="cand">{escape(route_title(low.route))}{badge}</div>'
        f'<div class="mut">{escape(low.route)}, {checks}</div></div>'
        f'<div class="suma">{escape(money(low.price, low.currency))}</div></div>'
        f'<p class="mut">Cel mai mic preț, văzut pe {moment(low.checked_at)}, '
        f"pentru zborul din {day(low.flight_date)}. "
        f"La ultima verificare: {escape(money(last.price, last.currency))}.</p>"
        f"{chart(points, threshold)}<details><summary>Vezi toate verificările</summary>"
        f'<div class="tabel"><table><thead><tr><th>Verificat</th><th>Cel mai mic preț</th>'
        f"<th>Data zborului</th></tr></thead><tbody>{table}</tbody></table></div>"
        f"</details></article>"
    )


def page(rows: list[Price], thresholds: dict[str, float] | None = None) -> str:
    """Render the whole report as one self-contained HTML document."""
    # Prices in different currencies cannot share an axis.
    groups: dict[tuple[str, str], list[Price]] = {}
    for row in rows:
        groups.setdefault((row.route, row.currency), []).append(row)
    cards = "".join(
        card(
            cheapest_per_check(group),
            (thresholds or {}).get(route) if currency == ALERT_CURRENCY else None,
        )
        for (route, currency), group in groups.items()
    )
    latest = max(row.checked_at for row in rows)

    if len({row.currency for row in rows}) == 1:
        low = min(rows, key=lambda p: (p.price, p.checked_at))
        hero = (
            f'<p>Cel mai mic preț văzut</p><p class="pret">'
            f"{escape(money(low.price, low.currency))}</p>"
            f"<p>{escape(route_title(low.route))}, zbor pe {day(low.flight_date)}, "
            f"văzut pe {moment(low.checked_at)}</p>"
        )
    else:
        hero = "<p>Prețurile sunt în monede diferite, deci fiecare are graficul ei.</p>"

    return (
        '<!DOCTYPE html><html lang="ro"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1"><title>Prețuri zboruri</title>'
        f"<style>{CSS}</style></head><body><main>"
        f'<header class="hero"><h1>Evoluția prețurilor</h1>{hero}</header>'
        f"<h2>Preț în timp, pe rute</h2>{cards}"
        "<h2>Bine de știut</h2><ul>"
        "<li>Fiecare punct este cel mai mic preț din tot intervalul de date urmărit, "
        "la o verificare. Punctul verde este minimul.</li>"
        "<li>Prețul este doar dus, pentru un adult, și se poate schimba până la rezervare.</li>"
        "<li>Unele zile pot lipsi dintr-o verificare. Asta nu înseamnă că nu există zboruri.</li>"
        f'</ul><p class="mut">Ultima verificare: {moment(latest)}.</p></main></body></html>'
    )


def main(argv: list[str] | None = None) -> int:
    """Generate the report; return the process exit code."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Generează prices.html din prices.csv.")
    parser.add_argument("--csv", type=Path, default=REPO_ROOT / "prices.csv")
    parser.add_argument("--routes", type=Path, default=REPO_ROOT / "routes.json")
    parser.add_argument("--html", type=Path, default=REPO_ROOT / "prices.html")
    parser.add_argument("--no-open", action="store_true", help="nu deschide pagina în browser")
    args = parser.parse_args(argv)
    try:
        html = page(load_prices(args.csv), load_thresholds(args.routes))
    except ReportError as exc:
        print(f"Eroare: {exc}", file=sys.stderr)
        return 1
    args.html.write_text(html, encoding="utf-8")
    print(f"PAGINA: {args.html.resolve()}")
    if not args.no_open:
        webbrowser.open(args.html.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
