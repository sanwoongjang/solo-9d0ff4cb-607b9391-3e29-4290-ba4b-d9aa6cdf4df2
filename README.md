# 风机振动记录复核（Flask + 本地分段 CSV）

楼宇运维场景：风机振动记录按班次存为本地 CSV 分段文件，网页支持按振动值区间
筛查需复核记录，并按记录号更正读数。

## 功能对照

| 需求 | 实现 |
| --- | --- |
| Flask 读取按班次分段的本地 CSV | `data/versions/vXXXXXX/` 下每个班次一个 CSV（白班/晚班/夜班），启动时自动播种内置样例 |
| 网页填写振动值区间查询 | 首页区间表单 → `GET /api/query?low=&high=`，闭区间过滤 |
| 按记录号更正读数 | 首页更正表单 → `POST /api/correct`，按全局唯一记录号定位并重写所在段 |
| 先按各段当前 min/max 排除不相交段，再读剩余文件 | 查询先读当前快照 `manifest.json` 的段范围做剪枝，只对相交段打开 CSV，响应同时返回剪枝段与实际打开的文件 |
| 列出命中记录和实际打开的文件 | 响应/页面均展示命中记录列表与 `opened_files` 绝对路径 |
| 更正期间查询照常完成 | 查询不持写锁，只读不可变快照目录；更正持写锁且写的是新目录，最后原子发布 |
| 每次查询的读数和段范围来自同一版 | 查询入口固定一次 `Snapshot` 引用，段范围与 CSV 路径都指向同一个不可变版本目录 |
| 内置样例可在更正提交前暂停，试查后再提交或模拟失败 | `scripts/demo.py` 交互模式在提交前暂停；网页表单读取当前值后也可暂停去试查；更正表单含"模拟失败"勾选 |
| 更正失败后仍按旧读数和旧范围查询 | 失败时半成品目录整体清理、`CURRENT` 指针不切换，旧版本目录不可变 |
| 接手旧数据卷时核查段范围是否漏掉实际读数 | 网页"段范围核查"卡片 → `POST /api/verify`，用同一版 manifest 与 CSV 逐行比对，列出范围外读数的版号/记录号/行号/读数/段范围 |
| 只有核查版仍为当前版才停用该班次剪枝 | 核查只读无锁；发现范围外读数且版本未变才把该段写入 `pruning_disabled.json`，之后查询即使与段范围不相交也读该文件（`forced_segments`），其他班次照常剪枝 |
| 核查与更正交错 | 更正先发布时核查仍返回核查版号与证据（`action=stale_version`），不改动策略，新版 manifest 已重算、剪枝照旧 |
| 核查读文件失败 | 返回 500 与原因（`kind=segment_read_error`），不写任何状态，查询策略照旧 |
| 未换版重启仍按停用状态查询 | 停用状态持久化在数据卷 `pruning_disabled.json`，启动时按版本号恢复；换版（更正发布）即重置作废 |
| Docker Compose 启动 | `docker compose up --build`，数据持久化在命名卷 `vibration-data`；遗留卷演示见 `docker-compose.legacy.yml` |

## 架构与关键设计

### 快照式版本存储（`app/store.py`）

```
data/
├── CURRENT                  # 纯文本，当前版本号；os.replace 原子切换
├── pruning_disabled.json    # 剪枝停用状态（版本号 + 段文件名 + 停用原因）；原子写，换版重置
└── versions/
    ├── v000001/
    │   ├── manifest.json    # 该版本每段 filename/min_value/max_value/record_count
    │   ├── day.csv
    │   ├── evening.csv
    │   └── night.csv
    ├── v000002/             # 每次更正生成完整新版本（复制全部段 + 改写命中行）
    └── .v000002.tmp-xxxx/   # 更正半成品；失败即删除，绝不发布
```

- **查询一致性**：`SnapshotStore.query()` 开始时读取一次当前 `Snapshot`，随后剪枝用的
  段范围与实际打开的 CSV 同处一个版本目录，不存在"范围是新版、读数是旧版"的错配。
- **并发**：单进程多线程（gunicorn 1 worker × 8 线程）。查询无锁；更正由一把
  `threading.Lock` 串行化。新快照引用是带 GIL 保护的原子赋值，查询线程要么看到
  旧版要么看到新版，永远看不到半成品。
- **更正失败**：所有写入先在临时目录完成；模拟失败/校验失败/异常时删除临时目录，
  `CURRENT` 与旧版本目录完全不动。段 min/max 在新版本中由全量行重算。

### 段范围核查与剪枝停用（接手旧数据卷）

