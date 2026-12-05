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
   - 失败记录与「撤下扫描」在调度锁内完成：本次构建所有**子进程尚未启动**
     （`pending/queued`）的步骤立即置为 `cancelled`（撤下），绝不会在失败
     之后才拉起兄弟步骤的子进程；
   - 开工边界是锁内的 `Popen` 提交点：抢到工位后的二次检查、步骤置
     `running`、启动子进程与失败记录互斥串行；已通过提交点的步骤允许子进程
     自然退出，**进程退出后才释放工位**（执行线程 `finally` 中先归还池、
     再递减构建的 `in_flight` 计数）；
   - 调度器只有在「全部步骤终态且 `in_flight == 0`（本构建全部工位已归还）」
     后才把构建置为 `success/failed`、递减活动构建计数；在此之前网页与
     `/api/state` 始终报 `running`，步骤进度/工位占用可查，其他构建照常
     竞争空闲工位；
   - 失败构建无产物，下载路由返回 404。
5. **页面展示**：工位总数/占用/空闲、每个占用工位对应的构建 ID、每个构建的五步
   状态徽章、工位编号、子进程退出码与日志；成功构建提供 zip 下载。列表页每 2s
   轮询 `/api/state` 自动刷新。工位配置表单的可用条件是
   `active_builds == 0 且 pool.in_use == 0`（快照与 `set_capacity` 锁内复核
   双保险）：构建真正收尾（含最后一个工位归还）后表单才开放；开放后只要没有
   新构建提交，合法工位数（1-16）一定保存成功，若期间有新构建提交则后端
   仍返回 400 并提示运行中。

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
  立即唤醒撤下；抢到许可后二次检查取消标志，若已撤下则交还许可、不登记工位，
  避免失败构建“抢到即占用”。
- **开工提交点原子化**：`_run_step` 抢到工位后，在调度锁（Condition 的 RLock）
  内完成取消复核、置 `running`、记录工位/开始时间，并在同一临界区调用
  `_start_process`（生产实现为 `subprocess.Popen`）。失败步骤记录 `failed`、
  `cancel_event.set()` 与撤下扫描也在同一把锁内，因此“失败落账”与“未开工
  兄弟步骤启动子进程”严格互斥，消除锁外启动窗口的交错竞态。
- **收尾闸门**：每个构建维护 `in_flight`（已 spawn 但未走完最外层 finally 的
  步骤线程数）。执行线程在 `finally` 中**先归还工位，再在锁内递减 `in_flight`**；
  调度器仅在全部步骤终态且 `in_flight == 0`（本构建全部工位已归还）时才把构建
  置终态并递减活动计数。状态接口/网页报“构建结束”的时刻必然等于工位全部归还
  的时刻；等待慢子进程退出期间构建仍是 `running`，进度可查、其他构建可用空闲工位。
- **调度模型**：每个构建一个调度线程，依赖满足的步骤各起一个执行线程，所有
  线程通过同一个工位池竞争资源；状态变更由条件变量通知，无忙等（1s 超时兜底），
  调度循环另有异常兜底防止构建永久卡在 running。
- **工位归还保证**：执行线程在 `finally` 中释放工位，子进程超时/异常、启动失败、
  闸门拒绝等所有出口同样覆盖。
- **子进程隔离**：所有 worker 都是独立脚本、独立 Python 进程，通过命令行参数
  接收工作区路径，编译结果（退出码、stdout/stderr）回写步骤记录；进程句柄抽象
  为 `_SubprocessHandle`，自测可用脚本化句柄确定性编排交错时序。
- 步骤超时 `CI_STEP_TIMEOUT` 默认 120s；构建记录保留最近 100 条。

## 自测

```bash
python tests/selftest.py
```

共 8 组用例、89 项断言，全部通过（已连续多轮重复运行验证稳定性）：

1. 单工位正常构建全链路：五步成功、工位记录、两个 pyc、zip 内容与下载；
2. 单工位编译失败：按「子进程是否已启动」的开工边界做不变量校验
   （`cancelled` 步骤无 pid/工位/退出码/开始时间；跑完的步骤必有完整痕迹），
   不依赖兄弟步骤的调度先后；
