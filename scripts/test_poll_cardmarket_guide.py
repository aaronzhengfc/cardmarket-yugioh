import datetime as dt
import gzip
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import poll_cardmarket_guide as monitor
from poll_cardmarket_guide import publish


def guide(day):
    return json.dumps({'createdAt': f'{day}T02:00:00+0100',
                       'priceGuides': [{'idProduct': 12, 'low': 1.5}]}).encode()


class PollTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = pathlib.Path(temp.name)
        self.start = dt.date(2020, 11, 23)
        self.next_day = self.start + dt.timedelta(days=1)
        self.current = self.replace(monitor, 'today')
        self.current.return_value = self.next_day
        self.download = self.replace(monitor, 'download')
        self.publish = self.replace(monitor, 'publish')
        self.sleep = self.replace(monitor.time, 'sleep')

    def replace(self, target, name):
        patch = mock.patch.object(target, name)
        self.addCleanup(patch.stop)
        return patch.start()

    def test_late_guide_published_before_waiting_for_current_guide(self):
        self.download.side_effect = [(guide(self.start), 'first'), (None, 'first'),
                                     (guide(self.next_day), 'next')]

        def verify_prior_publication(seconds):
            self.publish.assert_called_once_with(self.directory, str(self.start))

        self.sleep.side_effect = verify_prior_publication
        self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.assertEqual(self.download.call_args_list, [mock.call(None), mock.call('first'), mock.call('first')])
        self.assertEqual(self.publish.call_args_list, [mock.call(self.directory, str(day))
                                                       for day in (self.start, self.next_day)])
        for day in (self.start, self.next_day):
            stored = self.directory / 'price-guide-3' / f'{day}.json.gz'
            self.assertEqual(gzip.decompress(stored.read_bytes()), guide(day))
        self.download.reset_mock()
        self.assertTrue(monitor.poll(self.directory, self.start, 0))
        self.download.assert_not_called()

    def test_midnight_and_temporary_network_failure(self):
        self.current.side_effect = [self.start, self.next_day, self.next_day, self.next_day]
        self.download.side_effect = [TimeoutError(), (guide(self.start), 'a'), (guide(self.next_day), 'b')]
        self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.assertEqual(self.publish.call_count, 2)

    def test_old_gap_is_reported_after_new_day_is_published(self):
        self.download.return_value = (guide(self.next_day), 'current')
        self.assertFalse(monitor.poll(self.directory, self.start, 3600))
        self.publish.assert_called_once_with(self.directory, str(self.next_day))
        self.assertEqual(monitor.missing_days(self.directory, self.start, self.next_day), [self.start])
        self.sleep.assert_not_called()

    def test_snapshot_before_monitoring_period_is_not_imported_or_relabelled(self):
        self.download.return_value = (guide(self.start - dt.timedelta(days=1)), 'old')
        self.assertFalse(monitor.poll(self.directory, self.start, 0))
        self.publish.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))

    def test_failed_push_preserves_verified_pair(self):
        day = str(self.start)
        monitor.archive(guide(day), self.directory)
        recovery = self.directory / 'recovery'
        with mock.patch.dict(monitor.os.environ, CARDMARKET_RECOVERY_DIR=str(recovery)), \
             mock.patch.object(subprocess, 'run', side_effect=[
                 subprocess.CompletedProcess([], code) for code in (0, 0, 1, 1, 1)]):
            with self.assertRaises(subprocess.CalledProcessError):
                publish(self.directory, day)
        self.assertEqual(gzip.decompress((recovery / f'{day}.json.gz').read_bytes()), guide(day))
        self.assertEqual(json.loads((recovery / f'{day}.json.meta.json').read_bytes())['day'], day)


if __name__ == '__main__':
    unittest.main()
