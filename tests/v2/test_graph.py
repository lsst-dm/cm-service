"""Tests graph operations using v2 objects"""

import random
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import networkx as nx
import pytest
from httpx2 import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from lsst.cmservice.models.db.campaigns import Edge
from lsst.cmservice.models.enums import ManifestKind, StatusEnum
from lsst.cmservice.models.lib.graph import (
    delete_node_from_graph,
    find_endpoints_in_directed_graph,
    graph_from_edge_list_v2,
    processable_graph_nodes,
    topographical_sorted_collections,
    validate_graph,
)
from lsst.cmservice.models.types import AnyAsyncSession

pytestmark = pytest.mark.asyncio(loop_scope="module")
"""All tests in this module will run in the same event loop."""


class _FakeNode:
    def __init__(
        self,
        name: str,
        status: StatusEnum,
        kind: ManifestKind = ManifestKind.node,
        configuration: dict[str, Any] | None = None,
    ):
        self.id = uuid4()
        self.name = name
        self.kind = kind
        self.status = status
        self.configuration = configuration or {}


def _fake_graph(nodes: list[_FakeNode], edges: list[tuple[str, str]]) -> nx.DiGraph:
    g: nx.DiGraph = nx.DiGraph()
    ids = {}
    for node in nodes:
        ids[node.name] = node.id
        g.add_node(node.id, model=node)
    g.add_edges_from((ids[a], ids[b]) for a, b in edges)
    return g


def _collections(key: str, value: str) -> dict[str, Any]:
    return {"butler": {"collections": {key: value}}}


def _step_chain_graph() -> nx.DiGraph:
    """Return a linear campaign graph with three collect steps, the middle one
    rejected, interleaved with steps and a single accepted group.

    ```
    START --> s1 --> g1 --> c1 --> s2 --> c2 --> s3 --> c3 --> s4
    ```
    """
    return _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("s1", StatusEnum.accepted, ManifestKind.step),
            _FakeNode("g1", StatusEnum.accepted, ManifestKind.group, _collections("run", "run/g1")),
            _FakeNode(
                "c1", StatusEnum.accepted, ManifestKind.collect_groups, _collections("step_output", "out/c1")
            ),
            _FakeNode("s2", StatusEnum.accepted, ManifestKind.step),
            _FakeNode(
                "c2", StatusEnum.rejected, ManifestKind.collect_groups, _collections("step_output", "out/c2")
            ),
            _FakeNode("s3", StatusEnum.accepted, ManifestKind.step),
            _FakeNode(
                "c3", StatusEnum.accepted, ManifestKind.collect_groups, _collections("step_output", "out/c3")
            ),
            _FakeNode("s4", StatusEnum.waiting, ManifestKind.step),
        ],
        [
            ("START", "s1"),
            ("s1", "g1"),
            ("g1", "c1"),
            ("c1", "s2"),
            ("s2", "c2"),
            ("c2", "s3"),
            ("s3", "c3"),
            ("c3", "s4"),
        ],
    )


async def test_build_and_walk_graph(
    aclient: AsyncClient, session: AnyAsyncSession, test_campaign: str
) -> None:
    """Test the generation and traversal of a campaign graph as created in the
    ``test_campaign`` fixture.

    Test that the graph is traversed from START to END in order, and that as
    graph nodes are "processable" they can be handled. In this test, the status
    of each node is set to "accepted" and updated in the databse. The campaign
    graph is recreated between each stage of the mock graph processing.

    The test campaign is a set of 3 nodes arranged in a graph:

    ```
    START --> A --> B --> END
                --> C -->
    ```
    """
    edge_list = [Edge.model_validate(edge) for edge in (await aclient.get(test_campaign)).json()]
    graph = await graph_from_edge_list_v2(edge_list, session)

    # the START node should be the only processable Node
    for node in processable_graph_nodes(graph):
        assert node.name == "START"
        assert node.status is StatusEnum.waiting
        # Add the Node back to the session and update its status
        session.add(node)
        await session.refresh(node)
        node.status = StatusEnum.accepted
        await session.commit()

    # Repeat the graph building and traversal, this time expecting a single
    # node that is not "START"
    graph = await graph_from_edge_list_v2(edge_list, session)
    for node in processable_graph_nodes(graph):
        assert node.name != "START"
        assert node.status is StatusEnum.waiting
        # Add the Node back to the session and update its status
        session.add(node)
        await session.refresh(node)
        node.status = StatusEnum.accepted
        await session.commit()

    # Repeat the graph building and traversal, this time expecting a pair of
    # nodes processable in parallel
    graph = await graph_from_edge_list_v2(edge_list, session)
    count = 0
    for node in processable_graph_nodes(graph):
        count += 1
        assert node.name != "START"
        assert node.status is StatusEnum.waiting
        # Add the Node back to the session and update its status
        session.add(node)
        await session.refresh(node)
        node.status = StatusEnum.accepted
        await session.commit()
    assert count == 2

    # Finally, expect the END node
    graph = await graph_from_edge_list_v2(edge_list, session)
    for node in processable_graph_nodes(graph):
        assert node.name == "END"
        assert node.status is StatusEnum.waiting
        # Add the Node back to the session and update its status
        session.add(node)
        await session.refresh(node)
        node.status = StatusEnum.accepted
        await session.commit()


