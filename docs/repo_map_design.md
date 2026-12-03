# Thiết kế Repo Map & Code Outline cho RAAC

Tài liệu thiết kế chi tiết cho việc xây dựng **Repo Map** ở Layer 2/3 của RAAC Harness, nhằm thay thế danh sách đường dẫn phẳng (`repository_files` tối đa 200 file) bằng bản đồ cấu trúc mã nguồn có xếp hạng theo ngữ cảnh task.

---

## 1. Bối cảnh và mục tiêu

Từ dữ liệu đo thực tế trong [token_review_2026-12.md](token_review_2026-12.md) (GlowUp + todo-app, 16 task, 21 run L3):
- Kết quả `read_file` + `read_files` chiếm **69%** toàn bộ dữ liệu tool trả về.
- Mỗi file bị đọc trung bình **4,3 lần** (54% do cùng role đọc lại, 325 lần do role sau đọc lại từ đầu vì context trống).
- Mật độ thực tế là ~2,0 ký tự/token (với prompt tiếng Việt + code), trong khi danh sách `repository_files` chỉ cho biết tên file, buộc mọi role phải mở hàng chục file để biết class, endpoint, DTO và hàm nào đang tồn tại.

### Mục tiêu thiết kế
1. **Xác định, offline, không dùng RAG/vector DB:** phân tích tĩnh AST + đồ thị tham chiếu, 100% tái lập giữa các lần chạy benchmark, chạy được cả local lẫn trong Docker sandbox không có mạng.
2. **An toàn tuyệt đối với secret và phạm vi workspace:** tái sử dụng `excluded_directory()` và `is_secret_file()` trong `src/raac/harness/layer3_execution/tools/paths.py`, không bao giờ đọc `.env`, `.raac/`, `node_modules/`, `target/`, `dist/`.
3. **Đa ngôn ngữ, không vỡ môi trường:** ưu tiên `tree-sitter-language-pack` nếu cài sẵn, tự động rơi về bộ phân tích zero-dependency thuần Python (`ast` cho Python + bộ quét ngoặc/annotation cho Java, TypeScript/JavaScript/JSX/TSX, Go, SQL, YAML) để luôn hoạt động trên Python 3.11–3.14 và Docker tối giản.
4. **Không làm hỏng Prompt Cache:** Repo Map đầu task được cố định trong khối dữ liệu ổn định (không đổi giữa các lượt tool của cùng một role), còn truy vấn mở rộng giữa chừng đi qua tool chỉ đọc `repo_map` / `outline`.

---

## 2. Kiến trúc tổng thể

```mermaid
flowchart TD
    WS["Workspace (Local hoặc Docker Snapshot RAM)"] --> SCAN["1. File Scanner\n(paths.py: lọc secret, .raac, build/cache)"]
    FOCUS["Focus Signals\n(target_paths, changed_files, keywords từ spec/plan)"] --> PPR
    SCAN --> CACHE{"2. Content Cache\nkey = (rel_path, sha256)"}
    CACHE -- "Hit" --> SYM["FileOutline\n(definitions + references)"]
    CACHE -- "Miss" --> EXT["Symbol Extractor (2 tầng)\n• Tier 1: tree-sitter-language-pack\n• Tier 2: Python ast + Brace/Regex Scanner"]
    EXT --> SYM
    SYM --> GRAPH["3. Reference Graph\n(File A -> File B theo symbol định nghĩa duy nhất)"]
    GRAPH --> PPR["Personalized PageRank\n(thuần Python, ~35 dòng, không cần networkx)"]
    PPR --> RENDER["4. Binary-Search Renderer\n(đóng gói vừa max_tokens, kèm số dòng [Lxx])"]
    RENDER --> PASSIVE["Tiêm đầu task\n(artifacts.immutable_contract / request.repository_map)"]
    RENDER --> ACTIVE["Tool chủ động\nget_repo_map() + outline()"]
```

---

