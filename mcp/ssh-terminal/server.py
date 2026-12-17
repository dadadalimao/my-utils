import atexit, json, secrets, shlex, subprocess, sys, threading, time
from pathlib import Path
import socket
import paramiko
from mcp.server.fastmcp import FastMCP

app = FastMCP('ssh-terminal')
HOST = 'stp-blade02'
clients = []
lock = threading.RLock()
skip_until = 0.0


def dialog(mode, title, text):
    result = subprocess.run([sys.executable, '-X', 'utf8', str(Path(__file__).with_name('dialog.py'))],
        input=json.dumps([mode, title, text]).encode(), stdout=subprocess.PIPE, timeout=120)
    if result.returncode or not result.stdout:
        raise RuntimeError('本机弹窗已取消或不可用')
    return result.stdout


def config(alias):
    raw = subprocess.check_output(['ssh.exe', '-G', alias], text=True, timeout=10)
    return dict(line.split(' ', 1) for line in reversed(raw.splitlines()) if ' ' in line)


class Password:
    def __init__(self, cfg):
        self.cfg = cfg

    def authenticate(self, transport):
        user = self.cfg['user']
        pwd = dialog('password', 'SSH 登录', f"{user}@{self.cfg['hostname']}:{self.cfg['port']}\n请输入 SSH 密码")
        transport.auth_password(user, pwd.decode(), fallback=False)


class Tunnel:
    # Windows select() supports sockets but not OpenSSH's stdio pipes.
    def __init__(self, jump, host, port):
        self.proc = subprocess.Popen(['ssh.exe', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes',
            '-oConnectTimeout=15', '-W', f'{host}:{port}', jump], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, bufsize=0, creationflags=subprocess.CREATE_NO_WINDOW)
        self.sock, self.bridge = socket.socketpair()
        for fn in (self.read, self.write):
            threading.Thread(target=self.pump, args=(fn,), daemon=True).start()

    def pump(self, fn):
        try:
            fn()
        except (OSError, ValueError):
            pass
        finally:
            self.bridge.close()

    def read(self):
        while data := self.proc.stdout.read(65536):
            self.bridge.sendall(data)

    def write(self):
        while data := self.bridge.recv(65536):
            while data:
                data = data[self.proc.stdin.write(data):]

    def close(self):
        self.sock.close()
        self.bridge.close()
        self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


tunnel = None


def connect(alias):
    global tunnel
    cfg = config(alias)
    host, port = cfg['hostname'], int(cfg['port'])
    sock = None
    if 'proxycommand' in cfg:
        parts = cfg['proxycommand'].split()
        if len(parts) != 4 or parts[1:3] != ['-W', '%h:%p'] or parts[3].startswith('-'):
            raise ValueError('仅支持 ssh -W %h:%p 跳板主机')
        tunnel = Tunnel(parts[3], host, port)
        sock = tunnel.sock
    elif 'proxyjump' in cfg:
        raise ValueError('未支持 ProxyJump，拒绝直连')
    client = paramiko.SSHClient()
    clients.append(client)
    client.load_host_keys(str(Path.home()/'.ssh'/'known_hosts'))
    client.connect(host, port, username=cfg['user'], sock=sock, timeout=15, banner_timeout=15, auth_timeout=30, auth_strategy=Password(cfg))
    client.get_transport().set_keepalive(30)
    return client


@app.tool()
def ssh_disconnect() -> str:
    '''断开目标和跳板连接。'''
    global tunnel, skip_until
    with lock:
        skip_until = 0.0
        while clients:
            clients.pop().close()
        if tunnel:
            tunnel.close()
            tunnel = None
    return '已断开'


atexit.register(ssh_disconnect)


def session():
    if clients and all(c.get_transport() and c.get_transport().is_authenticated() for c in clients):
        return clients[-1]
    ssh_disconnect()
    try:
        return connect(HOST)
    except Exception:
        ssh_disconnect()
        raise


@app.tool()
def ssh_connect() -> str:
    '''连接 stp-blade02，自动经过跳板机，用户在本机弹窗输入密码。'''
    with lock:
        session()
        return HOST + ' 已连接'


@app.tool()
def ssh_restore_sudo_confirmation() -> str:
    """立即恢复每次 sudo 命令的本机确认。"""
    global skip_until
    with lock:
        skip_until = 0.0
    return '已恢复逐次确认'


def confirm_sudo(command):
    global skip_until
    if time.monotonic() < skip_until:
        return
    choice = dialog('confirm', '确认 sudo · '+HOST, '以 root 执行以下命令？\n\n'+command)
    if choice == b'skip15':
        skip_until = time.monotonic() + 900
    elif choice != b'yes':
        raise RuntimeError('未确认 sudo 命令')


def run(command, sudo, timeout):
    if not command.strip() or not 1 <= timeout <= 600:
        raise ValueError('命令不能为空，超时范围 1–600 秒')
    with lock:
        transport = session().get_transport()
        marker = secrets.token_hex(20).encode()
        if sudo:
            if len(command) > 500 or command.count('\n') > 12 or any(len(s)>100 for s in command.splitlines()):
                raise ValueError('请缩短命令以便在本机审核')
            confirm_sudo(command)
            command = 'sudo -k -S -p '+marker.decode()+' -- /bin/sh -c '+shlex.quote('exec </dev/null\n'+command)
        with transport.open_session(timeout=15) as ch:
            ch.settimeout(15)
            ch.exec_command(command)
            if not sudo:
                ch.shutdown_write()
            end = time.monotonic()+timeout
            out, err = bytearray(), bytearray()
            sent = False
            truncated = False
            while True:
                if time.monotonic() > end:
                    raise TimeoutError('已断开命令通道，远程进程可能仍在运行，请勿盲目重试')
                for ready, read, buf in [(ch.recv_ready,ch.recv,out),(ch.recv_stderr_ready,ch.recv_stderr,err)]:
                    if ready():
                        data = read(32768)
                        room = 131072-len(buf)
                        buf.extend(data[:room])
                        truncated |= len(data)>room
                if sudo and not sent and marker in err:
                    start = time.monotonic()
                    pwd = dialog('password', 'sudo · '+HOST, '请输入远程账户的 sudo 密码')
                    end += time.monotonic()-start
                    ch.sendall(pwd+b'\n')
                    del pwd
                    sent = True
                    ch.shutdown_write()
                if ch.exit_status_ready() and not ch.recv_ready() and not ch.recv_stderr_ready():
                    return dict(exit_code=ch.recv_exit_status(), stdout=out.decode(errors='replace'),
                        stderr=err.replace(marker,b'').decode(errors='replace'), truncated=truncated)
                if not ch.recv_ready() and not ch.recv_stderr_ready():
                    time.sleep(.04)


@app.tool()
def ssh_exec(command: str, timeout: int = 60) -> dict:
    '''在 stp-blade02 的独立 shell 执行普通命令。禁止传密码；提权请用 ssh_sudo。'''
    return run(command, False, timeout)


@app.tool()
def ssh_sudo(command: str, timeout: int = 60) -> dict:
    '''以 root 执行命令，传入不含 sudo 前缀的命令。本机确认，按需弹窗输入密码，禁止传密码。'''
    return run(command, True, timeout)


if __name__ == '__main__':
    app.run()
