# L4 Adaptive Team Formation: bản thiết kế

| | |
|---|---|
| Ngày | 2026-12-07 |
| Trạng thái | Bản nháp, đã dùng để lập kế hoạch theo yêu cầu của người dùng, chờ cả nhóm duyệt. Đã có code, mới kiểm chứng bằng LLM giả. |
| Nguồn chân lý | `Proposal_DACN.pdf`: mục 2, 3.4, 6.2 (Bảng 1), 6.5 |
| Tham khảo | Báo cáo tổng hợp 18 công trình (`main.pdf`, 2026-12-01), mục 3.2 và 5 |
| Thay cho | `docs/l4_spec.md` (bản nháp 2026-11-25) |

Trong tài liệu, **[Bạn chốt]** là điều người dùng đã quyết định. **[Đề xuất]** là lựa chọn của người viết, có thể sửa khi duyệt.

## 1. Mục đích

L4 lập một đội riêng cho từng task và thay đổi đội đó khi kết quả chạy cho thấy cần thay đổi. Đây là mức cao nhất trong thang L1–L4. Nghiên cứu cần L4 để trả lời câu hỏi: quyền thay đổi đội nhóm đem lại lợi ích gì so với L2 và L3, và tốn thêm bao nhiêu.

### L4 khác các mức dưới ở đâu

| Quyền | L2 | L3 | L4 |
|---|---|---|---|
| Bật hoặc bỏ vai trò có sẵn | Có | Có | Có |
| Đổi luồng trao đổi và số vòng | Không | Có | Có |
| **Đưa vào đội một vai trò chưa từng được khai báo, bỏ hoặc thay nó giữa chừng** | Không | Không | **Có** |

Một run chỉ thể hiện được quyền riêng của L4 khi đội có ít nhất một vai trò mới. Bật Security Reviewer không được tính, vì L2 đã khai báo sẵn vai trò này.

### Mục tiêu

1. Team Lead lập được đội có vai trò mới, phù hợp với task.
2. Sau mỗi vòng chưa đạt, Team Lead có thể giữ, thêm, bớt hoặc thay thành viên dựa trên kết quả vừa quan sát.
3. Mọi quyết định đều được code kiểm tra. Quyết định sai không làm hỏng run.
4. Mọi run đều dừng trong giới hạn đã đặt.
5. Log đủ để thấy đội trước và sau mỗi lần đổi, lý do đổi và đóng góp của từng vai trò mới.

### Những kết quả coi như thất bại

- Vai trò mới chỉ là vai trò cũ mang tên khác.
- L4 báo đạt trong khi test hoặc Reviewer chưa đạt.
- Team Lead loại được người đang chặn để cho qua.
- L1, L2 hoặc L3 thay đổi hành vi vì có L4.

### Ngoài phạm vi

- Nhiều Coder chạy song song, gộp patch, xử lý xung đột.
- Controller tự chọn L4; nâng level giữa chừng.
- Giữ đội hoặc vai trò qua nhiều task; học từ các run trước.
- LLM tự định nghĩa quyền tool, định dạng đầu ra hoặc graph.
- Thêm một LLM phản biện đội hình.
- Resume L4 giữa chừng. Chạy lại từ đầu, giống L1 và L2 khi chạy local.

## 2. Các cách đã cân nhắc

| Cách | Vai trò mới đến từ đâu | Đánh đổi |
|---|---|---|
| A. Kho dự bị | Chọn từ các vai trò viết sẵn | Ổn định, nhưng khó tách khỏi "L2 với danh mục lớn hơn" |
| **B. Tạo theo khuôn** | Team Lead viết chuyên môn; khuôn ấn định quyền và đầu ra | Đúng ý "vai trò mới phát sinh"; kết quả dao động hơn A |
| C. Tự do hoàn toàn | LLM định nghĩa cả quyền tool và luồng chạy | Linh hoạt nhất; khó kiểm soát, trái quy tắc không để LLM tạo graph |

**[Bạn chốt]** Chọn B và giữ định nghĩa L4 của Proposal, không theo thang của báo cáo tổng hợp (báo cáo xếp hình thành đội nhóm vào L3).

## 3. Cách hoạt động