## 3. Cấu trúc module và schema dữ liệu

Đặt lõi phân tích ở Layer 2 (tách biệt với Layer 3 execution) để cả `orchestration`, `WorkspaceTools` (local) và `DockerWorkspaceTools` đều gọi chung:

- `src/raac/harness/layer2_core/code_outline.py` — trích xuất cấu trúc 1 file (`outline_file`) với 2 backend (Tree-sitter optional + fallback thuần Python).
- `src/raac/harness/layer2_core/repo_map.py` — dựng đồ thị tham chiếu, Personalized PageRank, cắt theo ngân sách token và cache trong phiên.
- `src/raac/harness/layer3_execution/tools/workspace.py` — phơi 2 tool chỉ đọc: `outline(path)` và `repo_map(focus_paths, focus_symbols, max_tokens)`.

### 3.1. Cấu trúc dữ liệu

```python
from dataclasses import dataclass, field


@dataclass(frozen=True)
class SymbolDef:
    name: str              # vd. "PricingService", "quote", "CheckoutButton"
    kind: str              # "class" | "interface" | "enum" | "function" | "method" | "endpoint" | "component" | "table"
    line: int              # số dòng 1-based để agent nhảy thẳng bằng read_file(start_line, end_line)
    signature: str         # 1 dòng gọn <= 120 ký tự, giữ annotation route quan trọng (@GetMapping, @PreAuthorize)
    parent: str | None = None


@dataclass(frozen=True)
class FileOutline:
    path: str              # đường dẫn POSIX tương đối từ repo root
    language: str          # "python" | "java" | "typescript" | "javascript" | "sql" | "yaml" | "unknown"
    sha256: str
    line_count: int
    definitions: tuple[SymbolDef, ...]
    references: frozenset[str]  # tập identifier xuất hiện trong file (đã lọc từ khóa/tên quá ngắn)
    is_test: bool = False


@dataclass(frozen=True)
class RepoMapOptions:
    max_tokens: int = 1800
    chars_per_token: float = 3.2   # bảo thủ hơn 4.0 để không tràn ngân sách với code + ký hiệu đặc biệt
    max_files: int = 60
    max_symbols_per_file: int = 24
    include_tests: bool = True
    test_weight: float = 0.25      # giảm trọng số file test để ưu tiên production code
    focus_boost: float = 8.0       # hệ số cộng điểm cho file nằm trong target_paths / changed_files
    parser: str = "auto"           # "auto" | "treesitter" | "fallback"


@dataclass(frozen=True)
class RepoMapResult:
    text: str                      # chuỗi Repo Map sẵn sàng đưa vào prompt/tool output
    estimated_tokens: int
    files_included: int
    files_total: int
    truncated: bool
    parser_used: str               # "treesitter" | "fallback" | "mixed"
    ranked_paths: tuple[str, ...]
```

---

## 4. Chi tiết 4 bước xử lý

### Bước 1 — File Scanner (tương thích Local + Docker)
- Nhận trực tiếp `files: Mapping[str, bytes]` (từ `WorkspaceTools._snapshot()`) hoặc quét `Path(root)` khi gọi từ `orchestration/context.py`.
- Bỏ qua:
  - Thư mục bị `excluded_directory(name)` loại (`.git`, `.raac`, `node_modules`, `target`, `build`, `dist`, `__pycache__`, `.venv`...).
  - File bị `is_secret_file(name)` loại (`.env`, `*.pem`, `*.key`...), file nhị phân (chứa byte `\x00` trong 4 KB đầu), và file > 256 KB (chỉ ghi 1 dòng tên file nếu là config/manifest).

### Bước 2 — Symbol Extractor 2 tầng (có cache trong phiên)
Cache lưu trong RAM theo `(rel_path, sha256) -> FileOutline` ở cấp `WorkspaceTools` (tái sử dụng qua `Analyst → Planner → Coder → Tester → Reviewer` trong cùng 1 run, tự động hủy khi kết thúc run theo quy tắc benchmark):

