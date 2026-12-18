import base64
import gzip
import json
import logging
import random
import re
from datetime import timedelta
from uuid import uuid4

import sqlparse
from django.core.files.storage import storages
from django.core.files.storage.handler import InvalidStorageError
from django.db import models, router, transaction
from django.db.models import (
    BooleanField,
    CharField,
    DateTimeField,
    FileField,
    FloatField,
    ForeignKey,
    IntegerField,
    ManyToManyField,
    OneToOneField,
    Sum,
    TextField,
)
from django.utils import timezone
from django.utils.safestring import mark_safe

from silk.config import SilkyConfig
from silk.utils.insights import code_location
from silk.utils.n_plus_one import pattern_hash
from silk.utils.profile_parser import parse_profile

Logger = logging.getLogger('silk.models')

GARBAGE_COLLECT_MODES = ('count', 'time', 'both')


def get_silk_storage():
    """Resolve profiler file storage at use-time (migration-safe callable)."""
    try:
        return storages['SILKY_STORAGE']
    except InvalidStorageError:
        from django.utils.module_loading import import_string
        return import_string(SilkyConfig().SILKY_STORAGE_CLASS)()


# Kept for historical migrations that reference silk.models.silk_storage.
silk_storage = get_silk_storage()


def _delete_files(storage, names):
    for name in names:
        try:
            storage.delete(name)
        except Exception:
            Logger.debug('Could not delete profiler file %s', name, exc_info=True)


# Seperated out so can use in tests w/o models
def _time_taken(start_time, end_time):
    d = end_time - start_time
    return d.seconds * 1000 + d.microseconds / 1000


def time_taken(self):
    return _time_taken(self.start_time, self.end_time)


class CaseInsensitiveDictionary(dict):
    def __getitem__(self, key):
        return super().__getitem__(key.lower())

    def __setitem__(self, key, value):
        super().__setitem__(key.lower(), value)

    def update(self, other=None, **kwargs):
        for k, v in other.items():
            self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def __init__(self, d):
        super().__init__()
        for k, v in d.items():
            self[k] = v


