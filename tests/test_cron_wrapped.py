import asyncio
from unittest.mock import patch

import pytest

from lambdas.common.errors import WrappedError
from lambdas.cron_wrapped import monthly_wrapped_aiohttp as job

USERS = [{"email": "a@x.com"}, {"email": "b@x.com"}]


def _run(process, wraps=None, event=None):
    wraps = wraps or {}
    with patch.object(job, "get_active_wrapped_users", return_value=USERS), \
         patch.object(job, "get_user_wrap_by_month", side_effect=lambda e, m: wraps.get((e, m))), \
         patch.object(job, "process_wrapped_user", side_effect=process), \
         patch.object(job, "USER_RETRY_DELAY_SECONDS", 0):
        return asyncio.run(job.aiohttp_wrapped_chron_job(event or {"month": "2026-11"}))


def test_transient_failure_is_retried():
    calls = []

    async def process(user, session, month_key):
        calls.append(user["email"])
        if user["email"] == "a@x.com" and calls.count("a@x.com") == 1:
            raise WrappedError(message="API error 503: Turnstile Unavailable")
        return user["email"]

    successes, failures = _run(process)
    assert sorted(successes) == ["a@x.com", "b@x.com"]
    assert failures == []
    assert calls.count("b@x.com") == 1


def test_revoked_token_is_not_retried_and_run_stays_ok():
    calls = []

    async def process(user, session, month_key):
        calls.append(user["email"])
        if user["email"] == "a@x.com":
            raise WrappedError(message="{'error': 'invalid_grant', 'error_description': 'Refresh token revoked'}")
        return user["email"]

    successes, failures = _run(process)
    assert successes == ["b@x.com"]
    assert [f["email"] for f in failures] == ["a@x.com"]
    assert calls.count("a@x.com") == 1


def test_persistent_failure_marks_run_as_error():
    async def process(user, session, month_key):
        raise WrappedError(message="API error 503")

    with pytest.raises(WrappedError):
        _run(process)


def test_users_with_existing_wrap_are_skipped_and_month_is_passed_through():
    seen = []

    async def process(user, session, month_key):
        seen.append((user["email"], month_key))
        return user["email"]

    _run(process, wraps={("a@x.com", "2026-11"): {"monthKey": "2026-11"}})
    assert seen == [("b@x.com", "2026-11")]


def test_invalid_month_is_rejected():
    async def process(user, session, month_key):
        return user["email"]

    with pytest.raises(ValueError):
        _run(process, event={"month": "November"})


def test_december_wrap_run_in_january_is_named_for_december():
    from lambdas.common.spotify import Spotify

    async def init():
        spotify = Spotify({"email": "a@x.com", "userId": "u"}, session=object())
        with patch.object(Spotify, "aiohttp_get_access_token", return_value="t"):
            await spotify.aiohttp_initialize_wrapped("2026-12")
        return spotify

    spotify = asyncio.run(init())
    assert spotify.monthly_spotify_playlist.name == "Xomify December'26"
    assert spotify.full_year_spotify_playlist.name == "Xomify 2026"
    assert spotify.last_month_number == 12
