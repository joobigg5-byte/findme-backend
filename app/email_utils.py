"""
Email, sent through Resend (resend.com) over HTTPS.

Off until RESEND_API_KEY is set. EMAIL_FROM must be an address on a domain
you have verified in Resend, e.g. "find-me <no-reply@wittyhub.co>".
"""
import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger("findme.email")
API_URL = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails")


def email_enabled() -> bool:
    return bool(os.environ.get("RESEND_API_KEY"))


def send_email(to: str, subject: str, body: str) -> bool:
    """Returns True if the provider accepted it. Never logs the body: it can hold a reset link."""
    request = urllib.request.Request(
        API_URL,
        data=json.dumps({
            "from": os.environ.get("EMAIL_FROM", "find-me <no-reply@wittyhub.co>"),
            "to": [to],
            "subject": subject,
            "text": body,
        }).encode(),
        headers={
            "Authorization": "Bearer " + os.environ.get("RESEND_API_KEY", ""),
            "Content-Type": "application/json",
            "User-Agent": "find-me/1.1",  # Resend rejects requests without one
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10):
            return True
    except urllib.error.HTTPError as e:
        logger.error("Email not sent: %s %s", e.code, e.read()[:300].decode(errors="replace"))
    except OSError as e:
        logger.error("Email not sent: %s", e)
    return False
