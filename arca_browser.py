"""Read Arca pages in a separate, interactive Chromium browser session."""
import ctypes
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

import websocket


class BrowserClosed(Exception):
    pass


class ChannelError(Exception):
    pass


# Only launch browsers that accept a separate profile and expose a DevTools port.
BROWSERS = {
    'msedge.exe': 'Microsoft/Edge/Application',
    'chrome.exe': 'Google/Chrome/Application',
    'whale.exe': 'Naver/Naver Whale/Application',
    'brave.exe': 'BraveSoftware/Brave-Browser/Application',
    'vivaldi.exe': 'Vivaldi/Application',
}


def default_browser():
    if os.name != 'nt':
        return None
    # Ask the shell for the HTTPS executable, without parsing a registry command.
    buf = ctypes.create_unicode_buffer(32768)
    size = ctypes.c_uint(len(buf))
    try:
        result = ctypes.windll.shlwapi.AssocQueryStringW(
            0x1000, 2, 'https', 'open', buf, ctypes.byref(size))
    except OSError:
        return None
    if result == 0:
        return Path(buf.value)
    return None


def browser_path():
    default = default_browser()
    if (default and default.name.lower() in BROWSERS
            and default.is_absolute() and default.is_file()):
        return str(default)

    # ProgramFiles points to Program Files (x86) under WOW64.
    for name, folder in BROWSERS.items():
        for key in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            root = os.environ.get(key)
            if root:
                path = Path(root) / folder / name
                if path.is_absolute() and path.is_file():
                    return str(path)
    if os.name != 'nt':
        for name in ('google-chrome', 'chromium', 'microsoft-edge'):
            path = shutil.which(name)
            if path:
                return path
    raise ChannelError('호환 브라우저를 찾지 못했습니다. Edge, Chrome, 웨일, Brave 또는 Vivaldi 설치를 확인해주세요.')


