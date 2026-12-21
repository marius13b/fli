#!/usr/bin/env python3
"""Find the cheapest destinations from an airport and draw them as a page.

Runs one Google Flights Explore search, stores it in ``explore.json`` and
renders ``explore.html``, a table sorted by price. A refused search ends the
run and leaves the previous files alone.

Usage::

    uv run python scripts/explore.py
    uv run python scripts/explore.py --region ANYWHERE --date 2027-03-10
    uv run python scripts/explore.py --redraw    # rebuild the page, no search
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from fli.core.parsers import resolve_airport
from fli.models import Airport, ExploreRegion, ExploreSearchFilters, MaxStops
from fli.search import (
    SearchCertificateError,
    SearchClientError,
    SearchConnectionError,
    SearchExplore,
    SearchHTTPError,
    SearchParseError,
    SearchRejectedError,
    SearchTimeoutError,
)
from fli.search import explore as explore_module

REPO_ROOT = Path(__file__).resolve().parents[1]
CURRENCY = "EUR"
DAYS_AHEAD = 45
MONTHS = ["ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "nov", "dec"]
CITIES = {"CLJ": "Cluj", "OTP": "București", "TSR": "Timișoara", "IAS": "Iași", "SBZ": "Sibiu"}
REGIONS = {
    "ANYWHERE": "oriunde în lume",
    "EUROPE": "Europa",
    "SOUTHERN_EUROPE": "sudul Europei",
    "ASIA": "Asia",
    "AFRICA": "Africa",
    "NORTH_AMERICA": "America de Nord",
    "SOUTH_AMERICA": "America de Sud",
    "OCEANIA": "Oceania",
}
SAVED_FIELDS = {
    "name",
    "country",
    "price",
    "currency",
    "airline",
    "airline_name",
    "stops",
    "duration_minutes",
    "destination_airport",
}


@contextmanager
def _single_attempt() -> Iterator[None]:
    """Turn off the library's own retries of Explore's error 13."""
    attempts = explore_module.EXPLORE_ATTEMPTS
    explore_module.EXPLORE_ATTEMPTS = 1
    try:
        yield
    finally:
        explore_module.EXPLORE_ATTEMPTS = attempts


def search(
    origin: Airport, region: ExploreRegion, day: date, *, direct: bool, retry: bool
) -> dict[str, Any]:
    """Run one Explore search and return it in the shape stored in the JSON file."""
    filters = ExploreSearchFilters(
        origin=origin,
        destination=region,
        departure_date=day.isoformat(),
        stops=MaxStops.NON_STOP if direct else MaxStops.ANY,
    )
    searched_at = datetime.now()
    if retry:
        result = SearchExplore().search(filters, currency=CURRENCY)
    else:
        with _single_attempt():
            result = SearchExplore().search(filters, currency=CURRENCY)
    found = sorted(result.destinations, key=lambda d: (d.price is None, d.price or 0, d.name))
    return {
        "searched_at": searched_at.isoformat(timespec="seconds"),
        "origin": origin.name.removeprefix("_"),
        "region": region.name,
        "date": day.isoformat(),
        "direct": direct,
        "destinations": [d.model_dump(include=SAVED_FIELDS) for d in found],
    }


def explain(exc: SearchClientError) -> str:
    """Say in one or two sentences why the search failed."""
    if isinstance(exc, SearchHTTPError) and exc.status_code == 429:
        return "Google limitează cererile (HTTP 429). Așteaptă câteva ore înainte să reîncerci."
    if isinstance(exc, SearchRejectedError) and exc.code == 13:
        return (
            "Google a refuzat căutarea (eroarea 13). Explore refuză la întâmplare o parte din "
            "cereri, deci poate fi trecător; dacă se repetă, așteaptă câteva ore."
        )
    if isinstance(exc, SearchParseError):
        return (
            "Google a răspuns fără destinații, cel mai probabil throttling. "
            "Așteaptă câteva ore înainte să reîncerci."
        )
    if isinstance(exc, SearchCertificateError):
        return "Certificatul TLS nu a putut fi verificat. Vezi FLI_CA_BUNDLE."
    if isinstance(exc, SearchTimeoutError | SearchConnectionError):
        return "Google nu a putut fi contactat. Verifică rețeaua."
    return f"Căutarea a eșuat: {exc}"


def money(price: float, currency: str | None) -> str:
    """Format a price the Romanian way, e.g. ``1.234 €``."""
    text = f"{price:,.0f}" if price == int(price) else f"{price:,.2f}"
    text = text.translate(str.maketrans(",.", ".,"))
    return f"{text} {({'EUR': '€', 'RON': 'lei'}).get(currency, currency or '')}".rstrip()


def day_text(value: date) -> str:
    """Format a date as ``10 mar 2027``."""
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def stops_text(stops: int | None) -> str:
    """Describe the number of stops in Romanian."""
    if stops is None:
        return "–"
    return "direct" if stops == 0 else "1 escală" if stops == 1 else f"{stops} escale"


def duration_text(minutes: int | None) -> str:
    """Format minutes as ``2 h 35 min``."""
    if minutes is None:
        return "–"
    hours, rest = divmod(minutes, 60)
    return " ".join(x for x in (f"{hours} h" if hours else "", f"{rest} min" if rest else "") if x)


# Same palette, hero and card as the page made by the /weekend command.
CSS = """
:root{--bg:#eef3f6;--card:#fff;--ink:#12303f;--mut:#5a7280;--line:#d5e0e6;--ok:#17663f;
--okbg:#dff3e7;--hero:#0d3b52}
@media(prefers-color-scheme:dark){:root{--bg:#0c1a22;--card:#142833;--ink:#e6f0f5;--mut:#9db3bf;
--line:#294250;--ok:#8fe0b0;--okbg:#163d2a;--hero:#10465f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:17px/1.5 "Segoe UI",system-ui,sans-serif}
main{max-width:860px;margin:auto;padding:28px 18px 48px}
.hero{background:var(--hero);color:#fff;border-radius:18px;padding:28px}
.hero h1{font-size:30px;line-height:1.2;margin:0 0 14px;text-wrap:balance}
.hero p{margin:0}.hero .pret{font-size:46px;font-weight:700;line-height:1.1;margin:2px 0 6px}
h2{font-size:21px;margin:32px 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:8px 20px;
overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:640px;font-size:16px}
th,td{text-align:left;padding:10px 16px 10px 0;border-top:1px solid var(--line)}
thead th{border-top:0;color:var(--mut);font-size:14px;font-weight:600}
th:last-child,td:last-child{padding-right:0}tbody th{font-weight:600}
.nr{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
td.pret{font-weight:700;color:var(--ok)}
.direct{background:var(--okbg);color:var(--ok);border-radius:9px;padding:2px 9px}
.mut{color:var(--mut);font-size:15px}small{color:var(--mut);font-weight:400}li{margin:5px 0}
"""


def _row(d: dict[str, Any]) -> str:
    stops = stops_text(d["stops"])
    if d["stops"] == 0:
        stops = f'<span class="direct">{stops}</span>'
    airport = (
        f" <small>{escape(d['destination_airport'])}</small>" if d["destination_airport"] else ""
    )
    return (
        f'<tr><th scope="row">{escape(d["name"])}{airport}</th>'
        f"<td>{escape(d['country'] or '–')}</td>"
        f'<td class="nr pret">{escape(money(d["price"], d["currency"]))}</td>'
        f"<td>{escape(d['airline_name'] or d['airline'] or '–')}</td>"
        f'<td>{stops}</td><td class="nr">{duration_text(d["duration_minutes"])}</td></tr>'
    )


def page(data: dict[str, Any]) -> str:
    """Render a stored search as one self-contained HTML document."""
    day = day_text(date.fromisoformat(data["date"]))
    searched_at = datetime.fromisoformat(data["searched_at"])
    origin = CITIES.get(data["origin"], data["origin"])
    priced = sorted(
        (d for d in data["destinations"] if d["price"] is not None), key=lambda d: d["price"]
    )
    unpriced = len(data["destinations"]) - len(priced)

    if priced:
        best = priced[0]
        place = ", ".join(x for x in (best["name"], best["country"]) if x)
        hero = (
            f'<p>Cea mai ieftină destinație</p><p class="pret">'
            f"{escape(money(best['price'], best['currency']))}</p>"
            f"<p>{escape(place)}, {stops_text(best['stops'])}, plecare pe {day}</p>"
        )
        table = (
            '<h2>Destinații după preț</h2><div class="card"><table><thead><tr>'
            '<th scope="col">Destinație</th><th scope="col">Țară</th>'
            '<th scope="col" class="nr">Preț</th><th scope="col">Companie</th>'
            '<th scope="col">Escale</th><th scope="col" class="nr">Durată</th></tr></thead>'
            f"<tbody>{''.join(_row(d) for d in priced)}</tbody></table></div>"
        )
    else:
        hero, table = "<p>Google nu a trimis niciun preț pentru această căutare.</p>", ""

    notes = [
        f"Zona căutată: {REGIONS.get(data['region'], data['region'])}, "
        + ("doar zboruri directe." if data["direct"] else "cu sau fără escale."),
        "Prețul este doar dus, pentru un adult, și se poate schimba până la rezervare.",
    ]
    if unpriced:
        notes.append(
            f"Destinații fără preț, care nu apar în tabel: {unpriced}. "
            "Asta nu înseamnă că nu există zboruri."
        )
    return (
        '<!DOCTYPE html><html lang="ro"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1">'
        f"<title>Unde zbori ieftin din {escape(origin)}</title><style>{CSS}</style></head>"
        f'<body><main><header class="hero"><h1>Unde zbori ieftin din {escape(origin)}</h1>'
        f"{hero}</header>{table}<h2>Bine de știut</h2>"
        f"<ul>{''.join(f'<li>{escape(note)}</li>' for note in notes)}</ul>"
        f'<p class="mut">Căutat pe {day_text(searched_at)}, la {searched_at:%H:%M}.</p>'
        "</main></body></html>"
    )


def _airport(value: str) -> Airport:
    try:
        return resolve_airport(value.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"aeroport necunoscut: {value}") from exc


def _region(value: str) -> ExploreRegion:
    try:
        return ExploreRegion[value.strip().upper().replace("-", "_")]
    except KeyError as exc:
        names = ", ".join(ExploreRegion.__members__)
        raise argparse.ArgumentTypeError(f"regiune necunoscută: {value}. Alege: {names}") from exc


def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"dată invalidă: {value}, scrie AAAA-LL-ZZ") from exc
    if parsed < date.today():
        raise argparse.ArgumentTypeError(f"data {value} a trecut")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Read the command line."""
    parser = argparse.ArgumentParser(description="Caută cele mai ieftine destinații.")
    parser.add_argument("--origin", type=_airport, default=Airport.CLJ, help="implicit CLJ")
    parser.add_argument(
        "--region", type=_region, default=ExploreRegion.EUROPE, help="implicit EUROPE"
    )
    parser.add_argument(
        "--date",
        type=_date,
        default=date.today() + timedelta(days=DAYS_AHEAD),
        help=f"AAAA-LL-ZZ, implicit azi + {DAYS_AHEAD} de zile",
    )
    parser.add_argument("--direct", action="store_true", help="doar zboruri directe")
    parser.add_argument(
        "--retry", action="store_true", help="reîncearcă refuzurile trecătoare (eroarea 13)"
    )
    parser.add_argument(
        "--redraw", action="store_true", help="reface pagina din ultima căutare, fără cereri"
    )
    parser.add_argument("--no-open", action="store_true", help="nu deschide pagina în browser")
    parser.add_argument("--json", type=Path, default=REPO_ROOT / "explore.json")
    parser.add_argument("--html", type=Path, default=REPO_ROOT / "explore.html")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Search, store and draw; return the process exit code."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    args = parse_args(argv)

    if args.redraw:
        try:
            html = page(json.loads(args.json.read_text(encoding="utf-8")))
        except OSError as exc:
            print(f"Eroare: nu pot citi {args.json}: {exc.strerror}", file=sys.stderr)
            return 1
        except (KeyError, TypeError, ValueError) as exc:
            print(f"Eroare: {args.json} nu are formatul așteptat ({exc!r}).", file=sys.stderr)
            return 1
    else:
        try:
            data = search(args.origin, args.region, args.date, direct=args.direct, retry=args.retry)
        except SearchClientError as exc:
            print(f"Oprit. {explain(exc)}", file=sys.stderr)
            return 1
        html = page(data)
        args.json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        priced = sum(d["price"] is not None for d in data["destinations"])
        print(f"{len(data['destinations'])} destinații, {priced} cu preț.")

    args.html.write_text(html, encoding="utf-8")
    print(f"PAGINA: {args.html.resolve()}")
    if not args.no_open:
        webbrowser.open(args.html.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
