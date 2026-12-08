"""Unit tests for the contact form Lambda handler."""

import json
import os
from unittest import mock

import pytest

# Set env vars before importing app
os.environ["RECAPTCHA_SECRET"] = "test-secret"
os.environ["RECIPIENT_EMAIL"] = "recipient@example.com"
os.environ["SENDER_EMAIL"] = "EngineeringExec Contact <contact@engineeringexec.tech>"
os.environ["ALLOWED_ORIGINS"] = "https://engineeringexec.tech,http://localhost:4321"

from app import lambda_handler, ALLOWED_ORIGINS, _sanitize  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_ssm():
    """Tests never read real parameters, even on a machine with AWS credentials."""
    import app

    missing = app.ssm.exceptions.ParameterNotFound(
        {"Error": {"Code": "ParameterNotFound", "Message": "not set"}}, "GetParameter"
    )
    with mock.patch.object(app.ssm, "get_parameter", side_effect=missing):
        yield

# Reset cached origins so env var is picked up
ALLOWED_ORIGINS.clear()


def _event(
    method="POST",
    body=None,
    origin="https://engineeringexec.tech",
    base64=False,
):
    """Build a minimal Lambda Function URL event."""
    ev = {
        "requestContext": {"http": {"method": method}},
        "headers": {},
    }
    if origin:
        ev["headers"]["origin"] = origin
    if body is not None:
        if isinstance(body, dict):
            ev["body"] = json.dumps(body)
        else:
            ev["body"] = body
    else:
        ev["body"] = ""
    ev["isBase64Encoded"] = base64
    return ev


def _valid_body(**overrides):
    data = {
        "name": "Test User",
        "email": "test@example.com",
        "message": "Hello world",
        "recaptchaToken": "valid-token",
        "honeypot": "",
    }
    data.update(overrides)
    return data