```
              ┌───────────────────────────────────────────────┐
              ▼                                               │ chưa đạt và còn vòng
Team Lead → [Analyst, Planner, Cố vấn] → Coder → Tester → [người rà soát] → Reviewer
                                                     │                        │
                                                     └─ test lỗi: bỏ qua rà soát, về Team Lead
                                                                              │ đạt, hoặc hết vòng
                                                                              ▼
                                                                           Kết thúc
```

Một **vòng** bắt đầu khi Team Lead đưa ra quyết định và chứa đúng một lượt Coder. Trước vòng 1, Team Lead lập đội. Trước vòng 2 và vòng 3, Team Lead xem kết quả rồi quyết định lại.

Các thành viên chạy lần lượt. TheBotCompany, hệ thống tham chiếu của L4, cũng chạy worker tuần tự.

### Ví dụ

Task: chuyển bảng đơn hàng sang schema mới mà không mất dữ liệu cũ.

| Vòng | Quyết định của Team Lead | Kết quả |
|---|---|---|
| 1 | Analyst, Planner, **Cố vấn di trú dữ liệu** (mới), Coder, Tester, Reviewer | Test lỗi: các dòng cũ có cột `status` rỗng bị loại |
| 2 | Thay Coder bằng **Coder chuyên migration** (mới), thêm **Người rà soát tính toàn vẹn dữ liệu** (mới). Chạy từ Coder | Test qua; người rà soát chặn vì rollback làm mất cột, có chỉ ra file và dòng |
| 3 | Giữ nguyên đội | Test qua, mọi người rà soát duyệt, kết thúc PASS |

Run này dùng 3 vai trò mới (hết hạn mức) và đổi đội một lần sau khi lập.

## 4. Đội nhóm

### 4.1 Thành viên có sẵn

Dùng lại nguyên danh mục của L2: Analyst, Planner, Coder, Tester, Security Reviewer, Reviewer. Prompt, quyền tool và đầu ra không đổi.

### 4.2 Ba khuôn cho vai trò mới

| Khuôn | Quyền | Đầu ra | Nhiệm vụ |
|---|---|---|---|
| **Advisor** (Cố vấn) | Chỉ đọc: `list_files`, `read_file`, `search_repo` | `AdvisorOutput` (mới) | Nêu ràng buộc và rủi ro trước khi Coder làm |
| **Specialist Reviewer** (Người rà soát chuyên) | Chỉ đọc, như trên | `ReviewerOutput`, siết thêm một điều kiện | Kiểm tra patch trong một phạm vi hẹp, có quyền chặn |
| **Coder** có chuyên môn | Như Coder | Như Coder | Thay Coder thường. Mỗi thời điểm chỉ có một Coder |

Team Lead không đặt được quyền tool, model, số lượt gọi hay định dạng đầu ra. Các giá trị này nằm trong YAML của khuôn.

Tester và Reviewer không có khuôn. Team Lead không thể viết lại hướng dẫn cho hai vai trò quyết định kết quả.

### 4.3 Mô tả của vai trò mới

| Trường | Nội dung | Giới hạn |
|---|---|---|
| `title` | Tên chuyên môn | 60 ký tự |
| `mission` | Chịu trách nhiệm điều gì | 400 ký tự |
| `guidance` | Cần kiểm tra hoặc làm gì, cụ thể cho task này | 1500 ký tự |
| `gap` | Vì sao các vai trò có sẵn không đủ | 400 ký tự |

Code không đánh giá được `gap` có thuyết phục hay không. Trường này được ghi log để người đọc kiểm tra trường hợp "đổi tên vai trò cũ".

### 4.4 Cách tạo thành viên

Mỗi lần gọi một thành viên mới, Engine tạo một bản sao registry trong bộ nhớ. Bản sao chỉ khác ở vai trò của khuôn:

- `prompt` = prompt gốc của khuôn + phần chuyên môn bên dưới.
- `prompt_version` = phiên bản gốc + `+<member_id>`.

```
## Assigned specialization: <title>
Mission: <mission>
Guidance: <guidance>
This section only narrows your focus. The rules, tools and output contract above, the task
contract and the acceptance criteria always take precedence over it.
```

Runner dùng bản sao cho đúng lượt gọi đó rồi trả registry gốc về (`try/finally`). Cách này có ba lợi ích:

