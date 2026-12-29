import ctypes
import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import requests
import websocket


class GalleryError(Exception):
    pass


def default_browser():
    # Query the current user's HTTPS association, including per-user installations.
    executable = ctypes.create_unicode_buffer(32768)
    size = ctypes.c_ulong(len(executable))
    result = ctypes.windll.shlwapi.AssocQueryStringW(
        0x1000, 2, 'https', 'open', executable, ctypes.byref(size))
    if result != 0 or not Path(executable.value).is_file():
        raise GalleryError('Windows 설정에서 기본 브라우저를 지정한 후 다시 시작해 주세요.')
    return Path(executable.value)


class BrowserGallery:
    """Read the gallery in a dedicated window of the default browser."""

    def __init__(self, url, stopped):
        self.url = url
        self.stopped = stopped
        self.profile = None
        self.process = None
        self.socket = None
        self.command_id = 0
        self.loaded = False
        self.context = None

    def open(self):
        browser = default_browser()
        self.profile = tempfile.TemporaryDirectory(prefix='DCinsideAlarm-')
        firefox = browser.name.lower() == 'firefox.exe'
        if firefox:
            options = ['-wait-for-browser', '-no-remote', '-profile', self.profile.name, self.url]
            port_file = Path(self.profile.name) / 'WebDriverBiDiServer.json'
        else:
            options = ['--user-data-dir=' + self.profile.name, '--no-first-run',
                       '--no-default-browser-check', '--app=' + self.url]
            port_file = Path(self.profile.name) / 'DevToolsActivePort'
        self.process = subprocess.Popen([str(browser), '--remote-debugging-port=0'] + options)
        deadline = time.monotonic() + 10
        with requests.Session() as local:
            local.trust_env = False
            while time.monotonic() < deadline and not self.stopped.wait(0.2):
                if self.process.poll() is not None:
                    break
                if not port_file.exists():
                    continue
                if firefox:
                    port = json.loads(port_file.read_text())['ws_port']
                    self.socket = websocket.create_connection(
                        f'ws://127.0.0.1:{port}/session', suppress_origin=True, timeout=3)
                    self.command('session.new', capabilities={})
                    contexts = self.command('browsingContext.getTree')['contexts']
                    self.context = contexts[0]['context']
                    return
                port = int(port_file.read_text().splitlines()[0])
                pages = local.get(f'http://127.0.0.1:{port}/json/list', timeout=2).json()
                for page in pages:
                    if page['type'] == 'page' and page['url'].startswith('https://gall.dcinside.com/'):
                        self.socket = websocket.create_connection(
                            page['webSocketDebuggerUrl'], suppress_origin=True, timeout=3)
                        self.command('Page.enable')
                        return
        raise GalleryError('기본 브라우저에서 알리미 전용 창을 열지 못했습니다. Chromium 기반 브라우저 또는 Firefox를 기본 브라우저로 설정해 주세요.')

    def command(self, method, **params):
        self.command_id += 1
        self.socket.send(json.dumps(dict(id=self.command_id, method=method, params=params)))
        while True:
            message = json.loads(self.socket.recv())
            if message.get('method') == 'Page.loadEventFired':
                self.loaded = True
            if message.get('id') == self.command_id:
                if 'error' in message:
                    raise GalleryError('브라우저에서 갤러리를 읽지 못했습니다.')
                return message['result']

    def current_page(self):
        expression = """
            location.hostname === 'gall.dcinside.com' &&
            document.querySelector('table.gall_list tbody')
                ? [location.href, document.querySelector('table.gall_list').outerHTML] : null
        """
        if self.context:
            result = self.command('script.evaluate', expression='JSON.stringify(' + expression + ')',
                                  target={'context': self.context}, awaitPromise=False)
            return json.loads(result['result']['value'])
        result = self.command('Runtime.evaluate', expression=expression, returnByValue=True)
        return result['result'].get('value')

    def read(self):
        try:
            if self.socket is None:
                self.open()
            elif self.context:
                self.command('browsingContext.navigate', context=self.context, url=self.url, wait='interactive')
            else:
                self.loaded = False
                result = self.command('Page.navigate', url=self.url)
                if result.get('errorText'):
                    raise GalleryError('브라우저에서 갤러리에 연결하지 못했습니다.')
                self.wait_for_load()
            # Allow time for manual browser verification.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not self.stopped.wait(0.5):
                page = self.current_page()
                if page:
                    url, html = page
                    if parse_qs(urlsplit(url).query).get('id') == parse_qs(urlsplit(self.url).query).get('id'):
                        return html
                    raise GalleryError('브라우저에서 다른 갤러리가 열렸습니다. 알림을 다시 시작해 주세요.')
            raise GalleryError('게시글 목록을 확인하지 못했습니다. 브라우저 확인을 완료한 후 다시 시작해 주세요.')
        except (OSError, requests.RequestException, websocket.WebSocketException) as exc:
            raise GalleryError('브라우저와 연결이 끊겼습니다. 알림을 다시 시작해 주세요.') from exc

    def wait_for_load(self):
        if self.loaded:
            return
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not self.stopped.is_set():
            try:
                message = json.loads(self.socket.recv())
            except websocket.WebSocketTimeoutException:
                continue
            if message.get('method') == 'Page.loadEventFired':
                return
        raise GalleryError('브라우저에서 갤러리 새로고침 시간이 초과되었습니다.')

    def close(self):
        if self.socket:
            try:
                method = 'browser.close' if self.context else 'Browser.close'
                self.socket.send(json.dumps(dict(id=self.command_id + 1, method=method, params={})))
            except (OSError, websocket.WebSocketException):
                pass
            self.socket.close()
        if self.process:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait()
        if self.profile:
            try:
                self.profile.cleanup()
            except OSError:
                pass
