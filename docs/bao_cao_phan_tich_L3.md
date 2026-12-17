# Báo cáo phân tích L3 — Adaptive Collaboration

## 1. L3 giải quyết vấn đề gì?

L3 dùng cùng bộ role lõi với L1/L2 (Analyst, Planner, Coder, Tester, Reviewer). Khác biệt nằm ở **cách các role nói chuyện với nhau**. L3 có thể chọn một **topology** trong danh sách hữu hạn đã khai báo trong code. Ngoài ra L3 còn cho phép **gia hạn lượt** gọi LLM khi có có tiến triển ở các Role giúp một role không bị kết thúc khi làm một task lớn giữa chừng để bàn giao cho role khác.

Ba cách tổ chức phối hợp của L3 cho ba câu trả lời khác nhau.

| Cách phối hợp | Khi Reviewer yêu cầu sửa | Phù hợp khi |
|---|---|---|
| Chain | Kết thúc lượt chạy với kết quả từ chối | Cần quy trình dễ dự đoán để làm mốc so sánh |
| Chain Review Loop | Chuyển về Coder hoặc Planner nếu còn lượt phản hồi | Reviewer thường phát hiện thiếu sót sau khi test đã qua |
| Star | Hub xem xét tình trạng hiện tại và chọn bước tiếp theo trong tập được phép thay vì theo một chuỗi cố định | Có thể phải xem lại yêu cầu, kế hoạch hoặc bằng chứng kiểm thử |

## 2. Phân tích ba topology

### 3.1. Chain  — sửa theo kết quả kiểm thử

```mermaid
flowchart LR
    H[Hub] --> A[Analyst] --> P[Planner] --> C[Coder] --> T[Tester]
    T --> K{Check}
    K -->|Đạt| R[Reviewer]
    K -->|Chưa đạt| L{Limit}
    L -->|Còn lượt và có tiến triển| C
    L -->|Dừng sửa| R
    R --> O[Result]
```

Analyst xác định yêu cầu và tiêu chí nghiệm thu. Planner chuyển chúng thành các bước triển khai. Coder tạo patch, Tester chạy kiểm thử và framework đánh giá kết quả tại Check.

Khi test thất bại, Limit chỉ cho quay lại Coder nếu còn lượt, patch có tiến triển và bằng chứng không quy lỗi cho bộ test hay môi trường kiểm thử. Nếu Tester báo lỗi thực thi (`status=error`), chỉ lỗi phía sản phẩm còn lượt và chưa bị kẹt mới được thử sửa tiếp. Các lỗi thực thi còn lại có thể dừng ngay với `test_execution_error`.

**Nhận xét.** Chain xử lý tốt trường hợp test chỉ ra được lỗi cụ thể. Điểm yếu nằm ở cuối luồng. Nếu Reviewer phát hiện API đăng nhập sai hợp đồng sau khi toàn bộ test đã qua, Chain ghi nhận từ chối và kết thúc. Không có cạnh đưa nhận xét đó trở lại Coder.

### 3.2. Chain Review Loop  — cho phép sửa sau review

```mermaid
flowchart LR
    A[Analyst] --> P[Planner] --> C[Coder] --> T[Tester]
    T --> K{Check và Limit}
    K -->|Thử sửa tiếp| C
    K -->|Chuyển review| R[Reviewer]
    R -->|Đạt hoặc phải dừng| O[Result]
    R -.->|Lỗi cục bộ| C
    R -.->|Sai kế hoạch hoặc phạm vi| P
```

Sơ đồ rút gọn phần khởi tạo. Hai cạnh nét đứt thể hiện phần mở rộng so với Chain. Framework ưu tiên đích phản hồi hợp lệ do Reviewer chỉ định. Nếu thiếu chỉ định, nó xét loại vấn đề và nội dung nhận xét.

| Nhận xét minh họa | Đích phù hợp | Lý do |
|---|---|---|
| Hàm đăng nhập trả sai tên trường dù kế hoạch đã ghi đúng | Coder | Có thể sửa cục bộ trong phần triển khai |
| Kế hoạch bỏ sót yêu cầu đồng bộ cấu trúc phản hồi giữa hai module | Planner | Phải cập nhật phạm vi trước khi sửa |
| Reviewer yêu cầu dừng hẳn hoặc đã hết lượt phản hồi | Result | Không mở chu kỳ mới |

