"""
XOMIFY AIOHTTP Helper
=====================
Async HTTP utilities with rate limiting and retry logic.
"""

import aiohttp
import asyncio

from lambdas.common.logger import get_logger
from lambdas.common.errors import SpotifyAPIError

log = get_logger(__file__)

# Rate limit event - initialized lazily per event loop.
# We cache both the event and the loop it was created on so we can detect a
# stale event bound to a closed loop (e.g. a warm Lambda invocation where
# asyncio.run() has created a brand-new loop).
_rate_limited: asyncio.Event = None
_rate_limited_loop: asyncio.AbstractEventLoop = None

MAX_RETRIES = 3
# Spotify's edge returns 5xx for transient outages ("503 Turnstile Unavailable"
# killed the Dec 2026 Wrapped run). Only GET and PUT retry on these: a POST that
# 5xx'd may still have created the playlist or added the tracks.
TRANSIENT_STATUSES = {500, 502, 503, 504}


async def _backoff(retry_count: int, url: str, status: int):
    wait = 2 ** (retry_count + 1)
    log.warning(f"Spotify {status} on {url}, retrying in {wait}s ({retry_count + 1}/{MAX_RETRIES})")
    await asyncio.sleep(wait)


def _get_rate_limit_event() -> asyncio.Event:
    """
    Get or create the rate limit event for the current event loop.
    This ensures the event is always bound to the correct loop.
    """
    global _rate_limited, _rate_limited_loop

    current_loop = asyncio.get_running_loop()

    # Reuse the cached event only if it was created on the loop we're running
    # on right now. Otherwise it's bound to a stale (closed) loop and would
    # raise "got Future attached to a different loop" when awaited.
    if _rate_limited is not None and _rate_limited_loop is current_loop:
        return _rate_limited

    # Create a new event bound to the current loop.
    _rate_limited = asyncio.Event()
    _rate_limited.set()  # Start in "open" state
    _rate_limited_loop = current_loop
    return _rate_limited


async def fetch_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict = None,
    retry_count: int = 0
) -> dict:
    """
    GET JSON from URL with rate limit handling and retry logic.
    
    Args:
        session: aiohttp session
        url: URL to fetch
        headers: Request headers
        retry_count: Current retry attempt
        
    Returns:
        Parsed JSON response
        
    Raises:
        SpotifyAPIError: On API errors after retries exhausted
    """
    try:
        # Wait if globally rate limited
        rate_event = _get_rate_limit_event()
        await rate_event.wait()
        
        async with session.get(url, headers=headers) as resp:
            # Handle rate limiting
            if resp.status == 429:
                retry_after = int(resp.headers.get('Retry-After', 1))
                log.warning(f"Rate limited on GET {url}. Waiting {retry_after}s...")
                
                rate_event.clear()
                await asyncio.sleep(retry_after + 1)
                rate_event.set()
                
                if retry_count < MAX_RETRIES:
                    return await fetch_json(session, url, headers, retry_count + 1)
                
                raise SpotifyAPIError(
                    message=f"Rate limit exceeded after {MAX_RETRIES} retries",
                    endpoint=url
                )
            
            if resp.status in TRANSIENT_STATUSES and retry_count < MAX_RETRIES:
                await _backoff(retry_count, url, resp.status)
                return await fetch_json(session, url, headers, retry_count + 1)

            # Handle auth errors
            if resp.status == 401:
                raise SpotifyAPIError(
                    message="Unauthorized - token may have expired",
                    endpoint=url
                )
            
            # Handle not found
            if resp.status == 404:
                log.warning(f"Resource not found: {url}")
                return {"items": [], "albums": []}
            
            # Handle other errors
            if resp.status != 200:
                text = await resp.text()
                raise SpotifyAPIError(
                    message=f"API error {resp.status}: {text}",
                    endpoint=url
                )
            
            return await resp.json()
            
    except aiohttp.ClientError as err:
        log.error(f"AIOHTTP client error: {err}")
        
        if retry_count < MAX_RETRIES:
            wait_time = (2 ** retry_count) + 1
            log.info(f"Retrying in {wait_time}s (attempt {retry_count + 1}/{MAX_RETRIES})")
            await asyncio.sleep(wait_time)
            return await fetch_json(session, url, headers, retry_count + 1)
        
        raise SpotifyAPIError(
            message=f"Request failed after {MAX_RETRIES} retries: {err}",
            endpoint=url
        )
    except SpotifyAPIError:
        raise
    except Exception as err:
        log.error(f"Unexpected error in fetch_json: {err}")
        raise SpotifyAPIError(
            message=str(err),
            endpoint=url
        )


async def post_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict = None,
    json: dict = None,
    retry_count: int = 0
) -> dict:
    """
    POST JSON to URL with rate limit handling.
    """
    try:
        rate_event = _get_rate_limit_event()
        await rate_event.wait()
        
        async with session.post(url, headers=headers, json=json) as resp:
            if resp.status == 429:
                retry_after = int(resp.headers.get('Retry-After', 1))
                log.warning(f"Rate limited on POST {url}. Waiting {retry_after}s...")
                
                rate_event.clear()
                await asyncio.sleep(retry_after + 1)
                rate_event.set()
                
                if retry_count < MAX_RETRIES:
                    return await post_json(session, url, headers, json, retry_count + 1)
                
                raise SpotifyAPIError(
                    message=f"Rate limit exceeded after {MAX_RETRIES} retries",
                    endpoint=url
                )
            
            if resp.status == 401:
                raise SpotifyAPIError(
                    message="Unauthorized - token may have expired",
                    endpoint=url
                )
            
            if resp.status not in (200, 201):
                text = await resp.text()
                raise SpotifyAPIError(
                    message=f"API error {resp.status}: {text}",
                    endpoint=url
                )
            
            return await resp.json()
            
    except aiohttp.ClientError as err:
        log.error(f"AIOHTTP client error on POST: {err}")
        
        if retry_count < MAX_RETRIES:
            wait_time = (2 ** retry_count) + 1
            await asyncio.sleep(wait_time)
            return await post_json(session, url, headers, json, retry_count + 1)
        
        raise SpotifyAPIError(
            message=f"POST failed after {MAX_RETRIES} retries: {err}",
            endpoint=url
        )
    except SpotifyAPIError:
        raise
    except Exception as err:
        log.error(f"Unexpected error in post_json: {err}")
        raise SpotifyAPIError(
            message=str(err),
            endpoint=url
        )


