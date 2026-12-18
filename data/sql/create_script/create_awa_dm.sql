-- AWA 达梦（DM8）双写建表脚本
-- 目标库：共享库 CMS_ODB_DEV（只允许新建 AWA_ 前缀的表）
--
-- 设计原则：
-- 1. 与 SQLite v2.1（create_awa_v2_1.sql）保持同名业务列和“字符串时间”格式，
--    便于双写代码共用字段；时间统一存 'YYYY-MM-DD HH:MM:SS' 文本。
-- 2. 达梦 VARCHAR(n) 默认按字节计算长度（LENGTH_IN_CHAR=0），中文会按 UTF-8
--    3 字节截断；这里统一写成 VARCHAR(n CHAR)，按字符长度约束，容量对齐 SQLite。
-- 3. 外键省略：达梦共享库按需使用，关联关系由普通索引 + 程序保证。
-- 4. 本脚本只新建 AWA_PUBLIC_ACCOUNTS / AWA_PUBLIC_ARTICLES / AWA_FETCH_HISTORY
--    / AWA_PUBLIC_ARTICLE_DETAIL 四张 AWA_ 前缀表，绝不修改其他业务表。
--
-- 幂等说明：
-- 达梦对 CREATE TABLE IF NOT EXISTS 支持不稳定，程序侧（src/storage/dameng/schema.py）
-- 先查 all_tables 判断表是否存在，缺表时才执行本脚本对应语句。

-- 公众号索引表：同名公众号只保留一条记录。
CREATE TABLE AWA_PUBLIC_ACCOUNTS (
    -- 公众号主键，自增；供文章表和历史表关联。
    ID INT IDENTITY(1,1) PRIMARY KEY,
    -- 公众号名称，例如“日本国家旅游局”；非空且唯一。
    ACCOUNT_NAME VARCHAR(200 CHAR) NOT NULL,
    -- 首次记录该公众号的时间（'YYYY-MM-DD HH:MM:SS'）。
    CREATED_TIME VARCHAR(19) NOT NULL,
    -- 最近一次更新该公众号索引信息的时间。
    UPDATED_TIME VARCHAR(19) NOT NULL
);

-- 同一公众号名称只保留一条记录；供 UPSERT（UPDATE-then-INSERT）兜底。
CREATE UNIQUE INDEX UQ_AWA_DM_ACCOUNTS_NAME ON AWA_PUBLIC_ACCOUNTS(ACCOUNT_NAME);

-- 文章索引表：只记录文章索引、当前已保存资源类型，以及文章详情计数。
CREATE TABLE AWA_PUBLIC_ARTICLES (
    -- 文章主键，自增；供获取历史表关联。
    ID INT IDENTITY(1,1) PRIMARY KEY,
    -- 所属公众号 ID。
    ACCOUNT_ID INT NOT NULL,
    -- 文章标题，按文章页面解析结果保存。
    ARTICLE_TITLE VARCHAR(500 CHAR) NOT NULL,
    -- 文章发布时间；按页面展示精度保存，例如 YYYY-MM-DD HH:MM。
    PUBLISHED_ARTICLE_TIME VARCHAR(19) NOT NULL,
    -- 文章短链，用于同一公众号下的文章去重和后续重新打开。
    ARTICLE_LINK VARCHAR(1000 CHAR) NOT NULL,
    -- 本地归档目录；建议保存相对 storages/ 的路径。
    ARCHIVE_DIR VARCHAR(1000 CHAR) NOT NULL,
    -- 当前文章已保存的资源类型列表，例如 ["article_detail","origin_html"]。
    RESOURCE_TYPES_JSON VARCHAR(2000 CHAR) NOT NULL,
    -- 第一次成功采集该文章任一资源的时间。
    FIRST_COLLECTED_TIME VARCHAR(19) NOT NULL,
    -- 最近一次成功更新该文章资源的时间。
    LAST_COLLECTED_TIME VARCHAR(19) NOT NULL,
    -- 文章索引记录创建时间。
    CREATED_TIME VARCHAR(19) NOT NULL,
    -- 文章索引记录更新时间。
    UPDATED_TIME VARCHAR(19) NOT NULL,
    -- 文章 IP 属地，例如“日本”“北京”；未解析到时为空串。
    IP_LOCATION VARCHAR(100 CHAR) NOT NULL,
    -- 公众号受众数（文章页面暴露的 audience_count）。
    AUDIENCE_COUNT INT,
    -- 阅读数。
    READ_COUNT INT,
    -- 点赞数（旧版 like 数）。
    LIKE_COUNT INT,
    -- 转发/分享数。
    SHARE_COUNT INT,
    -- 推荐/在看数。
    RECOMMEND_COUNT INT,
    -- 评论数（页面暴露值，不触发评论接口）。
    COMMENT_COUNT INT,
    -- 文章封面图地址（读文章页 og:image）；未解析到时为空串。
    COVER_IMAGE_URL VARCHAR(1000 CHAR) NOT NULL
);