Khi phản hồi hợp lệ, hệ thống tăng `review_rounds` và đặt lại bộ đếm Coder của chu kỳ. Với ba lượt Coder mỗi chu kỳ và hai lần mở lại, trần lý thuyết là **9 lượt Coder**. Deadline, ngân sách token và các điều kiện dừng có thể cắt ngắn luồng.

**Nhận xét.** Đây là lựa chọn nên thử trước nếu nguyên nhân thất bại chủ yếu là Reviewer phát hiện lỗi muộn. Rủi ro là chi phí tăng theo số chu kỳ. Cần theo dõi số lần mở lại và số patch thực sự khác nhau để biết các vòng sửa có ích hay không.

### 3.3. Star v5 — Điều phối qua Hub

#### 1. Mục tiêu và kiến trúc Hub

Star cho phép nhóm thay đổi bước tiếp theo dựa trên kết quả vừa nhận. Ví dụ, khi Tester phát hiện lỗi triển khai, Hub có thể giao lại cho Coder. Nếu kế hoạch bỏ sót yêu cầu, Hub có thể chuyển việc về Planner.

```mermaid
flowchart TD
    H{{Hub}} <--> A[Analyst]
    H <--> P[Planner]
    H <--> C[Coder]
    H <--> T[Tester]
    H <--> R[Reviewer]
    H --> O[Result]
```

Hub điều phối năm role chạy tuần tự. Sau mỗi lượt, role cập nhật kết quả vào trạng thái chung và trả quyền điều phối cho Hub. Framework kiểm tra kết quả test và đánh giá của Reviewer trước khi xác nhận PASS.

#### 2. Sơ đồ quy trình ra quyết định của Hub

```mermaid
flowchart TD
    A[Đọc trạng thái và kết quả mới nhất] --> B[Xác định lựa chọn hợp lệ và bước mặc định]
    B --> C{Đã kết thúc hoặc hết lượt?}
    C -->|Có| D[Trả kết quả]
    C -->|Chưa| E{Có nhiều lựa chọn và cần hỏi LLM?}
    E -->|Không| F[Chọn bước mặc định]
    E -->|Có| G[LLM chọn từ danh sách hợp lệ]
    G --> H{Lựa chọn hợp lệ?}
    H -->|Không| F
    H -->|Có| I[Ghi nhận quyết định]
    F --> I
    I -->|Finish| D
    I -->|Giao việc| J[Role thực thi và cập nhật trạng thái]
    J --> A
```

#### 3. So sánh Rules, LLM và Hybrid

| Chế độ | Cách chọn bước tiếp theo | Điểm cần cân nhắc |
|---|---|---|
| **Rules** | Luôn theo luật mặc định | Dễ dự đoán, không tốn lượt gọi model cho Hub. Khả năng xử lý tình huống mới phụ thuộc vào luật đã viết. |
| **LLM** | Hỏi model mỗi khi có nhiều lựa chọn hợp lệ | Linh hoạt ngay từ đầu, nhưng có thể tốn thêm thời gian và token ở các bước đơn giản. |
| **Hybrid** | Theo luật ở bước thông thường. Hỏi model khi có nhiều lựa chọn và gặp lỗi lặp, nguyên nhân chưa rõ, Coder không tiến triển hoặc Reviewer từ chối. | Giảm số lần hỏi model ở luồng thuận lợi, nhưng có thể phát hiện muộn nhu cầu đổi hướng. |

Cả ba chế độ đều tuân thủ cùng giới hạn. Ví dụ, khi Analyst làm lại đặc tả, Hub bắt buộc chuyển sang Planner. Vì chỉ có một lựa chọn hợp lệ, cả ba chế độ đều bỏ qua bước hỏi model.

## 4. Role nào đọc được Global Contract?

Trong orchestration local, hệ thống ghi hợp đồng áp dụng cho task vào `.raac/context/<task_id>/global_contract.json`. Với các role được hỗ trợ, AgentRunner chuyển tham chiếu sang `context_files.global_contract`. Prompt hướng dẫn model tra mục lục rồi gọi `read_file` theo khoảng dòng khi cần.

