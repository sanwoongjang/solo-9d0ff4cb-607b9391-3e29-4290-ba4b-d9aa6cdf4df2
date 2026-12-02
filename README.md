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
| Docker Compose 启动 | `docker compose up --build`，数据持久化在命名卷 `vibration-data` |

## 架构与关键设计

### 快照式版本存储（`app/store.py`）

```
data/
├── CURRENT                  # 纯文本，当前版本号；os.replace 原子切换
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

### HTTP 接口

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 复核页面（查询、更正、段范围总览） |
| `GET /api/query?low=4&high=6` | 区间查询；返回 hits / opened_files / skipped_segments / considered_segments / version |
| `GET /api/segments` | 当前版本各段及其 min/max |
| `GET /api/records/<id>` | 按记录号读取当前值（更正前预览） |
| `POST /api/correct` | body `{record_id, new_value, simulate_failure}`；成功 200，模拟失败 500，记录不存在 404，读数非法 400 |

### 内置样例数据（`app/sample_data.py`）

3 个班次段、12 条记录（R0001–R0012），振动值 2.4–9.1 mm/s，记录号全局唯一。
首次启动且数据目录无 `CURRENT` 时自动写入 v1；挂载卷已有数据时不会覆盖。

## 运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `vibration-data`；`docker compose down -v` 可清空并恢复样例。

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python run_server.py            # 或： flask --app 'app:create_app' run --port 8000
```

### 内置演示脚本（提交前暂停 / 模拟失败）

```bash
python scripts/demo.py                 # 交互模式：试查后暂停，回车提交 / n 取消
python scripts/demo.py --auto          # 自动成功路径
python scripts/demo.py --auto --fail   # 自动模拟失败路径
```

### 自测

```bash
python -I run_tests.py    # 隔离模式；依赖位于 .pylibs 时也可直接运行
# 标准环境等价：PYTHONPATH=. python -m unittest discover -s tests -v
```

## 验证结果（本环境实测）

环境无 Docker 守护进程、系统 Python 无 pip/venv，因此容器未能实际构建；
已将 Flask/gunicorn 安装到本地 `.pylibs`，用与容器**相同的 gunicorn 工厂启动方式**
和 Flask 测试客户端完成全部功能验证。

- **单元/集成测试 14 项全部通过**（`tests/test_store.py`）：
  - 样例播种与段范围、剪枝（`[7.5,10]` 只打开 night.csv，白班/晚班被排除）、全量打开；
  - **跨入**：R0003 4.7→5.8 后进入 `[5.5,6.0]` 命中集；
  - **跨出**：R0007 5.5→2.0 后离开 `[5.0,6.0]`，晚班 min 重算为 2.0，段仍正确参与过滤未被误剪；
  - 旧版本目录内容在更正后逐字节不变；
  - **模拟失败**：版本指针停留 v1、旧读数/旧范围不变、临时目录被清理、失败后查询照旧；
  - 记录不存在 404、非法读数 400、查询参数非法 400；
  - 并发：50 次查询与 3 次连续更正并行，每次查询结果都与其声明版本的 CSV 独立复核一致。
- **真实 HTTP 端到端**（gunicorn/Flask 实跑）：
  - 剪枝查询响应中 `skipped_segments=['白班','晚班']`、`opened_files` 仅 night.csv；
  - 模拟失败返回 HTTP 500 且版本仍 v1、R0003 仍 4.7、`versions/` 下无半成品；
  - 成功更正发布 v2，再查 `[5.5,6.0]` 命中新增 R0003；跨出更正发布 v3 后 R0007 消失；
  - `scripts/demo.py` 三种路径（自动成功、自动失败、交互暂停取消）输出符合预期；
  - 首页与静态资源 HTTP 200；
  - gunicorn `'app:create_app()'` 工厂调用方式（容器 entrypoint 同款）实测可服务。

## 未完成项 / 已知限制

1. **未在本环境实际执行 `docker compose build/up`**：无 Docker 守护进程。
   Compose 文件、Dockerfile 与 entrypoint 已按 gunicorn 27 兼容写法调整并以同款
   启动命令在本地验证，需在有 Docker 的机器上做一次冒烟。
2. **单 worker 部署**：版本与写锁是进程内状态，Compse 固定 1 worker + 多线程。
   多副本/多机需要引入文件锁或把版本指针迁到数据库/S3 等共享存储，当前未实现。
3. 更正仅支持振动值字段，不支持新增/删除记录；CSV 解析依赖标准库 `csv`，
   未对异常格式（缺列、重复记录号）做专门导入校验。
4. 无鉴权与审计 UI；更正历史可在各版本 `manifest.json` 的 `correction` 字段追溯，
   但没有提供页面化的历史回滚入口。
5. 前端未做端到端浏览器自动化测试，仅验证了页面/资源可加载与全部后端 API。
