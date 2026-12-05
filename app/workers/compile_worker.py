"""编译阶段 worker：把指定子模块编成字节码（pyc）。

用法:
    python compile_worker.py <workdir> <module:a|b> <slow:0|1>

- slow=1 时先 sleep 模拟慢编译（便于观察工位长时间占用）。
- 使用 py_compile 编译 <workdir>/src/<module>/__init__.py；
  源码含语法错误时 py_compile 抛 py_compile.PyCompileError，退出码非 0。
"""

import os
import py_compile
import sys
import time

SLOW_SECONDS = 3.0


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: compile_worker.py <workdir> <module:a|b> <slow:0|1>", file=sys.stderr)
        return 2
    workdir, module, slow_flag = argv[1], argv[2], argv[3]
    if module not in ("a", "b") or slow_flag not in ("0", "1"):
        print("参数非法", file=sys.stderr)
        return 2

    source = os.path.join(workdir, "src", module, "__init__.py")
    if not os.path.isfile(source):
        print(f"[compile] 源码不存在: {source}", file=sys.stderr)
        return 3

    if slow_flag == "1":
        print(f"[compile] module {module}: 慢编译，sleep {SLOW_SECONDS}s ...", flush=True)
        time.sleep(SLOW_SECONDS)

    try:
        pyc_path = py_compile.compile(source, doraise=True)
    except py_compile.PyCompileError as exc:
        print(f"[compile] module {module} 编译失败:", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        return 1

    print(f"[compile] module {module} OK -> {pyc_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
