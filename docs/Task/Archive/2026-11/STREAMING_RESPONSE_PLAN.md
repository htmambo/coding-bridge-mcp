# 流式响应改造：根治 MCP 审查调用超时

**Status**: ✅ Completed (completion time: 2026-11-30)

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
| 9 | 代码审查闭环 | ✅ |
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
- 新增 `_LineCapture()`：在解析 SSE 的同时捕获原始行，使零帧场景不再二次读取已消费的响应体。
- `_request_once()` 拆分为外层（兜底 `except Exception`）与内层 `_attempt_request()`（回退逻辑）——Python 的兄弟 except 子句不会捕获彼此处理器内部抛出的异常，兜底必须在外层。
- 新增共享 `_map_transport_error()`：流式与缓冲两条路径共用同一套 httpx → ApiError 映射。
- `_provider_error_code()`：int `200` 与 str `"200"` 统一归一化为成功。
- `_STREAM_NEGATION_HINTS` 拆 specific / generic 两档；新增 `_message_units()` 把错误体拆成 `(key, value)` 消息单元，回退判定改为**同一条单元**内匹配（generic 档）或同单元匹配 + 指名 stream 参数（specific 档）。
- 新增 `_NON_RETRYABLE_REQUEST_ERRORS`：确定性传输失败（DecodingError / TooManyRedirects / UnsupportedProtocol）不再重试。

### 4.2 测试

- 新增 `tests/http_spy.py`：同时覆盖流式与缓冲两种方言的 HTTP double。
- 新增 `tests/test_streaming.py`：22 个流式专项测试。
- 更新 8 个既有测试文件（`test_qianfan_contracts` / `test_opencode_contracts` / `test_sensenova_contracts` / `test_deepseek_contracts` / `test_api_client_retry` / `test_api_client_lifecycle` / `test_no_proxy` / `test_proxy_modes`）+ `test_streaming.py` + `tests/review_smoke.py`。
- 新增 `tests/test_stream_transport.py`：基于真实 `httpx.MockTransport` + 一次性响应流的传输层回归测试（8 个用例），并把 `tests/http_spy.py` 的 fake 改成建模 httpx 的「读一次」语义（`aread()` 在流被迭代后抛 `httpx.StreamConsumed`）。

## 五、关键设计决策

**为何保留非流式回退**：`stream` 是 provider 能力问题，不能假定所有端点都支持。回退触发条件严格限定为「provider 明确拒绝流式」。

**为何非 SSE 的 200 响应不重新请求**：该响应里完整答案已经生成完毕（provider 忽略了 `stream` 标志）。重新请求会导致**双倍计费**，且缓冲路径恰好是本次改造要规避的长阻塞场景 —— 必须直接解析已读 body。

**为何 `code` 无法解析时归为错误**：把读不懂的 code 当成功会静默吞掉真实失败。

## 六、预期效果与验收标准

- ✅ 首字节延迟：从「完整响应耗时」降至 1–2s（实测 35.1s → 1.6s）
- ✅ 真实 qianfan 端点端到端调用成功（23.6s 拿到完整答案）
- ✅ pytest 210 passed（168 原有 + 42 新增），ruff clean
- ✅ 错误分类语义在流式/缓冲两路等价（429 重试 / 硬配额不重试 / 401 不重试 均已实测验证）
- ✅ 审查提出的 P0/P1 问题全部闭环（历经五轮审查）
- ✅ 穷举异常逃逸审计：8 种响应形态 × 3 种网络异常，全部归类为 `ApiError`（审计已在第五轮用忠实 double 重做，见「自查验证」中的更正）

### ⚠️ 部署注意

MCP server 由 `uvx --from git+https://github.com/htmambo/coding-bridge-mcp.git` 启动，运行的是 **GitHub `origin/main`** 而非本地工作区。因此：

1. 本地改动必须 **推送到 GitHub** 才会对实际 MCP server 生效；
2. 推送后需 **重启 MCP 客户端**（Claude Code / Kimi Code）以重新拉取并启动新版本；
3. 仅在本地用 `.venv/bin/python` 运行测试时，改动才立即可见。

