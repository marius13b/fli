#!/usr/bin/env python3
"""Find the cheapest round trips from an airport and draw them as a page.

Asks Google Flights Explore once per trip length, keeps the cheapest length for
each destination, then looks up the flight times of the best few and whether
Google considers their price low, usual or high for the route. Results go to
``explore.json`` and ``explore.html``. Nothing is retried: the run stops asking
at the first sign of throttling and keeps what it already found.

Usage::

    uv run python scripts/explore.py
    uv run python scripts/explore.py --region ANYWHERE --date 2027-03-10
    uv run python scripts/explore.py --nights 2,3    # only these trip lengths
    uv run python scripts/explore.py --month 2027-04 --nights 3  # best departure day
    uv run python scripts/explore.py --days 90       # the same for the next 90 days
    uv run python scripts/explore.py --redraw        # rebuild the page, no search

With ``--month`` or ``--days`` every departure day is searched for one trip
length, weekends first, and refused days get one more try at the end.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
import time
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from fli.core.builders import build_flight_segments
from fli.core.parsers import resolve_airport
from fli.models import (
    Airport,
    ExploreRegion,
    ExploreSearchFilters,
    FlightResult,
    FlightSearchFilters,
    MaxStops,
    PassengerInfo,
    SortBy,
    TripType,
)
from fli.search import (
    SearchCertificateError,
    SearchClientError,
    SearchConnectionError,
    SearchExplore,
    SearchFlights,
    SearchHTTPError,
    SearchParseError,
    SearchRejectedError,
    SearchTimeoutError,
)
from fli.search import explore as explore_module
from fli.search import flights as flights_module
from fli.search._concurrency import TokenBucketRateLimiter

REPO_ROOT = Path(__file__).resolve().parents[1]
CURRENCY = "EUR"
DAYS_AHEAD = 45
NIGHTS = (2, 3, 4, 5, 7)
WITH_TIMES = 5
MAX_REFUSALS = 3  # error 13 in a row before giving up
RANGE_NIGHTS = (3,)
MAX_DAYS = 90
RANGE_REFUSALS = 6  # with 30 to 90 searches, three in a row is ordinary bad luck
RANGE_COOLDOWN = 30  # seconds, after every third refusal in a row
REQUEST_INTERVAL = 15  # seconds between any two requests to Google: at most 4 a minute
DAYS = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]
MONTHS = ["ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "nov", "dec"]
MONTH_NAMES = [
    "ianuarie",
    "februarie",
    "martie",
    "aprilie",
    "mai",
    "iunie",
    "iulie",
    "august",
    "septembrie",
    "octombrie",
    "noiembrie",
    "decembrie",
]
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


def _limit_requests() -> None:
    """Space out every request, the library's own retries included.

    The library allows 10 a second. All searches share one client, and its
    limiter is the only place that sees each request.
    """
    client = explore_module.get_client()
    client._rate_limiter = TokenBucketRateLimiter(calls=1, period=REQUEST_INTERVAL)


@contextmanager
def _single_attempt() -> Iterator[None]:
    """Turn off the library's own retries of Explore's error 13."""
    attempts = explore_module.EXPLORE_ATTEMPTS
    explore_module.EXPLORE_ATTEMPTS = 1
    try:
        yield
    finally:
        explore_module.EXPLORE_ATTEMPTS = attempts


def _explore(
    origin: Airport, region: ExploreRegion, day: date, nights: int, *, direct: bool, retry: bool
) -> dict[str, dict[str, Any]]:
    """Run one Explore search for a fixed trip length, keyed by destination id."""
    filters = ExploreSearchFilters(
        trip_type=TripType.ROUND_TRIP,
        origin=origin,
        destination=region,
        departure_date=day.isoformat(),
        stops=MaxStops.NON_STOP if direct else MaxStops.ANY,
        trip_length_window=[4, 23, nights, nights],
    )
    with nullcontext() if retry else _single_attempt():
        result = SearchExplore().search(filters, currency=CURRENCY)
    return {
        d.mid: d.model_dump(include=SAVED_FIELDS)
        | {
            "nights": nights,
            "date": day.isoformat(),
            "return_date": (day + timedelta(days=nights)).isoformat(),
            "out": None,
            "back": None,
            "usual": None,
        }
        for d in result.destinations
    }


def _deal_order(deal: dict[str, Any]) -> tuple:
    """Sort by price, longer stays first on a tie, unpriced destinations last."""
    return deal["price"] is None, deal["price"] or 0, -deal["nights"], deal["name"]


def _direction(flight: FlightResult) -> dict[str, Any]:
    """Keep what the page shows about one direction of a trip."""
    return {
        "departs": flight.legs[0].departure_datetime.isoformat(timespec="minutes"),
        "arrives": flight.legs[-1].arrival_datetime.isoformat(timespec="minutes"),
        "via": [leg.arrival_airport.name.removeprefix("_") for leg in flight.legs[:-1]],
        "airlines": list(dict.fromkeys(leg.airline.value for leg in flight.legs)),
    }


@contextmanager
def _captured_payloads() -> Iterator[list[Any]]:
    """Keep the pages a flight search reads; the library exposes only their flights."""
    payloads: list[Any] = []
    fetch = flights_module.fetch_payload

    def capture(client: Any, url: str) -> Any:
        payloads.append(fetch(client, url))
        return payloads[-1]

    flights_module.fetch_payload = capture
    try:
        yield payloads
    finally:
        flights_module.fetch_payload = fetch


def usual_range(payload: Any, price: float) -> dict[str, float] | None:
    """Read the usual price range Google sends with a search page.

    Observed at ``[5]`` (2026-12-21) as ``[code, [_, current], [_, middle],
    [_, difference], [_, low], [_, high], ...]``. Its meaning is inferred, so
    the range is used only when ``current`` agrees with the price being rated.
    """
    try:
        current, low, high = (float(payload[5][i][1]) for i in (1, 4, 5))
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if not 0 < low <= high or abs(current - price) > 0.05 * price:
        return None
    return {"low": low, "high": high}


def _add_times(origin: Airport, deal: dict[str, Any], *, direct: bool) -> None:
    """Look up the cheapest matching round trip and store its times in ``deal``."""
    segments, trip_type = build_flight_segments(
        origin=origin,
        destination=resolve_airport(deal["destination_airport"]),
        departure_date=deal["date"],
        return_date=deal["return_date"],
    )
    filters = FlightSearchFilters(
        trip_type=trip_type,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=segments,
        stops=MaxStops.NON_STOP if direct else MaxStops.ANY,
        sort_by=SortBy.CHEAPEST,
    )
    with _captured_payloads() as payloads:
        found = SearchFlights().search(filters, top_n=1, currency=CURRENCY)
    if not found:
        return
    out, back = found[0]
    deal["out"], deal["back"] = _direction(out), _direction(back)
    if out.price:  # Google puts the round-trip total on the outbound flight
        deal["price"], deal["currency"] = out.price, out.currency or CURRENCY
        deal["usual"] = usual_range(payloads[0], out.price)


def _intermittent(exc: SearchClientError) -> bool:
    """Tell Explore's random error 13 from failures that will not pass."""
    return isinstance(exc, SearchRejectedError) and exc.code == 13