async def test_validate_graph() -> None:
    """Test basic graph validation operations using a simple DAG."""

    g = _fake_graph(
        [_FakeNode(a, StatusEnum.waiting) for a in "ABCDEF"],
        [("A", "B"), ("B", "C"), ("C", "D"), ("C", "E"), ("D", "F"), ("E", "F")],
    )
    n = {g.nodes[node_id]["model"].name: node_id for node_id in g}

    # this is a valid graph
    assert validate_graph(g, "A", "F")

    # the source and sink nodes are what we expect
    source, sink = find_endpoints_in_directed_graph(g)
    assert source is n["A"]
    assert sink is n["F"]

    # add a new parallel node with no path to sink
    new_node = _FakeNode("G", StatusEnum.waiting)
    n["G"] = new_node.id
    g.add_node(n["G"], model=new_node)
    g.add_edge(n["C"], n["G"])
    assert not validate_graph(g, "A", "F")

    # create a cycle with the new node
    g.add_edge(n["G"], n["A"])
    assert not validate_graph(g, "A", "F")

    # correct the path
    g.remove_edge(n["G"], n["A"])
    g.add_edge(n["G"], n["F"])
    assert validate_graph(g, "A", "F")

    # remove the edges from a node
    g.remove_edge(n["G"], n["F"])
    g.remove_edge(n["C"], n["G"])
    # the graph is invalid because CC is now an isolate
    assert not validate_graph(g, "A", "F")

    # remove the unneeded node
    g.remove_node(n["G"])
    assert validate_graph(g, "A", "F")


@pytest.mark.parametrize(
    ("c_kind", "c_status", "expected"),
    [
        (ManifestKind.node, StatusEnum.waiting, {"C"}),
        (ManifestKind.node, StatusEnum.running, {"C"}),
        (ManifestKind.node, StatusEnum.failed, set()),
        (ManifestKind.node, StatusEnum.blocked, set()),
        (ManifestKind.node, StatusEnum.rejected, {"D"}),
        (ManifestKind.node, StatusEnum.accepted, {"D"}),
        (ManifestKind.breakpoint, StatusEnum.running, {"C"}),
        (ManifestKind.breakpoint, StatusEnum.rejected, set()),
        (ManifestKind.breakpoint, StatusEnum.accepted, {"D"}),
    ],
)
async def test_processable_nodes_at_join(
    c_kind: ManifestKind, c_status: StatusEnum, expected: set[str]
) -> None:
    """Test that a node joining multiple branches is processable only when
    every one of its predecessors is nonblocking.

    ```
    A --> B --> D --> E
      `-> C --'
    ```

    With ``B`` accepted, the join node ``D`` must not be processable while the
    other branch ``C`` is blocking. A rejected ``C`` does not block unless it
    is a breakpoint.
    """

    g = _fake_graph(
        [
            _FakeNode("A", StatusEnum.accepted),
            _FakeNode("B", StatusEnum.accepted),
            _FakeNode("C", c_status, c_kind),
            _FakeNode("D", StatusEnum.waiting),
            _FakeNode("E", StatusEnum.waiting),
        ],
        [("A", "B"), ("A", "C"), ("B", "D"), ("C", "D"), ("D", "E")],
    )

    assert {node.name for node in processable_graph_nodes(g)} == expected


