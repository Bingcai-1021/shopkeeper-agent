# Shopkeeper Agent 启动说明

以下命令用于 Windows PowerShell。打开 Docker Desktop，并确认项目根目录的 `.env` 已填写 `LLM_API_KEY` 和 `SHOPKEEPER_MYSQL_PASSWORD`。本项目使用 `127.0.0.1:3307` 上已导入的 Olist MySQL。初次准备数据时，按 [Olist 数仓启动说明](docs/olist-dataset.md#准备-mysql-和数据) 导入。

## 1. 启动检索服务

打开第一个 PowerShell 窗口，从项目根目录运行：

```powershell
cd 'E:\Agent Study\shopkeeper-agent'
. .\Use-ProjectRuntime.ps1
$docker = 'C:\Users\Administrator\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe'
& $docker compose --env-file .\.env -f .\docker\docker-compose.yaml up -d elasticsearch qdrant embedding
& $docker compose --env-file .\.env -f .\docker\docker-compose.yaml ps
```

## 2. 构建知识库并启动后端

等待三个检索服务就绪。首次启动，或更换数据和元数据配置后，在同一窗口运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m app.scripts.build_meta_knowledge
```

构建成功后启动后端，并保持窗口打开：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m uvicorn main:app --host 127.0.0.1 --port 8001
```

终端出现 `Application startup complete` 后，可以打开 [后端接口文档](http://127.0.0.1:8001/docs) 确认服务已启动。

## 3. 启动前端

新开一个 PowerShell 窗口，运行：

```powershell
cd 'E:\Agent Study\shopkeeper-agent'
. .\Use-ProjectRuntime.ps1
cd .\frontend
$env:VITE_DEV_PROXY_TARGET = 'http://127.0.0.1:8001'
node .\node_modules\vite\bin\vite.js --host 127.0.0.1
```

保持前端窗口打开，访问 [问数页面](http://127.0.0.1:5173)。

在新 PowerShell 窗口安装依赖或运行测试时，也先从项目根目录执行 `. .\Use-ProjectRuntime.ps1`。脚本使用项目所在盘上的用户级临时和缓存目录，未设置时使用项目下的 `.runtime`。如果 PowerShell 的脚本执行策略限制运行，新终端可以直接继承已配置到 E 盘的 Windows 用户环境变量。

Docker 镜像、容器和卷由 Docker Desktop 单独管理，磁盘设置位于 **Settings → Resources → Advanced → Disk image location**。
