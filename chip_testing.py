"""Shared helper for the offline tests: an authorised client of the chip API."""

from typing import Any

from fastapi.testclient import TestClient

import api

TEST_TOKEN = "test-token-" + "x" * 32
BASE_URL = "http://127.0.0.1:8080"


def authorised_client(**kwargs: Any) -> TestClient:
    """Test client with the right token and Host. Never used as a context manager, so Telegram is not started."""
    api.app.state.api_token = TEST_TOKEN
    return TestClient(api.app, base_url=BASE_URL, headers={"Authorization": f"Bearer {TEST_TOKEN}"}, **kwargs)
