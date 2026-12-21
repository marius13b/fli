#!/usr/bin/env python3
"""Append today's cheapest fares for the routes in ``routes.json`` to ``prices.csv``.

Each route costs one ``SearchDates`` call, which itself loads one Google page
per travel date. To stay gentle, dates are priced one at a time, ranges are
capped, and the run stops at the first sign of trouble instead of retrying.

A route with ``alert_below`` in ``routes.json`` raises an alert when its cheapest
fare reaches that price; a route without it, when the fare is the lowest so far.

Usage::

    uv run python scripts/track.py
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import random
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from report import day, money, route_title

from fli.core.parsers import parse_max_stops, resolve_airport
from fli.models import Airport, DateSearchFilters, FlightSegment, MaxStops, PassengerInfo
from fli.search import (
    DatePrice,
    SearchCertificateError,
    SearchClientError,
    SearchConnectionError,
    SearchDates,
    SearchHTTPError,
    SearchParseError,
    SearchRejectedError,
    SearchTimeoutError,
)
from fli.search._concurrency import configure_concurrency

REPO_ROOT = Path(__file__).resolve().parents[1]
FIELDS = ["checked_at", "route", "flight_date", "price", "currency"]
CURRENCY = "EUR"
MAX_DAYS = 31
PAUSE_SECONDS = (5, 10)

# Shows a Windows notification. The text arrives through the environment, so
# nothing from the prices or routes files is ever parsed as PowerShell or XML.
TOAST_SCRIPT = """
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
$text = $xml.GetElementsByTagName('text')
[void]$text.Item(0).AppendChild($xml.CreateTextNode($env:FLI_ALERT_TITLE))
[void]$text.Item(1).AppendChild($xml.CreateTextNode($env:FLI_ALERT_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""  # noqa: E501


class ConfigError(ValueError):
    """The routes file or the prices file cannot be used as it is."""


class TrackingStopped(Exception):
    """The run must end now, without trying the remaining routes."""


@dataclass(frozen=True)
class Route:
    """One route and the travel dates to price."""

    origin: Airport
    destination: Airport
    start: date
    end: date
    stops: MaxStops = MaxStops.NON_STOP
    alert_below: float | None = None

    @property
    def name(self) -> str:
        """Route label stored in the CSV, e.g. ``CLJ-LTN``."""
        return f"{self.origin.name}-{self.destination.name}"


def _threshold(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"alert_below trebuie să fie un număr, nu {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("alert_below trebuie să fie mai mare decât 0")
    return float(value)


def load_routes(path: Path) -> list[Route]:
    """Read and validate every route, so a typo is caught before any request."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ConfigError(f"Nu pot citi {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise ConfigError(f"{path} nu este JSON valid: {exc}") from exc
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{path} trebuie să conțină o listă cu cel puțin o rută.")

    routes = []
    for number, entry in enumerate(entries, 1):
        try:
            route = Route(
                origin=resolve_airport(entry["origin"]),
                destination=resolve_airport(entry["destination"]),
                start=date.fromisoformat(entry["from"]),
                end=date.fromisoformat(entry["to"]),
                stops=parse_max_stops(str(entry.get("max_stops", "NON_STOP"))),
                alert_below=_threshold(entry.get("alert_below")),
            )
        except KeyError as exc:
            raise ConfigError(f"Ruta {number}: lipsește câmpul {exc}.") from exc
        except (AttributeError, TypeError, ValueError) as exc:
            raise ConfigError(f"Ruta {number}: {exc}") from exc
        days = (route.end - route.start).days + 1
        if days < 1:
            raise ConfigError(f"Ruta {number} ({route.name}): „from” este după „to”.")
        if days > MAX_DAYS:
            raise ConfigError(
                f"Ruta {number} ({route.name}): {days} zile, peste limita de {MAX_DAYS}. "
                "Fiecare zi înseamnă cel puțin o cerere spre Google."
            )
        routes.append(route)
    return routes


def prepare_csv(path: Path) -> None:
    """Make sure ``path`` can be appended to, before spending any request on it."""
    try:
        with path.open("a+", encoding="utf-8", newline="") as file:
            file.seek(0)
            content = file.read().removeprefix("\ufeff")
            if not content:
                csv.writer(file).writerow(FIELDS)
                return
            if next(csv.reader(content.splitlines())) != FIELDS:
                raise ConfigError(f"{path} are alt antet decât {','.join(FIELDS)}.")
            if not content.endswith("\n"):
                file.write("\r\n")
    except OSError as exc:
        raise ConfigError(
            f"Nu pot scrie în {path}: {exc.strerror}. Este deschis în Excel?"
        ) from exc


def append_prices(path: Path, route: Route, prices: list[DatePrice], checked_at: datetime) -> None:
    """Add one row per priced travel date; existing rows are never touched."""
    stamp = checked_at.isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows(
            [stamp, route.name, p.date[0].date().isoformat(), p.price, p.currency or CURRENCY]
            for p in prices
        )


def past_lows(path: Path, route: Route) -> list[float]:
    """Return the cheapest fare of each earlier check of ``route``, oldest first."""
    lows: dict[datetime, float] = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            if row["route"] != route.name or row["currency"] != CURRENCY:
                continue
            try:
                checked_at, price = datetime.fromisoformat(row["checked_at"]), float(row["price"])
            except (TypeError, ValueError):
                continue  # a row edited by hand must not cost the user an alert
            lows[checked_at] = min(price, lows.get(checked_at, price))
    return [lows[checked_at] for checked_at in sorted(lows)]


def alert_reason(price: float, history: list[float], threshold: float | None) -> str | None:
    """Say why ``price`` deserves an alert, or return ``None``.

    A fare that simply stays below the threshold was already announced, so it
    alerts again only when it drops further or comes back from above.
    """
    if threshold is None:
        if history and price < min(history):
            return f"cel mai mic preț de până acum, înainte: {money(min(history), CURRENCY)}"
        return None
    if price <= threshold and (not history or history[-1] > threshold or price < history[-1]):
        return f"pragul tău: {money(threshold, CURRENCY)}"
    return None


def notify(title: str, body: str) -> None:
    """Show a Windows notification; a failure is reported but never fatal."""
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST_SCRIPT],
            env={**os.environ, "FLI_ALERT_TITLE": title, "FLI_ALERT_BODY": body},
            check=True,
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        print("Notificarea Windows nu a putut fi afișată.", file=sys.stderr)


class _Collector(logging.Handler):
    """Keep warning messages in a list instead of printing them."""

    def __init__(self) -> None:
        """Start with no messages."""
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Store one message."""
        self.messages.append(record.getMessage())


@contextmanager
def _sweep_warnings() -> Iterator[list[str]]:
    """Collect what the date sweep logs.

    ``SearchDates`` returns partial results when some dates fail and says so
    only in its log. For the plain searches made here, any warning from it
    means at least one date did not load.
    """
    collector = _Collector()
    logger = logging.getLogger("fli.search.dates")
    logger.addHandler(collector)
    try:
        yield collector.messages
    finally:
        logger.removeHandler(collector)


def _explain(exc: SearchClientError) -> str:
    """Say in one sentence why the search failed.

    A sweep wraps the per-date failure in a generic error, so the original one
    is looked up through ``__cause__``.
    """
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None:
        chain.append(current)
        current = current.__cause__
    if any(isinstance(e, SearchHTTPError) and e.status_code == 429 for e in chain):
        return "Google limitează cererile (HTTP 429). Așteaptă câteva ore înainte să reîncerci."
    if any(isinstance(e, SearchParseError | SearchRejectedError) for e in chain):
        return (
            "Google a răspuns cu o pagină fără rezultate, cel mai probabil throttling. "
            "Așteaptă câteva ore înainte să reîncerci."
        )
    if any(isinstance(e, SearchCertificateError) for e in chain):
        return "Certificatul TLS nu a putut fi verificat. Vezi FLI_CA_BUNDLE."
    if any(isinstance(e, SearchTimeoutError | SearchConnectionError) for e in chain):
        return "Google nu a putut fi contactat. Verifică rețeaua."
    return f"Căutarea a eșuat: {exc}"


def check_route(route: Route, csv_path: Path) -> None:
    """Price one route with a single search and store what came back."""
    start = max(route.start, date.today())
    filters = DateSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[route.origin, 0]],
                arrival_airport=[[route.destination, 0]],
                travel_date=start.isoformat(),
            )
        ],
        stops=route.stops,
        from_date=start.isoformat(),
        to_date=route.end.isoformat(),
    )
    checked_at = datetime.now()
    with _sweep_warnings() as warnings:
        try:
            prices = SearchDates().search(filters, currency=CURRENCY)
        except SearchClientError as exc:
            raise TrackingStopped(_explain(exc)) from exc

    if not prices:
        raise TrackingStopped(
            "Niciun preț pentru această rută: posibil throttling sau nu există zboruri. "
            "Nu se poate deosebi sigur, deci nu trage concluzia că zborurile au dispărut."
        )

    history = past_lows(csv_path, route)
    append_prices(csv_path, route, prices, checked_at)
    total = (route.end - start).days + 1
    cheapest = min(prices, key=lambda p: p.price)
    print(
        f"{route.name}: prețuri pentru {len(prices)} din {total} zile, "
        f"minim {cheapest.price:g} {CURRENCY} pe {cheapest.date[0]:%Y-%m-%d}."
    )
    reason = alert_reason(cheapest.price, history, route.alert_below)
    if reason:
        title = f"{route_title(route.name)}: {money(cheapest.price, CURRENCY)}"
        body = f"Zbor pe {day(cheapest.date[0])} ({reason})"
        print(f"ALERTĂ: {title}. {body}")
        notify(title, body)
    if warnings:
        raise TrackingStopped(
            "O parte din zile nu s-au încărcat, posibil throttling. "
            f"Prețurile găsite au fost salvate. Detaliu: {warnings[0]}"
        )


def track(routes: list[Route], csv_path: Path) -> None:
    """Check each route once, pausing a random time between routes."""
    configure_concurrency(1)
    searched = False
    for route in routes:
        if route.end < date.today():
            print(f"{route.name}: intervalul a trecut, o sar.")
            continue
        if searched:
            time.sleep(random.uniform(*PAUSE_SECONDS))
        searched = True
        try:
            check_route(route, csv_path)
        except TrackingStopped as exc:
            raise TrackingStopped(f"{route.name}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    """Run the tracker; return the process exit code."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Salvează prețurile zborurilor în prices.csv.")
    parser.add_argument("--routes", type=Path, default=REPO_ROOT / "routes.json")
    parser.add_argument("--csv", type=Path, default=REPO_ROOT / "prices.csv")
    args = parser.parse_args(argv)
    try:
        routes = load_routes(args.routes)
        prepare_csv(args.csv)
    except ConfigError as exc:
        print(f"Eroare: {exc}", file=sys.stderr)
        return 2
    try:
        track(routes, args.csv)
    except TrackingStopped as exc:
        print(f"Oprit. {exc}\nRutele rămase nu au fost căutate.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
