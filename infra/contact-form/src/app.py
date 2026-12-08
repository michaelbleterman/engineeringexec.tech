"""Contact form Lambda handler: validates input, verifies reCAPTCHA, sends email via SES.

Also handles the SRE Wizard waiting-list form (``"form": "sre-wizard-waitlist"``):
each sign-up is emailed to the waiting-list mailbox, which is the list itself.
"""

import json
import logging
import os
import re
import urllib.request
import urllib.parse
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr
from pathlib import Path

logger = logging.getLogger()
logger.setLevel(logging.INFO)

import boto3

ses = boto3.client("ses", region_name="us-east-1")
ssm = boto3.client("ssm", region_name="us-east-1")

MAX_FIELD_LEN = 1000
MAX_MESSAGE_LEN = 5000
MAX_BODY_BYTES = 10_000
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

WAITLIST_FORM = "sre-wizard-waitlist"
WAITLIST_RECAPTCHA_ACTION = "sre_wizard_waitlist"
MAX_EMAIL_LEN = 254
# Stricter than EMAIL_RE: plain ASCII only, so SES never rejects the Reply-To.
WAITLIST_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+$"
)

# Answers the waiting-list form may send. Anything else is rejected, so the
# email body only ever contains values from these lists.
WAITLIST_SOURCE_TOOLS = frozenset({
    "Datadog",
    "Grafana",
    "Prometheus and Alertmanager",
    "Coralogix",
    "New Relic",
    "CloudWatch",
    "Elastic",
    "Splunk",
    "Other",
})
WAITLIST_PAGING_TOOLS = frozenset({
    "PagerDuty",
    "Jira Service Management",
    "Opsgenie",
    "incident.io",
    "Rootly",
    "Splunk On-Call",
    "Grafana OnCall",
    "Other",
})
WAITLIST_PLACEMENTS = frozenset({"hero", "closing"})
# The free text a visitor may give when a tool question is answered "Other".
MAX_OTHER_TOOL_LEN = 80
OTHER_TOOL_RE = re.compile(r"[^A-Za-z0-9 .,+&/()\-]")

# Public address shown in the confirmation email: replies and unsubscribe requests go here.
WAITLIST_CONTACT_DEFAULT = "srewizard@engineeringexec.tech"
WAITLIST_PAGE_URL = "https://engineeringexec.tech/sre-wizard"
# The logo travels inside the confirmation email, so it shows without loading remote images.
WAITLIST_LOGO_CID = "sre-wizard-logo"
WAITLIST_LOGO_PATH = Path(__file__).with_name("email-logo.png")

ALLOWED_ORIGINS: set[str] = set()

# Cache for SSM parameters (loaded once per cold start)
_ssm_cache: dict[str, str] = {}


def _get_ssm(name: str) -> str:
    """Read an SSM parameter, falling back to env var for local testing."""
    if name in _ssm_cache:
        return _ssm_cache[name]
    # Env vars take precedence (for sam local invoke / unit tests)
    env_val = os.environ.get(name, "")
    if env_val:
        _ssm_cache[name] = env_val
        return env_val
    # In production, read from SSM using the parameter path in SSM_PARAM_PREFIX
    param_map = {
        "RECAPTCHA_SECRET": "/engineeringexec/contact/recaptcha_secret",
        "RECIPIENT_EMAIL": "/engineeringexec/contact/recipient_email",
        "SENDER_EMAIL": "/engineeringexec/contact/sender_email",
        "WAITLIST_RECIPIENT_EMAIL": "/engineeringexec/contact/waitlist_recipient_email",
    }
    ssm_path = param_map.get(name, "")
    if not ssm_path:
        return ""
    try:
        resp = ssm.get_parameter(Name=ssm_path, WithDecryption=True)
        val = resp["Parameter"]["Value"]
        _ssm_cache[name] = val
        return val
    except ssm.exceptions.ParameterNotFound:
        # An optional parameter that is not set: remember that until the next cold start.
        _ssm_cache[name] = ""
        return ""
    except Exception:
        return ""


def _allowed_origins() -> set[str]:
    global ALLOWED_ORIGINS
    if not ALLOWED_ORIGINS:
        raw = os.environ.get("ALLOWED_ORIGINS", "")
        ALLOWED_ORIGINS = {o.strip() for o in raw.split(",") if o.strip()}
    return ALLOWED_ORIGINS


