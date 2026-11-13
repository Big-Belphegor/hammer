# Jenkins Trigger Service 接口文档

版本：`0.1.0`  
适用代码：`app/main.py`、`app/models.py`、`app/errors.py`、`app/worker.py`、`app/jenkins.py`  
请求/响应字段统一使用 **camelCase**，时间使用带时区偏移的 ISO 8601 字符串。

---

## 1. 功能描述

本服务把「触发 Jenkins Job」封装成一个带鉴权、准入校验、串行队列和结果通知的 HTTP 接口。

调用方提交「环境 + Job + 触发模式」后立即拿到 `taskId`，真正的 Jenkins 触发、排队等待、构建结果轮询由后台单消费者完成；任务进入终态后向企业微信群机器人推送一条 markdown 通知。

### 1.1 核心能力

| 能力 | 说明 |
|---|---|
| 多环境 | 从 `config/config.json` 读取多个 Jenkins 环境，请求中通过 `environment` 选择 |
| 三种触发模式 | `BUILD`、`BUILD_WITH_PARAMETERS`、`DELAYED_BUILD`，与 Jenkins 官方 API 一一对应 |
| 同步准入 | 受理前校验环境、参数组合、Job 是否存在、队列是否已满；失败直接返回 HTTP 错误，不产生任务 |
| 纯异步执行 | 受理成功返回 `202 + taskId`，调用方通过查询接口或企业微信通知获取结果 |
| 全局串行 | 所有环境共用一个单消费者队列，同一时刻最多只有一个任务在执行触发与构建跟踪（受理阶段的 Job 查询不计入队列） |
| 全链路追踪 | 记录 Jenkins 队列项 `queueId`、构建号 `buildNumber`、构建链接 `buildUrl`、结果、耗时、失败原因、控制台末尾日志 |
| 企业微信通知 | 终态推送一条 markdown；失败时附带原因和日志尾；发送失败只记日志，不影响任务状态 |
| 请求追踪 | 支持调用方传入 `X-Request-Id`，响应头原样返回；未传则自动生成 |
| 配置安全 | Jenkins 密码、服务 Token、企业微信 webhook 通过 `${ENV}` 占位符由环境变量注入，不写死在配置文件中 |

### 1.2 明确不做的事

- 不实现任何 Job 业务逻辑，只做触发与结果采集。
- 不提供取消任务、任务列表、日志流式订阅、回调 Webhook 接口。
- 不自动重试 `POST /build`，避免重复构建。
- 不做持久化：任务表在内存中，服务重启后历史任务丢失。

### 1.3 处理流程

```text
调用方                服务                         Jenkins
  |                    |                             |
  |-- POST builds ---->|                             |
  |                    |-- GET /job/{path}/api/json ->|  准入：Job 是否存在
  |<-- 202 taskId -----|                             |
  |                    |-- POST /build[WithParameters]?delay=N -->|
  |                    |<-- 201 + Location: /queue/item/{id} -----|
  |                    |-- GET /queue/item/{id}/api/json --------->|  等待分配构建号
  |                    |-- GET /job/{path}/{n}/api/json ---------->|  等待构建结束
  |                    |-- GET /job/{path}/{n}/consoleText ------>|  失败时取日志尾
  |                    |-- POST 企业微信 webhook ----------------->|
  |-- GET tasks/{id} ->|                             |
  |<-- 任务终态 --------|                             |
```

---

## 2. 启动与鉴权

### 2.1 启动

```bash
python -m venv .venv
source .venv/bin/activate                 # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"

export SERVICE_TOKEN="change-me"
export JENKINS_DEV_USER="dev-bot"
export JENKINS_DEV_PASSWORD="replace-with-password"
export WECOM_WEBHOOK="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"

uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Windows PowerShell：

```powershell
$env:SERVICE_TOKEN = "change-me"
$env:JENKINS_DEV_USER = "dev-bot"
$env:JENKINS_DEV_PASSWORD = "replace-with-password"
$env:WECOM_WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"

.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> **必须 `--workers 1`。** 串行队列是进程内对象，多 worker 会变成多个独立队列，串行语义失效；多副本部署同理，每个副本各自串行，副本之间会并发触发 Jenkins。
>
> 服务不会自动读取 `.env` 文件，需要先把变量导入当前进程环境（Docker 用 `-e`，Linux 可 `set -a && source .env && set +a`）。

配置默认读取 `config/config.json`，可用 `CONFIG_PATH` 指定其他路径。启动时会递归替换 `${VAR}`；变量缺失、JSON 非法、字段拼错、`wecom.enabled=true` 但 webhook 为空，都会直接启动失败。

### 2.2 鉴权

- 方式：`Authorization: Bearer <SERVICE_TOKEN>`
- 适用：`/api/v1/**`
- `server.apiToken` 为空时**不鉴权**（仅建议本地调试）
- `/healthz`、`/docs`、`/openapi.json` 不受业务 Token 保护，生产环境应在网关层限制 `/docs` 与 `/openapi.json`

