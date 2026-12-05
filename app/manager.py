"""共享 CI 构建编排核心。

职责：
- WorkstationPool: 有限工位资源池，获取工位可被构建取消事件打断。
- BuildManager: 维护构建生命周期，每个构建一个调度线程、每个可运行步骤一个
  执行线程；准备/编译/打包三类步骤共用同一批工位。

构建步骤依赖：
    prepare_a ┐
              ├─ compile_a ┐
    prepare_b ┘            ├─ package
                 compile_b ┘

任一编译步骤失败 => 本次构建标记为失败，所有尚未开工的步骤撤下（cancelled）；
已经启动的子进程允许自然退出，进程退出、工位归还后构建才进入终态；
其他构建不受影响，继续竞争空闲工位。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

# 步骤名称（同时用作 URL / 展示标识）
PREPARE_A = "prepare_a"
PREPARE_B = "prepare_b"
COMPILE_A = "compile_a"
COMPILE_B = "compile_b"
PACKAGE = "package"

STEP_ORDER = [PREPARE_A, PREPARE_B, COMPILE_A, COMPILE_B, PACKAGE]
STEP_LABELS = {
    PREPARE_A: "准备子模块 A",
    PREPARE_B: "准备子模块 B",
    COMPILE_A: "编译字节码 A",
    COMPILE_B: "编译字节码 B",
    PACKAGE: "打包产物",
}
STEP_DEPENDENCIES = {
    PREPARE_A: [],
    PREPARE_B: [],
    COMPILE_A: [PREPARE_A],
    COMPILE_B: [PREPARE_B],
    PACKAGE: [COMPILE_A, COMPILE_B],
}

STEP_STATES = ("pending", "queued", "running", "success", "failed", "cancelled")
BUILD_STATES = ("running", "success", "failed")

# 子进程最长允许时间，超时按失败处理（工位仍会归还）。
STEP_TIMEOUT = int(os.environ.get("CI_STEP_TIMEOUT", "120"))

# 样例可选项。
SLOW_CHOICES = ("none", "a", "b", "both")
BROKEN_CHOICES = ("none", "a", "b")


class WorkstationPool:
    """有限工位池，基于 BoundedSemaphore，支持带取消事件的获取。"""

    def __init__(self, capacity: int):
        self._cond = threading.Condition()
        self._capacity = capacity
        self._sem = threading.BoundedSemaphore(capacity)
        # slot_id -> build_id（仅在持锁时读写）
        self._occupants: dict[str, str] = {}
        self._next_slot = 0

    @property
    def capacity(self) -> int:
        with self._cond:
            return self._capacity

    @property
    def in_use(self) -> int:
        with self._cond:
            return len(self._occupants)

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "capacity": self._capacity,
                "in_use": len(self._occupants),
                "available": self._capacity - len(self._occupants),
                "occupants": [
                    {"slot": slot_id, "build_id": build_id}
                    for slot_id, build_id in sorted(self._occupants.items())
                ],
            }

    def acquire(self, build_id: str, cancel_event: threading.Event) -> Optional[str]:
        """获取一个工位；返回工位编号，若等待期间构建被取消则返回 None。"""
        while True:
            if cancel_event.is_set():
                return None
            if self._sem.acquire(timeout=0.1):
                break
        with self._cond:
            self._next_slot += 1
            slot_id = f"W{self._next_slot}"
            self._occupants[slot_id] = build_id
            return slot_id

    def release(self, slot_id: str) -> None:
        with self._cond:
            self._occupants.pop(slot_id, None)
        self._sem.release()


@dataclass
class Step:
    name: str
    label: str
    dependencies: list[str]
    state: str = "pending"
    slot_id: Optional[str] = None
    exit_code: Optional[int] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    log: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "state": self.state,
            "slot_id": self.slot_id,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "log": self.log,
        }


@dataclass
class Build:
    id: str
    name: str
    workdir: str
    slow: str
    broken_module: str
    created_at: float
    state: str = "running"
    artifact_path: Optional[str] = None
    finished_at: Optional[float] = None
    steps: dict[str, Step] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "slow": self.slow,
            "broken_module": self.broken_module,
            "state": self.state,
            "artifact_path": self.artifact_path,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "steps": [self.steps[name].to_dict() for name in STEP_ORDER],
        }


class BuildManager:
    """构建管理器：线程安全地接受提交、调度步骤、暴露状态快照。"""

    def __init__(self, data_dir: str, capacity: int = 2, python_exe: Optional[str] = None):
        self.data_dir = data_dir
        self.workspaces_dir = os.path.join(data_dir, "workspaces")
        self.artifacts_dir = os.path.join(data_dir, "artifacts")
        os.makedirs(self.workspaces_dir, exist_ok=True)
        os.makedirs(self.artifacts_dir, exist_ok=True)

        self._lock = threading.Condition()
        self._pool = WorkstationPool(capacity)
        self._builds: dict[str, Build] = {}
        self._active = 0
        self._python_exe = python_exe or sys.executable
        # 保留最近 100 条构建记录，避免无限增长。
        self._max_history = 100

    # ------------------------------------------------------------------ 配置
    def get_capacity(self) -> int:
        return self._pool.capacity

    def has_active(self) -> bool:
        with self._lock:
            return self._active > 0

    def set_capacity(self, new_capacity: int) -> int:
        """开跑前设置工位总数。有活动构建或工位被占用时拒绝修改。"""
        if not isinstance(new_capacity, int) or not (1 <= new_capacity <= 16):
            raise ValueError("工位总数必须是 1-16 的整数")
        with self._lock:
            if self._active > 0:
                raise RuntimeError("存在运行中的构建，无法修改工位总数")
            if self._pool.in_use > 0:
                raise RuntimeError("工位仍被占用，无法修改工位总数")
            self._pool = WorkstationPool(new_capacity)
            return new_capacity

    # ------------------------------------------------------------------ 提交
    def submit_build(self, name: str, slow: str, broken_module: str) -> Build:
        name = (name or "").strip() or f"build-{int(time.time())}"
        if len(name) > 64:
            raise ValueError("构建名称过长（最多 64 字符）")
        if slow not in SLOW_CHOICES:
            raise ValueError(f"slow 取值非法: {slow}")
        if broken_module not in BROKEN_CHOICES:
            raise ValueError(f"broken_module 取值非法: {broken_module}")

        build_id = uuid.uuid4().hex[:12]
        workdir = os.path.join(self.workspaces_dir, build_id)
        os.makedirs(workdir, exist_ok=True)

        build = Build(
            id=build_id,
            name=name,
            workdir=workdir,
            slow=slow,
            broken_module=broken_module,
            created_at=time.time(),
        )
        for step_name in STEP_ORDER:
            build.steps[step_name] = Step(
                name=step_name,
                label=STEP_LABELS[step_name],
                dependencies=list(STEP_DEPENDENCIES[step_name]),
            )

        with self._lock:
            self._builds[build_id] = build
            self._active += 1
            self._prune_history_locked()

        threading.Thread(
            target=self._scheduler, args=(build,), name=f"scheduler-{build_id}", daemon=True
        ).start()
        return build

    def _prune_history_locked(self) -> None:
        if len(self._builds) <= self._max_history:
            return
        finished = sorted(
            (b for b in self._builds.values() if b.state != "running"),
            key=lambda b: b.finished_at or b.created_at,
        )
        overflow = len(self._builds) - self._max_history
        for old in finished[:overflow]:
            self._builds.pop(old.id, None)

    # ------------------------------------------------------------------ 状态
    def snapshot(self) -> dict:
        with self._lock:
            builds = [b.to_dict() for b in sorted(
                self._builds.values(), key=lambda b: b.created_at, reverse=True
            )]
            active = self._active
        return {
            "pool": self._pool.snapshot(),
            "active_builds": active,
            "builds": builds,
            "can_change_capacity": active == 0,
            "slow_choices": list(SLOW_CHOICES),
            "broken_choices": list(BROKEN_CHOICES),
        }

    def get_build(self, build_id: str) -> Optional[Build]:
        with self._lock:
            return self._builds.get(build_id)

    # ------------------------------------------------------------------ 调度
    def _scheduler(self, build: Build) -> None:
        """每个构建一个调度线程：依赖满足的步骤排队，失败则撤下未开工步骤。"""
        try:
            while True:
                with self._lock:
                    if build.state != "running":
                        break
                    to_spawn: list[str] = []
                    for step_name in STEP_ORDER:
                        step = build.steps[step_name]
                        if step.state != "pending":
                            continue
                        deps = step.dependencies
                        dep_states = [build.steps[d].state for d in deps]
                        # 依赖失败/取消 => 本步骤永远无法开工，直接撤下。
                        if any(s in ("failed", "cancelled") for s in dep_states):
                            step.state = "cancelled"
                            self._notify_all_locked()
                            continue
                        if all(s == "success" for s in dep_states):
                            step.state = "queued"
                            to_spawn.append(step_name)
                    running_or_queued = [
                        s for s in build.steps.values()
                        if s.state in ("running", "queued")
                    ]
                    terminal = not running_or_queued and not to_spawn
                    if terminal:
                        any_failed = any(
                            s.state in ("failed", "cancelled") for s in build.steps.values()
                        )
                        build.state = "failed" if any_failed else "success"
                        build.finished_at = time.time()
                        self._active -= 1
                        self._notify_all_locked()
                        break
                    for step_name in to_spawn:
                        thread = threading.Thread(
                            target=self._run_step,
                            args=(build, build.steps[step_name]),
                            name=f"{build.id}-{step_name}",
                            daemon=True,
                        )
                        thread.start()
                    self._lock.wait(timeout=1.0)
        finally:
            # 兜底：确保取消事件被设置，唤醒任何还在等工位的线程。
            build.cancel_event.set()

    def _notify_all_locked(self) -> None:
        # Condition 的 notify_all，调用方持锁。
        self._lock.notify_all()

    # ------------------------------------------------------------------ 执行
    def _command_for(self, build: Build, step_name: str) -> list[str]:
        workers_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workers")
        if step_name in (PREPARE_A, PREPARE_B):
            module = "a" if step_name == PREPARE_A else "b"
            broken = "1" if (
                (module == "a" and build.broken_module == "a")
                or (module == "b" and build.broken_module == "b")
            ) else "0"
            script = os.path.join(workers_dir, "prepare_worker.py")
            return [self._python_exe, script, build.workdir, module, broken]

        if step_name in (COMPILE_A, COMPILE_B):
            module = "a" if step_name == COMPILE_A else "b"
            slow = "1" if build.slow in ("both", module) else "0"
            script = os.path.join(workers_dir, "compile_worker.py")
            return [self._python_exe, script, build.workdir, module, slow]

        # package
        artifact = os.path.join(self.artifacts_dir, f"artifact_{build.id}.zip")
        build.artifact_path = artifact
        script = os.path.join(workers_dir, "package_worker.py")
        return [self._python_exe, script, build.workdir, artifact]

    def _run_step(self, build: Build, step: Step) -> None:
        """执行单个步骤：抢工位 -> 启动子进程 -> 等子进程退出 -> 归还工位。"""
        slot_id = self._pool.acquire(build.id, build.cancel_event)
        if slot_id is None:
            # 等待工位期间构建已失败，该步骤未开工即撤下。
            with self._lock:
                if step.state == "queued":
                    step.state = "cancelled"
                self._lock.notify_all()
            return

        try:
            with self._lock:
                if build.cancel_event.is_set() or build.state != "running":
                    # 抢到工位的瞬间构建已被撤下：不启动进程，立即归还工位。
                    step.state = "cancelled"
                    self._lock.notify_all()
                    return
                step.state = "running"
                step.slot_id = slot_id
                step.started_at = time.time()
                self._lock.notify_all()

            command = self._command_for(build, step.name)
            try:
                proc = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=STEP_TIMEOUT,
                    check=False,
                )
                exit_code = proc.returncode
                log = (proc.stdout or "") + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                exit_code = -1
                log = f"步骤超时（{STEP_TIMEOUT}s），已终止。\n"
                log += (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                log += (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            except OSError as exc:
                exit_code = -1
                log = f"无法启动子进程: {exc}\n"

            with self._lock:
                step.exit_code = exit_code
                step.finished_at = time.time()
                step.log = log[-8000:]
                if exit_code == 0:
                    step.state = "success"
                else:
                    step.state = "failed"
                    # 编译（及任何步骤）失败：撤下本次构建，唤醒调度器。
                    build.cancel_event.set()
                self._lock.notify_all()
        finally:
            # 持有工位期间的任何出口都经过这里；已启动的进程退出后才归还工位。
            self._pool.release(slot_id)
            with self._lock:
                self._lock.notify_all()
