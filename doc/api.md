# 采集接口文档

本文说明 Access WeChat Article 对外提供的三种采集调用方式，覆盖四种采集模式：

| 调用方式 | 入口 | 适用场景 |
|---|---|---|
| Python 编程接口 | `src.app.collection_api.ArticleCollectionApi` | 后端代码、自动化测试、二次开发 |
| 命令行接口 | `collect.py` | 脚本、计划任务、终端手动调用 |
| HTTP 接口 | `dev_server.py` 的 `/api/collection/*` | 前端页面、外部程序远程调用 |

四种采集模式：

| 模式 | 含义 |
|---|---|
| `latest` | 采集最新 N 篇文章 |
| `title` | 按标题片段采集指定文章 |
| `range` | 采集指定日期范围（含边界）内的文章 |
| `sync` | 同步某日期（含当天）之后发布的所有文章 |

> **前置条件**：微信客户端需已登录并打开。所有模式都依赖对微信窗口的真实操作
> （鼠标点击、键盘输入、Ctrl+W），运行时会接管鼠标键盘与前台焦点，请勿在运行
> 期间同时操作微信。四种模式都要求微信**停留在「搜一搜」搜索页**（`search` 为
> 自动或强制搜索时），或**已停留在目标公众号主页**（`search=off` 时）。

---

## 1. Python 编程接口

### 1.1 基本用法

```python
from src.app.collection_api import ArticleCollectionApi

api = ArticleCollectionApi()  # 默认 project_root 为项目根目录

# 最新 3 篇
api.collect_latest("日本国家旅游局", count=3)

# 指定文章（标题片段匹配）
api.collect_by_title("日本国家旅游局", "沼津巡礼")

# 日期范围（含边界）
api.collect_by_date_range("日本国家旅游局", "2026-12-11", "2026-12-17")

# 同步某日期之后（含当天）
api.sync_after_date("日本国家旅游局", "2026-12-17")
```

所有方法返回统一的 `CollectionResult`。

### 1.2 `ArticleCollectionApi` 构造参数

```python
ArticleCollectionApi(
    project_root=None,        # 项目根目录；默认自动推断
    *,
    manager_factory=None,     # 可注入自定义任务管理器（测试用）
    navigator=None,           # 可注入自定义导航器（测试用）
    logger=None,              # logging.Logger；默认 "awa.collection"
    poll_interval_seconds=1.0,  # 任务状态轮询间隔
    timeout_seconds=None,     # 采集总超时；默认按篇数动态计算
    request_interval_seconds=None,  # 请求间隔；None 时取配置值
)
```

### 1.3 方法签名

| 方法 | 说明 |
|---|---|
| `collect_latest(account_name, count=1, *, search=None, collect_comments=False)` | 采集最新 `count` 篇（`count >= 1`） |
| `collect_by_title(account_name, title_keyword, *, count=1, search=None, collect_comments=False, skip_collected_records=False)` | 按标题片段匹配；`count=1` 只采第一篇匹配，`count=0` 采全部匹配 |
| `collect_by_date_range(account_name, start_date, end_date, *, search=None, collect_comments=False)` | 采集 `[start_date, end_date]`（ISO 日期）内的文章 |
| `sync_after_date(account_name, since_date, *, search=None, collect_comments=False, skip_collected_records=False)` | 采集 `since_date`（含当天）及之后发布的文章 |
| `collect(account_name, command: TaskCommand, *, search=None)` | 底层通用入口，前四个方法都委托到它 |

`search` 参数语义（三种方法通用）：

| 取值 | 语义 |
|---|---|
| `None`（默认） | 自动：若已在目标账号主页则跳过导航；否则走搜索流程 |
| `True` | 强制走搜索流程 |
| `False` | 不导航：必须已在目标账号主页，否则抛 `CollectionNavigationError` |

### 1.4 返回结果 `CollectionResult`

