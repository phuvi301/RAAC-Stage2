# Đối chiếu Report_DACN.tex với RAAC và đề xuất chỉnh sửa

**Mốc đối chiếu** · 13/12/2026 · `tuan-new` tại `135d138` · registry `0.28.0` · harness `harness-demo-v15`. Số dòng dưới đây theo bản gốc `Report_DACN.tex` trong Downloads, trước khi ghép bản đề xuất.

## 1. Kết luận biên tập

Nên giữ mạch nghiên cứu **yêu cầu → hồ sơ bốn trục → quyết định phối hợp → kết quả và chi phí**. Phần cần viết lại nhiều nhất là mục 5.5, nơi bản hiện tại gộp vòng đời một tác nhân, quản lý ngữ cảnh và điều phối cả nhóm vào một hình. Hệ quả là độc giả dễ hiểu rằng tất cả các mức đều dùng chung một lớp Engine và bốn mức đều được bộ điều phối tự chọn.

| Câu hỏi | Phạm vi thực tế | Cách viết trong báo cáo |
|---|---|---|
| Đã có đường chạy cục bộ cho mức nào? | L1, L2, L3, L4 | Mô tả cả bốn ở phần thiết kế và cài đặt |
| RAAC v1 tự ánh xạ hồ sơ sang mức nào? | L1, L2, L3 | Giữ Q2, H2 và bảng luật ba mức. Gọi all-L3 là mức cao nhất **trong phép đối chứng này** |
| Có thể chạy L4 thế nào? | Chọn thủ công qua `--level L4` hoặc `--force-level L4` tùy CLI | Trình bày L4 như chức năng đã có đường chạy, tách đánh giá định lượng riêng |
| Trình benchmark tích hợp nhận mức nào? | L1, L2, L3 | Không thêm cột all-L4 nếu chưa có bộ chạy và dữ liệu tương ứng |
| Đã chứng minh H1, H2 chưa? | Các bảng TN1 và TN2 trong bản gửi còn trống | Chỉ kết luận sau khi có số liệu, phiên bản cấu hình và cách tổng hợp |

**Đề xuất câu chốt phạm vi** — “RAAC hiện có bốn mức phối hợp có thể thực thi trong môi trường cục bộ. Bộ điều phối dựa trên luật RAAC v1 tự chọn giữa ba mức đầu. Nhóm sử dụng L4 theo chỉ định để khảo sát khả năng hình thành đội. Đối chứng chính của Q2 giới hạn ở L1–L3.”

## 2. Cấu trúc báo cáo nên dùng

Giữ tám phần chính để tiếp tục sử dụng hệ thống tham chiếu hiện có. Mỗi phần trả lời một câu hỏi riêng.

| Phần | Nội dung đề nghị | Điều chỉnh so với bản gửi |
|---|---|---|
| 1. Giới thiệu | Vấn đề, Q1–Q3, giả thuyết, phạm vi thực nghiệm và đóng góp | Tách phạm vi có mã chạy khỏi phạm vi có kết quả. Q3 tự nâng mức vẫn là hướng nghiên cứu |
| 2. Kiến thức nền | Tác nhân, MAS, bốn mức thích ứng, hồ sơ yêu cầu, LangGraph và chỉ số | Giải thích Layer là trách nhiệm kỹ thuật, Level là quyền thay đổi cách phối hợp |
| 3. Công trình liên quan | So sánh tiêu chí ra quyết định, khả năng giải thích và dữ liệu đánh giá | Bảng so sánh ghi riêng “RAAC v1 tự chọn L1–L3” và “runtime hỗ trợ L4 theo chỉ định” |
| 4. Yêu cầu và công nghệ | Ca sử dụng, yêu cầu chức năng, ràng buộc và công nghệ | Bổ sung chạy chỉ định L4, xem bằng chứng, bật tóm tắt theo run. Tránh liệt kê các tệp TODO như công nghệ đã vận hành |
| 5. Thiết kế | 5.1 Tổng thể, 5.2 Macro, 5.3 RA, 5.4 Controller và Task Gate, 5.5 Core, 5.6 Ngữ cảnh, 5.7 L1–L4 | Dành hình riêng cho hai đường thực thi Micro. Dùng một ví dụ xuyên suốt để so sánh các mức |
| 6. Cài đặt và kiểm thử | 6.1 Sơ đồ mô-đun, 6.2 Hiện thực các quyết định chính, 6.3 CLI/TUI/WebUI và trace, 6.4 Kiểm thử theo phạm vi | Nêu tệp, cấu hình, sự kiện và test. Chuyển mã dài, prompt, JSON sang phụ lục |
| 7. Thực nghiệm | Giao thức, TN1 độ tin cậy RA, TN2 đối chứng Greenfield, TN3 phân tích chi phí kỹ thuật, giới hạn và thảo luận | Tách kết quả đo trên phiên bản cũ, số liệu bản hiện tại và kế hoạch chưa chạy |
| 8. Kết luận | Trả lời từng câu hỏi bằng bằng chứng, giới hạn và hướng tiếp theo | Chuyển “hiện thực L4” thành “đánh giá L4 và nghiên cứu tiêu chí tự chọn L4” |

