# Kế hoạch triển khai: Học máy cho Level Adaptation (ML Level Adapter)

Tài liệu này mô tả chi tiết những việc cần làm để nâng cấp `Adaptivity Controller` trong RAAC từ rule-based ([controller.py](../src/raac/orchestration/controller.py)) sang học máy (ML) nhằm chọn **level điều phối (`L1 | L2 | L3 | L4`) có chi phí tối ưu nhất mà vẫn đảm bảo chất lượng** cho từng task.

## Dữ liệu Dùng chung vs Dùng riêng (chống *data leakage*)
- **Dùng chung**:
  - **Kho task `bench_projects` + mẫu [benchmark105-v1.json](../data/tasks/benchmark105-v1.json)**: cùng nguồn dự án đã đóng băng Macro với [ra_reliability.md](./ra_reliability.md) và [router_reliability.md](./router_reliability.md).
  - **Bảng đối chứng 4 level `data/eval/runs_4level.csv`**: chạy ghép cặp L1/L2/L3/L4 **1 đợt duy nhất** rồi trích thẳng thành `data/ml/level_adapt_dataset.csv` (dùng chung kết quả này cho cả Báo cáo Benchmark 4 level và *Predictive Validity* của RA).
  - **Hàm mục tiêu [utility.py](../src/raac/benchmark/analysis/utility.py)**: dùng chung công thức $U(i, L)$ với Benchmark & Router Ablation.
- **Dùng riêng cho ML Level Adapt**:
  - **Tập trích xuất feature phẳng `data/ml/level_adapt_dataset.csv`**: sinh tự động từ `runs_4level.csv` + `tasks.json` + `requirement_profile.json` + `router_usage.py` (chỉ huấn luyện & LOPO-CV trên `bench_projects`, **không** trộn dữ liệu từ các run thử nghiệm cũ lệch config/model trên `dev_projects`).
  - **Tập kiểm chứng khóa kín `holdout_projects`** (1–2 project mới hoàn toàn): chỉ mở ra ở Bước 7 để đánh giá thực tế `strategy: ml` vs `rules` ngoài phân phối tập train.

---

## 1. Mục tiêu & Hàm mục tiêu (Objective Function)

### Vấn đề của rule-based hiện tại
- [controller.py](../src/raac/orchestration/controller.py) hiện chỉ dùng 4 ngưỡng cứng trên `(C, T, S, A)` (1–5) trong [configs/orchestration.yaml](../configs/orchestration.yaml).
- Các ngưỡng này được đặt thủ công (chưa hiệu chỉnh từ dữ liệu thực nghiệm), bỏ qua `confidence`, `factors` của `RequirementProfile`, và bỏ qua quy mô thực tế của task/codebase.

### Công thức mục tiêu đề xuất: Tối ưu chi phí có ràng buộc chất lượng
Không tối thiểu hóa chi phí thuần túy (vì L1 luôn rẻ nhất nếu không phạt nặng việc fail). Dùng kết hợp 2 biểu diễn nhất quán với nhau trong [utility.py](../src/raac/benchmark/analysis/utility.py):

1. **Hàm Utility liên tục** (dùng để chấm điểm các chiến lược và tối ưu quyết định):
   $$U(i, L) = Q(i, L) - \lambda \cdot \log\!\left(1 + \frac{\text{Cost}(i, L)}{C_{\text{ref}}}\right)$$
   - $Q(i, L) \in [0, 1]$: chất lượng kết quả của task $i$ ở level $L$ (tối thiểu là `1` nếu PASS cả MAS + Task Gate + kiểm chứng độc lập, `0` nếu FAIL; có thể mở rộng theo điểm evaluator).
   - $\text{Cost}(i, L)$: chi phí thực của task $i$ ở level $L$ (ưu tiên USD thực hoặc tổng token chuẩn hóa từ `scripts/analysis/router_usage.py`; có thể cộng trọng số `wall_seconds` nếu muốn tối ưu cả thời gian).
   - $C_{\text{ref}}$: chi phí trung vị của một task chuẩn (dùng để chuẩn hóa thang đo).
   - $\lambda \in [0.10, 0.25]$: hệ số đánh đổi chi phí. Khi chọn $\lambda$ đủ nhỏ hơn độ chênh giữa PASS và FAIL:
     - **Mọi level PASS luôn thắng level FAIL**.
     - **Giữa các level cùng PASS, level có chi phí thấp nhất tự động có $U$ cao nhất.**

