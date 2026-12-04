from __future__ import annotations

import pytest

from sai_cli.errors import ConfigError
from sai_cli.transport import normalize_base_url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://user:password@example.org",
        "https://example.org?token=value",
        "file:///tmp/service",  # public-scan: allow-test-vector
    ],
)
def test_base_url_rejects_insecure_or_credentialed_values(url: str) -> None:
    with pytest.raises(ConfigError):
        normalize_base_url(url, allow_insecure_http=False)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://[::1]:8000", "http://localhost:8000"])
def test_base_url_allows_loopback_http(url: str) -> None:
    assert normalize_base_url(url, allow_insecure_http=False) == url