class ChannelBrowser:
    def __init__(self, url, running):
        self.url = url
        self.running = running
        self.process = self.socket = self.profile = None
        self.sequence = 0

    def open(self, guest=False):
        self.guest = guest
        executable = browser_path()
        self.profile = Path(tempfile.mkdtemp(prefix='ArcaAlarm-'))
        start = self.url if guest else 'https://arca.live/u/login'
        self.process = subprocess.Popen([
            executable, '--user-data-dir=' + str(self.profile),
            '--no-first-run', '--no-default-browser-check', '--disable-background-mode',
            '--remote-debugging-port=0', start])
        opener = build_opener(ProxyHandler({}))
        for _ in range(100):
            self.check_open()
            try:
                port = int((self.profile / 'DevToolsActivePort').read_text().splitlines()[0])
                with opener.open(f'http://127.0.0.1:{port}/json/list', timeout=1) as response:
                    pages = json.load(response)
                for page in pages:
                    if page['type'] == 'page' and page['url'].startswith('https://arca.live/'):
                        self.socket = websocket.create_connection(
                            page['webSocketDebuggerUrl'], suppress_origin=True, timeout=12)
                        return
            except (OSError, ValueError, IndexError):
                pass
            time.sleep(.2)
        raise ChannelError('알리미 전용 브라우저 탭에 연결하지 못했습니다.')

    def check_open(self):
        if not self.running() or self.process.poll() is not None:
            raise BrowserClosed

    def command(self, method, **params):
        self.sequence += 1
        try:
            self.socket.send(json.dumps(dict(id=self.sequence, method=method, params=params)))
            while True:
                data = self.socket.recv()
                if not data:
                    raise BrowserClosed
                reply = json.loads(data)
                if reply.get('method') == 'Inspector.detached':
                    raise BrowserClosed
                if reply.get('id') == self.sequence:
                    if 'error' in reply:
                        raise ChannelError('브라우저 페이지가 변경되었습니다. 다시 시작해주세요.')
                    return reply['result']
        except websocket.WebSocketTimeoutException as exc:
            raise ChannelError('브라우저 응답 시간이 초과되었습니다.') from exc
        except (OSError, websocket.WebSocketConnectionClosedException) as exc:
            raise BrowserClosed from exc

    def evaluate(self, expression):
        result = self.command('Runtime.evaluate', expression=expression,
                              returnByValue=True, awaitPromise=True)
        if 'exceptionDetails' in result:
            raise ChannelError('브라우저에서 채널을 조회하지 못했습니다. 연결 상태를 확인해주세요.')
        return result['result'].get('value')

    def wait_channel(self, guest=False):
        destination = urlsplit(self.url).path.rstrip('/')
        navigated = guest
        missing_since = None
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            self.check_open()
            state = self.evaluate("""({
                url: location.href, ready: document.readyState === 'complete',
                login: !!document.querySelector('a[href^="/u/login"], #idPassword'),
                challenge: !!document.querySelector(
                    '#challenge-running, #challenge-form, script[src*="/cdn-cgi/challenge-platform/"][src*="orchestrate"]'
                ) || !!window._cf_chl_opt,
                list: document.querySelector('.list-table')?.outerHTML
            })""")
            current = urlsplit(state['url'])
            path = current.path.rstrip('/')
            if current.netloc == 'arca.live' and state['ready'] and not state['challenge']:
                if path == destination and state.get('list'):
                    if not guest and state['login']:
                        raise ChannelError('채널에서 로그인 상태를 확인하지 못했습니다. 다시 로그인해주세요.')
                    return state['list']
                if not navigated and (path in ('', '/u/null') or path.startswith('/b/')):
                    # A QR redirect is a reason to check the channel, not proof of access.
                    self.command('Page.navigate', url=self.url)
                    navigated = True
                elif navigated and path == destination:
                    # The challenge page can finish loading before its scripts run.
                    if missing_since is None:
                        missing_since = time.monotonic()
                    elif time.monotonic() - missing_since >= 10:
                        raise ChannelError('채널 글 목록이 없습니다. 인증 상태와 열람 권한을 확인해주세요.')
            else:
                missing_since = None
            time.sleep(.5)
        raise ChannelError('5분 안에 채널을 확인하지 못했습니다. 로그인과 인증 상태를 확인해주세요.')

    def changed(self):
        # Keep the event socket in the same browser context as the channel.
        return self.evaluate("""(() => {
            if (location.origin !== 'https://arca.live') return false
            if (!window.arcaAlarm) {
                const ws = new WebSocket('wss://arca.live/arcalive', 'arcalive')
                window.arcaAlarm = ws
                ws.onopen = () => {
                    ws.send('hello')
                    ws.send('c|' + location.pathname + location.search)
                }
                ws.onmessage = e => { if (e.data === 'na') ws.dirty = true }
                ws.onclose = () => { delete window.arcaAlarm }
            }
            const changed = !!window.arcaAlarm.dirty
            window.arcaAlarm.dirty = false
            return changed
        })()""")

    def read(self):
        result = self.evaluate("""(async () => {
            const response = await fetch(%s, {cache:'no-store', mode:'same-origin'})
            const doc = new DOMParser().parseFromString(await response.text(), 'text/html')
            return {status: response.status, list: doc.querySelector('.list-table')?.outerHTML,
                    login: !!doc.querySelector('a[href^="/u/login"], #idPassword')}
        })()""" % json.dumps(self.url))
        if not self.guest and result['login']:
            raise ChannelError('로그인이 만료되었습니다. 알림을 다시 시작해주세요.')
        if result['status'] != 200 or not result.get('list'):
            raise ChannelError(f"채널 조회 실패 (HTTP {result['status']}). 인증과 열람 권한을 확인해주세요.")
        return result['list']

    def close(self):
        if self.socket:
            try:
                self.command('Browser.close')
            except (BrowserClosed, ChannelError):
                pass
            self.socket.close()
        if self.process:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=3)
        if self.profile:
            try:
                shutil.rmtree(self.profile)
            except OSError:
                logging.getLogger('Notification').warning('브라우저 임시 프로필을 삭제하지 못했습니다.')