2. **Chi phí kỳ vọng hiệu dụng** (dùng khi suy luận trực tiếp từ mô hình xác suất):
   $$\text{EffectiveCost}(x, L) = \frac{\hat{C}(x, L)}{\max\bigl(\hat{P}(\text{pass} \mid x, L),\; \varepsilon\bigr)}$$
   - Phản ánh đúng chi phí thực tế khi phải chạy lại task bị fail (ví dụ: L1 tốn \$0.30 nhưng chỉ pass 50% $\rightarrow$ chi phí kỳ vọng \$0.60, đắt hơn L2 tốn \$0.40 nhưng pass 95% $\rightarrow$ \$0.42).
   - Kèm ngưỡng an toàn $\hat{P}(\text{pass} \mid x, L) \ge \tau$ (ví dụ $\tau = 0.80$): trong các level đạt ngưỡng tin cậy, chọn level có $\text{EffectiveCost}$ nhỏ nhất (hoặc $\hat{U}$ lớn nhất); nếu không level nào đạt $\tau$, chọn level có $\hat{P}$ cao nhất.

---

## 2. Chiến lược xây dựng Dataset đáng tin cậy

### Nên dùng dataset có sẵn hay tự xây dựng?
**Khuyến nghị: kết hợp 2 tầng (Hybrid)** để vừa khớp 100% quy trình RAAC vừa bảo đảm độ tin cậy khoa học:

| Tầng | Nguồn dữ liệu | Quy mô mục tiêu | Vai trò |
| --- | --- | --- | --- |
| **Tầng 1 (Chính)** | 6–10 project chạy qua RAAC Macro $\rightarrow$ Micro (giống `course-seller`, `tank-battle`, `weather-dashboard`) | **60–120 task** $\times$ 4 level = **240–480 bản ghi** | Dữ liệu train & đánh giá chính, có đủ `RequirementProfile`, `TaskSpec`, `depends_on`, fullstack & đa ngôn ngữ |
| **Tầng 2 (Đối chứng)** | Trích mẫu từ tập có sẵn [benchmark105-v1.json](../data/tasks/benchmark105-v1.json) (SWE-bench) | **20–30 task** $\times$ 4 level = **80–120 bản ghi** | Kiểm chứng khách quan bằng bộ test ẩn chuẩn hóa (0% thiên vị tự chấm) |

### 5 nguyên tắc bắt buộc để dataset tự xây dựng đáng tin cậy
1. **Phân tầng đa dạng bài toán (Stratified Sampling)**: chia 6–10 project thành 4 nhóm rõ ràng, tránh lặp lại các app CRUD đơn giản:
   - *UI / Frontend tương tác*: game canvas, dashboard realtime, form phức tạp.
   - *Fullstack nghiệp vụ & bảo mật*: auth/RBAC, thanh toán/webhook, upload/media, quy trình duyệt.
   - *Thuật toán / State-machine / Concurrency*: scheduler, rate-limiter, rule engine, parser/compiler nhỏ.
   - *Brownfield (repo có sẵn)*: 2–3 repo mã nguồn mở nhỏ có bộ test thật, giao thêm feature hoặc sửa lỗi.
2. **Chạy ghép cặp công bằng (Paired Baseline)**:
   - Với mỗi task $T_k$, **đóng băng chung 1 snapshot workspace đầu vào** (cùng `tasks.json`, cùng `requirement_profile.json`, cùng trạng thái code trước $T_k$) rồi nhân bản thành 4 nhánh chạy độc lập cho `L1`, `L2`, `L3`, `L4`.
   - Tuyệt đối không dùng dữ liệu chỉ chạy 1 level/task làm dữ liệu huấn luyện (vì thiếu phản chứng *counterfactual* của 3 level còn lại).
3. **Chấm chất lượng độc lập (chống *self-grading bias*)**:
   - Không chỉ tin vào cờ `PASS` do chính agent tự viết test.
   - Mỗi task nên được xác nhận thêm bằng: (a) bộ acceptance checklist / test độc lập theo `ba_spec`, hoặc (b) chạy bộ test tổng hợp của cả 4 nhánh (cross-testing: lấy test do L3/L4 sinh ra chấm ngược lại code của L1/L2 để phát hiện *false-pass*!).
   - *Mẹo cực mạnh & miễn phí*: **Cross-level test evaluation** (dùng union bộ test của cả 4 level để kiểm tra từng bản code) giúp phát hiện ngay trường hợp L1 "viết test dễ để tự pass" mà không tốn công viết tay toàn bộ test!
