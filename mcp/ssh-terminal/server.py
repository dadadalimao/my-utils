import asyncio
from mcp.server.fastmcp import FastMCP
from broker import request

app = FastMCP('ssh-terminal')


@app.tool()
async def ssh_list_hosts() -> dict:
    """列出允许的主机与权限，不发起连接。"""
    return await asyncio.to_thread(request, "ssh_list_hosts", locals())


@app.tool()
async def ssh_list_sessions() -> list[str]:
    """列出已连接主机，不执行远程命令。"""
    return await asyncio.to_thread(request, "ssh_list_sessions", locals())


@app.tool()
async def ssh_connect(host: str) -> str:
    """连接指定主机，本机弹窗输入密码。dev5 仅在用户要求查看 xlapi 日志时连接。"""
    return await asyncio.to_thread(request, "ssh_connect", locals())


@app.tool()
async def ssh_disconnect(host: str) -> str:
    """断开所有对话共享的指定主机，并清除该主机全部 sudo 授权。"""
    return await asyncio.to_thread(request, "ssh_disconnect", locals())


@app.tool()
async def ssh_restore_sudo_confirmation(host: str) -> str:
    """恢复当前 MCP 客户端对指定主机的 sudo 逐次确认。"""
    return await asyncio.to_thread(request, "ssh_restore_sudo_confirmation", locals())


@app.tool()
async def ssh_exec(host: str, command: str, timeout: int = 60) -> dict:
    """仅 stp-blade02 可执行普通命令。禁止传密码；提权请用 ssh_sudo。"""
    return await asyncio.to_thread(request, "ssh_exec", locals())


@app.tool()
async def ssh_sudo(host: str, command: str, timeout: int = 60) -> dict:
    """仅 stp-blade02 可提权，传入不含 sudo 前缀的命令。密码仅在本机弹窗输入。"""
    return await asyncio.to_thread(request, "ssh_sudo", locals())


@app.tool()
async def ssh_pm2_logs(host: str, app: str = 'xlapi', lines: int = 100) -> dict:
    """仅在用户明确要求时查看 dev5 上的 xlapi 日志，1–1000 行，不持续跟踪。"""
    return await asyncio.to_thread(request, "ssh_pm2_logs", locals())


if __name__ == '__main__':
    app.run()