1. **Tier 1 — Tree-sitter (`tree-sitter` + `tree-sitter-language-pack`, optional):**
   - Dùng query `.scm` rút gọn cho 6 ngôn ngữ chính: `python`, `java`, `typescript`, `tsx`, `javascript`, `go`.
   - Trích chính xác: `class`, `interface`, `record`, `enum`, `method`/`function` (kèm tham số & kiểu trả về rút gọn), `export default/const` component React, và các `identifier`/`type_identifier` làm `references`.
2. **Tier 2 — Fallback Zero-dep (luôn có sẵn):**
   - **Python:** dùng `ast.parse` lấy đầy đủ `ClassDef`, `FunctionDef`, `AsyncFunctionDef`, chữ ký tham số, kiểu trả về và `ast.Name`/`ast.Attribute` làm `references`.
   - **Java / Kotlin / C#:** quét theo độ sâu ngoặc `{}` để phân biệt top-level `class`/`interface`/`record`/`enum` với method bên trong; giữ 1 dòng annotation ngay phía trên nếu thuộc nhóm định tuyến/bảo mật (`@RequestMapping`, `@GetMapping`, `@PostMapping`, `@PutMapping`, `@DeleteMapping`, `@PreAuthorize`, `@Transactional`, `@Entity`).
   - **TS / TSX / JS / JSX:** bắt `export (default)? (async)? function`, `export (default)? class`, `export const X = (...) =>`, `interface`/`type`, kèm dòng `import ... from '...'` để bổ sung cạnh phụ thuộc trực tiếp theo file.
   - **SQL (Flyway migration):** bắt `CREATE TABLE <name>`, `CREATE [UNIQUE] INDEX <name> ON <table>`, `ALTER TABLE <name>`.
   - **YAML / JSON manifest (`pom.xml`, `package.json`, `application.yml`):** chỉ trích các khóa cấp 1–2 hoặc danh sách scripts/dependencies chính.

### Bước 3 — Đồ thị tham chiếu & Personalized PageRank (thuần Python)

Không cần thêm `networkx` hay `scipy`. Thuật toán ~35 dòng:

1. **Lọc nhiễu ký hiệu (Symbol Filtering):**
   - Chỉ giữ các symbol có độ dài ≥ 3 và không nằm trong danh sách tên quá chung (`get`, `set`, `run`, `main`, `init`, `test`, `save`, `find`, `data`, `value`, `error`, `index`, `render`, `props`, `state`).
   - **Quy tắc độ hiếm:** mỗi symbol được gán trọng số `w(sym) = 1.0 / count_defining_files(sym)`. Nếu một symbol được định nghĩa ở > 5 file khác nhau (vd. `toString`, `execute`) thì bỏ qua không nối cạnh để tránh làm nhiễu đồ thị.
2. **Xây dựng cạnh có hướng `A -> B`:**
   - Nếu file `A` tham chiếu symbol `s` (hoặc `import` đường dẫn tương đối trỏ tới `B`) và file `B` định nghĩa `s` (`A != B`):
     - Cộng trọng số cạnh `edge[A][B] += w(s)` (nhân thêm `2.0` nếu `s` xuất hiện trong `focus_identifiers` trích từ `requirement`/`spec`/`plan`).
   - Nếu `B` là file test (`test_path(B)` là True), nhân trọng số nhận vào với `options.test_weight` (`0.25`) để production code luôn nổi lên trước.
