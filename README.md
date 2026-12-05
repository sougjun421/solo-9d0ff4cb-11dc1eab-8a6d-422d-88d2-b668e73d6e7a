# 共享 CI 主机 Flask 构建页

一个面向共享 CI 主机的轻量构建页面：可配置工位（并发资源槽）总数，运行中也能继续
提交构建，每份样例经历「准备两个独立 Python 子模块 → 分别在独立子进程中编译为
字节码 → 全部成功后打包 zip」的流水线，页面实时展示工位占用与各步骤结果，成功
产物可下载。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 初始工位总数由环境变量 `CI_WORKSTATIONS` 控制（默认 2），也可在网页上、
  且仅在没有运行中构建时调整。
- 构建工作区与 zip 产物保存在命名卷 `ci-data`（容器内 `/data`），重建容器不丢。
- 容器使用 gunicorn **单 worker + 多线程**启动。构建状态在进程内存中维护，
  多 worker 会各自持有独立状态，因此禁止增加 worker 数。

本地无 Docker 时的开发启动：

```bash
pip install -r requirements.txt
python -m app            # Flask 开发服务器，监听 :8000
```

## 功能与使用

1. **设置工位总数**：首页「工位配置」表单。存在运行中构建或工位被占用时表单锁定，
   后端同样拒绝修改（返回 400）。只设 1 个工位也能完整跑完整条构建（步骤串行）。
2. **提交构建**：运行中可继续提交，抢不到工位的步骤进入 `queued` 排队。
   每份样例可选：
   - 放慢编译：`none / a / b / both`，被选中的模块编译前 sleep 3s，便于观察占用；
   - 注入语法错误：`none / a / b`，对应模块的准备阶段写入带 `SyntaxError` 的源码。
3. **构建步骤**（准备/编译/打包共用工位）：

   ```
   prepare_a ┐
             ├─ compile_a ┐
   prepare_b ┘            ├─ package
                compile_b ┘
   ```

   每个步骤都是 `python <worker>` 启动的**独立子进程**：
   - `app/workers/prepare_worker.py`：生成 `src/{a,b}/__init__.py` 独立子模块；
   - `app/workers/compile_worker.py`：`py_compile` 编译为 `__pycache__/*.pyc`，
     语法错误时非零退出；
   - `app/workers/package_worker.py`：校验两个 pyc 均存在后打 zip 产物。
4. **失败语义**：任一编译（或任意步骤）失败 →
   - 本次构建标记 `failed`，所有尚未开工的依赖步骤置为 `cancelled`（撤下），
     不会启动子进程；
   - 已启动的子进程允许自然退出，**进程退出后才释放工位**（信号量在 finally 中
     归还），构建进入终态；
   - 其他构建完全不受影响，继续竞争空闲工位；
   - 失败构建无产物，下载路由返回 404。
5. **页面展示**：工位总数/占用/空闲、每个占用工位对应的构建 ID、每个构建的五步
   状态徽章、工位编号、子进程退出码与日志；成功构建提供 zip 下载。列表页每 2s
   轮询 `/api/state` 自动刷新。

## 目录结构

```
app/
├── __init__.py            # Flask 工厂与路由（页面 + JSON API + 产物下载）
├── __main__.py            # python -m app 入口
├── manager.py             # WorkstationPool 工位池 + BuildManager 调度核心
├── workers/
│   ├── prepare_worker.py  # 子进程：准备独立子模块源码
│   ├── compile_worker.py  # 子进程：py_compile 字节码编译（支持慢/语法错误）
│   └── package_worker.py  # 子进程：打包 zip 并校验
├── templates/             # base/index/build/error 四个模板
└── static/                # 样式与轮询脚本
tests/selftest.py          # 端到端自测（无需 pytest）
Dockerfile, docker-compose.yml, requirements.txt
```

## 关键实现说明

- **工位池**（`WorkstationPool`）：`BoundedSemaphore(capacity)` 限制并发，
  `acquire` 支持 100ms 超时轮询构建取消事件——排队中的步骤在构建失败时可被
  立即唤醒撤下，而不是死等工位；抢到工位后二次检查取消标志，避免失败构建
  “抢到即占用”。
- **调度模型**：每个构建一个调度线程，依赖满足的步骤各起一个执行线程，所有
  线程通过同一个工位池竞争资源；状态变更由条件变量通知，无忙等。
- **工位归还保证**：执行线程在 `finally` 中释放工位，子进程超时/异常同样覆盖。
- **子进程隔离**：所有 worker 都是独立脚本、独立 Python 进程，通过命令行参数
  接收工作区路径，编译结果（退出码、stdout/stderr）回写步骤记录。
- 步骤超时 `CI_STEP_TIMEOUT` 默认 120s；构建记录保留最近 100 条。

## 自测

```bash
python tests/selftest.py
```

覆盖：单工位正常构建全链路、单工位编译失败撤下、慢编译失败时工位在进程退出后
才归还、失败构建与正常构建并行互不影响、工位调整锁定/非法值、全部 HTTP 路由与
产物下载权限。

## 已知余项 / 取舍

- 构建状态与历史保存在单进程内存中，重启即丢（产物在卷中保留但无索引）；
  多机/多进程部署需换 Redis/数据库，当前按单机共享 CI 的范围实现。
- 没有鉴权与 CSRF 防护，定位为可信内网工具；暴露公网前需加认证。
- 未提供“手动取消构建”按钮（取消机制已在内部用于失败撤下，可低成本扩展）。
- 本环境未安装 Docker，Compose 配置仅做了结构校验，未实际 `docker compose up`
  验证；功能层面已用相同启动命令的本地 Flask 服务完成 HTTP 端到端实测。
