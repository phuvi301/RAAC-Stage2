# Tổng quan kế hoạch triển khai tiếp theo — RAAC

Thư mục `plan/` lưu kế hoạch chi tiết cho từng hạng mục lớn tiếp theo của framework RAAC. Tài liệu này phân tách rõ **dữ liệu / hạ tầng nào thu thập và dùng chung** (làm 1 lần cho nhiều hạng mục) và **dữ liệu nào phải tách riêng** (để đúng mục đích và tránh rò rỉ dữ liệu — *data leakage*).

---

## 1. Kiến trúc dữ liệu: Phân vùng gốc + Dùng chung vs Dùng riêng

### Quy tắc chia 3 phân vùng ngay từ đầu (chia theo `project_id`, chống *data leakage*)
Toàn bộ project thu thập được khóa cứng vào 3 phân vùng tách biệt:

| Phân vùng | Quy mô | Dùng để làm gì | Cấm dùng vào việc gì |
| --- | --- | --- | --- |
| **`dev_projects`** | 2–3 project (~20–30 task) | Chọn ví dụ few-shot / Calibration Anchors (RA, Router); chạy Role Ablation (`forced_roles`) hiệu chỉnh ngưỡng `profile_floor` & `late_gate`; debug L4 / Task Gate | **Không** dùng làm số đo đánh giá chính thức cuối cùng |
| **`bench_projects`** | 4–6 project (~50–80 task) + 20–30 task [benchmark105-v1.json](../data/tasks/benchmark105-v1.json) | Gán nhãn Golden Set (RA + Router); chạy đối chứng ghép cặp 4 level (L1–L4); huấn luyện & LOPO-CV cho ML Level Adapt; đo *Predictive Validity* cho RA | **Không** lấy ví dụ từ đây nhét vào prompt hoặc chỉnh tay ngưỡng rule |
| **`holdout_projects`** | 1–2 project mới hoàn toàn (~15–20 task) | Mở khóa ở bước cuối cùng để kiểm chứng end-to-end (`ML Level Adapt` vs `Rule-based` & L1–L4) | **Khóa kín** trong suốt quá trình tinh chỉnh & huấn luyện |

### A. Dữ liệu & công cụ THU THẬP DÙNG CHUNG (làm 1 lần, dùng cho nhiều mục)
1. **Kho Task đầu vào đóng băng (`data/eval/task_pool/`)**: đóng băng Macro (`tasks.json`, `ba_spec.json`, `solution_architecture.json`, snapshot workspace) cho cả 3 phân vùng trên + mẫu `benchmark105-v1.json`.
2. **Golden Set 2 lớp nhãn dùng chung (`data/eval/golden_labels.json`)**: trên 40–60 task của `bench_projects`, 2 người đọc và chấm **1 lần duy nhất** ra đồng thời nhãn `(C, T, S, A)` (cho RA) và nhãn `selected_roles` (cho Router).
3. **Đợt chạy đối chứng 4 level chung (`data/eval/runs_4level.csv`)**: chạy ghép cặp L1/L2/L3/L4 từ cùng snapshot trên `bench_projects` **1 đợt duy nhất**, phục vụ đồng thời 4 nơi:
   - Số liệu Benchmark 4 level cho Báo cáo ĐACN.
   - Dữ liệu huấn luyện & LOPO-CV cho **ML Level Adapt** (`level_adapt_dataset.csv`).
   - Đo *Predictive Validity* cho **Requirement Analyzer** (so điểm RA với kết quả chạy thật).
   - Audit chất lượng thực tế của **Router L2**, **Hub L3**, **Team Lead L4** và **Smart Task Gate**.
4. **Hạ tầng đo chung**: [utility.py](../src/raac/benchmark/analysis/utility.py), khung `scripts/eval/` (chạy lặp $k = 3$ lần, so `NaceAI` vs `9router`), và `scripts/ml/extract_dataset.py` (trích feature + chi phí thật từ `router_usage.py`).

### B. Dữ liệu DÙNG RIÊNG theo đặc thù từng hạng mục
- **RA (chỉ gọi node RA, không chạy MAS)**: log chạy lặp *Test-Retest* ($k = 3$–$5$ lần) + ví dụ neo lấy riêng từ `dev_projects`.
- **Router L2 — Role Ablation (`data/eval/l2_role_ablation.csv`)**: chạy 5 cấu hình `forced_roles` trên 12–15 task của **`dev_projects`** (vì đợt 4 level chung chỉ chạy L2 mặc định, không tách lẻ từng role).
- **Hub (L3) & Team Lead (L4) — Mid-run Decision States (`data/eval/hub_states.json`, `team_lead_states.json`)**: trích các trạng thái giữa vòng (`coder_stalled`, test fail, review thiếu test) từ `llm.jsonl` của đợt chạy L3/L4 chung để chấm quyết định điều phối động.
- **Tối ưu Token / Context (Layer 2)**: dùng trực tiếp log `results/chain-*/llm.jsonl` đã có sẵn để replay offline (0 chi phí gọi API).
- **Nghiệm thu cuối ML Level Adapt**: chạy trên **`holdout_projects`** tách biệt hoàn toàn.