-- 同一公众号下，同一短链只保留一篇文章索引。
CREATE UNIQUE INDEX UQ_AWA_DM_ARTICLES_ACCOUNT_LINK
ON AWA_PUBLIC_ARTICLES(ACCOUNT_ID, ARTICLE_LINK);

CREATE INDEX IDX_AWA_DM_ARTICLES_ACCOUNT_ID
ON AWA_PUBLIC_ARTICLES(ACCOUNT_ID);

CREATE INDEX IDX_AWA_DM_ARTICLES_TITLE
ON AWA_PUBLIC_ARTICLES(ARTICLE_TITLE);

CREATE INDEX IDX_AWA_DM_ARTICLES_PUBLISHED_TIME
ON AWA_PUBLIC_ARTICLES(PUBLISHED_ARTICLE_TIME);

CREATE INDEX IDX_AWA_DM_ARTICLES_LAST_COLLECTED_TIME
ON AWA_PUBLIC_ARTICLES(LAST_COLLECTED_TIME);

-- 联网资源获取历史表：只记录联网获取资源的必要历史。
CREATE TABLE AWA_FETCH_HISTORY (
    -- 获取历史主键，自增。
    ID INT IDENTITY(1,1) PRIMARY KEY,
    -- 关联文章 ID；失败时可能还没有文章索引，允许为空。
    ARTICLE_ID INT,
    -- 关联公众号 ID；失败时可能还无法识别公众号，允许为空。
    ACCOUNT_ID INT,
    -- 本次任务目标公众号名称快照。
    TARGET_ACCOUNT_NAME VARCHAR(200 CHAR) NOT NULL,
    -- 本次任务目标文章标题快照。
    TARGET_TITLE VARCHAR(500 CHAR) NOT NULL,
    -- 本次任务目标链接或短链；未捕获到链接时为空串。
    TARGET_LINK VARCHAR(1000 CHAR) NOT NULL,
    -- 联网任务类型，例如 article_capture、comment_fetch、offline_cache。
    TASK_TYPE VARCHAR(50 CHAR) NOT NULL,
    -- 本次任务目标或产出的资源类型列表 JSON。
    RESOURCE_TYPES_JSON VARCHAR(2000 CHAR) NOT NULL,
    -- 本次联网任务状态；只区分 success 和 failed。
    STATUS VARCHAR(20 CHAR) NOT NULL,
    -- 任务开始时间。
    STARTED_TIME VARCHAR(19) NOT NULL,
    -- 任务结束时间；异常中断时为空串。
    FINISHED_TIME VARCHAR(19) NOT NULL,
    -- 本次联网任务耗时，单位秒。
    DURATION_SECONDS DOUBLE NOT NULL,
    -- 失败阶段，例如 mitm_capture、reference_request、comment_fetch、offline_cache。
    ERROR_STAGE VARCHAR(100 CHAR) NOT NULL,
    -- 失败原因；成功时为空串。
    ERROR_MESSAGE VARCHAR(2000 CHAR) NOT NULL,
    -- 本次任务成功产物目录；失败时为空串。
    OUTPUT_DIR VARCHAR(1000 CHAR) NOT NULL,
    -- 历史记录创建时间。
    CREATED_TIME VARCHAR(19) NOT NULL,
    -- 历史记录更新时间；通常与创建时间一致。
    UPDATED_TIME VARCHAR(19) NOT NULL
);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_ARTICLE_ID
ON AWA_FETCH_HISTORY(ARTICLE_ID);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_ACCOUNT_ID
ON AWA_FETCH_HISTORY(ACCOUNT_ID);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_TASK_TYPE
ON AWA_FETCH_HISTORY(TASK_TYPE);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_STATUS
ON AWA_FETCH_HISTORY(STATUS);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_STARTED_TIME
ON AWA_FETCH_HISTORY(STARTED_TIME);

