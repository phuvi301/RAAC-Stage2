"""Compose Chain nodes as a LangGraph graph, without replacing the shared Engine."""

from langgraph.graph import END, START, StateGraph

from raac.collaboration.topologies import CHAIN, TopologySpec

from .chain_nodes import ChainNodes
from .chain_state import ChainState


def build_chain_graph(
    nodes: ChainNodes,
    *,
    checkpointer=None,
    topology: TopologySpec = CHAIN,
    entry_node: str | None = None,
):
    """
    Tạo một đồ thị trạng thái từ các nút ChainNodes, với các cạnh được xác định bởi topology.
    entry_node (tùy chọn): cho phép bắt đầu từ một role giữa chừng khi chạy lại/chạy tiếp trên state đã nối.
    """
    valid_nodes = {step.node_id for step in topology.steps if step.node_id != topology.exit_node}
    start_node = entry_node or topology.entry_node
    if start_node not in valid_nodes:
        raise ValueError(f"Invalid entry_node {start_node!r} for topology {topology.topology_id!r}")
    builder = StateGraph(ChainState)
    for step in topology.steps:
        builder.add_node(step.node_id, getattr(nodes, step.node_id))
    builder.add_edge(START, start_node)
    for step in topology.steps:
        if step.node_id == topology.exit_node:
            builder.add_edge(step.node_id, END)
            continue
        targets = {target for source, target in topology.edges if source == step.node_id}
        # Any agent can fail or be interrupted; result preserves partial work.
        targets.add("result")
        builder.add_conditional_edges(
            step.node_id, lambda state: state["next_node"],
            {target: target for target in targets},
        )
    return builder.compile(checkpointer=checkpointer)
