#!/usr/bin/env python3
"""
WeChat ↔ OpenCode MCP Server
- MCP stdio: 暴露 wechat_send / wechat_conversations / wechat_history / wechat_setup 工具给 OpenCode
- HTTP (port 4100): 接收 wechat-mcp daemon 的 claw SSE 请求，调用 OpenCode REST API
"""

import asyncio
import json
import os
import sys
import time
import uuid
import io
import aiohttp
from aiohttp import web
from fastmcp import FastMCP

OPENCODE_URL = os.environ.get("OPENCODE_URL", "http://localhost:4096")
GATEWAY_PORT = int(os.environ.get("GATEWAY_PORT", "4100"))
WECHAT_MODEL = {
    "modelID": os.environ.get("WECHAT_MODEL_ID", "claude-sonnet-4.6"),
    "providerID": os.environ.get("WECHAT_PROVIDER_ID", "github-copilot"),
}
SESSIONS_FILE = os.path.expanduser("~/.wechat-mcp/adapter-sessions.json")
CREDENTIALS_FILE = os.path.expanduser("~/.wechat-mcp/credentials.json")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SETUP_GUI_SCRIPT = os.path.join(SCRIPT_DIR, "wechat-setup-gui.py")

conversation_sessions: dict[str, str] = {}
message_history: dict[str, list] = {}
http_client: aiohttp.ClientSession | None = None
conversation_locks: dict[str, asyncio.Lock] = {}


def log(msg: str):
    print(f"[wechat-mcp-server] {msg}", flush=True, file=sys.stderr)


def load_sessions():
    if os.path.exists(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE) as f:
                conversation_sessions.update(json.load(f))
            log(f"加载 {len(conversation_sessions)} 个历史会话")
        except Exception as e:
            log(f"加载会话失败: {e}")


def save_sessions():
    try:
        os.makedirs(os.path.dirname(SESSIONS_FILE), exist_ok=True)
        with open(SESSIONS_FILE, "w") as f:
            json.dump(conversation_sessions, f, indent=2)
    except Exception as e:
        log(f"保存会话失败: {e}")


async def get_or_create_session(conv_id: str) -> str:
    if conv_id in conversation_sessions:
        return conversation_sessions[conv_id]
    async with http_client.post(f"{OPENCODE_URL}/session") as r:
        r.raise_for_status()
        data = await r.json()
    session_id = data["id"]
    conversation_sessions[conv_id] = session_id
    save_sessions()
    log(f"新建会话: {conv_id[:8]} -> {session_id}")
    return session_id


async def send_to_opencode(session_id: str, message: str) -> str:
    async with http_client.get(f"{OPENCODE_URL}/session/{session_id}/message") as r:
        raw = await r.read()
    msgs_before = json.loads(raw, strict=False)
    ids_before = {m["info"]["id"] for m in msgs_before}

    async with http_client.post(
        f"{OPENCODE_URL}/session/{session_id}/prompt_async",
        json={"model": WECHAT_MODEL, "parts": [{"type": "text", "text": message}]},
    ) as r:
        r.raise_for_status()
    log(f"消息已发送 -> {session_id}")

    deadline = time.time() + 180
    went_missing = False
    while time.time() < deadline:
        await asyncio.sleep(2)
        try:
            async with http_client.get(f"{OPENCODE_URL}/session/status") as r:
                statuses = await r.json()
            if session_id not in statuses:
                log("session 已从 status 消失，等待写入...")
                went_missing = True
                break
            if statuses[session_id].get("type") == "idle":
                break
        except Exception as e:
            log(f"轮询出错: {e}")

    await asyncio.sleep(3 if went_missing else 0.5)

    for _ in range(15):
        async with http_client.get(f"{OPENCODE_URL}/session/{session_id}/message") as r:
            raw = await r.read()
        msgs_now = json.loads(raw, strict=False)
        new_msgs = [
            m for m in msgs_now
            if m["info"]["id"] not in ids_before and m["info"]["role"] == "assistant"
        ]
        if new_msgs and new_msgs[-1].get("info", {}).get("time", {}).get("completed"):
            return "\n".join(
                "".join(p.get("text", "") for p in m.get("parts", []) if p.get("type") == "text")
                for m in new_msgs
            ).strip() or "(空回复)"
        await asyncio.sleep(1)

    async with http_client.get(f"{OPENCODE_URL}/session/{session_id}/message") as r:
        raw = await r.read()
    msgs_now = json.loads(raw, strict=False)
    new_msgs = [
        m for m in msgs_now
        if m["info"]["id"] not in ids_before and m["info"]["role"] == "assistant"
    ]
    if not new_msgs:
        return "(未收到回复)"
    return "".join(
        p.get("text", "") for p in new_msgs[-1].get("parts", []) if p.get("type") == "text"
    ).strip() or "(空回复)"