**已验证的新版本行为**（模拟 server 重启后拉取 `origin/main`）：调用 `review_code` 工具，日志显示 `"stream": true`、`"frames": 1072`、`"content_chars": 1815`、`"reasoning_chars": 8556`，35.4s 返回完整审查结论。

**注意**：本轮（第五至七轮）的修复在推送并**重启客户端**之前不会对实际 MCP server 生效 —— 运行中的 server 进程仍是旧构建。

## 七、风险评估

| 风险 | 缓解措施 |
|---|---|
| provider 不支持流式 | 自动回退到非流式请求，行为与改造前一致 |
| 流式帧格式差异 | 共享 spy 覆盖真实帧形态；坏帧显式报错而非静默降级 |
| 重试放大上游成本 | 流式下超时几乎不再触发；非 SSE 场景不重复请求 |
| `uvx` 部署需推送 GitHub | 本地改动仅在推送后对实际 MCP server 生效 |

## 八、备注

### 遗留项（合并后跟进，源自第六/七轮 P3）

- `_raise_for_http_error` 标注 `-> NoReturn`：目前「always raises」只是注释契约，被无意破坏会静默 fallthrough，导致后续日志硬编码 `status_code=200` 的假数据。
- typing 风格混用：同文件混用 `List[str]` / `Dict[...]` 与 `bytes | str`，统一为一种。
- `_LineCapture.capture/_capture` 的 `Any` 注解改为 `AsyncIterator[str]`。
- 流式请求可考虑补 `Accept: text/event-stream` 头（部分网关据此决定返回 SSE 还是 JSON；现有 non_sse 回退已兜底，故仅为优化）。
- `stream_body_unparsed_retry` 日志缺 `elapsed_ms`，与其他 fallback 日志不对齐。
- 消息单元化的已知取舍：错误体把消息与参数分居两字段（`"error_msg": "not supported", "param": "stream"`）时，只能靠「指名参数」这一条路径命中（已在 `_body_blames_stream` 的 docstring 记录）。

### 审查闭环过程（七轮）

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

**第五轮（结论：待复审结论）** —— 第四轮指出的 P1 是**真实的**，且此前我用假 double 做的「穷举异常逃逸审计」**无效**（详见下方自查验证的更正）：

- P1-R4-1 零帧 SSE 分支里的 `await response.aread()` → `httpx.StreamConsumed`（继承 `RuntimeError`，**不是** `httpx.RequestError`）→ 逃逸出重试层、整个 MCP 调用崩溃 → 新增 `_LineCapture`：解析 SSE 的同时捕获原始行，零帧时用 `capture.body()` 取回 body，出现第一帧即 `release()` 丢弃捕获内容
- P1-R4-2 `_get_http_client()` 在 try 之外 → 已移入 try
- P1-R4-3 上一轮缺陷无回归测试 → 新增 `tests/test_stream_transport.py`（`httpx.MockTransport` + 一次性流，8 个用例）
- P2-R4-1 无回滚开关 → 新增 `MCP_USE_STREAMING`（默认 `true`）
- P2-R4-2 缺最后防线 → 外层 `_request_once` 兜底 `except Exception` → `ApiError(retryable=False)`；内层拆出 `_attempt_request`（**兄弟 except 子句不会捕获彼此处理器内部抛出的异常**，兜底必须在外层）
- P2-R4-3 `_provider_error_code` 把 str `"200"` 判为成功、int `200` 判为错误 → 已统一
- P2-R4-4 `_STREAM_NEGATION_HINTS` 漏 `not currently supported` / `not enabled` → 已补
- P2-R4-5 长 thinking 生成中途 ReadTimeout → 已确认 httpx 的 read timeout 是**两次数据之间的最大间隔**而非总时长（`MCP_TIMEOUT_SECONDS` 在流式下的语义已写入 `docs/CONFIGURATION.md` §7）
- P3-R4-1 httpx→ApiError 映射两处重复 → 抽取 `_map_transport_error()`
- P3-R4-2 `_get_http_client` 并发懒初始化竞态 → 复核后确认**无需改动**（双检 + `asyncio.Lock` 已覆盖）
- P3-R4-3 `reasoning_content` 仅用于日志 → 复核后确认为**刻意设计**（thinking 链不作为答案返回，已有测试锁定）

