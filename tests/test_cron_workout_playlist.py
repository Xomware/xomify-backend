import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from lambdas.cron_workout_playlist import handler as job

USER = {"email": "a@x.com", "userId": "u1"}


def test_spotify_url_is_used_without_search():
    with patch.object(job, "fetch_json", new=AsyncMock()) as search:
        uri = asyncio.run(job.resolve_uri(
            None, {}, {"title": "t", "url": "https://open.spotify.com/track/2gZUPNdnz5Y45eiGxpHGSc?si=x"}
        ))
    assert uri == "spotify:track:2gZUPNdnz5Y45eiGxpHGSc"
    search.assert_not_called()


def test_non_spotify_star_is_matched_by_search():
    found = {"tracks": {"items": [{"uri": "spotify:track:abc"}]}}
    with patch.object(job, "fetch_json", new=AsyncMock(return_value=found)) as search:
        uri = asyncio.run(job.resolve_uri(
            None, {}, {"title": "Till I Collapse", "artist": "Eminem", "url": "https://music.apple.com/x"}
        ))
    assert uri == "spotify:track:abc"
    assert "Till%20I%20Collapse" in search.call_args.args[1]


def test_unmatched_star_is_dropped():
    with patch.object(job, "fetch_json", new=AsyncMock(return_value={"tracks": {"items": []}})):
        assert asyncio.run(job.resolve_uri(None, {}, {"title": "nope"})) is None


def test_most_starred_first_then_first_starred():
    assert job.order_uris(["b", "a", None, "c", "a", "c", "a"]) == ["a", "c", "b"]
    assert job.order_uris(["x", "y", "z"]) == ["x", "y", "z"]


def _playlist():
    return MagicMock(
        id="new-id",
        aiohttp_build_playlist=AsyncMock(),
        aiohttp_replace_playlist_songs=AsyncMock(),
        aiohttp_update_details=AsyncMock(),
        aiohttp_add_playlist_image=AsyncMock(),
    )


def _build(user, stars, month=None, year=None):
    playlist = _playlist()
    spotify = MagicMock(aiohttp_get_access_token=AsyncMock(return_value="tok"))
    resolve = AsyncMock(side_effect=lambda _s, _h, star: f"spotify:track:{star['title']}")
    with patch.object(job, "fetch_starred", new=AsyncMock(return_value=stars)) as fetch, \
         patch.object(job, "resolve_uri", new=resolve), \
         patch.object(job, "Spotify", return_value=spotify), \
         patch.object(job, "Playlist", return_value=playlist) as cls, \
         patch.object(job, "update_table_item_field") as save:
        count = asyncio.run(job.build_for_user(None, user, month, year))
    return count, playlist, cls, save, fetch


NOV = [
    {"title": "a", "starred_at": "2026-10-30T10:00:00+00:00"},
    {"title": "b", "starred_at": "2026-11-02T10:00:00+00:00"},
    {"title": "c", "starred_at": "2026-11-20T10:00:00+00:00"},
]


def test_favorites_take_only_the_month_and_save_the_new_playlist():
    count, playlist, cls, save, _ = _build(USER, NOV, month="2026-11")
    assert count == 2
    assert playlist.aiohttp_build_playlist.await_args.args[0] == ["spotify:track:b", "spotify:track:c"]
    assert cls.call_args.args[1] == "XomFit Gym Favorites"
    assert "November 2026" in cls.call_args.args[2]
    save.assert_called_once_with(job.USERS_TABLE_NAME, "email", "a@x.com", job.FAVORITES_FIELD, "new-id")


def test_existing_favorites_get_new_name_cover_and_tracks():
    user = {**USER, job.FAVORITES_FIELD: "existing"}
    _, playlist, _, save, _ = _build(user, NOV, month="2026-11")
    playlist.set_id.assert_called_once_with("existing")
    playlist.aiohttp_update_details.assert_awaited_once()
    playlist.aiohttp_add_playlist_image.assert_awaited_once()
    assert playlist.image
    playlist.aiohttp_replace_playlist_songs.assert_awaited_once()
    playlist.aiohttp_build_playlist.assert_not_called()
    save.assert_not_called()


def test_month_without_stars_leaves_favorites_alone():
    count, playlist, _, _, _ = _build({**USER, job.FAVORITES_FIELD: "existing"}, NOV, month="2026-09")
    assert count == 0
    playlist.aiohttp_replace_playlist_songs.assert_not_called()


def test_breakdown_is_a_playlist_per_year():
    count, playlist, cls, save, _ = _build(USER, NOV, year=2026)
    assert count == 3
    assert cls.call_args.args[1] == "XomFit 2026 Workout Breakdown"
    save.assert_called_once_with(job.USERS_TABLE_NAME, "email", "a@x.com", "workoutPlaylist2026", "new-id")


def test_january_run_builds_both_from_one_fetch():
    count, _, cls, save, fetch = _build(USER, NOV, month="2026-11", year=2026)
    assert count == 5
    assert fetch.await_count == 1
    assert [c.args[3] for c in save.call_args_list] == [job.FAVORITES_FIELD, "workoutPlaylist2026"]


def test_cron_targets_previous_month_and_the_year_only_in_january():
    assert job.targets({}, datetime(2027, 3, 1, tzinfo=timezone.utc)) == ("2027-02", None)
    assert job.targets({}, datetime(2027, 1, 1, tzinfo=timezone.utc)) == ("2026-12", 2026)
    assert job.targets({"year": "2026"}, datetime(2027, 3, 1, tzinfo=timezone.utc)) == (None, 2026)
    assert job.targets({"month": "2026-11"}, datetime(2027, 3, 1, tzinfo=timezone.utc)) == ("2026-11", None)
