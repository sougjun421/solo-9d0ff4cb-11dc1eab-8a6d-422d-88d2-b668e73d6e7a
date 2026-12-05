"""准备阶段 worker：为样例生成一个独立的 Python 子模块源码。

用法:
    python prepare_worker.py <workdir> <module:a|b> <broken:0|1>

产出:
    <workdir>/src/<module>/__init__.py
broken=1 时写入带语法错误的源码，供编译阶段复现编译失败。
"""

import os
import sys


VALID_TEMPLATE = '''"""样例子模块 {module}（由 prepare_worker 生成）。"""

VALUE = {value}


def add(x, y):
    """简单加法。"""
    return x + y
'''

BROKEN_TEMPLATE = '''"""样例子模块 {module}：本文件故意包含语法错误。"""

VALUE = {value}


def broken(:
    # 缺少参数右括号，py_compile 会抛 SyntaxError
    return "oops"
'''


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: prepare_worker.py <workdir> <module:a|b> <broken:0|1>", file=sys.stderr)
        return 2
    workdir, module, broken_flag = argv[1], argv[2], argv[3]
    if module not in ("a", "b") or broken_flag not in ("0", "1"):
        print("参数非法", file=sys.stderr)
        return 2

    module_dir = os.path.join(workdir, "src", module)
    os.makedirs(module_dir, exist_ok=True)
    init_path = os.path.join(module_dir, "__init__.py")
    template = BROKEN_TEMPLATE if broken_flag == "1" else VALID_TEMPLATE
    with open(init_path, "w", encoding="utf-8") as fh:
        fh.write(template.format(module=module, value=1 if module == "a" else 2))

    print(f"[prepare] wrote {init_path} (broken={broken_flag})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
