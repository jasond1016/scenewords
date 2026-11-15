# 片语 / SceneWords

SceneWords 是一个面向 iPad 的媒体生成网关：通过统一 API 在第三方模型之间切换并提交视频/图片任务。

## 功能

- 统一 API：
  - `POST /v1/video/generations`
  - `POST /v1/video/tasks/{task_id}/retry`
  - `POST /v1/image/generations`
  - `POST /v1/image/tasks/{task_id}/retry`
  - `POST /v1/files`
  - `GET /v1/files/{file_id}`
  - `GET /v1/video/tasks`
  - `GET /v1/video/tasks/{task_id}`
  - `GET /v1/video/tasks/{task_id}/result`
  - `GET /v1/image/tasks`
  - `GET /v1/image/tasks/{task_id}`
  - `GET /v1/image/tasks/{task_id}/result`
  - `GET /v1/tasks/summary`
  - `GET /v1/pricing`
  - `GET /v1/models`
  - 模型能力描述（`operations` 与字段定义）
- 普通创作界面不再选择模型：按比例、清晰度、参考图、数量、格式、视频时长/方向等目标设置，由后端按硬能力 → 折后总价 → 固定优先级路由。
- 智能路由规则、预算和等价降级边界见 [第一阶段说明](docs/smart-routing.md)；配置位于 `config/routing.json`（环境变量 `VIDEO_GATEWAY_ROUTING_CONFIG` 可覆盖）。
- 支持按请求覆盖 `base_url`、`api_path`、`model`；型号覆写（含 `extra_body.model`）同样必须在当前 Provider 的能力目录中。
- 支持第三方 API（OpenAI-compatible / Vertex Veo / Tuzi Video / Tuzi Image）
- 旧显式模型请求与精确重试兼容；已移除模型的新建/精确重试返回 `503 unavailable`。普通界面重试重新智能匹配，无法保留原语义或缺少报价时拒绝，不改写历史记录。
- 可选网关 `Bearer Token` 鉴权

## 目录

```text
app/
  main.py                 # FastAPI 入口
  worker.py               # 后台任务队列
  db.py                   # SQLite 任务存储
pricing.py              # 本地价格表与估算逻辑
  config.py               # 配置加载
  providers/              # Provider 适配器
  static/                 # 前端构建产物
frontend/                 # React + TypeScript + Vite 前端源码
config/providers.json     # Provider 与模型配置
config/pricing.json       # 本地价格配置（支持 provider/model/operation 维度）
config/routing.json       # 智能路由候选、能力分组、尺寸映射、预算与尝试上限
```

## 快速启动

1. 安装依赖

```bash
uv sync --python 3.11
```

2. 配置环境变量（可选）

```bash
export OPENAI_API_KEY="..."
export GOOGLE_API_KEY="..."
export TUZI_API_KEY="..."
export VIDEO_GATEWAY_BEARER_TOKEN="your-token"
export VIDEO_GATEWAY_UPLOAD_DIR="data/uploads"
export VIDEO_GATEWAY_MAX_UPLOAD_MB="10"
```

3. 启动服务

```bash
uv run uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
```

4. 在 iPad Safari 访问

```text
http://<Windows-PC-IP>:8000
```

## iPad 内网 HTTPS 访问

如果你想让 iPad 在局域网里访问时也能使用需要安全上下文的能力，例如“保存到相册 / 原生分享”，推荐使用：

- `mkcert` 生成本地根证书和指定 IP 的服务器证书
- iPad 手动安装并信任该根证书
- SceneWords 使用 HTTPS 在内网直接提供服务

证书目录 `certs/` 已加入 `.gitignore`，不会纳入 Git 管理；启动脚本会纳入 Git 管理。

### 1. 生成证书

示例：

```powershell
mkcert -install
mkcert -cert-file certs\scenewords-ip.pem -key-file certs\scenewords-ip-key.pem 192.168.1.23 127.0.0.1 localhost
```

### 2. 在 iPad 上信任根证书

执行下面命令查看 `mkcert` 根证书目录：

```powershell
mkcert -CAROOT
```

把其中的 `rootCA.pem` 安装到 iPad，然后到：

```text
设置 > 通用 > 关于本机 > 证书信任设置
```

手动开启完全信任。

### 3. PowerShell 启动 HTTPS

```powershell
.\scripts\run-https.ps1 -LanIp 192.168.1.23
```

可选参数：

```powershell
.\scripts\run-https.ps1 -LanIp 192.168.1.23 -Port 9443 -CertFile certs\scenewords-ip.pem -KeyFile certs\scenewords-ip-key.pem
```

### 4. Git Bash 启动 HTTPS

```bash
./scripts/run-https.sh --lan-ip 192.168.1.23
```

可选参数：

```bash
./scripts/run-https.sh \
  --lan-ip 192.168.1.23 \
  --port 9443 \
  --cert-file certs/scenewords-ip.pem \
  --key-file certs/scenewords-ip-key.pem \
  --reload
```

### 5. iPad 访问地址

```text
https://192.168.1.23:8443
```

如果打不开，优先检查：

- Windows 防火墙是否放行对应端口
- 访问的 IP 是否和证书中的 IP 完全一致
- iPad 是否已经对 `mkcert` 根证书开启“完全信任”

## 前端开发

前端统一使用 `pnpm` 作为包管理器。

1. 安装依赖

```bash
cd frontend
pnpm install
```

2. 本地开发

```bash
pnpm dev
```

3. 构建到网关静态目录（`app/static`）

```bash
pnpm build
```

构建后继续按原方式启动 FastAPI 即可。

## 通过 Cloudflare Tunnel 公开（仅家人访问）

参见 `docs/cloudflare-tunnel-access.md`。

该方案使用：