3. **Personalized PageRank (20 vòng lặp power iteration):**
   ```python
   def personalized_pagerank(
       nodes: list[str],
       edges: dict[str, dict[str, float]],
       personalization: dict[str, float],
       *,
       damping: float = 0.85,
       iterations: int = 20,
   ) -> dict[str, float]:
       if not nodes:
           return {}
       p_sum = sum(personalization.get(n, 0.0) for n in nodes)
       p = {
           n: (personalization.get(n, 0.0) / p_sum if p_sum > 0 else 1.0 / len(nodes))
           for n in nodes
       }
       rank = dict(p)
       out_sums = {n: sum(edges.get(n, {}).values()) for n in nodes}
       for _ in range(iterations):
           next_rank = {n: (1.0 - damping) * p[n] for n in nodes}
           dangling = sum(rank[n] for n in nodes if out_sums[n] <= 0.0)
           if dangling:
               for n in nodes:
                   next_rank[n] += damping * dangling * p[n]
           for src, targets in edges.items():
               total = out_sums[src]
               if total <= 0.0:
                   continue
               share = damping * rank[src] / total
               for dst, weight in targets.items():
                   next_rank[dst] += share * weight
           rank = next_rank
       return rank
   ```
   - **Vector `personalization`:**
     - File thường: `1.0`
     - File test: `0.25`
     - File nằm trong `focus_paths` (`target_paths` của task hoặc `changed_files` từ handoff task trước): `1.0 * focus_boost` (`8.0`)
     - File có tên khớp trực tiếp với symbol/từ khóa trong `focus_identifiers`: `+3.0`

### Bước 4 — Binary-Search Token-Budgeted Renderer
- Sắp xếp file theo điểm PageRank giảm dần (tách file `focus_paths` luôn được ưu tiên giữ nếu ngân sách đủ).
- Dùng **binary search** trên số lượng file `k ∈ [1, min(len(ranked), max_files)]` (và nén sâu dần: nếu 1 file có quá nhiều method thì chỉ hiện class + method liên quan/top `max_symbols_per_file` kèm chú thích `... +N more`) để tìm bản render lớn nhất có `estimated_tokens <= options.max_tokens`.

#### Ví dụ output thực tế (dự án DevSprout — ~350 token thay cho 20.000+ token `read_file`):

```text
# Repo Map (hiển thị 14/96 file quan trọng nhất · focus: backend/src/main/java/com/devsprout/payments/)

backend/src/main/java/com/devsprout/payments/vnpay/VnpayClient.java (112L):
  class VnpayClient [L27]
    String buildPaymentUrl(Order order, String clientIp) [L38]
    boolean verifySignature(Map<String, String> params) [L67]

backend/src/main/java/com/devsprout/payments/service/CheckoutService.java (88L):
  class CheckoutService [L21]
    CheckoutResponse startCheckout(Long userId, Long courseId, String ip) [L39]

backend/src/main/java/com/devsprout/payments/service/PaymentResultService.java (105L):
  class PaymentResultService [L18]
    @Transactional ApplyResult apply(Map<String, String> params) [L33]

backend/src/main/java/com/devsprout/accounts/security/SecurityConfig.java (77L):
  class SecurityConfig [L28]
    SecurityFilterChain securityFilterChain(HttpSecurity http, ...) [L41]

frontend/src/pages/payments/CheckoutButton.tsx (89L):
  function CheckoutButton({ courseId, label, onAlreadyOwned }) [L20]
```

Nhờ có `[L38]`, `[L67]`, `[L33]`, agent gọi thẳng `read_file(path="...", start_line=30, end_line=80)` thay vì quét cả thư mục rồi đọc nguyên file.

---

## 5. Điểm tích hợp vào RAAC & ngân sách theo role

### 5.1. Cấu hình trong `configs/harness.yaml`
```yaml
repo_map:
  enabled: true
  parser: auto            # auto | treesitter | fallback
  max_tokens: 1800
  chars_per_token: 3.2
  max_files: 60
  inject_in_prompt: true  # tiêm tự động đầu task (ổn định cho prompt cache)
  tool_enabled: true      # bật tool `repo_map` và `outline`
```
- Bật/tắt qua `configs/harness.yaml` giúp giữ nguyên provenance/hash config và đo đối chứng A/B (`enabled: false` vs `enabled: true`) trên cùng bộ task.

### 5.2. Tích hợp Passive (tiêm ổn định) + Active (tool chủ động)

