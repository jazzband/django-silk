"""One N+1 definition for every page, computed in the database, and aggregates that stay cheap on big tables."""
import pickle
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from silk.models import Request, SQLQuery
from silk.request_filters import NPlusOneFilter
from silk.utils import aggregate_cache, quick_views, sql_patterns
from silk.utils.insights import request_insights
from silk.utils.n_plus_one import (
    detect_n_plus_one,
    detect_n_plus_one_in_db,
    fingerprint_query,
)
from silk.utils.summary_data import repeating_request_ids

from .factories import RequestMinFactory, SQLQueryFactory


def _sql(captured):
    """Captured SQL with MySQL's backtick quoting turned into the standard double quotes."""
    return captured['sql'].replace('`', '"')


STACK = '''  File "/venv/lib/python3.12/site-packages/django/db/backends/utils.py", line 100, in execute
    return self.cursor.execute(sql)
  File "/app/shop/views.py", line {line}, in product_list
    names.append(Product.objects.get(pk=p.pk).name)
'''
BUCKET = 1_000_000 * aggregate_cache.BUCKET_SECONDS


def at(seconds):
    return mock.patch('silk.utils.aggregate_cache.time.time', return_value=BUCKET + seconds)


def old_n_plus_one_ids(repeat_min):
    """The N+1 set as NPlusOneFilter computed it before: every query's text fingerprinted in Python."""
    buckets = {}
    for rid, sql in SQLQuery.objects.filter(request__isnull=False).values_list('request_id', 'query'):
        fp = fingerprint_query(sql)
        buckets.setdefault(rid, {}).setdefault(fp, 0)
        buckets[rid][fp] += 1
    return {rid for rid, fps in buckets.items() if any(n >= repeat_min for n in fps.values())}


def record(request, sqls, line=1):
    start = request.start_time or timezone.now()
    for i, sql in enumerate(sqls):
        SQLQueryFactory(request=request, query=sql, time_taken=1 + i, traceback=STACK.format(line=line),
                        start_time=start + timedelta(milliseconds=i), end_time=start + timedelta(milliseconds=i + 1))


def lookup(table, i):
    return f'SELECT "{table}"."name" FROM "{table}" WHERE "{table}"."id" = {i}'


def seed():
    """Clear N+1s, borderline cases one under the threshold, duplicates, clean requests and profile-only queries."""
    def req(path, n):
        return RequestMinFactory(path=path, start_time=timezone.now(), time_taken=50, num_sql_queries=n)
    reqs = {}
    reqs['n1_5'] = req('/n1-5/', 5)
    record(reqs['n1_5'], [lookup('shop_product', i) for i in range(5)])
    reqs['n1_3'] = req('/n1-3/', 4)
    record(reqs['n1_3'], [lookup('shop_brand', i) for i in range(3)] + ['SELECT 1'])
    reqs['borderline'] = req('/two/', 3)
    record(reqs['borderline'], [lookup('shop_brand', i) for i in range(2)] + [lookup('shop_tag', 1)])
    reqs['dup'] = req('/dup/', 3)
    record(reqs['dup'], ['SELECT COUNT(*) FROM "shop_cart"'] * 3)
    reqs['two_shapes'] = req('/mixed/', 4)
    record(reqs['two_shapes'], [lookup('shop_a', 1), lookup('shop_a', 2), lookup('shop_b', 1), lookup('shop_b', 2)])
    reqs['clean'] = req('/clean/', 2)
    record(reqs['clean'], ['SELECT 1', 'SELECT "x"."id" FROM "x"'])
    reqs['none'] = req('/no-sql/', 0)
    for i in range(6):  # recorded by a profile outside any request
        SQLQueryFactory(request=None, query=lookup('shop_orphan', i))
    return reqs


