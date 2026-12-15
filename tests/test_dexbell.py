import base64
import hashlib
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'bin' / 'dexbell'
FIRST = '11111111-1111-4111-8111-111111111111'
SECOND = '22222222-2222-4222-8222-222222222222'
THIRD = '33333333-3333-4333-8333-333333333333'
CREATED = '44444444-4444-4444-8444-444444444444'
# Fixed by RFC 6455, independent of the thread IDs above.
WS_GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def read_frame(conn, buf):
    def need(n):
        nonlocal buf
        while len(buf) < n:
            chunk = conn.recv(65536)
            if not chunk:
                raise ConnectionError
            buf += chunk
        data, buf = buf[:n], buf[n:]
        return data

    b1, b2 = need(2)
    n = b2 & 0x7f
    if n == 126:
        n = struct.unpack('!H', need(2))[0]
    elif n == 127:
        n = struct.unpack('!Q', need(8))[0]
    mask = need(4)
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(need(n)))
    return b1 & 0x0f, data.decode(), buf


def send_frame(conn, text):
    data = text.encode()
    n = len(data)
    if n < 126:
        head = struct.pack('!BB', 0x81, n)
    elif n < 1 << 16:
        head = struct.pack('!BBH', 0x81, 126, n)
    else:
        head = struct.pack('!BBQ', 0x81, 127, n)
    conn.sendall(head + data)


