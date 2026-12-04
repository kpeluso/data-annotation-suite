"""Transactional email. Resend is only the delivery provider - identity and sessions are ours.

Modes
- Resend: RESEND_API_KEY and EMAIL_FROM set -> HTTPS POST to the Resend API.
- Dev mailbox: no key -> message stored in the dev_mailbox table (and visible at /api/dev/mailbox
  when APP_ENV != production). In production without a key, sending fails loudly instead.
"""
import logging

import httpx
from sqlalchemy.orm import Session

from .config import get_settings
from .models import DevMailbox

log = logging.getLogger("das.email")


class EmailNotConfigured(RuntimeError):
    pass


def email_mode() -> str:
    s = get_settings()
    if s.resend_api_key and s.email_from:
        return "resend"
    return "unconfigured" if s.is_prod else "dev_mailbox"


def send_email(db: Session, to: str, subject: str, text: str, html: str | None = None) -> str:
    s = get_settings()
    mode = email_mode()
    if mode == "resend":
        resp = httpx.post(
            s.resend_api_url,
            headers={"Authorization": f"Bearer {s.resend_api_key}"},
            json={"from": s.email_from, "to": [to], "subject": subject, "text": text, **({"html": html} if html else {})},
            timeout=10,
        )
        if resp.status_code >= 300:
            # never log the key or full response headers
            log.error("resend delivery failed status=%s", resp.status_code)
            raise RuntimeError(f"email delivery failed (provider status {resp.status_code})")
        return "resend"
    if mode == "unconfigured":
        raise EmailNotConfigured("RESEND_API_KEY / EMAIL_FROM are not configured")
    db.add(DevMailbox(to_email=to, subject=subject, body_text=text))
    log.info("dev mailbox: stored message for %s (%s)", to, subject)
    return "dev_mailbox"
