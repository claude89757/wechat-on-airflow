"""HTTP sessions for outbound Google/Grok traffic and loopback phone services."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import requests

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")


def hostname_of(url: str) -> str:
    return (urlsplit(url).hostname or "").strip().lower()


def is_loopback_url(url: str) -> bool:
    host = hostname_of(url)
    if host in LOOPBACK_HOSTS:
        return True
    return host.startswith("127.")


def ensure_loopback_no_proxy() -> None:
    """Keep Appium and Sender loopback calls off any process-wide HTTP proxy."""
    for key in ("NO_PROXY", "no_proxy"):
        current = [item.strip() for item in os.environ.get(key, "").split(",") if item.strip()]
        lowered = {item.lower() for item in current}
        changed = False
        for host in LOOPBACK_NO_PROXY:
            if host.lower() not in lowered:
                current.append(host)
                changed = True
        if changed or key not in os.environ:
            os.environ[key] = ",".join(current)


def outbound_session() -> requests.Session:
    """Honor HTTP_PROXY / HTTPS_PROXY / NO_PROXY for Google Drive and webhooks."""
    session = requests.Session()
    session.trust_env = True
    return session


def loopback_session() -> requests.Session:
    """Talk to local Appium/Sender without inheriting process proxy settings."""
    session = requests.Session()
    session.trust_env = False
    session.proxies = {}
    return session


def session_for_url(url: str) -> requests.Session:
    if is_loopback_url(url):
        return loopback_session()
    return outbound_session()
