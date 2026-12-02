from collections import ChainMap
from collections.abc import Generator, Mapping, Sequence
from copy import deepcopy
from itertools import chain
from typing import Any, assert_never, cast
from uuid import UUID, uuid5

from anyio import Path
from sqlmodel import select
from transitions import EventData

from lsst.cmservice.models.db.campaigns import Edge, Node
from lsst.cmservice.models.enums import ManifestKind, StatusEnum
from lsst.cmservice.models.lib.graph import (
    append_node_to_graph,
    delete_node_from_graph,
    find_endpoints_in_directed_graph,
    graph_from_edge_list_v2,
    insert_node_to_graph,
    subgraph_between_nodes,
    topographical_sorted_collections,
)
from lsst.cmservice.models.lib.timestamp import element_time
from lsst.cmservice.models.manifests.artifact import ArtifactManifest
from lsst.cmservice.models.manifests.bps import BpsManifest
from lsst.cmservice.models.manifests.butler import ButlerCollectionsSpec, ButlerManifest
from lsst.cmservice.models.manifests.facility import FacilityManifest
from lsst.cmservice.models.manifests.lsst import LsstManifest
from lsst.cmservice.models.manifests.wms import WmsManifest

from ...common.errors import CMNoSuchManifestError, CMRejectionError
from ...common.flags import Features
from ...common.logging import LOGGER
from ...common.splitter import Splitter, SplitterEnum, SplitterMapping
from ...config import config
from ..lib import ordinal_group_nonce
from .meta import NodeMachine
from .mixin import FilesystemActionMixin, HTCondorLaunchMixin, NodeMixIn

logger = LOGGER.bind(module=__name__)