- Cloudflare Tunnel 暴露本地服务到自有域名
- Cloudflare Access 做邮箱白名单认证（OTP/Google）

## 测试

```bash
uv run --group dev pytest -q
```

## Provider 配置

默认读取 `config/providers.json`，可通过 `VIDEO_GATEWAY_CONFIG` 指向其他文件。
价格配置默认读取 `config/pricing.json`，可通过 `VIDEO_GATEWAY_PRICING_CONFIG` 覆盖。

依赖管理改为 `uv`：

- 新增依赖：`uv add <package>`
- 锁定并同步：`uv lock && uv sync`

关键字段：

- `id`: provider 唯一标识（前端选择值）
- `type`: `openai_compatible` / `vertex_veo` / `tuzi_veo` / `tuzi_sora` / `tuzi_image`
- `base_url`, `api_path`: 默认上游地址
- `auth_env`: 默认 API Key 的环境变量名
- `models`: 可选模型列表（前端可切换）
  - `duration_options`（可选）: 指定该模型允许的离散时长（秒），例如 `[8]` 或 `[10, 15]`

## 请求示例

```bash
curl -X POST "http://127.0.0.1:8000/v1/video/generations" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer your-token" \
  -d '{
    "provider": "sora2",
    "model": "sora2",
    "operation": "generate",
    "prompt": "cinematic drone shot of a snowy mountain at sunrise",
    "duration_sec": 4,
    "resolution": "1280x720"
  }'
```

### 上游凭证与旧请求迁移

在服务端的 `config/providers.json`（或 `VIDEO_GATEWAY_CONFIG` 指定的配置）为每个 provider 配置 `auth_env`，再通过服务进程的环境提供对应密钥；例如默认 Tuzi 配置读取 `TUZI_API_KEY`。不要将密钥提交到 Git。`VIDEO_GATEWAY_BEARER_TOKEN` 是客户端访问网关的凭证，与上游密钥不同。

新任务在入队时绑定所选 provider 的服务端凭证引用，执行、恢复及精确重试解析该引用；引用仅能匹配该 provider 已配置的凭证，不能选择任意环境变量。调用方通常无需传 `credential_ref`。配置引用变更或密钥不可用时安全失败，不自动换身份或重发；同一环境变量内的密钥轮换仍可能改变上游身份，操作员必须确保新凭证有权查询原任务。

请求级 `api_key`、`auth_header`、自定义 `headers`、`extra_body`、上游 URL/path 及其他未支持的 `provider_options` 不再接受，无论 `VIDEO_GATEWAY_ALLOW_ENDPOINT_OVERRIDE` 的值如何。将上游地址和认证方式改为服务端 provider 配置；仍支持目录中允许的普通生成参数及远程参考。Vertex 的 `project`、`location` 可使用字母、数字、下划线和连字符。Tuzi 查询可使用服务端可信配置中的跨域 `query_path`，网关在提交前检查模板并仅向配置的来源认证查询；配置更改可能使旧 checkpoint 无法恢复。历史任务可查看，但带不安全旧选项的任务不再执行或重试，请创建新任务并使用服务端配置；不会自动清理旧数据库、备份或轮换密钥。结果中签名媒体 URL 用于访问媒体，仍可能包含敏感访问参数，应限制历史数据和链接的访问。

请求检查和返回/上游回显脱敏涵盖当前已配置凭证的原文及常见 URL、Base64 编码，不能识别未知秘密或任意变形；不要在 prompt、自由文本或远程 URL 中放入秘密。旧数据可能包含已经失效或不再配置的凭证；上述保护不是历史数据清洗或全面防泄漏保证。

## Tuzi Veo/Sora 使用说明

- Tuzi 接口是异步任务模式：
  - 提交：`POST /v1/videos`
  - 查询：`GET /v1/videos/{task_id}`
  - Sora 下载兜底：`GET /v1/videos/{task_id}/content`
- `veo31` 与 `sora2` 默认都已切到 Tuzi（ID 不变，便于前端继续使用原选项）。
- 网关已支持下列 operation（前端会按模型动态展示）：
  - `tuzi_veo`: `generate`
  - `tuzi_sora`: `generate` / `storyboard` / `remix` / `create_character`
- 请求字段映射（网关 -> Tuzi multipart）：
  - `model` -> `model`
  - `prompt` -> `prompt`
  - `duration_sec` -> `seconds`
  - `resolution` -> `size`
- `input_references` 会映射为多条 `input_reference` 表单字段。
- Tuzi 的 `input_reference` 采用文件上传：前端会先调用网关 `POST /v1/files`，再在生成请求里传 `input_reference_file_ids`。
- `tuzi_veo` 额外支持首尾帧文件：
  - `start_frame_file_id`（可选，单文件）
  - `end_frame_file_id`（可选，单文件；要求已提供 `start_frame_file_id`）
  - 网关会按顺序把首帧/尾帧映射为 `input_reference` multipart 文件字段。
- 上传限制默认仅允许 `jpg/png/webp`，单文件最大 `10MB`（可通过环境变量调整）。
- `remix` 使用 `source_video_id` 调用 `/v1/videos/{video_id}/remix`。
- `create_character` 使用 `model=sora-2-character` + `character_from_task`（无视频输出）。
- Sora 返回结果时，网关优先使用查询接口中的 `video_url`；若缺失会自动尝试 `/content` 下载接口兜底。
- `provider_options` 支持模型声明的生成参数和 `submit_timeout_sec`、`timeout_sec`、`poll_interval_sec`；认证及上游地址只由服务端配置。

## 注意事项

- 第三方视频 API 返回格式可能不同，若 `video_url` 为空，请查看任务 `raw_response` 调整映射。

## License

Apache-2.0