鉴权失败：

```json
{
  "code": "UNAUTHORIZED",
  "message": "缺少 Authorization: Bearer Token",
  "requestId": "0b3f6c1e5d2a4f7890ab12cd34ef5678",
  "data": null
}
```

Token 错误时 `message` 为 `服务 Token 无效`，HTTP 仍为 `401`。

---

## 3. 通用约定

### 3.1 Base URL

```text
http://<host>:<port>
```

本地示例：`http://127.0.0.1:8000`。路径**不带尾斜杠**。

### 3.2 响应包络

除 `/healthz` 和框架默认错误外，所有接口返回统一包络：

```json
{
  "code": "0",
  "message": "success",
  "requestId": "9f1c2d3e4a5b6c7d8e9f0a1b2c3d4e5f",
  "data": {}
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `code` | string | `"0"` 表示成功，其余为错误码 |
| `message` | string | 成功固定 `success`；失败为可读原因 |
| `requestId` | string | 请求链路 ID；优先取请求头 `X-Request-Id` |
| `data` | object \| null | 业务数据；失败时可能为 `null` 或携带定位信息 |

响应头同时返回 `X-Request-Id`。

### 3.3 通用请求头

| 请求头 | 必需 | 说明 |
|---|---|---|
| `Authorization` | 配置了 Token 时必需 | `Bearer <token>` |
| `Content-Type` | POST 必需 | `application/json` |
| `X-Request-Id` | 否 | 调用方链路 ID，原样回传；不传则服务生成 32 位 hex |

### 3.4 时间与字段命名

- 时间格式：`2026-11-12T16:16:18.822971+08:00`（服务所在时区偏移）。
- 请求字段推荐 camelCase；服务同时兼容 snake_case（`populate_by_name=true`），但对外统一 camelCase。
- 请求体禁止未知字段（`extra=forbid`），拼错字段会返回 `400 PARAM_INVALID`。

### 3.5 未定义路径与错误方法

未定义路径、错误 HTTP 方法由 FastAPI 直接返回默认结构，不套业务包络：

```json
{"detail": "Not Found"}
```

```json
{"detail": "Method Not Allowed"}
```

---

## 4. 接口详情

### 4.1 存活探针

```http
GET /healthz
```

- 鉴权：无
- 请求参数：无
- 成功响应：`200 OK`

```json
{"status": "ok"}
```

说明：只表示进程可响应，不检查 Jenkins、队列或企业微信连通性。

---

### 4.2 环境列表

```http
GET /api/v1/environments
Authorization: Bearer <SERVICE_TOKEN>
```

- 鉴权：是
- 请求参数：无
- 成功响应：`200 OK`

```json
{
  "code": "0",
  "message": "success",
  "requestId": "cc4612893a324116a50cb93204443de2",
  "data": {
    "environments": [
      {
        "name": "dev",
        "baseUrl": "http://192.168.31.90:8080/jenkins"
      },
      {
        "name": "stage",
        "baseUrl": "http://jenkins-stage.internal:8080"
      }
    ]
  }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `data.environments[].name` | string | 环境名，即触发接口的 `environment` 取值 |
| `data.environments[].baseUrl` | string | Jenkins 根地址（已去掉末尾 `/`） |

注意：会暴露内部 Jenkins 地址，接口应只对内网/可信调用方开放。

---

### 4.3 触发构建

```http
POST /api/v1/jenkins/builds
Authorization: Bearer <SERVICE_TOKEN>
Content-Type: application/json
```

- 鉴权：是
- 成功响应：`202 Accepted`（受理，不代表构建成功）
- 失败响应：`400` / `401` / `404` / `429` / `500` / `502`

#### 4.3.1 请求字段

| 字段 | 类型 | 必需 | 约束 | 说明 |
|---|---|---|---|---|
| `environment` | string | 是 | 1–64 字符 | 环境名，必须已在配置中定义 |
| `jobName` | string | 是 | 1–512 字符 | Job 全路径，支持文件夹，如 `order/deploy-service`；首尾空白和 `/` 会被去掉 |
| `mode` | string | 是 | 见下表 | 触发模式，区分大小写 |
| `parameters` | object | 否 | 默认 `{}` | 构建参数；值仅支持 string / number / boolean |
| `delaySeconds` | integer | 视模式 | `1–86400` | 延迟秒数，仅 `DELAYED_BUILD` 必填 |

`parameters` 的值会转成字符串提交给 Jenkins：

- boolean → `"true"` / `"false"`
- integer → 十进制字符串
- number → `%g` 格式（6 位有效数字，如 `1.5`、`1.23457e+06`）
- string → 原样
- 参数名不能为空，长度 ≤ 128；数组、对象、`null` 会返回 `400`

#### 4.3.2 mode 与参数矩阵

| `mode` | `parameters` | `delaySeconds` | 实际调用 |
|---|---|---|---|
| `BUILD` | 必须为空/不传 | 不允许（`0` 视为未传） | `POST /job/{path}/build` |
| `BUILD_WITH_PARAMETERS` | 必须非空 | 不允许（`0` 视为未传） | `POST /job/{path}/buildWithParameters` |
| `DELAYED_BUILD` | 可选 | 必填，`1–86400` | 无参数：`POST /job/{path}/build?delay=N`；有参数：`POST /job/{path}/buildWithParameters?delay=N` |

违反矩阵返回 `400 PARAM_INVALID`，并在 `data.field` 指出字段：

```json
{
  "code": "PARAM_INVALID",
  "message": "mode=BUILD 时不允许传 parameters",
  "requestId": "8dc1752f65784f438ac8dd14381b6de8",
  "data": {"field": "parameters"}
}
```

`jobName` 在 Jenkins 侧按 `/` 分段 URL 编码，因此 `order/deploy-service` 会请求：

```text
/job/order/job/deploy-service/build
```

#### 4.3.3 受理前校验

受理阶段会同步校验以下内容，任一失败立即返回错误、不创建任务：

- 服务 Token 是否有效；
- 请求体结构、字段长度、`mode` 组合是否合法；
- `environment` 是否已配置；
- Job 是否存在：`GET /job/{path}/api/json?tree=name`，Jenkins 返回 404 则 `JOB_NOT_FOUND`；
- 本地队列是否已满（`queue.maxSize`），满了返回 `429 QUEUE_FULL`。

鉴权、请求体校验、环境与 Job 校验在同一个请求处理链路中完成；同时存在多个问题时，返回哪一个取决于校验发生的先后，调用方不应依赖固定顺序。

注意：这里只校验 Job 存在，不校验参数名是否是 Job 定义的参数；参数错误通常会在真正触发时由 Jenkins 返回 400/409，此时任务已在队列中，最终体现为任务 `FAILED` + `failure.result=TRIGGER_REJECTED`。

#### 4.3.4 成功响应（202）

```json
{
  "code": "0",
  "message": "success",
  "requestId": "a12d438ebba04b58a932918b2eec8f58",
  "data": {
    "taskId": "T-20261112161618-2448B3",
    "status": "QUEUED",
    "position": 1,
    "mode": "BUILD",
    "acceptedAt": "2026-11-12T16:16:18.822971+08:00"
  }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `data.taskId` | string | 任务唯一 ID，格式 `T-yyyyMMddHHmmss-XXXXXX` |
| `data.status` | string | 受理时固定为 `QUEUED` |
| `data.position` | integer | 入队瞬间的队列长度快照；不是全局序号，也不会随后续出队更新 |
| `data.mode` | string | 本次触发模式 |
| `data.acceptedAt` | string | 受理时间 |

`position` 只用于粗略判断「前面还有几条」，不能当作稳定排队号。

#### 4.3.5 curl 触发示例

以下示例假设 `dev` 环境已配置，且存在 `demo-service`、`order/deploy-service` 两个 Job；请按实际环境替换。

**方式一：无参数构建**

```bash
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"environment":"dev","jobName":"demo-service","mode":"BUILD"}'
```

**方式二：带参数构建**

```bash
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "BUILD_WITH_PARAMETERS",
    "parameters": {
      "BRANCH": "release/1.2",
      "DRY_RUN": false,
      "RETRIES": 3
    }
  }'