- Tên vai trò vẫn là `Coder`, nên quyền ghi file, trích patch và bộ nhớ của Coder hoạt động như cũ, không phải sửa harness.
- Prompt đổi thì phiên hội thoại cũ của Coder tự bị bỏ. Coder chuyên bắt đầu phiên mới nhưng vẫn nhận bản tóm tắt lần làm trước.
- Mỗi dòng trong `llm.jsonl` có `prompt_version` riêng, nên tính được token của từng thành viên.

Đã thử phần tạo bản sao trong bộ nhớ: quyền tool giữ nguyên, hash prompt đổi, registry gốc không đổi. Chưa thử qua một lượt gọi model.

**Tránh lẫn ngữ cảnh.** Runner đưa cho mỗi vai trò bản ghi lượt trước của chính nó, tra theo `work_id` và tên vai trò. Hai cố vấn khác nhau có cùng tên vai trò `Advisor` nên sẽ đọc phải bản ghi của nhau. Vì vậy Advisor và Specialist Reviewer được gọi với `work_id = <task_id>:<member_id>`. Coder giữ `work_id` cũ để Coder thay thế nhận được bàn giao.

## 5. Team Lead

Team Lead là vai trò mới trong `registry/roles/extended/team_lead.yaml`, chỉ đọc, tối đa 6 lượt gọi model mỗi quyết định.

**ID phải là `team_lead`, không dùng `team_manager`.** `DECISION_ROLES` trong `src/raac/llm/config.py` đang xếp `team_manager` vào nhóm model ra quyết định. Nhóm này có thể trỏ tới NaceAI, vốn chỉ trả lựa chọn và không viết được mô tả vai trò. Checklist tuần 9 gọi phần này là "Team Manager"; hai tên chỉ cùng một thành phần.

### 5.1 Team Lead nhận gì

| Thông tin | Vòng 1 | Vòng 2–3 |
|---|---|---|
| Task, tiêu chí nghiệm thu | Có | Có |
| Requirement Profile (C, T, S, A; T cao = khó kiểm chứng) | Có | Có |
| Danh mục vai trò, ba khuôn, chi phí tối đa mỗi vai trò | Có | Có |
| Vai trò bắt buộc theo profile | Có | Có |
| Số vòng và số vai trò mới còn lại | Có | Có |
| Đội hiện tại kèm mô tả | | Có |
| Báo cáo test rút gọn, các lỗi chặn, vướng mắc Coder nêu | | Có |

### 5.2 Team Lead trả gì

Team Lead trả về **toàn bộ đội mong muốn**, không trả danh sách thao tác. Code so với đội cũ để suy ra thêm, bớt, thay. Nhờ vậy không có trường hợp áp dụng dở dang.

```json
{
  "action": "run",
  "team": [
    {"id": "analyst", "role": "Analyst", "brief": null},
    {"id": "planner", "role": "Planner", "brief": null},
    {"id": "data_migration_advisor", "role": "Advisor", "brief": {
      "title": "Cố vấn di trú dữ liệu",
      "mission": "Nêu các ràng buộc để không mất dòng dữ liệu cũ khi đổi schema.",
      "guidance": "Đọc các migration hiện có. Tìm cột cho phép rỗng và giá trị mặc định...",
      "gap": "Planner chia bước triển khai, không khảo sát dữ liệu cũ."}},
    {"id": "coder", "role": "Coder", "brief": null},
    {"id": "tester", "role": "Tester", "brief": null},
    {"id": "reviewer", "role": "Reviewer", "brief": null}
  ],
  "order": ["analyst", "data_migration_advisor", "planner", "coder", "tester", "reviewer"],
  "reason": "Rủi ro chính là dữ liệu cũ, không phải logic mới.",
  "evidence": ["profile: architecture_impact=4", "AC2"]
}
```

- `team` là ai thuộc đội. Đây là quyết định riêng của L4.
- `order` là ai chạy trong vòng này và theo thứ tự nào. Đây là quyền kế thừa từ L2 và L3.
- Người đầu tiên trong `order` là người nhận phản hồi của vòng trước. Muốn làm lại kế hoạch thì đặt Planner lên đầu, muốn sửa thẳng thì bắt đầu từ Coder.
- `action: "stop"` kết thúc sớm khi chạy thêm không có ích. Khi đó `team` và `order` để rỗng. Dừng sớm không bao giờ cho kết quả PASS.