```python
@dataclass(frozen=True)
class CollectionResult:
    status: str              # "success" / "failed" / "cancelled"
    message: str
    account_name: str
    task_id: str
    requested_count: int
    success_count: int
    failed_count: int
    skipped_count: int
    saved_articles: tuple[CollectedArticle, ...]
    failure_messages: tuple[str, ...]

@dataclass(frozen=True)
class CollectedArticle:
    title: str
    article_id: int | None
    archive_dir: str
    detail_path: str
    html_source: str
```

### 1.5 异常

- `CollectionNavigationError`：无法按预期导航到目标主页（微信不在可读的搜索页/主页，或 `search=off` 但不在目标主页）。
- `ValueError` / `TypeError`：参数非法。

---

## 2. 命令行接口

统一入口 `collect.py`，四个子命令对应四种模式：

```bash
# 最新 N 篇
python collect.py latest <账号> [-n N] [--comments] [--search auto|force|off]

# 指定文章（标题片段）
python collect.py title <账号> <关键词> [--count N] [--skip-collected] [--comments] [--search ...]

# 日期范围（含边界）
python collect.py range <账号> --start YYYY-MM-DD --end YYYY-MM-DD [--comments] [--search ...]

# 同步某日期之后（含当天）
python collect.py sync <账号> --since YYYY-MM-DD [--skip-collected] [--comments] [--search ...]
```

`--search` 取值：`auto`（默认，等同 `search=None`）、`force`（等同 `True`）、`off`（等同 `False`）。

示例：

```bash
# 采集「日本国家旅游局」最新 2 篇
python collect.py latest 日本国家旅游局 -n 2

# 采集标题含「沼津巡礼」的文章
python collect.py title 日本国家旅游局 沼津巡礼

# 同步 2026-12-17 及之后的所有文章，跳过已采集
python collect.py sync 日本国家旅游局 --since 2026-12-17 --skip-collected
```

行为说明：

- 控制台打印结果摘要；运行日志写入 `.collected_latest/collect_<账号>_<mode>.log`。
- 退出码：`success` 为 `0`，其余为 `1`。

---

## 3. HTTP 接口

HTTP 接口采用**异步作业**模式：启动接口立即返回作业快照，前端/调用方轮询状态接口获取进度，直至状态进入终态。

所有响应字段使用 camelCase。

### 3.1 启动作业 `POST /api/collection/start`

请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `mode` | string | 是 | `latest` / `title` / `range` / `sync` |
| `accountName` | string | 是 | 公众号名 |
| `count` | int | 否 | 默认 `1`；`latest` 为篇数，`title` 为匹配数量（`0` 表示全部匹配） |
| `titleKeyword` | string | `title` 模式必填 | 标题片段 |
| `startDate` | string | `range` 模式必填 | 起始日期 `YYYY-MM-DD` |
| `endDate` | string | `range` 模式必填 | 截止日期 `YYYY-MM-DD` |
| `sinceDate` | string | `sync` 模式必填 | 起始日期 `YYYY-MM-DD`（含当天） |
| `search` | bool / string | 否 | 缺省为自动；可传 `true`/`false` 或 `"auto"`/`"force"`/`"off"` |
| `collectComments` | bool | 否 | 是否同时采集评论，默认 `false` |
| `skipCollectedRecords` | bool | 否 | 是否跳过已采集记录，默认 `false` |

请求示例：

```json
{
  "mode": "sync",
  "accountName": "日本国家旅游局",
  "sinceDate": "2026-12-17",
  "search": "force",
  "skipCollectedRecords": true
}
```

响应（作业快照）：

```json
{
  "ok": true,
  "status": "pending",
  "jobId": "collect-3f2a...",
  "message": "采集作业已排队，等待启动。",
  "mode": "sync",
  "accountName": "日本国家旅游局",
  "result": null,
  "startedAt": "2026-12-18T11:30:00",
  "finishedAt": null
}
```

常见错误：

