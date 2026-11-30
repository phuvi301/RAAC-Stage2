"""Đầu vào/đầu ra của các flow (pydantic, extra="forbid") và đăng ký với harness.

Chuỗi:  User request -> Clarification -> BA spec (ba_spec.json: F/FR/AC/NFR/INT/OQ)
        -> Solution Architecture (SA) -> Task Plan (PM: DAG T1..Tn, tasks.json)
"Requirement Profile" chỉ dùng cho bộ 4 điểm (Complexity, Ambiguity, Architecture Impact, Security) của Requirement
Analyzer ở tầng Micro (Proposal Mục 6.3), không dùng cho đặc tả BA.

Đã triển khai:
- ClarifyOutput (flow clarify, role Clarifier), theo cách của GitHub Spec Kit /clarify: mỗi vòng quét đầu vào (yêu
  cầu thô hoặc một bản spec) theo 10 nhóm độ phủ của Spec Kit (COVERAGE_CATEGORIES), mỗi nhóm một trạng thái (COVERAGE_STATUSES);
  hỏi tối đa 5 câu về nhóm partial/missing, mỗi câu là trắc nghiệm 2-5 lựa chọn có phương án khuyến nghị
  (`default_answer` là một trong `options`) hoặc trả lời ngắn có gợi ý (`options` rỗng).
  Bản chốt: Clarification = [{id, category, question, answer, assumed}] + coverage.json (độ phủ cuối).
- BusinessAnalystOutput (flow business_analyst): overview; features (F-n, chỉ để gom); functional_requirements
  (FR-n, có `source` {ref, quote}) + acceptance_criteria (FR-n.ACm Given/When/Then, `verification` automated|manual;
  edge case và business rule viết thành AC); NFR-n và INT-n (có `source`, gắn feature_ids); assumptions (mặc định tự
  chọn, không phải yêu cầu); out_of_scope; open_questions (OQ-n, tối đa 5).
- SolutionArchitectureOutput (flow solution_architect): tech stack, file (FileSpec, trạng thái cuối), module MOD-n,
  data model DM-n, hợp đồng API-n, kiến trúc bảo mật, runtime/test contract, ràng buộc CON-n (chỉ quyết định mới, có
  `basis`), quyết định ADR-n.
- ProjectManagerOutput (flow project_manager): DAG các task T1..Tn, mỗi task giữ một nhóm AC automated; FR/feature,
  execution_order và context_slice do code suy ra (flows/project_manager.py), không qua model.
Nguyên tắc chung: mọi yêu cầu có căn cứ; mỗi sự thật một chỗ; luật code chỉ kiểm cấu trúc; đầu ra tương xứng.

register(): đăng ký schema theo tên role vào agent_contracts, vì AgentRunner/parse_role_output tra schema theo tên
role. Gọi trước khi chạy role (runtime.open_runtime đã gọi).
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from raac.common.agent_contracts import register_output_model

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
MAX_QUESTIONS_PER_ROUND = 5


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Nhóm độ phủ khi làm rõ: theo bảng phân loại của GitHub Spec Kit /clarify (templates/commands/clarify.md).
COVERAGE_CATEGORIES = {
    "functional_scope": "Phạm vi chức năng: mục tiêu người dùng, tiêu chí thành công, vai trò/persona, ngoài phạm vi",
    "domain_data": "Miền và dữ liệu: thực thể, thuộc tính, quan hệ, định danh/duy nhất, vòng đời và trạng thái, khối lượng",
    "ux_flow": "Luồng tương tác: hành trình chính, trạng thái lỗi/rỗng/đang tải, nền tảng, trợ năng, ngôn ngữ",
    "quality_attributes": "Chất lượng (NFR): hiệu năng, mở rộng, tin cậy/khả dụng, quan sát, bảo mật/riêng tư, tuân thủ",
    "integrations": "Tích hợp và phụ thuộc ngoài: dịch vụ ngoài và khi chúng lỗi, nhập/xuất dữ liệu, giao thức",
    "edge_cases": "Trường hợp biên và lỗi: tình huống tiêu cực, giới hạn tần suất, xung đột dữ liệu",
    "constraints": "Ràng buộc và đánh đổi: ngân sách, thời hạn, hosting, ràng buộc kỹ thuật, phương án bị loại",
    "terminology": "Thuật ngữ: tên gọi thống nhất cho các khái niệm chính, từ tránh dùng",
    "completion_signals": "Tín hiệu hoàn thành: tiêu chí nghiệm thu kiểm được, định nghĩa xong đo được",
    "open_items": "Còn bỏ ngỏ: TODO, quyết định chưa chốt, tính từ mơ hồ không có con số",
}
# clear: đủ; partial: có nhưng mơ hồ/mâu thuẫn; missing: chưa có; not_applicable: không áp dụng (ghi lý do);
# deferred: thuộc tầng kế hoạch (chọn công nghệ, cách triển khai, chia task) hoặc chi tiết để business_analyst.
COVERAGE_STATUSES = ("clear", "partial", "missing", "not_applicable", "deferred")


class CoverageItem(Strict):
    category: Text
    status: Literal[COVERAGE_STATUSES]
    note: str = ""


class ClarifyQuestion(Strict):
    id: Text
    category: str = ""  # một khóa của COVERAGE_CATEGORIES đang partial/missing
    text: Text
    options: list[Text] = Field(default_factory=list)  # 2-5 lựa chọn; rỗng = trả lời ngắn
    default_answer: str = ""  # phương án khuyến nghị (một trong options) hoặc gợi ý trả lời ngắn
    why: str = ""


class ClarifyOutput(Strict):
    """Một vòng làm rõ: độ phủ hiện tại, đã đủ chưa, nếu chưa thì cần hỏi gì."""
    complete: bool
    summary: str = ""
    coverage: list[CoverageItem] = Field(default_factory=list)
    questions: list[ClarifyQuestion] = Field(default_factory=list, max_length=MAX_QUESTIONS_PER_ROUND)

    @model_validator(mode="after")
    def consistent(self):
        if not self.complete and not self.questions:
            raise ValueError("an incomplete clarification must ask at least one question")
        ids = [question.id for question in self.questions]
        if len(set(ids)) != len(ids):
            raise ValueError("question ids must be unique within a round")
        return self


class Overview(Strict):
    summary: Text  # vài câu tổng quan sản phẩm
    product_goal: Text
    target_users: list[Text] = Field(default_factory=list)
    scope: str = ""  # phạm vi bản đầu tiên


class Source(Strict):
    """Căn cứ của một yêu cầu: `ref` là "request" hoặc id câu hỏi clarify (Q3); `quote` là đoạn nguyên văn trong đó.
    Code kiểm quote có thật trong text được trỏ tới (chống tự đặt yêu cầu)."""
    ref: Text
    quote: Text


class Feature(Strict):
    """Nhóm chức năng; chỉ để gom FR và cắt context, không mang yêu cầu riêng."""
    id: str = Field(pattern=r"^F-\d+$")
    name: Text
    description: Text
    priority: Literal["high", "medium", "low"]


# Đặc tính chất lượng theo ISO/IEC 25010 (+ safety, compliance pháp lý, other).
NFR_CATEGORIES = ("performance_efficiency", "compatibility", "usability", "reliability", "security",
                  "maintainability", "portability", "safety", "compliance", "other")
MAX_OPEN_QUESTIONS = 5


class AcceptanceCriterion(Strict):
    """Kịch bản Given/When/Then; edge case và business rule cũng viết thành AC của FR tương ứng.
    `manual`: chỉ người kiểm được (screen reader, nhìn layout): không giao cho task, chỉ làm tham khảo."""
    id: str = Field(pattern=r"^FR-\d+\.AC\d+$")
    given: Text
    when: Text
    then: Text
    verification: Literal["automated", "manual"] = "automated"


class FunctionalRequirement(Strict):
    id: str = Field(pattern=r"^FR-\d+$")
    feature_id: Text
    description: Text
    priority: Literal["high", "medium", "low"]
    source: Source
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)


class NonFunctionalRequirement(Strict):
    id: str = Field(pattern=r"^NFR-\d+$")
    category: Literal[NFR_CATEGORIES]
    requirement: Text
    metric: Text  # cách đo / ngưỡng cụ thể
    source: Source
    feature_ids: list[str] = Field(default_factory=list)  # F-n; rỗng = áp dụng toàn hệ thống
    verification: Literal["automated", "manual"] = "automated"  # manual: chỉ người kiểm được, không chặn task


class ExternalIntegration(Strict):
    id: str = Field(pattern=r"^INT-\d+$")
    name: Text
    purpose: Text
    failure_behavior: str = ""  # hệ thống xử lý thế nào khi dịch vụ ngoài lỗi/timeout
    source: Source
    feature_ids: list[str] = Field(default_factory=list)


class Assumption(Strict):
    """Mặc định do BA tự chọn hoặc người dùng giữ khuyến nghị; KHÔNG phải yêu cầu."""
    text: Text
    clarification_id: str | None = None
    feature_ids: list[str] = Field(default_factory=list)  # rỗng = toàn cục


class OpenQuestion(Strict):
    id: str = Field(pattern=r"^OQ-\d+$")
    text: Text
    feature_ids: list[str] = Field(default_factory=list)


class BusinessAnalystOutput(Strict):
    """Business Analyst: đặc tả nghiệp vụ `ba_spec.json`; mỗi sự thật một chỗ, mỗi yêu cầu có căn cứ."""
    overview: Overview
    features: list[Feature] = Field(min_length=1)
    functional_requirements: list[FunctionalRequirement] = Field(min_length=1)
    non_functional_requirements: list[NonFunctionalRequirement] = Field(default_factory=list)
    external_integrations: list[ExternalIntegration] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)


class TechChoice(Strict):
    name: Text
    version_constraint: str = ""  # vd. ">=3.11", "^0.115", "" nếu không khóa phiên bản
    reason: Text


class TechStack(Strict):
    language: TechChoice
    backend_framework: TechChoice | None = None
    frontend_framework: TechChoice | None = None
    database: TechChoice | None = None
    libraries: list[TechChoice] = Field(default_factory=list)


FileKind = Literal["source", "test", "config", "resource", "script", "doc"]


class FileSpec(Strict):
    """Một file dự kiến ở trạng thái cuối của dự án (mức file, không viết nội dung code)."""
    path: Text  # đường dẫn tương đối POSIX
    purpose: Text
    module_id: str = ""  # MOD-n sở hữu file; rỗng với file ở gốc dự án (package.json, README...)
    kind: FileKind = "source"


class ModuleSpec(Strict):
    id: str = Field(pattern=r"^MOD-\d+$")
    name: Text
    path: Text
    responsibility: Text
    feature_ids: list[str] = Field(default_factory=list)  # F-n; rỗng được với module nền tảng
    depends_on: list[str] = Field(default_factory=list)  # MOD-n


class DataModelField(Strict):
    name: Text
    field_type: Text
    constraints: str = ""


class DataModel(Strict):
    id: str = Field(pattern=r"^DM-\d+$")
    name: Text
    module_id: str = Field(pattern=r"^MOD-\d+$")
    description: Text
    fields: list[DataModelField] = Field(min_length=1)
    relations: list[str] = Field(default_factory=list)


class ApiContract(Strict):
    id: str = Field(pattern=r"^API-\d+$")
    module_id: str = Field(pattern=r"^MOD-\d+$")
    kind: Literal["http", "cli", "library", "event", "other"]
    signature: Text
    purpose: Text
    request_or_input: str = ""
    response_or_output: str = ""
    error_cases: list[str] = Field(default_factory=list)
    fr_ids: list[str] = Field(default_factory=list)  # FR-n


class SecurityArchitecture(Strict):
    auth_strategy: str = ""
    authorization_model: str = ""
    sensitive_data_rules: list[str] = Field(default_factory=list)
    trust_boundaries: list[str] = Field(default_factory=list)
    nfr_ids: list[str] = Field(default_factory=list)  # NFR-n liên quan bảo mật


class RuntimeContract(Strict):
    runtime_versions: dict[str, Text] = Field(min_length=1)
    package_manager: Text
    install_command: Text
    build_command: str = ""
    run_command: str = ""
    test_framework: Text
    test_command: Text  # lệnh test chuẩn cho tầng MAS và Task Gate
    env_vars: dict[str, str] = Field(default_factory=dict)  # tên biến -> mô tả/mặc định PHI bí mật


class GlobalConstraint(Strict):
    """Ràng buộc kiến trúc/convention mới (không chép lại FR/AC). `basis`: ADR-n, NFR-n hoặc "request"."""
    id: str = Field(pattern=r"^CON-\d+$")
    category: Literal["architecture", "api", "data", "security", "testing", "convention"]
    rule: Text
    basis: Text


class ArchitectureDecision(Strict):
    id: str = Field(pattern=r"^ADR-\d+$")
    topic: Text
    decision: Text
    alternatives_rejected: list[str] = Field(default_factory=list)
    rationale: Text


class SolutionArchitectureOutput(Strict):
    """Solution Architect: kiến trúc cấp hệ thống (Macro)."""
    summary: Text
    tech_stack: TechStack
    files: list[FileSpec] = Field(min_length=1)
    modules: list[ModuleSpec] = Field(min_length=1)
    data_models: list[DataModel] = Field(default_factory=list)
    api_contracts: list[ApiContract] = Field(default_factory=list)
    security_architecture: SecurityArchitecture = Field(default_factory=SecurityArchitecture)
    runtime_contract: RuntimeContract
    global_constraints: list[GlobalConstraint] = Field(default_factory=list)
    decisions: list[ArchitectureDecision] = Field(default_factory=list)
    open_assumptions: list[str] = Field(default_factory=list)


TaskKind = Literal["bootstrap", "feature", "integration", "hardening"]


class TaskSpec(Strict):
    """Một task (T1, T2, ...) do PM phân rã. Không chứa điểm Requirement Profile, risk hay level.
    FR và feature của task do code suy ra từ acceptance_criteria_ids (không để model liệt kê lại)."""
    id: str = Field(pattern=r"^T\d+$")
    title: Text
    kind: TaskKind = "feature"  # chỉ để hiển thị
    goal: Text
    depends_on: list[str] = Field(default_factory=list)  # Tn
    acceptance_criteria_ids: list[str] = Field(default_factory=list)  # FR-n.ACm (chỉ AC automated)
    nfr_ids: list[str] = Field(default_factory=list)  # NFR-n
    module_ids: list[str] = Field(min_length=1)  # MOD-n
    api_contract_ids: list[str] = Field(default_factory=list)
    data_model_ids: list[str] = Field(default_factory=list)
    constraint_ids: list[str] = Field(default_factory=list)
    target_paths: list[Text] = Field(min_length=1)
    verification_scope: Text
    integration_notes: str = ""
    open_assumptions: list[str] = Field(default_factory=list)


class ProjectManagerOutput(Strict):
    """Project Manager: DAG các task; execution_order và context_slice do code tạo sau khi kiểm."""
    summary: Text
    tasks: list[TaskSpec] = Field(min_length=1)
    open_questions: list[str] = Field(default_factory=list)


ROLE_OUTPUTS = {"Clarifier": ClarifyOutput, "BusinessAnalyst": BusinessAnalystOutput,
                "SolutionArchitect": SolutionArchitectureOutput, "ProjectManager": ProjectManagerOutput}


def register() -> None:
    for role, model in ROLE_OUTPUTS.items():
        register_output_model(role, model)
