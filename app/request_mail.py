"""Mail about a player's request (region group or community): the SMTP
half lives in app/email_login.py, this decides who gets it and builds the
text. Nothing here ever raises: the request or decision it describes has
already been committed.
"""
from __future__ import annotations

import asyncio
import html
import logging

from . import email_login
from .account_api import _verified_contact_email
from .config import settings

log = logging.getLogger("request_mail")

_TIMEOUT_S = 8.0


def verified_address(conn, account_id: int) -> str | None:
    """An address this account has proven it controls, or None: the
    confirmed contact address first, else a sign-in identity whose email
    is marked verified."""
    address = _verified_contact_email(conn, account_id)
    if address:
        return address
    row = conn.execute(
        "SELECT email FROM account_identity WHERE account_id = ? AND email_verified = 1 "
        "AND email IS NOT NULL ORDER BY linked_at LIMIT 1", (account_id,)).fetchone()
    return row["email"] if row else None


def one_line(value: str) -> str:
    """Safe for a mail subject."""
    return " ".join(value.split())


def rows_to_text_and_html(rows: list[tuple[str, str]]) -> tuple[str, str]:
    text = "\n".join(f"{k}: {v}" for k, v in rows)
    cells = "".join(
        f'<tr><td style="padding:4px 12px 4px 0; vertical-align:top; color:#888888; white-space:nowrap;">'
        f'{html.escape(k)}</td><td style="padding:4px 0; vertical-align:top;">'
        f'{html.escape(v).replace(chr(10), "<br>")}</td></tr>'
        for k, v in rows)
    return text, f'<table role="presentation" cellpadding="0" cellspacing="0" border="0">{cells}</table>'


async def send(to: str, *, what: str, **message) -> None:
    try:
        await asyncio.wait_for(email_login.send_request_email(to, **message), _TIMEOUT_S)
    except Exception:
        log.exception("%s: the mail failed", what)


async def send_decision(address: str | None, *, subject: str, heading: str, lines: list[str],
                        cta_label: str, cta_url: str, what: str) -> None:
    """The outcome, to the person who asked."""
    if not address:
        log.info("%s: no verified address, outcome not mailed", what)
        return
    if not settings.smtp_host:
        log.info("%s: email not configured, outcome not mailed", what)
        return
    text = "\n\n".join(lines) + f"\n\n{cta_label}: {cta_url}\n"
    details = "<br><br>".join(html.escape(line).replace("\n", "<br>") for line in lines)
    await send(address, what=what, purpose=email_login.PURPOSE_REQUEST_DECISION,
               subject=one_line(subject), text=text, details_html=details, cta_url=cta_url,
               heading=html.escape(heading), cta_label=html.escape(cta_label))
