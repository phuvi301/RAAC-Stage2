"""Cấu trúc mức file của Solution Architect: luật, render cây thư mục, file trong context_slice và requirement MAS."""

from pe_helpers import BA_SPEC, pm_output, sa_output

from raac.orchestration.context import build_micro_prompt
from raac.orchestration.controller import LevelDecision
from raac.pre_executor.contracts import BusinessAnalystOutput, ProjectManagerOutput, SolutionArchitectureOutput
from raac.pre_executor.flows import solution_architect
from raac.pre_executor.flows.project_manager import hydrate
from raac.pre_executor.render import render_solution_architecture

BA = BusinessAnalystOutput.model_validate(BA_SPEC).model_dump()


def problems(**changes):
    output = SolutionArchitectureOutput.model_validate(sa_output(**changes))
    return solution_architect.check_against(BA)(output)


def files(*extra, drop=()):
    base = [f for f in sa_output()["files"] if f["path"] not in drop]
    return [*base, *extra]


def test_valid_file_structure_has_no_problem():
    assert not [p for p in problems() if "file" in p]


def test_file_rules():
    assert any("duplicate file path" in p for p in problems(files=files({"path": "src/shop/cart/api.py",
                                                                          "purpose": "trùng", "module_id": "MOD-2"})))
    assert any("not inside a declared folder" in p for p in problems(files=files({"path": "web/app.ts",
                                                                                   "purpose": "x", "module_id": "MOD-2"})))
    assert any("unknown module MOD-9" in p for p in problems(files=files({"path": "src/shop/x.py", "purpose": "x",
                                                                           "module_id": "MOD-9"})))
    assert any("modules ['MOD-3'] have no file" in p for p in problems(files=files(drop=("src/shop/orders/service.py",))))
    assert any("file ../x.py" in p for p in problems(files=files({"path": "../x.py", "purpose": "x"})))


def test_render_shows_files_under_their_folder_and_per_module():
    text = render_solution_architecture(SolutionArchitectureOutput.model_validate(sa_output()).model_dump())
    assert "## 3. Cấu trúc thư mục và file" in text and "```text" in text
    tree = text.split("```text\n", 1)[1].split("```", 1)[0].splitlines()
    assert tree[0] == "." and tree[1].startswith("├── src/shop/") and any(line.rstrip().endswith("MOD-2") and "api.py" in line
                                                        for line in tree)
    assert any("test_cart.py" in line and line.rstrip().endswith("MOD-2 · test") for line in tree)
    assert any(line.startswith("└── pyproject.toml") or line.startswith("├── pyproject.toml") for line in tree)
    assert "| `src/shop/` | mã nguồn |" in text and "| `pyproject.toml` | cấu hình | cấu hình dự án |" in text
    assert "| `src/shop/cart/api.py` | mã nguồn | API giỏ hàng |" in text  # bảng file trong mục module
    assert "```mermaid\nflowchart LR" in text and "MOD_2 --> MOD_1" in text
    assert "```mermaid\nclassDiagram" in text and "class " in text


def test_task_slice_and_mas_requirement_carry_the_module_files():
    plan = hydrate(ProjectManagerOutput.model_validate(pm_output()).model_dump(), BA,
                   SolutionArchitectureOutput.model_validate(sa_output()).model_dump(), "greenfield")
    task = next(t for t in plan["tasks"] if t["id"] == "T2")  # module MOD-2
    assert [f["path"] for f in task["context_slice"]["files"]] == ["src/shop/cart/api.py", "tests/test_cart.py"]
    decision = LevelDecision(level="L2", profile=[2, 2, 2, 2], profile_max=2, profile_sum=8,
                             rule_matched="l2_moderate", rationale="test", controller_version="v1")
    text = build_micro_prompt(task, plan, repo_snapshot={}, dependency_handoffs=[], decision=decision)
    assert "src/shop/cart/api.py" in text and "tests/test_cart.py" in text
