"""Keep release discovery strict when upstream's formal release list disappears."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import urllib.error

import check_upstream as checker


class ReleaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        # The real config is one directory above scripts/ in CI.
        path = checker.APPS_JSON
        if not path.is_file():
            path = Path(__file__).with_name('apps.json')
        self.app = next(a for a in json.loads(path.read_text())['apps'] if a['id'] == 'bililivetools')
        self.recovery = self.app['source_release_recovery']

    def test_live_release_preferred(self):
        sha = 'a' * 40
        with patch.object(checker, 'gh_get', side_effect=[
            [{'tag_name': '4.5.0-beta', 'prerelease': True}, {'tag_name': '4.5.0'}], {'sha': sha}
        ]) as gh:
            self.assertEqual(checker.resolve_source_release(self.app, None), ('4.5.0', '4.5.0', sha, False))
        self.assertTrue(gh.call_args.args[0].endswith('/commits/4.5.0'))

    def test_empty_release_list_pinned_recovery(self):
        pin = self.recovery
        with patch.object(checker, 'gh_get', side_effect=[[], {'sha': pin['sha']}]) as gh:
            actual = checker.resolve_source_release(self.app, None)
        self.assertEqual(actual, (pin['tag'], pin['version'], pin['sha'], True))
        self.assertTrue(gh.call_args.args[0].endswith('/commits/' + pin['sha']))

    def test_no_recovery_for_other_apps(self):
        app = dict(self.app)
        app.pop('source_release_recovery')
        with patch.object(checker, 'gh_get', return_value=[]), self.assertRaises(checker.NoStableRelease):
            checker.resolve_source_release(app, None)

    def test_no_recovery_on_api_error(self):
        exc = urllib.error.HTTPError('https://api.github.com', 403, 'forbidden', {}, None)
        with patch.object(checker, 'gh_get', side_effect=exc), self.assertRaises(urllib.error.HTTPError):
            checker.resolve_source_release(self.app, None)

    def test_recovery_commit_mismatch(self):
        with patch.object(checker, 'gh_get', side_effect=[[], {'sha': 'b' * 40}]), self.assertRaisesRegex(RuntimeError, 'SHA mismatch'):
            checker.resolve_source_release(self.app, None)


if __name__ == '__main__':
    unittest.main()
