"""Exercise the actual account detector against login and challenge pages."""
import unittest
import app
from tests.test_flow_settings_dom import FlowSettingsDomTests as _BrowserFixture


class RefreshLoginDomTests(unittest.TestCase):
    setUpClass = classmethod(_BrowserFixture.setUpClass.__func__)
    tearDownClass = classmethod(_BrowserFixture.tearDownClass.__func__)
    setUp = _BrowserFixture.setUp
    tearDown = _BrowserFixture.tearDown

    def state(self, url, html):
        self.page.route("**/*", lambda route: route.fulfill(body=html, content_type="text/html"))
        self.page.goto(url)
        return self.page.evaluate(app.FLOW_ACCOUNT_STATE_JS)

    def test_google_signin_is_login_not_verification(self):
        state = self.state("https://accounts.google.com/v3/signin/identifier", "<input type=email>")
        self.assertTrue(state["loginRequired"])
        self.assertFalse(state["verificationRequired"])
        self.assertFalse(state["authenticated"])

    def test_google_challenge_is_verification(self):
        state = self.state("https://accounts.google.com/v3/signin/challenge/pwd", "<p>Verify</p>")
        self.assertTrue(state["verificationRequired"])
        self.assertFalse(state["authenticated"])

    def test_authenticated_project_is_ready(self):
        state = self.state("https://flow.google.com/project/test", '<textarea></textarea>')
        self.assertTrue(state["authenticated"])
        self.assertFalse(state["loginRequired"])
        self.assertFalse(state["verificationRequired"])

    def test_expired_session_on_flow_shows_login(self):
        state = self.state("https://flow.google.com/", '<button>Sign in with Google</button>')
        self.assertTrue(state["loginRequired"])
        self.assertFalse(state["authenticated"])

    def test_signed_in_flow_without_composer_is_ready(self):
        state = self.state("https://labs.google/fx/vi/tools/flow",
                           '<button aria-label="Google Account: User (user@example.com)">U</button>')
        self.assertTrue(state["authenticated"])
        self.assertFalse(state["hasComposer"])
        self.assertFalse(state["hasNewProject"])

    def test_hidden_identity_is_not_proof_of_login(self):
        state = self.state("https://flow.google.com/about",
                           '<button style="display:none" data-email="old@example.com">U</button>'
                           '<button>Sign in with Google</button>')
        self.assertFalse(state["authenticated"])
        self.assertFalse(state["loginRequired"])
        self.assertTrue(state["flowAbout"])

    def test_google_identity_outside_flow_is_not_ready(self):
        state = self.state("https://www.google.com/", '<button aria-label="Google Account: user@example.com">U</button>')
        self.assertFalse(state["authenticated"])
