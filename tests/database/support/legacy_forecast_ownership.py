"""Represent forecast ownership as it was stored before schema 6."""

from sqlalchemy import inspect

from open_energy_planner.storage.adapters.forecast_ownership import block_ownership
from open_energy_planner.storage.adapters.lifecycle.schema import (
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCK_SET_TABLES,
    META,
)


def use_legacy_forecast_ownership(connection, version):
    """Expand fixture ownership and remove the current tables before opening an old archive."""
    if inspect(connection).has_table(FORECAST_BLOCK_LINKS.name):
        return
    FORECAST_BLOCK_LINKS.create(connection)
    connection.execute(
        FORECAST_BLOCK_LINKS.insert().from_select(("document_id", "block_id"), block_ownership())
    )
    for table in reversed(FORECAST_BLOCK_SET_TABLES):
        table.drop(connection)
    connection.execute(META.update().where(META.c.id == 1).values(version=version))