旧工具留下的卷可能出现 manifest 段范围与 CSV 实际读数脱节（例如晚班声明
`[3.6, 6.0]`，实际 `R0008=7.1`），按范围剪枝会漏掉真实读数。

- `SnapshotStore.audit_shift()`（只读、无锁）固定当前快照，用**同一版** manifest 的
  声明范围逐行比对该段 CSV，输出范围外读数的版号、记录号、CSV 行号、读数与段范围；
  读文件失败抛 `SegmentReadError`，不触碰任何状态。
- `verify_shift()` 在只读核查后进入写锁复核版本：
  - 有范围外读数且**核查版仍为当前版** → 把该段文件名写入
    `pruning_disabled.json`（含证据摘要）并原子落盘；
  - 核查期间更正已发布新版本 → 返回 `action=stale_version` 与核查版证据，**不**改策略，
    新版 manifest 已由全量行重算，剪枝照旧；
  - 无范围外读数 → `action=unchanged`，不落任何状态文件。
- 查询时停用段即使 `disjoint` 也强制打开（响应中列入 `forced_segments` 与
  `opened_files`），其他班次照常剪枝。停用按"版本号 + 段文件名"绑定，
  更正发布新版本时随快照切换一并重置；未换版重启则从数据卷恢复，文件损坏按无停用处理。
- 遗留样例由 `write_legacy_seed()` 播种（仅 `VIBRATION_LEGACY_SEED=1` 且卷为空时），
  CSV 与正常样例逐字节相同，仅晚班 manifest 保留过期范围，专门用于演示该流程。

### HTTP 接口

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 复核页面（查询、更正、段范围核查、段范围总览） |
| `GET /api/query?low=4&high=6` | 区间查询；返回 hits / opened_files / skipped_segments / considered_segments / forced_segments / version |
| `GET /api/segments` | 当前版本各段及其 min/max 与剪枝停用状态（`pruning_disabled`、`pruning_reason`） |
| `GET /api/records/<id>` | 按记录号读取当前值（更正前预览） |
| `POST /api/correct` | body `{record_id, new_value, simulate_failure}`；成功 200，模拟失败 500，记录不存在 404，读数非法 400 |
| `POST /api/verify` | body `{shift}`（班次名或段文件名）；核查段范围并按需停用剪枝。成功 200（含 violations 证据），班次不存在 404，读文件失败 500 且策略不变 |

### 内置样例数据（`app/sample_data.py`）

3 个班次段、12 条记录（R0001–R0012），振动值 2.4–9.1 mm/s，记录号全局唯一。
首次启动且数据目录无 `CURRENT` 时自动写入 v1；挂载卷已有数据时不会覆盖。
设置 `VIBRATION_LEGACY_SEED=1` 时改写 `write_legacy_seed()` 遗留样例：CSV 内容不变，
仅晚班 manifest 保留过期范围 `[3.6,6.0]`（实际 R0008=7.1），用于核查/停用演示。

## 运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `vibration-data`；`docker compose down -v` 可清空并恢复样例。

接手旧数据卷的核查演示（独立卷、8001 端口，播种 manifest 范围过期的遗留样例）：

