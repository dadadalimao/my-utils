import atexit, json, secrets, shlex, subprocess, sys, threading, time
from pathlib import Path
import socket
import paramiko
from contextvars import ContextVar

scope = ContextVar('scope', default='local-test')
idle_minutes = json.loads(Path(__file__).with_name('settings.json').read_text())['idle_minutes']
if type(idle_minutes) is not int or idle_minutes < 1:
    raise ValueError('idle_minutes 必须是正整数')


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
    def __init__(self, cfg, alias):
        self.alias = alias
        self.cfg = cfg

    def authenticate(self, transport):
        user = self.cfg['user']
        address = f"{user}@{self.cfg['hostname']}:{self.cfg['port']}"
        for attempt in range(1, 4):
            prompt = '请输入 SSH 密码' if attempt == 1 else '上次认证未通过，请重新输入 SSH 密码'
            pwd = dialog('password', 'SSH 登录 · '+self.alias, f'{address}\n{prompt}（第 {attempt}/3 次）')
            try:
                remaining = transport.auth_password(user, pwd.decode(), fallback=False)
            except paramiko.AuthenticationException as exc:
                # Paramiko also uses this exception for timeouts and transport errors.
                if (type(exc) is not paramiko.AuthenticationException
                        or str(exc) != 'Authentication failed.' or not transport.is_active()):
                    raise
                if attempt == 3:
                    raise paramiko.AuthenticationException('SSH 密码认证连续 3 次被拒绝') from None
            else:
                if remaining or not transport.is_authenticated():
                    raise paramiko.AuthenticationException('SSH 登录未完成，可能需要额外认证')
                return
            finally:
                del pwd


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


class Session:
    def __init__(self, host, policy):
        self.host = host
        self.policy = policy
        self.lock = threading.RLock()
        self.client = self.tunnel = None
        self.grants = {}
        self.last_used = time.monotonic()

    @property
    def skip_until(self):
        return self.grants.get(scope.get(), 0.0)

    @skip_until.setter
    def skip_until(self, deadline):
        if deadline:
            self.grants[scope.get()] = deadline
        else:
            self.grants.pop(scope.get(), None)

    def expire(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            self.grants = {k: v for k, v in self.grants.items() if v > now}
            if self.client and (now - self.last_used >= idle_minutes * 60 or not self.connected()):
                self.close()
        finally:
            self.lock.release()

    def connected(self):
        client = self.client
        transport = client and client.get_transport()
        return bool(transport and transport.is_authenticated())

    def close(self):
        with self.lock:
            self.grants.clear()
            client, tunnel = self.client, self.tunnel
            self.client = self.tunnel = None
            try:
                if client:
                    client.close()
            finally:
                if tunnel:
                    tunnel.close()
        return self.host + ' 已断开'

    def connect(self):
        with self.lock:
            self.expire()
            if not self.connected():
                self.close()
                try:
                    self.open()
                except Exception:
                    self.close()
                    raise
            self.last_used = time.monotonic()
            return self.host + ' 已连接'

    def open(self):
        alias = self.policy.get('ssh_alias', self.host)
        username = self.policy.get('username', 'stp')
        cfg = config(f'{username}@{alias}')
        host, port = cfg['hostname'], int(cfg['port'])
        if cfg['user'] != 'stp':
            raise ValueError('远程账户必须为 stp')
        sock = None
        if 'proxycommand' in cfg:
            parts = cfg['proxycommand'].split()
            if len(parts) != 4 or parts[1:3] != ['-W', '%h:%p'] or parts[3].startswith('-'):
                raise ValueError('仅支持 ssh -W %h:%p 跳板主机')
            self.tunnel = Tunnel(parts[3], host, port)
            sock = self.tunnel.sock
        elif 'proxyjump' in cfg:
            raise ValueError('未支持 ProxyJump，拒绝直连')
        self.client = paramiko.SSHClient()
        self.client.load_host_keys(str(Path.home()/'.ssh'/'known_hosts'))
        self.client.connect(host, port, username=cfg['user'], sock=sock, timeout=15,
                            banner_timeout=15, auth_timeout=30, auth_strategy=Password(cfg, self.host))
        self.client.get_transport().set_keepalive(30)

    def restore(self):
        with self.lock:
            self.skip_until = 0.0
        return self.host + ' 已恢复逐次确认'

    def confirm_sudo(self, command):
        if time.monotonic() < self.skip_until:
            return
        choice = dialog('confirm', '确认 sudo · '+self.host, '以 root 执行以下命令？\n\n'+command)
        if choice == b'skip15':
            self.skip_until = time.monotonic() + 900
        elif choice != b'yes':
            raise RuntimeError('未确认 sudo 命令')

    def run(self, command, sudo=False, timeout=60, *, log_app=None, lines=100):
        if log_app is not None:
            if (self.policy['mode'] != 'pm2_logs_only' or sudo or command is not None
                    or log_app not in self.policy['pm2_apps'] or log_app != 'xlapi'):
                raise PermissionError('仅允许查看 dev5 的 xlapi 日志')
            if type(lines) is not int or not 1 <= lines <= 1000:
                raise ValueError('日志行数必须为 1–1000 的整数')
            command = f'/home/stp/.nvm/versions/node/v18.20.8/bin/node /home/stp/.nvm/versions/node/v18.20.8/bin/pm2 logs xlapi --lines {lines} --nostream'
        elif self.policy['mode'] != 'full' or (sudo and not self.policy['allow_sudo']):
            raise PermissionError('此主机不允许执行命令，请使用 ssh_pm2_logs')
        if not command or not command.strip() or not 1 <= timeout <= 600:
            raise ValueError('命令不能为空，超时范围 1–600 秒')
        with self.lock:
            self.connect()
            try:
                return self.execute(self.client.get_transport(), command, sudo, timeout)
            finally:
                self.last_used = time.monotonic()

    def execute(self, transport, command, sudo, timeout):
        marker = secrets.token_hex(20).encode()
        if sudo:
            if len(command) > 500 or command.count('\n') > 12 or any(len(s)>100 for s in command.splitlines()):
                raise ValueError('请缩短命令以便在本机审核')
            self.confirm_sudo(command)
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
                    pwd = dialog('password', 'sudo · '+self.host, '请输入远程账户的 sudo 密码')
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

policies = json.loads(Path(__file__).with_name('hosts.json').read_text(encoding='utf-8-sig'))
if set(policies) != {'stp-blade02', 'dev5'} or policies['dev5'] != {
        'ssh_alias': 'stp', 'username': 'stp',
        'mode': 'pm2_logs_only', 'allow_sudo': False, 'pm2_apps': ['xlapi']}:
    raise ValueError('主机配置错误，dev5 必须限制为 xlapi 日志只读')
sessions = {host: Session(host, policy) for host, policy in policies.items()}
for session in sessions.values():
    atexit.register(session.close)


def target(host):
    if host not in sessions:
        raise ValueError('未知主机，请先调用 ssh_list_hosts')
    return sessions[host]