| Thành phần | Cách tích hợp |
|---|---|
| `orchestration/context.py` | Sinh mục `## Repo map của workspace (đầu task)` ngay lúc dựng `build_micro_prompt` với `focus_paths = task.target_paths + handoff.changed_files` và `focus_identifiers` trích từ API/DM/file dự kiến của task. |
| `chain_handoff.py` | Đưa tiêu đề `## Repo map của workspace (đầu task)` vào `IMMUTABLE_CONTRACT_HEADINGS` để **Planner, Coder, Tester, Reviewer** đều nhận chung bản đồ này qua `artifacts.immutable_contract` mà không cần mỗi role tự dựng lại. |
| `layer1_lifecycle/agent.py` | Khi chạy MAS độc lập (không qua `orchestration`, vd. SWE-bench Docker), tiêm `request["repository_map"]` 1 lần đầu role từ `WorkspaceTools.repo_map(...)` (không thay đổi ở các lượt tool sau để giữ nguyên Prompt Cache prefix). |
| `registry/tools.yaml` + `WorkspaceTools` | Thêm 2 tool chỉ đọc: `outline(path)` (trả toàn bộ symbol + số dòng của 1 file) và `repo_map(focus_paths, focus_symbols, max_tokens)` (cho phép mở rộng sang module khác giữa chừng). |
| `layer2_core/prompt_hydrator.py` | Thêm 1 câu hướng dẫn ngắn: *"Use `repository_map` and `outline` to locate exact files and line ranges before calling `read_file`."* |

### 5.3. Ngân sách token gợi ý theo role
- **Analyst / Planner:** `1800` token (ưu tiên `target_paths` + module lân cận để lập kế hoạch đúng đường dẫn và chữ ký).
- **Coder:** `2000` token (ưu tiên `target_paths` + các file được import bởi `target_paths`).
- **Tester:** `1200` token (ưu tiên `test_weight = 1.0` để hiện rõ các helper/fixture test hiện có như `IntegrationTestBase`, `TestData`).
- **Reviewer:** `1200` token (ưu tiên `repository_changes` + các file tham chiếu tới vùng vừa sửa).

---

## 6. Kế hoạch triển khai & kiểm chứng

1. **Giai đoạn 1 — Lõi Zero-dep (`code_outline.py` + `repo_map.py`):**
   - Hiện thực Scanner + Fallback extractor (Python `ast`, Java/TS/JS/SQL) + Personalized PageRank + Binary-search renderer + cache theo `(path, sha256)`.
   - Unit test: kiểm tra độ chính xác symbol trên fixture Python/Java/TSX, kiểm tra thứ hạng ưu tiên `focus_paths`, kiểm tra ràng buộc `estimated_tokens <= max_tokens`, kiểm tra không rò `.env`/`.raac/`.
2. **Giai đoạn 2 — Backend Tree-sitter (optional):**
   - Thêm adapter `tree-sitter-language-pack` bọc `try/except ImportError`, fallback mượt sang Giai đoạn 1 nếu thiếu wheel.
3. **Giai đoạn 3 — Nối Harness + Tool + Config:**
   - Thêm `repo_map` vào `configs/harness.yaml`, `WorkspaceTools`, `registry/tools.yaml`, `chain_handoff.py`, `orchestration/context.py`.
4. **Giai đoạn 4 — Đánh giá A/B trên GlowUp & DevSprout:**
   - Đo 4 chỉ số trên cùng task với `repo_map.enabled: false` vs `true`:
     1. Thời gian dựng map (mục tiêu `< 150 ms` trên repo ~100 file, `< 20 ms` khi cache hit).
     2. Số lần gọi `list_files` / `search_repo` / `read_file` trung bình mỗi task.
     3. Tổng `prompt_tokens` và tỉ lệ đọc lặp file.
     4. Tỉ lệ PASS ở Tester + Reviewer (đảm bảo không giảm chất lượng).
