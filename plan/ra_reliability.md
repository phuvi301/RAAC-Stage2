# Kế hoạch kiểm chứng & nâng cao độ tin cậy của Requirement Analyzer (RA)

**Requirement Analyzer** ([src/raac/ra/analyze.py](../src/raac/ra/analyze.py), [requirement_analyzer.md](../registry/prompts/ra/requirement_analyzer.md)) là điểm gốc của toàn bộ chuỗi thích ứng trong RAAC: điểm 4 trục `(C, T, S, A)` và `confidence` của RA trực tiếp quyết định đầu vào cho **Adaptivity Controller (rule / ML)**, **L2 `profile_floor` & Router**, và **L4 Team Formation**. Nếu điểm RA bị nhiễu hoặc lệch hệ thống, toàn bộ các tầng phía sau sẽ bị kéo lệch theo.

Tài liệu này mô tả chi tiết những gì cần chuẩn bị và triển khai để đo lường, hiệu chỉnh và nâng cao độ tin cậy của RA.

## Dữ liệu Dùng chung vs Dùng riêng (chống *data leakage*)
- **Dùng chung**:
  - **Kho task & Golden Set `data/eval/golden_labels.json`** (40–60 task trích từ `bench_projects`): cùng 1 đợt đọc và chấm nhãn chung với [router_reliability.md](./router_reliability.md) — RA dùng lớp nhãn `(C, T, S, A)`.
  - **Bảng đối chứng 4 level `data/eval/runs_4level.csv`** (chung với [ml_level_adapt.md](./ml_level_adapt.md)): dùng ở Giai đoạn 4 để đo *Predictive Validity* (không phải chạy lại MAS riêng cho RA).
  - **Khung `scripts/eval/`**: dùng chung runner chấm KPI & so sánh model (`NaceAI` vs `9router`).
- **Dùng riêng cho RA**:
  - **Tập ví dụ Calibration Anchors**: chỉ trích từ **`dev_projects`** (tuyệt đối không lấy từ `bench_projects` để tránh làm `QWK` cao giả tạo).
  - **Log chạy lặp *Test-Retest* (`data/eval/ra_retest_runs.jsonl`)**: chỉ gọi riêng node RA $k = 3$–$5$ lần (chi phí rất nhỏ, tách khỏi đợt chạy MAS 4 level).

---

## 1. Các lỗ hổng độ tin cậy của RA hiện tại (từ code)

