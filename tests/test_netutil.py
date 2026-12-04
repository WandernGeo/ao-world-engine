"""Tests for HTTP retries and input checks. No network."""

import os
import unittest
from unittest import mock

import requests

from api.netutil import (
    BadInput,
    ConfigError,
    bounded_text,
    clamp_int,
    parse_bounded_int,
    request_with_retries,
    require_env_url,
    require_json_object,
    resolve_wallet_path,
    retry_call,
    sanitize_storage_id,
    validate_arweave_tx_id,
    validate_tag_value,
)


class FakeResponse:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return {}


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, timeout=None, **kwargs):
        self.calls.append({"method": method, "url": url, "timeout": timeout})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class RequestRetryTests(unittest.TestCase):
    def test_retries_idempotent_5xx_then_returns_success(self):
        session = FakeSession([FakeResponse(503), FakeResponse(200)])
        slept = []
        response = request_with_retries(
            "GET",
            "https://arweave.net/example",
            timeout=5,
            retries=2,
            session=session,
            sleep=slept.append,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[0]["timeout"], 5)
        self.assertTrue(slept)

    def test_does_not_retry_client_errors(self):
        session = FakeSession([FakeResponse(400), FakeResponse(200)])
        response = request_with_retries(
            "GET",
            "https://arweave.net/example",
            timeout=5,
            session=session,
            sleep=lambda _seconds: None,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(session.calls), 1)

    def test_non_idempotent_post_does_not_retry_500(self):
        session = FakeSession([FakeResponse(500), FakeResponse(200)])
        response = request_with_retries(
            "POST",
            "https://uploader.example/upload",
            timeout=5,
            idempotent=False,
            session=session,
            sleep=lambda _seconds: None,
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(session.calls), 1)

    def test_retries_connection_error(self):
        session = FakeSession([
            requests.ConnectionError("reset"),
            FakeResponse(200),
        ])
        response = request_with_retries(
            "GET",
            "https://cu.ao-testnet.xyz/dry-run",
            timeout=6,
            session=session,
            sleep=lambda _seconds: None,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(session.calls), 2)

    def test_timeout_is_not_retried_when_disabled(self):
        session = FakeSession([
            requests.Timeout("slow"),
            FakeResponse(200),
        ])
        with self.assertRaises(requests.Timeout):
            request_with_retries(
                "POST",
                "https://cu.ao-testnet.xyz/dry-run",
                timeout=6,
                retry_on_timeout=False,
                session=session,
                sleep=lambda _seconds: None,
            )
        self.assertEqual(len(session.calls), 1)

    def test_honors_retry_after_on_429(self):
        session = FakeSession([
            FakeResponse(429, {"Retry-After": "2"}),
            FakeResponse(200),
        ])
        slept = []
        request_with_retries(
            "GET",
            "https://arweave.net/graphql",
            timeout=5,
            session=session,
            sleep=slept.append,
        )
        self.assertEqual(slept, [2.0])


class InputTests(unittest.TestCase):
    def test_tx_id_rejects_path_traversal(self):
        with self.assertRaises(BadInput):
            validate_arweave_tx_id("../etc/passwd")
        with self.assertRaises(BadInput):
            validate_arweave_tx_id("short")
        ok = "a" * 43
        self.assertEqual(validate_arweave_tx_id(ok), ok)

    def test_tag_value_rejects_graphql_breakout(self):
        with self.assertRaises(BadInput):
            validate_tag_value('AO" } ] ) {')
        self.assertEqual(validate_tag_value("AO-World-Engine"), "AO-World-Engine")

    def test_storage_id_rejects_dotdot(self):
        with self.assertRaises(BadInput):
            sanitize_storage_id("../secrets", field="user_id")
        self.assertEqual(
            sanitize_storage_id("", field="user_id", default="anonymous"),
            "anonymous",
        )
        self.assertEqual(sanitize_storage_id("user@example.com", field="user_id"), "user@example.com")

    def test_parse_int_rejects_garbage_and_huge_strings(self):
        self.assertEqual(parse_bounded_int("100", default=0, field="tick"), 100)
        self.assertEqual(parse_bounded_int(10.0, default=0, field="tick"), 10)
        with self.assertRaises(BadInput):
            parse_bounded_int("nope", field="tick")
        with self.assertRaises(BadInput):
            parse_bounded_int(True, field="tick")
        with self.assertRaises(BadInput):
            parse_bounded_int("9" * 40, field="tick")

    def test_clamp_keeps_historical_limits(self):
        self.assertEqual(clamp_int(500, default=1, lo=1, hi=100, field="ticks"), 100)
        self.assertEqual(clamp_int("0", default=1, lo=1, hi=100, field="ticks"), 1)
        with self.assertRaises(BadInput):
            clamp_int("many", default=1, lo=1, hi=100, field="ticks")

    def test_json_object_and_text_limits(self):
        self.assertEqual(require_json_object({"a": 1})["a"], 1)
        with self.assertRaises(BadInput):
            require_json_object(None)
        with self.assertRaises(BadInput):
            bounded_text("x" * 20, field="action", max_length=8)


class ConfigTests(unittest.TestCase):
    def test_wallet_path_fail_fast(self):
        with mock.patch.dict(os.environ, {"WALLET_PATH": ""}, clear=False):
            with self.assertRaises(ConfigError) as raised:
                resolve_wallet_path("/tmp/does-not-exist-ao-wallet.json")
        self.assertIn("WALLET_PATH", str(raised.exception))

    def test_uploader_url_fail_fast(self):
        with mock.patch.dict(os.environ, {"ARWEAVE_UPLOADER_URL": ""}, clear=False):
            with self.assertRaises(ConfigError) as raised:
                require_env_url("ARWEAVE_UPLOADER_URL")
        self.assertIn("ARWEAVE_UPLOADER_URL", str(raised.exception))

    def test_retry_call_retries_then_raises(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            raise ConnectionError("gateway down")

        with self.assertRaises(ConnectionError):
            retry_call(flaky, retries=1, sleep=lambda _seconds: None, label="tx.send")
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
