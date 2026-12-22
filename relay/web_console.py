"""Private console behind Tailscale Serve. Only the host's own identity may drive it."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time
from urllib.parse import parse_qs

from .native_installation import default_storage
from . import chat_protection, console_demand, web_handoff, web_nodes, web_recovery
from .web_turns import Conversations, conversation, review

STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.css': ('app.css', 'text/css'),
          '/app.js': ('app.js', 'text/javascript'),
           '/media.js': ('media.js', 'text/javascript'),
          '/projects.js': ('projects.js', 'text/javascript'),
          '/move.js': ('move.js', 'text/javascript'),
          '/access.js': ('access.js', 'text/javascript'),
          '/files.js': ('files.js', 'text/javascript'),
          '/explorer.css': ('explorer.css', 'text/css'),
          '/sw.js': ('sw.js', 'text/javascript'),
          '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'),
          '/icon.svg': ('icon.svg', 'image/svg+xml')}
MAX_BODY = 12 * 1024 * 1024


def tailnet():
    info = web_nodes.status()
    node = info['Self']
    domain = node['DNSName'].rstrip('.')
    login = info.get('User', {}).get(str(node['UserID']), {}).get('LoginName')
    if info['BackendState'] != 'Running' or not login or node.get('Tags') or not domain.endswith('.ts.net'):
        raise ValueError('Sign in on an untagged Tailscale device with MagicDNS.')
    return domain, login


def encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode()


class Server(ThreadingHTTPServer):
    # Serve can forward the page's scripts and styles in parallel over separate
    # loopback connections. The Python 3.12 default backlog only holds five.
    request_queue_size = max(32, ThreadingHTTPServer.request_queue_size)

    def __init__(self, port, console, domain, login, nodes=()):
        self.console, self.domain, self.login = console, domain, login
        self.nodes = nodes
        self.origins = web_nodes.origins(nodes, domain)
        self.offers = {}
        self.next_check, self.checking, self.absent = 0, threading.Event(), {}
        self.next_status, self.recovery_errors = {}, set()
        self.token = secrets.token_urlsafe(32)
        self.streams = threading.BoundedSemaphore(32)
        super().__init__(('127.0.0.1', port), Handler)

    def service_actions(self):
        if self.nodes:
            web_recovery.tick(self)


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = 'tare'
    sys_version = ''

    def log_message(self, *args):
        pass  # Do not log conversation IDs or client data.

    def reply(self, status, body=b'', mime='application/json', *, headers=None):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        policy = "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        if self.path == '/sw.js':
            policy += "; connect-src 'self'"+''.join(' '+url+'/web-info' for url in getattr(self.server, 'origins', ()))
        self.send_header('Content-Security-Policy', policy)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if body is not None:
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def authorized(self, write):
        def only(name, value):
            return self.headers.get_all(name) == [value]
        return (only('Host', self.server.domain) and only('Tailscale-User-Login', self.server.login)
                and only('X-Forwarded-Proto', 'https')
                and (not write or (only('Origin', 'https://'+self.server.domain)
                    and only('X-Tare-Token', self.server.token) and only('Content-Type', 'application/json'))))

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, write):
        if not self.authorized(write):
            return self.reply(403)
        try:
            console = self.server.console
            path, _, query = self.path.partition('?')
            if write:
                if path != '/action':
                    return self.reply(404)
                lengths = self.headers.get_all('Content-Length') or []
                if len(lengths) != 1 or 'Transfer-Encoding' in self.headers:
                    return self.reply(400)
                size = int(lengths[0])
                if not 0 < size <= MAX_BODY:
                    return self.reply(413)
                data = json.loads(self.rfile.read(size).decode('utf-8'))
                if data['action'] in web_handoff.ACTIONS:
                    return self.reply(200, encode(web_handoff.action(self.server, data)))
                if data['action'] in web_recovery.ACTIONS:
                    return self.reply(200, encode(web_recovery.action(self.server, data)))
                if data['action'] in ('folders', 'open-project', 'mkdir', 'favorite'):
                    return self.reply(200, encode(console.picker.action(data)))
                root = console.root(data['project'])
                if data['action'] in ('tree', 'changes', 'diff', 'preview'):
                    from .web_files import view
                    value = view(root, data)
                elif data['action'] in ('send', 'resume'):
                    value = console.start(root, data)
                elif data['action'] in ('answer', 'stop'):
                    value = console.control(root, data)
                else:
                    return self.reply(400)
            elif path in STATIC:
                file, mime = STATIC[path]
                return self.reply(200, (Path(__file__).parent/'web'/file).read_bytes(), mime)
            elif path == '/bootstrap':
                value = dict(console.catalog(), host=self.server.domain.split('.')[0], token=self.server.token)
            elif path == '/recovery-token':
                value = dict(token=self.server.token)
            elif path == '/web-info':
                origin = self.headers.get('Origin')
                cors = {'Access-Control-Allow-Origin': origin, 'Vary': 'Origin'} if (
                    origin in getattr(self.server, 'origins', ()) and self.headers.get_all('Origin') == [origin]) else {}
                return self.reply(200, encode(web_nodes.IDENTITY), headers=cors)
            elif path == '/nodes':
                value = web_nodes.directory(self.server.nodes, self.server.domain)
            elif path == '/recoveries':
                value = web_recovery.copies(self.server)
            elif path == '/media':
                from .web_media import serve
                params = parse_qs(query, max_num_fields=2, strict_parsing=True)
                return serve(self, console.root(params['project'][0]), params['path'][0])
            elif path in ('/list', '/chat', '/events', '/review'):
                params = parse_qs(query, max_num_fields=2, strict_parsing=True)
                root = console.root(params['project'][0])
                if path == '/events':
                    watch = None
                    if 'id' in params:
                        identity = params['id'][0]
                        conversation(root, identity)  # Bind the watch to an assistant chat in this project.
                        watch = console_demand.path(identity)
                    return self.events(root, watch)
                if path == '/list':
                    value = console.listing(root)
                elif path == '/chat':
                    value = console.view(root, params['id'][0])
                else:
                    value = review(root, params['id'][0])
            else:
                return self.reply(404)
            self.reply(200, encode(value))
        except (ConnectionError, TimeoutError):
            return
        except ValueError as error:
            self.reply(409, encode({'error': str(error)[:300]}))
        except (KeyError, TypeError, AttributeError, RecursionError, IndexError):
            self.reply(400)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.reply(409, encode({'error': 'Unavailable. Check the saved conversation in the terminal.'}))

    def events(self, root, watch=None):
        if not self.server.streams.acquire(blocking=False):
            return self.reply(503)
        try:
            self.reply(200, None, 'text/event-stream')
            previous = None
            checkpoint = None
            policy = chat_protection.record('owners', watch.parent.name) if watch else None
            for tick in range(600):
                if watch is not None:
                    # F1 replaces the checkpoint atomically. Avoid reading history on idle ticks.
                    info = watch.stat(follow_symlinks=False)
                    stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
                    if policy.exists():
                        stamp += (policy.stat(follow_symlinks=False).st_mtime_ns,)
                    if checkpoint is not None and checkpoint != stamp:
                        self.wfile.write(b'event: checkpoint\ndata: {}\n\n')
                    checkpoint = stamp
                value = encode(self.server.console.live(root))
                if value != previous:
                    self.wfile.write(b'data: '+value+b'\n\n')
                    previous = value
                elif tick % 20 == 0:
                    self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
                time.sleep(.5)
        except Exception:
            return  # The browser reconnects to a fresh snapshot, never to another invocation.
        finally:
            self.server.streams.release()


def main(argv=None):
    parser = argparse.ArgumentParser(prog='tare web', description=__doc__)
    parser.add_argument('--project', action='append', required=True, type=Path,
                        help='Local workspace to open. Repeat for each allowed workspace.')
    parser.add_argument('--workspace', action='append', type=Path, default=[],
                        help='Allow browsing, opening and creating project folders below this directory.')
    parser.add_argument('--port', default=8791, type=int, help='Loopback port for Tailscale Serve.')
    parser.add_argument('--https-port', default=443, type=int, choices=(443, 8443),
                        help='Destination port on the Tailscale HTTPS origin.')
    parser.add_argument('--node', action='append', default=[], metavar='MACHINE[:8443]',
                        help='Offer a same-user web host by its short MagicDNS name. Repeat for each machine.')
    args = parser.parse_args(argv)
    os.environ['TARE_STORAGE_ROOT'] = str(default_storage().resolve())
    domain, login = tailnet()
    domain = web_nodes.authority(domain, args.https_port)
    for name in args.node:
        web_nodes.endpoint(name)
    console = Conversations(args.project, args.workspace)
    with Server(args.port, console, domain, login, args.node) as server:
        print(f'For https://{domain}/ use tailscale serve --bg --https={args.https_port} http://127.0.0.1:{server.server_port}',
              flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            for turn in list(console.active.values()):
                turn.cancel.set()
    return 0