4. **Cố định biến kiểm soát (Controlled Environment)**:
   - Khóa cứng `model`, `reasoning_effort`, `temperature`, `registry/VERSION`, `configs/*.yaml` trong suốt 1 đợt thu dữ liệu; lưu `provenance` hash vào từng dòng dữ liệu.
   - Chọn ngẫu nhiên 10–15 task chạy lặp 2 lần để đo độ nhiễu ngẫu nhiên (variance) của LLM.
5. **Chống rò rỉ dữ liệu (No Data Leakage)**:
   - Mọi bước chia train/validation/test bắt buộc dùng **Group Split theo `project_id`** (*Leave-One-Project-Out Cross-Validation*), không bao giờ chia ngẫu nhiên các task trong cùng 1 dự án vào cả train và test.

### Schema bảng dữ liệu huấn luyện (`data/ml/level_adapt_dataset.csv`)
Mỗi dòng ứng với 1 lần chạy `(project_id, task_id, level)`:
- **Định danh & kiểm soát**: `project_id`, `task_id`, `run_id`, `level`, `topology`, `model_profile_hash`, `registry_version`.
- **Feature nhóm A (`RequirementProfile`)**: `c_score`, `t_score`, `s_score`, `a_score`, `c_conf`, `t_conf`, `s_conf`, `a_conf`, `profile_max`, `profile_sum`, `profile_std`, `high_axes_count`, `c_nfactors`, `t_nfactors`, `s_nfactors`, `a_nfactors`, các cờ rủi ro từ `factors` (`has_security_risk`, `has_concurrency`, `has_integration`, `has_crosscutting`).
- **Feature nhóm B (Cấu trúc từ `TaskSpec` + `repo_snapshot`)**: `num_ac`, `num_contracts`, `num_target_paths`, `log_repo_files`, `existing_target_ratio`, `num_depends_on`, `task_kind`.
- **Kết quả quan sát (Labels / Outcomes)**: `mas_passed`, `gate_passed`, `cross_test_pass_rate`, `quality_score`, `prompt_tokens`, `cached_tokens`, `output_tokens`, `cost_usd`, `wall_seconds`, `llm_calls`, `rounds_completed`, `utility`.

---

## 3. Cách kết hợp `RequirementProfile` và Đặc trưng cấu trúc

### Vì sao cần thử nghiệm cả 2 nhóm?
- **`RequirementProfile` (Nhóm A — định tính từ LLM)**: nắm bắt tốt độ mơ hồ, rủi ro bảo mật, logic nghiệp vụ và tác động kiến trúc. Tuy nhiên thang điểm `1–5` khá thô và có dao động nhẹ giữa các lần gọi LLM.
- **Đặc trưng cấu trúc (Nhóm B — định lượng từ code, 0 token, 100% tất định)**: phân biệt các task có **cùng điểm `(C, T, S, A)`** nhưng khác nhau rất xa về quy mô và rủi ro hồi quy (ví dụ: tạo mới 30 file greenfield vs sửa đan xen trên repo đã có 120 file).

### Quy tắc gom gọn Nhóm B để tránh nhiễu / overfit (chỉ giữ 6–7 cột)
Thay vì đưa hàng chục cột đếm nhỏ lẻ, chỉ giữ các chỉ số tổng hợp ít tương quan:
1. `num_ac`: `len(acceptance_criteria_ids)` — độ lớn phạm vi cần kiểm thử.
2. `num_contracts`: `len(api_contract_ids) + len(data_model_ids) + len(nfr_ids) + len(constraint_ids)` — mật độ ràng buộc cần tuân thủ.
3. `num_target_paths`: `len(target_paths)` — độ rộng bề mặt chỉnh sửa.
4. `log_repo_files`: `log1p(repo_snapshot.file_count)` — độ lớn codebase hiện tại.
5. `existing_target_ratio`: `len(existing_target_files) / max(1, len(target_paths))` — `0.0` là tạo mới hoàn toàn (greenfield), `1.0` là sửa code cũ (rủi ro hồi quy cao).
6. `num_depends_on`: `len(depends_on)` — mức độ phụ thuộc các task trước trong DAG.
7. `task_kind`: mã hóa 4 loại (`bootstrap`, `feature`, `integration`, `hardening`).

### Cách quyết định có giữ Nhóm B hay không (Ablation Study)
Khi huấn luyện, luôn chạy so sánh 2 cấu hình trên cùng tập LOPO-CV:
- **Config A (`Profile-only`)**: chỉ dùng Nhóm A.
- **Config B (`Profile + Structural`)**: dùng Nhóm A + Nhóm B.
- Chỉ giữ Nhóm B trong bản triển khai cuối nếu **Config B vượt Config A ổn định** về Utility / Pass rate / Cost trên LOPO-CV; nếu không hơn, bỏ Nhóm B để mô hình gọn nhất.