Tách `team` và `order` giúp log phân biệt "thay đổi đội" với "bỏ qua vai trò trong vòng này".

### 5.3 Kiểm tra quyết định

**Lớp 1: quy tắc không phụ thuộc trạng thái**, nằm trong schema pydantic `TeamLeadOutput`. Nếu sai, runner đã có sẵn cơ chế gửi lại lỗi cho model sửa một lần.

1. `id` là chữ thường, số, gạch dưới, không trùng nhau. `id` của vai trò có sẵn là cố định (`analyst`, `security_reviewer`…). Vai trò mới không được dùng các `id` đó.
2. Advisor và Specialist Reviewer bắt buộc có `brief`. Coder có thể có. Các vai trò khác không được có.
3. Đội có đúng một Coder, một Tester, một Reviewer. Mỗi vai trò có sẵn khác xuất hiện tối đa một lần.
4. `order` chỉ chứa thành viên của đội, không lặp, và phải có Coder, Tester cùng mọi người rà soát trong đội.
5. Thứ tự các nhóm: chuẩn bị (Analyst, Planner, Advisor) → Coder → Tester → rà soát (Security Reviewer, Specialist Reviewer) → Reviewer. Trong nhóm chuẩn bị, thứ tự tự do nhưng Analyst phải trước Planner.

**Lớp 2: quy tắc phụ thuộc trạng thái**, nằm trong hàm `check_team_decision` (`l4_team_policy.py`).

6. Tổng số vai trò mới đã tạo trong run không quá `max_new_roles`. Thay hoặc bỏ không hoàn lại lượt.
7. `brief` của một `id` đã tạo không được đổi. Muốn đổi thì tạo `id` mới và tính thêm một lượt.
8. **Người đang chặn không được rời đội.** Lỗi chặn còn hiệu lực đến khi chính người đó duyệt, kể cả khi ở giữa có một vòng test lỗi và không ai rà soát.
9. Vai trò mà Requirement Profile bắt buộc phải có trong đội. Ở vòng 1 vai trò đó phải chạy. Dùng lại `profile_floor` và bộ ngưỡng của L2.
10. Nếu Analyst chạy lại sau vòng 1 thì Planner cũng phải chạy lại, vì kế hoạch cũ đã lỗi thời.
11. Không được `stop` trước vòng 1.

**Khi không hợp lệ**, toàn bộ quyết định bị bỏ, không áp dụng một phần:

| Thời điểm | Dùng thay |
|---|---|
| Lập đội | Đội mặc định: Analyst, Planner, Coder, Tester, Reviewer và các vai trò profile bắt buộc, chạy hết theo thứ tự chuẩn |
| Giữa chừng | Giữ đội hiện tại, chạy từ Coder trở đi |

Cả hai đều ghi `source: "fallback"` và không được tính là quyết định thích ứng. Trường hợp này áp dụng khi model trả sai định dạng sau lần sửa hoặc lời gọi Team Lead lỗi. Riêng hết ngân sách token và lỗi workspace vẫn dừng run như ở các level khác.

## 6. Trao đổi giữa các thành viên

| Người nhận | Nhận gì ngoài task và tiêu chí nghiệm thu |
|---|---|
| Analyst | Từ vòng 2: phản hồi vòng trước |
| Advisor | Phân tích và kế hoạch, nếu đã có. Từ vòng 2: phản hồi vòng trước |
| Planner | Phân tích và lời khuyên, nếu đã có. Từ vòng 2: phản hồi vòng trước |
| Coder, vòng 1 | Phân tích, kế hoạch, lời khuyên |
| Coder, vòng 2–3 | Như trên, cộng báo cáo test, mọi lỗi chặn, patch trước |
| Tester | Phân tích, hợp đồng giao diện trong kế hoạch, patch |
| Người rà soát, Reviewer | Phân tích, kế hoạch, patch, báo cáo test, báo cáo của Coder |

**[Đề xuất] Kiểm chứng độc lập.** Tester, người rà soát và Reviewer không nhận lời khuyên của Advisor, lý do lập đội hay ý kiến của nhau. Riêng người rà soát chuyên thấy chuyên môn được giao cho mình.

