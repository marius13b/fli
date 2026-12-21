#!/usr/bin/env python3
"""Email the cheapest direct round trips found by ``explore.py``.

Searches every departure day of the next 90, weekends first, which takes about
half an hour. Meant to be started by Windows Task Scheduler. When the search fails, the email
says so, so that silence is never mistaken for "no deals".

Emails go through Resend (https://resend.com). Without a domain of its own, an
account may only write to the address it was opened with. That address and an API
key come from Windows Credential Manager, never from this repository. Store them
once; the command asks for the key as a password::

    cmdkey /generic:fli-resend /user:ADDRESS /pass

Usage::

    uv run python scripts/explore_email.py                      # search and send
    uv run python scripts/explore_email.py --preview mail.html  # search, do not send
    uv run python scripts/explore_email.py --data explore.json  # send a saved search
"""

from __future__ import annotations

import argparse
import ctypes
import json
import smtplib
import sys
import time
from ctypes import wintypes
from datetime import date, datetime
from email.message import EmailMessage
from html import escape
from pathlib import Path
from typing import Any

import explore

from fli.models import Airport, ExploreRegion
from fli.search import (
    SearchClientError,
    SearchConnectionError,
    SearchRejectedError,
    SearchTimeoutError,
)

CREDENTIAL = "fli-resend"
SENDER = "Zboruri din Cluj <onboarding@resend.dev>"  # Resend's shared test sender
CURRENCY = "RON"
DAYS = 90
NIGHTS = 3
SEARCH_ATTEMPTS = 3
SEARCH_PAUSE = 20 * 60  # seconds
SMTP_TIMEOUT = 60
TOP = explore.WITH_TIMES  # deals listed for a search of a single day
COLORS = {"bun": "#17663f", "mare": "#7a4a00", "obisnuit": "#5a7280"}


class _Credential(ctypes.Structure):
    """The Win32 ``CREDENTIALW`` structure."""

    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_credential(target: str = CREDENTIAL) -> tuple[str, str]:
    """Return the address and API key stored in Windows Credential Manager.

    Raises:
        LookupError: Nothing usable is stored under ``target``.

    """
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_Credential)),
    ]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    found = ctypes.POINTER(_Credential)()
    if not api.CredReadW(target, 1, 0, ctypes.byref(found)):  # 1 = CRED_TYPE_GENERIC
        raise LookupError(f"Nu există datele „{target}” în Windows Credential Manager.")
    try:
        stored = found.contents
        blob = ctypes.string_at(stored.CredentialBlob, stored.CredentialBlobSize)
        address, key = stored.UserName or "", blob.decode("utf-16-le").strip()
    finally:
        api.CredFree(found)
    if not address or not key:
        raise LookupError(f"Datele „{target}” din Windows Credential Manager sunt incomplete.")
    return address, key


def _stay_awake() -> None:
    """Keep Windows from going to sleep until this process ends; the screen may turn off."""
    continuous, system_required = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(continuous | system_required)


def _worth_waiting(exc: SearchClientError) -> bool:
    """Tell passing failures (error 13, no network yet) from lasting ones."""
    if isinstance(exc, SearchRejectedError):
        return exc.code == 13
    return isinstance(exc, SearchTimeoutError | SearchConnectionError)


def find_deals() -> dict[str, Any]:
    """Search direct flights from Cluj to Europe, waiting out passing failures.

    Raises:
        SearchClientError: Google gave no answer on any attempt.

    """
    explore.CURRENCY = CURRENCY
    for attempt in range(1, SEARCH_ATTEMPTS + 1):
        try:
            return explore.search_days(
                Airport.CLJ,
                ExploreRegion.EUROPE,
                explore.next_days(DAYS),
                NIGHTS,
                period={"days": DAYS},
                direct=True,
            )
        except SearchClientError as exc:
            print(f"Încercarea {attempt}: {explore.explain(exc)}", file=sys.stderr)
            if attempt == SEARCH_ATTEMPTS or not _worth_waiting(exc):
                raise
            time.sleep(SEARCH_PAUSE)
    raise AssertionError("unreachable")


def _flight_line(label: str, flight: dict[str, Any] | None) -> str:
    if not flight:
        return ""
    departs, arrives = (datetime.fromisoformat(flight[k]) for k in ("departs", "arrives"))
    line = f"{label}: {explore.weekday_text(departs)}, {departs:%H:%M} → {arrives:%H:%M}"
    if arrives.date() != departs.date():
        line += f" ({explore.weekday_text(arrives)})"
    return line


def _deal_html(deal: dict[str, Any], day: date) -> str:
    """Draw one deal with inline styles; mail clients ignore most of CSS."""
    lines = [f"{explore.period_text(day, deal)}, {explore.length_text(deal)}"]
    lines += [_flight_line("Dus", deal["out"]), _flight_line("Întors", deal["back"])]
    details = "<br>".join(escape(line) for line in lines if line)
    rating = explore.verdict(deal)
    if rating:
        details += (
            f'<br><b style="color:{COLORS[rating[0]]}">{escape(rating[1].capitalize())}</b>, '
            f"{escape(explore.usual_text(deal))}"
        )
    price = escape(explore.money(deal["price"], deal["currency"]))
    return (
        '<tr><td style="padding:14px 0;border-top:1px solid #d5e0e6;vertical-align:top">'
        f'<b style="font-size:18px">{escape(explore._place(deal))}</b><br>'
        f'<span style="font-size:14px;color:#5a7280">{details}</span></td>'
        '<td style="padding:14px 0 14px 12px;border-top:1px solid #d5e0e6;vertical-align:top;'
        f'text-align:right;white-space:nowrap;font-size:22px;color:#17663f"><b>{price}</b></td></tr>'
    )


