# 流式响应改造：根治 MCP 审查调用超时

**Status**: 🔄 In progress (start time: 2026-11-29)

## 一、任务目标与背景

用户反馈：调用 coding-bridge MCP 一直超时，但在 qianfan 后台能看到正常输出。

排查后确认这不是网络、凭证或 provider 可用性问题，而是**请求模式与超时机制的结构性冲突**：

- `api_client.py` 硬编码 `"stream": False`，必须等上游把整个回答生成完毕才收到首字节；
- thinking 模型（glm-5.3）的推理链极长 —— 实测中等审查负载 238.5s，其中 70980 字符是 reasoning、仅 4416 字符是最终答案；
- 超过 `MCP_TIMEOUT_SECONDS`（300s）后 httpx 读超时切断连接，但**上游仍在继续生成并正常落库** —— 这正是「后台有正常输出、客户端却超时」的原因；
- 每次超时触发重试（`max_retries=3`，共 4 次尝试），每��都在上游产生一条新的「正常输出」记录，进一步加深误判。

目标：让首字节在秒级到达，从根本上消除「上游正常生成、客户端超时中断」的故障模式。

## 二、现状与实测数据

实测（真实 qianfan 端点，glm-5.3）：

| 负载 | 耗时 | reasoning / content |
|---|---|---|
| 短（17 token） | 1.6s | 357 / 1 字符 |
| 中（22KB 代码审查） | 238.5s | 70980 / 4416 字符 |
| 中（同负载，glm-5.2 对照） | 251.8s | 46485 / 7111 字符 |

结论：
1. **glm-5.2 与 glm-5.3 耗时基本相当** —— 今日切换默认模型不是超时主因；
2. 慢在负载本身（thinking 模型输出巨量 reasoning）；
3. 客户端 timeout 为 600s（`~/.claude.json` 的 per-server `timeout`），服务端读超时 300s，重试放大后总耗时可达 ~1200s —— 客户端先放弃，上游继续跑完。

### 附带发现：`.env` 在 uvx 部署下不生效

MCP server 由 `uvx --from git+github.com/htmambo/coding-bridge-mcp.git` 启动，包位于 uv 缓存目录；`load_dotenv()` 从**包所在路径**向上查找 `.env`，而该路径向上不存在 `.env`（已用干净包结构复现验证：`PROVIDER = None`、`MCP_TIMEOUT_SECONDS = None`）。

因此 `.env` 中的 `MCP_TIMEOUT_SECONDS=300` 对实际运行的 server 不生效（走 `config.py` 默认值 300.0，恰好同值，掩盖了问题）。实际生效的配置来自 `~/.claude.json` 的 `env` 注入。**这是既有行为，不是本次改造引入的问题**，README 已有说明。

## 三、任务拆解

| # | 子任务 | 状态 |
|---|---|---|
| 1 | 确认流式协议细节（帧格式、usage 位置、错误帧形态） | ✅ |
| 2 | 实现 SSE 解析与流式请求路径 | ✅ |
| 3 | 实现非流式回退（provider 不支持 stream 时） | ✅ |
| 4 | 统一流式/缓冲两条路径的错误分类语义 | ✅ |
| 5 | 修复审查指出的 P0/P1 问题 | ✅ |
| 6 | 更新既有测试 mock（8 个文件） | ✅ |
| 7 | 新增流式专项测试 | ✅ |
| 8 | 端到端真实验证 | ✅ |
| 9 | 代码审查闭环 | 🔄 |
| 10 | 文档更新 | ✅ |

## 四、具体改动

### 4.1 `src/coding_bridge_mcp/api_client.py`

- 新增 `_iter_sse_payloads()`：解析 `data: {json}` 帧、跳过空行与注释行、处理 `[DONE]` 哨兵；坏帧抛 `ApiError`（不静默吞掉）。
- 新增 `_accumulate_stream_chunk()`：折叠 `delta.content` 与 `delta.reasoning_content`，提取终止帧的 `usage`。
- 新增共享错误分类 helper：`_provider_error_code()`（code 归一化）、`_provider_error_message()`（多字段名回退）、`_classify_provider_error()`（override 优先于限流关键词）。
- 新增 `_body_blames_stream()` + `_STREAM_FALLBACK_STATUSES`：窄化回退判定（需「流式词 + 否定词」同时命中，支持中文，含 501）。
- 新增 `_parse_buffered_body()`：把缓冲响应的**解析**从**发送**中拆出，使已读到的 body 可被复用。
- `_request_once()` 默认发流式请求；`_request_streaming()` / `_request_buffered()` 分离两条路径。
- `_request_once()` 的请求字符统计改为 isinstance 守卫（`content: null` 不再崩溃）。

### 4.2 测试

