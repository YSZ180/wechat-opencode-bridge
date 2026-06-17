# WeChat ↔ OpenCode Bridge

将微信与 OpenCode（及任意兼容 HTTP API 的 AI Agent）连接，实现通过微信与 AI 对话。

```
微信消息 → iLink API → wechat-mcp daemon → HTTP Gateway → OpenCode REST API → 回复
                                                                    ←
```

## 工作原理

```
                     WeChat iLink API
                          │
                 ┌────────┴────────┐
                 │  wechat-mcp     │
                 │  daemon         │
                 │  (background)   │
                 └───┬─────────────┘
                     │ HTTP IPC (localhost)
                     ▼
          ┌──────────────────────┐
          │  wechat-mcp-server   │  ← 本项目的核心组件
          │  (Python aiohttp)    │
          │  port 4100           │
          └────┬────────────┬────┘
               │            │
               ▼            ▼
        OpenCode REST   MCP stdio
        (port 4096)     (FastMCP 工具)
```

1. **wechat-mcp daemon** — 维护 WeChat iLink 长连接，轮询收取消息
2. **HTTP Gateway** (`wechat-mcp-server.py`) — 接收 daemon 转发的消息，通过 OpenCode REST API 发送，返回 SSE 流式响应
3. **MCP 工具** — 通过 FastMCP 暴露 `wechat_send`、`wechat_conversations`、`wechat_history` 工具给 OpenCode 内部使用

## 前置要求

- Node.js >= 18
- Python >= 3.10
- OpenCode（或任何提供 REST API 的 AI Agent）
- 微信 iOS/Android/PC/Mac（最新版，支持 ClawBot 插件）

## 快速安装

```bash
# 1. 安装 wechat-mcp
npm install -g @paean-ai/wechat-mcp

# 2. 安装 Python 依赖
pip install aiohttp fastmcp qrcode Pillow

# 3. 微信扫码登录（Windows 弹窗推荐）
py wechat-setup-gui.py
# 替代方案（终端 ASCII 二维码）：
#   wechat-mcp setup

# 4. 启动 gateway（生产环境建议用 systemd）
python3 wechat-mcp-server.py --gateway-only
```

## Systemd 开机自启

```bash
# 复制服务文件
cp systemd/*.service ~/.config/systemd/user/

# 重新加载并启动
systemctl --user daemon-reload
systemctl --user enable --now wechat-mcp-daemon.service
systemctl --user enable --now wechat-opencode-adapter.service
systemctl --user enable --now wechat-mcp-agent.service

# 启用用户 linger（允许无登录会话运行服务）
sudo loginctl enable-linger $(whoami)
```

## OpenCode 配置

在 OpenCode 的配置文件中（`opencode.json`）添加 wechat MCP server：

```json
{
  "mcp": {
    "wechat": {
      "type": "local",
      "command": [
        "python",
        "/path/to/wechat-mcp-server.py"
      ],
      "enabled": true,
      "environment": {
        "OPENCODE_URL": "http://localhost:4096",
        "GATEWAY_PORT": "4100",
        "WECHAT_MODEL_ID": "claude-sonnet-4.6",
        "WECHAT_PROVIDER_ID": "github-copilot"
      }
    }
  }
}
```

## 使用方式

### 发送微信消息

在 OpenCode 中使用 MCP 工具：

- `wechat_send(conversation_id, text)` — 向指定会话发送消息
- `wechat_conversations()` — 列出所有活跃会话
- `wechat_history(conversation_id, limit=20)` — 查看消息历史
- `wechat_setup(force=False)` — 触发微信扫码登录（Windows 弹窗）

### 微信中回复

用微信扫描登录时的 QR 码，即可开始与 bot 对话。发送的消息会自动路由到 OpenCode，回复会发回微信。

## 架构说明

| 组件 | 技术栈 | 端口 | 说明 |
|------|--------|------|------|
| wechat-mcp daemon | Node.js | 动态 | 维护 iLink 长连接，轮询消息 |
| HTTP Gateway | Python aiohttp | 4100 | 接收 daemon claw 请求，调用 OpenCode API |
| MCP stdio | Python FastMCP | stdio | 暴露 wechat 工具给 OpenCode |
| OpenCode REST API | Go | 4096 | OpenCode 自身 API |

## 文件说明

- `wechat-mcp-server.py` — HTTP Gateway + MCP Server（核心组件）
- `wechat-setup-gui.py` — Windows 图形化扫码登录工具（替代 `wechat-mcp setup`）
- `generate-share-qr.js` — 生成 bot 分享 QR 码的脚本
- `systemd/` — 三个 systemd 服务文件
- `opencode-config.json` — OpenCode MCP 配置示例

## 已知限制

- **仅支持 bot 创建者本人使用**：iLink ClawBot 协议设计为单人使用，无法分享给其他微信用户
- 群聊不支持
- QR 码会话 token 约 90 秒过期
- 仅文本消息（图片/文件等需要 weixin-mcp 扩展）

## 相关项目

- [@paean-ai/wechat-mcp](https://github.com/paean-ai/wechat-mcp) — 底层 WeChat MCP 中间件
- [weixin-mcp](https://github.com/bkmashiro/weixin-mcp) — 另一个 WeChat MCP 实现（支持图片/文件）
- [cc-wechat](https://github.com/paceaitian/cc-wechat) — Claude Code 微信通道

## License

MIT
