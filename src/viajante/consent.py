"""Google consent cookies: reject-only persistence, plus opt-in seeds.

The persisted record holds only the SOCS a declined consent left behind.
``VIAJANTE_SOCS_COOKIE`` is a user-supplied seed sent as-is and never stored:
on an EU/EEA IP Google's consent interstitial serves no results, and a seed
the user obtained themselves skips it on the first run. Its semantics are
whatever consent state the value encodes; viajante does not mint one.

``VIAJANTE_GOOGLE_COOKIES_FILE`` is the stronger opt-in: a JSON file of
Google cookies exported from a browser profile the user consented in by
hand (SOCS plus identifiers such as ``__Secure-ENID``). Sweep loads them
before the first request and writes refreshed values back, so Google sees
a returning browser instead of a stranger. Unset, nothing changes: the
SOCS-only privacy default stands.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from viajante.storage import default_state_dir, write_json_atomic

CONSENT_FILE = "google-consent.json"
CONSENT_MAX_AGE_SECONDS = 30 * 24 * 3600
# The consent record only. Other cookies Google sets on the reject flow are identifiers
# and are not needed to skip the interstitial, so they are never written to disk.
CONSENT_COOKIE_NAMES = frozenset({"SOCS"})


def is_reject_form(fields: Mapping[str, str]) -> bool:
    """True for the consent form that declines non-essential cookies (never accept-all)."""
    return fields.get("set_eom") == "true" and fields.get("set_sc") != "true"


def _google_domain(domain: str) -> bool:
    host = domain.lstrip(".").lower()
    return host == "google.com" or host.endswith(".google.com")


def _consent_path() -> Path:
    return default_state_dir() / CONSENT_FILE


def restore_consent_cookies(session: Any, *, now: Optional[float] = None) -> int:
    """Load saved reject-consent cookies into a session jar. A bad file is ignored."""
    try:
        state = json.loads(_consent_path().read_text(encoding="utf-8"))
        stored_at = float(state["stored_at"])
        cookies = state["cookies"]
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return 0
    clock = time.time() if now is None else now
    if not isinstance(cookies, list) or not 0 <= clock - stored_at <= CONSENT_MAX_AGE_SECONDS:
        return 0
    loaded = 0
    for item in cookies:
        if not isinstance(item, dict):
            continue
        name, value = item.get("name"), item.get("value")
        domain, path = item.get("domain"), item.get("path") or "/"
        expires = item.get("expires")
        if not (
            isinstance(name, str)
            and isinstance(value, str)
            and isinstance(domain, str)
            and isinstance(path, str)
        ):
            continue
        if name not in CONSENT_COOKIE_NAMES or not _google_domain(domain):
            continue
        if isinstance(expires, (int, float)) and expires <= clock:
            continue
        session.cookies.set(name, value, domain=domain, path=path)
        loaded += 1
    return loaded


def save_browser_rejection(page: Any) -> int:
    """Call only after an explicit Reject all click and return to Google."""
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname != "www.google.com":
        return 0
    cookies = [
        {key: item.get(key) for key in ("name", "value", "domain", "path", "expires")}
        for item in page.context.cookies()
        if item.get("name") in CONSENT_COOKIE_NAMES
        and _google_domain(item.get("domain") or "")
        and isinstance(item.get("value"), str)
        and item.get("expires", 0) > time.time()
    ]
    return _save(cookies, time.time())


def save_consent_cookies(session: Any, *, now: Optional[float] = None) -> int:
    """Persist the consent cookie a reject left in the jar, and nothing else."""
    clock = time.time() if now is None else now
    cookies = [
        {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "expires": cookie.expires,
        }
        for cookie in session.cookies.jar
        if cookie.name in CONSENT_COOKIE_NAMES
        and isinstance(cookie.value, str)
        and _google_domain(cookie.domain or "")
    ]
    return _save(cookies, clock)


def _save(cookies: list, clock: float) -> int:
    if not cookies:
        return 0
    try:
        write_json_atomic({"stored_at": clock, "cookies": cookies}, _consent_path())
    except OSError:
        return 0
    return len(cookies)


GOOGLE_COOKIES_FILE_ENV = "VIAJANTE_GOOGLE_COOKIES_FILE"


def _google_cookies_path() -> Optional[Path]:
    raw = os.environ.get(GOOGLE_COOKIES_FILE_ENV, "").strip()
    return Path(raw).expanduser() if raw else None


def _seed_entries(payload: Any) -> list:
    """Cookie entries from a Playwright storage_state or a bare list."""
    if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
        return payload["cookies"]
    if isinstance(payload, list):
        return payload
    raise ValueError(
        f"{GOOGLE_COOKIES_FILE_ENV} must hold a Playwright storage_state "
        "object or a list of cookie objects"
    )


def load_google_cookie_seed(session: Any, *, now: Optional[float] = None) -> int:
    """Load every Google cookie from the opt-in seed file into the jar.

    Unset env: no-op, the SOCS-only default stands. A set-but-bad file
    fails loudly before any network work; values never appear in errors.
    Non-Google and expired entries are skipped, not sent.
    """
    path = _google_cookies_path()
    if path is None:
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} is unreadable: {path}") from exc
    except ValueError as exc:
        raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} is not valid JSON: {path}") from exc
    clock = time.time() if now is None else now
    loaded = 0
    for item in _seed_entries(payload):
        if not isinstance(item, dict):
            raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} holds a non-object cookie entry")
        name, value, domain = item.get("name"), item.get("value"), item.get("domain")
        if not (isinstance(name, str) and name and isinstance(domain, str)):
            raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} holds a cookie without name/domain")
        if not _google_domain(domain):
            continue
        if not isinstance(value, str):
            raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} holds a cookie without a value")
        expires = item.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires <= clock:
            continue
        path_value = item.get("path")
        session.cookies.set(
            name,
            value,
            domain=domain,
            path=path_value if isinstance(path_value, str) and path_value else "/",
        )
        loaded += 1
    if not loaded:
        raise ValueError(f"{GOOGLE_COOKIES_FILE_ENV} holds no usable Google cookies: {path}")
    return loaded


def persist_google_cookie_seed(session: Any) -> int:
    """Write refreshed Google cookies back to the seed file, atomically 0600.

    No-op when the env is unset. The file is session material: temp file
    beside the target, chmod 0600, rename over it.
    """
    path = _google_cookies_path()
    if path is None:
        return 0
    cookies = [
        {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "expires": cookie.expires,
        }
        for cookie in session.cookies.jar
        if isinstance(cookie.value, str) and _google_domain(cookie.domain or "")
    ]
    if not cookies:
        return 0
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=path.name + ".", delete=False, mode="w", encoding="utf-8"
    )
    tmp = Path(stream.name)
    try:
        with stream:
            os.chmod(tmp, 0o600)
            stream.write(json.dumps({"cookies": cookies}, indent=2, ensure_ascii=False))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        tmp.unlink(missing_ok=True)
    return len(cookies)


SOCS_SEED_ENV = "VIAJANTE_SOCS_COOKIE"


def seed_socs_cookie(session: Any) -> bool:
    """Send the user-supplied SOCS seed, if set. Never persisted.

    A malformed value fails loudly: silently sending a truncated cookie
    would just reproduce the consent wall it was meant to skip.
    """
    value = os.environ.get(SOCS_SEED_ENV, "").strip()
    if not value:
        return False
    if any(ch.isspace() or ch in ";," for ch in value):
        raise ValueError(f"{SOCS_SEED_ENV} must be a single cookie value")
    session.cookies.set("SOCS", value, domain=".google.com", path="/")
    return True


def clear_session_cookies_keep_consent(session: Any) -> int:
    """Drop every session cookie except SOCS; re-apply restore + seed.

    Google's intermediate sync (bot-check) page sticks to the session's
    cookies: retrying unchanged keeps failing, while the same request with
    cleared cookies loads. Consent survives so the retry does not trade the
    sync page for the consent interstitial. Returns cookies removed.
    """
    jar = session.cookies.jar
    kept = [
        cookie
        for cookie in jar
        if cookie.name in CONSENT_COOKIE_NAMES and _google_domain(cookie.domain or "")
    ]
    removed = sum(1 for _ in jar) - len(kept)
    jar.clear()
    for cookie in kept:
        session.cookies.set(
            cookie.name, cookie.value, domain=cookie.domain, path=cookie.path or "/"
        )
    if not kept:
        restore_consent_cookies(session)
    seed_socs_cookie(session)
    # An opt-in full seed is the returning-browser identity; clearing it
    # away would defeat the seed, so reload it after the clear.
    load_google_cookie_seed(session)
    return removed