def _response_headers() -> dict[str, str]:
    """Return standard response headers. CORS is handled by Function URL config."""
    return {"Content-Type": "application/json"}


def _error(status: int, msg: str) -> dict:
    return {
        "statusCode": status,
        "headers": _response_headers(),
        "body": json.dumps({"error": msg}),
    }


def _verify_recaptcha(token: str, expected_action: str = "") -> bool:
    """Verify reCAPTCHA token server-side, including v3 score check.

    With ``expected_action``, a token minted for another form is refused.
    """
    secret = _get_ssm("RECAPTCHA_SECRET")
    if not secret:
        return False
    data = urllib.parse.urlencode({"secret": secret, "response": token}).encode()
    req = urllib.request.Request(
        "https://www.google.com/recaptcha/api/siteverify",
        data=data,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read())
    except Exception:
        return False

    if not result.get("success", False):
        return False

    if expected_action and result.get("action") != expected_action:
        return False

    # reCAPTCHA v3 returns a score (0.0–1.0); v2 does not include it.
    if "score" in result:
        threshold = float(os.environ.get("RECAPTCHA_SCORE_THRESHOLD", "0.5"))
        if result["score"] < threshold:
            return False

    return True


def _sanitize(value: str) -> str:
    """Strip characters that could be used for email header injection."""
    return value.replace("\r", "").replace("\n", "").strip()


def _confirmation_text(contact: str) -> str:
    """Plain-text part of the confirmation email. Fixed text, the same for everyone."""
    return (
        "You are on the SRE Wizard waiting list\n\n"
        "Thank you for joining. We will email you when SRE Wizard opens. "
        "Before that we may ask you a short question about your alerting.\n\n"
        f"To unsubscribe, reply to this email with the word \"unsubscribe\" or write to {contact}.\n\n"
        "If you did not sign up, reply and tell us, and we will delete your address.\n\n"
        "SRE Wizard\n"
        f"{WAITLIST_PAGE_URL}\n"
    )


def _confirmation_html(contact: str) -> str:
    """HTML part of the confirmation email: tables and inline styles, for mail clients."""
    font = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>You are on the SRE Wizard waiting list</title></head>"
        '<body style="margin:0;padding:0;background:#eef1f8;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#eef1f8;"><tr><td align="center" style="padding:32px 16px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="max-width:560px;background:#ffffff;border-radius:12px;overflow:hidden;">'
        '<tr><td style="background:#090d18;padding:24px 32px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td style="padding-right:12px;"><img src="cid:{WAITLIST_LOGO_CID}" width="32" height="32" alt="" '
        'style="display:block;border:0;border-radius:7px;"></td>'
        f'<td style="{font}font-size:20px;font-weight:700;color:#eaeef8;">SRE Wizard</td>'
        "</tr></table></td></tr>"
        f'<tr><td style="padding:32px;{font}color:#1a2238;">'
        '<h1 style="margin:0 0 16px;font-size:22px;line-height:1.3;color:#090d18;">'
        "You are on the waiting list</h1>"
        '<p style="margin:0 0 16px;font-size:16px;line-height:1.6;">Thank you for joining. '
        "We will email you when SRE Wizard opens. Before that we may ask you a short question "
        "about your alerting.</p>"
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:24px 0;">'
        '<tr><td style="background:#1f4fd1;border-radius:8px;">'
        f'<a href="{WAITLIST_PAGE_URL}" style="display:inline-block;padding:12px 20px;{font}'
        'font-size:15px;font-weight:600;color:#ffffff;text-decoration:none;">See what SRE Wizard will do</a>'
        "</td></tr></table>"
        '<p style="margin:0;font-size:14px;line-height:1.6;color:#4a5578;">If you did not sign up, '
        "reply and tell us, and we will delete your address.</p>"
        "</td></tr>"
        f'<tr><td style="padding:20px 32px;border-top:1px solid #e1e6f2;{font}'
        'font-size:13px;line-height:1.6;color:#5b6685;">'
        'To unsubscribe, reply to this email with the word "unsubscribe" or write to '
        f'<a href="mailto:{contact}" style="color:#1f4fd1;">{contact}</a>.<br>'
        f'SRE Wizard, <a href="{WAITLIST_PAGE_URL}" style="color:#1f4fd1;">engineeringexec.tech/sre-wizard</a>'
        "</td></tr></table></td></tr></table></body></html>"
    )