@mock.patch("app.ses")
@mock.patch("app._verify_recaptcha", return_value=True)
class TestValidSubmission:
    def test_returns_200(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 200
        assert "Thank you" in json.loads(resp["body"])["message"]

    def test_sends_email(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_valid_body()), None)
        mock_ses.send_email.assert_called_once()
        call_kwargs = mock_ses.send_email.call_args_list[0][1]
        assert call_kwargs["Destination"]["ToAddresses"] == ["recipient@example.com"]
        assert call_kwargs["ReplyToAddresses"] == ["test@example.com"]

    def test_content_type_header(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["headers"]["Content-Type"] == "application/json"


class TestCORSPreflight:
    def test_options_returns_204(self):
        resp = lambda_handler(_event(method="OPTIONS"), None)
        assert resp["statusCode"] == 204


class TestDisallowedOrigin:
    def test_rejects_unknown_origin(self):
        resp = lambda_handler(
            _event(body=_valid_body(), origin="https://evil.com"), None
        )
        assert resp["statusCode"] == 403


class TestMethodValidation:
    def test_get_rejected(self):
        resp = lambda_handler(_event(method="GET"), None)
        assert resp["statusCode"] == 405

    def test_put_rejected(self):
        resp = lambda_handler(_event(method="PUT"), None)
        assert resp["statusCode"] == 405


class TestMissingFields:
    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_missing_name(self, _):
        resp = lambda_handler(_event(body=_valid_body(name="")), None)
        assert resp["statusCode"] == 400
        assert "required" in json.loads(resp["body"])["error"].lower()

    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_missing_email(self, _):
        resp = lambda_handler(_event(body=_valid_body(email="")), None)
        assert resp["statusCode"] == 400

    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_missing_message(self, _):
        resp = lambda_handler(_event(body=_valid_body(message="")), None)
        assert resp["statusCode"] == 400


class TestInvalidEmail:
    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_bad_email_format(self, _):
        resp = lambda_handler(_event(body=_valid_body(email="notanemail")), None)
        assert resp["statusCode"] == 400
        assert "email" in json.loads(resp["body"])["error"].lower()


class TestOversizedMessage:
    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_message_too_long(self, _):
        resp = lambda_handler(
            _event(body=_valid_body(message="x" * 5001)), None
        )
        assert resp["statusCode"] == 400

    def test_body_too_large(self):
        resp = lambda_handler(_event(body="x" * 10001), None)
        assert resp["statusCode"] == 413


class TestHoneypot:
    @mock.patch("app.ses")
    def test_filled_honeypot_silent_reject(self, mock_ses):
        resp = lambda_handler(
            _event(body=_valid_body(honeypot="bot-value")), None
        )
        # Returns 200 to not alert bots, but doesn't send email
        assert resp["statusCode"] == 200
        mock_ses.send_email.assert_not_called()


class TestRecaptcha:
    def test_missing_token(self):
        resp = lambda_handler(
            _event(body=_valid_body(recaptchaToken="")), None
        )
        assert resp["statusCode"] == 400
        assert "recaptcha" in json.loads(resp["body"])["error"].lower()

    @mock.patch("app._verify_recaptcha", return_value=False)
    def test_failed_verification(self, _):
        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 400
        assert "recaptcha" in json.loads(resp["body"])["error"].lower()


class TestSESFailure:
    @mock.patch("app._verify_recaptcha", return_value=True)
    @mock.patch("app.ses")
    def test_ses_error_returns_500(self, mock_ses, _):
        mock_ses.send_email.side_effect = Exception("SES error")
        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 500
        assert "try again" in json.loads(resp["body"])["error"].lower()


class TestRecaptchaScore:
    """Test reCAPTCHA v3 score threshold enforcement."""

    @mock.patch("app.ses")
    @mock.patch("app.urllib.request.urlopen")
    def test_low_score_rejected(self, mock_urlopen, mock_ses):
        os.environ["RECAPTCHA_SCORE_THRESHOLD"] = "0.5"
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"success": True, "score": 0.2}
        ).encode()
        mock_resp.__enter__ = mock.Mock(return_value=mock_resp)
        mock_resp.__exit__ = mock.Mock(return_value=False)
        mock_urlopen.return_value = mock_resp

        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 400
        assert "recaptcha" in json.loads(resp["body"])["error"].lower()
        mock_ses.send_email.assert_not_called()

    @mock.patch("app.ses")
    @mock.patch("app.urllib.request.urlopen")
    def test_high_score_accepted(self, mock_urlopen, mock_ses):
        os.environ["RECAPTCHA_SCORE_THRESHOLD"] = "0.5"
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"success": True, "score": 0.9}
        ).encode()
        mock_resp.__enter__ = mock.Mock(return_value=mock_resp)
        mock_resp.__exit__ = mock.Mock(return_value=False)
        mock_urlopen.return_value = mock_resp

        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 200

    @mock.patch("app.ses")
    @mock.patch("app.urllib.request.urlopen")
    def test_v2_no_score_still_works(self, mock_urlopen, mock_ses):
        """reCAPTCHA v2 responses don't include score — should pass."""
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = json.dumps({"success": True}).encode()
        mock_resp.__enter__ = mock.Mock(return_value=mock_resp)
        mock_resp.__exit__ = mock.Mock(return_value=False)
        mock_urlopen.return_value = mock_resp

        resp = lambda_handler(_event(body=_valid_body()), None)
        assert resp["statusCode"] == 200


class TestSanitize:
    """Test input sanitization against header injection."""

    def test_strips_newlines(self):
        assert _sanitize("test\r\ninjection") == "testinjection"

    def test_strips_carriage_return(self):
        assert _sanitize("test\rinjection") == "testinjection"

    def test_strips_newline(self):
        assert _sanitize("test\ninjection") == "testinjection"

    def test_strips_whitespace(self):
        assert _sanitize("  hello  ") == "hello"

    def test_normal_input_unchanged(self):
        assert _sanitize("John Doe") == "John Doe"

    @mock.patch("app.ses")
    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_injection_in_name_sanitized(self, _, mock_ses):
        resp = lambda_handler(
            _event(body=_valid_body(name="Evil\r\nBcc: spam@evil.com")), None
        )
        assert resp["statusCode"] == 200
        call_kwargs = mock_ses.send_email.call_args_list[0][1]
        subject = call_kwargs["Message"]["Subject"]["Data"]
        assert "\n" not in subject
        assert "\r" not in subject

    @mock.patch("app.ses")
    @mock.patch("app._verify_recaptcha", return_value=True)
    def test_injection_in_email_sanitized(self, _, mock_ses):
        resp = lambda_handler(
            _event(body=_valid_body(email="user@example.com\r\nBcc: spam@evil.com")), None
        )
        # After sanitization the email becomes invalid and should be rejected
        assert resp["statusCode"] == 400