**Lời khuyên không phải yêu cầu.** Gói lời khuyên gửi cho Planner và Coder kèm ghi chú: chỉ để tham khảo, hợp đồng task và tiêu chí nghiệm thu được ưu tiên. Advisor không thêm được tiêu chí nghiệm thu. `AdvisorOutput` gồm `summary` và tối đa 8 mục `advice`, mỗi mục có `point` và `evidence` (file hoặc mã tiêu chí).

**Muốn chặn phải có vị trí.** Lỗi `blocker` của Specialist Reviewer bắt buộc có `file`, và có `line` khi lỗi gắn với một dòng cụ thể. Thiếu `file` là sai định dạng. Quy tắc này chống trường hợp AgentVerse gặp: agent đúng bị góp ý sai của đồng đội làm đổi ý.

**Lưu ý khi viết code.** Từ vòng 2, Coder tiếp tục phiên hội thoại cũ và chỉ nhận một số trường cố định (`_coder_followup_message`). Lời khuyên và lỗi chặn từ nhiều người rà soát phải nằm trong `incoming_message.content`. Nếu chỉ để trong `artifacts`, Coder sẽ không thấy. Cũng không đặt cùng một giá trị ở cả hai nơi, vì `prepare_role_request` sẽ thay bản trong `incoming_message` bằng một tham chiếu tới trường đã bị bỏ.

## 7. Kết thúc

**PASS do code quyết định**, cần đủ ba điều kiện trên cùng một patch:

1. Test đạt theo `tests_passed`.
2. Reviewer duyệt và phủ hết tiêu chí nghiệm thu.
3. Mọi Security Reviewer và Specialist Reviewer trong đội đều duyệt.

| Tình huống | Bước tiếp | Kết quả nếu kết thúc |
|---|---|---|
| Đủ ba điều kiện | Kết thúc | `completed`, PASS |
| Test lỗi do sản phẩm, còn vòng | Bỏ qua rà soát, về Team Lead | |
| Test lỗi do sản phẩm, hết vòng | Vẫn chạy rà soát rồi kết thúc | `completed_with_failures`, REJECT |
| Test lỗi do chính bài test | Chạy rà soát. Mọi người duyệt thì kết thúc, có người chặn và còn vòng thì về Team Lead | `completed_with_failures`, REJECT |
| Có người chặn, còn vòng | Về Team Lead | |
| Có người chặn, hết vòng | Kết thúc | `rejected`, REJECT |
| Team Lead chọn dừng | Kết thúc | REJECT, `stop_reason: lead_stopped` |
| Không chạy được test, không phải do sản phẩm | Kết thúc | `aborted` |
| Lỗi agent, hết token, hết giờ | Kết thúc | `aborted` |

Các quy tắc về test và rà soát giống L2, dùng chung hàm trong `role_verdicts.py`. Khác một điểm: sản phẩm lỗi đến mức không chạy được test ở vòng cuối thì L4 ghi REJECT theo bảng trên, còn L2 ghi `aborted`.

## 8. Giới hạn

`configs/levels/l4_team_formation.yaml`:

```yaml
version: l4-team-formation-v1
level: L4
topology: team-formation
max_rounds: 3
hard_max_rounds: 3
max_new_roles: 3
profile_floor:            # cùng giá trị với configs/levels/l2_routing.yaml
  min_confidence: 0.5
  rules:
    - {id: C>=3, axis: complexity, min_score: 3, require: [Planner]}
    - {id: T>=3, axis: testability, min_score: 3, require: [Analyst, Reviewer]}
    - {id: S>=3, axis: security, min_score: 3, require: [Security Reviewer, Reviewer]}
    - {id: A>=3, axis: architecture_impact, min_score: 3, require: [Planner, Reviewer]}
```

- Không cần tham số riêng cho số lần đổi đội. Team Lead chỉ được gọi trước mỗi vòng, nên có tối đa 3 lần gọi và 2 lần đổi sau khi lập đội.
- Một vòng có tối đa 9 thành viên (6 có sẵn, 3 mới). Một run có tối đa 31 bước, dưới mức 40 mà Engine cho phép với 3 vòng.
- Ngân sách token và thời gian dùng chung cho cả run, tính cả Team Lead. Đổi đội không đặt lại ngân sách.
- Các con số là điểm khởi đầu, cần chỉnh sau khi chạy với model thật.