def _confirmation_message(sender: str, email: str, contact: str) -> bytes:
    """The confirmation email as MIME: plain text, HTML and the logo the HTML shows."""
    message = MIMEMultipart("related")
    message["Subject"] = "You are on the SRE Wizard waiting list"
    # The sender parameter may carry the contact form's display name: keep the address only.
    message["From"] = formataddr(("SRE Wizard", parseaddr(sender)[1] or sender))
    message["To"] = email
    message["Reply-To"] = contact

    body = MIMEMultipart("alternative")
    body.attach(MIMEText(_confirmation_text(contact), "plain", "utf-8"))
    body.attach(MIMEText(_confirmation_html(contact), "html", "utf-8"))
    message.attach(body)

    logo = MIMEImage(WAITLIST_LOGO_PATH.read_bytes(), "png")
    logo.add_header("Content-ID", f"<{WAITLIST_LOGO_CID}>")
    logo.add_header("Content-Disposition", "inline", filename="sre-wizard.png")
    message.attach(logo)
    return message.as_bytes()


def _send_confirmation(sender: str, email: str) -> bool:
    """Email the person who joined. A failure here never fails the sign-up."""
    contact = os.environ.get("WAITLIST_CONTACT_EMAIL", "") or WAITLIST_CONTACT_DEFAULT
    try:
        ses.send_raw_email(
            Source=sender,
            Destinations=[email],
            RawMessage={"Data": _confirmation_message(sender, email, contact)},
        )
        return True
    except Exception as exc:
        logger.error("Waiting-list confirmation failed: %s", type(exc).__name__)
        return False


def _tool_answer(body: dict, name: str, allowed: frozenset) -> str | None:
    """One tool question as a line of text, "" when unanswered, None when invalid."""
    tools = body.get(f"{name}_tools", [])
    other = body.get(f"{name}_other", "")
    if not isinstance(tools, list) or not isinstance(other, str):
        return None
    if len(tools) > len(allowed) or any(not isinstance(t, str) or t not in allowed for t in tools):
        return None
    if len(other) > MAX_OTHER_TOOL_LEN:
        return None
    # One stable order, whatever order the request used, and no repeats.
    chosen = sorted(set(tools) - {"Other"})
    if "Other" in tools:
        named = " ".join(OTHER_TOOL_RE.sub(" ", other).split())
        chosen.append(f"Other ({named})" if named else "Other")
    return ", ".join(chosen)


def _handle_waitlist(body: dict) -> dict:
    """Validate an SRE Wizard waiting-list sign-up and email it to the list mailbox."""
    def _text(key: str) -> str:
        value = body.get(key)
        return value.strip() if isinstance(value, str) else ""

    email = _sanitize(_text("email"))
    placement = _text("placement")
    recaptcha_token = _text("recaptchaToken")

    if not email:
        return _error(400, "Email address is required.")

    # Explicit consent to our emails, given with the form's checkbox.
    if body.get("consent") is not True:
        return _error(400, "Consent is required.")

    if len(email) > MAX_EMAIL_LEN or not WAITLIST_EMAIL_RE.match(email):
        return _error(400, "Invalid email address.")

    # Tool answers are optional. Names must come from the form's own lists, and
    # the text given with "Other" is cut down to a short run of plain characters.
    source = _tool_answer(body, "source", WAITLIST_SOURCE_TOOLS)
    paging = _tool_answer(body, "paging", WAITLIST_PAGING_TOOLS)
    if source is None or paging is None:
        return _error(400, "Invalid tool selection.")
    if placement not in WAITLIST_PLACEMENTS:
        placement = "unknown"

    if not recaptcha_token:
        return _error(400, "reCAPTCHA verification required.")

    if not _verify_recaptcha(recaptcha_token, WAITLIST_RECAPTCHA_ACTION):
        return _error(400, "reCAPTCHA verification failed.")

    sender = _get_ssm("SENDER_EMAIL")
    # The dedicated waiting-list mailbox, or the contact recipient until it is set.
    recipient = _get_ssm("WAITLIST_RECIPIENT_EMAIL") or _get_ssm("RECIPIENT_EMAIL")

    if not sender or not recipient:
        return _error(500, "Server configuration error.")

    try:
        ses.send_email(
            Source=sender,
            Destination={"ToAddresses": [recipient]},
            ReplyToAddresses=[email],
            Message={
                "Subject": {
                    "Data": "SRE Wizard waiting list sign-up",
                    "Charset": "UTF-8",
                },
                "Body": {
                    "Text": {
                        "Data": (
                            f"Email: {email}\n"
                            f"Alerts defined in: {source or 'not given'}\n"
                            f"Paging tools: {paging or 'not given'}\n"
                            f"Form: {placement}\n"
                            "Consent to emails: yes (checkbox)\n"
                        ),
                        "Charset": "UTF-8",
                    }
                },
            },
        )
    except Exception as exc:
        # Log the error type only: the message may echo the address.
        logger.error("SES send_email failed for waiting list: %s", type(exc).__name__)
        return _error(500, "Failed to sign up. Please try again later.")

    # The list entry is stored. Now tell the person.
    _send_confirmation(sender, email)

    return {
        "statusCode": 200,
        "headers": _response_headers(),
        "body": json.dumps({"message": "You are on the waiting list."}),
    }