CREATE INDEX IDX_AWA_DM_FETCH_HISTORY_TARGET_TITLE
ON AWA_FETCH_HISTORY(TARGET_TITLE);

-- 文章详情表（仅达梦）：保存一篇文章的完整详情快照，包含正文 HTML。
-- 与 SQLite 主库无关，SQLite 侧不建此表；ARTICLE_ID 与 AWA_PUBLIC_ARTICLES.ID
-- 逻辑关联（不建外键），一篇文章只保留一条详情记录。
CREATE TABLE AWA_PUBLIC_ARTICLE_DETAIL (
    -- 详情主键，自增。
    ID INT IDENTITY(1,1) PRIMARY KEY,
    -- 关联 AWA_PUBLIC_ARTICLES.ID（逻辑关联，不建外键）。
    ARTICLE_ID INT NOT NULL,
    -- 公众号名称快照。
    ACCOUNT_NAME VARCHAR(200 CHAR),
    -- 文章标题快照。
    ARTICLE_TITLE VARCHAR(500 CHAR),
    -- 文章作者；页面未暴露时为空串。
    AUTHOR VARCHAR(200 CHAR),
    -- 文章发布时间（'YYYY-MM-DD HH:MM'）。
    PUBLISHED_ARTICLE_TIME VARCHAR(19),
    -- 文章短链。
    ARTICLE_LINK VARCHAR(1000 CHAR),
    -- 文章 IP 属地。
    IP_LOCATION VARCHAR(100 CHAR),
    -- 公众号受众数。
    AUDIENCE_COUNT INT,
    -- 阅读数（预览量）。
    READ_COUNT INT,
    -- 点赞数。
    LIKE_COUNT INT,
    -- 转发/分享数。
    SHARE_COUNT INT,
    -- 推荐/在看数。
    RECOMMEND_COUNT INT,
    -- 评论数。
    COMMENT_COUNT INT,
    -- 文章封面图地址。
    COVER_IMAGE_URL VARCHAR(1000 CHAR),
    -- 文章原始 HTML 全文（prepared.html）。
    CONTENT_HTML CLOB,
    -- 正文纯文本（js_content 提取）；无正文时为空串。
    CONTENT_TEXT CLOB,
    -- 详情记录创建时间。
    CREATED_TIME VARCHAR(19),
    -- 详情记录更新时间。
    UPDATED_TIME VARCHAR(19)
);

-- 一篇文章只保留一条详情；供 UPSERT（按 ARTICLE_ID）兜底。
CREATE UNIQUE INDEX UQ_AWA_DM_ARTICLE_DETAIL_ARTICLE
ON AWA_PUBLIC_ARTICLE_DETAIL(ARTICLE_ID);

CREATE INDEX IDX_AWA_DM_DETAIL_TITLE
ON AWA_PUBLIC_ARTICLE_DETAIL(ARTICLE_TITLE);