3. 慢编译失败：子进程跑满约 3s，工位在进程退出后才归还，构建耗时 ≥ 2.8s；
4. 失败隔离：故障构建 failed、并行正常构建 success 且产物可下载；运行中
   改工位被拒、空闲可改、非法值（0/-1/17）拒绝；
5. HTTP 路由：首页/提交 302/详情/API/产物下载（成功 200、失败 404、未知 404、
   非法表单 400），并覆盖空闲 `POST /workstations` 保存生效与非法值 400；
6. **失败与开工交错**（脚本化句柄 + 排序工位池，确定性）：
   - 两工位下用排序池把 `compile_b` 的获取挡在闸门外，`compile_a` 先失败
     撤下后再放行——`compile_b` 终态 `cancelled` 且开工接缝从未被调用
     （无 pid/工位/退出码），`package` 同样撤下；
   - 两工位下两路编译均已开工并阻塞，A 先失败：已启动的 B 保持 `running`，
     构建在 B 退出前始终报 `running/active=1` 且 B 的工位不归还；B 退出后
     构建才进 `failed`，B 为 `success`；
7. **最后一个工位归还闸门**：脚本化阻塞最后一步 `package`，1ms 高频采样全程
   断言不存在「构建已终态/active=0/can_change=true 但池内仍有占用」的采样；
   释放后构建成功、池空、配置立即保存为 4；另直接手动占池验证
   `set_capacity` 占用守卫；
8. **HTTP 工位配置锁定**：单工位下提交 `slow=a` 构建，运行中
   `POST /workstations` 返回 400、首页控件 `disabled`、API
   `can_change_capacity=false`；构建结束后保存成功。

另有随机混沌压测（真实子进程，容量 1/2/3、随机 slow/broken、多构建并发，
多组 seed）：开工边界不变量 0 违规，终态池占用与活动计数均归零，无残留
构建线程。

## 实测记录（本环境）

- `python tests/selftest.py`：89/89 通过；连续 4 轮全量、用例 6/7 各 15 次
  重复均无失败。
- 以 Dockerfile 中完全相同的命令启动（仅把 `/data` 换成本机临时目录，
  环境变量与 `docker-compose.yml` 一致）：

  ```bash
  CI_WORKSTATIONS=2 CI_DATA_DIR=/tmp/ci-final/data CI_STEP_TIMEOUT=120 \
    python -m gunicorn --workers 1 --threads 16 --bind 0.0.0.0:8000 \
      --timeout 120 'app:create_app()'
  ```

  对运行中的服务执行 33 项 HTTP 端到端断言全部通过：网页提交正常样例
  （302→详情→五步 success→zip 下载含 2 pyc/2 源码）、提交
  `broken_module=a&slow=a` 失败样例（compile_a SyntaxError 退出码 1、
  package 撤下、耗时 3.11s、失败产物 404）、轮询观察到双慢编译并行占用
  W3/W4 约 3s 且期间 API 持续报 running、空闲保存工位 1/2 成功、
  17/abc 返回 400、运行中改工位返回 400 且表单 disabled。
- `docker-compose.yml` 已用 YAML 解析校验，服务/端口/环境变量/卷与
  Dockerfile CMD 一致。

## 已知余项 / 取舍

- 构建状态与历史保存在单进程内存中，重启即丢（产物在卷中保留但无索引）；
  多机/多进程部署需换 Redis/数据库，当前按单机共享 CI 的范围实现。
- 没有鉴权与 CSRF 防护，定位为可信内网工具；暴露公网前需加认证。
- 未提供“手动取消构建”按钮（取消机制已在内部用于失败撤下，可低成本扩展）。
- **本沙箱没有 Docker 运行时**（无 `docker` CLI、无 `/var/run/docker.sock`、
  非特权用户命名空间被禁用，无法运行 rootless dockerd），因此未能字面执行
  `docker compose up --build`；已用 Compose 同款环境变量 + Dockerfile 同款
  gunicorn 命令完成等价的 HTTP 端到端实测（33/33），并校验了 Compose 配置。
  在装有 Docker 的机器上 `docker compose up --build` 即可按开头流程验证。
- 列表页轮询采用整页 reload（2s），运行中若用户正在填写提交表单可能被刷新
  打断；后续可改为 `/api/state` 局部渲染。
