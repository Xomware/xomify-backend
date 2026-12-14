"""
XOMIFY Monthly Wrapped Cron Job
===============================
Processes all active users monthly to generate wrapped playlists.
"""

import asyncio
import aiohttp
from datetime import datetime, timezone, timedelta

from lambdas.common.logger import get_logger
from lambdas.common.errors import WrappedError
from lambdas.common.wrapped_helper import get_active_wrapped_users
from lambdas.common.spotify import Spotify
from lambdas.common.constants import USERS_TABLE_NAME, LOGO_BASE_64, BLACK_2025_BASE_64, WRAPPED_2026_LOGOS
from lambdas.common.dynamo_helpers import update_table_item, save_monthly_wrap, get_user_wrap_by_month

log = get_logger(__file__)


def get_last_month_key() -> str:
    """
    Get the month key for last month in YYYY-MM format.
    e.g., if today is Jan 15 2025, returns "2024-12"
    """
    today = datetime.now(timezone.utc)
    first_of_month = today.replace(day=1)
    last_month = first_of_month - timedelta(days=1)
    return last_month.strftime('%Y-%m')


USER_ATTEMPTS = 3
USER_RETRY_DELAY_SECONDS = 60


def _is_revoked(err: Exception) -> bool:
    # Spotify refresh tokens expire 180 days after the user authorized, and a
    # refresh does not extend them. Retrying can't help; the user must log in again.
    return "invalid_grant" in str(err)


async def aiohttp_wrapped_chron_job(event) -> tuple:
    """
    Generate wrapped for every active user who has none yet for the month.

    event["month"] ("YYYY-MM") backfills a specific month; the default is last
    month. Users whose wrap is already saved are skipped, so re-invoking after a
    partial failure only redoes the users that failed.
    """
    month_key = (event or {}).get("month") or get_last_month_key()
    datetime.strptime(month_key, "%Y-%m")
    log.info(f"Processing wrapped for month: {month_key}")

    users = [
        u for u in get_active_wrapped_users()
        if not get_user_wrap_by_month(u.get("email"), month_key)
    ]
    log.info(f"{len(users)} users still need a {month_key} wrap")

    successes, failures = [], []
    connector = aiohttp.TCPConnector(limit=10)
    timeout = aiohttp.ClientTimeout(total=300)

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        for attempt in range(1, USER_ATTEMPTS + 1):
            results = await asyncio.gather(
                *(process_wrapped_user(u, session, month_key) for u in users),
                return_exceptions=True,
            )
            retry = []
            for user, result in zip(users, results):
                email = user.get("email", "unknown")
                if not isinstance(result, Exception):
                    successes.append(result)
                elif _is_revoked(result) or attempt == USER_ATTEMPTS:
                    log.error(f"{email}: {result}")
                    failures.append({"email": email, "error": str(result), "revoked": _is_revoked(result)})
                else:
                    log.warning(f"{email} failed attempt {attempt}, will retry: {result}")
                    retry.append(user)
            if not retry:
                break
            users = retry
            await asyncio.sleep(USER_RETRY_DELAY_SECONDS)

    log.info(f"Wrapped {month_key}: {len(successes)} ok, {len(failures)} failed")

    # A revoked token is the user's to fix; anything else means a wrap we owed
    # never got built, and the run must show red on the admin cron page.
    broken = [f for f in failures if not f["revoked"]]
    if broken:
        raise WrappedError(
            message=f"Wrapped {month_key} failed for {[f['email'] for f in broken]}",
            function="aiohttp_wrapped_chron_job",
        )
    return successes, failures


def _month_label(month_key: str) -> str:
    """"2026-03" -> "March". A month key is a storage detail, not push copy."""
    try:
        year, month = month_key.split("-")
        return datetime(int(year), int(month), 1).strftime("%B")
    except Exception:
        return "monthly"