@pytest.mark.parametrize(
    ("b_kind", "b_status"),
    [
        (ManifestKind.node, StatusEnum.rejected),
        (ManifestKind.node, StatusEnum.accepted),
        (ManifestKind.breakpoint, StatusEnum.accepted),
    ],
)
async def test_resolved_node_ahead_of_campaign_does_not_release_successors(
    b_kind: ManifestKind, b_status: StatusEnum
) -> None:
    """Test that a node accepted or rejected before the campaign reaches it
    does not let its successors start while its own ancestors are unfinished.

    ```
    START --> A --> B --> C --> END
    ```

    With ``A`` waiting, only ``A`` is processable, whatever ``B``'s status.
    """
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("A", StatusEnum.waiting),
            _FakeNode("B", b_status, b_kind),
            _FakeNode("C", StatusEnum.waiting),
            _FakeNode("END", StatusEnum.waiting),
        ],
        [("START", "A"), ("A", "B"), ("B", "C"), ("C", "END")],
    )
    assert {node.name for node in processable_graph_nodes(g)} == {"A"}


async def test_join_requires_every_path_complete() -> None:
    """Test that a join node is not processable while any path into it is
    incomplete, even when the unfinished node is not a direct predecessor and
    another path into the join is complete.

    ```
    START --> A --> B --> D --> END
          `-> C ------'
    ```

    ``A`` is waiting and ``B`` was force-accepted ahead of it, while ``C`` is
    accepted, so ``D`` must wait for ``A``.
    """
    statuses = {
        "START": StatusEnum.accepted,
        "A": StatusEnum.waiting,
        "B": StatusEnum.accepted,
        "C": StatusEnum.accepted,
        "D": StatusEnum.waiting,
        "END": StatusEnum.waiting,
    }
    edges = [("START", "A"), ("A", "B"), ("B", "D"), ("START", "C"), ("C", "D"), ("D", "END")]
    g = _fake_graph([_FakeNode(name, s) for name, s in statuses.items()], edges)
    assert {node.name for node in processable_graph_nodes(g)} == {"A"}

    # Once A is resolved every path into D is complete
    statuses["A"] = StatusEnum.accepted
    g = _fake_graph([_FakeNode(name, s) for name, s in statuses.items()], edges)
    assert {node.name for node in processable_graph_nodes(g)} == {"D"}


@pytest.mark.parametrize(
    ("a_kind", "a_status"),
    [
        (ManifestKind.node, StatusEnum.rejected),
        (ManifestKind.breakpoint, StatusEnum.accepted),
    ],
)
async def test_nonblocking_node_upstream_of_join_releases_join(
    a_kind: ManifestKind, a_status: StatusEnum
) -> None:
    """Test that a non-blocking node that is not a direct predecessor of a join
    node does not keep the join from being released once every path into the
    join is complete.

    ```
    START --> A --> B --> D --> END
          `-> C ------'
    ```

    ``A`` is a rejected node or an accepted breakpoint; ``B`` and ``C`` are
    accepted, so ``D`` is processable.
    """
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("A", a_status, a_kind),
            _FakeNode("B", StatusEnum.accepted),
            _FakeNode("C", StatusEnum.accepted),
            _FakeNode("D", StatusEnum.waiting),
            _FakeNode("END", StatusEnum.waiting),
        ],
        [("START", "A"), ("A", "B"), ("B", "D"), ("START", "C"), ("C", "D"), ("D", "END")],
    )
    assert {node.name for node in processable_graph_nodes(g)} == {"D"}


async def test_upstream_failure_blocks_join() -> None:
    """Test that a failure anywhere on one path into a join node keeps the
    join from being released, while the other path continues independently.

    ```
    START --> A --> B --> D --> END
          `-> C ------'
    ```

    ``A`` has failed and ``B`` was force-accepted after it, so the failure is
    not a direct predecessor of ``D``. ``C`` is still waiting on the other
    path and remains processable.
    """
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("A", StatusEnum.failed),
            _FakeNode("B", StatusEnum.accepted),
            _FakeNode("C", StatusEnum.waiting),
            _FakeNode("D", StatusEnum.waiting),
            _FakeNode("END", StatusEnum.waiting),
        ],
        [("START", "A"), ("A", "B"), ("B", "D"), ("START", "C"), ("C", "D"), ("D", "END")],
    )
    assert {node.name for node in processable_graph_nodes(g)} == {"C"}

    # Completing the other path does not release the join either
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("A", StatusEnum.failed),
            _FakeNode("B", StatusEnum.accepted),
            _FakeNode("C", StatusEnum.accepted),
            _FakeNode("D", StatusEnum.waiting),
            _FakeNode("END", StatusEnum.waiting),
        ],
        [("START", "A"), ("A", "B"), ("B", "D"), ("START", "C"), ("C", "D"), ("D", "END")],
    )
    assert set(processable_graph_nodes(g)) == set()