```

**方式三：延迟构建（可带参数）**

```bash
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "DELAYED_BUILD",
    "delaySeconds": 30,
    "parameters": {"BRANCH": "main"}
  }'
```

> `DELAYED_BUILD` 的延迟由 Jenkins 排队实现。任务触发后，服务会一直轮询队列项，直到拿到构建号；如果 `queueTimeoutSeconds` 小于 `delaySeconds`，任务会在延迟结束前变成 `TIMEOUT`。使用延迟构建时，应保证 `queueTimeoutSeconds > delaySeconds`。

---

### 4.4 查询任务

```http
GET /api/v1/tasks/{taskId}
Authorization: Bearer <SERVICE_TOKEN>
```

- 鉴权：是
- 路径参数：`taskId`，即触发接口返回的任务 ID
- 成功响应：`200 OK`
- 未找到：`404 TASK_NOT_FOUND`
- 任务 ID 不存在、已被历史淘汰、或服务重启后丢失，都返回 `TASK_NOT_FOUND`

#### 4.4.1 成功任务示例

```json
{
  "code": "0",
  "message": "success",
  "requestId": "f236c63220704fd59ed5c8e0eced5094",
  "data": {
    "taskId": "T-20261112161618-2448B3",
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "BUILD",
    "parameters": {},
    "delaySeconds": null,
    "status": "SUCCESS",
    "position": 1,
    "queueId": 1001,
    "buildNumber": 1,
    "buildUrl": "http://127.0.0.1:18080/jenkins/job/order/job/deploy-service/1/",
    "result": "SUCCESS",
    "failure": null,
    "reason": null,
    "acceptedAt": "2026-11-12T16:16:18.822971+08:00",
    "startedAt": "2026-11-12T16:16:18.823169+08:00",
    "finishedAt": "2026-11-12T16:16:19.251244+08:00",
    "durationMs": 428
  }
}
```

#### 4.4.2 失败任务示例

```json
{
  "code": "0",
  "message": "success",
  "requestId": "3c46393b12d04f5fa8db4a9fe15a69e6",
  "data": {
    "taskId": "T-20261112161618-DD90A0",
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "BUILD",
    "parameters": {},
    "delaySeconds": null,
    "status": "FAILED",
    "position": 3,
    "queueId": 1004,
    "buildNumber": 1,
    "buildUrl": "http://127.0.0.1:18080/jenkins/job/order/job/deploy-service/1/",
    "result": "FAILURE",
    "failure": {
      "result": "FAILURE",
      "reason": "构建结果为 FAILURE",
      "consoleTail": [
        "+ kubectl apply -f deploy.yaml",
        "error: unable to recognize \"deploy.yaml\""
      ]
    },
    "reason": null,
    "acceptedAt": "2026-11-12T16:16:18.947692+08:00",
    "startedAt": "2026-11-12T16:16:19.905787+08:00",
    "finishedAt": "2026-11-12T16:16:20.127986+08:00",
    "durationMs": 222
  }
}
```

#### 4.4.3 响应字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `taskId` | string | 任务 ID |
| `environment` | string | 环境名 |
| `jobName` | string | Job 全路径（规范化后） |
| `mode` | string | 触发模式 |
| `parameters` | object | 实际提交给 Jenkins 的字符串参数 |
| `delaySeconds` | integer \| null | 延迟秒数；非延迟模式为 `null` |
| `status` | string | 任务状态，见 4.4.4 |
| `position` | integer \| null | 受理时的排队位置快照 |
| `queueId` | integer \| null | Jenkins 队列项 ID；触发前为 `null` |
| `buildNumber` | integer \| null | Jenkins 构建号；分配前为 `null` |
| `buildUrl` | string \| null | 构建页面地址；分配前为 `null` |
| `result` | string \| null | Jenkins 构建结果：`SUCCESS` / `FAILURE` / `UNSTABLE` / `ABORTED` 等；未开始或基础设施失败时为 `null` |
| `failure` | object \| null | 失败详情，见下 |
| `reason` | string \| null | 基础设施级失败原因（如 `QUEUE_TIMEOUT`）；普通构建失败时为 `null` |
| `acceptedAt` | string | 受理时间 |
| `startedAt` | string \| null | 开始执行时间；排队中为 `null` |
| `finishedAt` | string \| null | 进入终态时间；未结束为 `null` |
| `durationMs` | integer \| null | 从 `startedAt` 到 `finishedAt` 的耗时；运行中按当前时间计算，排队中为 `null` |

`failure` 结构：

| 字段 | 类型 | 说明 |
|---|---|---|
| `failure.result` | string | 失败归类：构建结果（`FAILURE`/`UNSTABLE`/`ABORTED`）或错误码（`BUILD_TIMEOUT`、`JOB_NOT_FOUND` 等） |
| `failure.reason` | string \| null | 可读原因 |
| `failure.consoleTail` | string[] | 控制台末尾日志；仅构建结束为 `FAILED`/`ABORTED`/`UNKNOWN` 时抓取，基础设施失败时为空数组 |

#### 4.4.4 任务状态

| 状态 | 终态 | 含义 |
|---|---|---|
| `QUEUED` | 否 | 已受理，在本地队列中等待消费者 |
| `RUNNING` | 否 | 已开始执行：触发 Jenkins、排队或构建中 |
| `SUCCESS` | 是 | 构建结果为 `SUCCESS` |
| `FAILED` | 是 | 构建结果为 `FAILURE`/`UNSTABLE`；或执行期 Job 不存在、Jenkins 拒绝触发、队列项被取消 |
| `ABORTED` | 是 | 构建结果为 `ABORTED`（人为中止） |
| `TIMEOUT` | 是 | 排队超时（`QUEUE_TIMEOUT`）或构建超时（`BUILD_TIMEOUT`） |
| `ERROR` | 是 | 基础设施错误：环境丢失、队列项丢失、Jenkins 认证/连接失败、内部异常 |
| `UNKNOWN` | 是 | 构建结束但结果无法识别/为空 |
| `INTERRUPTED` | 是 | 服务停机时任务正在执行；Jenkins 侧构建可能仍在继续 |
| `CANCELLED` | 是 | 服务停机时任务仍在本地排队，未执行 |

状态只会从 `QUEUED` → `RUNNING` → 某个终态；`CANCELLED` 从 `QUEUED` 直接进入终态。

#### 4.4.5 curl 查询示例

```bash
curl -sS "http://127.0.0.1:8000/api/v1/tasks/T-20261112161618-2448B3" \
  -H "Authorization: Bearer change-me"