---

## 2. Danh mục công việc & nguồn dữ liệu tương ứng

| # | Hạng mục | Dữ liệu dùng chung | Dữ liệu dùng riêng | Trạng thái hiện tại | Plan chi tiết |
| --- | --- | --- | --- | --- | --- |
| 1 | **Độ tin cậy Requirement Analyzer (RA)** | `golden_labels.json` (nhãn `C,T,S,A`), `runs_4level.csv` (*Predictive Validity*), khung `scripts/eval/` | `dev_projects` (Calibration Anchors), log *Test-Retest* $k=3$–$5$ (chỉ gọi RA) | Chấm 1 lượt LLM; chưa đo QWK với người, `soft_checks` mới ghi log | [ra_reliability.md](./ra_reliability.md) |
| 2 | **Kiểm chứng độ tin cậy Router (L2) & Decision Agents** | `golden_labels.json` (nhãn `selected_roles`), `runs_4level.csv` (audit), khung `scripts/eval/` | `l2_role_ablation.csv` (`forced_roles` trên `dev_projects`); `hub_states.json` & `team_lead_states.json` (trạng thái giữa vòng) | L2 đã chạy thật nhưng Router/Hub/Team Lead chưa đo độ tin cậy; floor/gate còn giả thuyết | [router_reliability.md](./router_reliability.md) |
| 3 | **ML Level Adaptation** | `runs_4level.csv` (trích thành `level_adapt_dataset.csv`), `utility.py` | `holdout_projects` (kiểm chứng cuối `strategy: ml` vs `rules`) | Đang dùng rule-based 4 ngưỡng cứng `(C,T,S,A)` | [ml_level_adapt.md](./ml_level_adapt.md) |
| 4 | **Hoàn thiện L4 (Dynamic Team Formation)** | `runs_4level.csv` (đối chứng với L1–L3) | 3–5 task đa trục nặng trên `dev_projects` để chạy thử & tinh chỉnh `l4_team_policy.py`; `team_lead_states.json` | Đã có Engine/Policy/Contracts và unit test mock, chưa kiểm chứng thực tế đầy đủ | *(chưa tách file)* |
| 5 | **Tối ưu Token, Context & Memory (Layer 2)** | — | Replay offline trên `results/chain-*/llm.jsonl` sẵn có (đo token trước/sau không tốn API) | Compaction & short-term memory cũ đã gỡ; Tester còn đọc file rải rác nhiều lượt | *(chưa tách file)* |
| 6 | **Hoàn thiện Task Gate & Độ ổn định Micro** | `runs_4level.csv` (đo thời gian gate & tỷ lệ reuse thực tế) | Các repo thực tế (`course-seller-copy`, `tank-battle-copy`) để kiểm chứng reuse & auto-retry | Đã có Smart Task Gate (reuse theo hash, lọc gói dirty, chạy song song) | *(chưa tách file)* |
| 7 | **Benchmark, Evaluator & Đối chứng 4 Level** | **Chính là nơi tạo `runs_4level.csv`** + `utility.py` | Tập đối chứng khách quan từ `benchmark105-v1.json` (có test ẩn chuẩn SWE-bench) | Đã có sandbox/runner; `utility.py` còn trống; chưa chạy đối chứng đủ L1–L4 | *(chưa tách file)* |
| 8 | **Tài liệu & Tổng hợp số liệu Báo cáo ĐACN** | Toàn bộ bảng kết quả từ `runs_4level.csv`, `scripts/eval/` và `router_usage.py` | — | Cập nhật rải rác trong `docs/` và `results/` | *(chưa tách file)* |

---

## 3. Trình tự triển khai để tận dụng tối đa dữ liệu chung

1. **Chặng 1 — Dựng kho task & phân vùng `dev` / `bench` / `holdout`** + chốt `utility.py` và khung `scripts/eval/`.
2. **Chặng 2 — Tinh chỉnh trên `dev_projects` + log lịch sử (chưa chạm `bench`/`holdout`)**:
   - Chấm 1 lượt `golden_labels.json` trên `bench_projects` (dùng chung cho RA & Router).
   - Đo baseline & cải thiện RA (chỉ gọi node RA) và Router L2 (chạy `l2_role_ablation.csv` trên `dev_projects`); kiểm chứng L4 và tối ưu Token/Task Gate trên `dev_projects` / replay offline.
3. **Chặng 3 — Đóng băng cấu hình & chạy 1 đợt đối chứng 4 level trên `bench_projects` (`runs_4level.csv`)**:
   - Dùng 1 lần chạy này cho cả Báo cáo Benchmark 4 level, *Predictive Validity* của RA, trích trạng thái giữa vòng cho Hub/Team Lead, và tạo thẳng dataset cho ML Level Adapt.
4. **Chặng 4 — Huấn luyện ML trên `bench_projects` (LOPO-CV) & mở khóa `holdout_projects`** để kiểm chứng end-to-end cuối cùng rồi chốt báo cáo.