def _message(subject: str, text: str, rows: str, notes: list[str]) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message.set_content("\n".join([text, "", *notes]))
    foot = "".join(f"<p style='margin:6px 0'>{escape(note)}</p>" for note in notes)
    message.add_alternative(
        '<!DOCTYPE html><html lang="ro"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;padding:16px;font-family:Segoe UI,Arial,sans-serif;'
        'color:#12303f;background:#ffffff"><div style="max-width:600px;margin:auto">'
        f'<h1 style="font-size:22px;margin:0 0 14px">{escape(subject)}</h1>'
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0">{rows}</table>'
        f'<div style="font-size:13px;color:#5a7280;margin-top:14px">{foot}</div>'
        "</div></body></html>",
        subtype="html",
    )
    return message


def deals_message(data: dict[str, Any]) -> EmailMessage:
    """Turn a search in the ``explore.json`` shape into an email."""
    day = date.fromisoformat(data["date"])
    groups = explore._groups(data)
    many = explore._many_days(data)
    notes = []
    if data["problem"]:
        notes.append(f"Căutarea s-a oprit mai devreme. {data['problem']}")
    if data["skipped_nights"]:
        lengths = ", ".join(map(str, data["skipped_nights"]))
        notes.append(f"Durate neverificate: {lengths} nopți. Pot exista și alte oferte.")
    if explore.skipped_days_text(data):
        notes.append(
            f"Zile de plecare neverificate: {explore.skipped_days_text(data)}. "
            "Pot exista și oferte mai bune."
        )
    if many:
        notes.append(
            "Pentru fiecare destinație apar cea mai ieftină plecare de weekend și cea mai "
            "ieftină din restul zilelor. De weekend înseamnă că ești plecat sâmbătă noaptea."
        )
    if data.get("days"):
        notes.append(f"Am căutat plecări în următoarele {data['days']} de zile.")
    notes += [
        "Zboruri directe din Cluj spre Europa."
        if data["direct"]
        else "Zboruri din Cluj spre Europa, cu sau fără escale.",
        "Prețul este dus-întors, pentru un adult, și se poate schimba până la rezervare. "
        "Orele sunt cele locale.",
    ]
    if not groups:
        text = "Google nu a trimis niciun preț. Asta nu înseamnă că nu există zboruri."
        return _message("Zboruri din Cluj: fără prețuri azi", text, _text_row(text), notes)
    best = groups[0][1][0]
    subject = (
        f"Zboruri din Cluj: {best['name']} la {explore.money(best['price'], best['currency'])}"
    )
    rows = ""
    for title, deals in groups:
        rows += _heading_row(title) if many else ""
        rows += "".join(_deal_html(deal, day) for deal in (deals if many else deals[:TOP]))
    priced_only = data | {"skipped_nights": [], "skipped_days": []}  # the notes name them
    return _message(subject, explore.summary(priced_only), rows, notes)


def _heading_row(title: str) -> str:
    return (
        '<tr><td colspan="2" style="padding:20px 0 10px;font-size:18px">'
        f"<b>{escape(title)}</b></td></tr>"
    )


def _text_row(text: str) -> str:
    return f'<tr><td style="font-size:16px">{escape(text)}</td></tr>'


def failure_message(reason: str) -> EmailMessage:
    """Say that this week's search failed, which is not the same as no deals."""
    notes = ["Asta nu înseamnă că nu există oferte, doar că nu le-am putut verifica."]
    return _message("Zboruri din Cluj: căutarea nu a reușit", reason, _text_row(reason), notes)


def send(message: EmailMessage, address: str, key: str) -> None:
    """Send the message to ``address`` through Resend."""
    message["From"], message["To"] = SENDER, address
    with smtplib.SMTP_SSL("smtp.resend.com", 465, timeout=SMTP_TIMEOUT) as server:
        server.login("resend", key)  # the user name is the same for every account
        server.send_message(message)


def main(argv: list[str] | None = None) -> int:
    """Search, build the email and send or save it; return the exit code."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Trimite pe email ofertele din Explore.")
    parser.add_argument("--data", type=Path, help="folosește o căutare salvată, fără cereri")
    parser.add_argument("--preview", type=Path, help="salvează emailul ca HTML, fără să-l trimită")
    args = parser.parse_args(argv)

    address = key = ""
    if not args.preview:  # before the search, which would be wasted without them
        try:
            address, key = read_credential()
        except LookupError as exc:
            print(f"Eroare: {exc}", file=sys.stderr)
            return 1

    if not args.data:
        _stay_awake()
    failed = False
    try:
        data = json.loads(args.data.read_text(encoding="utf-8")) if args.data else find_deals()
        message = deals_message(data)
    except SearchClientError as exc:
        failed, message = True, failure_message(explore.explain(exc))
    except Exception as exc:  # the weekly email must arrive even when something breaks
        print(f"Eroare neașteptată: {exc!r}", file=sys.stderr)
        failed, message = True, failure_message(f"Eroare neașteptată: {type(exc).__name__}.")

    if args.preview:
        args.preview.write_text(message.get_body(("html",)).get_content(), encoding="utf-8")
        print(f"PREVIZUALIZARE: {args.preview.resolve()}")
        return int(failed)
    try:
        send(message, address, key)
    except (OSError, smtplib.SMTPException) as exc:
        print(f"Eroare: emailul nu a plecat ({exc!r}).", file=sys.stderr)
        return 1
    print("Email trimis.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
