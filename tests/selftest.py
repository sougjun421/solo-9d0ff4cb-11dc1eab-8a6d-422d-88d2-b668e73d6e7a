"""端到端自测（不依赖 pytest，直接 python tests/selftest.py 运行）。

覆盖：
1. 单工位正常构建：5 个步骤全部成功，产物 zip 可下载且含两个 pyc。
2. 单工位 + 语法错误：编译失败；按“子进程是否已启动”边界校验撤下结果
   （cancelled 步骤绝无进程痕迹，success/failed 步骤必有退出码与工位）。
3. 慢编译失败：已启动进程退出后才归还工位（构建耗时 >= 慢编译时长）。
4. 失败隔离：两个构建并行，失败构建不影响正常构建成功。
5. HTTP 路由：首页/提交/详情/API/产物下载（成功 200，失败 404）。
6. 失败与开工交错（脚本化句柄确定性编排）：
   - 两工位下用排序池把兄弟编译的获取挡在闸门外：失败步骤先报错后，
     尚未拿到工位、未启动子进程的兄弟编译被撤下，放行后也绝不开工；
   - 两工位下已启动的兄弟步骤不撤下，失败后构建仍报 running，
     等兄弟子进程退出、工位归还后才进终态。
   单工位全链路与单工位失败边界另由用例 1/2/3 以真实子进程覆盖。
7. 最后一个工位归还闸门：阻塞最后一步，采样证明“报结束时工位必已归还”；
   终态快照开放配置后，无新构建提交即可保存合法工位数；池占用守卫生效。
8. HTTP 工位配置流程：空闲保存 302 生效，运行中保存 400，非法值 400。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.manager import (  # noqa: E402
    BuildManager,
    WorkstationPool,
    COMPILE_A,
    COMPILE_B,
    PACKAGE,
    PREPARE_A,
    PREPARE_B,
    STEP_ORDER,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


def wait_terminal(manager: BuildManager, build_id: str, timeout: float = 60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        build = manager.get_build(build_id)
        if build.state != "running":
            return build
        time.sleep(0.05)
    raise TimeoutError(f"构建 {build_id} 未在 {timeout}s 内结束")


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.005) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def fresh_manager(capacity: int) -> tuple[BuildManager, str]:
    data_dir = tempfile.mkdtemp(prefix="ci-selftest-")
    return BuildManager(data_dir=data_dir, capacity=capacity), data_dir


# ---------------------------------------------------------------------------
# 脚本化进程句柄：用确定性事件编排“失败 vs 开工”的交错时序
# ---------------------------------------------------------------------------

class ScriptedHandle:
    """替代真实子进程的句柄；wait() 可阻塞在事件上以放大/固定交错窗口。"""

    def __init__(self, exit_code: int = 0, log: str = "scripted ok",
                 block: threading.Event | None = None, pid: int | None = None):
        self.pid = pid if pid is not None else 30000 + (id(self) % 10000)
        self._exit_code = exit_code
        self._log = log
        self._block = block

    def wait(self, timeout: float | None = None) -> tuple[int, str]:
        if self._block is not None:
            self._block.wait(timeout=60)
        return self._exit_code, self._log

    def kill(self) -> None:  # 与真实句柄接口对齐
        pass


class ScriptedManager(BuildManager):
    """把步骤进程替换为脚本句柄，并记录每个步骤的开工（Popen 提交点）次数。"""

    def __init__(self, data_dir: str, capacity: int, handlers: dict):
        super().__init__(data_dir=data_dir, capacity=capacity)
        self._handlers = handlers
        self.started_steps: list[str] = []
        self._started_lock = threading.Lock()
        self._pid_seq = 40000

    def _start_process(self, build, step, command):  # noqa: D401
        with self._started_lock:
            self.started_steps.append(step.name)
            self._pid_seq += 1
            pid = self._pid_seq
        factory = self._handlers.get(step.name)
        if factory is None:
            handle = ScriptedHandle(0, f"scripted ok: {step.name}", pid=pid)
        else:
            handle = factory()
            handle.pid = pid
        return handle


def ok_handle() -> ScriptedHandle:
    return ScriptedHandle(0, "scripted success")


class OrderingPool(WorkstationPool):
    """测试用工位池：把 compile_b 执行线程的获取挡在闸门上，直到测试放行。

    这样可确定性制造「compile_a 先失败并撤下构建，compile_b 尚未获取工位、
    更未启动子进程」的交错，而不依赖线程调度先后。
    """

    def __init__(self, capacity: int, b_gate: threading.Event):
        super().__init__(capacity)
        self._b_gate = b_gate

    def acquire(self, build_id: str, cancel_event: threading.Event):
        if threading.current_thread().name.endswith(f"-{COMPILE_B}"):
            self._b_gate.wait(timeout=60)
        return super().acquire(build_id, cancel_event)


# ---------------------------------------------------------------------------
# 用例 1：单工位正常构建（真实子进程全链路）
# ---------------------------------------------------------------------------

def test_single_workstation_success() -> None:
    print("\n=== 用例1：单工位正常构建 ===")
    manager, data_dir = fresh_manager(capacity=1)
    check("初始工位为 1", manager.get_capacity() == 1)

    build = manager.submit_build("single-ok", slow="none", broken_module="none")
    finished = wait_terminal(manager, build.id)

    check("构建成功", finished.state == "success", finished.state)
    states = {name: finished.steps[name].state for name in
              (PREPARE_A, PREPARE_B, COMPILE_A, COMPILE_B, PACKAGE)}
    check("五个步骤全部 success", all(s == "success" for s in states.values()), str(states))
    check("每步都记录了工位", all(
        finished.steps[n].slot_id is not None for n in states
    ))
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("活动构建计数归零", manager.snapshot()["active_builds"] == 0)

    # 两个子模块各自产生 pyc
    pyc_count = 0
    for module in ("a", "b"):
        cache = os.path.join(finished.workdir, "src", module, "__pycache__")
        pyc_count += len([f for f in os.listdir(cache) if f.endswith(".pyc")])
    check("两个 pyc 字节码文件存在", pyc_count == 2, f"pyc={pyc_count}")

    artifact = finished.artifact_path
    check("产物路径已登记", bool(artifact) and os.path.isfile(artifact))
    with zipfile.ZipFile(artifact) as zf:
        names = zf.namelist()
    check("zip 内含两份源码与两份 pyc",
          sum(n.endswith(".pyc") for n in names) == 2
          and sum(n.endswith("__init__.py") for n in names) == 2, str(names))
    shutil.rmtree(data_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 2：单工位 + 语法错误（真实子进程；按开工边界做不变量校验）
# ---------------------------------------------------------------------------

def test_single_workstation_compile_failure() -> None:
    print("\n=== 用例2：单工位 + 模块A语法错误，按开工边界校验撤下 ===")
    manager, data_dir = fresh_manager(capacity=1)
    build = manager.submit_build("broken-a", slow="none", broken_module="a")
    finished = wait_terminal(manager, build.id)

    check("构建状态 failed", finished.state == "failed", finished.state)
    check("prepare_a 成功（语法错误在编译期才暴露）",
          finished.steps[PREPARE_A].state == "success")
    check("compile_a failed 且退出码非 0",
          finished.steps[COMPILE_A].state == "failed"
          and finished.steps[COMPILE_A].exit_code not in (0, None),
          f"exit={finished.steps[COMPILE_A].exit_code}")
    check("compile_a 日志含 SyntaxError",
          "SyntaxError" in finished.steps[COMPILE_A].log)
    check("失败源确为 compile_a", finished.steps[COMPILE_A].state == "failed")
    check("package 已撤下", finished.steps[PACKAGE].state == "cancelled")
    check("无产物文件", not (finished.artifact_path and os.path.isfile(finished.artifact_path)))
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("活动构建计数归零", manager.snapshot()["active_builds"] == 0)

    # 开工边界不变量：撤下的步骤绝不能有任何“已启动”痕迹；
    # 跑完的步骤必有 pid/退出码/工位。兄弟 compile_b 可能因调度先后
    # 先于 compile_a 启动并成功（语义允许），也可能被撤下，两种都合法。
    for name in STEP_ORDER:
        s = finished.steps[name]
        if s.state == "cancelled":
            check(f"{name} 撤下且从未启动子进程",
                  s.exit_code is None and s.slot_id is None
                  and s.pid is None and s.started_at is None,
                  f"state={s.state} slot={s.slot_id} pid={s.pid} exit={s.exit_code}")
        elif s.state in ("success", "failed"):
            check(f"{name} 已启动并留下 pid/工位/退出码",
                  s.pid is not None and s.slot_id is not None
                  and s.exit_code is not None and s.started_at is not None,
                  f"state={s.state} slot={s.slot_id} pid={s.pid} exit={s.exit_code}")
    shutil.rmtree(data_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 3：慢编译失败，工位在进程退出后才归还
# ---------------------------------------------------------------------------

def test_slow_failure_slot_release() -> None:
    print("\n=== 用例3：慢编译失败，进程退出后才归还工位 ===")
    manager, data_dir = fresh_manager(capacity=1)
    t0 = time.time()
    build = manager.submit_build("slow-broken", slow="a", broken_module="a")
    seen_in_use_during = False
    while True:
        b = manager.get_build(build.id)
        if b.state != "running":
            break
        if manager.snapshot()["pool"]["in_use"] > 0:
            seen_in_use_during = True
        time.sleep(0.05)
    elapsed = time.time() - t0

    check("运行期间观察到工位占用", seen_in_use_during)
    check("慢编译子进程跑满约 3s 才退出（工位未提前归还）", elapsed >= 2.8,
          f"elapsed={elapsed:.2f}s")
    check("结束后工位归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("构建 failed", b.state == "failed")
    shutil.rmtree(data_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 4：失败隔离 + 工位调整规则
# ---------------------------------------------------------------------------

def test_failure_isolation() -> None:
    print("\n=== 用例4：失败构建不影响其他构建（2 工位并行）===")
    manager, data_dir = fresh_manager(capacity=2)
    broken = manager.submit_build("broken-b", slow="none", broken_module="b")
    ok = manager.submit_build("ok-build", slow="none", broken_module="none")
    b1 = wait_terminal(manager, broken.id)
    b2 = wait_terminal(manager, ok.id)

    check("故障构建 failed", b1.state == "failed")
    check("正常构建 success", b2.state == "success", b2.state)
    check("正常构建产物存在", os.path.isfile(b2.artifact_path))
    check("工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)

    # 运行中调整工位被拒绝
    manager2, data_dir2 = fresh_manager(capacity=2)
    manager2.submit_build("lock-test", slow="a", broken_module="none")
    time.sleep(0.3)
    locked = False
    try:
        manager2.set_capacity(3)
    except RuntimeError:
        locked = True
    check("运行中修改工位被拒绝", locked)
    b = wait_terminal(manager2, manager2.snapshot()["builds"][0]["id"])
    manager2.set_capacity(1)
    check("空闲后可调整为 1 工位", manager2.get_capacity() == 1)
    for bad in (0, -1, 17):
        try:
            manager2.set_capacity(bad)
            valid = False
        except ValueError:
            valid = True
        check(f"非法工位值 {bad} 被拒绝", valid)
    shutil.rmtree(data_dir, ignore_errors=True)
    shutil.rmtree(data_dir2, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 6：失败与开工交错（确定性脚本编排，两条交错路径）
# ---------------------------------------------------------------------------

def test_failure_interleaved_with_start() -> None:
    print("\n=== 用例6：失败与开工交错（脚本化确定性编排）===")

    # --- 6a：两工位下，compile_a 的脚本进程阻塞并占着一个工位；
    #     compile_b 的获取被 OrderingPool 挡在闸门外（尚未拿到工位、
    #     更未启动子进程）。测试放开 A 后 A 才失败撤下；随后放行 B 的
    #     获取，B 必须因取消直接退出、从未启动。 ---
    data_dir = tempfile.mkdtemp(prefix="ci-interleave-fail-first-")
    a_hold = threading.Event()
    b_gate = threading.Event()
    mgr = ScriptedManager(data_dir, capacity=2, handlers={
        PREPARE_A: ok_handle,
        PREPARE_B: ok_handle,
        COMPILE_A: lambda: ScriptedHandle(
            exit_code=1, log="SyntaxError: scripted broken a", block=a_hold),
        # COMPILE_B / PACKAGE 故意不提供 handler：一旦开工就会被
        # started_steps 与终态断言抓到。
    })
    mgr._pool = OrderingPool(2, b_gate)
    build = mgr.submit_build("interleave-fail-first", slow="none", broken_module="a")

    check("compile_a 已到达开工提交点",
          wait_for(lambda: COMPILE_A in mgr.started_steps))
    check("compile_b 已排队（获取被排序闸门挡住，尚未拿到工位）",
          wait_for(lambda: mgr.get_build(build.id).steps[COMPILE_B].state == "queued"))
    # 等准备步骤的工位全部释放，池中只剩 A 占用的那一个。
    check("池中只剩失败步骤占用的一个工位且归属本构建",
          wait_for(lambda: mgr.snapshot()["pool"]["in_use"] == 1
                   and mgr.snapshot()["pool"]["occupants"]
                   and mgr.snapshot()["pool"]["occupants"][0]["build_id"] == build.id,
                   timeout=5),
          str(mgr.snapshot()["pool"]))

    during = mgr.snapshot()
    check("收尾闸门未开：active=1 且配置不可改",
          during["active_builds"] == 1 and during["can_change_capacity"] is False)

    a_hold.set()  # A 子进程退出码 1 -> 记录失败、撤下 B、归还工位
    check("compile_a 失败已落账并触发撤下",
          wait_for(lambda: mgr.get_build(build.id).steps[COMPILE_A].state == "failed"))
    b_gate.set()  # 放行 B 的工位获取；此时取消事件已置位，acquire 直接返回 None
    finished = wait_terminal(mgr, build.id)

    check("6a 构建终态 failed", finished.state == "failed", finished.state)
    sb = finished.steps[COMPILE_B]
    check("6a compile_b 被撤下", sb.state == "cancelled", sb.state)
    check("6a compile_b 从未启动子进程（无开工记录/pid/工位/退出码）",
          COMPILE_B not in mgr.started_steps
          and sb.pid is None and sb.slot_id is None
          and sb.exit_code is None and sb.started_at is None,
          f"started={mgr.started_steps}")
    sp = finished.steps[PACKAGE]
    check("6a package 被撤下且从未启动",
          sp.state == "cancelled" and PACKAGE not in mgr.started_steps)
    check("6a compile_a 记录失败退出码",
          finished.steps[COMPILE_A].state == "failed"
          and finished.steps[COMPILE_A].exit_code == 1)
    check("6a 终态工位全归还、活动计数归零",
          mgr.snapshot()["pool"]["in_use"] == 0
          and mgr.snapshot()["active_builds"] == 0)
    shutil.rmtree(data_dir, ignore_errors=True)

    # --- 6b：两工位。compile_b 已开工并阻塞在“子进程运行”中；
    #     compile_a 先失败。已启动的 B 不撤下，构建继续报 running，
    #     直到 B 退出、工位归还后构建才进终态。 ---
    data_dir2 = tempfile.mkdtemp(prefix="ci-interleave-started-drains-")
    a_hold2 = threading.Event()
    b_hold = threading.Event()
    mgr2 = ScriptedManager(data_dir2, capacity=2, handlers={
        PREPARE_A: ok_handle,
        PREPARE_B: ok_handle,
        COMPILE_A: lambda: ScriptedHandle(
            exit_code=1, log="SyntaxError: scripted broken a", block=a_hold2),
        COMPILE_B: lambda: ScriptedHandle(
            exit_code=0, log="compile b scripted ok", block=b_hold),
        PACKAGE: ok_handle,  # 不应被调用（A 失败导致 package 撤下）
    })
    build2 = mgr2.submit_build("interleave-started-drains",
                               slow="none", broken_module="a")

    check("6b 两路编译均已到达开工提交点",
          wait_for(lambda: COMPILE_A in mgr2.started_steps
                   and COMPILE_B in mgr2.started_steps),
          f"started={mgr2.started_steps}")

    a_hold2.set()  # A 先失败；B 仍在“子进程运行”中
    check("6b compile_a 失败已落账",
          wait_for(lambda: mgr2.get_build(build2.id).steps[COMPILE_A].state == "failed"))
    time.sleep(0.05)  # 留出调度器撤下扫描的时间（B 已 running，应不受影响）

    live = mgr2.get_build(build2.id)
    mid = mgr2.snapshot()
    check("6b 已启动的 compile_b 保持 running（不撤下）",
          live.steps[COMPILE_B].state == "running", live.steps[COMPILE_B].state)
    check("6b 等待兄弟退出期间构建仍报 running、active=1",
          live.state == "running" and mid["active_builds"] == 1,
          f"build={live.state} active={mid['active_builds']}")
    check("6b B 的工位在子进程退出前不归还（in_use=1 且归属本构建）",
          mid["pool"]["in_use"] == 1
          and any(o["build_id"] == build2.id for o in mid["pool"]["occupants"]),
          str(mid["pool"]))
    check("6b package 已撤下且未启动",
          live.steps[PACKAGE].state == "cancelled"
          and PACKAGE not in mgr2.started_steps)

    b_hold.set()  # B 的子进程正常退出 -> 归还最后一个工位 -> 构建收尾
    finished2 = wait_terminal(mgr2, build2.id)
    check("6b 构建终态 failed（失败源 A）", finished2.state == "failed", finished2.state)
    check("6b 已启动的 compile_b 跑完并 success、有退出码",
          finished2.steps[COMPILE_B].state == "success"
          and finished2.steps[COMPILE_B].exit_code == 0
          and finished2.steps[COMPILE_B].slot_id is not None)
    check("6b B 退出后工位全部归还、活动归零",
          mgr2.snapshot()["pool"]["in_use"] == 0
          and mgr2.snapshot()["active_builds"] == 0)
    shutil.rmtree(data_dir2, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 7：最后一个工位归还闸门 + 配置开放后可保存
# ---------------------------------------------------------------------------

def test_last_workstation_release_gate() -> None:
    print("\n=== 用例7：最后一个工位归还后才报结束；配置随后可保存 ===")
    data_dir = tempfile.mkdtemp(prefix="ci-last-slot-")
    pkg_hold = threading.Event()
    mgr = ScriptedManager(data_dir, capacity=2, handlers={
        PREPARE_A: ok_handle,
        PREPARE_B: ok_handle,
        COMPILE_A: ok_handle,
        COMPILE_B: ok_handle,
        PACKAGE: lambda: ScriptedHandle(
            exit_code=0, log="zip scripted ok", block=pkg_hold),
    })

    samples: list[tuple] = []
    stop_sampler = threading.Event()

    def sampler() -> None:
        while not stop_sampler.is_set():
            snap = mgr.snapshot()
            b = snap["builds"][0] if snap["builds"] else None
            samples.append((
                b["state"] if b else None,
                snap["active_builds"],
                snap["pool"]["in_use"],
                tuple(o["build_id"] for o in snap["pool"]["occupants"]),
                snap["can_change_capacity"],
            ))
            time.sleep(0.001)

    sampler_thread = threading.Thread(target=sampler, name="gate-sampler", daemon=True)
    sampler_thread.start()

    build = mgr.submit_build("last-slot-gate", slow="none", broken_module="none")
    check("package 到达开工提交点", wait_for(lambda: PACKAGE in mgr.started_steps))
    pkg_step = mgr.get_build(build.id).steps[PACKAGE]
    check("最后一步 package 处于 running 且持有工位编号",
          pkg_step.state == "running" and pkg_step.slot_id is not None,
          f"state={pkg_step.state} slot={pkg_step.slot_id}")

    mid = mgr.snapshot()
    mid_build = mid["builds"][0]
    check("最后一步等待退出期间 API 仍报 running / active=1 / 配置锁定",
          mid_build["state"] == "running" and mid["active_builds"] == 1
          and mid["can_change_capacity"] is False and mid["pool"]["in_use"] == 1,
          f"state={mid_build['state']} pool={mid['pool']}")
    step_states = {s["name"]: s["state"] for s in mid_build["steps"]}
    check("等待子进程退出期间网页/API 仍能查到完整步骤进度",
          step_states[PREPARE_A] == step_states[PREPARE_B] == "success"
          and step_states[COMPILE_A] == step_states[COMPILE_B] == "success"
          and step_states[PACKAGE] == "running",
          str(step_states))

    pkg_hold.set()  # 最后一个子进程退出
    finished = wait_terminal(mgr, build.id)
    stop_sampler.set()
    sampler_thread.join(timeout=2)

    check("构建成功", finished.state == "success", finished.state)
    final_snap = mgr.snapshot()
    check("终态工位全部归还、活动归零",
          final_snap["pool"]["in_use"] == 0 and final_snap["active_builds"] == 0)

    violations = [
        s for s in samples
        if (s[0] in ("success", "failed") or s[1] == 0) and s[2] > 0
    ]
    check("高频采样全程未出现“已报结束但工位未归还”",
          not violations, f"违规采样 {len(violations)} 条，例: {violations[:3]}")
    open_while_busy = [s for s in samples if s[4] is True and s[2] > 0]
    check("全程未出现“配置开放但工位仍占用”",
          not open_while_busy, f"违规 {len(open_while_busy)} 条")

    # 页面已开放配置；期间没有新构建提交 => 合法工位数必须保存成功。
    check("终态快照开放工位配置", final_snap["can_change_capacity"] is True)
    check("开放配置后保存合法工位数 4 成功",
          mgr.set_capacity(4) == 4 and mgr.get_capacity() == 4)

    # 后端池占用守卫独立复核：手动占一个工位时改配置必须被拒。
    occupant_event = threading.Event()
    manual_slot = mgr._pool.acquire("manual-occupant", occupant_event)
    guard_message = ""
    try:
        mgr.set_capacity(2)
    except RuntimeError as exc:
        guard_message = str(exc)
    check("仍有工位占用时保存配置被后端拒绝（400 语义）",
          bool(guard_message) and "工位" in guard_message, guard_message)
    mgr._pool.release(manual_slot)
    check("工位释放后保存工位数 2 成功", mgr.set_capacity(2) == 2)
    shutil.rmtree(data_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 用例 5 / 8：HTTP 路由与工位配置表单流程
# ---------------------------------------------------------------------------

def test_http_routes() -> None:
    print("\n=== 用例5：HTTP 路由与产物下载 ===")
    data_dir = tempfile.mkdtemp(prefix="ci-http-")
    app = create_app(data_dir=data_dir, initial_capacity=1)
    client = app.test_client()

    resp = client.get("/")
    check("首页 200", resp.status_code == 200)

    resp = client.post("/builds", data={"name": "web-ok", "slow": "none",
                                        "broken_module": "none"})
    check("提交构建后 302 跳转", resp.status_code == 302)
    build_id = resp.headers["Location"].rstrip("/").split("/")[-1]

    manager = app.config["MANAGER"]
    finished = wait_terminal(manager, build_id)
    check("HTTP 提交的构建成功", finished.state == "success")

    resp = client.get(f"/builds/{build_id}")
    check("详情页 200", resp.status_code == 200)
    resp = client.get("/api/state")
    check("状态 API 200 且含工位快照",
          resp.status_code == 200 and resp.get_json()["pool"]["capacity"] == 1)
    resp = client.get(f"/builds/{build_id}/artifact")
    check("成功产物可下载", resp.status_code == 200
          and resp.headers["Content-Type"] == "application/zip")

    # 失败构建的产物 404
    bad = manager.submit_build("web-bad", slow="none", broken_module="a")
    wait_terminal(manager, bad.id)
    resp = client.get(f"/builds/{bad.id}/artifact")
    check("失败构建无产物下载（404）", resp.status_code == 404)
    resp = client.get("/builds/nonexistent")
    check("未知构建 404", resp.status_code == 404)

    # 非法表单 400
    resp = client.post("/builds", data={"name": "x", "slow": "nope",
                                        "broken_module": "none"})
    check("非法参数返回 400", resp.status_code == 400)

    # 工位配置表单：空闲保存合法值 -> 302 且生效；非法值 -> 400
    resp = client.post("/workstations", data={"capacity": "3"})
    check("空闲时 POST /workstations capacity=3 返回 302",
          resp.status_code == 302 and manager.get_capacity() == 3)
    resp = client.get("/api/state")
    check("API 反映新工位数且 can_change_capacity=true",
          resp.get_json()["pool"]["capacity"] == 3
          and resp.get_json()["can_change_capacity"] is True)
    resp = client.post("/workstations", data={"capacity": "99"})
    check("工位值 99 返回 400", resp.status_code == 400)
    resp = client.post("/workstations", data={"capacity": "abc"})
    check("非数字工位值返回 400", resp.status_code == 400)
    shutil.rmtree(data_dir, ignore_errors=True)


def test_http_workstation_lock_during_run() -> None:
    print("\n=== 用例8：运行中网页锁定工位配置，结束后可保存 ===")
    data_dir = tempfile.mkdtemp(prefix="ci-http-cfg-lock-")
    app = create_app(data_dir=data_dir, initial_capacity=2)
    client = app.test_client()
    manager = app.config["MANAGER"]

    resp = client.post("/workstations", data={"capacity": "1"})
    check("空闲先把工位设为 1（302 生效）",
          resp.status_code == 302 and manager.get_capacity() == 1)

    resp = client.post("/builds", data={"name": "cfg-lock-slow",
                                        "slow": "a", "broken_module": "none"})
    check("慢编译构建提交 302", resp.status_code == 302)
    build_id = resp.headers["Location"].rstrip("/").split("/")[-1]

    check("构建进入运行且有工位占用",
          wait_for(lambda: manager.get_build(build_id).state == "running"
                   and manager.snapshot()["pool"]["in_use"] >= 1))
    time.sleep(0.2)  # 确认慢编译已在子进程中 sleep

    resp = client.post("/workstations", data={"capacity": "2"})
    check("运行中提交工位修改返回 400", resp.status_code == 400)
    resp = client.get("/")
    check("运行中首页配置控件处于 disabled",
          resp.status_code == 200 and b'name="capacity"' in resp.data
          and b"disabled" in resp.data)
    resp = client.get("/api/state")
    state = resp.get_json()
    check("运行中 API can_change_capacity=false 且 active_builds=1",
          state["can_change_capacity"] is False and state["active_builds"] == 1)

    finished = wait_terminal(manager, build_id)
    check("慢构建最终成功", finished.state == "success", finished.state)
    resp = client.post("/workstations", data={"capacity": "2"})
    check("构建结束（全部工位归还）后保存 capacity=2 返回 302",
          resp.status_code == 302 and manager.get_capacity() == 2)
    shutil.rmtree(data_dir, ignore_errors=True)


def main() -> int:
    test_single_workstation_success()
    test_single_workstation_compile_failure()
    test_slow_failure_slot_release()
    test_failure_isolation()
    test_failure_interleaved_with_start()
    test_last_workstation_release_gate()
    test_http_routes()
    test_http_workstation_lock_during_run()

    total = len(RESULTS)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n===== 自测结果：{passed}/{total} 通过 =====")
    failed = [name for name, ok, _ in RESULTS if not ok]
    if failed:
        print("失败项：")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
