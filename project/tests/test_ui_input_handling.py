import datetime
import json
import os
import tempfile
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from silk.models import Profile, Request, SQLQuery
from silk.templatetags import silk_filters
from silk.utils import compare
from silk.views import code as code_view
from silk.views.requests import SESSION_KEY_SORT


def unresolved(path='/wp-login.php', hours_ago=1, ms=5, view_name=None):
    return Request.objects.create(path=path, method='GET', view_name=view_name, time_taken=ms,
                                  start_time=timezone.now() - timedelta(hours=hours_ago))


class TestUnresolvedEndpoints(TestCase):
    """Paths that never resolved store view_name NULL; they must still match their endpoint."""

    def test_compare_pick_renders_for_null_view_name(self):
        unresolved(hours_ago=2)
        unresolved(hours_ago=1)
        response = self.client.get(reverse('silk:compare_pick'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/wp-login.php')

    def test_endpoint_q_matches_null_and_empty_view_names(self):
        unresolved(view_name=None)
        unresolved(view_name='')
        unresolved(view_name='named:view')
        self.assertEqual(Request.objects.filter(compare.endpoint_q('/wp-login.php')).count(), 2)

    def test_siblings_count_unresolved_requests(self):
        old, new = unresolved(hours_ago=2), unresolved(hours_ago=1)
        sib = compare.siblings(new)
        self.assertEqual((sib['position'], sib['count'], str(sib['older'])), (2, 2, str(old.pk)))

    def test_request_detail_links_previous_unresolved_request(self):
        old, new = unresolved(hours_ago=2), unresolved(hours_ago=1)
        response = self.client.get(reverse('silk:request_detail', args=[new.pk]))
        self.assertEqual(str(response.context['previous_id']), str(old.pk))

    def test_range_compare_scoped_to_unresolved_path(self):
        unresolved(hours_ago=30)
        unresolved(hours_ago=5)
        now = timezone.now()
        data = compare.compare_ranges((now - timedelta(hours=48), now - timedelta(hours=24)),
                                      (now - timedelta(hours=24), now), ep='/wp-login.php')
        self.assertEqual((data['A']['n'], data['B']['n']), (1, 1))


class TestRequestsSessionPoisoning(TestCase):
    def setUp(self):
        Request.objects.create(path='/a', method='GET', view_name='a', time_taken=5)

    def test_bad_show_is_not_saved(self):
        self.assertEqual(self.client.get(reverse('silk:requests') + '?show=abc').status_code, 200)
        self.assertEqual(self.client.get(reverse('silk:requests')).status_code, 200)

    def test_bad_sort_criteria_is_not_saved(self):
        self.assertEqual(self.client.get(reverse('silk:requests'), {'sort_criteria': '["x"]'}).status_code, 200)
        self.assertNotIn(SESSION_KEY_SORT, self.client.session)
        self.assertEqual(self.client.get(reverse('silk:requests')).status_code, 200)

    def test_poisoned_session_falls_back_to_defaults(self):
        session = self.client.session
        session['request_filters'] = {'show': 'abc', 'view_style': 'x'}
        session[SESSION_KEY_SORT] = ['x', {'field': 'nope'}, 5]
        session.save()
        response = self.client.get(reverse('silk:requests'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['per_page'], 25)
        self.assertEqual(response.context['sort_list'], [{'field': 'start_time', 'dir': 'DESC'}])

    def test_valid_sort_criteria_is_kept(self):
        sort = [{'field': 'time_taken', 'dir': 'ASC'}, {'field': 'bogus', 'dir': 'DESC'}]
        response = self.client.get(reverse('silk:requests'), {'sort_criteria': json.dumps(sort)})
        self.assertEqual(response.context['sort_list'], [{'field': 'time_taken', 'dir': 'ASC'}])

    def test_bad_sort_criteria_post_is_ignored(self):
        response = self.client.post(reverse('silk:requests'), {'sort_criteria': '[1, 2]', 'show': 'zz'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(reverse('silk:requests')).status_code, 200)


class TestSourceReads(TestCase):
    def test_profile_detail_ignores_file_path_param(self):
        profile = Profile.objects.create(name='x')
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as f:
            f.write('SECRET = 1\n')
        self.addCleanup(os.unlink, f.name)
        real_open = open
        with mock.patch('builtins.open', side_effect=real_open) as spy:
            response = self.client.get(reverse('silk:profile_detail', args=[profile.pk]),
                                       {'pos': 1, 'file_path': f.name, 'line_num': 1})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(f.name, [c.args[0] for c in spy.call_args_list if c.args])

    def test_profile_detail_missing_param_file_is_not_a_500(self):
        profile = Profile.objects.create(name='x')
        response = self.client.get(reverse('silk:profile_detail', args=[profile.pk]),
                                   {'pos': 1, 'file_path': '/nonexistent/file.py', 'line_num': 1})
        self.assertEqual(response.status_code, 200)

    def test_profile_detail_context_has_file_path_and_line_num(self):
        profile = Profile.objects.create(name='x', file_path='/gone/app.py', line_num=7)
        response = self.client.get(reverse('silk:profile_detail', args=[profile.pk]))
        self.assertEqual((response.context['file_path'], response.context['line_num']), ('/gone/app.py', 7))
        self.assertContains(response, 'could not be read')

    def test_profile_detail_unreadable_source(self):
        with tempfile.NamedTemporaryFile('wb', suffix='.py', delete=False) as f:
            f.write(b'\xff\xfe\x00bad')
        self.addCleanup(os.unlink, f.name)
        profile = Profile.objects.create(name='x', file_path=f.name, line_num=1)
        self.assertEqual(self.client.get(reverse('silk:profile_detail', args=[profile.pk])).status_code, 200)

    def test_sql_detail_source_missing_on_this_host(self):
        req = Request.objects.create(path='/a', method='GET', view_name='a', time_taken=5)
        tb = '  File "/gone/app/views.py", line 10, in index\n    list(x)\n'
        q = SQLQuery.objects.create(request=req, query='SELECT 1', traceback=tb)
        response = self.client.get(reverse('silk:request_sql_detail', args=[req.pk, q.pk]),
                                   {'pos': 1, 'file_path': '/gone/app/views.py', 'line_num': 10})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'not available on this host')

    def test_code_reads_at_most_the_cap(self):
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as f:
            f.write('x' * 5000)
        self.addCleanup(os.unlink, f.name)
        with mock.patch.object(code_view, 'MAX_SOURCE_CHARS', 100):
            actual, lines = code_view._code(f.name, 1)
        self.assertEqual(len(lines[0]), 100)

    def test_code_unreadable_returns_nothing(self):
        self.assertEqual(code_view._code('/nonexistent/file.py', 1), ([], []))


class TestBadInputIsNot500(TestCase):
    def test_profiling_unknown_order_by(self):
        Profile.objects.create(name='x')
        self.assertEqual(self.client.get(reverse('silk:profiling'), {'order_by': 'zzz'}).status_code, 200)

    def test_call_graph_bad_cutoff(self):
        req = Request.objects.create(path='/a', method='GET', prof_file='x.prof')
        response = self.client.get(reverse('silk:request_profile_dot', args=[req.pk]), {'cutoff': 'abc'})
        self.assertEqual(response.status_code, 400)

    def test_raw_response_without_response(self):
        req = Request.objects.create(path='/a', method='GET')
        response = self.client.get(reverse('silk:raw', args=[req.pk]), {'typ': 'response', 'subtyp': 'raw'})
        self.assertEqual(response.status_code, 404)

    def test_compare_impossible_date_falls_back(self):
        Request.objects.create(path='/a', method='GET', view_name='a', time_taken=5)
        params = {'a0': '2026-02-30T10:00', 'a1': '2026-03-01T10:00', 'b0': '2026-03-01T10:00', 'b1': '2026-03-02T10:00'}
        self.assertEqual(self.client.get(reverse('silk:compare'), params).status_code, 200)


class TestCompareRangesCap(TestCase):
    def test_per_request_figures_use_the_same_requests(self):
        now = timezone.now()
        a = (now - timedelta(hours=48), now - timedelta(hours=24))
        b = (now - timedelta(hours=24), now)
        Request.objects.create(path='/s/', method='GET', view_name='s', time_taken=5, start_time=now - timedelta(hours=30))
        for i in range(4):
            r = Request.objects.create(path='/s/', method='GET', view_name='s', time_taken=5, num_sql_queries=1,
                                       start_time=now - timedelta(hours=1, minutes=i))
            SQLQuery.objects.create(request=r, query='SELECT "t"."id" FROM "t" WHERE "t"."id" = %d' % i, time_taken=10)
        with mock.patch.object(compare, 'MAX_ROWS', 2):
            data = compare.compare_ranges(a, b)
        self.assertEqual(data['B']['db'], 10)
        (pattern,) = data['patterns']
        self.assertEqual(pattern['b'], 1)


class TestComparePickQueries(TestCase):
    def test_constant_query_count(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                eps = compare.endpoints_with_history()
            return len(ctx.captured_queries), eps

        for i in range(3):
            unresolved(path=f'/p{i}/', hours_ago=2)
            unresolved(path=f'/p{i}/', hours_ago=1)
        few, _ = count()
        for i in range(3, 12):
            unresolved(path=f'/p{i}/', hours_ago=2)
            unresolved(path=f'/p{i}/', hours_ago=1)
        many, eps = count()
        self.assertEqual(few, many)
        self.assertLessEqual(many, 2)
        self.assertEqual(len(eps), 12)

    def test_pairs_are_the_latest_two(self):
        Request.objects.create(path='/x/1', method='GET', view_name='x', start_time=timezone.now() - timedelta(hours=3))
        mid = Request.objects.create(path='/x/2', method='GET', view_name='x', start_time=timezone.now() - timedelta(hours=2))
        new = Request.objects.create(path='/x/3', method='GET', view_name='x', start_time=timezone.now() - timedelta(hours=1))
        unresolved(hours_ago=1)
        (ep,) = compare.endpoints_with_history()
        self.assertEqual((ep['key'], ep['count'], str(ep['a']), str(ep['b'])), ('x', 3, str(mid.pk), str(new.pk)))

    def test_search_filters_endpoints(self):
        for _ in range(2):
            unresolved(path='/alpha/')
            unresolved(path='/beta/')
        self.assertEqual([e['key'] for e in compare.endpoints_with_history('alp')], ['/alpha/'])


class TestLocalDate(TestCase):
    @override_settings(TIME_ZONE='Asia/Kolkata')
    @freeze_time('2026-03-01 20:00:00')
    def test_today_uses_local_date(self):
        # 20:00 UTC is 01:30 on 2 March in Kolkata, so a local 01:00 time is today.
        dt = timezone.localtime().replace(hour=1, minute=0, second=0, microsecond=0)
        self.assertEqual(silk_filters._silk_date_time(dt), '01:00:00.000')

    @override_settings(TIME_ZONE='America/Los_Angeles')
    @freeze_time('2026-03-02 05:00:00')
    def test_yesterday_local_shows_the_date(self):
        # 05:00 UTC on 2 March is 21:00 on 1 March in Los Angeles; 2 March local is tomorrow there.
        dt = timezone.localtime().replace(hour=21, minute=0, second=0, microsecond=0)
        self.assertEqual(silk_filters._silk_date_time(dt), '21:00:00.000')

    @override_settings(USE_TZ=False)
    def test_naive_datetimes(self):
        now = datetime.datetime.now()
        self.assertEqual(silk_filters._silk_date_time(now), silk_filters._process_microseconds(now.strftime('%H:%M:%S.%f')))


class TestDeadUnsafeHelpersRemoved(TestCase):
    def test_filters_are_not_registered(self):
        for name in ('filepath_urlify', 'silk_json'):
            with self.subTest(name=name):
                self.assertNotIn(name, silk_filters.register.filters)


class TestFilterTypeLookup(TestCase):
    """Filter type names come from POST data and the session; only filter classes may resolve."""

    def test_only_filter_classes_resolve(self):
        from silk.request_filters import FilterValidationError, SecondsFilter, filter_class_for
        self.assertIs(filter_class_for('SecondsFilter'), SecondsFilter)
        for name in ('BaseFilter', '_get_module', 'json', 'logger', 'filters_from_request', '', None, 42):
            with self.assertRaises(FilterValidationError, msg=repr(name)):
                filter_class_for(name)

    def test_from_dict_rejects_non_filter_names(self):
        from silk.request_filters import BaseFilter, FilterValidationError
        with self.assertRaises(FilterValidationError):
            BaseFilter.from_dict({'typ': 'json', 'value': 'x'})

    def test_parsers_skip_unknown_types(self):
        from silk.request_filters import filters_from_data
        data = {'filter-a-typ': 'json', 'filter-a-value': 'os', 'filter-b': 'x',
                'filter-c-typ': 'SecondsFilter', 'filter-c-value': '1'}
        filters = filters_from_data(data)
        self.assertEqual(list(filters), ['c'])
