"""Formatter functions for CM Service CLI"""

from collections.abc import Sequence

from rich.table import Table

from ..formatters import (
    Formatters as Formatters,
)
from ..formatters import (
    as_json as as_json,
)
from ..formatters import (
    as_yaml as as_yaml,
)


def schedule_summary(schedule: dict) -> dict:
    """Return the summary of a schedule used by the list command."""
    return {
        "name": schedule["name"],
        "id": schedule["id"],
        "cron": schedule["cron"],
        "enabled": schedule["is_enabled"],
        "external": schedule.get("configuration", {}).get("uri") is not None,
    }


def as_schedule_list_table(o: Sequence[dict]) -> Table:
    """Return a table of schedule summaries."""
    table = Table(title="CM Schedules")
    table.add_column("Name")
    table.add_column("ID")
    table.add_column("Cron")
    table.add_column("Enabled", justify="center")
    table.add_column("External", justify="center")

    for row in o:
        table.add_row(
            row["name"],
            row["id"],
            row["cron"],
            "✓" if row["enabled"] else "",
            "✓" if row["external"] else "",
        )
    return table


def as_table(o: Sequence) -> Table:
    table = Table(title="CM Schedule")
    table.add_column("Name")
    table.add_column("URL")
    table.add_column("Created At")

    for row in o:
        table.add_row(
            row["name"],
            row["self"],
            row["date"],
        )
    return table