```bash
docker compose -f docker-compose.yml -f docker-compose.legacy.yml up --build
# 浏览器打开 http://localhost:8001 → ③ 段范围核查，输入"晚班"
# 重放前先清卷：docker compose -f docker-compose.yml -f docker-compose.legacy.yml down -v
```

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python run_server.py            # 或： flask --app 'app:create_app' run --port 8000
# 遗留样例：VIBRATION_LEGACY_SEED=1 VIBRATION_DATA_ROOT=./data-legacy python run_server.py
```

### 内置演示脚本（提交前暂停 / 模拟失败）

```bash
python scripts/demo.py                 # 交互模式：试查后暂停，回车提交 / n 取消
python scripts/demo.py --auto          # 自动成功路径
python scripts/demo.py --auto --fail   # 自动模拟失败路径
# 段范围核查 + 剪枝停用全流程（需遗留样例服务）：
python scripts/demo_verify.py --base-url http://localhost:8000 --auto
```

### 自测

```bash
python -I run_tests.py    # 隔离模式；依赖位于 .pylibs 时也可直接运行
# 标准环境等价：PYTHONPATH=. python -m unittest discover -s tests -v
```

## 验证结果（本环境实测）

环境无 Docker 守护进程、系统 Python 无 pip/venv，因此容器未能实际构建；
已将 Flask 3.1.3/gunicorn 27.0.1 安装到本地 `.pylibs`，用与容器**相同的 gunicorn
工厂启动方式**（`'app:create_app()'`，1 worker × 8 线程）和 Flask 测试客户端完成验证。

- **单元/集成测试 33 项全部通过**（`tests/test_store.py`，原 14 项 + 核查相关 19 项）：
  - 样例播种与段范围、剪枝（`[7.5,10]` 只打开 night.csv，白班/晚班被排除）、全量打开；
  - **跨入**：R0003 4.7→5.8 后进入 `[5.5,6.0]` 命中集；
  - **跨出**：R0007 5.5→2.0 后离开 `[5.0,6.0]`，晚班 min 重算为 2.0，段仍正确参与过滤未被误剪；
  - 旧版本目录内容在更正后逐字节不变；
  - **模拟失败**：版本指针停留 v1、旧读数/旧范围不变、临时目录被清理、失败后查询照旧；
  - 记录不存在 404、非法读数 400、查询参数非法 400；
  - 并发：50 次查询与 3 次连续更正并行，每次查询结果都与其声明版本的 CSV 独立复核一致；
  - **遗留卷核查**：停用前 `[6.5,9.0]` 晚班被剪枝、R0008 漏查；核查列出
    `v1 / R0008 / 第4行 / 7.1 / 段范围[3.6,6.0]` 并停用；停用后晚班进入
    `forced_segments`、R0008 命中，白班仍照常剪枝；干净班次核查不落任何状态；重复核查幂等；
  - **核查与更正交错**：核查读 CSV 期间插入更正发布 v2，核查仍返回 v1 版号与证据、
    `action=stale_version`、不停用剪枝，新版查询无强制段；核查先行时停用生效，随后更正即重置；
  - **重启持久化**：未换版重建 store 后停用状态恢复、同区间查询仍命中 R0008；
    换版后重启不恢复旧停用；状态文件损坏时按无停用处理且不影响查询；
  - **读文件失败**：核查返回 `SegmentReadError`/HTTP 500，无状态文件，剪枝照旧。
- **真实 HTTP 端到端**（gunicorn/Flask 实跑，遗留卷与正常卷各起实例）：
  - 同区间 `[6.5,9.0]`：停用前 `opened_files` 仅 night.csv、R0008 漏查；
    `POST /api/verify {"shift":"晚班"}` 后 `opened_files` 含 evening.csv 且
    `forced_segments=['晚班']`、R0008 命中，白班仍在 `skipped_segments`；
  - `pruning_disabled.json` 落盘内容含版本号、段文件名与证据摘要；
  - 杀掉进程后以同一数据卷重启（CURRENT 仍 v1）：`/api/segments` 显示晚班
    `pruning_disabled=true`，同区间查询仍强制打开晚班；
  - 更正发布 v2 后：晚班 manifest 重算为 `[3.6,7.1]`、全部段恢复照常剪枝，状态文件重置为空；
  - 把 evening.csv 替换为目录制造读取失败：核查返回 HTTP 500 与中文原因，查询策略不变；
  - 正常播种实例核查三个班次均 0 条范围外读数、无状态文件；缺班次 400、未知班次 404；
  - `scripts/demo_verify.py --auto` 全流程输出符合预期；首页与静态资源 HTTP 200，
    页面含"段范围核查"卡片与剪枝状态列；
  - gunicorn `'app:create_app()'` 工厂调用方式（容器 entrypoint 同款）实测可服务。

## 未完成项 / 已知限制

1. **未在本环境实际执行 `docker compose build/up`**：无 Docker 守护进程。
   Compose 文件（含 `docker-compose.legacy.yml` 覆盖）、Dockerfile 与 entrypoint 均未改动
   启动方式，已用同款 gunicorn 工厂命令在本地验证，需在有 Docker 的机器上做一次冒烟。
2. **单 worker 部署**：版本、写锁与剪枝停用状态是进程内状态（停用状态同时落盘到卷，
   仅解决重启恢复）。多副本/多机需要引入文件锁或把版本指针迁到数据库/S3 等共享存储，当前未实现。
3. 更正仅支持振动值字段，不支持新增/删除记录；CSV 解析依赖标准库 `csv`，
   未对异常格式（缺列、重复记录号）做专门导入校验；核查遇到无法解析的读数按读失败处理。
4. 无鉴权与审计 UI；更正历史可在各版本 `manifest.json` 的 `correction` 字段、
   剪枝停用原因可在 `pruning_disabled.json` 追溯，但没有提供页面化的历史回滚入口。
5. 前端未做端到端浏览器自动化测试，仅验证了页面/资源可加载与全部后端 API；
   核查表单为班次名/文件名文本输入，未做下拉控件。