async def delete_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict = None,
    json: dict = None,
    retry_count: int = 0
) -> dict:
    """
    DELETE request with JSON body.
    """
    try:
        rate_event = _get_rate_limit_event()
        await rate_event.wait()
        
        async with session.delete(url, headers=headers, json=json) as resp:
            if resp.status == 429:
                retry_after = int(resp.headers.get('Retry-After', 1))
                log.warning(f"Rate limited on DELETE {url}. Waiting {retry_after}s...")
                
                rate_event.clear()
                await asyncio.sleep(retry_after + 1)
                rate_event.set()
                
                if retry_count < MAX_RETRIES:
                    return await delete_json(session, url, headers, json, retry_count + 1)
                
                raise SpotifyAPIError(
                    message=f"Rate limit exceeded after {MAX_RETRIES} retries",
                    endpoint=url
                )
            
            if resp.status not in (200, 201):
                text = await resp.text()
                raise SpotifyAPIError(
                    message=f"API error {resp.status}: {text}",
                    endpoint=url
                )
            
            # DELETE might not return JSON
            try:
                return await resp.json()
            except:
                return {"status": "ok"}
                
    except SpotifyAPIError:
        raise
    except Exception as err:
        log.error(f"Error in delete_json: {err}")
        raise SpotifyAPIError(
            message=str(err),
            endpoint=url
        )


async def put_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict = None,
    json: dict = None,
    retry_count: int = 0
) -> dict:
    """
    PUT JSON to URL with rate limit handling.
    """
    try:
        rate_event = _get_rate_limit_event()
        await rate_event.wait()

        async with session.put(url, headers=headers, json=json) as resp:
            if resp.status in TRANSIENT_STATUSES and retry_count < MAX_RETRIES:
                await _backoff(retry_count, url, resp.status)
                return await put_json(session, url, headers, json, retry_count + 1)

            if resp.status == 429:
                retry_after = int(resp.headers.get('Retry-After', 1))
                log.warning(f"Rate limited on PUT {url}. Waiting {retry_after}s...")

                rate_event.clear()
                await asyncio.sleep(retry_after + 1)
                rate_event.set()

                if retry_count < MAX_RETRIES:
                    return await put_json(session, url, headers, json, retry_count + 1)

                raise SpotifyAPIError(
                    message=f"Rate limit exceeded after {MAX_RETRIES} retries",
                    endpoint=url
                )

            if resp.status == 401:
                raise SpotifyAPIError(
                    message="Unauthorized - token may have expired",
                    endpoint=url
                )

            if resp.status not in (200, 201):
                text = await resp.text()
                raise SpotifyAPIError(
                    message=f"API error {resp.status}: {text}",
                    endpoint=url
                )

            # Change-details answers 200 with an empty body.
            return await resp.json() if await resp.read() else {}

    except aiohttp.ClientError as err:
        log.error(f"AIOHTTP client error on PUT: {err}")

        if retry_count < MAX_RETRIES:
            wait_time = (2 ** retry_count) + 1
            await asyncio.sleep(wait_time)
            return await put_json(session, url, headers, json, retry_count + 1)

        raise SpotifyAPIError(
            message=f"PUT failed after {MAX_RETRIES} retries: {err}",
            endpoint=url
        )
    except SpotifyAPIError:
        raise
    except Exception as err:
        log.error(f"Unexpected error in put_json: {err}")
        raise SpotifyAPIError(
            message=str(err),
            endpoint=url
        )


async def put_data(
    session: aiohttp.ClientSession,
    url: str,
    data: str,
    headers: dict = None,
    retry_count: int = 0
) -> dict:
    """
    PUT raw data (like base64 image).
    """
    try:
        rate_event = _get_rate_limit_event()
        await rate_event.wait()
        
        async with session.put(url, data=data, headers=headers) as resp:
            if resp.status in TRANSIENT_STATUSES and retry_count < MAX_RETRIES:
                await _backoff(retry_count, url, resp.status)
                return await put_data(session, url, data, headers, retry_count + 1)

            if resp.status == 429:
                retry_after = int(resp.headers.get('Retry-After', 1))
                log.warning(f"Rate limited on PUT {url}. Waiting {retry_after}s...")
                
                rate_event.clear()
                await asyncio.sleep(retry_after + 1)
                rate_event.set()
                
                if retry_count < MAX_RETRIES:
                    return await put_data(session, url, data, headers, retry_count + 1)
                
                raise SpotifyAPIError(
                    message=f"Rate limit exceeded after {MAX_RETRIES} retries",
                    endpoint=url
                )
            
            if resp.status not in (200, 201, 202):
                text = await resp.text()
                raise SpotifyAPIError(
                    message=f"API error {resp.status}: {text}",
                    endpoint=url
                )
            
            return {"status": "ok"}
                
    except SpotifyAPIError:
        raise
    except Exception as err:
        log.error(f"Error in put_data: {err}")
        raise SpotifyAPIError(
            message=str(err),
            endpoint=url
        )