---

## 4. Thiết kế Mô hình ML & Cơ chế Suy luận

### Tại sao KHÔNG phân lớp thẳng `x -> L` ngay từ đầu?
Phân lớp 4 lớp trực tiếp dễ bị lệch lớp (ví dụ L1 thắng 60–70% task dễ nên mô hình học thói quen luôn đoán L1) và phải train lại mỗi khi đổi hệ số chi phí $\lambda$.

### Kiến trúc khuyến nghị: Dự đoán `(Pass Probability, Expected Cost)` theo cặp `(x, L)`
Với quy mô 240–600 dòng `(task, level)`, dùng các mô hình tabular nhẹ, ít tham số và giải thích được:

1. **Mô hình 1 — Dự đoán xác suất đạt (`PassModel`)**:
   - Đầu vào: `[features(x), one_hot(L)]` (và có thể thêm tương tác đơn giản như `L × profile_max`, `L × s_score`).
   - Ứng viên so sánh: `LogisticRegression` (L2 regularization, có calibration), `RandomForestClassifier` (nông, `max_depth=3..4`), `HistGradientBoostingClassifier` / `LightGBM` (nông, `max_depth=3`, `min_samples_leaf=10`).
   - Đầu ra: $\hat{P}(\text{pass} \mid x, L) \in [0, 1]$ (đã hiệu chỉnh xác suất bằng Platt / Isotonic calibration nếu cần).

2. **Mô hình 2 — Dự đoán chi phí kỳ vọng (`CostModel`)**:
   - Mục tiêu: dự đoán $\log(1 + \text{Cost}(i, L))$ để tránh bị lệch bởi ngoại lệ.
   - Ứng viên so sánh: `Ridge`, `RandomForestRegressor` (nông), `LightGBMRegressor` (nông).
   - Đầu ra: $\hat{C}(x, L)$.

3. **Quy tắc chọn Level lúc chạy thật (`MLController`)**:
   - Tính $(\hat{P}_L, \hat{C}_L)$ cho cả 4 level $L \in \{\text{L1}, \text{L2}, \text{L3}, \text{L4}\}$.
   - Tính $\hat{U}(x, L)$ (hoặc chọn level có $\text{EffectiveCost}$ nhỏ nhất trong nhóm đạt $\hat{P}_L \ge \tau$).
   - Ghi lại bảng điểm dự đoán của cả 4 level vào `LevelDecision.rationale` để truy vết hoàn toàn minh bạch trong log và TUI/WebUI.
   - **Cơ chế an toàn (Fallback)**: nếu thiếu file model, lỗi đọc, hoặc độ tin cậy thấp $\rightarrow$ tự động quay về `raac-v2-rules`.

*(Giai đoạn sau khi hệ thống chạy liên tục nhiều dự án, có thể nâng cấp sang **Contextual Bandit** như LinUCB để cập nhật online mà không cần chạy đủ 4 level cho mọi task mới.)*

---

## 5. Kiến trúc tích hợp vào RAAC

Giữ nguyên cấu trúc 4 layer và interface hiện có, chỉ chạm các điểm tối thiểu:

1. **[src/raac/benchmark/analysis/utility.py](../src/raac/benchmark/analysis/utility.py)**:
   - Hiện thực hàm tính `compute_utility(quality, cost, *, lam, cost_ref)` và `effective_cost(cost, pass_prob)` dùng chung cho cả benchmark lẫn ML training.
2. **Script trích xuất & huấn luyện (`scripts/ml/`)**:
   - `scripts/ml/extract_dataset.py`: đọc `.raac/orchestration/state.json`, `tasks.json`, `requirement_profile.json`, `handoffs/*.json`, `results/<run_id>/result.json` và `scripts/analysis/router_usage.py` để xuất `data/ml/level_adapt_dataset.csv` tự động (0 copy tay).
   - `scripts/ml/train_level_adapter.py`: chạy LOPO-CV so sánh 5 baseline + Ablation Study (Config A vs B), in báo cáo metric và xuất artifact model đã đóng băng (`configs/models/level_adapter.json` hoặc `.joblib`) kèm metadata (`trained_at`, `dataset_sha256`, `feature_names`, `model_version`).
