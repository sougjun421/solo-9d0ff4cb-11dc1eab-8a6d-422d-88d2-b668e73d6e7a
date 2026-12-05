"""打包阶段 worker：两个子模块均编译成功后，把 src 与字节码打成 zip 产物。

用法:
    python package_worker.py <workdir> <artifact_path>

打包前再次校验两个模块的 pyc 都存在，缺一即失败（正常流程下不会发生）。
"""

import os
import sys
import zipfile


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: package_worker.py <workdir> <artifact_path>", file=sys.stderr)
        return 2
    workdir, artifact_path = argv[1], argv[2]
    src_dir = os.path.join(workdir, "src")

    pyc_files = []
    for module in ("a", "b"):
        cache_dir = os.path.join(src_dir, module, "__pycache__")
        if not os.path.isdir(cache_dir):
            print(f"[package] 缺少字节码目录: {cache_dir}", file=sys.stderr)
            return 3
        found = [f for f in os.listdir(cache_dir) if f.endswith(".pyc")]
        if not found:
            print(f"[package] 模块 {module} 没有 pyc 文件", file=sys.stderr)
            return 3
        pyc_files.extend(os.path.join(cache_dir, f) for f in found)

    os.makedirs(os.path.dirname(artifact_path), exist_ok=True)
    with zipfile.ZipFile(artifact_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(src_dir):
            for name in files:
                full = os.path.join(root, name)
                zf.write(full, os.path.relpath(full, workdir))

    with zipfile.ZipFile(artifact_path) as zf:
        bad = zf.testzip()
        if bad is not None:
            print(f"[package] zip 校验失败: {bad}", file=sys.stderr)
            return 4
        names = zf.namelist()

    print(f"[package] 产物已生成: {artifact_path}")
    for name in names:
        print(f"  - {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
