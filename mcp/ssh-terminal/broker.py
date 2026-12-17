from contextlib import closing
import json
import secrets
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security as security


def current_sid():
    with closing(security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)) as token:
        return security.GetTokenInformation(token, security.TokenUser)[0]


SID = current_sid()
SID_TEXT = security.ConvertSidToStringSid(SID)
PIPE = rf'\\.\pipe\codex-ssh-pool-v1-{SID_TEXT}'
CLIENT = secrets.token_hex(24)


def send(handle, data):
    payload = json.dumps(data, ensure_ascii=False).encode()
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError('消息过大')
    win32file.WriteFile(handle, struct.pack('!I', len(payload)) + payload)


def receive(handle):
    def read(size):
        buf = bytearray()
        while len(buf) < size:
            part = win32file.ReadFile(handle, min(size - len(buf), 65536))[1]
            if not part:
                raise EOFError('本机管道已断开')
            buf.extend(part)
        return bytes(buf)
    size, = struct.unpack('!I', read(4))
    if not 0 < size <= 4 * 1024 * 1024:
        raise ValueError('无效消息长度')
    return json.loads(read(size))


def dial():
    started = False
    deadline = time.monotonic() + 12
    while True:
        try:
            # SECURITY_SQOS_PRESENT with anonymous impersonation level.
            handle = win32file.CreateFile(PIPE, win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                                          0, None, win32con.OPEN_EXISTING, 0x100000, None)
        except pywintypes.error as exc:
            if exc.winerror not in (2, 231) or time.monotonic() >= deadline:
                raise
            if not started and exc.winerror == 2:
                subprocess.Popen([sys.executable, '-X', 'utf8', str(Path(__file__).resolve())],
                                 cwd=Path(__file__).parent, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
                started = True
            time.sleep(.08)
            continue
        owner = security.GetSecurityInfo(handle, security.SE_KERNEL_OBJECT,
                                         security.OWNER_SECURITY_INFORMATION).GetSecurityDescriptorOwner()
        if owner != SID:
            handle.Close()
            raise PermissionError('本机管道所有者不匹配')
        return handle


def request(method, args):
    # Never replay a request after sending: its command may already have run.
    with closing(dial()) as handle:
        send(handle, [CLIENT, method, args])
        reply = receive(handle)
    if 'error' in reply:
        raise RuntimeError(reply['error'])
    return reply['result']


def dispatch(method, args):
    import pool
    if method == 'ssh_list_hosts':
        return pool.policies
    if method == 'ssh_list_sessions':
        return [name for name, session in pool.sessions.items() if session.connected()]
    item = pool.target(args['host'])
    if method == 'ssh_connect':
        return item.connect()
    if method == 'ssh_disconnect':
        return item.close()
    if method == 'ssh_restore_sudo_confirmation':
        return item.restore()
    if method in ('ssh_exec', 'ssh_sudo'):
        return item.run(args['command'], method == 'ssh_sudo', args.get('timeout', 60))
    if method == 'ssh_pm2_logs':
        return item.run(None, log_app=args.get('app', 'xlapi'), lines=args.get('lines', 100))
    raise ValueError('未知工具')


def handle_client(handle):
    import pool
    with closing(handle):
        try:
            client, method, args = receive(handle)
            pool.scope.set((win32pipe.GetNamedPipeClientProcessId(handle), client))
            reply = {'result': dispatch(method, args)}
        except Exception as exc:
            reply = {'error': str(exc)}
        send(handle, reply)
        win32file.FlushFileBuffers(handle)


def sweep():
    import pool
    while True:
        time.sleep(15)
        for item in pool.sessions.values():
            item.expire()


def serve():
    import pool
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f'O:{SID_TEXT}D:P(A;;GA;;;{SID_TEXT})', 1)
    def listener(first=False):
        # First instance wins startup races; reject all remote pipe clients.
        return win32pipe.CreateNamedPipe(PIPE, win32pipe.PIPE_ACCESS_DUPLEX | (0x80000 if first else 0),
                                         win32pipe.PIPE_TYPE_BYTE | 8, 255, 65536, 65536, 0, attrs)
    pending = listener(first=True)
    threading.Thread(target=sweep, daemon=True).start()
    while True:
        try:
            win32pipe.ConnectNamedPipe(pending, None)
        except pywintypes.error as exc:
            if exc.winerror != 535:
                raise
        active, pending = pending, listener()
        threading.Thread(target=handle_client, args=(active,), daemon=True).start()


if __name__ == '__main__':
    serve()
