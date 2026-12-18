import json
from unittest.mock import Mock

from django.test import RequestFactory, TestCase

from silk.config import SilkyConfig
from silk.middleware import silky_reverse
from silk.model_factory import RequestModelFactory

HTTP_CONTENT_TYPE = 'content-type'
CLEANSED = RequestModelFactory.CLEANSED_SUBSTITUTE
DEFAULT_SENSITIVE_KEYS = {'username', 'api', 'token', 'key', 'secret', 'password', 'signature'}
DEFAULT_HIDE_COOKIES = True


class MaskCredentialsInFormsTest(TestCase):
    def tearDown(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = DEFAULT_SENSITIVE_KEYS

    def _mask(self, value):
        return RequestModelFactory(None)._mask_credentials(value)

    def test_mask_credentials_preserves_single_insensitive_values(self):
        body = "foo=public"
        expected = "foo=public"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_masks_sensitive_values(self):
        body = "password=secret"
        expected = f"password={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_masks_multiple_sensitive_values(self):
        body = "password=mypassword&secret=mysecret"
        expected = f"password={CLEANSED}&secret={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_masks_sensitive_values_between_insensitive_values(self):
        body = "public1=foo&password=secret&public2=bar"
        expected = f"public1=foo&password={CLEANSED}&public2=bar"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_preserves_insensitive_values_between_sensitive_values(self):
        body = "password=1&foo=public&secret=2"
        expected = f"password={CLEANSED}&foo=public&secret={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_is_case_insensitive(self):
        body = "UsErNaMe=secret"
        expected = f"UsErNaMe={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_handles_prefixes(self):
        body = "prefixed-username=secret"
        expected = f"prefixed-username={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_handles_suffixes(self):
        body = "username-with-suffix=secret"
        expected = f"username-with-suffix={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_handles_regex_characters(self):
        body = "password=secret++"
        expected = f"password={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_handles_complex_cases(self):
        body = "foo=public&prefixed-uSeRname-with-suffix=secret&bar=public"
        expected = f"foo=public&prefixed-uSeRname-with-suffix={CLEANSED}&bar=public"
        self.assertEqual(expected, self._mask(body))

    def test_mask_credentials_masks_sensitive_values_listed_in_settings(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = {"foo"}
        body = "foo=hidethis"
        expected = f"foo={CLEANSED}"
        self.assertEqual(expected, self._mask(body))

    def test_sensitive_values_remain_unmasked_with_empty_settings(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = {}
        body = "foo=hidethis"
        expected = "foo=hidethis"
        self.assertEqual(expected, self._mask(body))


class MaskCredentialsInJsonTest(TestCase):
    def tearDown(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = DEFAULT_SENSITIVE_KEYS

    def _mask(self, value):
        return RequestModelFactory(None)._mask_credentials(json.dumps(value))

    def test_mask_credentials_preserves_single_insensitive_values(self):
        self.assertIn("public", self._mask({"foo": "public"}))

    def test_mask_credentials_preserves_insensitive_values_in_presence_of_sensitive(self):
        self.assertIn("public", self._mask({"password": "secret", "foo": "public"}))

    def test_mask_credentials_masks_sensitive_values(self):
        self.assertNotIn("secret", self._mask({"password": "secret"}))

    def test_mask_credentials_masks_sensitive_values_in_presence_of_regular(self):
        self.assertNotIn("secret", self._mask({"foo": "public", "password": "secret"}))

    def test_mask_credentials_is_case_insensitive(self):
        self.assertNotIn("secret", self._mask({"UsErNaMe": "secret"}))

    def test_mask_credentials_handles_prefixes(self):
        self.assertNotIn("secret", self._mask({"prefixed-username": "secret"}))

    def test_mask_credentials_handles_suffixes(self):
        self.assertNotIn("secret", self._mask({"username-with-suffix": "secret"}))

    def test_mask_credentials_handles_complex_cases(self):
        self.assertNotIn("secret", self._mask({
            "foo": "public",
            "prefixed-uSeRname-with-suffix": "secret"
        }))

    def test_mask_credentials_in_nested_data_structures(self):
        self.assertNotIn("secret", self._mask({
            "foo": "public",
            "nested": {
                "prefixed-uSeRname-with-suffix": "secret",
            },
        }))

    def test_mask_credentials_masks_sensitive_values_listed_in_settings(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = {"foo"}
        self.assertNotIn("hidethis", self._mask({"foo": "hidethis"}))

    def test_sensitive_values_remain_unmasked_with_empty_settings(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = {}
        self.assertIn("hidethis", self._mask({"foo": "hidethis"}))


class TestEncodingForRequests(TestCase):
    """
    Check that the RequestModelFactory masks sensitive data
    """

    def tearDown(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = DEFAULT_SENSITIVE_KEYS
        SilkyConfig().SILKY_HIDE_COOKIES = DEFAULT_HIDE_COOKIES

    def test_password_in_body(self):
        mock_request = Mock()
        mock_request.headers = {HTTP_CONTENT_TYPE: 'text/plain'}
        mock_request.body = 'username=test_username&unmasked=testunmasked&password=testpassword'
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        body, raw_body = factory.body()

        self.assertIn('testunmasked', raw_body)
        self.assertNotIn('test_username', raw_body)
        self.assertNotIn('testpassword', raw_body)
        self.assertNotIn('test_username', body)
        self.assertNotIn('testpassword', body)

    def test_password_in_json(self):
        mock_request = Mock()
        mock_request.headers = {HTTP_CONTENT_TYPE: 'application/json; charset=UTF-8'}
        d = {'x': 'testunmasked', 'username': 'test_username', 'password': 'testpassword',
             'prefixed-secret': 'testsecret'}
        mock_request.body = json.dumps(d)
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        body, raw_body = factory.body()
        self.assertIn('testunmasked', raw_body)
        self.assertNotIn('test_username', raw_body)
        self.assertNotIn('testpassword', raw_body)
        self.assertNotIn('testsecret', raw_body)
        self.assertNotIn('test_username', body)
        self.assertNotIn('testpassword', body)
        self.assertNotIn('testsecret', body)

        for datum in [json.loads(body), json.loads(raw_body)]:
            self.assertEqual(datum['username'], RequestModelFactory.CLEANSED_SUBSTITUTE)
            self.assertEqual(datum['password'], RequestModelFactory.CLEANSED_SUBSTITUTE)
            self.assertEqual(datum['prefixed-secret'], RequestModelFactory.CLEANSED_SUBSTITUTE)
            self.assertEqual(datum['x'], 'testunmasked')

    def test_password_in_batched_json(self):
        mock_request = Mock()
        mock_request.headers = {HTTP_CONTENT_TYPE: 'application/json; charset=UTF-8'}
        d = [
            {'x': 'testunmasked', 'username': 'test_username', 'password': 'testpassword'},
            {'x': 'testunmasked', 'username': 'test_username', 'password': 'testpassword'}
        ]
        mock_request.body = json.dumps(d)
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        body, raw_body = factory.body()
        self.assertIn('testunmasked', raw_body)
        self.assertNotIn('test_username', raw_body)
        self.assertNotIn('testpassword', raw_body)
        self.assertNotIn('test_username', body[0])
        self.assertNotIn('testpassword', body[0])
        self.assertNotIn('test_username', body[1])
        self.assertNotIn('testpassword', body[1])

        for data in [json.loads(body), json.loads(raw_body)]:
            for datum in data:
                self.assertEqual(datum['username'], RequestModelFactory.CLEANSED_SUBSTITUTE)
                self.assertEqual(datum['password'], RequestModelFactory.CLEANSED_SUBSTITUTE)
                self.assertEqual(datum['x'], 'testunmasked')

    def test_authorization_header(self):
        mock_request = Mock()
        mock_request.headers = {'authorization': 'secret'}
        mock_request.body = ''
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        headers = factory.encoded_headers()
        json_headers = json.loads(headers)

        self.assertIn('authorization', json_headers)
        self.assertEqual(json_headers['authorization'], RequestModelFactory.CLEANSED_SUBSTITUTE)

    def test_hide_cookies(self):
        SilkyConfig().SILKY_HIDE_COOKIES = True
        mock_request = Mock()
        mock_request.headers = {'Cookie': 'secret'}
        mock_request.body = ''
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        headers = factory.encoded_headers()
        json_headers = json.loads(headers)

        self.assertIn('cookie', json_headers)
        self.assertEqual(json_headers['cookie'], RequestModelFactory.CLEANSED_SUBSTITUTE)

    def test_no_hide_cookies(self):
        SilkyConfig().SILKY_HIDE_COOKIES = False
        mock_request = Mock()
        mock_request.headers = {'Cookie': 'Cookies!!!'}
        mock_request.body = ''
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        headers = factory.encoded_headers()
        json_headers = json.loads(headers)

        self.assertIn('cookie', json_headers)
        self.assertEqual(json_headers['cookie'], 'Cookies!!!')

    def test_hide_sensitive_headers(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = ["foo", "bar"]
        mock_request = Mock()
        mock_request.headers = {'FOO': 'secret', 'BAR': 'secret', 'BAZ': 'not-secret'}
        mock_request.body = ''
        mock_request.get = mock_request.headers.get
        factory = RequestModelFactory(mock_request)
        headers = factory.encoded_headers()
        json_headers = json.loads(headers)

        self.assertIn('foo', json_headers)
        self.assertIn('bar', json_headers)
        self.assertIn('baz', json_headers)
        self.assertEqual(json_headers['foo'], RequestModelFactory.CLEANSED_SUBSTITUTE)
        self.assertEqual(json_headers['bar'], RequestModelFactory.CLEANSED_SUBSTITUTE)
        self.assertEqual(json_headers['baz'], 'not-secret')


class MaskHeadersBySubstringTest(TestCase):
    def tearDown(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = DEFAULT_SENSITIVE_KEYS
        SilkyConfig().SILKY_HIDE_COOKIES = DEFAULT_HIDE_COOKIES

    def _headers(self, **extra):
        request = RequestFactory().get('/', **extra)
        return json.loads(RequestModelFactory(request).encoded_headers())

    def test_masks_headers_whose_name_contains_a_sensitive_key(self):
        headers = self._headers(
            HTTP_X_API_KEY='sk_live_abc',
            HTTP_X_AUTH_TOKEN='tok_abc',
            HTTP_X_CSRFTOKEN='csrf_abc',
            HTTP_X_CLIENT_SECRET='secret_abc',
            HTTP_X_HUB_SIGNATURE='sig_abc',
            HTTP_PROXY_AUTHORIZATION='Basic abc',
        )
        for name in ('x-api-key', 'x-auth-token', 'x-csrftoken', 'x-client-secret',
                     'x-hub-signature', 'proxy-authorization'):
            self.assertEqual(headers[name], CLEANSED, name)
        self.assertNotIn('_abc', json.dumps(headers))

    def test_keeps_common_non_secret_headers(self):
        values = {
            'HTTP_ACCEPT': 'text/html',
            'HTTP_ACCEPT_ENCODING': 'gzip',
            'HTTP_ACCEPT_LANGUAGE': 'nl-BE',
            'HTTP_USER_AGENT': 'curl/8.0',
            'HTTP_HOST': 'example.com',
            'HTTP_REFERER': 'https://example.com/',
            'HTTP_CACHE_CONTROL': 'no-cache',
            'HTTP_X_FORWARDED_FOR': '10.0.0.1',
            'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest',
            'HTTP_CONNECTION': 'keep-alive',
            'CONTENT_TYPE': 'application/json',
            'CONTENT_LENGTH': '12',
        }
        headers = self._headers(**values)
        for meta_key, value in values.items():
            name = meta_key.removeprefix('HTTP_').replace('_', '-').lower()
            self.assertEqual(headers[name], value, name)

    def test_authorization_and_cookie_masked_even_without_sensitive_keys(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = set()
        SilkyConfig().SILKY_HIDE_COOKIES = True
        headers = self._headers(HTTP_AUTHORIZATION='Bearer abc', HTTP_COOKIE='sessionid=abc',
                                HTTP_X_API_KEY='visible')
        self.assertEqual(headers['authorization'], CLEANSED)
        self.assertEqual(headers['cookie'], CLEANSED)
        self.assertEqual(headers['x-api-key'], 'visible')


class MaskQueryParamsTest(TestCase):
    def tearDown(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = DEFAULT_SENSITIVE_KEYS

    def _query_params(self, path):
        return json.loads(RequestModelFactory(RequestFactory().get(path)).query_params())

    def test_masks_sensitive_query_params(self):
        params = self._query_params('/x/?token=abc123&password=hunter2&API_KEY=k1&page=2&q=cows')
        self.assertEqual(params['token'], CLEANSED)
        self.assertEqual(params['password'], CLEANSED)
        self.assertEqual(params['API_KEY'], CLEANSED)
        self.assertEqual(params['page'], '2')
        self.assertEqual(params['q'], 'cows')

    def test_query_params_unmasked_with_empty_settings(self):
        SilkyConfig().SILKY_SENSITIVE_KEYS = set()
        params = self._query_params('/x/?token=abc123')
        self.assertEqual(params['token'], 'abc123')

    def test_request_detail_curl_and_client_code_do_not_leak_query_secrets(self):
        request_model = RequestModelFactory(
            RequestFactory().get('/x/?token=abc123&password=hunter2&page=2')
        ).construct_request_model()
        self.assertNotIn('hunter2', request_model.query_params)
        self.assertNotIn('abc123', request_model.query_params)

        response = self.client.get(silky_reverse('request_detail', kwargs={'request_id': request_model.id}))
        self.assertEqual(response.status_code, 200)
        self.assertIn('curl', response.context)
        self.assertIn('client', response.context)
        for code in (response.context['curl'], response.context['client']):
            self.assertNotIn('hunter2', code)
            self.assertNotIn('abc123', code)
            self.assertIn('page', code)