| HTTP 状态码 | `status` | 场景 |
|---|---|---|
| 400 | `invalid-request` | 参数非法（模式不支持、账号为空、日期缺失、search 取值非法等） |
| 409 | `conflict` | 已有采集作业运行中，响应附 `ownerJobId` |
| 503 | `unavailable` | 采集作业服务未装配 |

### 3.2 查询状态 `GET /api/collection/status?jobId=<id>`

- 带 `jobId`：返回该作业快照；不存在返回 404（`status: "missing"`）。
- 省略 `jobId`：返回当前/最近一次作业；无作业时返回 idle：

```json
{
  "ok": true,
  "status": "idle",
  "jobId": "",
  "message": "当前没有采集作业。",
  "mode": "",
  "accountName": "",
  "result": null,
  "startedAt": "",
  "finishedAt": null
}
```

作业进入终态（`success` / `failed` / `cancelled`）后，快照中 `result` 展开为：

```json
{
  "status": "success",
  "message": "文章采集完成",
  "accountName": "日本国家旅游局",
  "taskId": "task-...",
  "requestedCount": 0,
  "successCount": 1,
  "failedCount": 0,
  "skippedCount": 0,
  "savedArticles": [
    {
      "title": "日本“传统酿酒技艺”入选联合国教科文组织非物质文化遗产名录2周年",
      "articleId": 7,
      "archiveDir": "日本国家旅游局/2026-12-17 16-30 ...__4900c7ff8d48",
      "detailPath": ".../article_detail.json",
      "htmlSource": "mitm_response"
    }
  ],
  "failureMessages": []
}
```

### 3.3 停止作业 `POST /api/collection/stop`

请求体（可选）：

```json
{ "jobId": "collect-3f2a..." }
```

省略 `jobId` 时停止当前作业。响应：

```json
{ "ok": true, "stopped": true }
```

> **停止能力限制**：作业尚未进入采集（`pending`）时可被真正取消；一旦进入导航/采集，
> 底层为同步阻塞调用，`stop` 只能记录取消请求，作业在本次导航/采集结束后才转为
> `cancelled`，并在 `message` 中说明。详见第 5 节。

---

## 4. 采集模式与日期语义

### 4.1 主页遍历顺序

公众号主页文章按发布日期**从新到旧**倒序排列。日期筛选据此工作：

- 遇到早于边界的文章即视为到达边界并停止遍历（更早的文章不会再被读到）。

### 4.2 四种模式的内部命令

| 模式 | `target_success_count` | 日期筛选 | 其它 |
|---|---|---|---|
| `latest` | `N` | 不限 | — |
| `title` | `count`（0=全部匹配） | 不限 | `title_keyword` |
| `range` | `0`（遍历） | `range`：`start_date`~`end_date`（含边界） | — |
| `sync` | `0`（遍历） | `since`：`>= since_date`（含当天） | — |

> **注意 `after` 与 `since` 的区别**：`since` 是「某日期之后（含当天）」；旧的
> `after` 模式语义为「起始日期之前发布的文章」，与本接口的 `sync` **方向相反**，
> 二者不要混用。`sync_after_date` 使用的是 `since`。

---

## 5. 已知限制

1. **运行期间独占鼠标键盘与前台焦点**：采集依赖真实鼠标点击与键盘输入，运行期间请勿操作微信，否则可能导致点击落空或搜索词错误。
2. **不支持运行中强停**：`stop` 只能取消尚未开始的作业；正在进行的导航/采集必须等其自然结束。真正的可中断需在任务管理器层引入协作式取消令牌（后续改造）。
3. **同一时间只允许一个采集作业**：重复启动返回 409，避免多个流程争抢微信前台。
4. **必须停留在可操作页面**：`search` 为自动/强制时需微信停在「搜一搜」搜索页；`search=off` 时需已在目标公众号主页。聊天主界面为 GPU 渲染，UIA 不可读，无法自动导航。