def _waitlist_body(**overrides):
    data = {
        "form": "sre-wizard-waitlist",
        "email": "lead@example.com",
        "source_tools": ["Datadog"],
        "source_other": "",
        "paging_tools": ["PagerDuty"],
        "paging_other": "",
        "placement": "closing",
        "consent": True,
        "recaptchaToken": "valid-token",
        "honeypot": "",
    }
    data.update(overrides)
    return data


@mock.patch("app.ses")
@mock.patch("app._verify_recaptcha", return_value=True)
class TestWaitlistSubmission:
    """SRE Wizard waiting-list sign-ups share the endpoint with the contact form."""

    def test_returns_200(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 200
        assert "waiting list" in json.loads(resp["body"])["message"]

    def test_emails_the_sign_up(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        assert mock_ses.send_email.call_count == 1
        assert mock_ses.send_raw_email.call_count == 1
        kwargs = mock_ses.send_email.call_args_list[0][1]
        assert kwargs["ReplyToAddresses"] == ["lead@example.com"]
        assert kwargs["Message"]["Subject"]["Data"] == "SRE Wizard waiting list sign-up"
        text = kwargs["Message"]["Body"]["Text"]["Data"]
        assert "lead@example.com" in text
        assert "Datadog" in text
        assert "PagerDuty" in text
        assert "closing" in text

    def test_falls_back_to_contact_recipient(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        kwargs = mock_ses.send_email.call_args_list[0][1]
        assert kwargs["Destination"] == {"ToAddresses": ["recipient@example.com"]}

    def test_uses_waitlist_recipient_when_set(self, mock_recaptcha, mock_ses):
        with mock.patch.dict("app._ssm_cache", {"WAITLIST_RECIPIENT_EMAIL": "waitlist@example.com"}):
            lambda_handler(_event(body=_waitlist_body()), None)
        kwargs = mock_ses.send_email.call_args_list[0][1]
        assert kwargs["Destination"] == {"ToAddresses": ["waitlist@example.com"]}

    def test_tools_are_optional(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(
            _event(body=_waitlist_body(source_tools=[], paging_tools=[], placement="hero")), None
        )
        assert resp["statusCode"] == 200
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "not given" in text

    def test_name_and_message_not_required(self, mock_recaptcha, mock_ses):
        body = _waitlist_body()
        assert "name" not in body and "message" not in body
        assert lambda_handler(_event(body=body), None)["statusCode"] == 200

    def test_missing_email(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(email="")), None)
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_bad_email(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(email="not-an-email")), None)
        assert resp["statusCode"] == 400

    def test_email_too_long(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(email="a" * 250 + "@example.com")), None)
        assert resp["statusCode"] == 400

    def test_email_header_injection_rejected(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(
            _event(body=_waitlist_body(email="lead@example.com\r\nBcc: spam@evil.com")), None
        )
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_unknown_source_tool_rejected(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(source_tools=["Free text\nBcc: x"])), None)
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_unknown_paging_tool_rejected(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(paging_tools=["PagerDuty", "Something else"])), None)
        assert resp["statusCode"] == 400

    def test_several_tools_are_listed(self, mock_recaptcha, mock_ses):
        body = _waitlist_body(source_tools=["Grafana", "Datadog", "Datadog"], paging_tools=["Opsgenie", "PagerDuty"])
        assert lambda_handler(_event(body=body), None)["statusCode"] == 200
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "Alerts defined in: Datadog, Grafana\n" in text
        assert "Paging tools: Opsgenie, PagerDuty\n" in text

    def test_other_tool_text_is_kept_and_cleaned(self, mock_recaptcha, mock_ses):
        body = _waitlist_body(source_tools=["Datadog", "Other"], source_other="  Zabbix\r\nBcc: x@example.com <b> ")
        assert lambda_handler(_event(body=body), None)["statusCode"] == 200
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "Alerts defined in: Datadog, Other (Zabbix Bcc x example.com b)\n" in text

    def test_other_text_is_ignored_unless_other_is_ticked(self, mock_recaptcha, mock_ses):
        body = _waitlist_body(source_tools=["Datadog"], source_other="Zabbix")
        lambda_handler(_event(body=body), None)
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "Zabbix" not in text

    def test_other_without_text(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body(paging_tools=["Other"])), None)
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "Paging tools: Other\n" in text

    def test_long_other_text_rejected(self, mock_recaptcha, mock_ses):
        body = _waitlist_body(source_tools=["Other"], source_other="x" * 81)
        assert lambda_handler(_event(body=body), None)["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_too_many_tools_rejected(self, mock_recaptcha, mock_ses):
        body = _waitlist_body(source_tools=["Datadog"] * 50)
        assert lambda_handler(_event(body=body), None)["statusCode"] == 400

    def test_non_string_email_rejected(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(email=["lead@example.com"])), None)
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_malformed_tool_answers_rejected(self, mock_recaptcha, mock_ses):
        for bad in ({"source_tools": "Datadog"}, {"source_tools": [{"a": 1}]}, {"paging_other": ["x"]}):
            resp = lambda_handler(_event(body=_waitlist_body(**bad)), None)
            assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_non_string_form_takes_contact_path(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(form=["sre-wizard-waitlist"])), None)
        assert resp["statusCode"] == 400
        assert "All fields" in json.loads(resp["body"])["error"]

    def test_non_string_honeypot_silent_reject(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(honeypot=["x"])), None)
        assert resp["statusCode"] == 200
        mock_ses.send_email.assert_not_called()

    @pytest.mark.parametrize(
        "email",
        ["<lead@example.com>", "lead@example.com,", "lead@example", "lëad@example.com", "a b@example.com"],
    )
    def test_addresses_ses_would_refuse_are_rejected(self, mock_recaptcha, mock_ses, email):
        resp = lambda_handler(_event(body=_waitlist_body(email=email)), None)
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_checks_the_recaptcha_action(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        mock_recaptcha.assert_called_once_with("valid-token", "sre_wizard_waitlist")

    def test_missing_sender_returns_500(self, mock_recaptcha, mock_ses):
        with mock.patch.dict("app._ssm_cache", {"SENDER_EMAIL": ""}), mock.patch.dict(
            os.environ, {"SENDER_EMAIL": ""}
        ), mock.patch("app.ssm") as mock_ssm:
            mock_ssm.exceptions.ParameterNotFound = KeyError
            mock_ssm.get_parameter.side_effect = KeyError("missing")
            resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 500
        mock_ses.send_email.assert_not_called()

    def test_ses_failure_log_has_no_address(self, mock_recaptcha, mock_ses, caplog):
        mock_ses.send_email.side_effect = Exception("rejected lead@example.com")
        with caplog.at_level("ERROR"):
            lambda_handler(_event(body=_waitlist_body()), None)
        assert "lead@example.com" not in caplog.text

    def test_unknown_placement_is_not_echoed(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body(placement="<script>")), None)
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "<script>" not in text
        assert "unknown" in text

    def test_honeypot_silent_reject(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(honeypot="bot")), None)
        assert resp["statusCode"] == 200
        mock_ses.send_email.assert_not_called()

    def test_unknown_origin_rejected(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body(), origin="https://evil.example"), None)
        assert resp["statusCode"] == 403

    def test_ses_error_returns_500(self, mock_recaptcha, mock_ses):
        mock_ses.send_email.side_effect = Exception("SES down")
        resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 500