class Request(models.Model):
    id = CharField(max_length=36, default=uuid4, primary_key=True)
    path = CharField(max_length=190, db_index=True)
    query_params = TextField(blank=True, default='')
    raw_body = TextField(blank=True, default='')
    body = TextField(blank=True, default='')
    method = CharField(max_length=10)
    start_time = DateTimeField(default=timezone.now, db_index=True)
    view_name = CharField(
        max_length=190, db_index=True, blank=True,
        default='', null=True
    )
    end_time = DateTimeField(null=True, blank=True)
    time_taken = FloatField(blank=True, null=True)  # milliseconds
    encoded_headers = TextField(blank=True, default='')  # stores json
    meta_time = FloatField(null=True, blank=True)
    meta_num_queries = IntegerField(null=True, blank=True)
    meta_time_spent_queries = FloatField(null=True, blank=True)
    pyprofile = TextField(blank=True, default='')
    # Callable storage keeps migrations stable across project STORAGES settings.
    prof_file = FileField(max_length=300, blank=True, storage=get_silk_storage)

    # Useful method to create shortened copies of strings without losing start and end context
    # Used to ensure path and view_name don't exceed 190 characters
    def _shorten(self, string):
        return f'{string[:94]}...{string[len(string) - 93:]}'

    @property
    def total_meta_time(self):
        return (self.meta_time or 0) + (self.meta_time_spent_queries or 0)

    @property
    def profile_table(self):
        for n, columns in enumerate(parse_profile(self.pyprofile)):
            location = columns[-1]
            if n and '{' not in location:
                r = re.compile(r'^<?(?P<src>.*\.py)>?\:(?P<num>[0-9]+)\((?P<func>.*)\)$')
                m = r.search(location)
                if not m:
                    yield columns
                    continue
                group = m.groupdict()
                src = group['src']
                num = group['num']
                name = 'c%d' % n
                fmt = '<a name={name} href="?pos={n}&file_path={src}&line_num={num}#{name}">{location}</a>'
                rep = fmt.format(**dict(group, **locals()))
                yield columns[:-1] + [mark_safe(rep)]
            else:
                yield columns

    # defined in atomic transaction within SQLQuery save()/delete() as well
    # as in bulk_create of SQLQueryManager
    # TODO: This is probably a bad way to do this, .count() will prob do?
    num_sql_queries = IntegerField(default=0)  # TODO replace with count()

    @property
    def time_spent_on_sql_queries(self):
        """"
        Calculate the total time spent in milliseconds on SQL queries using Django aggregates.
        """
        result = SQLQuery.objects.filter(request=self).aggregate(
            total_time=Sum('time_taken', output_field=FloatField())
        )
        return result['total_time'] or 0.0

    @property
    def headers(self):
        if self.encoded_headers:
            raw = json.loads(self.encoded_headers)
        else:
            raw = {}

        return CaseInsensitiveDictionary(raw)

    @property
    def content_type(self):
        return self.headers.get('content-type', None)

    @classmethod
    def garbage_collect(cls, force=False, keep_pk=None):
        """ Remove Request/Responses according to SILKY_GARBAGE_COLLECT_MODE.

        'count' (default) keeps the newest SILKY_MAX_RECORDED_REQUESTS rows,
        'time' keeps rows from the last SILKY_MAX_RECORDED_TIME minutes, and
        'both' applies each strategy. Time-based collection is deterministic;
        the SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT sampling only applies to
        count-based collection. The row keep_pk (the request being recorded)
        is never deleted. Note that multiple in-flight requests may call this
        at once causing a double collection. """
        mode = SilkyConfig().SILKY_GARBAGE_COLLECT_MODE
        if mode not in GARBAGE_COLLECT_MODES:
            # An unrecognised mode must not silently disable collection, or
            # the tables grow without bound.
            Logger.warning(
                "Unknown SILKY_GARBAGE_COLLECT_MODE %r; falling back to 'count'.",
                mode,
            )
            mode = 'count'

        if mode in ('time', 'both'):
            cls._garbage_collect_by_time(keep_pk)

        if mode in ('count', 'both'):
            check_percent = SilkyConfig().SILKY_MAX_RECORDED_REQUESTS_CHECK_PERCENT
            check_percent /= 100.0
            if check_percent < random.random() and not force:
                return
            # A forced run (command, settings page) is an explicit "keep N", so
            # it leaves no headroom for requests recorded before the next run.
            cls._garbage_collect_by_count(0 if force else check_percent, keep_pk)

    @classmethod
    def _garbage_collect_by_count(cls, check_percent, keep_pk=None):
        max_requests = max(SilkyConfig().SILKY_MAX_RECORDED_REQUESTS or 0, 0)
        target_count = max_requests

        # Since garbage collection is probabilistic, the target count is
        # lowered to leave room for the requests recorded before the next
        # collection, unless that headroom would use up the whole cap.
        if check_percent > 0:
            headroom = int(1 / check_percent)
            if headroom < max_requests:
                target_count -= headroom

        candidates = cls.objects.exclude(pk=keep_pk) if keep_pk is not None else cls.objects.all()
        if target_count == 0:
            cls._delete_requests(candidates)
            return

        try:
            time_cutoff = cls.objects.order_by(
                '-start_time'
            ).values_list(
                'start_time',
                flat=True
            )[target_count]
        except IndexError:
            return

        cls._delete_requests(candidates.filter(start_time__lte=time_cutoff))

    @classmethod
    def _garbage_collect_by_time(cls, keep_pk=None):
        max_time = SilkyConfig().SILKY_MAX_RECORDED_TIME
        # A negative window would put the cutoff in the future and delete
        # every row, so treat it as disabled alongside None/0.
        if not max_time or max_time < 0:
            return
        cutoff = timezone.now() - timedelta(minutes=max_time)
        candidates = cls.objects.filter(start_time__lt=cutoff)
        if keep_pk is not None:
            candidates = candidates.exclude(pk=keep_pk)
        cls._delete_requests(candidates)

    @classmethod
    def _delete_requests(cls, queryset):
        """Delete the requests and, once the deletion commits, their .prof files."""
        prof_files = []
        if SilkyConfig().SILKY_PYTHON_PROFILER_BINARY:
            prof_files = list(queryset.exclude(prof_file='').values_list('prof_file', flat=True))
        queryset.delete()
        if prof_files:
            storage = cls._meta.get_field('prof_file').storage
            transaction.on_commit(
                lambda: _delete_files(storage, prof_files),
                using=router.db_for_write(cls),
            )

    def save(self, *args, **kwargs):
        # sometimes django requests return the body as 'None'
        if self.raw_body is None:
            self.raw_body = ''

        if self.body is None:
            self.body = ''

        if self.end_time and self.start_time:
            interval = self.end_time - self.start_time
            self.time_taken = interval.total_seconds() * 1000

        # We can't save if either path or view_name exceed 190 characters
        if self.path and len(self.path) > 190:
            self.path = self._shorten(self.path)

        if self.view_name and len(self.view_name) > 190:
            self.view_name = self._shorten(self.view_name)

        adding = self._state.adding
        super().save(*args, **kwargs)
        # Collect once per recorded request, when its row is created; the
        # updates that follow (query count, end time) must not repeat it.
        if adding:
            Request.garbage_collect(force=False, keep_pk=self.pk)