async def test_rejected_breakpoint_blocks_all_descendants() -> None:
    """Test that a rejected breakpoint blocks every node downstream of it, not
    only its direct successors.

    ```
    START --> BP --> B --> C --> END
    ```
    """
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("BP", StatusEnum.rejected, ManifestKind.breakpoint),
            _FakeNode("B", StatusEnum.accepted),
            _FakeNode("C", StatusEnum.waiting),
            _FakeNode("END", StatusEnum.waiting),
        ],
        [("START", "BP"), ("BP", "B"), ("B", "C"), ("C", "END")],
    )
    assert set(processable_graph_nodes(g)) == set()


@pytest.mark.parametrize(
    ("reverse", "expected"),
    [
        (False, ["out/c1", "out/c3"]),
        (True, ["out/c3", "out/c1"]),
    ],
)
async def test_topographical_sorted_collections_collect_steps(*, reverse: bool, expected: list[str]) -> None:
    """Test that accepted collect steps yield their ``step_output`` collections
    in topological order, most recent first when reversed, and that rejected
    collect steps and nodes of other kinds are excluded.
    """
    g = _step_chain_graph()
    assert topographical_sorted_collections(g, kind=ManifestKind.collect_groups, reverse=reverse) == expected


async def test_topographical_sorted_collections_default_kind() -> None:
    """Test that the default kind yields only the ``run`` collections of
    accepted group nodes.
    """
    assert topographical_sorted_collections(_step_chain_graph()) == ["run/g1"]


async def test_topographical_sorted_collections_unsupported_kind() -> None:
    """Test that a node kind with no defined collection type raises."""
    with pytest.raises(NotImplementedError):
        topographical_sorted_collections(_step_chain_graph(), kind=ManifestKind.breakpoint)


async def test_topographical_sorted_collections_missing_collection() -> None:
    """Test that an accepted collect step without a ``step_output`` collection
    raises a ``KeyError``.
    """
    g = _fake_graph(
        [
            _FakeNode("START", StatusEnum.accepted),
            _FakeNode("c1", StatusEnum.accepted, ManifestKind.collect_groups, _collections("run", "run/c1")),
        ],
        [("START", "c1")],
    )
    with pytest.raises(KeyError):
        topographical_sorted_collections(g, kind=ManifestKind.collect_groups)


@pytest.mark.skip("fixed in DM-52178")
async def test_campaign_graph_route(aclient: AsyncClient, test_campaign: str) -> None:
    """Tests the acquisition of a serialized graph from a REST endpoint and
    the subsequent reconstruction of a valid graph from the node-link data.
    """
    graph_url = test_campaign.replace("/edges", "/graph")
    x = await aclient.get(graph_url)
    assert x.is_success

    # Test reconstruction of the serialized graph
    graph = nx.node_link_graph(x.json(), edges="edges")  # pyright: ignore[reportCallIssue]
    assert validate_graph(graph)


async def test_replace_node_in_graph(aclient: AsyncClient, test_campaign: str) -> None:
    """Test the manipulation of a campaign graph by changing a node in-place"""
    campaign_id = urlparse(url=test_campaign).path.split("/")[-2:][0]

    # pick a random node from the campaign
    r = await aclient.get(f"/v2/campaigns/{campaign_id}/nodes")
    node_0_id = random.choice([n["id"] for n in r.json() if n["name"] not in ("START", "END")])

    # create a new Node in the campaign
    r = await aclient.post(
        "/v2/nodes",
        json={
            "apiVersion": "io.lsst.cmservice/v1",
            "kind": "node",
            "metadata": {"name": "node_1", "namespace": campaign_id},
            "spec": {},
        },
    )
    assert r.is_success
    node_1_id = r.json()["id"]

    # replace an existing node in the graph with the new one
    r = await aclient.put(
        f"/v2/campaigns/{campaign_id}/graph/nodes/{node_0_id}",
        params={"with-node": node_1_id},
    )
    assert r.is_success

    # validate the old node is no longer in the graph but the new one is
    r = await aclient.get(test_campaign.replace("/edges", "/graph"))
    graph = r.json()
    f1 = filter(lambda n: 1 if n["uuid"] == node_0_id else 0, graph["nodes"])
    f2 = filter(lambda n: 1 if n["uuid"] == node_1_id else 0, graph["nodes"])
    assert not len(list(f1))
    assert len(list(f2))