class FakeAppServer:
    """Answers the handful of app-server methods DexBell uses."""

    def __init__(self, codex_home, threads=(), projects=(), loaded=()):
        self.calls = []
        self.threads = {t['id']: dict(t) for t in threads}
        self.projects = list(projects)
        self.loaded = set(loaded)
        self.unloading = {}
        self.queued = {}
        self.turns = {}
        self.errors = {}
        self.emit_completion = True
        self.ask_approval = False
        self.approval_reply = None
        self.outcome = {
            'status': 'completed', 'durationMs': 2000,
            'startedAt': 946684800, 'completedAt': 946684802,
            'items': [{'type': 'agentMessage', 'phase': 'final_answer', 'text': 'ok'}],
        }
        path = Path(codex_home) / 'app-server-control' / 'app-server-control.sock'
        path.parent.mkdir(parents=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.listener.bind(str(path))
            self.listener.listen()
            self.listener.settimeout(0.1)
        except OSError:
            self.listener.close()
            raise
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.listener.close()

    def methods(self):
        return [m for m, _ in self.calls]

    def params(self, method):
        return [p for m, p in self.calls if m == method]

    def serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = conn.recv(4096)
            if not chunk:
                conn.close()
                return
            head += chunk
        head, buf = head.split(b'\r\n\r\n', 1)
        key = re.search(rb'Sec-WebSocket-Key: (\S+)', head).group(1)
        accept = base64.b64encode(hashlib.sha1(key + WS_GUID).digest())
        conn.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                     b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
        try:
            while True:
                opcode, text, buf = read_frame(conn, buf)
                if opcode != 1:
                    continue
                msg = json.loads(text)
                if 'id' not in msg:
                    continue
                method, params = msg['method'], msg.get('params') or {}
                self.calls.append((method, params))
                if method in self.errors:
                    error = {'code': -32000, 'message': self.errors[method]}
                    send_frame(conn, json.dumps({'id': msg['id'], 'error': error}))
                    continue
                result, notes = self.dispatch(method, params)
                send_frame(conn, json.dumps({'id': msg['id'], 'result': result}))
                if method == 'turn/start' and self.ask_approval:
                    send_frame(conn, json.dumps({
                        'id': 'approval', 'method': 'item/commandExecution/requestApproval',
                        'params': {'threadId': params['threadId'], 'turnId': 'turn-1'}}))
                    _, reply, buf = read_frame(conn, buf)
                    self.approval_reply = json.loads(reply)
                for note in notes:
                    send_frame(conn, json.dumps(note))
        except (ConnectionError, OSError):
            conn.close()

    def dispatch(self, method, p):
        if method == 'initialize':
            return {'userAgent': 'fake'}, [{'method': 'remoteControl/status/changed',
                                            'params': {}}]
        if method == 'thread/list':
            rows = sorted(self.threads.values(), key=lambda t: -t['updatedAt'])
            return {'data': rows, 'nextCursor': None}, []
        if method == 'thread/read':
            return {'thread': self.threads[p['threadId']]}, []
        if method == 'thread/resume':
            self.loaded.add(p['threadId'])
            return {'thread': self.threads[p['threadId']]}, []
        if method == 'thread/turns/list':
            return {'data': self.turns.get(p['threadId'], [])[:p['limit']]}, []
        if method == 'thread/loaded/list':
            for tid in list(self.unloading):
                self.unloading[tid] -= 1
                if self.unloading[tid] < 0:
                    self.loaded.discard(tid)
                    del self.unloading[tid]
            return {'data': sorted(self.loaded), 'nextCursor': None}, []
        if method == 'thread/queue/add':
            queued = {'id': 'queued-1', 'input': p['input'],
                      'clientUserMessageId': p['clientUserMessageId']}
            self.queued.setdefault(p['threadId'], []).append(queued)
            return {'queuedSubmission': queued}, []
        if method == 'thread/queue/list':
            return {'data': self.queued.get(p['threadId'], [])}, []
        if method == 'project/list':
            return {'data': self.projects, 'nextCursor': None}, []
        if method == 'thread/start':
            tid = CREATED
            self.threads[tid] = {'id': tid, 'name': None, 'cwd': p['cwd'],
                                 'updatedAt': 946684800, 'originator': 'codex-tui'}
            self.loaded.add(tid)
            return {'thread': self.threads[tid]}, []
        if method == 'thread/name/set':
            self.threads[p['threadId']]['name'] = p['name']
            return {}, []
        if method == 'turn/start':
            turn = {'id': 'turn-1', 'status': 'inProgress', 'items': []}
            if self.outcome is None:
                self.turns[p['threadId']] = [turn]
                return {'turn': turn}, []
            ended = {**turn, **self.outcome}
            self.turns[p['threadId']] = [ended]
            if not self.emit_completion:
                return {'turn': turn}, []
            done = {'method': 'turn/completed', 'params': {
                'threadId': p['threadId'], 'turn': ended}}
            delta = {'method': 'item/agentMessage/delta', 'params': {'delta': 'ok'}}
            return {'turn': turn}, [delta, done]
        if method == 'thread/unsubscribe':
            self.unloading[p['threadId']] = 1
            return {'status': 'unsubscribed'}, []
        raise AssertionError(f'unexpected method {method}')


def thread(tid, name, cwd, updated):
    return {'id': tid, 'name': name, 'cwd': cwd, 'updatedAt': updated,
            'originator': 'Codex Desktop', 'gitInfo': {'branch': None},
            'preview': 'x' * 70000}


def turn_event(kind, turn, root=None, **fields):
    return json.dumps({'timestamp': '2000-01-01T00:00:00.000Z', 'type': 'event_msg',
                       'payload': {'type': kind, 'turn_id': turn,
                                   'root_turn_id': root or turn, **fields}}) + '\n'


class DexBellTest(unittest.TestCase):
    def setUp(self):
        # Keep the Unix socket path short even when the checkout path is long.
        directory = tempfile.TemporaryDirectory(prefix='dexbell-', dir='/tmp')
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        self.home = self.tmp / 'c'
        self.home.mkdir()
        self.open_log = self.tmp / 'opened.txt'
        opener = self.tmp / 'opener.py'
        opener.write_text(
            'import sys\n'
            'with open(sys.argv[1], "a") as log:\n'
            '    log.write(sys.argv[-1] + "\\n")\n'
            'sys.exit(int(sys.argv[2]) if len(sys.argv) > 3 else 0)\n')
        self.env = {
            'PATH': os.environ['PATH'], 'HOME': str(self.tmp), 'TMPDIR': str(self.tmp),
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CEILING_DIRECTORIES': str(self.tmp),
            'PYTHONUTF8': '1', 'TZ': 'UTC', 'CODEX_HOME': str(self.home),
            'DEXBELL_OPEN': shlex.join([sys.executable, '-B', str(opener), str(self.open_log)]),
            'DEXBELL_POLL_SECONDS': '0.01',
        }

    def start(self, **kwargs):
        server = FakeAppServer(self.home, **kwargs)
        self.addCleanup(server.close)
        return server

    def existing_thread(self):
        return self.start(threads=[thread(FIRST, 'weather-chart', str(self.tmp), 100)])

    def assert_no_handoff(self, server):
        self.assertNotIn('thread/queue/add', server.methods())
        self.assertNotIn('thread/unsubscribe', server.methods())
        self.assertEqual([], self.opened())

    def run_cli(self, *args, check=True, stdin=None):
        result = subprocess.run([sys.executable, '-B', str(CLI), *args],
                                capture_output=True, text=True, env=self.env,
                                cwd=self.tmp, input=stdin, timeout=10)
        if check and result.returncode != 0:
            self.fail(f'dexbell {args} failed: {result.stderr}')
        return result

    def opened(self):
        return self.open_log.read_text().split() if self.open_log.exists() else []

    def git(self, cwd, *args, stdin=None):
        return subprocess.run(['git', *args], check=True, cwd=cwd, env=self.env,
                              capture_output=True, text=True, input=stdin).stdout.strip()

    def make_repo(self):
        repo = self.tmp / 'sample'
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        # A fixed empty snapshot for worktree tests, isolated from the user's Git.
        tree = self.git(repo, 'hash-object', '-w', '-t', 'tree', '--stdin', stdin='')
        author = 'Fixture <fixture@example.invalid> 946684800 +0000'
        snapshot = f'tree {tree}\nauthor {author}\ncommitter {author}\n\nsample\n'
        head = self.git(repo, 'hash-object', '-w', '-t', 'commit', '--stdin', stdin=snapshot)
        self.git(repo, 'update-ref', 'refs/heads/main', head)
        return repo

    def test_list_by_cwd_includes_worktrees_of_the_repo(self):
        repo = self.make_repo()
        linked = self.tmp / 'wt' / 'sample'
        self.git(repo, 'worktree', 'add', '-q', '--detach', str(linked))
        self.start(threads=[
            thread(FIRST, '整理气象图例', str(repo), 300),
            thread(SECOND, 'chart colors', str(linked), 200),
            thread(THIRD, 'garden notes', str(self.tmp), 100),
        ])

        rows = json.loads(self.run_cli('list', '--cwd', str(repo), '--json').stdout)
        table = self.run_cli('list').stdout

        self.assertEqual(['整理气象图例', 'chart colors'], [r['name'] for r in rows])
        self.assertEqual('desktop', rows[0]['via'])
        self.assertNotIn('preview', rows[0])
        self.assertIn(f'{THIRD[:13]}  ', table)
        self.assertIn('garden notes', table)

    def test_show_excludes_previews_queued_input_and_private_tool_output(self):
        server = self.existing_thread()
        preview = 'DEXBELL_TEST_HIDDEN_PREVIEW'
        queued_input = 'DEXBELL_TEST_HIDDEN_QUEUE_INPUT'
        command_output = 'DEXBELL_TEST_HIDDEN_COMMAND_OUTPUT'
        server.threads[FIRST]['preview'] = preview
        server.queued[FIRST] = [{'input': [{'type': 'text', 'text': queued_input}]}]
        server.turns[FIRST] = [{
            'id': 'demo-turn', 'status': 'completed', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': '天气如何？'}]},
                {'type': 'commandExecution', 'command': 'echo demo', 'exitCode': 0,
                 'aggregatedOutput': command_output},
                {'type': 'agentMessage', 'text': 'Sunny.'},
            ],
        }]
        plain = self.run_cli('show', FIRST, '--turns', '1')
        full = self.run_cli('show', FIRST, '--full')
        plain_json = self.run_cli('show', FIRST, '--json')
        full_json = self.run_cli('show', FIRST, '--full', '--json')
        for result in (plain, full, plain_json, full_json):
            for marker in (preview, queued_input, command_output):
                with self.subTest(args=result.args, marker=marker):
                    self.assertNotIn(marker, result.stdout)
                    self.assertNotIn(marker, result.stderr)
            self.assertIn('天气如何？', result.stdout)
            self.assertIn('Sunny.', result.stdout)
        self.assertNotIn('echo demo', plain.stdout)
        self.assertIn('echo demo', full.stdout)
        for result in (plain_json, full_json):
            data = json.loads(result.stdout)
            self.assertEqual(str(self.tmp), data['thread']['cwd'])
            self.assertNotIn('preview', data['thread'])
            self.assertEqual(1, data['queued'])
            self.assertEqual(['userMessage', 'agentMessage'],
                             [item['type'] for item in data['turns'][0]['items']])
        self.assertEqual({'threadId': FIRST, 'limit': 1, 'itemsView': 'summary'},
                         server.params('thread/turns/list')[0])
        self.assert_no_handoff(server)

    def test_send_queues_the_message_and_wakes_the_app(self):
        tid = FIRST
        server = self.start(threads=[thread(tid, 'weather-chart', str(self.tmp), 100)])
        brief = '请把图例改为「晴天」和「多云」。' * 20

        result = self.run_cli('send', 'weather-chart', '--message-file', '-', stdin=brief)

        added = server.params('thread/queue/add')
        info = server.params('initialize')[0]['clientInfo']
        self.assertEqual(('dexbell', 'DexBell'), (info['name'], info['title']))
        self.assertEqual(tid, added[0]['threadId'])
        self.assertEqual([{'type': 'text', 'text': brief}], added[0]['input'])
        self.assertEqual([f'codex://threads/wake/{tid}'], self.opened())
        self.assertIn('queued for weather-chart', result.stdout)

    def test_send_does_not_wake_the_app_when_the_daemon_holds_the_thread(self):
        tid = FIRST
        server = self.start(threads=[thread(tid, 'draft', str(self.tmp), 100)], loaded=[tid])

        result = self.run_cli('send', tid[:8], '--message', 'continue')

        self.assertEqual(1, len(server.params('thread/queue/add')))
        self.assertEqual([], self.opened())
        self.assertIn('runs there', result.stderr)

    def test_ambiguous_name_lists_the_candidates(self):
        self.start(threads=[
            thread(FIRST, 'red probe', str(self.tmp), 200),
            thread(SECOND, 'blue probe', str(self.tmp), 100),
        ])

        result = self.run_cli('send', 'probe', '--message', 'x', check=False)

        self.assertEqual(1, result.returncode)
        self.assertIn(FIRST[:13], result.stderr)
        self.assertIn(SECOND[:13], result.stderr)
        self.assertEqual([], self.opened())

    def test_new_in_a_worktree_seeds_settings_then_hands_the_thread_to_the_app(self):
        repo = self.make_repo()
        head = self.git(repo, 'rev-parse', 'HEAD')
        server = self.start(projects=[
            {'id': 'demo-project', 'name': 'sample', 'roots': [{'path': str(repo)}]}])

        result = self.run_cli('new', '--cwd', str(repo), '--worktree', '--name', 'weather-chart',
                              '--effort', 'max', '--message', 'brief', '--json')

        out = json.loads(result.stdout)
        path = Path(out['worktree']['path'])
        self.assertEqual(self.home / 'worktrees', path.parent.parent)
        self.assertRegex(path.parent.name, r'^[0-9a-f]{4}$')
        self.assertEqual('sample', path.name)
        self.assertEqual(head, self.git(path, 'rev-parse', 'HEAD'))
        self.assertEqual('HEAD', self.git(path, 'rev-parse', '--abbrev-ref', 'HEAD'))
        owner = json.loads((Path(self.git(path, 'rev-parse', '--absolute-git-dir'))
                            / 'codex-thread.json').read_text())
        self.assertEqual({'version': 1, 'ownerThreadId': out['id']}, owner)

        start = server.params('thread/start')[0]
        self.assertEqual(str(path), start['cwd'])
        self.assertEqual(':workspace', start['permissions'])
        self.assertEqual('demo-project', start['projectId'])
        seed = server.params('turn/start')[0]
        self.assertEqual('max', seed['effort'])
        self.assertEqual(':workspace', seed['permissions'])
        self.assertTrue(seed['input'][0]['text'].isascii())
        self.assertIn('DexBell', seed['input'][0]['text'])
        self.assertIn('"ok"', seed['input'][0]['text'])
        self.assertEqual('weather-chart', server.threads[out['id']]['name'])

        methods = server.methods()
        queued_at = methods.index('thread/queue/add')
        self.assertLess(methods.index('turn/start'), methods.index('thread/unsubscribe'))
        self.assertLess(methods.index('thread/unsubscribe'), queued_at)
        self.assertNotIn(out['id'], server.loaded)
        self.assertEqual('brief', server.params('thread/queue/add')[0]['input'][0]['text'])
        self.assertEqual([f'codex://threads/wake/{out["id"]}'], self.opened())

    def test_new_with_branch_and_no_seed_or_wake(self):
        repo = self.make_repo()
        (repo / 'docs').mkdir()
        server = self.start()

        result = self.run_cli('new', '--cwd', str(repo / 'docs'), '--worktree',
                              '--branch', 'demo/legend', '--name', 'n', '--message', 'm',
                              '--no-seed', '--no-wake', '--json')

        out = json.loads(result.stdout)
        path = Path(out['worktree']['path'])
        self.assertEqual('demo/legend', self.git(path, 'branch', '--show-current'))
        self.assertEqual(str(path / 'docs'), server.params('thread/start')[0]['cwd'])
        self.assertNotIn('projectId', server.params('thread/start')[0])
        self.assertNotIn('turn/start', server.methods())
        self.assertEqual([], self.opened())
        self.assertIn('dexbell open', result.stderr)

    def test_new_without_worktree_rejects_base(self):
        self.start()
        result = self.run_cli('new', '--cwd', str(self.tmp), '--name', 'n', '--message', 'm',
                              '--base', 'main', check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn('need --worktree', result.stderr)

    def test_new_headless_wait_runs_only_the_requested_read_only_turn(self):
        (self.home / 'config.toml').write_text('model_reasoning_effort = "medium"\n')
        server = self.start()
        server.outcome['items'] = [
            {'type': 'agentMessage', 'phase': 'commentary', 'text': 'Checking'},
            {'type': 'agentMessage', 'phase': 'final_answer', 'text': ' 图例齐全。 '},
            {'type': 'agentMessage', 'phase': 'commentary', 'text': 'Extra note'},
        ]
        result = self.run_cli('new', '--cwd', '.', '--name', 'review', '--read-only',
                              '--model', 'demo-model', '--message', 'Check the legend',
                              '--headless', '--wait', '--timeout', '0', '--json')
        out = json.loads(result.stdout)
        self.assertEqual(CREATED, out['id'])
        self.assertTrue(out['headless'])
        self.assertIsNone(out['queuedId'])
        self.assertFalse(out['woke'])
        self.assertEqual('turn-1', out['turnId'])
        self.assertEqual('completed', out['turn']['status'])
        self.assertEqual('图例齐全。', out['turn']['lastAgentMessage'])
        self.assertEqual(2000, out['turn']['durationMs'])
        self.assertEqual([{'cwd': str(self.tmp), 'permissions': ':read-only',
                           'model': 'demo-model'}], server.params('thread/start'))
        self.assertEqual([{'threadId': CREATED, 'permissions': ':read-only',
                           'model': 'demo-model', 'effort': 'medium',
                           'input': [{'type': 'text', 'text': 'Check the legend'}]}],
                         server.params('turn/start'))
        self.assertNotIn('thread/loaded/list', server.methods())
        self.assert_no_handoff(server)

    def test_send_headless_wait_inherits_settings_and_declines_approvals(self):
        server = self.existing_thread()
        server.threads[FIRST]['permissions'] = ':read-only'
        server.ask_approval = True
        server.outcome['items'] = [
            {'type': 'agentMessage', 'text': 'Earlier message'},
            {'type': 'agentMessage', 'text': 'Ready ✓'},
        ]
        result = self.run_cli('send', 'weather-chart', '--message', 'Review',
                              '--headless', '--wait')
        self.assertIn('« Ready ✓', result.stdout)
        self.assertNotIn('Earlier message', result.stdout)
        self.assertEqual([{'threadId': FIRST, 'excludeTurns': True}],
                         server.params('thread/resume'))
        self.assertEqual([{'threadId': FIRST, 'input': [{'type': 'text', 'text': 'Review'}]}],
                         server.params('turn/start'))
        self.assertEqual('approval', server.approval_reply['id'])
        self.assertEqual(-32601, server.approval_reply['error']['code'])
        self.assertNotIn('result', server.approval_reply)
        self.assert_no_handoff(server)

    def test_send_headless_refuses_busy_queued_and_locked_threads(self):
        server = self.existing_thread()

        def refused(reason):
            result = self.run_cli('send', FIRST, '--message', 'Review',
                                  '--headless', '--wait', check=False)
            self.assertEqual(1, result.returncode)
            self.assertIn(reason, result.stderr)
            self.assertNotIn('turn/start', server.methods())
            self.assert_no_handoff(server)

        server.threads[FIRST]['status'] = {'type': 'active'}
        refused(f'dexbell wait {FIRST}')
        server.threads[FIRST]['status'] = {'type': 'idle'}
        server.queued[FIRST] = [{'id': 'pending'}]
        refused('messages queued')
        self.assertNotIn('thread/resume', server.methods())
        server.queued[FIRST] = []
        server.errors['thread/resume'] = 'another process has an active writer'
        refused('writer lock')
        self.assertEqual(1, len(server.params('thread/resume')))

    def test_headless_wait_reports_a_failed_turn(self):
        server = self.existing_thread()
        server.outcome.update(status='failed', error={'message': 'Demo failure'}, items=[])
        result = self.run_cli('send', FIRST, '--headless', '--wait', '--message', 'Review',
                              '--json')
        # The wait finished successfully. The turn itself failed.
        out = json.loads(result.stdout)
        self.assertEqual(FIRST, out['thread']['id'])
        self.assertEqual('failed', out['turn']['status'])
        self.assertEqual('Demo failure', out['turn']['error']['message'])
        self.assertIsNone(out['turn']['lastAgentMessage'])
        self.assert_no_handoff(server)

    def test_new_stops_before_queueing_if_the_seed_fails(self):
        server = self.start()
        server.outcome.update(status='failed', error={'message': 'Demo failure'}, items=[])
        result = self.run_cli('new', '--cwd', '.', '--name', 'demo', '--message', 'Review',
                              check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn('seed turn ended as failed', result.stderr)
        self.assertIn(CREATED, result.stderr)
        self.assert_no_handoff(server)

    def test_headless_timeout_on_a_silent_socket_does_not_resubmit(self):
        server = self.start()
        server.outcome = None
        result = self.run_cli('new', '--cwd', '.', '--name', 'demo', '--message', 'Review',
                              '--headless', '--wait', '--timeout', '0.1', '--json', check=False)
        self.assertEqual(2, result.returncode)
        out = json.loads(result.stdout)
        self.assertEqual(CREATED, out['id'])
        self.assertEqual('turn-1', out['turnId'])
        self.assertIsNone(out['turn'])
        self.assertEqual(1, len(server.params('turn/start')))
        self.assert_no_handoff(server)

    def test_headless_wait_recovers_a_missing_completion_by_reading_turns(self):
        server = self.existing_thread()
        server.emit_completion = False
        server.outcome['items'] = [{'type': 'agentMessage', 'text': 'Found the reply'}]
        result = self.run_cli('send', FIRST, '--message', 'Review', '--headless', '--wait',
                              '--timeout', '0.4')
        self.assertIn('« Found the reply', result.stdout)
        self.assertEqual(FIRST, server.params('thread/turns/list')[0]['threadId'])
        self.assertEqual(1, len(server.params('turn/start')))
        self.assert_no_handoff(server)

    def test_headless_wait_failure_points_to_the_running_thread(self):
        server = self.existing_thread()
        server.outcome = None
        server.errors['thread/turns/list'] = 'Status unavailable'
        result = self.run_cli('send', FIRST, '--message', 'Review', '--headless', '--wait',
                              '--timeout', '0.4', '--json', check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn('Status unavailable', result.stderr)
        self.assertIn(f'dexbell wait {FIRST}', result.stderr)
        self.assertEqual(1, len(server.params('turn/start')))
        self.assert_no_handoff(server)

    def assert_wake_failure(self, result, server, tid):
        self.assertEqual(1, result.returncode)
        self.assertIn('already queued', result.stderr)
        self.assertIn('wake failed', result.stderr)
        self.assertIn('Do not resend', result.stderr)
        self.assertIn(f'dexbell open {tid}', result.stderr)
        self.assertEqual(1, len(server.params('thread/queue/add')))
        self.assertEqual('queued-1', server.queued[tid][0]['id'])

    def test_send_keeps_queue_receipt_if_wake_fails_and_open_is_safe(self):
        server = self.existing_thread()
        opener = self.env['DEXBELL_OPEN']
        self.env['DEXBELL_OPEN'] = f'{opener} 1'
        result = self.run_cli('send', 'weather-chart', '--message', 'Review', '--json',
                              check=False)
        self.assert_wake_failure(result, server, FIRST)
        data = json.loads(result.stdout)
        self.assertEqual(FIRST, data['thread']['id'])
        self.assertEqual('queued-1', data['queuedId'])
        self.assertFalse(data['woke'])
        self.assertEqual([f'codex://threads/wake/{FIRST}'], self.opened())

        self.env['DEXBELL_OPEN'] = opener
        self.run_cli('open', FIRST)
        self.assertEqual([f'codex://threads/wake/{FIRST}', f'codex://threads/{FIRST}'],
                         self.opened())
        self.assertEqual(1, len(server.params('thread/queue/add')))
        self.assertNotIn('turn/start', server.methods())

    def test_new_reports_queued_thread_if_opener_is_missing(self):
        server = self.start()
        self.env['DEXBELL_OPEN'] = shlex.quote(str(self.tmp / 'missing-opener'))
        result = self.run_cli('new', '--cwd', '.', '--name', 'demo', '--message', 'Review',
                              check=False)
        self.assert_wake_failure(result, server, CREATED)
        self.assertIn(CREATED, result.stdout)
        self.assertIn('queued', result.stdout)
        self.assertNotIn('woke the app', result.stdout)
        self.assertEqual(1, len(server.params('thread/start')))
        self.assertEqual(1, len(server.params('turn/start')))

    def test_queue_rejection_never_wakes_or_claims_delivery(self):
        server = self.existing_thread()
        server.errors['thread/queue/add'] = 'Queue unavailable'
        result = self.run_cli('send', FIRST, '--message', 'Review', check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn('Queue unavailable', result.stderr)
        self.assertNotIn('already queued', result.stderr)
        self.assertEqual(1, len(server.params('thread/queue/add')))
        self.assertEqual([], self.opened())

    def test_invalid_messages_and_modes_fail_before_connecting(self):
        server = self.start()
        new = ('new', '--cwd', '.', '--name', 'demo', '--message', 'Review')
        send = ('send', FIRST, '--message', 'Review')
        cases = [
            (('send', FIRST), 'exactly one'),
            ((*send, '--message-file', '-'), 'exactly one'),
            (('send', FIRST, '--message', '   '), 'empty'),
            ((*send, '--wait'), '--wait needs --headless'),
            ((*new, '--timeout', '1'), '--timeout needs'),
            ((*send, '--headless', '--no-wake'), 'do not apply'),
            ((*new, '--headless', '--no-seed'), 'do not apply'),
            ((*new, '--branch', 'demo'), 'need --worktree'),
            (('new', '--cwd', '.', '--name', '  ', '--message', 'Review'), 'empty'),
        ]
        for args, reason in cases:
            with self.subTest(args=args):
                result = self.run_cli(*args, check=False)
                self.assertEqual(1, result.returncode)
                self.assertIn(reason, result.stderr)
        self.assertEqual([], server.calls)
        self.assertEqual([], self.opened())

    def test_invalid_numeric_arguments_are_usage_errors(self):
        server = self.start()
        for args in [('wait', FIRST, '--timeout', '-1'), ('wait', FIRST, '--timeout', 'nan'),
                     ('send', FIRST, '--headless', '--wait', '--timeout', 'inf'),
                     ('list', '--limit', '0'), ('show', FIRST, '--turns', '-1')]:
            with self.subTest(args=args):
                result = self.run_cli(*args, check=False)
                self.assertEqual(2, result.returncode)
                self.assertIn('usage:', result.stderr)
        self.assertEqual([], server.calls)

    def wait_setup(self, *events, queued=0):
        tid = FIRST
        rollout = self.tmp / 'rollout.jsonl'
        rollout.write_text(''.join(events))
        server = self.start(threads=[{**thread(tid, 'chart-notes', str(self.tmp), 100),
                                      'path': str(rollout)}])
        server.queued[tid] = [{'id': f'q{n}'} for n in range(queued)]
        return tid, rollout, server

    def start_wait(self, *args):
        return subprocess.Popen([sys.executable, '-B', str(CLI), 'wait', *args],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.env, cwd=self.tmp)

    def append(self, path, *events):
        with open(path, 'a') as f:
            f.write(''.join(events))

    def test_wait_returns_when_the_running_turn_ends_not_a_sub_agent_turn(self):
        tid, rollout, _ = self.wait_setup(
            turn_event('task_complete', 'seed', last_agent_message='ok'),
            turn_event('task_started', 'brief'),
            turn_event('task_started', 'helper', root='brief'))
        proc = self.start_wait('chart-notes')
        try:
            self.append(rollout, turn_event('task_complete', 'helper', root='brief'))
            with self.assertRaises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.5)
            self.append(rollout, turn_event(
                'task_complete', 'brief', duration_ms=604000, completed_at=946685404,
                last_agent_message='图例已更新'))
            out, err = proc.communicate(timeout=10)
        finally:
            proc.kill()

        self.assertEqual(0, proc.returncode, err)
        self.assertIn(f'chart-notes ({tid}) is idle', out)
        self.assertIn('last turn completed at 01-01 00:10 after 10m04s', out)
        self.assertIn('« 图例已更新', out)
        self.assertEqual('', err)

    def test_wait_holds_until_the_queued_message_has_run(self):
        tid, rollout, server = self.wait_setup(queued=1)
        proc = self.start_wait(tid, '--json')
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.5)
            server.queued[tid] = []
            self.append(rollout, turn_event('task_started', 'brief'))
            self.append(rollout, turn_event('turn_aborted', 'brief', reason='interrupted'))
            out, err = proc.communicate(timeout=10)
        finally:
            proc.kill()

        result = json.loads(out)
        self.assertEqual(0, proc.returncode, err)
        self.assertTrue(result['idle'])
        self.assertEqual(1, result['ended'])
        self.assertEqual('interrupted', result['lastTurn']['status'])

    def test_wait_on_an_idle_thread_returns_its_last_turn(self):
        self.wait_setup(turn_event('task_complete', 'brief', last_agent_message='done'))
        result = self.run_cli('wait', 'chart-notes')
        self.assertIn('« done', result.stdout)
        self.assertIn('nothing was running or queued', result.stderr)

    def test_wait_gives_up_after_the_timeout(self):
        self.wait_setup(turn_event('task_started', 'brief'))
        result = self.run_cli('wait', 'chart-notes', '--timeout', '0.2', check=False)
        self.assertEqual(2, result.returncode)
        self.assertIn('still busy after 0.2s', result.stdout)


if __name__ == '__main__':
    unittest.main()