def _look_up_times(
    origin: Airport, deals: list[dict[str, Any]], *, direct: bool
) -> SearchClientError | None:
    """Add times to the first few priced deals; return what ended it early, if anything."""
    wanted = [d for d in deals if d["price"] is not None and d["destination_airport"]]
    for deal in wanted[:WITH_TIMES]:
        try:
            _add_times(origin, deal, direct=direct)
        except SearchClientError as exc:
            return exc
        except ValueError:
            continue  # an airport code fli does not know: the deal stays without times
    return None


def search(
    origin: Airport,
    region: ExploreRegion,
    day: date,
    *,
    nights: tuple[int, ...] = NIGHTS,
    direct: bool = False,
    retry: bool = False,
) -> dict[str, Any]:
    """Find the best deal per destination, in the shape stored in the JSON file.

    Raises:
        SearchClientError: No trip length could be searched at all.

    """
    searched_at = datetime.now()
    best: dict[str, dict[str, Any]] = {}
    skipped: list[int] = []
    problem: SearchClientError | None = None
    refusals = 0
    _limit_requests()
    for index, length in enumerate(nights):
        try:
            deals = _explore(origin, region, day, length, direct=direct, retry=retry)
        except SearchClientError as exc:
            # Explore refuses single requests at random with error 13, so one
            # refusal only costs its own trip length. Anything else ends the run.
            skipped.append(length)
            refusals += 1
            if (
                not _intermittent(exc)
                or refusals == MAX_REFUSALS
                or not (best or nights[index + 1 :])
            ):
                problem = exc
                skipped.extend(nights[index + 1 :])
                break
            continue
        refusals = 0
        for mid, deal in deals.items():
            if mid not in best or _deal_order(deal) < _deal_order(best[mid]):
                best[mid] = deal
    if not best and problem:
        raise problem

    found = sorted(best.values(), key=_deal_order)
    problem = problem or _look_up_times(origin, found, direct=direct)
    return {
        "searched_at": searched_at.isoformat(timespec="seconds"),
        "origin": origin.name.removeprefix("_"),
        "region": region.name,
        "date": day.isoformat(),
        "direct": direct,
        "skipped_nights": skipped,
        "problem": explain(problem) if problem else None,
        "destinations": sorted(found, key=_deal_order),
    }