class Response(models.Model):
    id = CharField(max_length=36, default=uuid4, primary_key=True)
    request = OneToOneField(
        Request, related_name='response', db_index=True,
        on_delete=models.CASCADE,
    )
    status_code = IntegerField()
    raw_body = TextField(blank=True, default='')
    body = TextField(blank=True, default='')
    encoded_headers = TextField(blank=True, default='')

    @property
    def content_type(self):
        return self.headers.get('content-type', None)

    @property
    def headers(self):
        if self.encoded_headers:
            raw = json.loads(self.encoded_headers)
        else:
            raw = {}
        return CaseInsensitiveDictionary(raw)

    @property
    def raw_body_decoded(self):
        raw_body = base64.b64decode(self.raw_body)
        if self.headers.get('content-encoding') == 'gzip':
            try:
                return gzip.decompress(raw_body)
            except (OSError, EOFError):
                # Malformed gzip payloads must not crash the raw view;
                # fall back to the still-compressed body.
                return raw_body
        return raw_body


# TODO rewrite docstring
class SQLQueryManager(models.Manager):
    def bulk_create(self, objs, *args, **kwargs):
        """ensure that num_sql_queries remains consistent. Bulk create does not call
        the model save() method and hence we must add this logic here too"""
        objs = list(objs)
        with transaction.atomic(using=router.db_for_write(SQLQuery)):
            new_per_request = {}
            for obj in objs:
                obj.prepare_save(count_in_request=False)
                if not obj.pk and obj.request_id is not None:
                    request = obj.request
                    new_per_request.setdefault(id(request), [request, 0])[1] += 1
            for request, count in new_per_request.values():
                request.num_sql_queries += count
                request.save(update_fields=['num_sql_queries'])

            return super().bulk_create(objs, *args, **kwargs)