async def test_insert_node_in_graph(
    aclient: AsyncClient, session: AnyAsyncSession, test_campaign: str
) -> None:
    """Tests the manipulation of a campaign graph by inserting a new node."""
    campaign_id = urlparse(url=test_campaign).path.split("/")[-2:][0]

    # pick a random node from the campaign
    r = await aclient.get(f"/v2/campaigns/{campaign_id}/nodes")
    campaign_nodes = r.json()
    node_0_id = random.choice([n["id"] for n in campaign_nodes if n["name"] not in ("START", "END")])

    # create a new Node in the campaign
    r = await aclient.post(
        "/v2/nodes",
        json={
            "apiVersion": "io.lsst.cmservice/v1",
            "kind": "node",
            "metadata": {"name": "node_1", "namespace": campaign_id},
            "spec": {},
        },
    )
    assert r.is_success
    node_1_id = r.json()["id"]

    # INSERT the new node in the campaign downstream of Node_0
    r = await aclient.patch(
        f"/v2/campaigns/{campaign_id}/graph/nodes/{node_0_id}",
        params={"add-node": node_1_id, "operation": "insert"},
    )
    assert r.is_success

    # read and construct the updated campaign graph:
    edge_list = [Edge.model_validate(edge) for edge in (await aclient.get(test_campaign)).json()]
    graph = await graph_from_edge_list_v2(edge_list, session)

    # validate that node_0 is now adjacent only to node_1
    node_0 = UUID(node_0_id)
    node_1 = UUID(node_1_id)
    assert graph.has_node(node_0)
    assert graph.has_node(node_1)
    assert list(graph.successors(node_0)) == [node_1]


@pytest.mark.skip("Fixed in DM-52178")
async def test_append_node_in_graph(
    aclient: AsyncClient, session: AnyAsyncSession, test_campaign: str
) -> None:
    """Tests the manipulation of a campaign graph by appending a new node."""
    campaign_id = urlparse(url=test_campaign).path.split("/")[-2:][0]

    # pick a random node from the campaign
    r = await aclient.get(f"/v2/campaigns/{campaign_id}/nodes")
    campaign_nodes = r.json()
    node_0_id = random.choice([n["id"] for n in campaign_nodes if n["name"] not in ("START", "END")])

    # create a new Node in the campaign
    r = await aclient.post(
        "/v2/nodes",
        json={
            "apiVersion": "io.lsst.cmservice/v1",
            "kind": "node",
            "metadata": {"name": "node_1", "namespace": campaign_id},
            "spec": {},
        },
    )
    assert r.is_success
    node_1_id = r.json()["id"]

    # APPEND the new node in the campaign parallel to Node_0
    r = await aclient.patch(
        f"/v2/campaigns/{campaign_id}/graph/nodes/{node_0_id}",
        params={"add-node": node_1_id, "operation": "append"},
    )
    assert r.is_success

    # read and construct the updated campaign graph:
    edge_list = [Edge.model_validate(edge) for edge in (await aclient.get(test_campaign)).json()]
    graph = await graph_from_edge_list_v2(edge_list, session)

    # validate that node_1 is now parallel to node_0
    node_0 = UUID(node_0_id)
    node_1 = UUID(node_1_id)
    assert graph.has_node(node_0)
    assert graph.has_node(node_1)

    assert set(graph.successors(node_0)) == set(graph.successors(node_1))
    assert set(graph.predecessors(node_0)) == set(graph.predecessors(node_1))

    # Get the start or end node
    meta_node_id = random.choice([n["id"] for n in campaign_nodes if n["name"] in ("START", "END")])
    # Try and fail to APPEND a new node parallel to the start or end
    r = await aclient.patch(
        f"/v2/campaigns/{campaign_id}/graph/nodes/{meta_node_id}",
        params={"add-node": node_1_id, "operation": "append"},
    )
    assert r.is_client_error


async def test_delete_node_from_graph(
    aclient: AsyncClient, session: AsyncSession, test_campaign: str
) -> None:
    """Tests the manipulation of a campaign graph by deleting a node."""
    campaign_id = urlparse(url=test_campaign).path.split("/")[-2:][0]

    edge_list = [Edge.model_validate(edge) for edge in (await aclient.get(test_campaign)).json()]
    graph = await graph_from_edge_list_v2(edge_list, session)

    start_node = [n[0] for n in graph.degree if n[1] == 1][0]  # pyright: ignore[reportGeneralTypeIssues]

    # node A is the only neighbor of the START Node
    node_a = next(nx.all_neighbors(graph, start_node))

    # delete node A from the graph with healing, sacrificing the node
    await delete_node_from_graph(
        node_0=node_a,
        namespace=UUID(campaign_id),
        session=session,
        heal=True,
        keep_node=False,
        commit=True,
    )
    ...
