import datetime as dt
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import db, runtime
import worker


class WorkerRuntimeTest(unittest.TestCase):
    def setUp(self):
        backup = patch.object(db, "backup", return_value=None)
        backup.start()
        self.addCleanup(backup.stop)

    def test_background_heartbeat_runs_while_main_thread_is_busy(self):
        with tempfile.TemporaryDirectory() as folder:
            reporter=runtime.Reporter(os.path.join(folder,'runtime.db'))
            beat=threading.Event()
            original=reporter.update
            def observe(*args, **kwargs):
                original(*args, **kwargs)
                beat.set()
            reporter.update=observe
            with patch.object(runtime,'HEARTBEAT_SECONDS',0.01):
                reporter.start()
                try:
                    self.assertTrue(beat.wait(2), 'heartbeat must not depend on pipeline completion')
                finally:
                    reporter.close()

    def test_active_queue_without_heartbeat_is_offline(self):
        c = db.connect(':memory:')
        try:
            self.assertEqual(db.queue(c)['status'], 'active')
            self.assertEqual(runtime.snapshot(c)['state'], 'offline')
        finally:
            c.close()

    def test_heartbeat_staleness_shutdown_and_single_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'runtime.db')
            first = runtime.Reporter(path).start()
            second = runtime.Reporter(path)
            try:
                first.update('applying', 'Example role', 'example:1')
                with self.assertRaises(RuntimeError):
                    second.start()
                second.close()
                status = runtime.snapshot(first.conn)
                self.assertEqual(status['state'], 'online')
                self.assertEqual(status['job_id'], 'example:1')
                future = dt.datetime.fromisoformat(status['heartbeat_at']) + dt.timedelta(seconds=46)
                self.assertEqual(runtime.snapshot(first.conn, future)['state'], 'unresponsive')
                first.update(finished=True)
                self.assertIsNotNone(runtime.snapshot(first.conn)['last_pass_at'])
            finally:
                first.close()
            c = db.connect(path)
            try:
                self.assertEqual(runtime.snapshot(c)['state'], 'offline')
                self.assertEqual(runtime.snapshot(c)['detail'], 'Example role')
            finally:
                c.close()

    def test_heartbeat_refresh_does_not_erase_current_task(self):
        with tempfile.TemporaryDirectory() as folder:
            reporter = runtime.Reporter(os.path.join(folder,'runtime.db')).start()
            try:
                reporter.update('scoring', 'Scoring two roles')
                reporter.update()
                status = runtime.snapshot(reporter.conn)
                self.assertEqual(status['stage'], 'scoring')
                self.assertEqual(status['detail'], 'Scoring two roles')
            finally:
                reporter.close()

    def test_paused_pass_reports_pause_without_searching(self):
        c = db.connect(':memory:')
        try:
            db.update_queue(c,status='paused')
            reports=[]
            with patch.object(worker.discover,'run') as search:
                worker.one_pass(c, report=lambda *args, **kw:reports.append(args))
            search.assert_not_called()
            self.assertEqual(reports[0][0], 'paused')
        finally:
            c.close()

    def test_apply_only_pass_skips_search_and_scoring(self):
        c = db.connect(':memory:')
        try:
            with patch.object(worker.profile,'load',return_value={}),                  patch.object(worker.discover,'run') as search,                  patch.object(worker.match,'run') as score,                  patch.object(worker,'apply_stage') as apply:
                worker.one_pass(c, apply_only=True)
            search.assert_not_called()
            score.assert_not_called()
            apply.assert_called_once()
        finally:
            c.close()

    def test_mailbox_failure_remains_visible_to_the_main_loop(self):
        c = db.connect(':memory:')
        try:
            db.update_queue(c,searched_at=db.now())
            with patch.object(worker.profile,'load',return_value={}), \
                 patch.object(worker.match,'run',return_value={'scored':0,'errors':0}), \
                 patch.object(worker,'apply_stage'), \
                 patch('app.mailbox.run',side_effect=RuntimeError('credentials missing')):
                reason=worker.one_pass(c)
            self.assertIn('credentials missing',reason)
        finally:
            c.close()