**Cách ghép** — [DACN_micro.tex](DACN_micro.tex) thay khối từ dòng 1036 đến hết 1089. Sao chép nội dung hoặc đặt file cạnh báo cáo và dùng `\input{DACN_micro.tex}`. Giữ phần bắt đầu chương 6 từ dòng 1091. Đoạn mới dùng các lệnh và thư viện TikZ của bản gốc. Cập nhật phần giới thiệu cấu trúc ở dòng 404–415 sau khi chốt tên mục.

## 3. Bảng đối chiếu theo vị trí

| Dòng trong bản gốc | Vấn đề | Nội dung cần thay và căn cứ |
|---|---|---|
| 261–265, 357–395 | Tóm tắt còn ghi chú soạn thảo. Phạm vi gọi L4 là đặc tả và mô phỏng | Tóm tắt nêu bài toán, phương pháp, phạm vi đã kiểm chứng. Giữ H2 với all-L3 làm mốc, giới hạn ý nghĩa trong tập đối chứng. [Controller](../src/raac/orchestration/controller.py) |
| 559, 615, 690, 916 | “L1–L3” dùng cho nhiều đối tượng | Giữ khi nói về lựa chọn tự động. Bổ sung L4 ở ca chạy thủ công và bảng phạm vi Micro. Không thay hàng loạt mọi chữ L3 thành L4 |
| 876, 1015–1026 | Hợp đồng chỉ đọc và điều kiện nghiệm thu dễ bị hiểu là một bước | Mô tả đường dẫn theo task và đọc từng mục. Trong orchestration, MAS phải có `completed` và `PASS` trước khi xét Task Gate theo cấu hình. [Runner](../src/raac/orchestration/runner.py), [Context](../src/raac/orchestration/context.py) |
| 1041, 1058–1059 | Vòng đời 6 trạng thái và SQLite WAL vẫn phù hợp | Giữ nội dung, phân biệt checkpoint của một agent với state đồ thị và file tiến độ dự án. [State machine](../src/raac/harness/layer1_lifecycle/state_machine.py) |
| 1042, 1061–1062, 1121, 1194, 1214 | Dẫn đến `context_manager.py`, `short_term.py`, công cụ `read_tool_result` cũ | Thay bằng cơ chế ở mục 4 dưới đây. Mã `observation_ref` có thể còn trong kết quả nhưng không chứng minh agent có công cụ truy xuất bản gốc. [ToolOrchestrator](../src/raac/harness/layer3_execution/tool_orchestrator.py) |
| 1043–1044, 1064–1068 | Gán kiểm soát chi phí, bộ lọc và adapter giao thức cho các tệp mới có TODO | `cost_control.py`, ba tệp trong `guardrails/` và `base.py`, `mcp_client.py`, `a2a_connector.py` ở Layer 4 còn TODO. Dẫn cơ chế thật tại [AgentRunner](../src/raac/harness/layer1_lifecycle/agent.py), [thực thi công cụ](../src/raac/harness/layer3_execution/tool_orchestrator.py) và [che dữ liệu trong trace](../src/raac/common/tracing.py). Đừng suy ra thiếu mọi kiểm soát chỉ vì các tệp trên chưa triển khai |
| 1055–1056, 1079–1085, 1119 | Hình vẽ ngụ ý một đồ thị và một state cho tất cả mức | [mas_cli.py](../src/raac/mas_cli.py) dùng Engine và CollaborationState cho L1/L2/L4 local. L3 dùng [ChainState và đồ thị riêng](../src/raac/collaboration/levels/l3_collaboration/chain_graph.py). Cùng dùng AgentRunner |
| 1088–1089, 1123–1125, 1156–1159 | Registry thiếu nhóm extended. Dễ nhầm adapter quyết định với logic Hub | Bổ sung Team Lead, Advisor, Specialist Reviewer, phiên bản và hash. Phân biệt [định tuyến mô hình](../src/raac/llm/config.py), [provider](../src/raac/llm/providers.py) và [chuyển đổi yêu cầu NaceAI](../src/raac/llm/naceai.py). `workflow_progress` là dữ liệu adapter, chính sách nằm ở Hub |
| 1174–1200 | Bảng test còn chỗ trống, ghi compaction cũ | Ghi lệnh, mốc mã, phạm vi mock/local/Docker và số đạt, lỗi, bỏ qua riêng. Không dùng số kiểm thử chọn lọc cho toàn dự án |
| 1221, 1244–1252, 1295–1324, 1364–1366, 1379, 1387 | Bảng trống nhưng kết luận nói đã hoàn thành đối chứng | Nếu chưa ghép kết quả thực, dùng “đã thiết kế giao thức đánh giá”. Phân biệt số task dự kiến với số task thực tế |
| 1328–1351 | Gán giảm 14,2–27,3% cho chính sách compact trước đây | Đổi thành kết quả lịch sử có phiên bản hoặc chuyển phụ lục. Không dùng con số đó để kết luận về tóm tắt bằng LLM |
| 1353–1360 | Đo I/O trên một replay | Có thể giữ nếu dẫn được bản chạy và cách tái lập. Giảm dung lượng JSONL không trực tiếp chứng minh giảm token hay thời gian hoàn thành task |
| 1378–1392 | L4 vừa được xem là stub vừa được xếp toàn bộ vào tương lai | Ghi rõ mã đã có, thiếu đường chọn tự động và đối chứng L4. Giữ tự nâng mức khi lỗi là hướng phát triển |

