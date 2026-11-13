# Jenkins Trigger Service

按「环境 + Job + 显式触发模式」异步触发 Jenkins Job，请求进入串行队列逐条执行，结果通过企业微信群机器人推送。

## 功能边界

- 从 `config/config.json` 读取各环境 Jenkins 连接信息，凭据用 `${ENV}` 占位由环境变量注入。
- 只封装 Jenkins 官方 API 的三种触发方式，不包含任何 Job 业务逻辑：
  - `BUILD`：`POST /job/{job}/build`
  - `BUILD_WITH_PARAMETERS`：`POST /job/{job}/buildWithParameters`
  - `DELAYED_BUILD`：`POST /job/{job}/build?delay=N`（带参数时为 `buildWithParameters?delay=N`）
- 单消费者串行队列：前一任务（含等待构建结束）完成后才处理下一任务，不会并发触发 Jenkins。
- 接口纯异步：受理即返回 `202 + taskId`，结果通过 `GET /api/v1/tasks/{taskId}` 查询，或等待企业微信通知。
- 企业微信只推送到配置里的一个群机器人。

## 快速开始

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

cp .env.example .env               # 填入真实凭据
set -a && source .env && set +a    # Windows 用 set 变量或 dotenv 工具

uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> 必须保持 `--workers 1`。多 worker 会变成多个独立队列，串行语义失效。

## 配置

配置文件路径默认为 `config/config.json`，可用环境变量 `CONFIG_PATH` 覆盖。

```json
{
  "server": { "apiToken": "${SERVICE_TOKEN}" },
  "jenkins": {
    "environments": {
      "dev": {
        "baseUrl": "http://jenkins-dev.internal:8080",
        "username": "${JENKINS_DEV_USER}",
        "password": "${JENKINS_DEV_PASSWORD}",
        "crumbIssuer": true
      }
    }
  },
  "queue": {
    "maxSize": 100,
    "queueTimeoutSeconds": 60,
    "buildTimeoutSeconds": 1800,
    "pollIntervalSeconds": 3,
    "consoleTailLines": 50,
    "taskHistory": 500
  },
  "wecom": {
    "enabled": true,
    "webhook": "${WECOM_WEBHOOK}",
    "timeoutSeconds": 3,
    "retry": 1
  }
}
```

| 字段 | 说明 |
|---|---|
| `server.apiToken` | 调用方 Bearer Token；留空表示不鉴权（仅建议本地） |
| `jenkins.environments.*.baseUrl` | Jenkins 根地址，末尾斜杠自动去掉 |
| `username` / `password` | Jenkins 账号 + 密码，走 Basic Auth |
| `crumbIssuer` | Jenkins 开启 CSRF 保护时必须为 `true` |
| `queue.maxSize` | 队列上限，满了返回 429 |
| `queue.queueTimeoutSeconds` | 排队等待上限（无 executor / 等锁） |
| `queue.buildTimeoutSeconds` | 构建执行上限 |
| `queue.pollIntervalSeconds` | 队列与构建状态轮询间隔 |
| `queue.consoleTailLines` | 失败时截取的控制台末尾行数 |
| `wecom.enabled` | 关闭后不发送任何通知（本地调试用） |

启动时会递归替换 `${VAR}`；变量缺失、JSON 非法、字段拼错、`wecom.enabled=true` 但未配 webhook，都会直接启动失败。

> Jenkins 密码通过环境变量注入，不写入配置文件；建议为服务分配专用账号并只授予构建相关权限，不要使用管理员密码。

## 接口

完整的请求/响应字段、状态机、错误码与可执行 curl 示例见 **[docs/API.md](docs/API.md)**。

### 触发

```http
POST /api/v1/jenkins/builds
Authorization: Bearer <SERVICE_TOKEN>
Content-Type: application/json
```

```json
{
  "environment": "dev",
  "jobName": "order/deploy-service",
  "mode": "BUILD_WITH_PARAMETERS",
  "parameters": { "BRANCH": "release/1.2", "DRY_RUN": false }
}
```

| mode | parameters | delaySeconds |
|---|---|---|
| `BUILD` | 必须为空 | 不允许 |
| `BUILD_WITH_PARAMETERS` | 必须非空 | 不允许 |
| `DELAYED_BUILD` | 可选 | 必填，1–86400 |

违反组合返回 `400 PARAM_INVALID`，并在 `data.field` 指出字段。

成功受理（HTTP 202）：

```json
{
  "code": "0",
  "message": "success",
  "requestId": "9f1c...",
  "data": {
    "taskId": "T-20261112143000-A1B2C3",
    "status": "QUEUED",
    "position": 1,
    "mode": "BUILD_WITH_PARAMETERS",
    "acceptedAt": "2026-11-12T14:30:00+08:00"
  }
}
```

准入阶段会同步校验：环境存在 → mode 组合合法 → Job 存在（`GET /job/{path}/api/json`）→ 队列有余量。任一失败直接返回错误，不会产生任务。

### 查询

```http
GET /api/v1/tasks/{taskId}
```