class TestWaitlistRecaptcha:
    def test_missing_token(self):
        resp = lambda_handler(_event(body=_waitlist_body(recaptchaToken="")), None)
        assert resp["statusCode"] == 400
        assert "reCAPTCHA" in json.loads(resp["body"])["error"]

    @mock.patch("app.ses")
    @mock.patch("app._verify_recaptcha", return_value=False)
    def test_failed_verification(self, _, mock_ses):
        resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()


class TestJsonShape:
    def test_non_object_json_rejected(self):
        resp = lambda_handler(_event(body="[1, 2, 3]"), None)
        assert resp["statusCode"] == 400


@mock.patch("app.ses")
@mock.patch("app._verify_recaptcha", return_value=True)
class TestContactFormUnchanged:
    def test_other_form_value_takes_contact_path(self, mock_recaptcha, mock_ses):
        resp = lambda_handler(_event(body=_valid_body(form="contact")), None)
        assert resp["statusCode"] == 200
        subject = mock_ses.send_email.call_args_list[0][1]["Message"]["Subject"]["Data"]
        assert subject == "Contact form: Test User"

    def test_contact_form_does_not_check_action(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_valid_body()), None)
        mock_recaptcha.assert_called_once_with("valid-token")


class TestRecaptchaAction:
    def _verify(self, payload, expected_action):
        from app import _verify_recaptcha

        with mock.patch("app.urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(
                payload
            ).encode()
            return _verify_recaptcha("token", expected_action)

    def test_matching_action_accepted(self):
        payload = {"success": True, "score": 0.9, "action": "sre_wizard_waitlist"}
        assert self._verify(payload, "sre_wizard_waitlist") is True

    def test_other_forms_token_refused(self):
        payload = {"success": True, "score": 0.9, "action": "contact"}
        assert self._verify(payload, "sre_wizard_waitlist") is False

    def test_no_expected_action_keeps_old_behaviour(self):
        payload = {"success": True, "score": 0.9, "action": "contact"}
        assert self._verify(payload, "") is True