## 4. Core và quản lý ngữ cảnh nên mô tả thế nào?

**Trước khi gọi model.** Orchestration dựng `artifacts.task` và ghi hợp đồng theo task ra `.raac/context/<task>/global_contract.json`. [Handoff](../src/raac/collaboration/handoff.py) giảm dữ liệu trùng. [Context files](../src/raac/harness/layer2_core/context_files.py) tách tham chiếu hợp đồng và danh sách file cho các vai trò hỗ trợ ở local. [Prompt hydrator](../src/raac/harness/layer2_core/prompt_hydrator.py) dựng thông điệp và hướng dẫn đọc theo dòng. Analyst, Planner, Coder, Tester, Reviewer và Security Reviewer thuộc danh sách này. Router và Hub không thuộc danh sách. Không suy từ khả năng đọc ra hành vi đã đọc.

**Trong khi chạy.** [Context metrics](../src/raac/harness/layer2_core/context_metrics.py) ước lượng theo họ mô hình, có phương án dự phòng chia số ký tự cho 4. [Context summary](../src/raac/harness/layer2_core/context_summary.py) thay phần giữa lịch sử bằng tóm tắt do model của role tạo khi bật và có đủ lịch sử. Giữ system, task và các lượt gần nhất cùng kết quả công cụ. [Cấu hình](../configs/harness.yaml) mặc định tắt, ngưỡng 300.000 token ước lượng, giữ 3 lượt. Đây là cấu hình, chưa phải bằng chứng một lần chạy đã tóm tắt.

**Sau khi chạy.** Kiểm tra `context_summarized`, `context_summary_failed`, thư mục `context_summaries/`, usage của mọi lần gọi và dấu hiệu thiếu usage. Kiểm tra cấu hình thực sự được truyền tới runner trước khi so sánh. [Benchmark Chain](../src/raac/benchmark/chain_runner.py) và [benchmark Engine](../src/raac/benchmark/engine_runner.py) không truyền rõ tùy chọn `context_summary` như đường local. Chỉ sửa YAML không đủ làm bằng chứng cho thí nghiệm bật/tắt.

**Các mốc Git để tra cứu** — `d5a5edc` gỡ cơ chế compact cũ, `157a725` đưa dữ liệu ra file, `f5a2d47` thêm tóm tắt, `93722e9` thêm hình thành đội L4, `135d138` thêm Hybrid Hub. Đây là mốc trong lịch sử mã nguồn. Bản TeX chưa xác định commit nguồn nên chưa thể kết luận ngày viết từng đoạn.

## 5. So sánh L1–L4 bằng cùng một tình huống

Xét tác vụ sửa API đăng nhập có yêu cầu phân quyền. Ví dụ này minh họa thiết kế, chưa phải kết quả dự án P1–P3.