def lambda_handler(event: dict, context) -> dict:
    method = event.get("requestContext", {}).get("http", {}).get("method", "")
    origin = event.get("headers", {}).get("origin")

    # --- CORS preflight is handled by Function URL config ---
    if method == "OPTIONS":
        return {"statusCode": 204, "headers": _response_headers(), "body": ""}

    if method != "POST":
        return _error(405, "Method not allowed.")

    # --- Origin check ---
    if origin and origin not in _allowed_origins():
        return _error(403, "Origin not allowed.")

    # --- Parse body ---
    raw_body = event.get("body", "")
    if event.get("isBase64Encoded"):
        import base64
        raw_body = base64.b64decode(raw_body).decode("utf-8")

    if len(raw_body) > MAX_BODY_BYTES:
        return _error(413, "Request too large.")

    try:
        body = json.loads(raw_body)
    except (json.JSONDecodeError, TypeError):
        return _error(400, "Invalid JSON.")

    if not isinstance(body, dict):
        return _error(400, "Invalid JSON.")

    # --- Honeypot ---
    if body.get("honeypot", ""):
        return _error(200, "Thank you for your message.")  # silent reject

    # --- SRE Wizard waiting list ---
    if body.get("form") == WAITLIST_FORM:
        return _handle_waitlist(body)

    # --- Validate fields ---
    name = _sanitize(body.get("name") or "")
    email = _sanitize(body.get("email") or "")
    message = (body.get("message") or "").strip()
    recaptcha_token = (body.get("recaptchaToken") or "").strip()

    if not name or not email or not message:
        return _error(400, "All fields are required.")

    if len(name) > MAX_FIELD_LEN or len(email) > MAX_FIELD_LEN:
        return _error(400, "Field value too long.")

    if len(message) > MAX_MESSAGE_LEN:
        return _error(400, "Message too long.")

    if not EMAIL_RE.match(email):
        return _error(400, "Invalid email address.")

    if not recaptcha_token:
        return _error(400, "reCAPTCHA verification required.")

    # --- Verify reCAPTCHA ---
    if not _verify_recaptcha(recaptcha_token):
        return _error(400, "reCAPTCHA verification failed.")

    # --- Send email via SES ---
    sender = _get_ssm("SENDER_EMAIL")
    recipient = _get_ssm("RECIPIENT_EMAIL")

    if not sender or not recipient:
        return _error(500, "Server configuration error.")

    page = (body.get("page") or "unknown").strip()

    try:
        ses.send_email(
            Source=sender,
            Destination={"ToAddresses": [recipient]},
            ReplyToAddresses=[email],
            Message={
                "Subject": {
                    "Data": f"Contact form: {name}",
                    "Charset": "UTF-8",
                },
                "Body": {
                    "Text": {
                        "Data": (
                            f"Name: {name}\n"
                            f"Email: {email}\n"
                            f"Page: {page}\n\n"
                            f"{message}"
                        ),
                        "Charset": "UTF-8",
                    }
                },
            },
        )
    except Exception as exc:
        # Log the error type only: the message may echo an address.
        logger.error("SES send_email failed: %s", type(exc).__name__)
        return _error(500, "Failed to send message. Please try again later.")

    return {
        "statusCode": 200,
        "headers": _response_headers(),
        "body": json.dumps({"message": "Thank you for your message."}),
    }