```

轮询直至终态（bash + jq）：

```bash
TASK_ID="T-20261112161618-2448B3"

while true; do
  body=$(curl -sS "http://127.0.0.1:8000/api/v1/tasks/${TASK_ID}" \
    -H "Authorization: Bearer change-me")
  status=$(printf '%s' "$body" | jq -r '.data.status')
  printf '%s %s\n' "$(date +%T)" "$status"

  case "$status" in
    SUCCESS|FAILED|ABORTED|TIMEOUT|ERROR|UNKNOWN|INTERRUPTED|CANCELLED)
      printf '%s\n' "$body" | jq .
      break
      ;;
  esac
  sleep 2
done
```

---

### 4.5 内置接口文档

FastAPI 自动提供：

| 路径 | 说明 |
|---|---|
| `GET /docs` | Swagger UI |
| `GET /redoc` | ReDoc |
| `GET /openapi.json` | OpenAPI 3 规范 |

这三个路径**不受业务 Token 保护**。生产环境建议在网关层屏蔽，或至少限制来源。

---

## 5. 错误处理

### 5.1 错误响应结构

```json
{
  "code": "ENV_NOT_FOUND",
  "message": "环境未配置：nope",
  "requestId": "74b176ffbe43499db4b4080305316638",
  "data": null
}
```

参数校验类错误会在 `data` 中给出定位信息：

```json
{
  "code": "PARAM_INVALID",
  "message": "请求参数不合法",
  "requestId": "048c3b00e0ab4b219eb17be67db28209",
  "data": {
    "errors": [
      {"field": "mode", "message": "Input should be 'BUILD', 'BUILD_WITH_PARAMETERS' or 'DELAYED_BUILD'"}
    ]
  }
}
```

mode 组合错误使用单个字段：

```json
{
  "code": "PARAM_INVALID",
  "message": "mode=DELAYED_BUILD 时 delaySeconds 必须为 1-86400",
  "requestId": "250aedee3aa545adb74ee9db51693d27",
  "data": {"field": "delaySeconds"}
}
```

### 5.2 错误码表

| HTTP | `code` | 触发阶段 | 场景 |
|---|---|---|---|
| 400 | `ENV_NOT_FOUND` | 受理 | `environment` 未在配置中定义 |
| 400 | `PARAM_INVALID` | 受理 | 缺字段、类型错误、超长、未知字段、mode/参数组合非法 |
| 401 | `UNAUTHORIZED` | 鉴权 | Token 缺失或错误 |
| 404 | `JOB_NOT_FOUND` | 受理 | Jenkins 返回 404，Job 不存在 |
| 404 | `TASK_NOT_FOUND` | 查询 | `taskId` 不存在或已被淘汰 |
| 429 | `QUEUE_FULL` | 受理 | 本地队列达到 `queue.maxSize` |
| 502 | `JENKINS_UNAUTHORIZED` | 受理 | 准入查询 Job 时 Jenkins 返回 401/403（凭据错误、CSRF、权限不足） |
| 502 | `JENKINS_UNAVAILABLE` | 受理 | 准入查询 Job 时连接失败、超时或 Jenkins 5xx |
| 500 | `INTERNAL_ERROR` | 任意 | 未预期异常 |

> **构建失败不是 HTTP 错误。** 触发成功始终 `202`，查询成功始终 `200`；构建失败体现在 `data.status=FAILED` 与 `failure` 字段中，并通过企业微信通知。
>
> **202 之后的 Jenkins 错误也不会变成 HTTP 502。** 触发、排队、构建阶段发生的 Jenkins 认证/连接/协议错误，会落入任务的 `status=ERROR`，错误码在 `failure.result`（`JENKINS_UNAUTHORIZED`、`JENKINS_UNAVAILABLE`、`JENKINS_ERROR` 等）。

### 5.3 执行期失败归类

| `failure.result` | 任务状态 | 说明 |
|---|---|---|
| `FAILURE` / `UNSTABLE` | `FAILED` | 构建结果失败 |
| `ABORTED` | `ABORTED` | 构建被人为中止 |
| `JOB_NOT_FOUND` | `FAILED` | 触发时 Job 已不存在（受理后消失） |
| `TRIGGER_REJECTED` | `FAILED` | Jenkins 返回 400/409（参数不合法、Job 已禁用等） |
| `QUEUE_CANCELLED` | `FAILED` | 队列项被取消 |
| `QUEUE_LOST` | `ERROR` | 队列项 404（Job 删除或 Jenkins 重启） |
| `QUEUE_TIMEOUT` | `TIMEOUT` | 超过 `queueTimeoutSeconds` 仍未分配执行器 |
| `BUILD_TIMEOUT` | `TIMEOUT` | 超过 `buildTimeoutSeconds` 构建未结束 |
| `JENKINS_UNAUTHORIZED` | `ERROR` | 执行期 Jenkins 401/403（含 CSRF 失败） |
| `JENKINS_UNAVAILABLE` | `ERROR` | 执行期连接失败/超时 |
| `JENKINS_ERROR` | `ERROR` | 其他 Jenkins 协议错误 |
| `ENV_NOT_FOUND` | `ERROR` | 执行时环境已从配置中移除 |
| `INTERNAL_ERROR` | `ERROR` | 未捕获异常（防御性兜底） |

### 5.4 常见错误 curl 示例

```bash
# 401：未带 Token
curl -sS -i "http://127.0.0.1:8000/api/v1/environments"