- 新增 `tests/http_spy.py`：同时覆盖流式与缓冲两种方言的 HTTP double。
- 新增 `tests/test_streaming.py`：22 个流式专项测试。
- 更新 8 个既有测试文件（`test_qianfan_contracts` / `test_opencode_contracts` / `test_sensenova_contracts` / `test_deepseek_contracts` / `test_api_client_retry` / `test_api_client_lifecycle` / `test_no_proxy` / `test_proxy_modes`）+ `test_streaming.py` + `tests/review_smoke.py`。

## 五、关键设计决策

**为何保留非流式回退**：`stream` 是 provider 能力问题，不能假定所有端点都支持。回退触发条件严格限定为「provider 明确拒绝流式」。

**为何非 SSE 的 200 响应不重新请求**：该响应里完整答案已经生成完毕（provider 忽略了 `stream` 标志）。重新请求会导致**双倍计费**，且缓冲路径恰好是本次改造要规避的长阻塞场景 —— 必须直接解析已读 body。

**为何 `code` 无法解析时归为错误**：把读不懂的 code 当成功会静默吞掉真实失败。

## 六、预期效果与验收标准

- ✅ 首字节延迟：从「完整响应耗时」降至 1–2s（实测 35.1s → 1.6s）
- ✅ 真实 qianfan 端点端到端调用成功（23.6s 拿到完整答案）
- ✅ pytest 210 passed（168 原有 + 42 新增），ruff clean
- ✅ 错误分类语义在流式/缓冲两路等价（429 重试 / 硬配额不重试 / 401 不重试 均已实测验证）
- ✅ 审查提出的 P0/P1 问题全部闭环（历经四轮审查）
- ✅ 穷举异常逃逸审计：8 种响应形态 × 3 种网络异常，全部归类为 `ApiError`

### ⚠️ 部署注意

MCP server 由 `uvx --from git+https://github.com/htmambo/coding-bridge-mcp.git` 启动，运行的是 **GitHub `origin/main`** 而非本地工作区。因此：

1. 本地改动必须 **推送到 GitHub** 才会对实际 MCP server 生效；
2. 推送后需 **重启 MCP 客户端**（Claude Code / Kimi Code）以重新拉取并启动新版本；
3. 仅在本地用 `.venv/bin/python` 运行测试时，改动才立即可见。

**已验证的新版本行为**（模拟 server 重启后拉取 `origin/main`）：调用 `review_code` 工具，日志显示 `"stream": true`、`"frames": 1072`、`"content_chars": 1815`、`"reasoning_chars": 8556`，35.4s 返回完整审查结论。

## 七、风险评估

| 风险 | 缓解措施 |
|---|---|
| provider 不支持流式 | 自动回退到非流式请求，行为与改造前一致 |
| 流式帧格式差异 | 共享 spy 覆盖真实帧形态；坏帧显式报错而非静默降级 |
| 重试放大上游成本 | 流式下超时几乎不再触发；非 SSE 场景不重复请求 |
| `uvx` 部署需推送 GitHub | 本地改动仅在推送后对实际 MCP server 生效 |

## 八、备注

### 审查闭环过程（三轮）

改造过程中，`mcp__coding-bridge__review_code` 共经历三轮审查，全部意见经逐条核验后确认属实并已修复：

**第一轮（结论：需要修改）** —— 3 个 P0 + 4 个 P1：
- P0-1 流式 `code != 0` 缺 override 检查 → 抽取 `_provider_error_code` / `_provider_error_message` / `_provider_error_retryable` 三个共享 helper
- P0-2 非 SSE 的 200 响应被丢弃重发（双倍计费 + 重引入超时）→ 引入 `_StreamUnsupported(body=...)` 复用已读 body，并抽出 `_parse_buffered_body` 供两条路径共用
- P0-3 `content: null` 导致 `len(None)` 崩溃 → isinstance 守卫
- P1-1 `code` 判定两路不一致 → 统一归一化
- P1-2 OpenAI 风格 `{"error": {...}}` 帧被静默吞掉 → 显式抛出
- P1-3 回退判定词表过松 / 缺 501 / 不识别中文 → 收窄为「流式词 + 否定词」双命中
- P1-4 缓冲路径先 `json()` 再判 status → 改为先判 status