async def process_wrapped_user(user: dict, session: aiohttp.ClientSession, month_key: str) -> str:
    """
    Process a single user's monthly wrapped data.
    Creates playlists and stores listening data to history table.
    
    Args:
        user: User dict with email, refreshToken, etc.
        session: aiohttp session for API calls
        month_key: Month to process (YYYY-MM)
        
    Returns:
        User's email on success
        
    Raises:
        WrappedError: If processing fails
    """
    email = user.get('email', 'unknown')
    
    try:
        log.info(f"[{email}] Starting wrapped processing...")
        
        # Initialize Spotify client
        spotify = Spotify(user, session)
        await spotify.aiohttp_initialize_wrapped(month_key)
        
        # Fetch all data concurrently
        log.info(f"[{email}] Fetching top tracks and artists...")
        await asyncio.gather(
            spotify.top_tracks_short.aiohttp_set_top_tracks(),
            spotify.top_tracks_medium.aiohttp_set_top_tracks(),
            spotify.top_tracks_long.aiohttp_set_top_tracks(),
            spotify.top_artists_short.aiohttp_set_top_artists(),
            spotify.top_artists_medium.aiohttp_set_top_artists(),
            spotify.top_artists_long.aiohttp_set_top_artists()
        )
        
        # Build playlists
        log.info(f"[{email}] Building playlists (month: {spotify.last_month_number})...")
        
        # Select logo based on year/month
        if spotify.this_year == "26":
            playlist_logo = WRAPPED_2026_LOGOS.get(spotify.last_month_number, LOGO_BASE_64)
        else:
            playlist_logo = LOGO_BASE_64
        
        playlist_tasks = [
            spotify.monthly_spotify_playlist.aiohttp_build_playlist(
                spotify.top_tracks_short.track_uri_list,
                playlist_logo
            )
        ]
        
        # June = first half of year playlist
        if spotify.last_month_number == 6:
            log.info(f"[{email}] Adding first half of year playlist")
            playlist_tasks.append(
                spotify.first_half_of_year_spotify_playlist.aiohttp_build_playlist(
                    spotify.top_tracks_medium.track_uri_list,
                    LOGO_BASE_64
                )
            )
        
        # December = full year playlist
        if spotify.last_month_number == 12:
            log.info(f"[{email}] Adding full year wrapped playlist")
            playlist_tasks.append(
                spotify.full_year_spotify_playlist.aiohttp_build_playlist(
                    spotify.top_tracks_long.track_uri_list,
                    BLACK_2025_BASE_64
                )
            )
        
        await asyncio.gather(*playlist_tasks)
        
        # Collect listening data
        log.info(f"[{email}] Saving listening data...")
        top_tracks = spotify.get_top_tracks_ids_last_month()
        top_artists = spotify.get_top_artists_ids_last_month()
        top_genres = spotify.get_top_genres_last_month()
        
        # Save to history table
        save_monthly_wrap(
            email=email,
            month_key=month_key,
            top_song_ids=top_tracks,
            top_artist_ids=top_artists,
            top_genres=top_genres,
            playlist_id=spotify.monthly_spotify_playlist.id
        )
        
        # Update user timestamp
        _update_user_timestamp(user)

        # Drop notification with a SNEAK PEEK. "Your March Wrapped is ready" is
        # an announcement; naming the track it opens with is a reason to tap.
        # The route deep-links straight into the playlist.
        #
        # Best-effort, like every other notification: a user whose Wrapped was
        # generated must never see it fail because a push could not be built.
        try:
            from lambdas.common.notify import notify, sneak_peek

            top = (spotify.top_tracks_short.track_list or [None])[0]
            peek = sneak_peek(top)
            notify(
                "wrapped_drop",
                email,
                month=_month_label(month_key),
                playlist_id=spotify.monthly_spotify_playlist.id,
                **peek,
            )
        except Exception as err:
            log.warning(f"[{email}] wrapped_drop notification failed: {err}")

        log.info(f"[{email}] ✅ Wrapped complete!")
        return email
        
    except Exception as err:
        log.error(f"[{email}] ❌ Failed: {err}")
        raise WrappedError(
            message=f"Process user {email} failed: {err}",
            function="process_wrapped_user"
        )


def _update_user_timestamp(user: dict):
    """Update user's last processed timestamp."""
    try:
        user['updatedAt'] = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        update_table_item(USERS_TABLE_NAME, user)
    except Exception as err:
        log.warning(f"Failed to update user timestamp: {err}")
