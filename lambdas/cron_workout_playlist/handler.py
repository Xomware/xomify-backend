"""
Cron: year-end XomFit workout playlist.

Builds "XomFit <year> Workouts" from the tracks a user starred on their XomFit
workouts. Runs Jan 1 for the year just ended; invoke with {"year": 2026} to
rebuild. The playlist id is saved on the user so a re-run replaces its tracks
instead of creating a second playlist.
"""

import asyncio
import re
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import quote

import aiohttp

from lambdas.common import ssm_helpers
from lambdas.common.aiohttp_helper import fetch_json
from lambdas.common.constants import USERS_TABLE_NAME
from lambdas.common.covers import cover
from lambdas.common.cron_runs_dynamo import record_cron_run
from lambdas.common.dynamo_helpers import update_table_item_field
from lambdas.common.errors import handle_errors
from lambdas.common.logger import get_logger
from lambdas.common.playlist import Playlist
from lambdas.common.spotify import Spotify
from lambdas.common.utility_helpers import success_response
from lambdas.common.wrapped_helper import get_active_wrapped_users

log = get_logger(__file__)

HANDLER = "cron_workout_playlist"
CRON_NAME = "workout-playlist"
SPOTIFY_TRACK_ID = re.compile(r"track[:/]([A-Za-z0-9]{22})")


async def fetch_starred(session: aiohttp.ClientSession, email: str, year: int) -> list[dict]:
    url = f"{ssm_helpers.XOMFIT_SUPABASE_URL}/rest/v1/rpc/starred_tracks"
    key = ssm_helpers.XOMFIT_SUPABASE_ANON_KEY
    body = {"p_secret": ssm_helpers.XOMFIT_STARRED_SECRET, "p_email": email, "p_year": year}
    async with session.post(url, json=body, headers={"apikey": key, "Authorization": f"Bearer {key}"}) as resp:
        if resp.status != 200:
            raise Exception(f"starred_tracks {resp.status}: {await resp.text()}")
        return await resp.json()


async def resolve_uri(session: aiohttp.ClientSession, headers: dict, star: dict) -> str | None:
    match = SPOTIFY_TRACK_ID.search(star.get("url") or "")
    if match:
        return f"spotify:track:{match.group(1)}"

    # Apple Music stars and manual entries carry no Spotify id: match on title + artist.
    q = f'track:{star["title"]}'
    if star.get("artist"):
        q += f' artist:{star["artist"]}'
    data = await fetch_json(
        session, f"https://api.spotify.com/v1/search?type=track&limit=1&q={quote(q)}", headers=headers
    )
    items = data.get("tracks", {}).get("items") or []
    if not items:
        log.warning(f"No Spotify match for {star['title']!r} / {star.get('artist')!r}")
        return None
    return items[0]["uri"]


def order_uris(uris: list[str | None]) -> list[str]:
    """Most-starred first; ties keep the order they were first starred in."""
    counts = Counter(u for u in uris if u)
    return sorted(counts, key=lambda u: -counts[u])


async def build_for_user(session: aiohttp.ClientSession, user: dict, year: int) -> int:
    email = user["email"]
    stars = await fetch_starred(session, email, year)
    if not stars:
        return 0

    spotify = Spotify(user, session)
    token = await spotify.aiohttp_get_access_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    uris = order_uris([await resolve_uri(session, headers, s) for s in stars])
    playlist = Playlist(
        user["userId"],
        f"XomFit {year} Workouts",
        f"Every track you starred on a XomFit workout in {year} - Created by xomify.xomware.com",
        headers,
        session,
    )

    field = f"workoutPlaylist{year}"
    if user.get(field):
        playlist.set_id(user[field])
        playlist.uri_list = uris
        await playlist.aiohttp_replace_playlist_songs()
    else:
        await playlist.aiohttp_build_playlist(uris, cover(f"xomfit_workouts_{year}", "xomfit_workouts"))
        update_table_item_field(USERS_TABLE_NAME, "email", email, field, playlist.id)

    log.info(f"[{email}] {len(stars)} stars -> {len(uris)} tracks in {playlist.name}")
    return len(uris)


async def run(year: int) -> dict:
    built, failed = {}, {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
        for user in get_active_wrapped_users():
            try:
                count = await build_for_user(session, user, year)
            except Exception as err:
                log.error(f"[{user['email']}] workout playlist failed: {err}")
                failed[user["email"]] = str(err)
                continue
            if count:
                built[user["email"]] = count

    if failed and not built:
        raise Exception(f"Workout playlist {year} failed for every user: {failed}")
    return {"year": year, "built": built, "failed": failed}


@handle_errors(HANDLER)
def handler(event, context):
    year = int((event or {}).get("year") or datetime.now(timezone.utc).year - 1)
    stats: dict = {}

    def _run():
        result = asyncio.run(run(year))
        stats["items"] = len(result["built"])
        return success_response(result, is_api=False)

    return record_cron_run(CRON_NAME, _run, items=lambda: stats.get("items"))