class SQLQuery(models.Model):
    query = TextField()
    start_time = DateTimeField(null=True, blank=True, default=timezone.now)
    end_time = DateTimeField(null=True, blank=True)
    time_taken = FloatField(blank=True, null=True)  # milliseconds
    identifier = IntegerField(default=-1)
    request = ForeignKey(
        Request, related_name='queries', null=True,
        blank=True, db_index=True, on_delete=models.CASCADE,
    )
    traceback = TextField()
    analysis = TextField(null=True, blank=True)
    # Filled on save so the SQL and Hotspots pages can GROUP BY in the database
    # instead of normalising every recorded query in Python.
    # db_default keeps the columns optional for writers that do not know them,
    # such as django-silk after a downgrade.
    pattern_hash = CharField(max_length=40, blank=True, default='', db_default='')
    code_location = CharField(max_length=300, blank=True, default='', db_default='')
    objects = SQLQueryManager()

    class Meta:
        indexes = [
            # Each serves lookups on its first column and the "does it repeat inside one
            # request?" two-level GROUP BY, which reads (column, request) straight from the index.
            models.Index(fields=['pattern_hash', 'request'], name='silk_sqlq_pattern_req_idx'),
            models.Index(fields=['code_location', 'request'], name='silk_sqlq_location_req_idx'),
        ]

    # TODO docstring
    @property
    def traceback_ln_only(self):
        return '\n'.join(self.traceback.split('\n')[::2])

    @property
    def formatted_query(self):
        return sqlparse.format(self.query, reindent=True, keyword_case='upper')

    @property
    def num_joins(self):
        parsed_query = sqlparse.parse(self.query)
        count = 0
        for statement in parsed_query:
            count += sum(map(lambda t: t.match(sqlparse.tokens.Keyword, r'\.*join\.*', regex=True), statement.flatten()))
        return count

    @property
    def first_keywords(self):
        parsed_query = sqlparse.parse(self.query)
        keywords = []
        for statement in parsed_query[0].tokens:
            if not statement.is_keyword:
                break
            keywords.append(statement.value)
        return ' '.join(keywords)

    @property
    def tables_involved(self):
        """
        A really another rudimentary way to work out tables involved in a
        query.
        TODO: Can probably parse the SQL using sqlparse etc and pull out table
        info that way?
        """
        components = [x.strip() for x in self.query.split()]
        tables = []

        for idx, component in enumerate(components):
            # TODO: If django uses aliases on column names they will be falsely
            # identified as tables...
            if (
                component.lower() == "from"
                or component.lower() == "join"
                or component.lower() == "as"
                or component.lower() == "update"
            ):
                try:
                    _next = components[idx + 1]
                    if not _next.startswith('('):  # Subquery
                        stripped = _next.strip().strip(',')

                        if stripped:
                            tables.append(stripped)
                except IndexError:  # Reach the end
                    pass
        return tables

    def prepare_save(self, count_in_request=True):
        if not self.pattern_hash:
            self.pattern_hash = pattern_hash(self.query)
        if not self.code_location:
            self.code_location = code_location(self.traceback)
        if self.end_time and self.start_time:
            interval = self.end_time - self.start_time
            self.time_taken = interval.total_seconds() * 1000

        if count_in_request and not self.pk:
            if self.request:
                self.request.num_sql_queries += 1
                self.request.save(update_fields=['num_sql_queries'])

    def save(self, *args, **kwargs):
        with transaction.atomic(using=router.db_for_write(self)):
            self.prepare_save()
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic(using=router.db_for_write(self)):
            self.request.num_sql_queries -= 1
            self.request.save()
            super().delete(*args, **kwargs)


class BaseProfile(models.Model):
    name = CharField(max_length=300, blank=True, default='')
    start_time = DateTimeField(default=timezone.now)
    end_time = DateTimeField(null=True, blank=True)
    request = ForeignKey(
        Request, null=True, blank=True, db_index=True,
        on_delete=models.CASCADE,
    )
    time_taken = FloatField(blank=True, null=True)  # milliseconds

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.end_time and self.start_time:
            interval = self.end_time - self.start_time
            self.time_taken = interval.total_seconds() * 1000
        super().save(*args, **kwargs)


class Profile(BaseProfile):
    file_path = CharField(max_length=300, blank=True, default='')
    line_num = IntegerField(null=True, blank=True)
    end_line_num = IntegerField(null=True, blank=True)
    func_name = CharField(max_length=300, blank=True, default='')
    exception_raised = BooleanField(default=False)
    queries = ManyToManyField(SQLQuery, related_name='profiles', db_index=True)
    dynamic = BooleanField(default=False)

    @property
    def is_function_profile(self):
        return self.func_name is not None

    @property
    def is_context_profile(self):
        return self.func_name is None

    @property
    def time_spent_on_sql_queries(self):
        """
        Calculate the total time spent in milliseconds on SQL queries using Django aggregates.
        """
        result = self.queries.aggregate(
            total_time=Sum('time_taken', output_field=FloatField())
        )
        return result['total_time'] or 0.0
