"""Silk code that runs inside the host app on every request must stay cheap and never break it."""
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core import management
from django.core.files.storage import FileSystemStorage
from django.db import DatabaseError, connection
from django.db.models.sql.compiler import SQLCompiler
from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from silk import collector as silk_collector
from silk import middleware as silk_middleware
from silk.collector import DataCollector
from silk.config import SilkyConfig
from silk.middleware import SilkyMiddleware
from silk.model_factory import RequestModelFactory
from silk.models import Request
from silk.profiling.profiler import silk_profile
from silk.sql import execute_sql

from .data import dynamic_once
from .test_execute_sql import mock_sql

_PARAMS = ('asdf',)


@contextmanager
def silky(**overrides):
    cfg = SilkyConfig()
    missing = object()
    saved = {key: cfg.__dict__.get(key, missing) for key in overrides}
    cfg.__dict__.update(overrides)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is missing:
                cfg.__dict__.pop(key, None)
            else:
                cfg.__dict__[key] = value


@contextmanager
def silk_sql_installed():
    original = getattr(SQLCompiler, '_execute_sql', SQLCompiler.execute_sql)
    with patch.object(SQLCompiler, '_execute_sql', original, create=True), \
            patch.object(SQLCompiler, 'execute_sql', execute_sql):
        yield


def recording_defaults(**overrides):
    return silky(**{
        'SILKY_PYTHON_PROFILER': False,
        'SILKY_PYTHON_PROFILER_BINARY': False,
        'SILKY_PYTHON_PROFILER_FUNC': None,
        'SILKY_INTERCEPT_FUNC': None,
        'SILKY_INTERCEPT_PERCENT': 100,
        'SILKY_INTERCEPT_STATUS_CODES': None,
        'SILKY_DYNAMIC_PROFILING': [],
        'SILKY_GARBAGE_COLLECT_MODE': 'count',
        'SILKY_MAX_RECORDED_REQUESTS': 10**4,
        'SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT': 0,
        'SILKY_META': False,
        'SILKY_EXPLAIN_QUERIES': True,
        'SILKY_ANALYZE_QUERIES': False,
        **overrides,
    })


def ok_view(request):
    return HttpResponse('ok')


class RecordingTestCase(TestCase):
    def setUp(self):
        super().setUp()
        settings_ctx = recording_defaults()
        settings_ctx.__enter__()
        self.addCleanup(settings_ctx.__exit__, None, None, None)
        self.addCleanup(DataCollector().clear)

    def call(self, view, path='/app/'):
        return SilkyMiddleware(view)(RequestFactory().get(path))


class TestExplain(RecordingTestCase):
    def setUp(self):
        super().setUp()
        DataCollector().configure(request=Request.objects.create(path='/x'), should_profile=False)

    def test_failed_query_is_not_explained(self):
        sql, _ = mock_sql(_PARAMS)
        sql._execute_sql.side_effect = DatabaseError('host query failed')
        cursor = sql.connection.cursor.return_value.__enter__.return_value
        with self.assertRaises(DatabaseError):
            execute_sql(sql)
        cursor.execute.assert_not_called()

    def test_write_is_not_explained(self):
        sql, _ = mock_sql(_PARAMS)
        sql.as_sql.return_value = ('UPDATE table_name SET column1 = %s', _PARAMS)
        cursor = sql.connection.cursor.return_value.__enter__.return_value
        execute_sql(sql)
        cursor.execute.assert_not_called()
        self.assertEqual(len(DataCollector().queries), 1)

    def test_explain_runs_in_savepoint_inside_transaction(self):
        self.assertTrue(connection.in_atomic_block)
        with silk_sql_installed(), CaptureQueriesContext(connection) as ctx:
            list(User.objects.all())
        sqls = [q['sql'] for q in ctx.captured_queries]
        explain = next(i for i, s in enumerate(sqls) if s.startswith('EXPLAIN'))
        self.assertTrue(sqls[explain - 1].startswith('SAVEPOINT'), sqls)

    def test_explain_failure_does_not_reach_host(self):
        with silk_sql_installed(), \
                patch.object(connection.ops, 'explain_query_prefix', return_value='NOT VALID SQL'):
            users = list(User.objects.all())
            self.assertEqual(users, [])
            self.assertFalse(connection.needs_rollback)
            self.assertEqual(User.objects.count(), 0)
        recorded = list(DataCollector().queries.values())
        self.assertTrue(recorded)
        self.assertIsNone(recorded[0]['analysis'])

    def test_setting_turns_explain_off(self):
        with silky(SILKY_EXPLAIN_QUERIES=False), silk_sql_installed(), \
                CaptureQueriesContext(connection) as ctx:
            list(User.objects.all())
        self.assertFalse([q for q in ctx.captured_queries if q['sql'].startswith('EXPLAIN')])
        self.assertEqual(len(DataCollector().queries), 1)