**第二轮（结论：有条件通过）** —— 确认 3 个 P0 全部闭环，但指出 P0-2 的修复引入新回归 P1-1，以及 P2/P3 若干项：
- P1-1（非 SSE 200 的 body 若不可解析则硬失败，无兜底）→ 引入 `_UnparsedBody` 区分**结构性失败**（body 根本不是 chat 结构 → 允许 buffered 重发）与**语义性失败**（provider 错误码 / 空答案 → 重发无意义，仍抛 ApiError）
- P2-1 缓冲路径对 200 + `{"error"}` 无分类 → 已补
- P2-2 `_raise_for_http_error` 漏掉 qianfan 的 `error_msg` 字段 → 改用共享 message 提取
- P2-3 畸形 `choices` 帧逃逸为未分类异常 → isinstance 守卫
- P2-4 空内容 `retryable` 未显式声明 → 显式 `retryable=False`
- P3-1 字符串成功码（`"200"`/`"OK"`）被误判为错误 → 成功字面量白名单
- P3-2 `upstream`/`downstream` 子串误判 → 词边界正则
- P3-3 helper 命名与日志观测 → 更名 + 补 `body_bytes`

**第三轮（结论：有条件通过）** —— 确认 3 个 P0 全部闭环，但指出 P0-2 的修复引入新回归 P1-1，以及 P2/P3 若干项：
- P1-1（非 SSE 200 的 body 若不可解析则硬失败，无兜底）→ 引入 `_UnparsedBody` 区分**结构性失败**（body 根本不是 chat 结构 → 允许 buffered 重发）与**语义性失败**（provider 错误码 / 空答案 → 重发无意义，仍抛 ApiError）
- P2-1 缓冲路径对 200 + `{"error"}` 无分类 → 已补
- P2-2 `_raise_for_http_error` 漏掉 qianfan 的 `error_msg` 字段 → 改用共享 message 提取
- P2-3 畸形 `choices` 帧逃逸为未分类异常 → isinstance 守卫
- P2-4 空内容 `retryable` 未显式声明 → 显式 `retryable=False`
- P3-1 字符串成功码（`"200"`/`"OK"`）被误判为错误 → 成功字面量白名单
- P3-2 `upstream`/`downstream` 子串误判 → 词边界正则
- P3-3 helper 命名与日志观测 → 更名 + 补 `body_bytes`

**第四轮（结论：有条件通过）** —— 指出 P1-R3-1（第三轮新引入的回归）：
- P1-R3-1 `_UnparsedBody` 重发分支调用 `_request_buffered` 时未包裹 httpx 异常映射 → **裸 `httpx.ReadTimeout` 逃逸出 `_request_once`**，绕过只捕获 `ApiError` 的重试层（已实测复现确认）→ 抽出共享 helper `_buffered_request()`，两个回退分支统一调用，三处重复映射代码收敛为一处
- P2-R3-1 解析失败 ApiError 未显式 `retryable` → 已显式 `retryable=False`
- P3-R3-1 流式 `error` 真值判断与缓冲路径不对称 → 已对齐
- P3-R3-2 缓冲路径不校验 `content` 类型 → 已要求 `isinstance(content, str)`
- P3-R3-6 谎报 content-type 的裸 JSON 被误判为语义失败 → 新增 frame 计数器，零帧响应判定为结构性失败并回退（已实测验证）
- P3-R3-4 观测性 → `http_response` 日志补 `frames`

**第四轮复审（精简载荷重发）**：首轮复审因超时失败（MCP server 的 600s 上限）—— 原因查明：运行中的 server 进程是 17:19 构建的**非流式旧版**（推送前启动），处理大 payload 极慢，**恰好就是本次要修的那个问题本身**。改用精简载荷（仅第四轮修复涉及的代码段，17KB）重新发起复审。

### 自查验证

- **穷举异常逃逸审计**：对 8 种响应形态（SSE 正常 / SSE 零帧 / 非 SSE JSON / 非 SSE 垃圾 / 400 stream 拒绝 / 429 / 500 HTML / 401）× 3 种网络异常（ReadTimeout / ConnectError / ReadError）做穷举测试，**全部归类为 `ApiError`，无一例未分类异常逃逸**。
- **无界重试风险**：已实测确认 —— 200 响应体不可解析时，`stream` 与 `post` 各只发 1 次，最终错误 `retryable=False`，不会循环重试。
- **错误分类等价性**：已实测确认流式与缓冲两路在 429 限流（重试）、硬配额（override，不重试）、401（不重试）三种场景下行为一致。
- **流式中途断流**：httpx 抛出的网络层错误被正确映射为 `retryable=True`；仅「坏帧」走不可重试路径（协议问题而非网络抖动，属刻意区分）。
- **真实错误体格式**：已实测 qianfan 的 401 响应体为嵌套结构 `{"error": {"code", "message", "type"}}`，平铺格式 `{"code", "error_msg"}` 亦存在 —— `_provider_error_message` 两种都能正确提取。
- **`_buffered_request` 捕获范围**：已实测其 `except httpx.*` 不会误捕获内部已转成 `ApiError` 的异常（Python 按异常类型匹配），最终错误 `retryable=False` 正确。
- **`aread()` 调用时机**：已实测其在 `async with` 块内调用时响应仍可读（`closed=False`），块退出后正确关闭（`closed=True`）。
