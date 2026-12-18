import inspect
import logging
import threading
import time
import traceback
from functools import wraps

from django.apps import apps
from django.conf import settings
from django.utils import timezone

from silk.collector import DataCollector
from silk.config import SilkyConfig
from silk.models import _time_taken

logger = logging.getLogger('silk.profiling.profiler')


# noinspection PyPep8Naming
class silk_meta_profiler:
    """Used in the profiling of Silk itself."""

    def __init__(self):
        super().__init__()
        self.start_time = None

    @property
    def _should_meta_profile(self):
        return SilkyConfig().SILKY_META

    def __enter__(self):
        if self._should_meta_profile:
            self.start_time = timezone.now()

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._should_meta_profile:
            end_time = timezone.now()
            exception_raised = exc_type is not None
            if exception_raised:
                logger.error('Exception when performing meta profiling, dumping trace below')
                traceback.print_exception(exc_type, exc_val, exc_tb)
            request = getattr(DataCollector().local, 'request', None)
            if request:
                curr = request.meta_time or 0
                request.meta_time = curr + _time_taken(self.start_time, end_time)

    def __call__(self, target):
        if self._should_meta_profile:
            def wrapped_target(*args, **kwargs):
                request = DataCollector().request
                if request:
                    start_time = timezone.now()
                    result = target(*args, **kwargs)
                    end_time = timezone.now()
                    curr = request.meta_time or 0
                    request.meta_time = curr + _time_taken(start_time, end_time)
                else:
                    result = target(*args, **kwargs)
                return result

            return wrapped_target
        return target


class _PerThread:
    """An instance attribute kept per thread, so one silk_profile shared by threads never mixes their profiles."""

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        return getattr(obj._local, self.name, None)

    def __set__(self, obj, value):
        setattr(obj._local, self.name, value)


# noinspection PyPep8Naming
class silk_profile:
    profile = _PerThread()
    _queries_before = _PerThread()
    _queries_after = _PerThread()

    def __init__(self, name=None, _dynamic=False):
        super().__init__()
        self._local = threading.local()
        self.name = name
        self._dynamic = _dynamic

    def _query_identifiers_from_collector(self):
        return [*DataCollector().queries]

    def _start_queries(self):
        """record queries that have been executed before profiling began"""
        self._queries_before = self._query_identifiers_from_collector()

    def _end_queries(self):
        """record queries that have been executed after profiling has finished"""
        self._queries_after = self._query_identifiers_from_collector()

    def __enter__(self):
        self.profile = None
        if not self._silk_installed():
            logger.warning('Cannot execute silk_profile as silk is not installed correctly.')
            return
        if not self._should_profile():
            return
        with silk_meta_profiler():
            self._start_queries()
            if not self.name:
                raise ValueError('silk_profile used as a context manager must have a name')
            frame = inspect.currentframe()
            frames = inspect.getouterframes(frame)
            outer_frame = frames[1]
            path = outer_frame[1]
            line_num = outer_frame[2]
            request = DataCollector().request
            self.profile = {
                'name': self.name,
                'file_path': path,
                'line_num': line_num,
                'dynamic': self._dynamic,
                'request': request,
                'start_time': timezone.now(),
            }

    @staticmethod
    def _request_still_active(profile):
        # The request may have ended while the profiled code ran (a streamed
        # response): its collector state is gone, so there is nothing to attach to.
        return DataCollector().request is profile['request']

    def _finalise_queries(self):
        assert self.profile, 'no profile was created'
        if not self._request_still_active(self.profile):
            return
        self._end_queries()
        diff = set(self._queries_after).difference(set(self._queries_before))
        self.profile['queries'] = diff
        DataCollector().register_profile(self.profile)

    # noinspection PyUnusedLocal
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.profile is None:
            return
        with silk_meta_profiler():
            exception_raised = exc_type is not None
            self.profile['exception_raised'] = exception_raised
            self.profile['end_time'] = timezone.now()
            self._finalise_queries()

    def _silk_installed(self):
        middlewares = getattr(settings, 'MIDDLEWARE', [])
        if not middlewares:
            middlewares = []
        middleware_installed = SilkyConfig().SILKY_MIDDLEWARE_CLASS in middlewares
        return apps.is_installed('silk') and middleware_installed

    def _should_profile(self):
        return DataCollector().request is not None

    def __call__(self, target):
        if self._silk_installed():
            def decorator(view_func):
                @wraps(view_func)
                def wrapped_target(*args, **kwargs):
                    if not self._should_profile():
                        return target(*args, **kwargs)
                    with silk_meta_profiler():
                        try:
                            func_code = target.__code__
                        except AttributeError:
                            raise NotImplementedError('Profile not implemented to decorate type %s' % target.__class__.__name__)
                        line_num = func_code.co_firstlineno
                        file_path = func_code.co_filename
                        func_name = target.__name__
                        if not self.name:
                            self.name = func_name
                        profile = {
                            'func_name': func_name,
                            'name': self.name,
                            'file_path': file_path,
                            'line_num': line_num,
                            'dynamic': self._dynamic,
                            'start_time': timezone.now(),
                            'request': DataCollector().request
                        }
                        queries_before = self._query_identifiers_from_collector()
                    try:
                        result = target(*args, **kwargs)
                    except Exception:
                        profile['exception_raised'] = True
                        raise
                    finally:
                        with silk_meta_profiler():
                            profile['end_time'] = timezone.now()
                            if self._request_still_active(profile):
                                queries_after = self._query_identifiers_from_collector()
                                profile['queries'] = set(queries_after).difference(queries_before)
                                DataCollector().register_profile(profile)
                    return result

                return wrapped_target

            return decorator(target)
        else:
            logger.warning('Cannot execute silk_profile as silk is not installed correctly.')
            return target

    def distinct_queries(self):
        return [x for x in self._queries_after if x not in self._queries_before]


@silk_profile()
def blah():
    time.sleep(1)


if __name__ == '__main__':
    blah()