async def handle_chat(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    message = body.get("message", "")
    conv_id = body.get("conversationId") or str(uuid.uuid4())
    log(f"收到微信消息: conv={conv_id[:8]} msg={message[:60]!r}")

    message_history.setdefault(conv_id, []).append({
        "role": "user", "text": message, "ts": time.time()
    })

    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    })
    await response.prepare(request)

    async def sse(data: dict):
        await response.write(f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode())

    lock = conversation_locks.setdefault(conv_id, asyncio.Lock())

    try:
        async with lock:
            session_id = await get_or_create_session(conv_id)
            await sse({"type": "start", "conversationId": conv_id})

            reply_task = asyncio.create_task(send_to_opencode(session_id, message))
            while not reply_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(reply_task), timeout=5)
                except asyncio.TimeoutError:
                    await response.write(b": heartbeat\n\n")

            content = reply_task.result()

        message_history.setdefault(conv_id, []).append({
            "role": "assistant", "text": content, "ts": time.time()
        })

        log(f"回复: {content[:80]!r}")
        for i in range(0, len(content), 50):
            await sse({"type": "content", "text": content[i:i + 50]})
        await sse({"type": "done", "content": content})

    except Exception as e:
        log(f"处理失败: {e}")
        try:
            await sse({"type": "done", "content": f"错误: {e}"})
        except Exception:
            pass

    await response.write_eof()
    return response


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({
        "status": "ok",
        "conversations": len(conversation_sessions),
    })


async def handle_share_qr(request: web.Request) -> web.Response:
    """生成即时有效的 bot 分享 QR 码（~90 秒内有效）"""
    base = "https://ilinkai.weixin.qq.com"
    bot_type = "3"
    auth_token = os.environ.get("WECHAT_MCP_GATEWAY_TOKEN", "")

    cred_file = os.path.expanduser("~/.wechat-mcp/credentials.json")
    if not auth_token and os.path.exists(cred_file):
        try:
            with open(cred_file) as f:
                cred = json.load(f)
            auth_token = f"Bearer {cred.get('accountId', '')}:{cred.get('token', '')}"
        except Exception as e:
            log(f"加载凭据失败: {e}")

    if not auth_token:
        return web.json_response({"error": "未找到凭据"}, status=500)

    try:
        import qrcode
        async with http_client.get(
            f"{base}/ilink/bot/get_bot_qrcode?bot_type={bot_type}",
            headers={"Authorization": auth_token}
        ) as r:
            if r.status != 200:
                return web.json_response({"error": f"API error: {r.status}"}, status=502)
            raw = await r.read()
            data = json.loads(raw)

        qr_url = data.get("qrcode_img_content", "")
        qr_token = data.get("qrcode", "")

        buf = io.BytesIO()
        qr_img = qrcode.make(qr_url)
        qr_img.save(buf, format="PNG")

        return web.Response(
            body=buf.getvalue(),
            content_type="image/png",
            headers={
                "X-QR-URL": qr_url,
                "X-QR-Token": qr_token,
            }
        )
    except Exception as e:
        log(f"生成 QR 失败: {e}")
        return web.json_response({"error": str(e)}, status=500)


async def start_gateway(loop: asyncio.AbstractEventLoop):
    global http_client
    http_client = aiohttp.ClientSession()
    load_sessions()

    app = web.Application()
    app.router.add_post("/api/chat", handle_chat)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/share-qr", handle_share_qr)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", GATEWAY_PORT)
    try:
        await site.start()
        log(f"HTTP gateway 已启动 port={GATEWAY_PORT}")
    except OSError as e:
        if e.errno == 98:
            log(f"port {GATEWAY_PORT} 已被占用以 MCP-only 模式运行")
        else:
            raise