# 400：环境不存在
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"environment":"nope","jobName":"demo-service","mode":"BUILD"}'

# 400：mode 与 parameters 冲突
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"environment":"dev","jobName":"demo-service","mode":"BUILD","parameters":{"BRANCH":"main"}}'

# 404：Job 不存在
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"environment":"dev","jobName":"no-such-job","mode":"BUILD"}'

# 404：任务不存在
curl -sS -i "http://127.0.0.1:8000/api/v1/tasks/T-missing" \
  -H "Authorization: Bearer change-me"

# 502：Jenkins 连不上（前提：dev 的 baseUrl 指向不可达地址）
curl -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"environment":"dev","jobName":"demo-service","mode":"BUILD"}'
```

`429 QUEUE_FULL` 需要构造队列满的场景：把 `queue.maxSize` 调小，先提交一个长构建占住消费者，再快速提交若干任务填满队列，后续请求即返回：

```json
{
  "code": "QUEUE_FULL",
  "message": "队列已满（上限 1）",
  "requestId": "b7e2c1a4d6f84e0b9c3a5d7e1f2b4c6d",
  "data": null
}
```

---

## 6. 端到端 curl Demo

以下脚本演示「触发 → 取 taskId → 轮询 → 输出终态」，可在 Linux/macOS/Git Bash 直接执行（需要 `curl` 与 `jq`）。

```bash
#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
TOKEN="${TOKEN:-change-me}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
JOB_NAME="${JOB_NAME:-order/deploy-service}"

