"""Flow business_analyst -> role `business_analyst` (Business Analyst).

Vào:  request + Clarification đã chốt (clarification.json) + coverage.json + workspace_mode + góp ý; khi revise thêm
      bản nháp hiện tại.
Ra:   ba_spec.json (+ ba_spec.md): overview, features F-n (chỉ để gom), functional_requirements FR-n có `source`
      {ref, quote} + AC FR-n.ACm (Given/When/Then, automated|manual; edge case và business rule viết thành AC),
      NFR-n và INT-n có `source`, assumptions (mặc định tự chọn, không phải yêu cầu), out_of_scope, open_questions.
Luật (bằng code, chỉ cấu trúc và căn cứ): id duy nhất; feature_id/feature_ids trỏ F-n có thật; AC của FR-k đặt tên
FR-k.ACm; mỗi FR/NFR/INT trích nguyên văn từ request hoặc câu trả lời clarify; mỗi feature có FR; câu clarify giữ
khuyến nghị nằm trong assumptions; clarification_id có thật; tối đa 5 câu hỏi mở.
"""

from .. import gate
from ..artifacts import Artifacts
from ..contracts import MAX_OPEN_QUESTIONS, BusinessAnalystOutput
from ..events import summarize_changes
from ..render import render_ba_spec
from ._checks import check_source, duplicates, source_texts, workspace_mode
from .base import run_role

FLOW = "business_analyst"
ROLE = "BusinessAnalyst"
OUTPUT_FILE = "ba_spec.json"

def check_against(clarification: list[dict], request: str = ""):
    known = {item["id"] for item in clarification}
    assumed = {item["id"] for item in clarification if item.get("assumed")}
    texts = source_texts(request, clarification)

    def check(output: BusinessAnalystOutput) -> list[str]:
        acceptance = [ac.id for fr in output.functional_requirements for ac in fr.acceptance_criteria]
        problems = []
        for label, ids in (("feature id", [f.id for f in output.features]),
                           ("functional requirement id", [fr.id for fr in output.functional_requirements]),
                           ("acceptance criterion id", acceptance),
                           ("NFR id", [n.id for n in output.non_functional_requirements]),
                           ("integration id", [i.id for i in output.external_integrations]),
                           ("open question id", [q.id for q in output.open_questions])):
            problems += duplicates(label, ids)

        for item in [*output.functional_requirements, *output.non_functional_requirements,
                     *output.external_integrations]:
            problems += check_source(item.id, item.source, texts)

        cited = {item.clarification_id for item in output.assumptions if item.clarification_id}
        problems += [f"assumption cites unknown clarification id {value}" for value in sorted(cited - known)]
        problems += [f"answer {value} kept the suggested default: record it in assumptions with clarification_id"
                     for value in sorted(assumed - cited)]
        if len(output.open_questions) > MAX_OPEN_QUESTIONS:
            problems.append(f"at most {MAX_OPEN_QUESTIONS} open questions: keep the ones that change scope, security "
                            "or integration and record sensible defaults as assumptions")

        features = {f.id for f in output.features}
        scoped = ([("functional requirement", fr.id, [fr.feature_id]) for fr in output.functional_requirements]
                  + [("NFR", n.id, n.feature_ids) for n in output.non_functional_requirements]
                  + [("integration", i.id, i.feature_ids) for i in output.external_integrations]
                  + [("open question", q.id, q.feature_ids) for q in output.open_questions]
                  + [("assumption", f"#{index}", a.feature_ids)
                     for index, a in enumerate(output.assumptions, start=1)])
        for label, item_id, feature_ids in scoped:
            unknown = [fid for fid in feature_ids if fid not in features]
            if unknown:
                problems.append(f"{label} {item_id} refers to unknown features {unknown}")
        for fr in output.functional_requirements:
            wrong = [ac.id for ac in fr.acceptance_criteria if not ac.id.startswith(fr.id + ".")]
            if wrong:
                problems.append(f"{fr.id} has acceptance criteria named {wrong}; use {fr.id}.AC1, {fr.id}.AC2 ...")
        covered = {fr.feature_id for fr in output.functional_requirements}
        problems += [f"feature {fid} has no functional requirement: merge it into another feature or drop it"
                     for fid in sorted(features - covered)]
        return problems
    return check


async def run(artifacts: Artifacts, runtime, config, *, note: str | None = None) -> dict:
    gate.require_runnable(artifacts, FLOW)
    clarification = artifacts.read_json("clarification.json") or []
    mode = workspace_mode(artifacts.workspace)
    if note:
        artifacts.add_feedback(FLOW, note)
    current = artifacts.read_json(OUTPUT_FILE)
    payload = {"request": artifacts.request(), "clarification": clarification,
               "coverage": artifacts.read_json("coverage.json") or [], "workspace_mode": mode,
               "user_feedback": artifacts.feedback_history(FLOW)}
    if note and current:
        payload["current_draft"] = current  # sửa tiếp trên bản nháp theo góp ý, không viết lại từ đầu
    check = check_against(clarification, artifacts.request() or "")
    output = await run_role(runtime, FLOW, ROLE, BusinessAnalystOutput, payload, check,
                            retries=config.max_flow_retries)
    data = output.model_dump()
    artifacts.write_json(OUTPUT_FILE, data)
    path = artifacts.write_text("ba_spec.md", render_ba_spec(data))
    gate.invalidate_from(artifacts, FLOW)
    changes = summarize_changes(current, data, FLOW)
    criteria = sum(len(fr["acceptance_criteria"]) for fr in data["functional_requirements"])
    return {"status": "draft", "run_id": runtime.run_id, "path": str(path), "changes": changes,
            "features": len(data["features"]), "functional_requirements": len(data["functional_requirements"]),
            "acceptance_criteria": criteria,
            "message": (f"business_analyst: bản nháp {len(data['features'])} chức năng, "
                        f"{len(data['functional_requirements'])} yêu cầu chi tiết, {criteria} AC, "
                        f"{len(data['non_functional_requirements'])} NFR, "
                        f"{len(data['external_integrations'])} tích hợp ngoài, "
                        f"{len(data['open_questions'])} câu hỏi mở. Xem: {path}\n"
                        + (f"  Thay đổi so với bản trước ({len(changes)}):\n" + "\n".join(f"    {line}" for line in changes)
                           + "\n" if changes else "")
                        + "  Góp ý: revise business_analyst --workspace ... --note \"...\" "
                          "| vừa ý: approve business_analyst")}