@mock.patch("app.ses")
@mock.patch("app._verify_recaptcha", return_value=True)
class TestWaitlistConsentAndConfirmation:
    def test_consent_required(self, mock_recaptcha, mock_ses):
        for value in (False, None, "true", 1):
            resp = lambda_handler(_event(body=_waitlist_body(consent=value)), None)
            assert resp["statusCode"] == 400
        mock_ses.send_email.assert_not_called()

    def test_owner_email_records_consent(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        text = mock_ses.send_email.call_args_list[0][1]["Message"]["Body"]["Text"]["Data"]
        assert "Consent to emails: yes" in text

    @staticmethod
    def _confirmation(mock_ses, call=0):
        """The confirmation email of one sign-up, parsed: (send kwargs, message, text, html)."""
        import email

        kwargs = mock_ses.send_raw_email.call_args_list[call][1]
        message = email.message_from_bytes(kwargs["RawMessage"]["Data"])
        parts = {part.get_content_type(): part for part in message.walk()}
        text = parts["text/plain"].get_payload(decode=True).decode("utf-8")
        html = parts["text/html"].get_payload(decode=True).decode("utf-8")
        return kwargs, message, parts, text, html

    def test_confirmation_goes_to_the_person(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        kwargs, message, parts, text, html = self._confirmation(mock_ses)
        assert kwargs["Destinations"] == ["lead@example.com"]
        assert message["To"] == "lead@example.com"
        assert message["From"] == "SRE Wizard <contact@engineeringexec.tech>"
        assert message["Reply-To"] == "srewizard@engineeringexec.tech"
        assert message["Subject"] == "You are on the SRE Wizard waiting list"
        for part in (text, html):
            assert "unsubscribe" in part
            assert "If you did not sign up" in part
            assert "srewizard@engineeringexec.tech" in part
            assert "recipient@example.com" not in part
            assert "lead@example.com" not in part
            assert "by hand" not in part
            assert "Bleterman" not in part

    def test_confirmation_carries_its_logo(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        _, _, parts, _, html = self._confirmation(mock_ses)
        assert 'src="cid:sre-wizard-logo"' in html
        logo = parts["image/png"]
        assert logo["Content-ID"] == "<sre-wizard-logo>"
        assert logo.get_payload(decode=True).startswith(b"\x89PNG")
        assert "http://" not in html.replace("http://www.w3.org", "")

    def test_confirmation_is_the_same_for_every_stack(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_waitlist_body()), None)
        lambda_handler(
            _event(body=_waitlist_body(source_tools=[], paging_tools=["Other"], paging_other="Zabbix")), None
        )
        first = self._confirmation(mock_ses, 0)
        second = self._confirmation(mock_ses, 1)
        assert first[3:] == second[3:]
        assert "Datadog" not in first[3] + first[4]

    def test_confirmation_failure_does_not_fail_sign_up(self, mock_recaptcha, mock_ses):
        mock_ses.send_raw_email.side_effect = Exception("bounce lead@example.com")
        resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 200

    def test_no_confirmation_when_sign_up_is_not_stored(self, mock_recaptcha, mock_ses):
        mock_ses.send_email.side_effect = Exception("SES down")
        resp = lambda_handler(_event(body=_waitlist_body()), None)
        assert resp["statusCode"] == 500
        assert mock_ses.send_email.call_count == 1
        mock_ses.send_raw_email.assert_not_called()

    def test_contact_form_sends_no_confirmation(self, mock_recaptcha, mock_ses):
        lambda_handler(_event(body=_valid_body()), None)
        assert mock_ses.send_email.call_count == 1
        mock_ses.send_raw_email.assert_not_called()