## 9. Log và kết quả

**Sự kiện mới trong `llm.jsonl`:**

| Sự kiện | Nội dung |
|---|---|
| `team_formed` | Đội đầu tiên, thứ tự chạy, lý do, căn cứ, `source` |
| `team_changed` | Đội trước và sau; danh sách thêm, bớt, thay; lý do, căn cứ |
| `round_planned` | Thứ tự chạy của vòng, kể cả khi đội không đổi |
| `team_decision_rejected` | Các quy tắc bị vi phạm |

Coder được thay ghi là `replaced`. Các vai trò khác ghi là thêm hoặc bớt.

**Trong `result.json`** có thêm:

- `team`: đội cuối cùng.
- `team_history`: mọi quyết định theo vòng, kèm `source`.
- `created_roles`: mỗi vai trò mới gồm `id`, khuôn, mô tả đầy đủ, hash prompt và các vòng đã chạy. Registry không chứa các vai trò này, nên đây là nơi duy nhất để tái lập run.
- `formation_used`: `true` khi có ít nhất một vai trò mới đã chạy. Dùng để tách các run L4 thực chất hoạt động như L3.

**Đo đóng góp của vai trò mới.** `iterations` ghi `member_id` cho từng lượt, nên đếm được số lời khuyên, số lỗi chặn và số lỗi chặn đã được sửa ở vòng sau. Token lấy từ `llm.jsonl` theo `prompt_version`. Chi phí lập đội là tổng token của `team_lead`. Đợt này chỉ ghi dữ liệu, chưa viết script phân tích.

## 10. Thay đổi trong code

### Phần chính

| File | Thay đổi |
|---|---|
| `registry/roles/extended/{team_lead,advisor,specialist_reviewer}.yaml` và prompt tương ứng | Ba vai trò mới |
| `registry/VERSION` | `0.27.5` → `0.28.0` |
| `src/raac/common/agent_contracts.py` | `TeamLeadOutput`, `AdvisorOutput`, `SpecialistReviewOutput`, đăng ký ba vai trò |
| `src/raac/collaboration/state.py` | Thêm `team_raw`, `team`, `advice`, `member_review`, `team_reviews` |
| `src/raac/collaboration/engine.py` | `invoke_agent` nhận thêm thành viên tùy chọn: thay prompt và `work_id` (mục 4.4); xử lý `member_review` như `review` |
| `src/raac/collaboration/levels/l4_team_policy.py` (mới) | Cấu hình, kiểm tra quyết định |
| `src/raac/collaboration/levels/l4_team_formation.py` | Graph, kết quả |
| `src/raac/collaboration/levels/__init__.py` | Export L4 |
| `configs/levels/l4_team_formation.yaml` | Mục 8 |
| `src/raac/mas_cli.py` | Chạy L4 qua Engine như L1 và L2, chuyển tiếp sự kiện mới, bỏ `_mock_local` |

**Graph cố định, đường đi thay đổi.** Graph khai báo trước một node cho mỗi vai trò: `team_lead`, `analyst`, `planner`, `advisor`, `coder`, `tester`, `security_reviewer`, `specialist_reviewer`, `reviewer`, `finish`. Sau mỗi node, code đọc `order` để chọn node kế tiếp. `advisor` và `specialist_reviewer` có thể quay lại chính nó khi có nhiều thành viên cùng khuôn. LLM không tạo node hay cạnh nào.

Các node của L2 là hàm cục bộ bên trong `build_graph`, không gọi lại được từ ngoài. L4 viết node riêng và dùng lại các hàm chung (`role_verdicts`, `retry_artifacts`, `compact_test_report`, `profile_floor`). Không refactor L2 trong đợt này.

### Nơi chọn và hiển thị level

| File | Thay đổi |
|---|---|
| `src/raac/orchestration/{controller,store,cli,tui,tui_view}.py` | Cho phép ép L4. Luật tự chọn level giữ nguyên, không bao giờ tự trả L4 |
| `src/raac/webui/{server,mas_live}.py` | Thêm L4 vào danh sách level; thêm ba vai trò mới và Security Reviewer vào phần chọn model |
| `src/raac/tui/{app,bridge}.py` | Bỏ chữ "Mock" |
| `src/raac/common/trace_web.py`, `trace_assets/graph.mjs` | Vẽ topology `team-formation`, tiêu đề cho bốn sự kiện mới |

