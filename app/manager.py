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

开工与收尾的同步约定（修复两类交错竞态）：

1. **开工提交点原子化**：步骤线程抢到工位后，在调度锁内二次检查取消标志，
   并在同一临界区中启动子进程（``Popen``）。失败步骤记录失败、设置构建
   取消事件、撤下所有尚未开工步骤的动作也在同一把调度锁内完成。因此
   “记录失败”与“启动一个尚未开工的兄弟步骤子进程”严格串行：失败先落锁，
   兄弟步骤只能被撤下，绝不会在失败之后才拉起子进程。
2. **撤下边界按“子进程是否已启动”划分**：调度器每轮扫描，凡处于
   ``pending/queued``（子进程尚未启动）的步骤，在构建出现失败时一律置为
   ``cancelled``；已经进入 ``running``（Popen 已提交）的步骤允许子进程
   自然跑完。
3. **收尾按工位归还计数**：每个执行线程在 ``finally`` 中先归还工位，再把
   构建的 ``in_flight`` 计数减一。调度器只有在“全部步骤终态且
   ``in_flight == 0``（即所有线程都已归还工位）”时才把构建置为
   success/failed、把活动构建计数减一。在此之前网页与 ``/api/state`` 看到的
   构建始终是 ``running``，步骤进度可查；其他构建照常竞争空闲工位。
4. 工位配置 ``set_capacity`` 仍在锁内复核“无活动构建且无占用”，与快照里的
   ``can_change_capacity`` 构成双保险：页面开放配置后，只要没有新构建提交，
   合法工位数一定保存成功。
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
TERMINAL_STEP_STATES = ("success", "failed", "cancelled")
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
        """获取一个工位；返回工位编号，若等待期间构建被取消则返回 None。

        抢到信号量许可后会再次检查取消事件：若失败撤下恰好发生在等待期间，
        立即交还许可，避免失败构建“抢到即占用”。
        """
        while not cancel_event.is_set():
            if self._sem.acquire(timeout=0.1):
                if cancel_event.is_set():
                    self._sem.release()
                    return None
                with self._cond:
                    self._next_slot += 1
                    slot_id = f"W{self._next_slot}"
                    self._occupants[slot_id] = build_id
                    return slot_id
        return None

    def release(self, slot_id: str) -> None:
        with self._cond:
            self._occupants.pop(slot_id, None)
        self._sem.release()


class _SubprocessHandle:
    """真实子进程句柄。

    ``Popen`` 在调度锁内创建（开工提交点），``wait`` 在锁外阻塞等待退出，
    因此等待期间状态接口仍可读取进度、其他构建也能使用空闲工位。
    """

    def __init__(self, command: list[str]):
        self._proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.pid: Optional[int] = self._proc.pid

    def wait(self, timeout: float) -> tuple[int, str]:
        try:
            stdout, stderr = self._proc.communicate(timeout=timeout)
            return self._proc.returncode, (stdout or "") + (stderr or "")
        except subprocess.TimeoutExpired as exc:
            try:
                self._proc.kill()
            except OSError:
                pass
            stdout, stderr = self._proc.communicate()

            def _decode(part: object) -> str:
                if part is None:
                    return ""
                if isinstance(part, str):
                    return part
                if isinstance(part, bytes):
                    return part.decode("utf-8", "replace")
                return str(part)

            log = f"步骤超时（{timeout:.0f}s），已终止。\n"
            log += _decode(exc.stdout) + _decode(exc.stderr)
            log += (stdout or "") + (stderr or "")
            return -1, log


