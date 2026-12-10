import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {layout, summarize, topologyForRun} from "../../../src/raac/common/trace_assets/graph.mjs";

const roles = {team_lead: "Team Lead", advisor: "Advisor", coder: "Coder", tester: "Tester",
  specialist_reviewer: "Specialist Reviewer", reviewer: "Reviewer"};
const topology = {topology_id: "team-formation", version: "1", entry_node: "team_lead", exit_node: "finish",
  steps: [...Object.entries(roles).map(([node_id, role]) => ({node_id, role})), {node_id: "finish", role: null}],
  edges: [["team_lead", "advisor"], ["team_lead", "coder"], ["advisor", "advisor"], ["advisor", "coder"],
    ["coder", "tester"], ["tester", "specialist_reviewer"], ["tester", "team_lead"],
    ["specialist_reviewer", "reviewer"], ["reviewer", "team_lead"], ["reviewer", "finish"]]};

test("L4 runs use the team-formation graph", () => {
  assert.equal(topologyForRun([], "L4"), "team-formation");
});

/** The declared topology, read from its Python source so this test follows the real graph. */
function declared() {
  const source = readFileSync(new URL("../../../src/raac/collaboration/levels/l4_team_formation.py", import.meta.url), "utf8");
  const spec = source.slice(source.indexOf("TEAM_FORMATION = TopologySpec("), source.indexOf("\ndef "));
  const steps = [...spec.matchAll(/TopologyStep\("(\w+)", (?:"([^"]+)"|None)\)/g)].map(m => ({node_id: m[1], role: m[2] || null}));
  const edges = [...spec.matchAll(/\("(\w+)", "(\w+)"\),/g)].map(m => [m[1], m[2]]);
  for (const [, from, targets] of spec.matchAll(/\("(\w+)", target\) for target in\s*\(([^)]*)\)/g))
    for (const [, to] of targets.matchAll(/"(\w+)"/g)) edges.push([from, to]);
  return {topology_id: "team-formation", steps, edges, entry_node: "team_lead", exit_node: "finish"};
}

test("every node of the declared L4 graph has its own place", () => {
  const graph = declared();
  assert.equal(graph.steps.length, 10);
  assert.ok(graph.edges.some(([from, to]) => from === "advisor" && to === "advisor") && graph.edges.length > 20);
  const nodes = layout(graph).nodes;
  assert.equal(new Set(nodes.map(node => `${node.x},${node.y}`)).size, 10);
});

test("multi-word roles show their own progress", () => {
  const nodes = summarize(topology, [
    {event: "agent_started", agent: "team_lead"}, {event: "agent_completed", agent: "team_lead"},
    {event: "agent_started", agent: "coder"}, {event: "agent_completed", agent: "coder"},
    {event: "agent_started", agent: "specialist_reviewer"}]).nodes;
  assert.equal(nodes.get("team_lead").status, "done");
  assert.equal(nodes.get("coder").status, "done");
  assert.equal(nodes.get("specialist_reviewer").status, "running");
  assert.equal(nodes.get("reviewer").status, "idle");
});
