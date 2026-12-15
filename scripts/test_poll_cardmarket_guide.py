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
        self.current = self.replace(monitor, 'berlin_now')
        self.current.return_value = self.at_hour(self.next_day, 12)
        self.download = self.replace(monitor, 'download')
        self.publish = self.replace(monitor, 'publish')
        self.sleep = self.replace(monitor.time, 'sleep')

    def at_hour(self, day, hour):
        return dt.datetime.combine(day, dt.time(hour), tzinfo=monitor.BERLIN)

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

    def test_revised_previous_day_cannot_block_today_or_replace_first_copy(self):
        original = guide(self.start)
        monitor.archive(original, self.directory)
        revision = original.replace(b'1.5', b'2.5')
        self.download.side_effect = [(revision, 'revised'), (None, 'revised'),
                                     (guide(self.next_day), 'today')]
        self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.publish.assert_called_once_with(self.directory, str(self.next_day))
        stored = self.directory / 'price-guide-3' / f'{self.start}.json.gz'
        self.assertEqual(gzip.decompress(stored.read_bytes()), original)
        self.assertEqual(self.sleep.call_count, 2)

    def test_corrupt_archive_is_not_accepted_as_a_revision(self):
        monitor.archive(guide(self.start), self.directory)
        stored = self.directory / 'price-guide-3' / f'{self.start}.json.gz'
        stored.write_bytes(gzip.compress(guide(self.start).replace(b'1.5', b'0.5')))
        self.download.return_value = (guide(self.start), 'old')
        with self.assertRaisesRegex(ValueError, 'does not match its metadata'):
            monitor.poll(self.directory, self.start, 0)
        self.publish.assert_not_called()

    def test_midnight_and_temporary_network_failure(self):
        self.current.side_effect = [self.at_hour(self.start, 23)] + [self.at_hour(self.next_day, 0)] * 3
        self.download.side_effect = [TimeoutError(), (guide(self.start), 'a'), (guide(self.next_day), 'b')]
        self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.assertEqual(self.publish.call_count, 2)

    def test_old_gap_is_reported_after_new_day_is_published(self):
        self.download.return_value = (guide(self.next_day), 'current')
        summary = self.directory / 'summary'
        with mock.patch.dict(monitor.os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.assertIn(f'Missing previous official snapshots: {self.start}', summary.read_text())
        self.download.reset_mock()
        self.assertTrue(monitor.poll(self.directory, self.start, 3600))
        self.download.assert_not_called()
        self.publish.assert_called_once_with(self.directory, str(self.next_day))
        self.assertEqual(monitor.missing_days(self.directory, self.start, self.next_day), [self.start])
        self.sleep.assert_not_called()

    def test_snapshot_before_monitoring_period_is_not_imported_or_relabelled(self):
        self.download.return_value = (guide(self.start - dt.timedelta(days=1)), 'old')
        summary = self.directory.parent / (self.directory.name + '-summary')
        self.addCleanup(summary.unlink, missing_ok=True)
        with mock.patch.dict(monitor.os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.assertTrue(monitor.poll(self.directory, self.start, 0))
        self.assertIn(f'Pending official snapshot for {self.next_day}', summary.read_text())
        self.current.return_value = self.at_hour(self.next_day, 22)
        self.assertFalse(monitor.poll(self.directory, self.start, 0))
        self.publish.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))

    def test_download_error_remains_a_failure_before_cutoff(self):
        self.download.side_effect = TimeoutError('connection timed out')
        self.assertFalse(monitor.poll(self.directory, self.start, 0))
        self.publish.assert_not_called()

    def run_window(self, window, success, pending):
        output = self.directory / 'output'
        output.write_text('')
        with mock.patch.dict(monitor.os.environ, GITHUB_OUTPUT=str(output)):
            result = monitor.poll(self.directory, self.start, 0, window=window)
        self.assertEqual(result, success)
        self.assertEqual(output.read_text().strip(), f'pending={str(pending).lower()}')

    def test_handoff_until_late_publication_without_another_schedule(self):
        self.current.return_value = self.at_hour(self.next_day, 23)
        self.download.side_effect = [(guide(self.start), 'old'), TimeoutError(),
                                     (guide(self.next_day), 'fresh')]
        self.run_window('intermediate', success=True, pending=True)
        self.run_window('intermediate', success=True, pending=True)
        self.run_window('intermediate', success=True, pending=False)
        self.assertEqual(self.publish.call_count, 2)
        self.run_window('intermediate', success=True, pending=False)
        self.assertEqual(self.download.call_count, 3)

    def test_final_window_does_not_report_success_for_stale_guide(self):
        self.download.return_value = (guide(self.start), 'old')
        summary = self.directory / 'summary'
        with mock.patch.dict(monitor.os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.run_window('final', success=False, pending=True)
        self.assertIn(f'Official dates seen in this job: {self.start}', summary.read_text())
        self.assertIn('Download errors: 0', summary.read_text())
        self.download.return_value = (guide(self.next_day), 'fresh')
        self.run_window('final', success=True, pending=False)

    def test_full_download_after_repeated_304s_and_at_deadline(self):
        def serve(etag):
            if etag:
                return None, etag
            if self.download.call_count == 9:
                return guide(self.next_day), 'new'
            return guide(self.start), 'old'

        self.download.side_effect = serve
        clock = self.replace(monitor.time, 'monotonic')
        clock.return_value = 0

        def advance(seconds):
            clock.return_value += seconds

        self.sleep.side_effect = advance
        summary = self.directory / 'summary'
        with mock.patch.dict(monitor.os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.assertTrue(monitor.poll(self.directory, self.start, 8 * 600))
        self.assertEqual([call.args[0] for call in self.download.call_args_list],
                         [None] + ['old'] * 5 + [None, 'old', None])
        self.assertIn('Full responses: 3. HTTP 304: 6.', summary.read_text())
        self.publish.assert_called_with(self.directory, str(self.next_day))

    def test_after_midnight_archive_late_guide_and_continue_for_new_day(self):
        self.current.return_value = self.at_hour(self.start, 23)
        self.download.side_effect = [(guide(self.start - dt.timedelta(days=1)), 'old'),
                                     (guide(self.start), 'late'), (guide(self.next_day), 'fresh')]
        self.run_window('intermediate', success=True, pending=True)
        self.current.return_value = self.at_hour(self.next_day, 1)
        self.run_window('intermediate', success=True, pending=True)
        self.publish.assert_called_once_with(self.directory, str(self.start))
        self.run_window('intermediate', success=True, pending=False)
        self.assertEqual(self.publish.call_count, 2)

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
