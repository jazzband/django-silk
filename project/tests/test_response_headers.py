import json

from django.http import HttpResponse
from django.test import TestCase

from silk.collector import DataCollector
from silk.model_factory import ResponseModelFactory
from silk.models import Request


class ResponseHeadersStorageTest(TestCase):
    def setUp(self):
        DataCollector().request = Request.objects.create()

    def tearDown(self):
        DataCollector().clear()

    def _stored_headers(self, response):
        return json.loads(ResponseModelFactory(response).construct_response_model().encoded_headers)

    def test_two_character_header_values_are_not_split(self):
        response = HttpResponse('x' * 42)
        response['Content-Length'] = '42'
        response['Content-Language'] = 'en'
        headers = self._stored_headers(response)
        self.assertEqual(headers['Content-Length'], '42')
        self.assertEqual(headers['Content-Language'], 'en')
        self.assertNotIn('4', headers)
        self.assertNotIn('e', headers)

    def test_header_values_of_other_lengths_are_stored_as_is(self):
        response = HttpResponse('ok', content_type='text/plain; charset=utf-8')
        response['X-One'] = '1'
        response['X-Empty'] = ''
        headers = self._stored_headers(response)
        self.assertEqual(headers['Content-Type'], 'text/plain; charset=utf-8')
        self.assertEqual(headers['X-One'], '1')
        self.assertEqual(headers['X-Empty'], '')
