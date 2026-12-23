import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from arca_browser import ChannelBrowser, BrowserClosed, ChannelError, browser_path
from main import Notification

URL = 'https://arca.live/b/test'
LIST = '<div class="list-table"><a class="vrow" href="/b/test/21"></a></div>'


def state(url, listing=None, login=False):
    return dict(url=url, ready=True, challenge=False, list=listing, login=login)


@patch('arca_browser.default_browser')
class BrowserPathTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        env = patch.dict('os.environ', {
            'ProgramW6432': str(self.root / 'x64'),
            'ProgramFiles': str(self.root / 'x86')
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def install(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_custom_default_before_edge(self, default):
        self.install('x86/Microsoft/Edge/Application/msedge.exe')
        default.return_value = self.install('custom path/BRAVE.EXE')
        self.assertEqual(browser_path(), str(default.return_value))

    def test_wow64(self, default):
        default.return_value = None
        chrome = self.install('x64/Google/Chrome/Application/chrome.exe')
        self.assertEqual(browser_path(), str(chrome))

    def test_incompatible_or_missing_default(self, default):
        edge = self.install('x86/Microsoft/Edge/Application/msedge.exe')
        for path in (self.install('firefox.exe'), self.root / 'missing/chrome.exe'):
            default.return_value = path
            self.assertEqual(browser_path(), str(edge))

    @patch('arca_browser.shutil.which', return_value=None)
    def test_no_browser(self, which, default):
        default.return_value = None
        with self.assertRaises(ChannelError):
            browser_path()


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.browser = ChannelBrowser(URL, lambda: True)
        self.browser.check_open = Mock()
        self.browser.command = Mock()
        self.browser.evaluate = Mock()

    @patch('arca_browser.time.sleep')
    def test_redirects(self, sleep):
        for path in ('/u/null', '/'):
            self.browser.command.reset_mock()
            self.browser.evaluate.side_effect = [
                state('https://arca.live/u/login', login=True),
                state('https://arca.live' + path), state(URL, LIST)]
            self.assertEqual(self.browser.wait_channel(), LIST)
            self.browser.command.assert_called_once_with('Page.navigate', url=URL)

    def test_guest_requires_opt_in(self):
        self.browser.evaluate.return_value = state(URL, LIST, login=True)
        with self.assertRaises(ChannelError):
            self.browser.wait_channel()
        self.assertEqual(self.browser.wait_channel(guest=True), LIST)

    @patch('arca_browser.time.sleep')
    def test_challenge_before_channel(self, sleep):
        challenge = state(URL)
        challenge['challenge'] = True
        self.browser.evaluate.side_effect = [challenge, state(URL, LIST)]
        self.assertEqual(self.browser.wait_channel(guest=True), LIST)
        self.browser.command.assert_not_called()

    def test_expired_login(self):
        self.browser.guest = False
        self.browser.evaluate.return_value = dict(status=200, list=LIST, login=True)
        with self.assertRaises(ChannelError):
            self.browser.read()

    @patch('main.ChannelBrowser')
    def test_close_or_failure_stops_startup(self, factory):
        for failure, expected in [(BrowserClosed(), []), (ChannelError('blocked'), ['blocked'])]:
            browser = factory.return_value
            browser.wait_channel.side_effect = failure
            worker = Notification(URL, False, False, '', '', None, False)
            errors = []
            worker.error.connect(errors.append)
            worker.run()
            self.assertEqual(errors, expected)
            browser.read.assert_not_called()
            browser.close.assert_called_once()
            factory.reset_mock()

    @patch('main.ChannelBrowser')
    def test_new_article_same_session(self, factory):
        browser = factory.return_value
        browser.wait_channel.return_value = LIST
        browser.read.return_value = LIST.replace('21', '22')
        worker = Notification(URL, False, False, '', '', None, False)
        worker.notification_action = Mock()
        self.assertTrue(worker.setup())
        self.assertEqual(worker.recent, 21)
        worker.new_article_action()
        worker.new_article_action()
        worker.notification_action.assert_called_once_with('Unknown', 'Unknown', 22)


if __name__ == '__main__':
    unittest.main()