```json
{
  "code": "0",
  "requestId": "...",
  "data": {
    "taskId": "T-20261112143000-A1B2C3",
    "environment": "dev",
    "jobName": "order/deploy-service",
    "mode": "BUILD_WITH_PARAMETERS",
    "parameters": { "BRANCH": "release/1.2", "DRY_RUN": "false" },
    "status": "FAILED",
    "queueId": 88123,
    "buildNumber": 128,
    "buildUrl": "http://jenkins-dev.internal:8080/job/order/job/deploy-service/128/",
    "result": "FAILURE",
    "failure": {
      "result": "FAILURE",
      "reason": "构建结果为 FAILURE",
      "consoleTail": ["+ kubectl apply -f deploy.yaml", "error: ..."]
    },
    "durationMs": 15230
  }
}
```

任务状态：`QUEUED` / `RUNNING` / `SUCCESS` / `FAILED` / `ABORTED` / `TIMEOUT` / `ERROR` / `UNKNOWN` / `INTERRUPTED` / `CANCELLED`。

### 其他

- `GET /api/v1/environments`：列出已配置环境
- `GET /healthz`：存活探针

## 错误码

| HTTP | code | 场景 |
|---|---|---|
| 400 | `ENV_NOT_FOUND` | 环境未配置 |
| 400 | `PARAM_INVALID` | 字段缺失、mode 组合非法 |
| 401 | `UNAUTHORIZED` | 服务 Token 缺失或错误 |
| 404 | `JOB_NOT_FOUND` | Jenkins 返回 404 |
| 404 | `TASK_NOT_FOUND` | taskId 不存在 |
| 429 | `QUEUE_FULL` | 队列已满 |
| 502 | `JENKINS_UNAUTHORIZED` | Jenkins 401/403 |
| 502 | `JENKINS_UNAVAILABLE` | 连接失败 / 5xx |
| 500 | `INTERNAL_ERROR` | 未预期异常 |

构建失败不产生 HTTP 错误，体现在任务状态与企业微信通知中。

## 企业微信通知

任务进入终态后推送一条 markdown，包含环境、Job、触发方式、构建号、结果、耗时、参数、构建链接；失败时追加原因与控制台末尾日志。单条消息按 UTF-8 截断到 4000 字节以内。发送失败重试 1 次，仍失败只记日志，不影响任务状态。

## 故障排查

### 任务报「Jenkins 拒绝请求（HTTP 403）：CSRF crumb 缺失或已失效」

现象：触发接口正常返回 202，但任务很快变成 `ERROR`，构建号为 `-`；而 Job 查询（`GET /job/.../api/json`）正常。这说明账号密码能通过认证，是 Jenkins 的 CSRF 保护拦截了 `POST /build`。

处理：把该环境的 `crumbIssuer` 改成 `true` 并重启服务。服务会先取 `/crumbIssuer/api/json`（缓存 10 分钟）再触发；若 crumb 过期仍返回 403，会自动刷新并重试一次——CSRF 校验发生在构建受理之前，重试不会产生重复构建。

`crumbIssuer` 已为 `true` 仍返回 403，则是账号权限问题：触发需要 `Job/Read` 与 `Job/Build`。只有 401 才表示账号或密码错误。

## 测试

```bash
python -m pytest -q
```

测试用 `respx` 模拟 Jenkins 与企业微信，不依赖真实环境。

> `pyshim/` 仅用于受限 Windows 文件沙箱内安装依赖（pip 的 0o700 临时目录会不可访问），普通开发环境无需关心；依赖已装在 `vendor/` 时可直接 `PYTHONPATH=vendor python -m pytest -q`。

## 已知取舍

- 任务表存内存（保留最近 `taskHistory` 条），**服务重启后历史与排队任务丢失**；需要持久化时再引入 SQLite。
- 串行意味着长构建会阻塞后续任务，这是需求本身的语义。
- 触发后网络中断无法确认结果时，任务记为 `UNKNOWN`，需人工核对，不自动重试（避免重复构建）。
- `POST` 触发不做重试；仅对幂等的 GET 轮询做超时控制。

## Docker

```bash
docker build -t webhook:v1.0.0 .
docker run --rm -p 8000:8000 \
  -v "$PWD/config:/app/config:ro" \
  -e SERVICE_TOKEN=... -e JENKINS_DEV_USER=... -e JENKINS_DEV_PASSWORD=... \
  -e WECOM_WEBHOOK=... \
  webhook:v1.0.0
```

### Docker Compose

```bash
cp .env.example .env       # 填写真实 Token、Jenkins 凭据、企业微信 webhook
docker compose up -d
docker compose ps
curl -sS http://127.0.0.1:8000/healthz
```

`docker-compose.yml` 只运行已构建好的镜像 `webhook:v1.0.0`，不包含 build 环节；把 `./config` 只读挂载到容器 `/app/config`，并通过同目录 `.env` 注入配置占位符。宿主机端口可用 `WEBHOOK_PORT` 覆盖（默认 `8000`）。必须保持单副本单 worker，否则串行队列语义失效。
