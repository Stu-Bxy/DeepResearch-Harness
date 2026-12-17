# 对话记忆设计

## 消息格式

对话消息按时间顺序保存，`role` 为 `user` 或 `assistant`：

```json
{
  "session_id": "浏览器会话 ID",
  "task_id": "关联的研究任务 ID",
  "role": "user",
  "content": "用户提交的研究主题或问题",
  "created_at": "UTC ISO 8601 时间"
}
```

用户提交的问题和助手返回的报告都写入 SQLite `conversation_messages`，完整历史不受内存 token 限额影响。内存工作记忆最多保留 2048 tokens：其中最近用户问题最多 1500 tokens，最近助手回复最多 400 tokens，其余预算留给结构字段。超出预算时优先保留最新内容；空闲 30 分钟过期，最长保留 24 小时。SQLite 是恢复缓存的权威来源。

## 研究规划的上下文

`ResearchState.working_memory` 保存 token 限额内的用户问题和最近助手回复。传给规划模型时只取最近 4 个问题；工作记忆总量不超过 2048 tokens。Qdrant 情景记忆另设 1800-token 提示预算、top-3 和 30 天半衰期。任务状态缓存每项最多 8192 tokens、最多 50 项；超限时跳过内存缓存，按需从 SQLite 读取。

## 情景记忆与时间排序

每个成功研究任务以 `task_id` 为稳定向量 ID，向量化“用户问题 + 报告前段文本”，并在 payload 中保存 `session_id`、问题、报告摘要和 `created_at`。检索限定当前会话，先取语义候选，再根据 `as_of` 和 30 天半衰期做时间加权，返回 top-3。SQLite 保留完整报告和历史事件；Qdrant 用于语义召回。

Qdrant 默认使用本机 `backend/qdrant_storage`。向量由本地 FastEmbed/ONNX 模型 `BAAI/bge-small-zh-v1.5` 生成，不调用 OpenAI 兼容网关的 embeddings 接口；首次索引或检索时会下载模型。研究报告先写入 SQLite，提交成功后再以相同 task ID 写入 Qdrant。多进程或多实例部署时设置 `QDRANT_URL`（以及可选的 `QDRANT_API_KEY`）连接共享 Qdrant 服务。

## 用户隔离

API 使用登录后签发的 Bearer token 获取 `user_id`。工作记忆以 `(user_id, session_id)` 为键；SQLite 的任务与对话消息按 `user_id` 查询；Qdrant 检索同时过滤 `user_id` 和 `session_id`。客户端传入的会话 ID 不作为身份凭证。单用户本地部署的登录账号由 `AUTH_USERNAME`、`AUTH_PASSWORD` 和 `AUTH_SECRET` 配置，参见 `backend/.env.example`。
