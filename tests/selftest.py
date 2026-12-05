"""端到端自测（不依赖 pytest，直接 python tests/selftest.py 运行）。

覆盖：
1. 单工位正常构建：5 个步骤全部成功，产物 zip 可下载且含两个 pyc。
2. 单工位 + 语法错误：编译失败，未开工步骤撤下，终态后工位全部归还，无产物。
3. 慢编译 + 失败：已启动进程退出后才归还工位（构建耗时 >= 慢编译时长）。
4. 失败隔离：两个构建并行，失败构建不影响正常构建成功。
5. 工位调整规则：运行中锁定，空闲时可改，非法值拒绝。
6. HTTP 路由：首页/提交/详情/API/产物下载（成功 200，失败 404）。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.manager import (  # noqa: E402
    BuildManager,
    COMPILE_A,
    COMPILE_B,
    PACKAGE,
    PREPARE_A,
    PREPARE_B,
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
        time.sleep(0.1)
    raise TimeoutError(f"构建 {build_id} 未在 {timeout}s 内结束")


def fresh_manager(capacity: int) -> tuple[BuildManager, str]:
    data_dir = tempfile.mkdtemp(prefix="ci-selftest-")
    return BuildManager(data_dir=data_dir, capacity=capacity), data_dir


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


def test_single_workstation_compile_failure() -> None:
    print("\n=== 用例2：单工位 + 模块A语法错误，撤下未开工步骤 ===")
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
    check("package 已撤下", finished.steps[PACKAGE].state == "cancelled")
    check("compile_b 已撤下", finished.steps[COMPILE_B].state == "cancelled")
    check("prepare_b 成功或撤下（取决于排队时序）",
          finished.steps[PREPARE_B].state in ("success", "cancelled"),
          finished.steps[PREPARE_B].state)
    check("无产物文件", not (finished.artifact_path and os.path.isfile(finished.artifact_path)))
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("活动构建计数归零", manager.snapshot()["active_builds"] == 0)

    # 撤下的步骤绝不启动子进程：没有退出码、没有工位记录
    for name in (COMPILE_B, PACKAGE):
        s = finished.steps[name]
        check(f"{name} 未启动进程", s.exit_code is None and s.slot_id is None
              and s.started_at is None)
    shutil.rmtree(data_dir, ignore_errors=True)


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
    shutil.rmtree(data_dir, ignore_errors=True)


def main() -> int:
    test_single_workstation_success()
    test_single_workstation_compile_failure()
    test_slow_failure_slot_release()
    test_failure_isolation()
    test_http_routes()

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