class TestOneDefinition(TestCase):
    def setUp(self):
        self.reqs = seed()

    def test_new_set_equals_the_old_fingerprint_set_at_every_threshold(self):
        for n in (2, 3, 4, 5, 6, 50):
            with self.subTest(repeat_min=n):
                old = old_n_plus_one_ids(n)
                filtered = set(NPlusOneFilter(str(n)).contribute_to_query_set(Request.objects.all())
                               .values_list('pk', flat=True))
                self.assertEqual(filtered, old)
                self.assertEqual(repeating_request_ids(n), {str(pk) for pk in old})
                self.assertEqual(quick_views.nav_counts(1000, n)['n1'], len(old))

    def test_the_seeded_cases_land_where_expected(self):
        def ids(*names):
            return {str(self.reqs[name].pk) for name in names}
        self.assertEqual(old_n_plus_one_ids(3), ids('n1_5', 'n1_3', 'dup'))
        self.assertEqual(old_n_plus_one_ids(2), ids('n1_5', 'n1_3', 'dup', 'borderline', 'two_shapes'))

    def test_requests_page_count_and_badges_match_the_old_set(self):
        old = old_n_plus_one_ids(2)
        self.client.cookies['silky-n1-min'] = '2'
        resp = self.client.get(reverse('silk:requests') + '?quick=n1')
        self.assertEqual({r.pk for r in resp.context['results']}, old)
        self.assertEqual(resp.context['stats']['n1'], len(old))
        self.assertTrue(all(r.has_n1 for r in resp.context['results']))

        resp = self.client.get(reverse('silk:requests'))
        self.assertEqual({r.pk for r in resp.context['results'] if r.has_n1}, old)

    def test_sql_tab_groups_match_the_python_grouping(self):
        for request in self.reqs.values():
            queries = SQLQuery.objects.filter(request=request)
            with self.subTest(path=request.path):
                old = detect_n_plus_one(list(queries))
                new = detect_n_plus_one_in_db(queries)
                self.assertEqual(new.flagged_query_ids, old.flagged_query_ids)
                self.assertEqual(sorted((g.count, g.total_time_taken) for g in new.groups),
                                 sorted((g.count, g.total_time_taken) for g in old.groups))


class TestNoQueryTextReadForNPlusOne(TestCase):
    def test_filter_adds_a_subquery_instead_of_reading_rows(self):
        seed()
        with self.assertNumQueries(0):
            qs = NPlusOneFilter('3').contribute_to_query_set(Request.objects.all())
        with self.assertNumQueries(1):
            self.assertEqual(len(qs), 3)

    def test_requests_page_with_the_n1_view_reads_no_sql_text(self):
        seed()
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse('silk:requests') + '?quick=n1')
        self.assertEqual(resp.status_code, 200)
        text_reads = [_sql(q) for q in ctx.captured_queries if '"silk_sqlquery"."query"' in _sql(q)]
        self.assertEqual(text_reads, [])


class TestTimeBucketCache(TestCase):
    def test_cached_within_the_bucket_even_when_new_queries_arrive(self):
        reqs = seed()
        with at(0):
            repeating_request_ids(3)
            quick_views.nav_counts(1000, 3)
        record(reqs['clean'], [lookup('shop_late', i) for i in range(3)])
        with at(aggregate_cache.BUCKET_SECONDS - 1), self.assertNumQueries(0):
            self.assertNotIn(str(reqs['clean'].pk), repeating_request_ids(3))
            self.assertEqual(quick_views.nav_counts(1000, 3)['n1'], 3)
        with at(aggregate_cache.BUCKET_SECONDS):
            self.assertIn(str(reqs['clean'].pk), repeating_request_ids(3))
            self.assertEqual(quick_views.nav_counts(1000, 3)['n1'], 4)

    def test_key_names_the_database_alias_and_the_bucket(self):
        with at(0):
            key = aggregate_cache.bucket_key('n1ids', 3)
        with at(aggregate_cache.BUCKET_SECONDS):
            later = aggregate_cache.bucket_key('n1ids', 3)
        self.assertIn(':default:', key)
        self.assertNotEqual(key, later)

    def test_large_id_sets_are_cached_and_oversized_values_are_not(self):
        compute = mock.Mock(return_value={f'{i:032x}' for i in range(15000)})
        with at(0):
            aggregate_cache.cached('big', (), compute)
            aggregate_cache.cached('big', (), compute)
        self.assertEqual(compute.call_count, 1)

        huge = 'x' * (aggregate_cache.MAX_BYTES + 1)
        self.assertGreater(len(pickle.dumps(huge)), aggregate_cache.MAX_BYTES)
        compute = mock.Mock(return_value=huge)
        with at(0):
            aggregate_cache.cached('huge', (), compute)
            aggregate_cache.cached('huge', (), compute)
        self.assertEqual(compute.call_count, 2)


