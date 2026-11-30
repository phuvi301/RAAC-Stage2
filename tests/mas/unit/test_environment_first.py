"""Every L3 topology enters directly through the Hub to the Analyst, without running an Environment role."""

import asyncio
from types import SimpleNamespace

import pytest

from raac.collaboration.levels.l3_collaboration.chain_graph import build_chain_graph
from raac.collaboration.levels.l3_collaboration.chain_nodes import ChainNodes
from raac.collaboration.levels.l3_collaboration.chain_state import ChainLimits, WorkItem, initial_chain_state
from raac.collaboration.topologies import get_topology


def run_graph(topology):
    nodes = ChainNodes(runner=None)
    called = []

    async def fake_call(state, node, role, incoming, artifacts):
        called.append((node, incoming.get("from"), incoming.get("requirement")))
        # Stop after the Analyst: this test only checks how the run is entered.
        return None, {"next_node": "result", "stop_reason": "stopped_here", "verdict": None, "events": []}, []

    nodes._call = fake_call
    work = WorkItem(run_id="run-1", task_id="t", work_id="t", scope="task", requirement="Fix the bug",
                    baseline_ref="base")
    limits = ChainLimits(max_rounds=1, hard_max_rounds=1, timeout_seconds=10.0, agent_timeout_seconds=2.0)
    state = initial_chain_state(work, limits, topology, "rules")
    graph = build_chain_graph(nodes, topology=get_topology(topology))
    return called, asyncio.run(graph.ainvoke(state, {"recursion_limit": 30}))


@pytest.mark.parametrize("topology", ["chain", "chain_review_loop", "star"])
def test_hub_enters_directly_into_analyst_without_environment(topology):
    called, output = run_graph(topology)
    assert [node for node, _, _ in called] == ["analyst"]
    assert called[0] == ("analyst", "Hub", "Fix the bug")
    assert output["environment_report"] is None
    assert any(event["event"] == "hub_decision" and event["next"] == "analyst" for event in output["events"])


@pytest.mark.parametrize("topology", ["chain", "chain_review_loop", "star"])
def test_the_declared_layout_enters_through_hub_without_environment(topology):
    spec = get_topology(topology)
    assert spec.entry_node == "hub"
    assert all(step.node_id != "environment" for step in spec.steps)
    assert spec.incoming_nodes("analyst") == ("hub",)