3. **[src/raac/orchestration/config.py](../src/raac/orchestration/config.py) & [configs/orchestration.yaml](../configs/orchestration.yaml)**:
   - Thêm 3 trường tùy chọn vào `ControllerRules`:
     - `strategy: Literal["rules", "ml"] = "rules"` (mặc định giữ `rules` cho đến khi model qua nghiệm thu).
     - `ml_model_path: str = ""`
     - `ml_cost_weight: float = 0.15` ($\lambda$) / `ml_min_pass_prob: float = 0.80` ($\tau$).
4. **[src/raac/orchestration/controller.py](../src/raac/orchestration/controller.py)**:
   - Giữ nguyên đầu ra `LevelDecision`.
   - Mở rộng `decide(profile, rules, *, profile_entry=None, task=None, repo_snapshot=None, ...)` để rút feature khi `rules.strategy == "ml"`, gọi bộ suy luận nhẹ, fallback về rule nếu thiếu model/feature.
   - Ghi `model_sha256` vào `provenance` của orchestration để đảm bảo tính tái lập.

---

## 6. Kế hoạch Đánh giá & Tiêu chí Thành công

### 5 phương án đối chứng (trên cùng tập LOPO-CV)
1. **`Always-L1`**: luôn chọn L1 (mốc chi phí thấp nhất).
2. **`Always-L3` / `Always-L4`**: luôn chọn level cao (mốc chất lượng cao nhất).
3. **`Rule-based RAAC v2`**: bộ rule hiện tại trong [controller.py](../src/raac/orchestration/controller.py).
4. **`ML Level Adapter`** (Config A `Profile-only` và Config B `Profile + Structural`).
5. **`Oracle` (Trần lý thuyết)**: biết trước kết quả cả 4 level và luôn chọn `argmax U(i, L)`.

### Chỉ số đánh giá chính
- **Pass Rate / Mean Quality** (không được giảm quá 2–3% so với `Always-L3/L4`, phải $\ge$ `Rule-based`).
- **Tổng Chi phí (USD / Token) & Thời gian** (tiết kiệm rõ rệt so với `Always-L3/L4` và tốt hơn `Rule-based`).
- **Mean Utility & Regret so với Oracle**: $\text{Regret} = \frac{1}{N} \sum_i \bigl(U(i, L_i^*) - U(i, \hat{L}_i)\bigr)$ càng gần `0` càng tốt.
- **Calibration error (Brier score / ECE)** của $\hat{P}(\text{pass} \mid x, L)$.

---

## 7. Checklist triển khai theo thứ tự

- [ ] **Bước 1 *(Hạ tầng chung — `utility.py`)***: Cài đặt `compute_utility` / `effective_cost` trong [utility.py](../src/raac/benchmark/analysis/utility.py) + unit test trong `tests/unit/`.
- [ ] **Bước 2 *(Pipeline trích xuất chung)***: Viết `scripts/ml/extract_dataset.py`, kiểm chứng trích xuất sạch từ log sẵn có (`course-seller`, `tank-battle`, `weather-dashboard`).
- [ ] **Bước 3 *(Phân vùng dữ liệu gốc)***: Chốt cứng 3 phân vùng `dev_projects` / `bench_projects` (+ 20–30 task [benchmark105-v1.json](../data/tasks/benchmark105-v1.json)) / `holdout_projects`; đóng băng config/model/Macro (`freeze`) sau khi RA, L2 và L4 ổn định.
- [ ] **Bước 4 *(Dataset chung — `runs_4level.csv`)***: Chạy thu dữ liệu đối chứng ghép cặp L1/L2/L3/L4 trên `bench_projects` từ cùng snapshot baseline, áp dụng cross-level test evaluation để lọc *false-pass*, và trích ra `data/ml/level_adapt_dataset.csv`.
- [ ] **Bước 5 *(Dataset riêng — `level_adapt_dataset.csv` trên `bench_projects`)***: Viết & chạy `scripts/ml/train_level_adapter.py` (LOPO-CV, Ablation Study Config A `Profile-only` vs Config B `Profile + Structural`, đối chiếu 5 baseline), đóng băng artifact model kèm metadata & hash.
- [ ] **Bước 6 *(Tích hợp RAAC)***: Tích hợp `strategy: ml` + fallback an toàn về `raac-v2-rules` + ghi `model_sha256` vào `provenance` trong [controller.py](../src/raac/orchestration/controller.py) & [config.py](../src/raac/orchestration/config.py) kèm unit test.
- [ ] **Bước 7 *(Dataset riêng — `holdout_projects`)***: Mở khóa `holdout_projects` (chưa từng dùng để tinh chỉnh hay train), chạy kiểm chứng end-to-end `strategy: ml` so sánh trực tiếp với `rules`.