echo "== 1. 健康检查 =="
curl -sS "${BASE_URL}/healthz" | jq .

echo "== 2. 环境列表 =="
curl -sS "${BASE_URL}/api/v1/environments" \
  -H "Authorization: Bearer ${TOKEN}" | jq .

echo "== 3. 触发构建 =="
accepted=$(
  curl -sS -X POST "${BASE_URL}/api/v1/jenkins/builds" \
    -H "Authorization: Bearer ${TOKEN}" \
    -H "Content-Type: application/json" \
    --data-binary @- <<JSON
{
  "environment": "${ENVIRONMENT}",
  "jobName": "${JOB_NAME}",
  "mode": "BUILD_WITH_PARAMETERS",
  "parameters": {
    "BRANCH": "release/1.2",
    "DRY_RUN": false,
    "RETRIES": 3
  }
}
JSON
)
printf '%s\n' "$accepted" | jq .

task_id=$(printf '%s' "$accepted" | jq -r '.data.taskId')
if [ -z "$task_id" ] || [ "$task_id" = "null" ]; then
  echo "受理失败" >&2
  exit 1
fi
echo "taskId=${task_id}"

echo "== 4. 轮询任务 =="
while true; do
  body=$(
    curl -sS "${BASE_URL}/api/v1/tasks/${task_id}" \
      -H "Authorization: Bearer ${TOKEN}"
  )
  status=$(printf '%s' "$body" | jq -r '.data.status')
  printf '%s %s\n' "$(date +%T)" "$status"

  case "$status" in
    SUCCESS|FAILED|ABORTED|TIMEOUT|ERROR|UNKNOWN|INTERRUPTED|CANCELLED)
      printf '%s\n' "$body" | jq .
      break
      ;;
  esac
  sleep 2
done
```

一次成功运行的输出（节选，实际 ID/时间不同）：

```text
== 3. 触发构建 ==
{
  "code": "0",
  "message": "success",
  "requestId": "15571468431942f2b051c64ccba941a9",
  "data": {
    "taskId": "T-20261112161618-9198FF",
    "status": "QUEUED",
    "position": 1,
    "mode": "BUILD_WITH_PARAMETERS",
    "acceptedAt": "2026-11-12T16:16:18.894476+08:00"
  }
}
taskId=T-20261112161618-9198FF
== 4. 轮询任务 ==
16:16:20 QUEUED
16:16:22 SUCCESS
{
  "code": "0",
  "message": "success",
  "requestId": "1847ed7da9c84ae9a698941563a176e8",
  "data": {
    "taskId": "T-20261112161618-9198FF",
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "BUILD_WITH_PARAMETERS",
    "parameters": {
      "BRANCH": "release/1.2",
      "DRY_RUN": "false",
      "RETRIES": "3"
    },
    "delaySeconds": null,
    "status": "SUCCESS",
    "position": 1,
    "queueId": 1002,
    "buildNumber": 1,
    "buildUrl": "http://127.0.0.1:18080/jenkins/job/order/job/deploy-service/1/",
    "result": "SUCCESS",
    "failure": null,
    "reason": null,
    "acceptedAt": "2026-11-12T16:16:18.894476+08:00",
    "startedAt": "2026-11-12T16:16:19.251280+08:00",
    "finishedAt": "2026-11-12T16:16:19.473067+08:00",
    "durationMs": 221
  }
}
```

### 6.1 Windows / PowerShell 版本

PowerShell 的引号规则与 bash 不同，推荐用 `ConvertTo-Json` 或 payload 文件，避免手工转义。

```powershell
$BaseUrl = "http://127.0.0.1:8000"
$Token   = "change-me"
$Headers = @{ Authorization = "Bearer $Token" }

