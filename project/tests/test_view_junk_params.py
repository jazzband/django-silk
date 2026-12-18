"""Every silk URL, hit with junk query parameters by a logged-in superuser, must not answer 5xx.

One client is used throughout, so a bad value that a view saves to the session also
reaches every later request.
"""
import cProfile
import os
import tempfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import TestCase
from django.urls import URLPattern, reverse
from django.utils import timezone

from silk import urls as silk_urls
from silk.config import SilkyConfig
from silk.models import Profile, Request, Response, SQLQuery

# Tried one parameter at a time on every URL.
CORE_JUNK = ['abc', '-1', '2026-02-30T10:00', '["x"]']
# Tried as the value of every parameter at once; real enum values reach deeper branches.
JUNK_VALUES = CORE_JUNK + [
    '0', '/dev/zero', '1e999', 'nan', '99999999999999999999', '', '0001-01-01T00:00', '9999-12-31T23:59', 'not-a-date',
    '[1, 2]', '{"field": 1}', '[{"field": "path", "dir": "SIDEWAYS"}]', 'null', '{',
    '../../etc/hosts', "' OR 1=1 --", '<script>', 'response', 'raw', 'cprofile', 'Time',
]

# Every query parameter a silk view reads (rg "GET.get" silk/views silk/utils).
PARAMS = [
    'all', 'b', 'c', 'cs', 'cutoff', 'ep', 'file_path', 'func_name', 'line_num', 'loc', 'name', 'order_by',
    'order_dir', 'p', 'page', 'path', 'per_page', 'pos', 'q', 'quick', 'repeating', 'show', 'slow', 'sort',
    'sort_criteria', 'subtyp', 'tab', 'table', 'typ', 'type', 'view', 'view_style', 'a0', 'a1', 'b0', 'b1',
]

POST_FIELDS = {
    'filter-overalltime-typ': 'OverallTimeFilter', 'filter-overalltime-value': 'abc',
    'filter-seconds-typ': 'SecondsFilter', 'filter-seconds-value': 'abc',
    'filter-status_code-typ': 'MultiStatusCodeFilter', 'filter-status_code-value': '["x"]',
    'filter-method-typ': 'MultiMethodFilter', 'filter-method-value': '{',
    'filter-numqueriesfilter-typ': 'NumQueriesFilter', 'filter-numqueriesfilter-value': 'zz',
    'filter-bogus-typ': 'NoSuchFilter', 'filter-bogus-value': '1',
    'sort_criteria': '["x"]', 'show': 'abc', 'view_style': 'nope',
}


def _stats_bytes():
    with tempfile.NamedTemporaryFile(delete=False) as f:
        pass
    try:
        cProfile.run('1+1', f.name)
        with open(f.name, 'rb') as stats:
            return stats.read()
    finally:
        os.unlink(f.name)


class TestJunkParams(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('junk', 'junk@example.com', 'pw')
        now = timezone.now()
        tb = f'  File "{__file__}", line 10, in setUpTestData\n    x()\n'
        cls.req = Request.objects.create(path='/shop/', method='GET', view_name='shop:list', time_taken=50,
                                         num_sql_queries=1, start_time=now - timedelta(hours=1))
        cls.req.prof_file.save('junk.prof', ContentFile(_stats_bytes()), save=True)
        cls.addClassCleanup(cls.req.prof_file.storage.delete, cls.req.prof_file.name)
        Response.objects.create(request=cls.req, status_code=200, body='ok')
        cls.other = Request.objects.create(path='/wp-login.php', method='POST', view_name=None, time_taken=5,
                                           start_time=now - timedelta(hours=30))
        cls.query = SQLQuery.objects.create(request=cls.req, query='SELECT "a"."id" FROM "a" WHERE "a"."id" = 1',
                                            traceback=tb, time_taken=3)
        cls.profile = Profile.objects.create(name='block', request=cls.req, file_path=__file__, line_num=1)

    def setUp(self):
        cfg = SilkyConfig()
        saved = {k: cfg.attrs.get(k) for k in ('SILKY_AUTHENTICATION', 'SILKY_AUTHORISATION')}
        for k in saved:
            setattr(cfg, k, True)
            cfg.attrs[k] = True
        self.addCleanup(self._restore, saved)
        self.client.force_login(self.user)

    def _restore(self, saved):
        cfg = SilkyConfig()
        for k, v in saved.items():
            setattr(cfg, k, v)
            cfg.attrs[k] = v

    def _urls(self, request_id=None):
        kwargs = {'request_id': request_id or self.req.pk, 'a_id': self.other.pk, 'b_id': self.req.pk,
                  'sql_id': self.query.pk, 'profile_id': self.profile.pk}
        urls = []
        for pattern in silk_urls.urlpatterns:
            self.assertIsInstance(pattern, URLPattern)
            if pattern.name == 'cleardb':
                continue
            names = pattern.pattern.converters.keys()
            urls.append(reverse(f'silk:{pattern.name}', kwargs={k: kwargs[k] for k in names}))
        return urls

    def assertNot5xx(self, response, label):
        self.assertLess(response.status_code, 500, label)

    def test_every_url_with_one_junk_param(self):
        for url in self._urls():
            for param in PARAMS:
                for value in CORE_JUNK:
                    label = f'GET {url}?{param}={value!r}'
                    with self.subTest(label):
                        self.assertNot5xx(self.client.get(url, {param: value}), label)
            with self.subTest(f'GET {url} after junk'):
                self.assertNot5xx(self.client.get(url), url)

    def test_every_url_with_all_junk_params(self):
        # self.other has no Response, no queries and no profile file.
        for url in self._urls() + self._urls(self.other.pk):
            for value in JUNK_VALUES:
                for headers in ({}, {'HX-Request': 'true'}):
                    label = f'GET {url} all={value!r} {headers}'
                    with self.subTest(label):
                        self.assertNot5xx(self.client.get(url, {p: value for p in PARAMS}, headers=headers), label)

    def test_post_forms_with_junk(self):
        for name in ('requests', 'profiling'):
            url = reverse(f'silk:{name}')
            with self.subTest(url):
                self.assertNot5xx(self.client.post(url, POST_FIELDS), url)
                self.assertNot5xx(self.client.get(url), url)

    def test_clear_db_with_junk(self):
        url = reverse('silk:cleardb')
        self.assertNot5xx(self.client.get(url, {p: 'abc' for p in PARAMS}), url)
        self.assertNot5xx(self.client.post(url, {'older_than': 'abc', 'keep': '["x"]'}), url)
