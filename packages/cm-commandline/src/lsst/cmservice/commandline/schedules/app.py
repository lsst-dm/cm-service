import sys
from pathlib import Path
from textwrap import dedent
from time import sleep
from typing import Annotated
from uuid import uuid4

import typer
from httpx2 import HTTPStatusError, codes
from pydantic_extra_types.cron import CronStr
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .. import arguments
from ..client import http_client
from ..models import TypedContext
from . import arguments as schedule_arguments
from . import formatters
from . import lib as schedule_lib

app = typer.Typer()
console = Console()


@app.command(name="list")
def list_schedules(
    ctx: TypedContext,
) -> None:
    """List current schedules."""
    page_size = 100
    schedules: list[dict] = []
    with http_client(ctx) as client:
        offset = 0
        while True:
            try:
                r = client.get("/schedules/", params={"limit": page_size, "offset": offset})
                r.raise_for_status()
            except HTTPStatusError as e:
                console.print(e)
                console.print(e.response.text)
                sys.exit(1)
            page: list[dict] = r.json()
            schedules.extend(page)
            if len(page) < page_size:
                break
            offset += page_size

    summaries = [formatters.schedule_summary(s) for s in schedules]

    match formatters.Formatters[ctx.obj.output_format]:
        case formatters.Formatters.table:
            console.print(formatters.as_schedule_list_table(summaries))
        case formatters.Formatters.json:
            formatters.as_json(summaries)


@app.command(name="create")
def create_schedule(
    ctx: TypedContext,
    *,
    schedule_name: Annotated[str, typer.Argument()],
    cron: schedule_arguments.cron,
    auto_start: Annotated[bool, typer.Option(help="flag scheduled campaigns as running")] = False,
    name_format: Annotated[
        str, typer.Option(help="format string (strftime) used as campaign name prefix")
    ] = "%Y%m%d",
) -> None:
    """Create an empty schedule."""
    raise NotImplementedError


@app.command(name="load")
def load_schedule(
    ctx: TypedContext,
    *,
    filename: Annotated[Path, typer.Argument(file_okay=True, dir_okay=False, exists=True)],
    schedule_name: Annotated[
        str, typer.Argument(help="A schedule name to use instead of any name specified in the file.")
    ] = "",
) -> None:
    """Loads a schedule and its components from a YAML file."""
    manifest_list: list[dict] = schedule_lib.read_schedule_from_file(filename)
    to_load: dict[str, dict] = {}
    schedule = schedule_lib.create_schedule(spec=None)

    # Apply the imported manifests in campaign -> * -> edge order
    for manifest in sorted(
        manifest_list,
        key=lambda m: (m["kind"] == "campaign", m["kind"] != "edge"),
        reverse=True,
    ):
        match manifest["kind"]:
            case "campaign":
                campaign_name: str = manifest["metadata"]["name"]
                if not schedule_name:
                    schedule_name = f"schedule-{campaign_name}-{uuid4().hex[0:8]}"
                to_load[campaign_name] = manifest
            case "node":
                # Add the imported node to the model's spec and the
                # canvas nodes
                manifest["metadata"].pop("namespace", None)
                node_id = f"{manifest['metadata']['name']}.1"
                to_load[node_id] = manifest
            case "schedule":
                spec = dict(manifest["spec"])
                if (cron := spec.pop("cron", None)) is not None:
                    try:
                        schedule.cron = CronStr(cron)
                    except ValueError as e:
                        console.print(f"Invalid schedule cron {cron!r}: {e}")
                        raise typer.Exit(1) from e
                schedule.configuration = spec
            case _:
                manifest["metadata"].pop("namespace", None)
                manifest["metadata"].pop("kind", None)
                if (manifest_id := manifest["metadata"].pop("id", None)) is None:
                    manifest_id = str(uuid4())
                to_load[manifest_id] = manifest

    schedule.name = schedule_name
    schedule = schedule_lib.apply_templates_to_schedule(schedule, to_load)
    # API POST new schedule
    if not (save_result := schedule_lib.post_new_schedule(ctx, schedule)):
        console.print(
            "A problem occurred saving the new schedule. Try again or use export to save an offline copy."
        )
        return None

    headers_dict = dict(save_result.headers)
    headers_dict["name"] = schedule.name
    match formatters.Formatters[ctx.obj.output_format]:
        case formatters.Formatters.table:
            t = formatters.as_table([headers_dict])
            console.print(t)
        case formatters.Formatters.json:
            formatters.as_json(headers_dict)


