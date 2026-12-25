"""Cấu hình cho raac.orchestration (RAAC v1 rule-based controller, snapshot, Task Gate)."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from raac.pre_executor.runtime import PROJECT


class ControllerRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "raac-v2-rules"
    l1_max_axis: int = Field(default=2, ge=1, le=5)
    l1_max_sum: int = Field(default=6, ge=4, le=20)
    l3_min_max_axis: int = Field(default=4, ge=1, le=5)
    l3_min_sum: int = Field(default=12, ge=4, le=20)
    # L4 khi ít nhất l4_min_high_axes trục đạt >= l4_min_axis: ngưỡng tạm, chờ hiệu chỉnh từ dữ liệu.
    l4_min_axis: int = Field(default=4, ge=1, le=5)
    l4_min_high_axes: int = Field(default=2, ge=2, le=4)
    l3_topology: Literal["chain", "chain_review_loop", "star"] = "star"
    l3_hub_mode: Literal["rules", "llm", "hybrid"] = "llm"

    @model_validator(mode="after")
    def _validate_thresholds(self):
        if self.l1_max_axis >= self.l3_min_max_axis:
            raise ValueError("l1_max_axis must be strictly less than l3_min_max_axis")
        if self.l1_max_sum >= self.l3_min_sum:
            raise ValueError("l1_max_sum must be strictly less than l3_min_sum")
        if self.l4_min_axis < self.l3_min_max_axis:  # mọi profile L4 phải cũng thỏa L3: L4 nằm trên L3
            raise ValueError("l4_min_axis must be >= l3_min_max_axis")
        return self


class SnapshotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tree_entries: int = Field(default=200, ge=1, le=2000)
    max_target_files: int = Field(default=30, ge=1, le=500)


class TaskGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_test_command: bool = True
    # smart: tái sử dụng kết quả Tester khi workspace không đổi, lọc gói bị chạm và chỉ chạy full suite ở các mốc rủi ro.
    mode: Literal["smart", "always_full"] = "smart"
    # Trong mode=smart: chạy full regression định kỳ mỗi N task (0 = chỉ chạy khi sửa file cũ / integration / hardening / task cuối).
    full_regression_every: int = Field(default=3, ge=0, le=100)
    # Bounded by LocalExecutionPolicy.timeout_seconds (<= 300.0).
    test_timeout_seconds: float = Field(default=120.0, gt=0, le=300.0)
    max_output_tail_chars: int = Field(default=4000, ge=200, le=50000)


class OrchestrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "orchestration-v1"
    model: str = ""
    controller: ControllerRules = Field(default_factory=ControllerRules)
    snapshot: SnapshotConfig = Field(default_factory=SnapshotConfig)
    task_gate: TaskGateConfig = Field(default_factory=TaskGateConfig)


def load_config(path: Path = PROJECT / "configs/orchestration.yaml") -> OrchestrationConfig:
    path = Path(path)
    if not path.is_file():
        return OrchestrationConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    return OrchestrationConfig.model_validate(data)
