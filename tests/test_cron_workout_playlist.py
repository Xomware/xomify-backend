import asyncio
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


def _build(user, stars, uris):
    playlist = MagicMock(id="new-id", aiohttp_build_playlist=AsyncMock(), aiohttp_replace_playlist_songs=AsyncMock())
    spotify = MagicMock(aiohttp_get_access_token=AsyncMock(return_value="tok"))
    with patch.object(job, "fetch_starred", new=AsyncMock(return_value=stars)), \
         patch.object(job, "resolve_uri", new=AsyncMock(side_effect=uris)), \
         patch.object(job, "Spotify", return_value=spotify), \
         patch.object(job, "Playlist", return_value=playlist), \
         patch.object(job, "update_table_item_field") as save:
        count = asyncio.run(job.build_for_user(None, user, 2026))
    return count, playlist, save


def test_first_run_creates_playlist_and_saves_id():
    count, playlist, save = _build(USER, [{"title": "a"}, {"title": "b"}], ["spotify:track:a", "spotify:track:b"])
    assert count == 2
    playlist.aiohttp_build_playlist.assert_awaited_once()
    save.assert_called_once_with(job.USERS_TABLE_NAME, "email", "a@x.com", "workoutPlaylist2026", "new-id")


def test_rerun_replaces_tracks_in_saved_playlist():
    user = {**USER, "workoutPlaylist2026": "existing"}
    _, playlist, save = _build(user, [{"title": "a"}], ["spotify:track:a"])
    playlist.set_id.assert_called_once_with("existing")
    playlist.aiohttp_replace_playlist_songs.assert_awaited_once()
    playlist.aiohttp_build_playlist.assert_not_called()
    save.assert_not_called()


def test_user_without_stars_gets_no_playlist():
    count, playlist, _ = _build(USER, [], [])
    assert count == 0
    playlist.aiohttp_build_playlist.assert_not_called()
