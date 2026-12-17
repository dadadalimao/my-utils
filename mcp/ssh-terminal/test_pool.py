import asyncio
import threading
import unittest
from unittest.mock import Mock, patch
import server as api
import broker
import pool as s


class PoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(api, 'request', broker.dispatch))
        self.dev = s.target('dev5')
        self.blade = s.target('stp-blade02')
        for item in (self.dev, self.blade):
            self.addCleanup(item.close)
        self.open = self.enterContext(patch.object(s.Session, 'open', autospec=True))
        self.open.side_effect = lambda item: setattr(item, 'client', Mock())
        self.execute = self.enterContext(patch.object(s.Session, 'execute', autospec=True))

    async def test_permissions_before_connection(self):
        for request in (api.ssh_exec('dev5', 'id'), api.ssh_sudo('dev5', 'id'),
                        api.ssh_pm2_logs('dev5', 'other'), api.ssh_pm2_logs('dev5', lines=1001),
                        api.ssh_pm2_logs('dev5', lines=0), api.ssh_exec('unknown', 'id')):
            with self.assertRaises((PermissionError, ValueError)):
                await request
        self.open.assert_not_called()
        self.execute.assert_not_called()

    async def test_parallel_and_isolated(self):
        barrier = threading.Barrier(2, timeout=3)
        def execute(item, transport, command, sudo, timeout):
            barrier.wait()
            return command
        self.execute.side_effect = execute
        results = await asyncio.gather(api.ssh_exec('stp-blade02', 'hostname'),
                                       api.ssh_pm2_logs('dev5', lines=42))
        self.assertEqual(results, ['hostname', '/home/stp/.nvm/versions/node/v18.20.8/bin/node /home/stp/.nvm/versions/node/v18.20.8/bin/pm2 logs xlapi --lines 42 --nostream'])
        self.assertEqual(set(await api.ssh_list_sessions()), {'dev5', 'stp-blade02'})
        self.blade.skip_until = 123
        await api.ssh_disconnect('dev5')
        self.assertEqual(self.blade.skip_until, 123)
        await api.ssh_connect('stp-blade02')
        self.assertEqual(self.open.call_count, 2)
        await api.ssh_disconnect('stp-blade02')
        self.assertEqual(self.blade.skip_until, 0)

    async def test_expiry(self):
        await api.ssh_connect('stp-blade02')
        self.blade.skip_until = 123
        self.blade.last_used -= s.idle_minutes * 60
        self.blade.expire()
        self.assertFalse(self.blade.connected())
        self.assertEqual(self.blade.grants, {})


class PipeTests(unittest.TestCase):
    def test_shared_login_and_private_grants(self):
        import subprocess
        import sys
        import time
        import secrets
        from pathlib import Path
        pipe = broker.PIPE + '-test-' + secrets.token_hex(8)
        prefix = f'import broker; broker.PIPE={pipe!r}\n'
        backend = prefix + '''
from unittest.mock import Mock
import pool
pool.Session.open = lambda self: setattr(self, 'client', Mock())
def execute(self, transport, command, sudo, timeout):
    if sudo:
        if self.skip_until:
            return 'skipped'
        self.confirm_sudo(command)
        return 'confirmed'
    return 'x' * 100000
pool.dialog = lambda *args: b'skip15'
pool.Session.execute = execute
broker.serve()
'''
        cwd = Path(__file__).parent
        cmd = [sys.executable, '-X', 'utf8', '-c']
        proc = subprocess.Popen(cmd + [backend], cwd=cwd, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            with patch.object(broker, 'PIPE', pipe):
                for _ in range(100):
                    try:
                        broker.win32pipe.WaitNamedPipe(pipe, 100)
                        break
                    except broker.pywintypes.error:
                        time.sleep(.05)
                else:
                    self.fail('test broker failed to start')
                args = {'host': 'stp-blade02', 'command': 'id'}
                broker.request('ssh_connect', args)
                self.assertEqual(broker.request('ssh_sudo', args), 'confirmed')
                self.assertEqual(broker.request('ssh_sudo', args), 'skipped')
                self.assertEqual(len(broker.request('ssh_exec', args)), 100000)
                subprocess.run(cmd + [prefix + '''
args = {'host': 'stp-blade02', 'command': 'id'}
assert broker.request('ssh_list_sessions', {}) == ['stp-blade02']
assert broker.request('ssh_sudo', args) == 'confirmed'
broker.request('ssh_disconnect', args)
'''], cwd=cwd, check=True, timeout=15)
                self.assertEqual(broker.request('ssh_list_sessions', {}), [])
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.prompt = self.enterContext(patch.object(s, 'dialog', return_value=b'test'))
        self.transport = Mock()
        self.login = s.Password(dict(user='u', hostname='test', port='22'), 'test')
        self.denied = s.paramiko.AuthenticationException('Authentication failed.')

    def test_third_success(self):
        self.transport.auth_password.side_effect = [self.denied, self.denied, []]
        self.login.authenticate(self.transport)
        self.assertEqual(self.prompt.call_count, 3)

    def test_three_rejections(self):
        self.transport.auth_password.side_effect = self.denied
        with self.assertRaisesRegex(s.paramiko.AuthenticationException, '3'):
            self.login.authenticate(self.transport)
        self.assertEqual(self.prompt.call_count, 3)

    def test_cancel_after_rejection(self):
        self.prompt.side_effect = [b'test', RuntimeError('cancel')]
        self.transport.auth_password.side_effect = self.denied
        with self.assertRaises(RuntimeError):
            self.login.authenticate(self.transport)
        self.transport.auth_password.assert_called_once()

    def test_timeout(self):
        self.transport.auth_password.side_effect = s.paramiko.AuthenticationException('Authentication timeout.')
        with self.assertRaises(s.paramiko.AuthenticationException):
            self.login.authenticate(self.transport)
        self.prompt.assert_called_once()
