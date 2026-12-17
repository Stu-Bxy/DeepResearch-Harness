# 知微 · 深度研究助手

一个面向中文研究主题的本地深度研究应用。它将主题拆解为可验证的问题，检索公开资料，审查证据覆盖情况，并生成带可点击来源链接的 Markdown 报告。

项目采用 Vue 3 + Vite 前端与 FastAPI 后端；研究任务、对话历史和报告保存在本机 SQLite，长期情景记忆使用本地 FastEmbed/ONNX 向量与 Qdrant。

## 功能

- 登录后创建研究任务，并把主题拆分为 1–5 个独立研究问题。
- 每个问题最多进行 3 次初始搜索，并支持最多 2 轮补充搜索。
- 展示研究进度、搜索来源、证据覆盖检查和报告检查结果。
- 生成包含研究问题、总结、未回答问题、来源冲突和 Markdown 链接的报告。
- 将完整对话历史写入 SQLite，并提供带时间衰减的会话内情景记忆。
- 附带可重复运行的评测、人工评分及自动裁判工具。

## 技术栈

- 前端：Vue 3、Vite、Marked、DOMPurify
- 后端：FastAPI、LangGraph、LangChain OpenAI、DuckDuckGo Search
- 存储与记忆：SQLite、Qdrant、FastEmbed、ONNX

## 快速开始

### 1. 前端

要求：Node.js 18 或更高版本。

```powershell
npm install
npm run dev
```

默认访问 `http://127.0.0.1:5173`。开发服务器会将 `/auth` 和 `/research` 请求代理到 `http://127.0.0.1:8000`；可通过 `VITE_API_TARGET` 覆盖该地址。

### 2. 后端

要求：Python 3.11 或更高版本。

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

编辑 `backend/.env`，至少填入：

```dotenv
OPENAI_MODEL=your-chat-model
OPENAI_API_KEY=your-api-key
AUTH_USERNAME=local-user
AUTH_PASSWORD=use-a-long-random-password
AUTH_SECRET=use-at-least-32-random-bytes
```

然后启动 API：

```powershell
uvicorn api.main:app --reload --port 8000
```

首次使用情景记忆时会下载本地 embedding 模型 `BAAI/bge-small-zh-v1.5`。默认 Qdrant 数据写入 `backend/qdrant_storage`；如需共享服务，可设置 `QDRANT_URL` 和可选的 `QDRANT_API_KEY`。

## 生产构建

```powershell
npm run build
npm run preview
```

## 评测

先启动后端并配置认证环境变量，再从项目根目录运行：

```powershell
$env:AUTH_PASSWORD = "你的本地登录密码"
python eval/run_eval.py --limit 2
```

更多运行、人工评分和自动裁判说明见 [eval/README.md](eval/README.md)。产品需求与记忆设计分别见 [docs/product-requirements.md](docs/product-requirements.md) 和 [docs/memory-design.md](docs/memory-design.md)。

## 数据与安全

- 请勿提交 `backend/.env`、访问令牌、密码或模型密钥。
- 本地数据库、Qdrant 向量数据、依赖目录、构建输出、日志和评测结果均被 `.gitignore` 排除。
- 搜索仅面向公开可访问资料；请自行核验报告结论与来源时效性。

## 目录结构

```text
src/       Vue 单页应用
backend/   FastAPI API、研究工作流、存储和记忆模块
docs/      产品需求与设计文档
eval/      端到端评测、评分与自动裁判脚本
```