1. **Chấm 1 lượt duy nhất (Single-pass, chưa đo độ ổn định)**: [analyze.py](../src/raac/ra/analyze.py) gọi LLM đúng 1 lần; chưa biết nếu chấm lặp cùng 1 task 3–5 lần thì điểm có dao động hay không.
2. **Luật kiểm tra còn quá mỏng**:
   - `check_against()` chỉ kiểm tên `factors` có thuộc danh mục `AXIS_FACTORS[axis]` hay không — **không kiểm** các ID (`FR-n`, `AC`, `MOD-n`, `API-n`, `DM-n`, `CON-n`) nêu trong `evidence` có thực sự tồn tại trong đầu vào hay không.
   - `soft_checks()` ([analyze.py:94-110](../src/raac/ra/analyze.py#L94-L110)) chỉ ghi cảnh báo dạng chữ vào `checks` để người xem, **không ảnh hưởng đến điểm số, không hạ `confidence`, không kích hoạt chấm lại**.
3. **Thiên lệch chấm điểm đặc trưng của LLM (*Rating Biases*)**:
   - *Central tendency / score inflation*: LLM dễ dồn điểm vào mức 2–3 hoặc đẩy đều lên 3–4 khi thiếu ví dụ neo biên (*calibration anchors*).
   - *Halo effect*: một trục cao (vd. `S = 4`) dễ kéo theo các trục khác (`C`, `A`) tăng oan dù rubric cấm điều này.
4. **`confidence` tự báo cáo chưa được hiệu chỉnh**: LLM thường trả `confidence = 0.8–0.9` ngay cả trên các ca mơ hồ hoặc khi chấm lại ra điểm khác.
5. **Chưa kiểm chứng 2 chiều: đồng thuận với người (*Human Agreement*) và giá trị tiên đoán (*Predictive Validity*)**: chưa đo xem điểm `(C, T, S, A)` cao có thực sự đi kèm với tỷ lệ fail cao hơn, nhiều vòng retry hơn hoặc nhiều lỗi bảo mật/kiến trúc hơn khi chạy MAS hay không.

---

## 2. Những gì cần chuẩn bị trước khi cải thiện

### 2.1. Tập chuẩn chấm điểm RA (*RA Calibration Golden Set*) — 40 đến 60 task
Chọn 40–60 task đa dạng (tái sử dụng cùng tập dự án với [ml_level_adapt.md](./ml_level_adapt.md) và [router_reliability.md](./router_reliability.md)) sao cho mỗi trục `C, T, S, A` đều có đủ mẫu ở **cả 5 mức 1–5**, đặc biệt phải có **các ca phản chứng *halo effect***:
- `C thấp (1–2), S cao (4–5)`: ví dụ chỉnh cấu hình CORS/JWT/secret rotation — ít dòng code nhưng rủi ro bảo mật lớn.
- `C cao (4–5), S thấp (1–2)`: ví dụ thuật toán xếp lịch, game physics, parser phức tạp nhưng không chạm dữ liệu nhạy cảm.
- `T cao (4–5), A thấp (1–2)`: ví dụ logic phụ thuộc thời gian/animation/bên thứ ba khó test xác định nhưng nằm gọn trong 1 module.
- `A cao (4–5), C thấp (2)`: ví dụ thêm migration/contract API mới làm nền cho nhiều module sau nhưng bản thân task triển khai gọn.

**Quy trình gán nhãn chuẩn đáng tin cậy (Human Ground Truth)**:
- Ít nhất **2 thành viên trong nhóm chấm độc lập** cùng một bộ task dựa trên đúng rubric `RAAC_Official_4Axis_Rubric_v1.0.md` (không nhìn đáp án của LLM trước).
- Đo **Inter-Annotator Agreement** giữa 2 người chấm trước (QWK / Spearman); các ca lệch $\ge 2$ điểm thì thảo luận chốt nhãn đồng thuận (*adjudication*) và ghi lại lý do. Nhãn cuối này trở thành **chuẩn vàng** để đo RA — đồng thời chứng minh bản thân rubric là rõ ràng cho con người.

### 2.2. Bộ 5 chỉ số đo độ tin cậy chuẩn cho RA

| Nhóm | Chỉ số | Mục tiêu đề xuất |
| --- | --- | --- |
| **1. Chính xác so với người** | **Quadratic Weighted Kappa (QWK)** & **MAE** từng trục | `QWK >= 0.70`, `MAE <= 0.55` |
| **2. Chấp nhận được** | **Within-±1 Accuracy** (lệch tối đa 1 bậc) | `>= 90%` ở cả 4 trục |
| **3. Ổn định (Test-Retest)** | Chấm lặp $k = 3$–$5$ lần: **Exact Agreement** & **Std** | `Exact >= 80%`, `Std <= 0.35` |
| **4. Độc lập 4 trục** | Ma trận tương quan cặp `corr(C,T,S,A)` | Không có cặp nào bị dính `> 0.80` (chống *halo effect*) |
| **5. Giá trị tiên đoán** | Tương quan **Spearman $\rho$** giữa điểm RA và kết quả chạy MAS thật | `C` tương quan với token/rounds; `S` với lỗi Security Reviewer; `T` với số lần fail/retry Tester |

---

## 3. Các giải pháp cải thiện & lộ trình triển khai

### Giai đoạn 1 — Đo Baseline hiện tại (`scripts/eval/eval_ra.py`)
1. **Viết script `scripts/eval/eval_ra.py`**:
   - Chạy RA hiện tại trên 40–60 task Golden Set với $k = 3$ lần lặp mỗi task (và so sánh giữa các model khác nhau nếu có: `NaceAI drex`, `Claude`, `GPT`).
   - Xuất báo cáo chi tiết từng trục: `QWK`, `MAE`, `Within-±1`, `Exact Agreement`, phân phối điểm (phát hiện bias dồn điểm), ma trận tương quan 4 trục (phát hiện *halo effect*), và danh sách các task lệch $\ge 2$ điểm so với nhãn người.

### Giai đoạn 2 — Nâng chất lượng chấm đơn lượt (0 thêm chi phí hoặc chi phí rất thấp)
2. **Bổ sung Calibration Anchors (Few-shot) vào prompt [requirement_analyzer.md](../registry/prompts/ra/requirement_analyzer.md)**:
   - Thêm 3–4 ví dụ chuẩn ngắn gọn (lấy từ tập dev, **không** lấy từ tập test) minh họa rõ các ca đối lập *halo effect* (`C thấp / S cao`, `C cao / S thấp`, `A cao / C thấp`) và ranh giới giữa điểm `2 vs 3` và `3 vs 4` (vì đây là đúng ranh giới chuyển level L1/L2/L3/L4!).
3. **Nâng cấp kiểm tra cứng & grounding trong [analyze.py](../src/raac/ra/analyze.py)**:
   - **Evidence Grounding Check**: kiểm tra mọi mã ID (`FR-n`, `FR-n.ACm`, `NFR-n`, `MOD-n`, `API-n`, `DM-n`, `CON-n`, `ADR-n`) mà model trích dẫn trong `evidence` phải **tồn tại thật** trong `task`/`spec_context`/`architecture_context` (nếu bịa ID $\rightarrow$ trả về `rule_violations` bắt chấm lại).
   - **Nối `soft_checks()` với cơ chế phản hồi**: thay vì chỉ ghi log rồi bỏ qua, khi có mâu thuẫn nghiêm trọng (ví dụ `security_architecture` có mặt + từ khóa auth/payment mà chấm `S = 1`, hoặc có nhiều `API-n`/`DM-n` mà chấm `A = 1`), tự động kích hoạt **1 lần đối chất kiểm tra lại** (hoặc hạ `confidence` xuống `< 0.5` để đánh dấu rủi ro cho tầng dưới).
   - **Ràng buộc sàn tất định tối thiểu (Deterministic Sanity Floors — tùy chọn nhẹ)**: với các sự kiện 100% khách quan từ cấu trúc (như task chỉnh `security_architecture` / auth / secret thì `S >= 2`), ghi rõ `floor_applied` cạnh điểm gốc để giữ minh bạch.

### Giai đoạn 3 — Giảm dao động & Hiệu chỉnh `confidence` thật bằng Multi-Sample có chọn lọc
4. **Cơ chế Self-Consistency / Panel chọn lọc (`configs/ra.yaml`)**:
   - Thêm cấu hình tùy chọn `samples: 1 | 3` (hoặc `borderline_rescore: true`):
     - **Chế độ nhanh có điều kiện (khuyến nghị)**: chạy 1 lượt trước; chỉ tự động chạy thêm 2 lượt nữa (tổng $k = 3$) khi: (a) điểm rơi sát ngưỡng chuyển level (`max` hoặc `sum` chạm biên L1/L2/L3/L4), (b) có cảnh báo từ `soft_checks()`, hoặc (c) `confidence < 0.7`.
     - **Tổng hợp điểm**: lấy `median` làm điểm cuối mỗi trục.
     - **Hiệu chỉnh `confidence` thực nghiệm**: tính từ độ phân tán của $k$ lần chấm (vd. `3/3` trùng nhau $\rightarrow 0.95$; lệch 1 bậc $\rightarrow 0.70$; lệch $\ge 2$ bậc $\rightarrow 0.40$), thay vì tin con số tự báo cáo của LLM.
   - *(Mở rộng cho nghiên cứu)*: thử **Cross-Model Panel** (vd. 1 lượt `Claude` + 1 lượt `GPT`/`drex`) để đo xem có giảm thiên lệch riêng của từng họ model không.

### Giai đoạn 4 — Hiệu chỉnh Rubric bằng kết quả chạy MAS thực tế (*Empirical Calibration*)
5. **Đối chiếu điểm RA với dữ liệu chạy thật** (dùng chung bảng dữ liệu với [ml_level_adapt.md](./ml_level_adapt.md)):
   - Kiểm tra xem các task có `C >= 4` có thật sự tốn nhiều vòng/token hơn `C <= 2` không; `T >= 4` có thật sự làm Tester hay fail/retry hơn không; `S >= 3` có thật sự phát sinh cảnh báo từ `Security Reviewer` không.
   - Nếu một trục có tương quan yếu với thực tế ($\rho < 0.3$), cập nhật lại tiêu chí của đúng trục đó trong `RAAC_Official_4Axis_Rubric_v1.0.md` $\rightarrow$ phát hành `RAAC-4Axis-v1.1` và chạy đồng bộ qua `python -m raac.ra sync-rubric`.

---

## 4. Checklist thực hiện

- [ ] **Bước 1 *(Dataset chung — `golden_labels.json`)***: Tuyển 40–60 task từ `bench_projects` (đủ 5 mức + ca phản chứng *halo effect*, gán nhãn chung cùng đợt với Router); ít nhất 2 người chấm độc lập chốt nhãn `(C, T, S, A)` (đo QWK giữa người với người).
- [ ] **Bước 2 *(Hạ tầng chung + log Test-Retest riêng)***: Viết `scripts/eval/eval_ra.py` (trên khung `scripts/eval/` chung), chạy lặp $k = 3$ lần lưu vào `data/eval/ra_retest_runs.jsonl` và xuất 5 chỉ số baseline (`QWK`, `MAE`, `Within-±1`, `Exact Agreement`, `Axis Correlation`) cho `NaceAI (drex)` vs `9router`.
- [ ] **Bước 3 *(Code RA)***: Nâng cấp [analyze.py](../src/raac/ra/analyze.py) thêm **Evidence Grounding Check** (kiểm ID có thật) và nối `soft_checks()` với cơ chế chấm lại / hạ `confidence`.
- [ ] **Bước 4 *(Tập `dev_projects` riêng)***: Chọn 3–4 ví dụ Calibration Anchors từ **`dev_projects`** đưa vào [requirement_analyzer.md](../registry/prompts/ra/requirement_analyzer.md) và đo lại trên `golden_labels.json` (`bench_projects`).
- [ ] **Bước 5 *(Code RA)***: Thêm chế độ `borderline_rescore` ($k = 3$, lấy `median` + `confidence` thực nghiệm) vào [ra.yaml](../configs/ra.yaml) và [analyze.py](../src/raac/ra/analyze.py); đo lại chi phí vs độ ổn định.
- [ ] **Bước 6 *(Dataset chung — `runs_4level.csv`)***: Sau đợt chạy 4 level chung của [ml_level_adapt.md](./ml_level_adapt.md), đo **Predictive Validity** ($\rho$ giữa điểm RA và kết quả chạy thật), hiệu chỉnh rubric sang `v1.1` nếu cần.