mcp = FastMCP("wechat-opencode", instructions="通过此工具与微信对话交互，支持发送消息、查看会话、管理登录")


@mcp.tool()
async def wechat_send(conversation_id: str, text: str) -> str:
    """
    向指定微信会话发送消息并获取 OpenCode 的回复。
    Args:
        conversation_id: 微信会话 ID（可从 wechat_conversations 获取）
        text: 要发送的消息内容
    """
    if http_client is None:
        return "错误: HTTP 客户端未初始化"
    try:
        session_id = await get_or_create_session(conversation_id)
        reply = await send_to_opencode(session_id, text)
        message_history.setdefault(conversation_id, []).append(
            {"role": "assistant", "text": reply, "ts": time.time()}
        )
        return reply
    except Exception as e:
        return f"发送失败: {e}"


@mcp.tool()
def wechat_conversations() -> list[dict]:
    """列出所有活跃的微信会话。"""
    return [
        {"conversation_id": conv_id, "session_id": sess_id}
        for conv_id, sess_id in conversation_sessions.items()
    ]


@mcp.tool()
def wechat_history(conversation_id: str, limit: int = 20) -> list[dict]:
    """获取指定微信会话的消息历史。"""
    history = message_history.get(conversation_id, [])
    return history[-limit:]


@mcp.tool()
async def wechat_setup(force: bool = False) -> str:
    """
    触发微信扫码登录。在 Windows 上弹出二维码窗口，用户扫码后自动保存凭证。
    调用后等待用户扫码完成，返回登录结果。
    Args:
        force: 是否强制重新登录（忽略已有凭证）
    """
    if not force:
        try:
            if os.path.exists(CREDENTIALS_FILE):
                with open(CREDENTIALS_FILE) as f:
                    cred = json.load(f)
                if cred.get("accountId"):
                    return (
                        f"已有有效凭证 (Account: {cred.get('accountId')})，"
                        f"无需重新登录。如需强制重新登录请设置 force=True"
                    )
        except Exception:
            pass

    if not os.path.exists(SETUP_GUI_SCRIPT):
        return "错误: 找不到 wechat-setup-gui.py，请确保文件在同一目录下"

    cmd = [sys.executable, SETUP_GUI_SCRIPT, "--json-output"]
    if force:
        cmd.append("--force")

    log(f"启动微信登录子进程: {' '.join(cmd)}")

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=600
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return "错误: 登录超时（超过 10 分钟），请重试"

        output = stdout.decode("utf-8").strip()
        err_output = stderr.decode("utf-8").strip()

        if proc.returncode != 0:
            log(f"子进程退出码: {proc.returncode}")
            if err_output:
                log(f"stderr: {err_output}")
            try:
                data = json.loads(output)
                return f"登录失败: {data.get('message', data.get('error', '未知错误'))}"
            except json.JSONDecodeError:
                return f"登录失败: {output or err_output or '未知错误'}"

        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            log(f"无法解析子进程输出: {output}")
            return f"无法解析登录结果: {output[:200]}"

        if data.get("success"):
            return (
                f"微信登录成功！\n"
                f"  Account ID: {data.get('accountId')}\n"
                f"  User ID:    {data.get('userId', 'N/A')}"
            )
        else:
            return f"登录失败: {data.get('message', data.get('error', '未知错误'))}"

    except FileNotFoundError:
        return f"错误: 找不到 Python 解释器 ({sys.executable})"
    except Exception as e:
        log(f"wechat_setup 异常: {e}")
        return f"登录过程异常: {e}"


async def _main():
    gateway_only = "--gateway-only" in sys.argv
    await start_gateway(asyncio.get_event_loop())
    if gateway_only:
        log("仅 HTTP gateway 模式（systemd service）")
        await asyncio.Event().wait()
    else:
        log("MCP stdio 模式（HTTP gateway + MCP stdio）")
        await mcp.run_async(transport="stdio")


if __name__ == "__main__":
    import sys
    mode = "gateway-only" if "--gateway-only" in sys.argv else "mcp+gateway"
    log(f"启动 WeChat MCP Server（mode={mode}）")
    asyncio.run(_main())