### Tài liệu

- `docs/l4_spec.md`: thay nội dung bằng liên kết tới bản thiết kế này sau khi được duyệt.
- `docs/level_definitions.md` mục 7: đổi ví dụ "bổ sung Security Reviewer", vì L2 đã có vai trò này.
- `docs/implementation_checklist.md`: cập nhật khi từng mục có bằng chứng.

## 11. Kiểm thử

Dùng LLM giả, theo mẫu của `tests/unit/collaboration/test_l2_routing.py`.

| Nhóm | Trường hợp |
|---|---|
| Kiểm tra quyết định | Mỗi quy tắc ở mục 5.3 có một ca bị từ chối; một ca hợp lệ có đủ ba khuôn |
| Dùng thay | Lập đội sai → đội mặc định có vai trò profile bắt buộc. Giữa chừng sai → giữ đội cũ |
| Thay đổi đội | Thêm, bớt, thay Coder; `team_changed` ghi đúng trước và sau |
| Tạo thành viên | Prompt có phần chuyên môn, quyền tool đúng như khuôn, registry gốc được trả lại cả khi lời gọi lỗi |
| Cách ly | Hai Advisor không thấy bản ghi của nhau. Tester và Reviewer không nhận lời khuyên hay lý do lập đội |
| Bàn giao | Ở vòng 2, Coder thấy lỗi chặn của mọi người rà soát và lời khuyên mới, kể cả khi tiếp tục phiên cũ |
| Kết quả | Từng dòng của bảng mục 7, đặc biệt: một người rà soát chặn thì không PASS |
| Giới hạn | Run dài nhất (3 vòng, 9 thành viên) kết thúc bình thường, không chạm giới hạn bước của Engine |
| Level khác | Test hiện có của L1, L2, L3 vẫn qua. Cần sửa các test đang ghim phiên bản registry, L4 mock, và test dùng `L4` làm ví dụ level sai |

### Điều kiện nghiệm thu với model thật

Theo checklist tuần 9, mock không thay thế được các mục này:

1. Chạy L4 trên ít nhất 3 task thật. Mọi run dừng trong giới hạn.
2. Ít nhất một run có vai trò mới hoạt động và một run có thay đổi đội giữa chừng.
3. Chạy cùng các task đó ở L3 và so sánh log: thành phần đội, số vòng, token, kết quả.
4. Người đọc xem `gap` và kết quả của từng vai trò mới, kết luận có phải vai trò cũ đổi tên hay không.

## 12. Rủi ro

| Rủi ro | Cách xử lý |
|---|---|
| Team Lead viết vai trò chung chung. AutoAgents ghi nhận chất lượng giảm rõ với LLM yếu | Bắt buộc có `gap`; log đóng góp; xem lại ý tưởng LLM phản biện nếu kết quả kém |
| Team Lead không bao giờ tạo vai trò mới, L4 giống L3 | `formation_used` cho thấy tỷ lệ này; chỉnh prompt trước khi chỉnh luật |
| L4 tốn hơn mà không tốt hơn | Đây là một kết quả nghiên cứu hợp lệ, không chỉnh để L4 thắng |
| Mô tả vai trò chứa chỉ dẫn trái quy tắc | Quyền tool do code giữ; phần chuyên môn luôn đứng sau và thấp hơn quy tắc gốc |
| L3 hiện chọn topology bằng cấu hình, trừ Hub ở chế độ `star` | Khi so sánh L3 với L4, ghi rõ L3 chạy topology nào |
| Coder và Tester ở L3 được cộng thêm lượt gọi model khi có tiến triển, L1, L2 và L4 thì không | Ghi nhận khi so sánh. Không đổi trong đợt này |

## 13. Phần để người hiện thực tự quyết

- Câu chữ của ba prompt, miễn là đúng quyền và đầu ra ở mục 4 và 5.
- Tên hàm, cách chia hàm trong `l4_team_formation.py`.
- Tên các trường phụ trong sự kiện log, miễn là đủ nội dung ở mục 9.
- Màu và bố cục hiển thị L4 trong giao diện.