@app.command(name="oneshot")
def oneshot_schedule(
    ctx: TypedContext,
    schedule: arguments.schedule_id,
    expressions: schedule_arguments.expressions = None,
    idempotency_key: schedule_arguments.idempotency_key = None,
) -> None:
    """One-shot a schedule that is not presently enabled.

    Template values may be overridden or added for this oneshot only. If
    the idempotency key has already been used for the schedule, the campaign
    previously created with the key is reported instead of a new campaign.
    """
    request_kwargs: dict = {}
    if expressions:
        request_kwargs["json"] = {"expressions": schedule_arguments.parse_expressions(expressions)}
    if idempotency_key is not None:
        request_kwargs["headers"] = {"Idempotency-Key": idempotency_key}

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        transient=True,
        console=console,
    ) as progress:
        progress.add_task("[cyan]Starting...", total=None)
        prev_c_url: str | None = None
        new_c_url: str | None = None
        s_url: str | None = None
        duplicate = False

        with http_client(ctx) as client:
            # Get the last campaign url for the schedule or leave it as none
            # if there is no such header
            try:
                r = client.head(f"/schedules/{schedule}")
                s_url = r.headers["Self"]
                r.raise_for_status()
                prev_c_url = r.headers["Last-Campaign"]
            except HTTPStatusError as e:
                console.print(e)
                sys.exit(1)
            except KeyError:
                pass

            try:
                r = client.post(f"/schedules/{schedule}/oneshot", **request_kwargs)
                r.raise_for_status()
            except HTTPStatusError as e:
                # A conflict with a location refers to the campaign previously
                # created with the same idempotency key
                if e.response.status_code == codes.CONFLICT and "Location" in e.response.headers:
                    new_c_url = e.response.headers["Location"]
                    duplicate = True
                else:
                    console.print(e)
                    sys.exit(1)

            # Wait until `timeout` for the schedule to provide a new campaign
            # and for that campaign to not be 404
            timeout = 10.0
            elapsed = 0.0
            while not duplicate and elapsed < timeout:
                try:
                    r = client.head(f"/schedules/{schedule}")
                    r.raise_for_status()
                    new_c_url = r.headers["Last-Campaign"]
                    if new_c_url == prev_c_url:
                        raise ValueError
                except KeyError, ValueError:
                    sleep(1.0)
                    elapsed += 1.0
                    continue
                try:
                    r = client.head(new_c_url)
                    r.raise_for_status()
                except HTTPStatusError as e:
                    if e.response.status_code == codes.NOT_FOUND:
                        sleep(1.0)
                        elapsed += 1.0
                        continue
                break

    result_dict = {
        "schedule": s_url,
        "previous_campaign_url": prev_c_url,
        "new_campaign_url": new_c_url,
    }
    if elapsed >= timeout:
        console.print(Text("Oneshot Schedule timed out"))
        raise TimeoutError

    match formatters.Formatters[ctx.obj.output_format]:
        case formatters.Formatters.table:
            table = Table(title="CM Schedule Oneshot")
            table.add_column("Name")
            table.add_column("URL")
            for k, v in result_dict.items():
                table.add_row(k, v)
            console.print(table)
        case formatters.Formatters.json:
            formatters.as_json(result_dict)


@app.command(name="refresh")
def refresh_schedule(
    ctx: TypedContext,
    schedule: arguments.schedule_id,
) -> None:
    """Refresh a schedule from its external resource without creating a
    campaign.

    If the resource has a schedule manifest, the manifest replaces the
    schedule's configuration and cron. Nothing changes for a schedule without
    an external resource, or one whose resource has no schedule manifest.
    """
    with http_client(ctx) as client:
        try:
            r = client.post(f"/schedules/{schedule}/refresh")
            r.raise_for_status()
        except HTTPStatusError as e:
            console.print(e)
            console.print(e.response.text)
            sys.exit(1)

    changes: dict[str, dict] = r.json()["changes"] if r.status_code == codes.OK else {}
    result_dict = {"schedule": r.headers.get("Self"), "changes": changes}

    match formatters.Formatters[ctx.obj.output_format]:
        case formatters.Formatters.table:
            if not changes:
                console.print(Text("The schedule is unchanged"))
                return None
            table = Table(title="CM Schedule Refresh")
            table.add_column("Field")
            table.add_column("From")
            table.add_column("To")
            for name, change in changes.items():
                table.add_row(name, repr(change["from"]), repr(change["to"]))
            console.print(table)
        case formatters.Formatters.json:
            formatters.as_json(result_dict)


@app.command(name="audit")
def audit_schedule(
    ctx: TypedContext,
    schedule: arguments.schedule_id,
) -> None:
    """Return an audit of changes to templates belonging to schedule."""

    with http_client(ctx) as client:
        try:
            r = client.get("/audit/", params={"object_type": "template", "context.schedule": schedule})
            r.raise_for_status()
            audit: list[dict] = r.json()
        except HTTPStatusError as e:
            console.print(e.response.status_code)
            console.print(e.response.text)
            sys.exit(1)

    if not audit:
        console.print(Panel("[red]No audit logs available for requested schedule[/red]"))
        return None

    for entry in audit:
        console.print(
            Panel(
                dedent(f"""\
            [green]Manifest Template [dark_orange]{entry["object_name"]}[/dark_orange][/green]
            [green]Modified By[/green] [dark_orange]{entry["actor"]}[/dark_orange]
            [green]At[/green] [dark_orange]{entry["created_at"]}[/dark_orange]""")
            )
        )
        syntax = Syntax(entry["context"]["diff"], lexer="diff")
        console.print(syntax)