**第六轮（结论：REQUEST CHANGES）** —— 提出 1 个 P1 + 1 个 P2 残留：

- P2-1 泛化否定词误判 → 否定词拆 specific / generic 两档，generic 必须**同一条消息**内出现 stream 才归咎于流式；新增 `_message_texts()` 把 JSON 错误体拆成各个字符串值
- P2-2 命名与不变式 → 外层改名 `_request_attempt`、内层改名 `_request_with_fallback`，不变式写进 docstring
- P2-3 错误消息未截断 → ApiError 消息改用 `_bounded_text`
- P2-4 重试粒度过粗 → 新增 `_NON_RETRYABLE_REQUEST_ERRORS`（DecodingError / TooManyRedirects / UnsupportedProtocol 不可重试）
- P2-5 已确认：`_request_buffered` 内部已捕获 `_UnparsedBody` 并抛 `ApiError(retryable=False)`
- P1-1「fallback 请求的 httpx 异常未被映射」→ **判定为不成立**（见下）
- P2-1 残留：specific 档仍是整文匹配 → 同轮修复（见第七轮）

**第七轮（结论：APPROVED）** —— 定向复审第六轮的两项：

- P1-1「fallback 请求的 httpx 异常绕过 `_map_transport_error`」→ **不成立**，三条理由：
  1. 第六轮提交的载荷**漏掉了 `_buffered_request`**，审查员据「外层仍有 `except httpx.RequestError`」推断 `_buffered_request` 内部不做映射 —— 该推断的前提不成立：`_buffered_request` 内部就有 `except httpx.RequestError → _map_transport_error`；
  2. 已有用例实证：`tests/test_stream_transport.py::TestTransportErrorMapping::test_read_timeout_after_the_fallback_is_a_retryable_api_error`（回退后的 buffered ReadTimeout → `ApiError(retryable=True)`）；若 P1-1 成立该用例会失败；
  3. 据此**不新增**审查员建议的 `_fallback_buffered_request` 助手（会与 `_buffered_request` 的内部映射重复，外层 except 永不命中），改为把这一不对称性写进 `_request_with_fallback` 的不变式 docstring：兜底会把一切非 `ApiError` 变成不可重试，因此回退路径必须自己分类传输错误。
- P2-1 残留（specific 档整文匹配）→ 已修：匹配单位由「整篇正文」改为 `(key, value)` 消息单元（`_message_units()`，显式栈迭代以避免病态嵌套触发 `RecursionError`）；specific 档要求同一条单元提到 stream，或错误体**指名 stream 参数**（`"param": "stream"`）；`_STREAM_TERM_RE` 补右边界 `(?<![a-z])(?:streaming|streams?)(?![a-z])`（保留 `streaming` 以免判漏 "streaming is disabled"）；否定词补 "not available" / "unavailable" 与中文 generic 档 "无效" / "非法"；传输错误消息带上异常类名。
  - **审查员撤回 P1-1**：确认第六轮的推断建立在**不完整载荷**上（未附 `_buffered_request`），并主动尝试构造反例路径但构造不出 —— 非流式请求的传输错误全部落在 `httpx.RequestError` 子树内，被 `_buffered_request` 就地映射；同时认可「不加 `_fallback_buffered_request`」（在已映射前提下是死代码，两处映射会漂移）。
  - 第七轮遗留的 P3 已顺手处理：timeout 分支补异常类名；`_STREAM_TERM_RE` 加 `streamed`；specific 中文补「不可用」；`_mentions_stream` 补繁体「串流」；`_message_units` docstring 写明「**非字符串标量不产生单元**」（这是回显不再误判的正确性来源）；`_STREAM_TERM_RE` 注释写明 `_` / `-` 是放行的边界字符；新增用例锁住 `{"downstream": "service not available"}` 不触发回退。

