# Kế hoạch nâng cao & kiểm chứng độ tin cậy của Router (L2)

Tài liệu này mô tả chi tiết những gì cần chuẩn bị và thực hiện để kiểm chứng, hiệu chỉnh và nâng cao độ tin cậy của role **Router** trong L2 ([l2_routing.py](../src/raac/collaboration/levels/l2_routing.py), [router.md](../registry/prompts/router.md), [l2_routing.yaml](../configs/levels/l2_routing.yaml)). Cùng quy trình kiểm chứng này cũng có thể áp dụng trực tiếp cho **Hub (L3)** và **Team Lead (L4)** vì cả ba đều thuộc nhóm *Decision Agent*.

## Dữ liệu Dùng chung vs Dùng riêng (chống *data leakage*)
- **Dùng chung**:
  - **Golden Set `data/eval/golden_labels.json`** (`bench_projects`): dùng chung nguồn 30–50 task với [ra_reliability.md](./ra_reliability.md), đọc lớp nhãn `selected_roles` (bắt buộc / tùy chọn / thừa) được chấm trong cùng 1 đợt.
  - **Khung `scripts/eval/` & `utility.py`**: dùng chung runner chạy lặp $k = 3$ lần, đối chiếu `NaceAI` vs `9router`, và công thức tính tiết kiệm chi phí.
  - **Bảng `data/eval/runs_4level.csv`**: dùng để audit hậu kiểm các ca L2 fail có bỏ role (`routing_possible_under_allocation`).
- **Dùng riêng cho Router (và mở rộng Hub/Team Lead)**:
  - **Role Ablation Dataset `data/eval/l2_role_ablation.csv`**: chạy 5 cấu hình `forced_roles` trên 12–15 task trích từ **`dev_projects`** (tách riêng khỏi `bench_projects` và `holdout_projects` để hiệu chỉnh ngưỡng `profile_floor`/`late_gate` không bị overfit).
  - **Few-shot ví dụ cho [router.md](../registry/prompts/router.md)**: chỉ lấy từ **`dev_projects`**.
  - **Mid-run Decision States (`data/eval/hub_states.json`, `data/eval/team_lead_states.json`)**: dành riêng cho bước nhân rộng sang **Hub (L3)** và **Team Lead (L4)** (trích các trạng thái giữa vòng từ `llm.jsonl` của đợt chạy 4 level chung, vì 2 role này quyết định giữa run chứ không chỉ đầu run như Router).

---

## 1. Vì sao Router hiện tại chưa đủ độ tin cậy? (Chẩn đoán từ code)

Đối chiếu code hiện hành cho thấy 5 khoảng trống cụ thể:

1. **Chưa có bộ đo độ tin cậy offline/online**: hiện mới kiểm tra schema bằng mock LLM, chưa có số đo trên model thật về tỷ lệ fallback (`routing_fallback`), tỷ lệ bị `profile_floor` ép ghi đè (`floor_overrides`), độ nhất quán khi chạy lặp lại, và tác động thực sự đến tỷ lệ pass/chi phí.
2. **Đầu vào truyền cho Router còn thiếu ngữ cảnh quan trọng** ([l2_routing.py:387-395](../src/raac/collaboration/levels/l2_routing.py#L387-L395)):
   - `requirement_profile` gửi cho Router chỉ giữ `score` và `confidence`, **cắt mất `factors` và `evidence`** (lý do cụ thể vì sao trục đó cao/thấp).
   - `role_costs` hiện là `max_llm_calls` tĩnh (`Analyst: 6, Planner: 6, Reviewer: 8`), không phản ánh chi phí token thực tế đo được của từng role.
   - Khi chạy qua NaceAI (`DecisionClient` / [naceai.py](../src/raac/llm/naceai.py)), Router bị dịch thành 4 câu hỏi Yes/No độc lập mà **không dùng được tool đọc repo** và không truyền rõ bối cảnh `artifacts.task` đã có sẵn AC từ Macro hay chưa.
3. **Ngưỡng `profile_floor` đang quá chật và là giả thuyết chưa hiệu chỉnh** ([l2_routing.yaml:24-29](../configs/levels/l2_routing.yaml#L24-L29)):
   - Cả 4 trục đều đặt `min_score: 3` (`C>=3 -> Planner`, `T>=3 -> Analyst+Reviewer`, `S>=3 -> Security Reviewer+Reviewer`, `A>=3 -> Planner+Reviewer`).
   - Với các task mức trung bình (nhóm chính của L2, thường có 1–2 trục đạt 3), `floor` gần như khóa sẵn hầu hết các role tùy chọn $\rightarrow$ Router không còn nhiều không gian tối ưu, hoặc bị ép chạy cả `Analyst` dù Macro `tasks.json` đã cung cấp sẵn AC cố định.
4. **Ngưỡng `late_gate` quá hẹp cho repo thực tế** ([l2_routing.yaml:32-36](../configs/levels/l2_routing.yaml#L32-L36)):
   - `max_patch_files: 1`, `max_patch_lines: 20` gần như không bao giờ kích hoạt trên các task tính năng thực tế (thường chạm 3–15 file).
5. **Chưa có dữ liệu Role Ablation (`forced_roles`)**: chưa đo thực tế xem bỏ từng role tùy chọn (`Analyst`, `Planner`, `Security Reviewer`, `Reviewer`) ảnh hưởng thế nào đến pass rate, số vòng lặp Coder–Tester và chất lượng code.

---

## 2. Những gì cần chuẩn bị trước khi cải thiện

### 2.1. Tập chuẩn đánh giá Router (*Router Golden Set*) — 30 đến 50 task
Thu thập 30–50 task thực tế từ các project RAAC (đủ đa dạng, không cần chạy cả MAS ở bước đầu nên rất nhanh và rẻ):
- **Nhóm 1 — Task rất gọn / sửa cục bộ** (10–12 task): đổi UI/copy, thêm field nhỏ, fix bug rõ ràng, đã có sẵn `artifacts.task` + AC rõ. *Kỳ vọng*: có thể bỏ `Analyst`, `Planner`, `Security Reviewer`.
- **Nhóm 2 — Task nghiệp vụ nhiều file / kiến trúc** (10–12 task): CRUD nhiều tầng, đổi schema/migration, luồng nhiều bước nhưng không nhạy cảm bảo mật. *Kỳ vọng*: cần `Planner` + `Reviewer`, có thể bỏ `Security Reviewer`.
- **Nhóm 3 — Task nhạy cảm bảo mật** (10–12 task): auth, JWT/session, RBAC, upload file, ký URL, thanh toán/IPN, xử lý secret. *Kỳ vọng*: **bắt buộc bật** `Security Reviewer` + `Reviewer` (đo *False Negative Rate* — bỏ sót bảo mật là lỗi nặng nhất!).
- **Nhóm 4 — Task mơ hồ / brownfield không có AC cố định** (8–10 task): yêu cầu ngắn, chưa có `tasks.json` hoặc cần đào sâu repo. *Kỳ vọng*: **bắt buộc bật** `Analyst` + `Planner`.

Mỗi task trong Golden Set cần lưu lại đầu vào đóng băng (`requirement`, `task_artifact`, `requirement_profile` đầy đủ cả `factors`/`evidence`, `repo_snapshot`) và **nhãn chuẩn** do thành viên nhóm gán (kèm ghi chú lý do: role nào *bắt buộc*, role nào *tùy chọn chấp nhận được*, role nào *thừa rõ ràng*).

### 2.2. Tập Dev cho Role Ablation (12–15 task chọn lọc)
Chọn 12–15 task tiêu biểu từ 4 nhóm trên (tách biệt hoàn toàn khỏi tập test cuối để tránh overfit ngưỡng) để chạy thí nghiệm `forced_roles` trong [l2_routing.yaml](../configs/levels/l2_routing.yaml#L38):
- Chạy đối chứng 5 cấu hình cố định trên từng task:
  1. `Minimal`: `[Coder, Tester]`
  2. `No-Analyst`: `[Planner, Coder, Tester, Reviewer]` (đặc biệt quan trọng khi đã có `artifacts.task` từ Macro!)
  3. `No-Planner`: `[Analyst, Coder, Tester, Reviewer]`
  4. `Standard-L1`: `[Analyst, Planner, Coder, Tester, Reviewer]`
  5. `Full-Security`: `[Analyst, Planner, Coder, Tester, Security Reviewer, Reviewer]`
- Ghi nhận cho mỗi cấu hình: `passed`, `rounds_completed`, `defect_found_by_reviewer`, `security_issue_found`, `total_tokens`, `wall_seconds`.

### 2.3. Bộ chỉ số đo độ tin cậy của Router (5 KPI chuẩn)
Mọi thay đổi về prompt, model decision (`NaceAI` vs `Claude`/`GPT`), `profile_floor` hay `late_gate` đều phải chấm trên đúng 5 chỉ số này:

| Nhóm | Chỉ số | Ý nghĩa & Mục tiêu đề xuất |
| --- | --- | --- |
| **1. Kỹ thuật** | **Schema Valid & Fallback Rate** | Tỷ lệ JSON hợp lệ ngay lượt 1 (`>= 98%`), `routing_fallback` (`< 2%`) |
| **2. Tuân thủ** | **Floor Override Rate** | Tỷ lệ Router tự ý bỏ role nằm trong `required_by_profile` (`0%` lý tưởng, `< 5%` chấp nhận) |
| **3. Ổn định** | **Self-Consistency (k=3–5 lần)** | Chạy cùng 1 task 3–5 lần: Jaccard trung bình giữa các lần chọn (`>= 0.90`) |
| **4. An toàn** | **Critical Miss Rate (False Negative)** | Tỷ lệ bỏ sót `Security Reviewer` ở task nhóm 3 hoặc bỏ sót `Reviewer`/`Planner` gây **FAIL** so với chạy đủ role (`< 5%`, riêng bảo mật mục tiêu `0%`) |
| **5. Hiệu quả** | **Cost Savings vs Full Catalog** | % token/thời gian tiết kiệm được so với chạy full 6 role mà không làm giảm pass rate (`>= 15–25%`) |

---

## 3. Các việc cần triển khai (theo thứ tự ưu tiên)

### Giai đoạn 1 — Đo baseline hiện tại (chưa sửa logic)
1. **Viết script kiểm định offline `scripts/eval/eval_router.py`**:
   - Nạp Golden Set (30–50 task), gọi trực tiếp `Router` (hỗ trợ chọn provider: `NaceAI drex` vs `9router Claude/GPT`), chạy lặp $k = 3$ lần mỗi task.
   - Xuất bảng 5 chỉ số: `fallback_rate`, `floor_override_rate`, `consistency_jaccard`, `precision/recall` từng role tùy chọn (`Analyst`, `Planner`, `Security Reviewer`, `Reviewer`), và ma trận nhầm lẫn cho từng role.
2. **So sánh Decision Model trên cùng Golden Set**:
   - Đối chiếu thẳng `NaceAI (drex-latest)` vs `Reasoning LLM` (ví dụ `claude-sonnet` / `gpt`) xem **bản thân model decision hay prompt/adapter** là nguyên nhân chính gây chọn sai.

### Giai đoạn 2 — Vá các điểm yếu đầu vào & adapter của Router
3. **Bổ sung tín hiệu giàu hơn trong `router_artifacts` ([l2_routing.py:387-395](../src/raac/collaboration/levels/l2_routing.py#L387-L395))**:
   - Đưa thêm `factors` (và tóm tắt `evidence` ngắn) của từng trục từ `requirement_profile` thay vì chỉ gửi mỗi 2 con số `(score, confidence)`.
   - Đưa cờ tường minh `has_structured_task: bool` (có `artifacts.task` + số lượng AC cố định từ Macro) để Router biết khi nào `Analyst` thực sự thừa.
   - Thay `role_costs` bằng **chi phí token trung vị thực đo** của từng role (tính từ log các run thật) thay vì `max_llm_calls` thô.
4. **Cải thiện adapter NaceAI cho Router ([naceai.py](../src/raac/llm/naceai.py))**:
   - Truyền rõ `required_by_profile` và tiêu chí cụ thể từng role (`has_structured_task`, `factors`, `role_costs`) vào câu hỏi của SystemOne; không hỏi Yes/No cho các role đã nằm sẵn trong `floor` (giảm xung đột và giảm `floor_overrides` về `0%`).
5. **Siết prompt [router.md](../registry/prompts/router.md) với tiêu chí bật/bỏ định lượng (Decision Rubric)**:
   - Thay mô tả chung chung bằng **quy tắc bật/bỏ rõ cho từng role** kèm 2–3 ví dụ ngắn (*few-shot* cho các ca dễ nhầm: task đã có AC từ Macro $\rightarrow$ bỏ Analyst; task chạm auth/upload/payment $\rightarrow$ bật Security Reviewer; task sửa 1–2 file độc lập $\rightarrow$ bỏ Planner).

### Giai đoạn 3 — Hiệu chỉnh `profile_floor` và `late_gate` bằng dữ liệu Ablation
6. **Chạy thí nghiệm Role Ablation (`forced_roles`) trên 12–15 task dev**:
   - Đo đóng góp thật của `Analyst`, `Planner`, `Security Reviewer`, `Reviewer` theo từng mức điểm `(C, T, S, A)` và theo `has_structured_task`.
7. **Hiệu chỉnh lại [configs/levels/l2_routing.yaml](../configs/levels/l2_routing.yaml)**:
   - **Tách `profile_floor` thành lưới an toàn thật sự** (chỉ khóa cứng những ca rủi ro cao đã chứng minh, ví dụ `S>=3 -> Security Reviewer` hoặc nâng `C/A` lên `>=4`, và **không** ép `Analyst` khi `has_structured_task=True` trừ khi `T>=4` hoặc `confidence < 0.5`) $\rightarrow$ trả lại không gian quyết định thật cho Router.
   - **Cân chỉnh `late_gate`** theo phân bố thực tế của patch (hoặc dựa thêm vào tỷ lệ pass test + không chạm `sensitive_path_patterns` + không sửa file ngoài `target_paths`).

### Giai đoạn 4 — Phòng vệ lúc chạy thật & Mở rộng sang Hub (L3) / Team Lead (L4)
8. **Chốt cơ chế giám sát & học từ sai sót (Router Audit Log)**:
   - Mỗi khi một task L2 **FAIL** (ở Tester, Reviewer hoặc Task Gate) mà Router trước đó đã *bỏ qua* 1 hoặc nhiều role (`skipped` không rỗng), ghi rõ cờ `routing_possible_under_allocation` vào log/summary để thống kê định kỳ tỷ lệ chọn thiếu role ngoài thực tế.
9. **Tái sử dụng cùng khung kiểm định cho L3 `Hub` và L4 `Team Lead`**:
   - Dùng lại cùng cấu trúc `scripts/eval/` để lập Golden Set cho quyết định điều phối của **Hub** (`next` + `reason` trên các trạng thái trung gian: sau Coder stall, sau test fail, sau Reviewer thiếu test) và **Team Lead** (`add`/`remove`/`replace` thành viên L4).

---

## 4. Checklist thực hiện

- [ ] **Bước 1 *(Dataset chung — `golden_labels.json`)***: Gán lớp nhãn `selected_roles` cho 30–50 task thuộc `bench_projects` (đủ 4 nhóm, trong cùng đợt gán nhãn RA) tại `data/eval/golden_labels.json`.
- [ ] **Bước 2 *(Hạ tầng chung — `scripts/eval/`)***: Viết `scripts/eval/eval_router.py` đo 5 KPI (`fallback`, `floor_override`, `consistency k=3`, `critical_miss`, `cost_savings`) và benchmark baseline giữa `NaceAI (drex)` và `Reasoning LLM`.
- [ ] **Bước 3 *(Code Router + `dev_projects` few-shot)***: Nâng cấp `router_artifacts` (`factors`, `has_structured_task`, chi phí token thực) trong [l2_routing.py](../src/raac/collaboration/levels/l2_routing.py), tối ưu [naceai.py](../src/raac/llm/naceai.py) bỏ hỏi trùng role thuộc `floor`, và thêm rubric + ví dụ lấy từ `dev_projects` vào [router.md](../registry/prompts/router.md).
- [ ] **Bước 4 *(Dataset riêng — `l2_role_ablation.csv` trên `dev_projects`)***: Chạy Role Ablation (`forced_roles`, 5 cấu hình) trên 12–15 task thuộc `dev_projects` để đo đóng góp thực của từng role tùy chọn.
- [ ] **Bước 5 *(Hiệu chỉnh cấu hình & đo lại trên `golden_labels.json`)***: Chỉnh ngưỡng `profile_floor` & `late_gate` trong [l2_routing.yaml](../configs/levels/l2_routing.yaml) từ số liệu Bước 4; chạy lại `eval_router.py` xác nhận 5 KPI đạt ngưỡng.
- [ ] **Bước 6 *(Dataset chung — `runs_4level.csv` + `utility.py`)***: Đối chiếu L2 end-to-end với L1 trong đợt chạy 4 level chung và ghi cờ `routing_possible_under_allocation` cho các ca L2 fail có bỏ role.
- [ ] **Bước 7 *(Dataset riêng — `hub_states.json` & `team_lead_states.json`)***: Trích trạng thái giữa vòng từ `llm.jsonl` của đợt chạy L3/L4 chung và nhân rộng cùng khung `scripts/eval/` sang kiểm định **Hub (L3)** và **Team Lead (L4)**.