| Role L3 | Được hướng dẫn đọc file? | Thông tin nên đối chiếu trong ví dụ đăng nhập |
|---|---|---|
| Analyst | Có | Ràng buộc và yêu cầu xác thực áp dụng cho task |
| Planner | Có | Hợp đồng API, trách nhiệm module và file cần sửa |
| Coder | Có | Tên trường phản hồi, kiểu dữ liệu và quy tắc xử lý lỗi |
| Tester | Có | Lệnh kiểm thử và phản hồi mong đợi theo hợp đồng |
| Reviewer | Có | Sự nhất quán giữa patch, API, quy tắc bảo mật và AC |
| Hub | Không | Hub nhận dữ liệu điều phối và không có công cụ đọc file |

**Có quyền đọc chưa chứng minh role đã đọc.** Để xác minh một lượt chạy cụ thể, cần xem nhật ký gọi `read_file`, đường dẫn, khoảng dòng và kết quả trả về. Luồng chạy độc lập thiếu task artifact của orchestration có thể không có file hợp đồng này.

Với lỗi sai tên trường, Reviewer nên ghi rõ trường nào sai, giá trị mong đợi và vị trí cần sửa. Hub có thể dựa vào nhận xét đó để giao lại cho Coder. Nếu chỉ nhận câu “không đúng hợp đồng”, Hub thiếu căn cứ để phân biệt sai triển khai với sai kế hoạch.

## 5. Một ví dụ so sánh chi phí điều phối

Giả sử Analyst và Planner làm đúng ngay lần đầu, Coder tạo một patch, Tester báo đạt và Reviewer chấp thuận. Cả ba chế độ Star đều đi cùng đường trong ví dụ này.

```text
Hub → Analyst → Hub → Planner → Hub → Coder → Hub → Tester → Hub → Reviewer → Hub → Result
```

| Chỉ số cho đường đi trên | Rules | LLM | Hybrid |
|---|---:|---:|---:|
| Lượt giao việc cho role nghiệp vụ | 5 | 5 | 5 |
| Lần đi qua node Hub, gồm lần kết thúc | 6 | 6 | 6 |
| Lần kích hoạt model Hub để chọn bước | 0 | 4 | 0 |

Lần đầu chỉ có Analyst, lần cuối chỉ có Finish. Bốn lần giữa có nhiều lựa chọn nên chế độ `llm` hỏi model. Trong ví dụ này, Hybrid tránh bốn lần kích hoạt Hub. **Chưa thể suy ra phần trăm token tiết kiệm** vì mỗi lần kích hoạt role có thể phát sinh nhiều yêu cầu model và kích thước đầu vào của từng role khác nhau.

Nếu Reviewer phát hiện sai tên trường sau khi test đã qua, một đường đi khả thi của Hybrid là Hub chọn Coder, Tester chạy lại rồi Reviewer kiểm tra patch mới. Khi đó tổng số lượt giao việc tăng từ 5 lên 8, trong đó Coder chạy 2 lần. Đây là lý do cần phân biệt “8 lượt giao việc” với “8 lần Coder chạy”.

## 6. Giới hạn và cách đọc kết quả

Cấu hình hiện tại đặt `max_rounds=3`, `max_review_rounds=2`, `hard_max_rounds=4` và `max_dispatches=12` cho Star. `hard_max_rounds` là giới hạn để kiểm tra cấu hình số vòng, không phải số lần tối đa mọi role được chạy cộng lại.

| Topology | Trần lượt Coder theo cấu hình trên | Khi Reviewer yêu cầu sửa |
|---|---:|---|
| Chain | 3 | Kết thúc |
| Chain Review Loop | 9 | Có thể mở chu kỳ mới với tối đa 3 lượt Coder |
| Star | 3 cho cả lượt chạy | Hub chọn trong ngân sách còn lại, không đặt lại lượt Coder |

Star có thể dùng hết 12 lượt giao việc trước khi Reviewer nhận đủ bằng chứng. Khi thấy `max_dispatches_reached`, nên kiểm tra chuỗi `hub_decision` để biết role nào được gọi nhiều lần. Khi thấy `coder_no_progress`, cần đối chiếu patch trước và sau cùng phản hồi mà Coder đã nhận.