$payload = @{
    environment = "dev"
    jobName     = "order/deploy-service"
    mode        = "BUILD_WITH_PARAMETERS"
    parameters  = @{
        BRANCH  = "main"
        DRY_RUN = $false
    }
} | ConvertTo-Json -Depth 5

$accepted = Invoke-RestMethod -Method Post `
    -Uri "$BaseUrl/api/v1/jenkins/builds" `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body $payload

$accepted.data

do {
    Start-Sleep -Seconds 2
    $task = (Invoke-RestMethod `
        -Uri "$BaseUrl/api/v1/tasks/$($accepted.data.taskId)" `
        -Headers $Headers).data
    Write-Host $task.status
} while ($task.status -in @("QUEUED", "RUNNING"))

$task | ConvertTo-Json -Depth 8
```

如果坚持用 `curl.exe`，在 Windows 上把 JSON 存成 **UTF-8 无 BOM** 的 `payload.json`，再用 `--data-binary "@payload.json"`：

```bat
curl.exe -sS -i -X POST "http://127.0.0.1:8000/api/v1/jenkins/builds" ^
  -H "Authorization: Bearer change-me" ^
  -H "Content-Type: application/json" ^
  --data-binary "@payload.json"
```

> JSON 文件带 BOM 会导致服务解析失败并返回 `400 PARAM_INVALID`（`JSON decode error`）。

---

## 7. 运行行为与限制

### 7.1 串行队列

- 单消费者，所有环境共用：`dev` 的长构建会阻塞 `prod` 的后续任务。
- 串行范围是「已受理任务的执行」；受理阶段的 Job 存在性查询仍可能与其他请求并发访问 Jenkins。
- 本地排队没有超时；只有任务被 Jenkins 受理、进入 Jenkins 队列后才开始计算 `queueTimeoutSeconds`。
- 触发接口的 `position` 是入队瞬间的快照，不会动态递减。
- 通知发送也在消费者内串行执行：企业微信超时会推迟下一条任务开始。

### 7.2 超时

| 配置 | 作用 | 超时后 |
|---|---|---|
| `queueTimeoutSeconds` | 从 Jenkins 受理到分配构建号的最长等待（含 `DELAYED_BUILD` 的延迟） | `TIMEOUT` / `QUEUE_TIMEOUT` |
| `buildTimeoutSeconds` | 从分配构建号到构建结束的最长等待 | `TIMEOUT` / `BUILD_TIMEOUT` |
| `pollIntervalSeconds` | 队列与构建状态轮询间隔 | — |
| Jenkins 连接/读取超时 | 单次 HTTP 请求 | 受理期 `502`；执行期 `ERROR` |

超时不会取消 Jenkins 侧构建，只是停止本地跟踪。

### 7.3 任务保留

- 任务表存内存，上限 `queue.taskHistory`（默认 500）。
- 超出上限时优先淘汰最早的**终态**任务；排队/运行中的任务不会被淘汰。
- 服务重启后历史任务与本地排队任务全部丢失。优雅停机时，尚未执行的排队任务标记 `CANCELLED`，执行中的任务标记 `INTERRUPTED`；进程崩溃时来不及标记。这两种情况都不会补发企业微信通知。
- 被淘汰或重启丢失的 `taskId` 查询返回 `404 TASK_NOT_FOUND`。

### 7.4 重试与幂等

- 触发 `POST /build` 不重试；仅当 Jenkins 明确返回 CSRF crumb 失效时，刷新 crumb 后重试一次（CSRF 校验发生在构建受理前，不会重复构建）。
- 接口本身没有幂等键。调用方在超时后重试可能产生重复构建；网络中断导致没拿到 `taskId` 时，服务无法反查，需要到 Jenkins 侧核对。
- 查询、Job 存在性检查等幂等 GET 有超时控制，不重试。

### 7.5 CSRF

- 环境配置 `crumbIssuer=true` 时，服务先取 `GET /crumbIssuer/api/json`，缓存 10 分钟。
- 触发返回 403 且正文包含 `No valid crumb` 时，服务会自动刷新 crumb 并重试一次。
- 仍返回 403 则多半是权限问题：账号需要 `Job/Read` 与 `Job/Build`；401 才是账号或密码错误。

### 7.6 企业微信通知

正常执行完成的任务进入终态后推送一条 markdown，包含：环境、Job、触发方式、构建号、结果、耗时、参数、延迟、构建链接；失败时追加原因和控制台最后 15 行。单条消息按 UTF-8 截断到 4000 字节以内。

- 只推送到配置中的单个群机器人。
- 默认重试 1 次（共 2 次尝试），仍失败只记日志。
- `wecom.enabled=false` 时不发送，也不影响任务状态。
- 通知失败不会改变任务结果，也不会重发。

### 7.7 已知边界

- 没有取消接口：无法通过 API 取消排队中或运行中的任务。
- 没有任务列表接口：只能按 `taskId` 查询。
- 没有日志流：仅终态任务可拿到控制台末尾若干行（`consoleTailLines`，每行截断到 500 字符）。
- 没有回调：结果只能轮询或等企业微信。
- 多副本部署不共享队列与任务表。

---

## 8. 配置项参考

配置文件：`config/config.json`（可用 `CONFIG_PATH` 覆盖）。字符串值支持 `${VAR}`，变量缺失会启动失败。

### 8.1 server

| 字段 | 默认 | 说明 |
|---|---|---|
| `apiToken` | `""` | 调用方 Bearer Token；空表示不鉴权 |
| `host` | `0.0.0.0` | 保留字段，当前不参与监听；实际地址由 uvicorn 参数决定 |
| `port` | `8000` | 保留字段，当前不参与监听；实际端口由 uvicorn 参数决定 |

### 8.2 jenkins.environments.*

| 字段 | 默认 | 约束 | 说明 |
|---|---|---|---|
| `baseUrl` | 必填 | `http://` 或 `https://` 开头 | Jenkins 根地址，末尾 `/` 自动去掉 |
| `username` | `""` | — | Basic Auth 用户名；为空则不发送认证 |
| `password` | `""` | — | Basic Auth 密码 |
| `crumbIssuer` | `false` | — | Jenkins 开启 CSRF 保护时必须为 `true` |
| `verifySsl` | `true` | — | `false` 时该环境使用独立客户端跳过证书校验 |
| `connectTimeoutSeconds` | `3` | `> 0` | 连接超时 |
| `readTimeoutSeconds` | `10` | `> 0` | 读超时 |

