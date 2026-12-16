import json
import sys
from typing import Annotated
from uuid import UUID

import typer
from rich import print
from rich.console import Console
from rich.highlighter import JSONHighlighter

from lsst.cmservice.models.enums import DEFAULT_NAMESPACE

from .. import arguments
from ..client import fetch_all_pages, http_client
from ..models import TypedContext
from . import formatters

app = typer.Typer()
console = Console()


@app.command(name="list")
def list_(
    ctx: TypedContext,
    *,
    library: Annotated[
        bool, typer.Option("--library", help="List only library (version 0) manifests.")
    ] = False,
    campaign: arguments.CampaignName.Option = None,
) -> None:
    """list all manifests"""
    if library and campaign is not None:
        raise typer.BadParameter("--library and --campaign are mutually exclusive.")

    # Library manifests are exactly those in the default namespace (where they
    # are always version 0), so both filters use the campaign manifests route.
    namespace: UUID | str | None = None
    if library:
        namespace = DEFAULT_NAMESPACE
    elif campaign is not None:
        namespace = ctx.obj.campaign_id

    output_format = formatters.Formatters[ctx.obj.output_format]
    with http_client(ctx) as client:
        try:
            if namespace is not None:
                manifests = fetch_all_pages(client, f"/campaigns/{namespace}/manifests")
                text = json.dumps(manifests)
            else:
                r = client.get("/manifests/")
                r.raise_for_status()
                manifests = r.json()
                text = r.text
        except Exception as e:
            print(e)
            sys.exit(1)

    match output_format:
        case formatters.Formatters.table:
            t = formatters.as_table(manifests)
            Console().print(t)
        case formatters.Formatters.json:
            pretty = JSONHighlighter()
            Console().print(pretty(text))
        case formatters.Formatters.yaml:
            print(text)


@app.command(name="describe")
def describe_manifest(ctx: TypedContext, manifest_id: Annotated[str, typer.Argument(parser=UUID)]) -> None:
    """Describes a manifest by listing its versions"""
    with http_client(ctx) as client:
        try:
            r = client.get(f"/manifests/{manifest_id}")
            r.raise_for_status()
        except Exception as e:
            print(e)
            sys.exit(1)

    match formatters.Formatters[ctx.obj.output_format]:
        case formatters.Formatters.table:
            t = formatters.as_table([r.json()])
            Console().print(t)
            Console().print(r.json()["spec"])
        case formatters.Formatters.json:
            pretty = JSONHighlighter()
            Console().print(pretty(r.text))
        case formatters.Formatters.yaml:
            print(r.text)