Một lần Coder chạy có thể gọi model nhiều lần. Trong L3, Coder có thể tăng từ 25 lên tối đa 35 lượt gọi model cho một lần kích hoạt, Tester từ 15 lên 21 nếu có tiến triển ghi file theo điều kiện của AgentRunner. Phần gia hạn này không cấp thêm lượt giao việc cho Hub.

| Kết quả | Cách hiểu |
|---|---|
| `completed` | Framework xác nhận PASS trên patch hiện tại |
| `rejected` | Chưa đạt PASS, có thể do bị từ chối hoặc hết lượt trước khi review |
| `aborted` | Đồ thị ghi nhận lỗi khiến luồng không thể tiếp tục bình thường |

## 7. Đánh giá và đề xuất

| Ưu tiên | Hạn chế | Đề xuất kiểm chứng |
|---|---|---|
| Cao | Star có thể hết lượt trước bước xác minh cuối | Thử dành lượt cho Tester và Reviewer, đo tỷ lệ hết lượt trước review |
| Cao | Hub chưa đọc trực tiếp hợp đồng, nhận xét ngắn có thể thiếu căn cứ | Thử gửi mã mục hợp đồng và mô tả sai lệch từ Reviewer, đo tỷ lệ giao lại đúng role |
| Vừa | Hai test fail liên tiếp chưa chắc cùng nguyên nhân | So sánh tên test, phạm vi lỗi và thay đổi patch trước khi quyết định quay lại Planner |
| Vừa | Review Loop có thể chạy Coder nhiều hơn Star | Báo cáo cả số patch khác nhau và chi phí trên mỗi task đạt, bên cạnh tỷ lệ PASS |

**Khuyến nghị cho lần thử tiếp theo.** Dùng Chain làm mốc, thêm Review Loop để đo giá trị của phản hồi sau review. Sau đó chạy cùng bộ task với ba chế độ Star để tách tác động của việc gọi model điều phối. Giữ cố định model, phiên bản registry, trạng thái repo ban đầu, bộ đánh giá và ngân sách chung. Dùng batch riêng cho từng cấu hình, khởi tạo lại bộ nhớ ngắn hạn giữa các lượt chạy.

Theo dõi tỷ lệ đạt theo bộ đánh giá độc lập, thời gian, token, số lần kích hoạt Hub, số lần Coder trả patch cũ và tỷ lệ kết thúc trước review. Chỉ nên đổi mặc định sang Hybrid khi số liệu cho thấy chi phí giảm mà chất lượng vẫn đáp ứng mục tiêu của nhóm.

## 8. Bằng chứng và giới hạn kiểm chứng

Ngày 13/12/2026, nhóm test phục vụ báo cáo cho kết quả **59 test đạt**. Có thể chạy lại từ thư mục gốc dự án bằng lệnh sau.

```powershell
python -m pytest tests/mas/unit/test_star_hub.py tests/mas/unit/test_context_files.py tests/orchestration/test_context.py -q
```

Các test kiểm tra định tuyến Star bằng agent giả, cách chuẩn bị file ngữ cảnh và cách tạo hợp đồng cho task. Chúng chưa chứng minh model thật đọc đúng từng mục hợp đồng, Hybrid tiết kiệm bao nhiêu token hoặc topology nào đạt tỷ lệ thành công cao nhất. Báo cáo này chưa có kết quả benchmark Docker với model thật.

### Mã nguồn đối chiếu

- [Topology và phiên bản](../src/raac/collaboration/topologies.py) · [Coordinator và giới hạn bước](../src/raac/collaboration/levels/l3_collaboration/l3_collaboration.py)
- [Bàn giao và điều kiện dừng](../src/raac/collaboration/levels/l3_collaboration/chain_nodes.py) · [Luật và dữ liệu gửi Hub](../src/raac/collaboration/levels/l3_collaboration/hub_policy.py)
- [Tạo Global Contract](../src/raac/orchestration/context.py) · [Danh sách role đọc file](../src/raac/harness/layer2_core/context_files.py) · [Hướng dẫn đọc theo dòng](../src/raac/harness/layer2_core/prompt_hydrator.py)
- [Vòng đời từng role](../src/raac/harness/layer1_lifecycle/agent.py) · [Cấu hình L3](../configs/levels/l3_collaboration.yaml) · [Cấu hình orchestration](../configs/orchestration.yaml)