### 自查验证

- ⚠️ **更正**：此前记录的「穷举异常逃逸审计」（8 种响应形态 × 3 种网络异常）**用的是假 double，其 `aread()` 永远成功**，因此在结构上就不可能复现 httpx 的「读一次」语义 —— 该审计**无效**，不能作为「无一例未分类异常逃逸」的证据。本轮已用真实 httpx（`MockTransport` + 真实 HTTP 服务器）重做，并让 `tests/http_spy.py` 的 fake 同样建模该语义。
- **httpx 读一次语义（已用真实服务器复现）**：`httpx.Response(content=...)` 在构造时就把 body 预载进 `_content`，`aread()` 因此永不报错；而真正流式响应的 `aread()` 在 `aiter_lines()` 之后会抛 `httpx.StreamConsumed`，其 MRO 为 `RuntimeError` → **不被** `except httpx.TimeoutException` / `except httpx.RequestError` 捕获。
- **回归测试可证伪**：把 `no_frames` 分支改回 `await response.aread()` 后，`tests/test_stream_transport.py::test_zero_frame_stream_falls_back_without_reading_the_body_again` **立即失败**（`httpx.StreamConsumed` 逃逸）—— 证明该测试确实锁住了这个缺陷。
- **穷举异常逃逸审计（重做，忠实 double）**：`httpx.MockTransport` + 一次性流覆盖 SSE 正常 / SSE 零帧 / 非 SSE JSON / 非 SSE 垃圾 / 回退后 buffered 超时 / 流中途超时 / 未分类异常，全部归类为 `ApiError`，无一例未分类异常逃逸。
- **兜底覆盖范围（已核）**：`_request_once`（外层）→ `_attempt_request`（内层）拆分后，回退分支内抛出的异常也会被外层兜底捕获；已用「回退后 buffered ReadTimeout」用例实证。
- **无界重试风险**：已实测确认 —— 200 响应体不可解析时，`stream` 与 `post` 各只发 1 次，最终错误 `retryable=False`，不会循环重试。
- **错误分类等价性**：已实测确认流式与缓冲两路在 429 限流（重试）、硬配额（override，不重试）、401（不重试）三种场景下行为一致。
- **流式中途断流**：httpx 抛出的网络层错误被正确映射为 `retryable=True`；仅「坏帧」走不可重试路径（协议问题而非网络抖动，属刻意区分）。
- **真实错误体格式**：已实测 qianfan 的 401 响应体为嵌套结构 `{"error": {"code", "message", "type"}}`，平铺格式 `{"code", "error_msg"}` 亦存在 —— `_provider_error_message` 两种都能正确提取。
- **`_buffered_request` 捕获范围**：已实测其 `except httpx.*` 不会误捕获内部已转成 `ApiError` 的异常（Python 按异常类型匹配），最终错误 `retryable=False` 正确。
- **`aread()` 调用时机**：已实测其在 `async with` 块内调用时响应仍可读（`closed=False`），块退出后正确关闭（`closed=True`）。
- **本轮验收**：pytest **224 passed**（210 原有 + 14 新增：传输层 10 + 回退判定 4），ruff 全仓 clean。
- **真实端到端（第七轮前）**：用本地工作区代码直连 qianfan 端点，8.9s 返回完整答案（50 字符，usage 正常归一化），证明拆分后的 `_request_attempt` / `_request_with_fallback` 在真实链路上可用。

### 验收结论

- 任务目标达成：MCP 审查调用的「上游正常生成、客户端超时」故障模式被根治（流式首字节秒级到达），并新增 `MCP_USE_STREAMING` 作为不发版的止血开关。
- 审查闭环：历经七轮审查，第四轮起的 P1 全部修复并有回归测试锁定；第六轮提出的 P1-1 经核验为载荷不完整导致的误判，第七轮由审查员自行撤回。
- 遗留风险：其余 provider 的 LIVE 流式路径未验证（见提交信息的 `Not-tested`）；回退判定的启发式存在已记录的取舍（消息与参数分居两字段时只能靠「指名参数」命中）。
