"""Đầu vào/đầu ra của các flow (pydantic, extra="forbid") và đăng ký với harness.

Chuỗi:  User request -> Clarification -> BA spec (ba_spec.json: F/SC/ENT/NFR/INT/UF/FR/AC/OQ)
        -> Solution Architecture (SA) -> Task Plan (PM: DAG T1..Tn, tasks.json)
"Requirement Profile" chỉ dùng cho bộ 4 điểm (Complexity, Ambiguity, Architecture Impact, Security) của Requirement
Analyzer ở tầng Micro (Proposal Mục 6.3), không dùng cho đặc tả BA.

Đã triển khai:
- ClarifyOutput (flow clarify, role Clarifier), theo cách của GitHub Spec Kit /clarify: mỗi vòng quét đầu vào (yêu
  cầu thô hoặc một bản spec) theo 10 nhóm độ phủ của Spec Kit (COVERAGE_CATEGORIES), mỗi nhóm một trạng thái (COVERAGE_STATUSES);
  hỏi tối đa 5 câu về nhóm partial/missing, mỗi câu là trắc nghiệm 2-5 lựa chọn có phương án khuyến nghị
  (`default_answer` là một trong `options`) hoặc trả lời ngắn có gợi ý (`options` rỗng).
  Bản chốt: Clarification = [{id, category, question, answer, assumed}] + coverage.json (độ phủ cuối).
- BusinessAnalystOutput (flow business_analyst, role BusinessAnalyst), theo Spec Kit spec-template + ISO/IEC 25010 +
  EARS + Gherkin: overview (gồm platforms); features (F-n có lý do ưu tiên, cách kiểm độc lập, căn cứ);
  success_criteria (SC-n đo được, không nêu tên công nghệ); key_entities (ENT-n); non_functional_requirements (NFR-n
  theo ISO/IEC 25010, có metric, gắn feature_ids, automated|manual); external_integrations (INT-n, gắn feature_ids);
  user_flows (UF-n); functional_requirements (FR-n câu chỉ thị) + acceptance_criteria (FR-n.ACm Given/When/Then,
  automated|manual; quy tắc nghiệp vụ và trường hợp biên viết thành AC); constraints; out_of_scope; open_questions
  (OQ-n, tối đa 5, gắn feature_ids). Không dùng trường assumptions.
- SolutionArchitectureOutput (flow solution_architect): tech stack, file (FileSpec, trạng thái cuối), module MOD-n,
  data model DM-n, hợp đồng API-n, đặc tả tích hợp ngoài (ExternalIntegrationSpec cho từng INT-n), kiến trúc bảo mật,
  runtime/test contract, ràng buộc CON-n (chỉ quyết định mới, có `basis`), quyết định ADR-n.
- ProjectManagerOutput (flow project_manager): DAG các task T1..Tn, mỗi task giữ một nhóm AC automated; FR/feature,
  execution_order và context_slice do code suy ra (flows/project_manager.py), không qua model.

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
    target_users: list[Text] = Field(min_length=1)
    platforms: list[str] = Field(default_factory=list)  # web, mobile web, admin ...
    scope: str = ""  # phạm vi bản đầu tiên


class Feature(Strict):
    """Một chức năng cốt lõi; như user story của Spec Kit: tự nó mang lại giá trị và kiểm được độc lập."""
    id: str = Field(pattern=r"^F-\d+$")
    name: Text
    description: Text  # người dùng làm được gì, bằng ngôn ngữ nghiệp vụ
    priority: Literal["high", "medium", "low"]
    why_priority: str = ""  # vì sao mức ưu tiên này
    independent_test: str = ""  # kiểm riêng chức năng này thế nào, nó mang lại giá trị gì
    sources: list[str] = Field(default_factory=list)  # căn cứ: "request" hoặc id câu hỏi clarify (Q3)


class SuccessCriterion(Strict):
    """Kết quả đo được từ góc nhìn người dùng/kinh doanh, không nói tới công nghệ (Spec Kit success criteria)."""
    id: str = Field(pattern=r"^SC-\d+$")
    outcome: Text
    metric: Text


class KeyEntity(Strict):
    id: str = Field(pattern=r"^ENT-\d+$")
    name: Text
    description: Text
    attributes: list[str] = Field(default_factory=list)
    relations: list[str] = Field(default_factory=list)


# Đặc tính chất lượng theo ISO/IEC 25010 (+ safety, compliance pháp lý, other).
NFR_CATEGORIES = ("performance_efficiency", "compatibility", "usability", "reliability", "security",
                  "maintainability", "portability", "safety", "compliance", "other")
MAX_OPEN_QUESTIONS = 5


class AcceptanceCriterion(Strict):
    """Kịch bản Given/When/Then; business rule và edge case cũng viết thành AC của FR tương ứng.
    `manual`: chỉ người kiểm được (screen reader, nhìn layout): không giao cho task, chỉ làm tham khảo."""
    id: str = Field(pattern=r"^FR-\d+\.AC\d+$")
    given: Text
    when: Text
    then: Text
    verification: Literal["automated", "manual"] = "automated"


class UserFlow(Strict):
    id: str = Field(pattern=r"^UF-\d+$")
    name: Text
    actor: Text
    feature_ids: list[str] = Field(min_length=1)
    steps: list[Text] = Field(min_length=1)


class FunctionalRequirement(Strict):
    id: str = Field(pattern=r"^FR-\d+$")
    feature_id: Text
    description: Text
    priority: Literal["high", "medium", "low"]
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)


class NonFunctionalRequirement(Strict):
    id: str = Field(pattern=r"^NFR-\d+$")
    category: Literal[NFR_CATEGORIES]
    requirement: Text
    metric: Text  # cách đo / ngưỡng cụ thể
    feature_ids: list[str] = Field(default_factory=list)  # F-n; rỗng = áp dụng toàn hệ thống
    verification: Literal["automated", "manual"] = "automated"  # manual: chỉ người kiểm được, không chặn task


class ExternalIntegration(Strict):
    """Dịch vụ/hệ thống bên ngoài cần tích hợp (nối nhóm `integrations` của Clarifier sang SA & PM)."""
    id: str = Field(pattern=r"^INT-\d+$")
    name: Text
    purpose: Text
    feature_ids: list[str] = Field(default_factory=list)  # F-n; rỗng = dùng chung toàn hệ thống
    failure_behavior: str = ""  # hệ thống xử lý thế nào khi dịch vụ ngoài lỗi/timeout


class OpenQuestion(Strict):
    """Điểm chưa chốt, giữ có cấu trúc để PM cắt lát vào task (tín hiệu Ambiguity cho Requirement Analyzer)."""
    id: str = Field(pattern=r"^OQ-\d+$")
    text: Text
    feature_ids: list[str] = Field(default_factory=list)


class BusinessAnalystOutput(Strict):
    """Business Analyst: đặc tả nghiệp vụ đầy đủ `ba_spec.json` (không assumptions; rule/edge case viết thành AC)."""
    overview: Overview
    features: list[Feature] = Field(min_length=1)
    success_criteria: list[SuccessCriterion] = Field(default_factory=list)
    key_entities: list[KeyEntity] = Field(default_factory=list)
    non_functional_requirements: list[NonFunctionalRequirement] = Field(default_factory=list)
    external_integrations: list[ExternalIntegration] = Field(default_factory=list)
    user_flows: list[UserFlow] = Field(min_length=1)
    functional_requirements: list[FunctionalRequirement] = Field(min_length=1)
    constraints: list[str] = Field(default_factory=list)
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


class ExternalIntegrationSpec(Strict):
    """Đặc tả kỹ thuật cho một tích hợp ngoài (`INT-n` từ BA): nhà cung cấp cụ thể, giao thức/SDK, xác thực,
    hợp đồng gửi/nhận, xử lý lỗi và chiến lược kiểm thử tự động không gọi mạng thật."""
    integration_id: str = Field(pattern=r"^INT-\d+$")
    module_id: str = Field(pattern=r"^MOD-\d+$")
    provider: Text  # nhà cung cấp/dịch vụ cụ thể được chọn (vd. "Twilio Programmable SMS", "VNPay", "Resend", "SMTP")
    protocol_or_sdk: Text  # giao thức/phiên bản API hoặc SDK chính thức (vd. "HTTPS REST API 2010-04-01 qua RestClient")
    auth_method: Text  # cơ chế xác thực/ký request (vd. "HTTP Basic Auth (Account SID + Auth Token)", "Bearer token")
    request_response_contract: Text  # method, endpoint/path, payload chính, mã HTTP/trường response xác nhận thành công
    error_handling: Text  # timeout, xử lý 4xx/5xx/mạng lỗi/thiếu cấu hình khớp failure_behavior của BA
    env_vars: list[str] = Field(default_factory=list)  # tên biến cấu hình (phải khai báo trong runtime_contract.env_vars)
    test_strategy: Text  # cách test tự động không gọi mạng thật (mock HTTP server / transport stub + fake adapter)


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
    runnable_components: list[Text] = Field(default_factory=list, description="Names of separately started apps, workers, servers or CLIs")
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
    external_integrations: list[ExternalIntegrationSpec] = Field(default_factory=list)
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
    env_examples: dict[Text, Text] = Field(default_factory=dict, description="Runtime variable introduced here -> its non-secret dotenv example path")
    startup_guides: dict[Text, Text] = Field(default_factory=dict, description="Runnable component delivered here -> its startup guide path")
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
