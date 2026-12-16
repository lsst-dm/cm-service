from typing import Annotated, Literal
from uuid import UUID, uuid5

import typer

from lsst.cmservice.models.lib.parsers import as_snake_case

from .models import TypedContext
from .settings import settings


def preprocess_campaign_name(ctx: TypedContext, campaign: str | None) -> str | None:
    """Preprocesses a campaign NAME by translating it to a campaign ID and
    storing the result in the application context
    """
    if campaign is None:
        return campaign
    try:
        campaign_id = UUID(campaign)
        ctx.obj.campaign_name = str(campaign_id)
        ctx.obj.campaign_id = str(campaign_id)
        sanitized_campaign_name = campaign
    except ValueError:
        sanitized_campaign_name = as_snake_case(campaign)
        ctx.obj.campaign_name = sanitized_campaign_name
        ctx.obj.campaign_id = str(uuid5(settings.default_namespace, sanitized_campaign_name))
    return sanitized_campaign_name


class CampaignName:
    """An argument representing a campaign name that may be used by multiple
    commands.

    `Required` and `Optional` are positional arguments that fall back to the
    ``CM_CAMPAIGN`` environment variable. `Option` is a ``--campaign`` option
    that does not, for commands where an inherited campaign would silently
    narrow the command's scope.
    """

    _help = "A campaign name that is coerced into a UUID, or a UUID"
    Required = Annotated[
        str, typer.Argument(envvar="CM_CAMPAIGN", callback=preprocess_campaign_name, help=_help)
    ]
    Optional = Annotated[
        str | None, typer.Argument(envvar="CM_CAMPAIGN", callback=preprocess_campaign_name, help=_help)
    ]
    Option = Annotated[str | None, typer.Option(callback=preprocess_campaign_name, help=_help)]


campaign_status = Annotated[
    Literal["paused", "rejected", "accepted", "failed"], typer.Argument(help="Campaign status name")
]


node_id = Annotated[str, typer.Argument(help="An id for a node, as a UUID value.")]

schedule_id = Annotated[str, typer.Argument(help="An id for a schedule, as a UUID value.")]

label_name = Annotated[str, typer.Argument(help="A notification label name")]
