"""Read the same saved plan for archive inspection and isolated simulations."""

import asyncio

from aiohttp import web


async def read_archived_plan(repository, plan_id):
    """Distinguish a missing plan from an unreadable archive."""
    try:
        plan = await asyncio.to_thread(repository.get_plan, plan_id)
    except (OSError, ValueError):
        raise web.HTTPServiceUnavailable(text="Plan archive unavailable or invalid") from None
    if plan is None:
        raise web.HTTPNotFound(text="Archived plan not found")
    return plan
