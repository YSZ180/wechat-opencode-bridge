# 架构文档

## 系统架构

```
                    ┌─────────────────────────────────────────┐
                    │           微信 (WeChat)                  │
                    │  ┌─────────────┐  ┌──────────────────┐  │
                    │  │ 个人微信     │  │ ClawBot liteapp  │  │
                    │  │ (bot owner)  │  │ (非 owner 用户)  │  │
                    │  └──────┬──────┘  └────────┬─────────┘  │
                    └─────────┼──────────────────┼────────────┘
                              │         (不支持)
                    ┌─────────▼──────────────────┘
                    │      iLink API (ilinkai.weixin.qq.com)
                    │      ┌─────────────────────────────┐
                    │      │  /ilink/bot/getupdates       │
                    │      │  /ilink/bot/sendmessage      │
                    │      │  /ilink/bot/get_bot_qrcode   │
                    │      └────────────┬────────────────┘
                    └──────────────────┼────────────────────┘
                                       │
              ┌────────────────────────┴────────────────────────┐
              │              wechat-mcp daemon                   │
              │  - 长轮询 getupdates (~35s)                      │
              │  - 消息路由 (按 @mention)                        │
              │  - Gateway bridge (POST → agent HTTP endpoint)  │
              │  - 回复发送 (sendmessage)                        │
              └────────────────────────┬────────────────────────┘
                                       │ HTTP IPC (127.0.0.1:动态端口)
                                       │ claw SSE 协议
              ┌────────────────────────┴────────────────────────┐
              │          wechat-mcp-server.py (本组件)            │
              │                                                  │
              │  ┌─────────────────┐  ┌──────────────────────┐   │
              │  │ HTTP Gateway    │  │ MCP stdio Server     │   │
              │  │ port 4100       │  │ (FastMCP)            │   │
              │  │                 │  │                      │   │
│  │ POST /api/chat  │  │ wechat_send          │   │
               │  │ GET /health     │  │ wechat_conversations │   │
               │  │ GET /share-qr   │  │ wechat_history       │   │
               │  │                 │  │ wechat_setup         │   │
              │  └────────┬────────┘  └──────────────────────┘   │
              └───────────┼──────────────────────────────────────┘
                          │ OpenCode REST API (port 4096)
              ┌───────────▼──────────────────────────────────────┐
              │              OpenCode                             │
              │  - REST API: /session, /prompt_async, /message   │
              │  - MCP 客户端: 加载 wechat MCP 工具              │
              └──────────────────────────────────────────────────┘
```

## 消息流程

### 入站（微信 → OpenCode）

```
1. 用户在微信中发送消息给 bot
2. iLink API 接收消息，排队等待轮询
3. wechat-mcp daemon getUpdates 轮询拉取到消息
4. daemon 解析消息，提取文本和 senderId
5. daemon 保存联系人信息到 contacts.json
6. daemon 根据 @mention 路由到对应 agent
7. agent 模式为 gateway → 调用 bridgeToGateway()
8. bridgeToGateway POST 到 http://localhost:4100/api/chat
9. wechat-mcp-server.py 解析 claw SSE 请求
10. 调用 OpenCode REST API: POST /session/{id}/prompt_async
11. 轮询 OpenCode session 状态，等待完成
12. 读取 OpenCode 回复消息
13. 以 SSE 格式返回给 daemon (start→content→done)
14. daemon 收到完整回复后调用 sendTextMessage()
15. iLink API 将消息发送回微信用户
```

### 出站（OpenCode → 微信）

```
1. OpenCode 中调用 MCP 工具 wechat_send(conv_id, text)
2. wechat-mcp-server.py 调用 OpenCode REST API 处理消息
3. 获取回复后调用 daemon 的 HTTP API 发送
4. daemon 调用 iLink sendmessage API
5. 微信用户收到消息
```

## 关键数据结构

### contacts.json
```json
[{
  "userId": "o9cq806j8t4...@im.wechat",
  "contextToken": "AARzJWAFAAABAAAAAAA...",
  "lastSeen": "2026-05-13T12:28:46.488Z",
  "displayName": "user_nickname"
}]
```

### adapter-sessions.json
```json
{
  "629fc298": "ses_1dec2ab94ffeHmOJRc6G7Fuaps"
}
```

### credentials.json
```json
{
  "accountId": "232fef6283ce@im.bot",
  "token": "0600009e27375c87fd4f6c8dfc52fd141af06a",
  "baseUrl": "https://ilinkai.weixin.qq.com",
  "savedAt": "2026-05-13T11:51:13.537Z"
}
```

## 已知限制

| 限制 | 原因 |
|------|------|
| 仅 bot owner 可用 | iLink ClawBot 协议设计 |
| 群聊不支持 | daemon 仅处理 MSG_TYPE_USER (1) |
| QR 码 90 秒过期 | iLink 安全设计 |
| 仅文本消息 | 基础实现，可扩展 weixin-mcp 支持多媒体 |
| 不支持并发消息到同一会话 | 已用 per-conversation 锁解决 |

## 技术栈

| 组件 | 技术 | 端口 |
|------|------|------|
| wechat-mcp daemon | Node.js | 动态 |
| HTTP Gateway | Python aiohttp | 4100 |
| MCP Server | Python FastMCP | stdio |
| OpenCode API | Go | 4096 |