class StepMachine(NodeMachine, NodeMixIn, FilesystemActionMixin, HTCondorLaunchMixin):
    """Specific state model for a Node of kind GroupedStep.

    At each transition, the Machine will take some action to evolve the
    Campaign graph.

    - prepare
        - create directory at artifact path
        - create new StepCollect Node in graph
        - determine number of groups and group membership
        - create new StepGroup Nodes in graph
    - start
        - create input collection for the step in Butler
    - finish
        - (condition) campaign graph is valid
    - unprepare (rollback)
        - all dynamic nodes removed from the graph. Graph is reset to its state
          before prepare was triggered.

    Failure modes may include
        - Butler errors (can't query for group membership)
        - Bad inputs (group membership rules don't make sense)
        - WMS errors (can't schedule butler commands for collection management)
        - Invalid graph after trigger

    Attributes
    ----------
    anchor_group : UUID
        As groups are created, the first one is cached as an "anchor group"
        for subsequent groups to parallelize with.

    collect_group : UUID
        A collect step is created as the exit node for a Step's sub-graph
        network of groups.
    """

    __kind__ = [ManifestKind.step]
    anchor_group: UUID | None
    collect_group: UUID | None

    def register_callbacks(self) -> None:
        self.machine.before_prepare("do_prepare")
        self.machine.before_start("do_start")
        self.machine.before_unprepare("do_unprepare")
        self.machine.before_finish("do_finish")
        self.machine.before_reset("do_reset")
        self.machine.before_retry("do_retry")

    def post_init(self) -> None:
        self.templates = {
            ("wms_submit_sh.j2", f"{self.db_model.name}.sh"),
        }
        self.anchor_group: UUID | None = None
        self.collect_group: UUID | None = None
        self.artifact_templates: dict[str, str] = {}
        self.artifact_resources: dict[str, str] = {}

    async def get_predicates(self) -> tuple[str, ...]:
        """Determines the collection of data query predicates relevant to the
        group by joining the Campaign's predicates (as known from the Butler
        Library manifest) and the Step's predicates.

        Note
        ----
        The predicates may be placed in either a top-level "predicates" key in
        the Node config, or nested in a "butler.predicates" key.
        """
        step_predicates: list[str] = self.db_model.configuration.get("predicates", [])
        step_predicates.extend(self.db_model.configuration.get("butler", {}).get("predicates", []))

        return tuple(chain(self.butler.spec.predicates, step_predicates))

    async def get_splitter(self) -> Splitter:
        """Generates group-predicates according to the Node grouping rules."""
        splitter_config: dict = {**self.db_model.configuration.get("groups", {})}
        split_by = splitter_config.get("split_by", "null")

        match splitter := SplitterEnum(split_by):
            case SplitterEnum.NULL:
                splitter_type = SplitterMapping[SplitterEnum.NULL.value]
            case SplitterEnum.VALUES:
                splitter_type = SplitterMapping[SplitterEnum.VALUES.value]
            case SplitterEnum.QUERY:
                splitter_type = SplitterMapping[SplitterEnum.QUERY.value]
                splitter_config["butler_label"] = self.butler.spec.repo
                splitter_config["predicates"] = self.butler.spec.predicates
                if self.butler.spec.collections.step_input is not None:
                    splitter_config["collections"] = [self.butler.spec.collections.step_input]
                else:
                    splitter_config["collections"] = self.butler.spec.collections.campaign_input
            case _:
                assert_never(splitter)
        return splitter_type(**splitter_config)

    async def make_group(self, with_predicates: Sequence[str], with_nonce: Generator | None) -> None:
        """Creates a Group Node in the campaign graph adjacent to self.

        Parameters
        ----------
        with_nonce : ``Generator`` | ``None``
            An optional ``Generator`` that may provide a unique one-time value
            to use while naming the new group. Defaults to a portion of the
            group's id.

        with_predicates : ``Sequence`` [``str``]
            An immutable sequence, e.g., a tuple, of string predicates to
            assign to this group's predicate attribute, all of which will be
            "AND"ed together to construct the group's data query.
        """
        logger.info("Creating step-group node", query=with_predicates)

        # The group ID can be effectively deterministic with a uuid in the
        # parent step's namespace using the group's predicates as its most
        # identifiable attribute.
        group_id = uuid5(self.db_model.id, hash(with_predicates).to_bytes(8, signed=True))

        # The group's name isn't very interesting or important, so we make sure
        # it's identifiably a group member of its parent step
        if with_nonce is None:
            group_nonce = group_id.hex[:8]
        else:
            group_nonce = next(with_nonce)

        group_name = f"{self.db_model.name}_group_{group_nonce}"

        # FIXME this might not be the first attempt at group-splitting, so do
        #       not assume version 1
        # TODO define "tries" for this transition.
        group_version = 1
        group_status = StatusEnum.waiting

        group_butler = self.butler.spec.model_copy(
            update={
                "predicates": with_predicates,
                "collections": self.butler.spec.collections.model_copy(
                    update={
                        **self.derived_step_collections(),
                        "group_output": (
                            f"{self.butler.spec.collections.campaign_public_output}/{self.db_model.name}/{group_nonce}"
                        ),
                        "run": (
                            f"{self.butler.spec.collections.campaign_public_output}/"
                            f"{self.db_model.name}/"
                            f"{group_nonce}/"
                            f"version_{group_version}"
                        ),
                    },
                ),
            },
        )
        # For each campaign manifest, the Step Node's own manifest, if any, is
        # applied to create a flattened manifest to apply to the group's spec.
        # The version of the campaign manifest used to create this flattened
        # view is added to the group's metadata dictionary.
        # TODO since every group gets the same configuration spec, this should
        # be done once per step instead of once per group. This is not true
        # for the butler collections (above)
        # FIXME this mixing of model attribute access with dict key access is
        # not great

        # The group LSST config starts with the incoming manifest combined with
        # any step-specific configuration, without mutating either source
        group_lsst: dict[str, Any] = self.lsst.spec.model_dump(
            exclude_none=True, exclude={"custom_group_payload"}
        ) | self.db_model.configuration.get("lsst", {})
        # The group's custom payload is based on the incoming manifest extended
        # by the step-specific configuration, again without mutating either
        group_lsst["custom_payload"] = self.lsst.spec.custom_group_payload + group_lsst.pop(
            "custom_group_payload", []
        )

        group_configuration = {
            "butler": group_butler.model_dump(exclude_none=True),
            "bps": self.bps.spec.model_dump(exclude_none=True) | self.db_model.configuration.get("bps", {}),
            "lsst": group_lsst,
            "site": self.site.spec.model_dump(exclude_none=True)
            | self.db_model.configuration.get("site", {}),
            "wms": self.wms.spec.model_dump(exclude_none=True) | self.db_model.configuration.get("wms", {}),
        }
        # The step applies its own selectors to the group
        # TODO the step should apply some intelligence to mutate the selectors
        # for the group in response to some undefined logic.
        ...

        # TODO the "manifests" dictionary should demonstrate why the manifest
        # has been used, e.g., by default or by selection, etc.
        group_metadata = {
            "crtime": element_time(),
            "step": str(self.db_model.id),
            "artifact_path": str(self.artifact_path),
            "manifests": {
                "butler": self.butler.metadata_.version,
                "bps": self.bps.metadata_.version,
                "lsst": self.lsst.metadata_.version,
                "site": self.site.metadata_.version,
                "wms": self.wms.metadata_.version,
            },
            "selectors": self.db_model.metadata_.get("selectors", {}),
        }
        group = Node(
            id=group_id,
            name=group_name,
            namespace=self.db_model.namespace,
            version=group_version,
            kind=ManifestKind.group,
            status=group_status,
            metadata_=group_metadata,
            configuration=group_configuration,
        )

        # add new group to session
        self.session.add(group)
        # add new group to graph via append, in parallel with the anchor group
        # or via insert as the anchor group
        if self.anchor_group is not None:
            await append_node_to_graph(
                node_0=self.anchor_group,
                node_1=group_id,
                namespace=self.db_model.namespace,
                session=self.session,
                commit=False,
            )
        else:
            self.anchor_group = group_id
            await insert_node_to_graph(
                node_0=self.db_model.id,
                node_1=group_id,
                namespace=self.db_model.namespace,
                session=self.session,
                commit=False,
            )

    async def make_collect_step(self) -> None:
        """Creates a Collect-Groups Node in the campaign graph adjacent to
        each Step-Group.
        """
        collect_name = f"{self.db_model.name}_collect_groups"

        step_collections = ButlerCollectionsSpec.model_validate(
            self.db_model.configuration.get("butler", {}).get("collections", {})
        ).model_dump(exclude_unset=True)

        collect_butler = self.butler.spec.model_copy(
            update={
                "collections": self.butler.spec.collections.model_copy(
                    update={
                        **step_collections,
                        **self.derived_step_collections(),
                    },
                ),
            },
        )

        collect_configuration: dict[str, dict] = {
            "butler": collect_butler.model_dump(),
            "lsst": {},
            "facility": {},
            "wms": {},
        }
        collect_metadata = {
            "crtime": element_time(),
            "step": str(self.db_model.id),
            "artifact_path": str(self.artifact_path),
        }
        collect = Node(
            name=collect_name,
            namespace=self.db_model.namespace,
            id=uuid5(self.db_model.id, f"{collect_name}.1"),
            version=1,
            kind=ManifestKind.collect_groups,
            status=StatusEnum.waiting,
            metadata_=collect_metadata,
            configuration=collect_configuration,
        )
        self.session.add(collect)

        # add collect step to graph via insert
        await insert_node_to_graph(
            node_0=self.db_model.id,
            node_1=collect.id,
            namespace=self.db_model.namespace,
            session=self.session,
            commit=False,
        )
        self.collect_group = collect.id

    async def butler_prepare(self, event: EventData) -> None:
        """Prepares a Butler operation for the step to execute during its
        running phase.

        A Step constructs an "input collection" that each of its groups will
        use in their BPS Workflow. This collection is a chained collection of
        all previous Step outputs together with the Campaign input collect-
        ion(s).

        The runtime configuration chain for the Node is updated with a dynamic
        Butler manifest.
        """

        # A subgraph view of the Campaign from the Start to the Current Step
        # provides the set of Step Output collections we need to include in our
        # Step Input collection.
        s = select(Edge).where(Edge.namespace == self.db_model.namespace)
        edges = (await self.session.exec(s)).all()
        graph = await graph_from_edge_list_v2(edges, self.session)
        source, _ = find_endpoints_in_directed_graph(graph)
        step_subgraph = subgraph_between_nodes(graph, source, self.db_model.id)

        # find all output collections for accepted "collect" steps in the
        # subgraph and add them to the set of intermediate collections to be
        # used in the step_input collection used by each group.
        intermediate_collections: list[str] = []
        for _, data in cast(Mapping[Any, Node], step_subgraph.nodes.data(data="model")):
            data = cast(Node, data)
            if data.kind is ManifestKind.collect_groups and data.status is StatusEnum.accepted:
                step_config = data.configuration
                step_output = step_config.get("butler", {}).get("collections", {}).get("step_output")
                if step_output is None:
                    raise RuntimeError("Predecessor collect step has no output collection")
                intermediate_collections.append(step_output)

        # TODO Campaigns could have different collection loadouts, so there
        # could be different collections chained in here, depending on whether
        # the campaign uses the TAGGED, CHAIN_ONLY, or NONE collection option.
        self.command_templates = [
            (
                "{{butler.exe_bin}} collection-chain {{butler.repo}} {{butler.collections.step_input}}"
                "{% for collection in butler.collections.intermediates %} {{collection}}{% endfor %} "
                "{{ butler.collections.chained_input }}"
            )
        ]
        # Prepare a Butler runtime config to add to the Node's config chain,
        # which includes additional collection information beyond what's spec-
        # ified in the Node's reference Butler manifest.
        butler_config: dict[str, Any] = {}
        butler_config["exe_bin"] = (
            "true" if Features.MOCK_BUTLER in config.features.enabled else config.butler.butler_bin
        )
        butler_config["collections"] = self.butler.spec.collections.model_copy(
            update={
                **self.derived_campaign_collections(),
                "intermediates": intermediate_collections,
                "step_input": self.derived_step_collections()["step_input"],
            }
        )

        self.configuration_chain["butler"] = self.configuration_chain["butler"].new_child(butler_config)

    async def do_prepare(self, event: EventData) -> None:
        """Create new nodes for each of the step groups.

        Definition of group loadout is determined by a "groups" key in the
        node's configuration. If the "groups" key is ``null`` then no group-
        splitting occurs, but the Node still spawns a single nominal group.

        The result of group splitting is the generation of new predicates to
        include in the Node's "base_query".

        The full specification of a Node's grouping configuration is defined
        in the ``StepSpec`` model. A simplified version follows.

        ```
        predicates: list[str]
        groups:
          split_by: Literal["values", "query"]
          field: str
          values: List[] (only if split_by == values)
          dataset: str (only if split_by == query)
          min_groups: int
          max_size: int
        ```
        """

        # Assemble the core configuration manifests from the campaign or
        # library namespaces, which will be "baked into" the group's
        # configuration.
        # TODO manifest selection may differ per-group, so we need to be able
        # to manipulate the selectors as we build the group.
        self.butler = await self.select_manifest(ManifestKind.butler, ButlerManifest)
        self.lsst = await self.select_manifest(ManifestKind.lsst, LsstManifest)
        self.bps = await self.select_manifest(ManifestKind.bps, BpsManifest)
        self.wms = await self.select_manifest(ManifestKind.wms, WmsManifest)
        self.site = await self.select_manifest(ManifestKind.site, FacilityManifest)

        try:
            artifact_manifest = await self.select_manifest(ManifestKind.artifact, ArtifactManifest)
            self.artifact_templates |= artifact_manifest.spec.artifacts
            self.artifact_resources |= artifact_manifest.spec.resources
        except CMNoSuchManifestError:
            # this is not a fatal error
            pass
        finally:
            self.artifact_templates |= self.db_model.configuration.get("artifact", {}).get("artifacts", {})
            self.artifact_resources |= self.db_model.configuration.get("artifact", {}).get("resources", {})

        if self.templates is None:
            self.templates = set()
        for template in self.artifact_templates:
            self.templates.add((template, template))

        predicates = await self.get_predicates()
        splitter = await self.get_splitter()

        if self.db_model.configuration.get("group_nonce", "ordinal") == "ordinal":
            nonce = ordinal_group_nonce()
        else:
            nonce = None

        # Call Prepare methods associated with mixins
        # TODO this should follow an event-dispatch or observer pattern
        await self.action_prepare(event)
        await self.butler_prepare(event)
        await self.launch_prepare(event)

        await self.make_collect_step()

        async for predicate in splitter.split():
            await self.make_group(with_predicates=(predicates + (predicate,)), with_nonce=nonce)

        await self.session.commit()

        # TODO separate before/after trigger events
        await self.render_action_templates(event)

    async def do_unprepare(self, event: EventData) -> None:
        """Unprepare removes step groups from the graph."""
        # FIXME this method is not idempotent, and incomplete or repeated runs
        # end up raising sqlalchemy exceptions
        # If there is an anchor group known to the machine, remove each node
        # parallel to it.
        if self.anchor_group is not None:
            anchor_node = await self.session.get_one(Node, ident=self.anchor_group, with_for_update=True)
            group_nodes_s = (
                select(Edge.target)
                .with_for_update()
                .where(Edge.source == self.db_model.id)
                .where(Edge.target != anchor_node.id)
            )
            group_nodes = (await self.session.exec(group_nodes_s)).all()

            # TODO: Nodes should not be deleted unless they have been edited.
            for group in group_nodes:
                await delete_node_from_graph(
                    node_0=group,
                    namespace=self.db_model.namespace,
                    session=self.session,
                    heal=False,
                    keep_node=False,
                )

            # Remove the anchor group itself
            await delete_node_from_graph(
                node_0=anchor_node.id,
                namespace=self.db_model.namespace,
                session=self.session,
                heal=True,
                keep_node=False,
            )

        # Remove the collect_groups_node
        collect_group = None
        if self.collect_group is not None:
            collect_group = await self.session.get(Node, ident=self.collect_group, with_for_update=True)

        if collect_group is not None:
            await delete_node_from_graph(
                node_0=collect_group.id,
                namespace=self.db_model.namespace,
                session=self.session,
                heal=True,
                keep_node=False,
            )

        await self.session.commit()
        self.collect_group = None
        self.anchor_group = None

        if self.activity_log_entry is not None:
            self.activity_log_entry.detail["message"] = (
                f"{self.db_model.name} was rolled back via '{event.event.name}'"
            )

    async def do_finish(self, event: EventData) -> None:
        """Finish should assert as a condition that the step's butler
        collections exist and that the campaign graph is valid.
        """
        ...

    async def do_reset(self, event: EventData) -> None:
        """Transition method between "failed" and "waiting"."""
        # trigger retry to transition to ready
        await self.do_retry(event)
        # trigger unprepare to transition to waiting
        await self.do_unprepare(event)

    async def do_retry(self, event: EventData) -> None:
        """Transition method between "failed" and "ready"."""
        # Remove the WMS logs and launcher metadata of the previous attempt;
        # the HTCondor event log is appended to by each submission, and the
        # previous attempt's termination event would otherwise be read as the
        # result of the next attempt.
        _configuration_chain: ChainMap = getattr(self, "configuration_chain", ChainMap())
        if (
            wms_event_log := _configuration_chain.get("wms", ChainMap()).get("wms_event_log_path")
        ) is not None:
            await Path(wms_event_log).unlink(missing_ok=True)

        if (
            wms_output_log := _configuration_chain.get("wms", ChainMap()).get("wms_output_log_path")
        ) is not None:
            await Path(wms_output_log).unlink(missing_ok=True)

        new_metadata = deepcopy(self.db_model.metadata_)
        new_metadata.pop("launcher", None)
        self.db_model.metadata_ = new_metadata