def is_weekend(day: date, nights: int) -> bool:
    """Tell whether a trip includes a Saturday night away."""
    return any((day + timedelta(days=n)).weekday() == 5 for n in range(nights))


def _on_weekend(deal: dict[str, Any]) -> bool:
    return is_weekend(date.fromisoformat(deal["date"]), deal["nights"])


def _range_order(deal: dict[str, Any]) -> tuple:
    """Sort like ``_deal_order``, with weekend trips ahead of the others."""
    return deal["price"] is None, not _on_weekend(deal), *_deal_order(deal)


def month_days(first: date) -> list[date]:
    """List the days of a month that are still ahead."""
    last = calendar.monthrange(first.year, first.month)[1]
    days = [first.replace(day=n) for n in range(1, last + 1)]
    return [day for day in days if day > date.today()]


def next_days(count: int) -> list[date]:
    """List the next ``count`` days, starting tomorrow."""
    return [date.today() + timedelta(days=n) for n in range(1, count + 1)]


def search_days(
    origin: Airport,
    region: ExploreRegion,
    days: list[date],
    nights: int,
    *,
    period: dict[str, Any],
    direct: bool = False,
) -> dict[str, Any]:
    """Find each destination's best weekend trip and best other trip.

    ``period`` is stored with the result and names the searched days for the
    page: ``{"month": "2027-04"}`` or ``{"days": 90}``.

    Raises:
        SearchClientError: No departure day could be searched at all.

    """
    searched_at = datetime.now()
    best: dict[tuple[str, bool], dict[str, Any]] = {}
    pending = sorted(days, key=lambda day: (not is_weekend(day, nights), day))
    problem: SearchClientError | None = None
    last_error: SearchClientError | None = None
    refusals = 0
    _limit_requests()
    for _ in range(2):  # refused days get a second chance
        refused: list[date] = []
        for index, day in enumerate(pending):
            try:
                deals = _explore(origin, region, day, nights, direct=direct, retry=False)
            except SearchClientError as exc:
                last_error = exc
                refused.append(day)
                refusals += 1
                if not _intermittent(exc) or refusals == RANGE_REFUSALS:
                    problem = exc
                    refused.extend(pending[index + 1 :])
                    break
                if refusals % 3 == 0:
                    time.sleep(RANGE_COOLDOWN)
                continue
            refusals = 0
            for mid, deal in deals.items():
                key = mid, is_weekend(day, nights)
                if key not in best or _deal_order(deal) < _deal_order(best[key]):
                    best[key] = deal
        pending = refused
        if problem or not pending:
            break
    if not best and last_error:
        raise last_error

    # A destination without any price is listed once, one with a price only where it has it.
    priced = {mid for (mid, _), deal in best.items() if deal["price"] is not None}
    unpriced = {mid: deal for (mid, _), deal in best.items() if mid not in priced}
    found = [deal for deal in best.values() if deal["price"] is not None] + list(unpriced.values())
    found.sort(key=_range_order)
    problem = problem or _look_up_times(origin, found, direct=direct)
    return {
        "searched_at": searched_at.isoformat(timespec="seconds"),
        "origin": origin.name.removeprefix("_"),
        "region": region.name,
        "date": days[0].isoformat(),
        **period,
        "nights": nights,
        "direct": direct,
        "skipped_nights": [],
        "skipped_days": [day.isoformat() for day in sorted(pending)],
        "problem": explain(problem) if problem else None,
        "destinations": sorted(found, key=_range_order),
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


def weekday_text(value: date) -> str:
    """Format a date as ``joi 4 feb``."""
    return f"{DAYS[value.weekday()]} {value.day} {MONTHS[value.month - 1]}"


def period_text(day: date, deal: dict[str, Any]) -> str:
    """Format the travel dates as ``joi 4 feb – duminică 7 feb``.

    ``day`` is used for deals saved before each one had its own departure date.
    """
    if deal.get("date"):
        day = date.fromisoformat(deal["date"])
    return f"{weekday_text(day)} – {weekday_text(date.fromisoformat(deal['return_date']))}"


def length_text(deal: dict[str, Any]) -> str:
    """Format the trip length as ``4 zile, 3 nopți``."""
    nights = deal["nights"]
    return f"{nights + 1} zile, {nights} {'noapte' if nights == 1 else 'nopți'}"


def verdict(deal: dict[str, Any]) -> tuple[str, str] | None:
    """Rate a price against the usual range, as a CSS class and a label."""
    usual = deal.get("usual")  # absent from files saved by older versions
    if not usual or deal["price"] is None:
        return None
    if deal["price"] < usual["low"]:
        return "bun", "preț bun"
    if deal["price"] > usual["high"]:
        return "mare", "preț mare"
    return "obisnuit", "preț obișnuit"


def usual_text(deal: dict[str, Any]) -> str:
    """Format the usual range as ``de obicei 40 € – 70 €``."""
    low, high = (money(deal["usual"][k], deal["currency"]) for k in ("low", "high"))
    return f"de obicei {low} – {high}"


def _badge(deal: dict[str, Any]) -> str:
    rating = verdict(deal)
    return f'<span class="nota {rating[0]}">{rating[1]}</span>' if rating else ""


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
:root{--bg:#eef3f6;--card:#fff;--ink:#12303f;--mut:#5a7280;--line:#d5e0e6;--dus:#0b6e99;
--int:#a8480f;--ok:#17663f;--okbg:#dff3e7;--warn:#7a4a00;--warnbg:#fdeecb;--hero:#0d3b52}
@media(prefers-color-scheme:dark){:root{--bg:#0c1a22;--card:#142833;--ink:#e6f0f5;--mut:#9db3bf;
--line:#294250;--dus:#6cc4ea;--int:#f4a26b;--ok:#8fe0b0;--okbg:#163d2a;--warn:#ffd58a;--warnbg:#43330f;--hero:#10465f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:17px/1.5 "Segoe UI",system-ui,sans-serif}
main{max-width:980px;margin:auto;padding:28px 18px 48px}
.hero{background:var(--hero);color:#fff;border-radius:18px;padding:28px}
.hero h1{font-size:30px;line-height:1.2;margin:0 0 14px;text-wrap:balance}
.hero p{margin:0}.hero .pret{font-size:46px;font-weight:700;line-height:1.1;margin:2px 0 6px}
h2{font-size:21px;margin:32px 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;
margin:0 0 14px}.tabel{padding:8px 20px;overflow-x:auto}
.sus{display:flex;justify-content:space-between;gap:8px 20px;flex-wrap:wrap;align-items:baseline}
.cand{font-size:20px;font-weight:600}
.suma{font-size:27px;font-weight:700;color:var(--ok);white-space:nowrap}
.zbor{display:grid;grid-template-columns:72px 1fr minmax(40px,2fr) 1fr;gap:4px 14px;
align-items:center;padding:14px 0;border-top:1px solid var(--line)}.sus+.zbor{margin-top:14px}
.sens{font-weight:700}.dus{color:var(--dus)}.int{color:var(--int)}
.ora{font-size:25px;font-weight:600;line-height:1.15;font-variant-numeric:tabular-nums}
.loc{font-size:14px;color:var(--mut)}.linie{text-align:center;font-size:14px}
.linie i{display:block;border-top:3px solid currentColor;margin-bottom:5px;border-radius:2px}
.linie span{color:var(--mut)}
@media(max-width:520px){.zbor{grid-template-columns:auto 1fr auto}.sens{grid-column:1/-1}}
table{border-collapse:collapse;width:100%;min-width:820px;font-size:16px}
td small{display:block}.dr{text-align:right}
.nota{border-radius:9px;padding:2px 9px;font-size:15px;font-weight:600;white-space:nowrap}
.bun{background:var(--okbg);color:var(--ok)}.mare{background:var(--warnbg);color:var(--warn)}
.obisnuit{background:var(--bg);color:var(--mut)}td .nota{font-size:13px}
th,td{text-align:left;padding:10px 16px 10px 0;border-top:1px solid var(--line)}
thead th{border-top:0;color:var(--mut);font-size:14px;font-weight:600}
th:last-child,td:last-child{padding-right:0}tbody th{font-weight:600}
.nr{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
td.pret{font-weight:700;color:var(--ok)}
.direct{background:var(--okbg);color:var(--ok);border-radius:9px;padding:2px 9px}
.mut{color:var(--mut);font-size:15px}small{color:var(--mut);font-weight:400}li{margin:5px 0}
"""


def _flight(flight: dict[str, Any], kind: str, label: str, start: str, end: str) -> str:
    """Draw one direction the way the /weekend page does."""
    departs, arrives = (datetime.fromisoformat(flight[k]) for k in ("departs", "arrives"))
    how = "escală la " + ", ".join(flight["via"]) if flight["via"] else "direct"
    return (
        f'<div class="zbor"><div class="sens {kind}">{label}</div>'
        f'<div><div class="ora">{departs:%H:%M}</div>'
        f'<div class="loc">{escape(start)}, {weekday_text(departs)}</div></div>'
        f'<div class="linie {kind}"><i></i><span>{escape(how)}</span></div>'
        f'<div><div class="ora">{arrives:%H:%M}</div>'
        f'<div class="loc">{escape(end)}, {weekday_text(arrives)}</div></div></div>'
    )


def _place(deal: dict[str, Any]) -> str:
    return ", ".join(x for x in (deal["name"], deal["country"]) if x)


def _card(deal: dict[str, Any], day: date, origin: str) -> str:
    airlines = dict.fromkeys(deal["out"]["airlines"] + deal["back"]["airlines"])
    rating = ""
    if verdict(deal):
        rating = f'<div class="mut">{_badge(deal)} {escape(usual_text(deal))}</div>'
    return (
        f'<article class="card"><div class="sus"><div><div class="cand">{escape(_place(deal))}'
        f'</div><div class="mut">{period_text(day, deal)}, {length_text(deal)}</div></div>'
        f'<div class="dr"><div class="suma">{escape(money(deal["price"], deal["currency"]))}</div>'
        f"{rating}</div></div>"
        + _flight(deal["out"], "dus", "Dus", origin, deal["name"])
        + _flight(deal["back"], "int", "Întors", deal["name"], origin)
        + f'<div class="mut">{escape(", ".join(airlines))}</div></article>'
    )


def _row(deal: dict[str, Any], day: date) -> str:
    stops = stops_text(deal["stops"])
    if deal["stops"] == 0:
        stops = f'<span class="direct">{stops}</span>'
    airport = deal["destination_airport"]
    code = f"<small>{escape(airport)}</small>" if airport else ""
    return (
        f'<tr><th scope="row">{escape(deal["name"])} {code}</th>'
        f"<td>{escape(deal['country'] or '–')}</td>"
        f'<td class="nr pret">{escape(money(deal["price"], deal["currency"]))}'
        f"{f'<br>{_badge(deal)}' if verdict(deal) else ''}</td>"
        f"<td>{period_text(day, deal)}<small>{length_text(deal)}</small></td>"
        f"<td>{escape(deal['airline_name'] or deal['airline'] or '–')}</td>"
        f'<td>{stops}</td><td class="nr">{duration_text(deal["duration_minutes"])}</td></tr>'
    )


def _many_days(data: dict[str, Any]) -> bool:
    """Tell a search over many departure days from one for a single day."""
    return bool(data.get("month") or data.get("days"))


def _table(title: str, deals: list[dict[str, Any]], day: date) -> str:
    return (
        f'<h2>{title}</h2><div class="card tabel"><table><thead><tr>'
        '<th scope="col">Destinație</th><th scope="col">Țară</th>'
        '<th scope="col" class="nr">Preț</th><th scope="col">Când</th>'
        '<th scope="col">Companie</th><th scope="col">Escale</th>'
        '<th scope="col" class="nr">Durată zbor</th></tr></thead>'
        f"<tbody>{''.join(_row(d, day) for d in deals)}</tbody></table></div>"
    )


def _groups(data: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Split the priced deals into titled tables: one, or weekend and other days."""
    order = _range_order if _many_days(data) else _deal_order
    priced = [d for d in sorted(data["destinations"], key=order) if d["price"] is not None]
    if not _many_days(data):
        return [("Toate destinațiile, după preț", priced)] if priced else []
    split = [
        ("Oferte de weekend, după preț", [d for d in priced if _on_weekend(d)]),
        ("Oferte în alte zile, după preț", [d for d in priced if not _on_weekend(d)]),
    ]
    return [(title, deals) for title, deals in split if deals]


def skipped_days_text(data: dict[str, Any]) -> str:
    """List the departure days that were not searched, as ``3, 7 aprilie; 2 mai``."""
    days = [date.fromisoformat(value) for value in data.get("skipped_days", [])]
    months: dict[tuple[int, int], list[str]] = {}
    for day in days:
        months.setdefault((day.year, day.month), []).append(str(day.day))
    return "; ".join(f"{', '.join(n)} {MONTH_NAMES[month - 1]}" for (_, month), n in months.items())


def page(data: dict[str, Any]) -> str:
    """Render a stored search as one self-contained HTML document."""
    day = date.fromisoformat(data["date"])
    searched_at = datetime.fromisoformat(data["searched_at"])
    origin = CITIES.get(data["origin"], data["origin"])
    groups = _groups(data)
    priced = [deal for _, deals in groups for deal in deals]
    title = f"Unde zbori ieftin din {origin}"
    if data.get("month"):
        title += f" în {MONTH_NAMES[day.month - 1]} {day.year}"
    elif data.get("days"):
        title += f" în următoarele {data['days']} de zile"
    unpriced = len(data["destinations"]) - len(priced)
    timed = [d for d in priced if d["out"] and d["back"]]

    body = ""
    if priced:
        best = priced[0]
        weekend = _many_days(data) and _on_weekend(best)
        hero = (
            f"<p>Cea mai bună ofertă{' de weekend' if weekend else ''}</p>"
            '<p class="pret">'
            f"{escape(money(best['price'], best['currency']))}</p>"
            f"<p>{escape(_place(best))}, {period_text(day, best)}, {length_text(best)}</p>"
        )
        if verdict(best):
            hero += f"<p>{verdict(best)[1].capitalize()}, {escape(usual_text(best))}</p>"
        if timed:
            body = "<h2>Cele mai bune oferte, cu ore</h2>"
            body += "".join(_card(d, day, origin) for d in timed)
        body += "".join(_table(heading, deals, day) for heading, deals in groups)
    else:
        hero = "<p>Google nu a trimis niciun preț pentru această căutare.</p>"

    notes = []
    if data["problem"]:
        notes.append(f"Căutarea s-a oprit mai devreme. {data['problem']}")
    if data["skipped_nights"]:
        lengths = ", ".join(str(n) for n in data["skipped_nights"])
        notes.append(
            f"Nu am putut verifica duratele de: {lengths} nopți. Pot exista și alte oferte."
        )
    if skipped_days_text(data):
        notes.append(
            f"Zile de plecare neverificate: {skipped_days_text(data)}. "
            "Pot exista și oferte mai bune."
        )
    notes += [
        f"Zona căutată: {REGIONS.get(data['region'], data['region'])}, "
        + ("doar zboruri directe." if data["direct"] else "cu sau fără escale."),
        "Prețul este dus-întors, pentru un adult, și se poate schimba până la rezervare.",
        "Pentru fiecare destinație apar cea mai ieftină plecare de weekend și cea mai ieftină "
        "din restul zilelor. De weekend înseamnă că ești plecat în noaptea de sâmbătă."
        if _many_days(data)
        else "Pentru fiecare destinație apare durata cea mai ieftină dintre cele verificate.",
        "Orele sunt cele locale din fiecare oraș.",
    ]
    if any(verdict(d) for d in priced):
        notes.append(
            "„Preț bun” înseamnă sub intervalul obișnuit pe care îl dă Google pentru ruta și "
            "datele respective. Ofertele fără etichetă nu au putut fi evaluate."
        )
    if unpriced:
        notes.append(
            f"Destinații fără preț, care nu apar în tabel: {unpriced}. "
            "Asta nu înseamnă că nu există zboruri."
        )
    return (
        '<!DOCTYPE html><html lang="ro"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1">'
        f"<title>{escape(title)}</title><style>{CSS}</style></head>"
        f'<body><main><header class="hero"><h1>{escape(title)}</h1>'
        f"{hero}</header>{body}<h2>Bine de știut</h2>"
        f"<ul>{''.join(f'<li>{escape(note)}</li>' for note in notes)}</ul>"
        f'<p class="mut">Căutat pe {day_text(searched_at)}, la {searched_at:%H:%M}.</p>'
        "</main></body></html>"
    )


def _summary_line(deal: dict[str, Any], day: date) -> str:
    line = f"{_place(deal)}: {money(deal['price'], deal['currency'])}, "
    line += f"{period_text(day, deal)} ({length_text(deal)})"
    for label, flight in (("dus", deal["out"]), ("întors", deal["back"])):
        if flight:
            line += f", {label} {flight['departs'][11:]} → {flight['arrives'][11:]}"
    rating = verdict(deal)
    return line + (f". {rating[1].capitalize()}, {usual_text(deal)}" if rating else "")


def summary(data: dict[str, Any]) -> str:
    """List the best deals as plain text for the terminal."""
    day = date.fromisoformat(data["date"])
    lines = []
    for title, deals in _groups(data):
        if _many_days(data):
            lines.append(f"{title}:")
        lines += [_summary_line(deal, day) for deal in deals[:WITH_TIMES]]
    if data["skipped_nights"]:
        lines.append(f"Durate neverificate (nopți): {', '.join(map(str, data['skipped_nights']))}")
    if skipped_days_text(data):
        lines.append(f"Zile de plecare neverificate: {skipped_days_text(data)}")
    return "\n".join(lines) or "Google nu a trimis niciun preț."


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


def _month(value: str) -> date:
    try:
        first = datetime.strptime(value.strip(), "%Y-%m").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"lună invalidă: {value}, scrie AAAA-LL") from exc
    if not month_days(first):
        raise argparse.ArgumentTypeError(f"luna {value} a trecut")
    return first


def _days(value: str) -> int:
    if not value.isdecimal() or not 1 <= int(value) <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"numărul de zile trebuie să fie între 1 și {MAX_DAYS}")
    return int(value)


def _nights(value: str) -> tuple[int, ...]:
    try:
        lengths = tuple(dict.fromkeys(int(part) for part in value.split(",")))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"nopți invalide: {value}, scrie de ex. 2,3") from exc
    if not all(1 <= length <= 23 for length in lengths):
        raise argparse.ArgumentTypeError("numărul de nopți trebuie să fie între 1 și 23")
    return lengths


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Read the command line."""
    parser = argparse.ArgumentParser(description="Caută cele mai ieftine destinații.")
    parser.add_argument("--origin", type=_airport, default=Airport.CLJ, help="implicit CLJ")
    parser.add_argument(
        "--region", type=_region, default=ExploreRegion.EUROPE, help="implicit EUROPE"
    )
    when = parser.add_mutually_exclusive_group()
    when.add_argument(
        "--month", type=_month, help="AAAA-LL: caută cea mai bună zi de plecare din lună"
    )
    when.add_argument(
        "--days", type=_days, help=f"la fel, pentru următoarele zile, cel mult {MAX_DAYS}"
    )
    when.add_argument(
        "--date",
        type=_date,
        default=date.today() + timedelta(days=DAYS_AHEAD),
        help=f"AAAA-LL-ZZ, implicit azi + {DAYS_AHEAD} de zile",
    )
    parser.add_argument(
        "--nights",
        type=_nights,
        help=f"duratele încercate, implicit {','.join(map(str, NIGHTS))}; "
        f"cu --month sau --days una singură, implicit {RANGE_NIGHTS[0]}",
    )
    parser.add_argument(
        "--currency", choices=("EUR", "RON"), default="EUR", help="moneda, implicit EUR"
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
    args = parser.parse_args(argv)
    many = args.month or args.days
    if many and args.nights and len(args.nights) > 1:
        parser.error("cu --month sau --days alege o singură durată, de ex. --nights 3")
    if many and args.retry:
        parser.error(
            "--retry nu merge cu --month sau --days, care reîncearcă oricum zilele refuzate"
        )
    args.nights = args.nights or (RANGE_NIGHTS if many else NIGHTS)
    return args


def main(argv: list[str] | None = None) -> int:
    """Search, store and draw; return the process exit code."""
    global CURRENCY
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    CURRENCY = args.currency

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
            if args.month or args.days:
                data = search_days(
                    args.origin,
                    args.region,
                    month_days(args.month) if args.month else next_days(args.days),
                    args.nights[0],
                    period={"month": f"{args.month:%Y-%m}"} if args.month else {"days": args.days},
                    direct=args.direct,
                )
            else:
                data = search(
                    args.origin,
                    args.region,
                    args.date,
                    nights=args.nights,
                    direct=args.direct,
                    retry=args.retry,
                )
        except SearchClientError as exc:
            print(f"Oprit. {explain(exc)}", file=sys.stderr)
            return 1
        html = page(data)
        args.json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(summary(data))
        if data["problem"]:
            print(f"Oprit mai devreme. {data['problem']}", file=sys.stderr)

    args.html.write_text(html, encoding="utf-8")
    print(f"PAGINA: {args.html.resolve()}")
    if not args.no_open:
        webbrowser.open(args.html.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
