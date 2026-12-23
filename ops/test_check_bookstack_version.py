"""A security release that is not installed must reach a person, once."""
import datetime
import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('check', HERE / 'check-bookstack-version.py')
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NOW = datetime.datetime(2026, 12, 23, tzinfo=datetime.timezone.utc).timestamp()


def release(tag, day, body='### Security Release'):
    return {'tag_name': tag, 'published_at': day + 'T12:00:00Z', 'body': body}


RELEASES = [release('v26.12.1', '2026-12-16'), release('v26.12', '2026-12-08', 'Feature release'),
            release('v26.09.3', '2026-11-11'), release('v26.05.4', '2026-08-24')]


class OverdueTests(unittest.TestCase):
    def test_reports_the_newest_overdue_security_release(self):
        self.assertEqual(check.overdue_security(RELEASES, 'v26.05.4', NOW + 86400)[0], 'v26.12.1')

    def test_a_young_release_has_grace_but_an_older_one_still_counts(self):
        self.assertEqual(check.overdue_security(RELEASES, 'v26.05.4', NOW - 86400)[0], 'v26.09.3')

    def test_nothing_when_installed_or_only_features_are_missing(self):
        self.assertIsNone(check.overdue_security(RELEASES, 'v26.12.1', NOW + 9e6))
        self.assertIsNone(check.overdue_security(RELEASES[1:], 'v26.09.3', NOW))

    def test_posts_once_and_counts_a_lagging_workspace(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(check, 'REPORTED', pathlib.Path(directory) / 'reported'), \
             patch.object(check, 'running_versions', return_value=['v26.05.4']), \
             patch.object(check.time, 'time', return_value=NOW + 86400), \
             patch.object(check.urllib.request, 'urlopen'), \
             patch.object(check.json, 'load', return_value=RELEASES), \
             patch.object(check.subprocess, 'run') as post, patch('builtins.print'):
            check.report_overdue('v26.12.1')
            check.report_overdue('v26.12.1')
        self.assertEqual(post.call_count, 1)
        self.assertIn('cos-deputy-opus', post.call_args.args[0])
        self.assertIn('installed: v26.05.4', post.call_args.args[0][5])


if __name__ == '__main__':
    unittest.main()
