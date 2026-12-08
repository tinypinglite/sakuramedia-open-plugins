from __future__ import annotations

from pathlib import Path

import pytest

from sakuramedia_javdb_comment.auth import JavdbAuthManager
from sakuramedia_javdb_comment.errors import JavdbAuthError

from .helpers import FakeClock, jwt_with_exp


def test_token_is_cached_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    clock = FakeClock()
    calls = 0

    def login() -> str:
        nonlocal calls
        calls += 1
        return "token"

    first = JavdbAuthManager(path, clock=clock)
    second = JavdbAuthManager(path, clock=clock)
    assert first.get_token(login, account_fingerprint="account") == "token"
    assert second.get_token(login, account_fingerprint="account") == "token"
    assert calls == 1


def test_expired_token_is_refreshed(tmp_path: Path) -> None:
    clock = FakeClock()
    tokens = iter([jwt_with_exp(clock.now - 1), "fresh"])
    manager = JavdbAuthManager(tmp_path / "session.json", clock=clock)

    assert manager.get_token(
        lambda: next(tokens), account_fingerprint="a"
    ) == jwt_with_exp(clock.now - 1)
    assert manager.get_token(lambda: next(tokens), account_fingerprint="a") == "fresh"


def test_account_change_forces_login(tmp_path: Path) -> None:
    calls = 0

    def login() -> str:
        nonlocal calls
        calls += 1
        return f"token-{calls}"

    manager = JavdbAuthManager(tmp_path / "session.json", clock=FakeClock())
    assert manager.get_token(login, account_fingerprint="a") == "token-1"
    assert manager.get_token(login, account_fingerprint="b") == "token-2"


def test_failure_cooldown_skips_repeated_login(tmp_path: Path) -> None:
    clock = FakeClock()
    calls = 0

    def login() -> str:
        nonlocal calls
        calls += 1
        raise JavdbAuthError("bad credentials")

    manager = JavdbAuthManager(
        tmp_path / "session.json",
        clock=clock,
        failure_cooldown_seconds=30,
    )
    with pytest.raises(JavdbAuthError, match="bad credentials"):
        manager.get_token(login, account_fingerprint="a")
    with pytest.raises(JavdbAuthError, match="temporarily skipped"):
        manager.get_token(login, account_fingerprint="a")
    assert calls == 1

    clock.advance(31)
    with pytest.raises(JavdbAuthError):
        manager.get_token(login, account_fingerprint="a")
    assert calls == 2


def test_invalidate_only_removes_matching_token(tmp_path: Path) -> None:
    calls = 0

    def login() -> str:
        nonlocal calls
        calls += 1
        return f"token-{calls}"

    manager = JavdbAuthManager(tmp_path / "session.json", clock=FakeClock())
    token = manager.get_token(login, account_fingerprint="a")
    manager.invalidate("other", account_fingerprint="a")
    assert manager.get_token(login, account_fingerprint="a") == token
    manager.invalidate(token, account_fingerprint="a")
    assert manager.get_token(login, account_fingerprint="a") == "token-2"