### 8.3 queue

| 字段 | 默认 | 约束 | 说明 |
|---|---|---|---|
| `maxSize` | `100` | `>= 1` | 本地队列上限，满了返回 429 |
| `queueTimeoutSeconds` | `60` | `> 0` | Jenkins 排队等待上限 |
| `buildTimeoutSeconds` | `1800` | `> 0` | 构建执行上限 |
| `pollIntervalSeconds` | `3` | `> 0` | 轮询间隔 |
| `consoleTailLines` | `50` | `0–500` | 构建失败/中止/结果未知时抓取的控制台末尾行数；`0` 表示不抓 |
| `taskHistory` | `500` | `>= 1` | 内存任务保留条数 |

### 8.4 wecom

| 字段 | 默认 | 约束 | 说明 |
|---|---|---|---|
| `enabled` | `true` | — | 是否发送通知 |
| `webhook` | `""` | `enabled=true` 时必填 | 群机器人 webhook 地址 |
| `timeoutSeconds` | `3` | `> 0` | 单次发送超时 |
| `retry` | `1` | `0–5` | 失败重试次数（总尝试 = 1 + retry） |

---

## 9. 对接检查清单

- [ ] 调用方 Token 与服务端 `server.apiToken` 一致，使用 `Authorization: Bearer ...`。
- [ ] `environment` 使用 `/api/v1/environments` 返回的名字。
- [ ] `jobName` 使用 Jenkins 全路径（文件夹用 `/` 分隔），不要带 `/job/` 前缀。
- [ ] 按 4.3.2 的组合传 `mode`、`parameters`、`delaySeconds`。
- [ ] 收到 `202` 后保存 `data.taskId`，不要以 HTTP 202 判断构建成功。
- [ ] 轮询间隔 ≥ 2s，并对 `SUCCESS/FAILED/ABORTED/TIMEOUT/ERROR/UNKNOWN/INTERRUPTED/CANCELLED` 全部终止。
- [ ] `DELAYED_BUILD` 时确保 `queueTimeoutSeconds > delaySeconds`。
- [ ] 生产部署保持单 worker / 单副本，或将串行保证下沉到外部队列。
- [ ] 对 `POST` 超时不盲目重试，先到 Jenkins 核对是否已产生构建。
- [ ] 用 `X-Request-Id` 串联调用方日志与服务日志。

---

## 10. 自测

```bash
python -m pytest -q
```

当前测试集覆盖：鉴权、参数矩阵、环境/Job/任务不存在、202 受理与终态、CSRF 403 归类、队列满 429、配置校验、企业微信渲染与 Jenkins 轮询等，共 **57 项通过**。测试使用 `respx` 模拟 Jenkins 与企业微信，不依赖真实环境。