class TestUnrecordedQueries(RecordingTestCase):
    def test_query_outside_recorded_request_is_not_compiled_by_silk(self):
        DataCollector().configure(request=None, should_profile=False)
        sql, _ = mock_sql(_PARAMS)
        execute_sql(sql, 'multi')
        sql.as_sql.assert_not_called()
        sql._execute_sql.assert_called_once_with('multi')


class TestDynamicProfiling(RecordingTestCase):
    def setUp(self):
        super().setUp()
        saved = dict(vars(dynamic_once))
        applied = set(silk_middleware._applied_dynamic_mappings)
        silk_middleware._applied_dynamic_mappings.clear()

        def restore():
            vars(dynamic_once).update(saved)
            silk_middleware._applied_dynamic_mappings.clear()
            silk_middleware._applied_dynamic_mappings.update(applied)
        self.addCleanup(restore)

    def test_decorator_is_applied_once(self):
        profiles_per_request = []

        def view(request):
            dynamic_once.plain()
            profiles_per_request.append(len(DataCollector().profiles))
            return HttpResponse('ok')

        with silky(SILKY_DYNAMIC_PROFILING=[{'module': 'tests.data.dynamic_once', 'function': 'plain'}]):
            for _ in range(3):
                self.call(view)
        self.assertEqual(profiles_per_request, [1, 1, 1])

    def test_context_manager_survives_later_requests(self):
        profiles_per_request = []

        def view(request):
            self.assertEqual(dynamic_once.block(), 3)
            profiles_per_request.append(len(DataCollector().profiles))
            return HttpResponse('ok')

        mapping = {'module': 'tests.data.dynamic_once', 'function': 'block', 'start_line': 1, 'end_line': 2}
        with silky(SILKY_DYNAMIC_PROFILING=[mapping]), \
                patch.object(silk_middleware.Logger, 'exception') as logged:
            for _ in range(2):
                self.assertEqual(self.call(view).status_code, 200)
        logged.assert_not_called()
        self.assertEqual(profiles_per_request, [1, 1])

    def test_concurrent_requests_apply_once(self):
        barrier = threading.Barrier(4)
        applied = []

        def slow_apply(**kwargs):
            applied.append(kwargs)
            time.sleep(0.05)

        def worker():
            barrier.wait()
            SilkyMiddleware(ok_view)._apply_dynamic_mappings()

        with silky(SILKY_DYNAMIC_PROFILING=[{'module': 'tests.data.dynamic_once', 'function': 'plain'}]), \
                patch.object(silk_middleware.dynamic, 'profile_function_or_method', side_effect=slow_apply):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(applied), 1)


class TestPerQueryCost(RecordingTestCase):
    def test_query_count_and_gc_run_once_per_request(self):
        def view(request):
            for i in range(20):
                list(User.objects.filter(pk=i))
            return HttpResponse('ok')

        with silky(SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT=100), \
                CaptureQueriesContext(connection) as ctx:
            self.call(view)
        sqls = [q['sql'].replace('`', '"') for q in ctx.captured_queries]
        updates = [s for s in sqls if s.startswith('UPDATE "silk_request"')]
        gc_selects = [s for s in sqls if s.startswith('SELECT "silk_request"."start_time"')]
        self.assertLessEqual(len(updates), 2, updates)
        self.assertEqual(len(gc_selects), 1, gc_selects)
        self.assertEqual(Request.objects.get().num_sql_queries, 20)


class TestGarbageCollectArithmetic(RecordingTestCase):
    def test_small_cap_keeps_in_flight_request(self):
        for _ in range(3):
            Request.objects.create(path='/old')
        with silky(SILKY_MAX_RECORDED_REQUESTS=5, SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT=10), \
                patch('silk.models.random.random', return_value=0.0):
            in_flight = Request.objects.create(path='/now')
        self.assertTrue(Request.objects.filter(pk=in_flight.pk).exists())
        self.assertEqual(Request.objects.count(), 4)

    def test_zero_cap_keeps_in_flight_request(self):
        Request.objects.create(path='/old')
        with silky(SILKY_MAX_RECORDED_REQUESTS=0, SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT=100):
            in_flight = Request.objects.create(path='/now')
        self.assertEqual(list(Request.objects.values_list('pk', flat=True)), [str(in_flight.pk)])

    def test_recorded_request_survives_small_cap(self):
        for _ in range(3):
            Request.objects.create(path='/old')
        with silky(SILKY_MAX_RECORDED_REQUESTS=5, SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT=100):
            self.call(ok_view, '/now/')
        recorded = Request.objects.get(path='/now/')
        self.assertEqual(recorded.response.status_code, 200)
        self.assertEqual(Request.objects.filter(path='/old').count(), 3)

    def test_command_keeps_requested_count(self):
        for _ in range(3):
            Request.objects.create(path='/old')
        with silky(SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT=10):
            management.call_command('silk_request_garbage_collect', max_requests=2)
        self.assertEqual(Request.objects.count(), 2)