class StepCollectMachine(NodeMachine, FilesystemActionMixin, HTCondorLaunchMixin):
    """Specific state model for a Node of kind StepCollect.

    At each transition:

    - prepare
        - determine Group Nodes immediately antecedent to Self
        - construct list of Group "output" collections to chain together

    - start
        - create step output chained butler collection
        - (condition) ancestor output collections exist in butler?
        - add each ancestor output collection to step output chain

    - finish
        - (condition) all ancestor output collections in chain

    Attributes
    ----------
    collections : list[str]
        A list of Butler collection names. Specifically, this is the set of
        all predeccesor output collections generated in the Step's
        subnetwork of group Nodes. This attribute is populated by the "prepare"
        trigger.
    """

    __kind__ = [ManifestKind.collect_groups]
    collections: list[str]

    def register_callbacks(self) -> None:
        self.machine.before_prepare("do_prepare")
        self.machine.before_unprepare("do_unprepare")
        self.machine.before_start("do_start")
        self.machine.before_retry("do_retry")
        self.machine.before_reset("do_reset")

    def post_init(self) -> None:
        self.templates = {
            ("wms_submit_sh.j2", f"{self.db_model.name}.sh"),
        }

    async def do_prepare(self, event: EventData) -> None:
        """Determine the set of group run collections to chain together for
        the step's output collection.

        One way to do this is to look at the Group nodes who are immediate
        predeccesors to this node in the graph (e.g., by looking at the Edges
        table). This approach may be naive because other Nodes could be
        arbitrarily inserted into the graph between the group and collect nodes
        such as a breakpoint. In this case, the Breakpoint node would cause
        the simple look-back query to be incomplete.

        The role of the collect step in a graph is to be the definite exit node
        from a step's subgraph of groups. This means that for any given
        collect node, there will be one and only one step node in its reverse
        path, so if we walk the graph backward from this node along any edge,
        we will reach the same step node along any of those paths. Likewise,
        any path by which the collect node is reachable from that step node may
        traverse one or more groups that belong to that step and no other step.

        When a Step node prepares its initial subgraph, it stamps its own ID on
        each new node, so the Collect step already has a reference to its Step
        parent in the graph.
        """

        # construct a subgraph where the source is the originating step and the
        # sink is the current collect node. This subgraph describes the network
        # of this step and its groups
        parent_step = self.db_model.metadata_.get("step")
        if parent_step is None:
            raise RuntimeError("Collect node has no ancestor step node")
        s = select(Edge).where(Edge.namespace == self.db_model.namespace)
        edges = (await self.session.exec(s)).all()
        graph = await graph_from_edge_list_v2(edges, self.session)
        subgraph = subgraph_between_nodes(graph, UUID(parent_step), self.db_model.id)

        # For every node in the sorted subgraph of kind group, find its run
        # collection in "reverse" order, putting the run collections "closest"
        # to the collect first.
        self.collections = topographical_sorted_collections(subgraph, reverse=True)

        # If no collections are available, the collect step cannot continue and
        # will reject itself. This may be because every group in the subgraph
        # has been rejected.
        if not self.collections:
            raise CMRejectionError("No RUN collections available to collect")

        # perform specific preparations
        await self.action_prepare(event)
        await self.launch_prepare(event)
        await self.butler_prepare(event)

        # Render executable artifacts
        await self.render_action_templates(event)

    async def butler_prepare(self, event: EventData) -> None:
        """Sets the command template and runtime configuration in preparation
        for Butler operations.
        """
        self.command_templates = [
            # The "private" chain of step-group run collections
            (
                "{{butler.exe_bin}} collection-chain {{butler.repo}} --mode={{butler.mode}} "
                "{{butler.collections.step_output}}"
                "{% for collection in butler.group_run_collections %} {{collection}}{% endfor %} "
            ),
            # The "public" chain of step-group run collections along with input
            (
                "{{butler.exe_bin}} collection-chain {{butler.repo}} --mode={{butler.mode}} "
                "{{butler.collections.step_public_output}} "
                "{{butler.collections.step_output}} {{butler.collections.step_input}}"
            ),
        ]

        # DM-56889 Arbitrary collection chain prepend
        # FIXME should this optional operation be allowed to Fail the node?
        if self.configuration_chain["butler"]["collections"].get("prepend_runs_to") is not None:
            self.command_templates.append(
                "{{butler.exe_bin}} collection-chain {{butler.repo}} --mode=prepend "
                "{{butler.collections.prepend_runs_to}} "
                "{% for collection in butler.group_run_collections %} {{collection}}{% endfor %} "
            )

        # Prepare a Butler runtime config to add to the Node's config chain
        butler_config: dict[str, Any] = {}
        butler_config["exe_bin"] = (
            "true" if Features.MOCK_BUTLER in config.features.enabled else config.butler.butler_bin
        )
        butler_config["mode"] = "redefine"
        # FIXME this should follow the same grammar as other butler runtime
        # configs used in other nodes, but it doesn't really matter as long
        # as the variable is found at render time.
        butler_config["group_run_collections"] = self.collections

        self.configuration_chain["butler"] = self.configuration_chain["butler"].new_child(butler_config)
        # Apply the run collection list to the node's metadata
        new_metadata = deepcopy(self.db_model.metadata_)
        new_metadata["run_collections"] = self.collections
        new_metadata["chained_collections"] = self.configuration_chain["butler"]["collections"]["step_output"]
        self.db_model.metadata_ = new_metadata

    async def do_unprepare(self, event: EventData) -> None:
        """Callback rolls the node back to a "waiting" state so the config
        and artifacts may be re-rendered.
        """
        # Remove the run collection list from the node's metadata
        new_metadata = deepcopy(self.db_model.metadata_)
        new_metadata.pop("run_collections", None)
        new_metadata.pop("chained_collections", None)
        self.db_model.metadata_ = new_metadata
        del self.collections
        del self.command_templates

    async def do_retry(self, event: EventData) -> None:
        """Callback rolls the node back to a "ready" state so the payload can
        be tried again in case of failure.

        This operation does not create a new version of the node, nor does it
        change any configuration. Artifacts are not re-rendered.
        """
        # Because the collect step's main payload is a pair of Butler commands/
        # operations, simply retrying the operation may not be successful if
        # the butler command results in an error (e.g., "collection already
        # exists"). The default mode for the butler chain command is "redefine"
        # which should be idempotent enough for CM's purposes here. For clarity
        # the mode is restated in the butler command, but in some cases the
        # campaign designer may use a butler manifest that specifies a diff-
        # erent mode.
        match self.configuration_chain["butler"]["mode"]:
            case "redefine":
                # the redefine case is effectively idempotent
                pass
            case _:
                ...

        # Remove the WMS logs and launcher metadata of the previous attempt;
        # the HTCondor event log is appended to by each submission, and the
        # previous attempt's termination event would otherwise be read as the
        # result of the next attempt.
        _configuration_chain: ChainMap = getattr(self, "configuration_chain", ChainMap())
        if (
            wms_event_log := _configuration_chain.get("wms", ChainMap()).get("wms_event_log_path")
        ) is not None:
            await Path(wms_event_log).unlink(missing_ok=True)

        if (
            wms_output_log := _configuration_chain.get("wms", ChainMap()).get("wms_output_log_path")
        ) is not None:
            await Path(wms_output_log).unlink(missing_ok=True)

        new_metadata = deepcopy(self.db_model.metadata_)
        new_metadata.pop("launcher", None)
        # increment the number of retries tracked by the node
        new_metadata["retries"] = new_metadata.get("retries", 0) + 1
        self.db_model.metadata_ = new_metadata

    async def do_reset(self, event: EventData) -> None:
        """Callback rolls the node back to a "waiting" state."""
        # Any artifacts created by the node are removed, and the previous
        # artifacts are not preserved.
        await self.launch_reset(event)
        await self.action_reset(event)
        await self.do_unprepare(event)

        if hasattr(self, "configuration_chain"):
            del self.configuration_chain