@dataclass
class Step:
    name: str
    label: str
    dependencies: list[str]
    state: str = "pending"
    slot_id: Optional[str] = None
    pid: Optional[int] = None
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
            "pid": self.pid,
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
    # 已 spawn 但执行线程尚未走到最外层 finally 的步骤数；
    # 线程在归还工位之后才递减它，故它归零等价于“本构建全部工位已归还”。
    in_flight: int = 0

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
        if not isinstance(new_capacity, int) or isinstance(new_capacity, bool) or not (1 <= new_capacity <= 16):
            raise ValueError("工位总数必须是 1-16 的整数")
        with self._lock:
            if self._active > 0:
                raise RuntimeError(
                    "存在运行中的构建，无法修改工位总数"
                    "（构建需等本次构建全部工位归还后才报结束）"
                )
            if self._pool.in_use > 0:
                raise RuntimeError(
                    "工位仍被占用，无法修改工位总数"
                    "（已启动的子进程退出、工位归还后才能修改）"
                )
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
        pool_snapshot = self._pool.snapshot()
        with self._lock:
            builds = [b.to_dict() for b in sorted(
                self._builds.values(), key=lambda b: b.created_at, reverse=True
            )]
            active = self._active
        return {
            "pool": pool_snapshot,
            "active_builds": active,
            "builds": builds,
            # 双条件：活动计数归零且池内确无占用，页面才开放配置表单。
            # set_capacity 提交时还会在锁内再复核一次。
            "can_change_capacity": active == 0 and pool_snapshot["in_use"] == 0,
            "slow_choices": list(SLOW_CHOICES),
            "broken_choices": list(BROKEN_CHOICES),
        }

    def get_build(self, build_id: str) -> Optional[ Build]:
        with self._lock:
            return self._builds.get(build_id)

    # ------------------------------------------------------------------ 调度
    def _cancel_pending_steps_locked(self, build: Build) -> None:
        """失败撤下：所有子进程尚未启动（pending/queued）的步骤置 cancelled。

        已 running 的步骤其 Popen 提交点已过，不在撤下范围，允许跑完。
        调用方必须持有 self._lock。
        """
        build.cancel_event.set()
        changed = False
        for step_name in STEP_ORDER:
            step = build.steps[step_name]
            if step.state in ("pending", "queued"):
                step.state = "cancelled"
                changed = True
        if changed:
            self._lock.notify_all()

    def _advance_locked(self, build: Build) -> list[Step]:
        """推进一轮状态机：撤下受影响步骤、把依赖满足的 pending 步骤置 queued。

        返回本轮新获得开工资格、需要启动执行线程的步骤。调用方持锁。
        """
        failure_seen = build.cancel_event.is_set() or any(
            step.state == "failed" for step in build.steps.values()
        )
        to_spawn: list[Step] = []
        for step_name in STEP_ORDER:
            step = build.steps[step_name]
            if step.state != "pending":
                continue
            if failure_seen:
                # 本次构建已有失败：尚未开工的步骤全部撤下。
                step.state = "cancelled"
                self._lock.notify_all()
                continue
            dep_states = [build.steps[d].state for d in step.dependencies]
            # 依赖失败/取消 => 本步骤永远无法开工，直接撤下。
            if any(s in ("failed", "cancelled") for s in dep_states):
                step.state = "cancelled"
                self._lock.notify_all()
                continue
            if all(s == "success" for s in dep_states):
                step.state = "queued"
                to_spawn.append(step)
        return to_spawn

    def _settled_locked(self, build: Build) -> bool:
        """构建可否进入终态：所有步骤终态，且所有执行线程已收尾（工位已归还）。"""
        all_terminal = all(
            step.state in TERMINAL_STEP_STATES for step in build.steps.values()
        )
        return all_terminal and build.in_flight == 0

    def _scheduler(self, build: Build) -> None:
        """每个构建一个调度线程：依赖满足的步骤排队，失败则撤下未开工步骤。"""
        try:
            self._scheduler_loop(build)
        except Exception:  # 调度循环自身的兜底：避免构建永久卡在 running
            import traceback
            traceback.print_exc()
            with self._lock:
                if build.state == "running":
                    build.cancel_event.set()
                    for step in build.steps.values():
                        if step.state in ("pending", "queued"):
                            step.state = "cancelled"
                    build.state = "failed"
                    build.finished_at = time.time()
                    self._active -= 1
                    self._lock.notify_all()
        finally:
            # 兜底：确保取消事件被设置，唤醒任何还在等工位的线程。
            build.cancel_event.set()

    def _scheduler_loop(self, build: Build) -> None:
        while True:
            with self._lock:
                if build.state != "running":
                    break
                # 先处理“已失败步骤 -> 撤下所有未启动步骤”，再推进依赖。
                if any(step.state == "failed" for step in build.steps.values()):
                    self._cancel_pending_steps_locked(build)
                to_spawn = self._advance_locked(build)

                if self._settled_locked(build):
                    any_failed = any(
                        step.state in ("failed", "cancelled") for step in build.steps.values()
                    )
                    build.state = "failed" if any_failed else "success"
                    build.finished_at = time.time()
                    self._active -= 1
                    self._lock.notify_all()
                    break

                for step in to_spawn:
                    build.in_flight += 1
                    try:
                        thread = threading.Thread(
                            target=self._run_step,
                            args=(build, step),
                            name=f"{build.id}-{step.name}",
                            daemon=True,
                        )
                        thread.start()
                    except Exception:
                        # 线程都起不来：退回计数并把该步骤记失败，避免计数泄漏。
                        build.in_flight -= 1
                        step.state = "failed"
                        step.exit_code = -1
                        step.log = "无法创建执行线程"
                        self._cancel_pending_steps_locked(build)
                self._lock.wait(timeout=1.0)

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

    def _start_process(self, build: Build, step: Step, command: list[str]) -> _SubprocessHandle:
        """启动步骤子进程的接缝；生产路径为真实 Popen，自测可替换为脚本化句柄。

        调用方持有 self._lock —— 本方法返回即代表“子进程已提交启动”，
        是失败撤下边界中的开工提交点。
        """
        return _SubprocessHandle(command)

    def _run_step(self, build: Build, step: Step) -> None:
        """执行单个步骤：抢工位 -> 锁内开工并启动子进程 -> 锁外等退出 -> 归还工位。"""
        # 捕获本次使用的池引用：配置调整只会在全部构建收尾后替换池，
        # 这里仍固定引用，保证 acquire/release 落在同一个池上。
        pool = self._pool
        slot_id: Optional[str] = None
        try:
            slot_id = pool.acquire(build.id, build.cancel_event)
            if slot_id is None:
                # 等待工位期间构建已失败/被撤下，该步骤未开工即撤下。
                with self._lock:
                    if step.state == "queued":
                        step.state = "cancelled"
                    self._lock.notify_all()
                return

            launch_error: Optional[str] = None
            handle: Optional[_SubprocessHandle] = None
            with self._lock:
                # 开工闸门：与失败记录/撤下扫描互斥。若失败先落锁，
                # 这里看到取消标志或步骤已被调度器置 cancelled，绝不启动进程。
                if (
                    build.cancel_event.is_set()
                    or build.state != "running"
                    or step.state == "cancelled"
                ):
                    step.state = "cancelled"
                    self._lock.notify_all()
                    return

                step.state = "running"
                step.slot_id = slot_id
                step.started_at = time.time()
                command = self._command_for(build, step.name)
                try:
                    # 原子开工提交点：Popen 在调度锁内完成。
                    handle = self._start_process(build, step, command)
                    step.pid = handle.pid
                except OSError as exc:
                    launch_error = f"无法启动子进程: {exc}\n"
                self._lock.notify_all()

            # 等待子进程退出期间不持调度锁：网页可查进度，其他构建可抢空闲工位。
            if handle is not None:
                exit_code, log = handle.wait(STEP_TIMEOUT)
            else:
                exit_code, log = -1, launch_error or "无法启动子进程\n"

            with self._lock:
                step.exit_code = exit_code
                step.finished_at = time.time()
                step.log = log[-8000:]
                if exit_code == 0:
                    step.state = "success"
                else:
                    step.state = "failed"
                    # 记录失败并立即撤下本次构建所有尚未启动子进程的步骤；
                    # 调度器下一轮还会幂等再扫一遍依赖关系。
                    self._cancel_pending_steps_locked(build)
                self._lock.notify_all()
        except Exception as exc:  # 兜底：调度/启动异常也要让步骤终态、构建可收尾
            with self._lock:
                if step.state not in TERMINAL_STEP_STATES:
                    step.state = "failed"
                    step.exit_code = -1
                    step.finished_at = time.time()
                    step.log = (step.log or "") + f"\n调度异常: {exc!r}"
                    self._cancel_pending_steps_locked(build)
                self._lock.notify_all()
        finally:
            # 关键顺序：先归还工位（进程已退出/启动失败），再递减在飞计数。
            # 调度器据此保证“全部工位归还后构建才报结束”。
            if slot_id is not None:
                pool.release(slot_id)
            with self._lock:
                build.in_flight = max(0, build.in_flight - 1)
                self._lock.notify_all()