class TestCollectorLifecycle(RecordingTestCase):
    def test_queries_after_response_are_not_recorded(self):
        self.call(ok_view)
        self.assertIsNone(DataCollector().request)
        with silk_sql_installed():
            list(User.objects.all())
        self.assertEqual(len(DataCollector().queries), 0)

    def test_streamed_queries_are_not_recorded(self):
        def view(request):
            def content():
                yield str(User.objects.count())
            return StreamingHttpResponse(content())

        with silk_sql_installed():
            response = self.call(view)
            self.assertEqual(b''.join(response.streaming_content), b'0')
        self.assertEqual(len(DataCollector().queries), 0)
        self.assertEqual(Request.objects.get().num_sql_queries, 0)


class TestSilkErrorsStayInSilk(RecordingTestCase):
    def test_intercept_func_error(self):
        def broken(request):
            raise RuntimeError('intercept func bug')

        with silky(SILKY_INTERCEPT_FUNC=broken), self.assertLogs('silk.middleware', logging.ERROR):
            response = self.call(ok_view)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Request.objects.exists())

    def test_request_model_creation_error(self):
        with patch.object(RequestModelFactory, 'construct_request_model', side_effect=DatabaseError('down')), \
                self.assertLogs('silk.middleware', logging.ERROR):
            response = self.call(ok_view)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(DataCollector().request)

    def test_process_response_error(self):
        with patch.object(DataCollector, 'finalise', side_effect=OSError('disk full')), \
                self.assertLogs('silk.middleware', logging.ERROR):
            response = self.call(ok_view)
        self.assertEqual(response.status_code, 200)

    def test_host_view_error_still_raised(self):
        def view(request):
            raise ValueError('host bug')

        with self.assertRaisesMessage(ValueError, 'host bug'):
            self.call(view)
        self.assertIsNone(DataCollector().request)


@silk_profile(name='task')
def task(wait=None):
    if wait:
        wait()
    return 1


class TestSilkProfileOutsideRequest(RecordingTestCase):
    def run_in_thread(self, target):
        errors = []

        def run():
            try:
                target()
            except Exception as e:
                errors.append(e)
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        return errors

    def test_thread_without_middleware(self):
        self.assertEqual(self.run_in_thread(task), [])

    def test_no_request_records_nothing(self):
        DataCollector().clear()
        for _ in range(10):
            task()
        self.assertEqual(len(DataCollector().profiles), 0)

    def test_concurrent_calls_keep_their_own_profile(self):
        barrier = threading.Barrier(2)
        results = {}

        def run(name):
            request = Request(path=name)
            DataCollector().configure(request=request, should_profile=False)
            task(wait=lambda: barrier.wait(timeout=5))
            results[name] = (request, [p['request'] for p in DataCollector().profiles.values()])

        threads = [threading.Thread(target=run, args=(name,)) for name in ('a', 'b')]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for request, profiled in results.values():
            self.assertEqual(len(profiled), 1)
            self.assertIs(profiled[0], request)


class TestConcurrentProfiler(RecordingTestCase):
    def test_profiler_conflict_logs_once_without_traceback(self):
        busy = Mock()
        busy.enable.side_effect = ValueError('Another profiling tool is already active')
        with patch.object(silk_collector, '_profiler_conflict_reported', False), \
                patch.object(silk_collector.cProfile, 'Profile', return_value=busy), \
                self.assertLogs('silk.collector', logging.DEBUG) as logs:
            DataCollector().configure(request=Request(path='/a'), should_profile=True)
            DataCollector().configure(request=Request(path='/b'), should_profile=True)
        self.assertEqual([r.levelno for r in logs.records], [logging.WARNING, logging.DEBUG])
        self.assertTrue(all(r.exc_info is None for r in logs.records))
        self.assertIsNone(DataCollector().local.pythonprofiler)


class TestProfFilesGarbageCollected(RecordingTestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        field = Request._meta.get_field('prof_file')
        patcher = patch.object(field, 'storage', FileSystemStorage(location=self.directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_request(self, name, write=True):
        if write:
            with open(os.path.join(self.directory.name, name), 'wb') as f:
                f.write(b'prof')
        return Request.objects.create(path='/p', prof_file=name)

    def test_gc_deletes_prof_files(self):
        self.make_request('a.prof')
        self.make_request('missing.prof', write=False)
        with silky(SILKY_PYTHON_PROFILER_BINARY=True, SILKY_MAX_RECORDED_REQUESTS=0), \
                self.captureOnCommitCallbacks(execute=True):
            Request.garbage_collect(force=True)
        self.assertFalse(Request.objects.exists())
        self.assertEqual(os.listdir(self.directory.name), [])

    def test_storage_errors_are_tolerated(self):
        self.make_request('a.prof')
        failing = Mock()
        failing.delete.side_effect = OSError('read-only')
        field = Request._meta.get_field('prof_file')
        with patch.object(field, 'storage', failing), \
                silky(SILKY_PYTHON_PROFILER_BINARY=True, SILKY_MAX_RECORDED_REQUESTS=0), \
                self.captureOnCommitCallbacks(execute=True):
            Request.garbage_collect(force=True)
        failing.delete.assert_called_once_with('a.prof')
        self.assertFalse(Request.objects.exists())
