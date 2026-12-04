"""HTTP guards for bad input and missing chat configuration. No network."""

import os
import unittest
from unittest import mock

# Importing the apps reads these. Keep the chat proxy unconfigured.
os.environ.pop("CHAT_SERVICE_URL", None)
os.environ.pop("GCP_PROJECT", None)
os.environ.pop("GOOGLE_CLOUD_PROJECT", None)

import requests

from api.api_simulation import app as simulation_app
from api.api_simulation import fetch_ao_tick, fetch_from_arweave
from api import api_simulation
import netutil
from api.npc_chat import app as chat_app


class SimulationGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = simulation_app.test_client()

    def test_bad_tick_is_400(self):
        response = self.client.get("/api/world-state?tick=abc")
        self.assertEqual(response.status_code, 400)
        self.assertIn("tick", response.get_json()["error"])

    def test_bad_arweave_id_is_400(self):
        response = self.client.get("/api/arweave/not-a-tx")
        self.assertEqual(response.status_code, 400)

    def test_fetch_from_arweave_rejects_traversal_without_http(self):
        with self.assertRaises(netutil.BadInput):
            fetch_from_arweave("../etc/passwd")

    def test_chat_proxy_fail_fast_when_unconfigured(self):
        response = self.client.post("/api/npc/chat", json={"message": "hi"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("CHAT_SERVICE_URL", response.get_json()["error"])

    def test_negative_limit_does_not_slice_from_the_end(self):
        response = self.client.get("/api/npcs?limit=-5")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertGreaterEqual(body["limit"], 1)

    def test_ao_tick_failure_is_cached(self):
        api_simulation._ao_tick_cache["tick"] = 0
        api_simulation._ao_tick_cache["ts"] = 0
        calls = {"n": 0}

        def down(*_args, **_kwargs):
            calls["n"] += 1
            raise requests.ConnectionError("cu down")

        with mock.patch.object(api_simulation, "request_with_retries", down):
            self.assertEqual(fetch_ao_tick(), 0)
            after_first = calls["n"]
            self.assertGreater(after_first, 0)
            self.assertEqual(fetch_ao_tick(), 0)
            self.assertEqual(calls["n"], after_first)


class ChatGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = chat_app.test_client()

    def test_chat_requires_json_object(self):
        response = self.client.post("/api/npc/chat", data="hello", content_type="text/plain")
        self.assertEqual(response.status_code, 400)

    def test_chat_rejects_path_user_id(self):
        response = self.client.post(
            "/api/npc/chat",
            json={"npc_id": "charlie", "message": "hi", "user_id": "../secrets"},
        )
        self.assertEqual(response.status_code, 400)

    def test_chat_rejects_bad_tick(self):
        response = self.client.post(
            "/api/npc/chat",
            json={"npc_id": "charlie", "message": "hi", "tick": "nope"},
        )
        self.assertEqual(response.status_code, 400)

    def test_location_rejects_bad_tick(self):
        response = self.client.get("/api/locations?tick=abc")
        self.assertEqual(response.status_code, 400)

    def test_scene_requires_json(self):
        response = self.client.post("/api/scene/describe")
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
