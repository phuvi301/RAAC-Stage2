"""Chạy việc dài (flow pre_executor, Requirement Analyzer, MAS) nền trong một luồng riêng, mỗi lúc một việc.

Trình duyệt hỏi trạng thái qua GET /api/job (log, câu hỏi duyệt lệnh, kết quả). Log lấy từ trace của harness
(`event_handler`) qua `raac.pre_executor.events.describe`, nên giống TUI/CLI. Khi MAS muốn chạy lệnh (run_command,
run_tests, ...), harness gọi approval handler: handler tạo một yêu cầu duyệt chờ người dùng bấm trên web.
"""

import asyncio
import threading
import time
import uuid

from raac.pre_executor.events import describe

MAX_LINES = 2000


class JobBusy(RuntimeError):
    pass


class Job:
    def __init__(self, kind: str, label: str):
        self.id, self.kind, self.label = uuid.uuid4().hex[:10], kind, label
        self.status = "running"  # running | done | failed | cancelled
        self.cancel_requested = False
        self.lines: list[str] = []
        self.approvals: dict[str, dict] = {}  # id -> {request, future}
        self.result = None
        self.error = None
        self.meta: dict = {}  # vd. {"run": {"run_id", "level", "topology"}} khi MAS bắt đầu chạy
        self.started = time.time()
        self.finished = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self.lock = threading.Lock()

    def log(self, text: str) -> None:
        with self.lock:
            self.lines.extend(str(text).splitlines() or [""])
            del self.lines[:-MAX_LINES]

    def on_trace(self, record: dict) -> None:
        line = describe(record)
        if line:
            self.log(line)

    async def approve(self, request: dict):
        """Approval handler của harness: chờ người dùng bấm Cho phép / Từ chối trên web."""
        from raac.harness.layer1_lifecycle import ApprovalDecision

        future = asyncio.get_running_loop().create_future()
        key = uuid.uuid4().hex[:8]
        shown = {k: request.get(k) for k in ("role", "tool", "tool_name", "operation", "arguments", "summary")
                 if request.get(k) is not None}
        with self.lock:
            self.approvals[key] = {"request": shown or {"raw": str(request)[:2000]}, "future": future}
        self.log(f"⏸ Chờ duyệt lệnh của {request.get('role', 'agent')}: {str(shown.get('arguments', ''))[:200]}")
        try:
            approved = await future
        finally:
            with self.lock:
                self.approvals.pop(key, None)
        self.log("▶ Đã cho phép" if approved else "■ Đã từ chối")
        return ApprovalDecision(**{k: request[k] for k in ("invocation_id", "revision", "operation_id",
                                                           "arguments_hash")}, approve=approved)

    def answer(self, key: str, approved: bool) -> bool:
        with self.lock:
            item = self.approvals.get(key)
        if item is None or self.loop is None:
            return False
        self.loop.call_soon_threadsafe(lambda: item["future"].done() or item["future"].set_result(approved))
        return True

    def cancel(self) -> bool:
        """Yêu cầu hủy coroutine đang chạy (gửi CancelledError vào asyncio Task và nhả mọi approval đang treo)."""
        with self.lock:
            if self.status != "running":
                return False
            self.cancel_requested = True
            loop = self.loop
            task = self.task
            pending = [item["future"] for item in self.approvals.values()]
        self.log("⏹ Đang dừng theo yêu cầu người dùng...")
        if loop is not None and not loop.is_closed():
            def _abort():
                for fut in pending:
                    if not fut.done():
                        fut.cancel()
                if task is not None and not task.done():
                    task.cancel()
            try:
                loop.call_soon_threadsafe(_abort)
            except RuntimeError:
                pass
        return True

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            return {"id": self.id, "kind": self.kind, "label": self.label, "status": self.status,
                    "cancel_requested": self.cancel_requested,
                    "lines": self.lines[since:], "line_count": len(self.lines),
                    "approvals": [{"id": key, "request": item["request"]} for key, item in self.approvals.items()],
                    "result": self.result, "error": self.error, "meta": self.meta,
                    "elapsed": round((self.finished or time.time()) - self.started, 1)}


class JobRunner:
    def __init__(self):
        self.current: Job | None = None
        self.lock = threading.Lock()

    def stop(self) -> dict | None:
        """Dừng việc đang chạy nếu có; trả snapshot mới nhất hoặc None nếu không có việc nào đang chạy."""
        with self.lock:
            job = self.current
        if job is None or job.status != "running":
            return None
        job.cancel()
        return job.snapshot()

    def start(self, kind: str, label: str, work) -> Job:
        """work(job) -> coroutine. Ném JobBusy nếu đang có việc khác chạy."""
        with self.lock:
            if self.current is not None and self.current.status == "running":
                raise JobBusy(f"Đang chạy: {self.current.label}. Chờ xong rồi thử lại.")
            job = Job(kind, label)
            self.current = job

        def target():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with job.lock:
                job.loop = loop
            try:
                async def _runner():
                    task = asyncio.current_task()
                    with job.lock:
                        job.task = task
                        already_cancelled = job.cancel_requested
                    if already_cancelled:
                        raise asyncio.CancelledError
                    return await work(job)

                job.result = loop.run_until_complete(_runner())
                job.status = "done"
            except asyncio.CancelledError:
                job.error = "Đã dừng theo yêu cầu người dùng"
                job.status = "cancelled"
                job.log("⏹ Đã dừng.")
            except Exception as exc:  # noqa: BLE001 -- hiện lỗi trên web, kết quả trước đó đã lưu
                job.error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, ValueError) else str(exc)
                job.status = "failed"
                job.log(f"✖ Lỗi: {job.error}")
            finally:
                job.finished = time.time()
                for item in list(job.approvals.values()):  # không để future treo
                    if not item["future"].done():
                        item["future"].set_result(False)
                loop.close()

        threading.Thread(target=target, name=f"raac-webui-{job.id}", daemon=True).start()
        return job