class TestRowClicksReuseTheList(TestCase):
    def setUp(self):
        reqs = seed()
        record(reqs['n1_5'], [lookup('shop_loop', i) for i in range(4)], line=79)

    def _click(self, url):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url, HTTP_HX_REQUEST='true')
        self.assertEqual(resp.status_code, 200)
        return [_sql(q) for q in ctx.captured_queries]

    def test_sql_pattern_click_runs_only_panel_queries(self):
        url = reverse('silk:sql')
        with at(0):
            self.client.get(url)
            sqls = self._click(url + '?p=' + SQLQuery.objects.first().pattern_hash)
        self.assertEqual([s for s in sqls if 'LIMIT 20000' in s], [], 'p95 sample recomputed')
        self.assertEqual([s for s in sqls if 'FROM (SELECT' in s], [], 'repeat counts recomputed')
        self.assertEqual([s for s in sqls if 'GROUP BY' in s and '"pattern_hash" =' not in s], [],
                         'pattern list recomputed')

    def test_hotspot_click_counts_repeats_only_for_its_patterns(self):
        url = reverse('silk:hotspots')
        loc = SQLQuery.objects.exclude(code_location='').values_list('code_location', flat=True).first()
        with at(0):
            self.client.get(url)
            sqls = self._click(url + '?loc=' + loc)
        repeats = [s for s in sqls if 'FROM (SELECT' in s]
        self.assertEqual(len(repeats), 1)
        self.assertIn('"pattern_hash" IN (', repeats[0])


class TestBlankCodeLocation(TestCase):
    def test_blank_locations_are_not_counted_as_a_loop(self):
        req = RequestMinFactory()
        for i in range(4):
            SQLQueryFactory(request=req, query=lookup('shop_x', i), traceback='')
        record(req, [lookup('shop_y', i) for i in range(4)], line=12)
        self.assertEqual(sql_patterns.looping_locations(3), {'/app/shop/views.py:12': 1})

    def test_blank_check_holds_where_empty_strings_are_null(self):
        """Oracle stores '' as NULL, so ``code_location <> ''`` is never true there."""
        req = RequestMinFactory()
        record(req, [lookup('shop_y', i) for i in range(4)], line=12)
        with mock.patch.object(connection.features, 'interprets_empty_strings_as_nulls', True), \
                CaptureQueriesContext(connection) as ctx:
            sql_patterns.looping_locations(3)
        (sql,) = [_sql(q) for q in ctx.captured_queries]
        self.assertNotIn("<> ''", sql)
        self.assertIn('"code_location" IS NULL', sql)


class TestRequestQueriesLoadOnlyWhatIsShown(TestCase):
    def _request(self, n):
        req = RequestMinFactory(start_time=timezone.now(), time_taken=500, num_sql_queries=n)
        record(req, [lookup('shop_item', i) for i in range(n)])
        return req

    def _render(self, url, **headers):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url, **headers)
        self.assertEqual(resp.status_code, 200)
        return resp, [_sql(q) for q in ctx.captured_queries]

    def test_panel_reads_tracebacks_only_for_shown_queries(self):
        req = self._request(150)
        resp, sqls = self._render(reverse('silk:request_detail', args=[req.pk]), HTTP_HX_REQUEST='true')
        self.assertEqual(len(resp.context['queries']), 100)
        with_tb = [s for s in sqls if '"silk_sqlquery"."traceback"' in s]
        self.assertEqual(len(with_tb), 1, with_tb)
        self.assertIn('"silk_sqlquery"."id" IN (', with_tb[0])
        self.assertTrue(resp.context['insights']['repeated'][0]['frame'])

    def test_panel_query_count_does_not_grow_with_queries(self):
        small, large = self._request(10), self._request(150)
        _, few = self._render(reverse('silk:request_detail', args=[small.pk]), HTTP_HX_REQUEST='true')
        _, many = self._render(reverse('silk:request_detail', args=[large.pk]), HTTP_HX_REQUEST='true')
        self.assertEqual(len(few), len(many))

    def test_insights_match_with_tracebacks_deferred(self):
        req = self._request(12)
        full = request_insights(req, list(SQLQuery.objects.filter(request=req)))
        lazy = list(SQLQuery.objects.filter(request=req).defer('traceback'))
        with self.assertNumQueries(1 + 1):  # tracebacks in one batch, plus the endpoint's usual numbers
            deferred = request_insights(req, lazy)
        self.assertEqual(deferred['repeated'], full['repeated'])
        self.assertEqual([s['frame'] for s in deferred['slowest']], [s['frame'] for s in full['slowest']])

    def test_sql_tab_reads_one_page_without_tracebacks(self):
        req = self._request(30)
        resp, sqls = self._render(reverse('silk:request_sql', args=[req.pk]) + '?per_page=5')
        self.assertEqual(len(resp.context['items']), 5)
        self.assertEqual(len(resp.context['n_plus_one_ids']), 30)
        self.assertEqual(resp.context['n_plus_one'].groups[0].count, 30)
        self.assertEqual([s for s in sqls if '"silk_sqlquery"."traceback"' in s], [])
        listing = [s for s in sqls if '"silk_sqlquery"."query"' in s and 'LIMIT' in s]
        self.assertTrue(any('LIMIT 5' in s for s in listing), listing)