| Mức | Quyết định được thay đổi | Ví dụ và giới hạn |
|---|---|---|
| [L1](../src/raac/collaboration/levels/l1_fixed.py) | Có sửa thêm theo phản hồi hay dừng | Năm vai trò cố định. Tester hoặc Code Reviewer có thể đưa lỗi về Developer. Tối đa hai lượt viết mã theo cấu hình |
| [L2](../src/raac/collaboration/levels/l2_routing.py) | Kích hoạt vai trò trong danh mục | Coder và Tester bắt buộc. Với hồ sơ S ≥ 3, yêu cầu Security Reviewer và Reviewer. Độ tin cậy thấp cũng có thể buộc thêm vai trò. Sau test đạt vòng một, chỉ bỏ Reviewer nếu thỏa các điều kiện của `late_gate`. Nhãn `fallback_l1` dùng đủ danh mục L2, không chuyển sang đồ thị L1 |
| [L3](../src/raac/collaboration/levels/l3_collaboration/hub_policy.py) | Đường bàn giao và quay lại vai trò trước | Chain sửa theo test. Review Loop có thể quay về Planner khi thiếu yêu cầu. Star giao lại qua Hub theo Rules, LLM hoặc Hybrid. Cấu hình mặc định Chain độc lập khác Star/LLM của orchestration. Không có node Environment trong ba topology |
| [L4](../src/raac/collaboration/levels/l4_team_formation.py) | Thành viên, mô tả chuyên môn và thứ tự theo vòng | Team Lead có thể bổ sung chuyên gia rà soát phân quyền trong phạm vi mẫu được phép. [Chính sách](../src/raac/collaboration/levels/l4_team_policy.py) giới hạn thành viên mới, kiểm tra vai trò theo profile và xử lý quyết định sai. Ba vòng và tối đa ba thành viên mới theo cấu hình |

**Biến cần kiểm soát khi so sánh** — L1 và L2 có tối đa 2 lượt viết mã, Star có 3, Review Loop có thể đạt 9 theo cấu hình. L3 còn có gia hạn số lần gọi model cho Coder và Tester khi ghi file. Vì vậy khác biệt chi phí có thể đến từ ngân sách. Muốn tách riêng tác động của topology, thêm đối chứng cùng ngân sách hoặc nêu rõ đang so sánh cấu hình hoàn chỉnh.

## 6. Sửa phần đánh giá để bảo vệ được kết luận

1. **TN1 – Q1.** Công bố số task thực tế, số lần chấm, nhãn độc lập và kết quả từng trục. Tách độ ổn định của RA qua các lần chạy khỏi đồng thuận với người chấm.
2. **TN2 – Q2.** Giữ all-L1, all-L2, all-L3 và RAAC v1. Ghi rõ topology, chế độ Hub, model, phiên bản, giới hạn vòng, chính sách duyệt và Task Gate. Khi ép mức, [runner](../src/raac/orchestration/runner.py) có thể bỏ qua việc gọi RA và tái sử dụng profile còn mới. Cần cố định cách cấp profile vì L2 dùng nó để ép vai trò. Báo cáo cả chi phí RA và Micro, tách chi phí Macro dùng chung.
3. **TN3 – Core.** Giữ riêng thí nghiệm tracing/checkpoint. Với tóm tắt, dùng cùng đầu vào và hạn mức, so sánh bật/tắt, đếm số lần thật sự kích hoạt, token kể cả lần tạo tóm tắt, độ trễ, tỷ lệ đạt và số lần phải đọc lại. Nếu không có lần nào vượt ngưỡng thì chưa kiểm chứng được tác dụng. Muốn đo tác động của việc chuyển dữ liệu ra file cần một đối chứng riêng.
4. **L4.** Trước mắt báo cáo đường chạy và kiểm thử chính sách. Khi có đối chứng cùng task, bổ sung số lần thay đổi đội, số quyết định bị từ chối, tỷ lệ đạt và chi phí mỗi task đạt. Không đồng nhất đổi đội trong L4 với tự nâng từ L3 lên L4.

## 7. Bằng chứng kiểm tra cho lần đối chiếu này

```powershell
python -m pytest tests/unit/collaboration tests/mas/unit/test_context_files.py tests/mas/unit/test_context_metrics.py tests/mas/unit/test_context_summary.py tests/mas/unit/test_star_hub.py tests/mas/unit/test_chain_nodes.py tests/orchestration/test_controller.py tests/unit/registry -q --tb=short
```

**374 test đạt, 1 test lỗi, 21 subtest đạt.** [Test Router](../tests/unit/collaboration/test_l2_routing.py#L315) kỳ vọng `role_costs["Coder"] == 24`. [Router](../src/raac/collaboration/levels/l2_routing.py#L387) lấy giá trị từ `max_llm_calls` và [registry Coder](../registry/roles/core/coder.yaml) đang đặt 25. Trường này biểu thị hạn mức lượt gọi, không phải chi phí thực tế. Nếu mục tiêu là kiểm tra việc truyền cấu hình, nên đối chiếu trực tiếp với registry, còn nếu muốn khóa hạn mức thì cần thống nhất mốc cấu hình trước.

Đây là nhóm kiểm thử chọn lọc cho lần rà soát. Chưa chạy toàn bộ suite, benchmark Docker hoặc mô hình thật cho báo cáo. Không dùng các số trên làm kết quả H1 hay H2.
