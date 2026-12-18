import linecache
import logging
import os
import sys
import traceback

from django.core.exceptions import EmptyResultSet
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_str

from silk.collector import DataCollector
from silk.config import SilkyConfig

Logger = logging.getLogger('silk.sql')

_TEMPLATE_BASE = os.path.join('django', 'template', 'base.py')
_TAG = {'VAR': '{{ %s }}', 'BLOCK': '{%% %s %%}'}


def _template_frame(frame):
    """A traceback entry for the template line a Node.render_annotated frame is rendering, or ''.

    Django's template engine is library code, so without this a query run by
    {{ obj.customer.name }} is blamed on the view's render() call. Every parsed
    node carries its origin (the template file) and token (with its line).
    """
    code = frame.f_code
    if code.co_name != 'render_annotated' or not code.co_filename.endswith(_TEMPLATE_BASE):
        return ''
    node = frame.f_locals.get('self')
    origin, token = getattr(node, 'origin', None), getattr(node, 'token', None)
    name, lineno = getattr(origin, 'name', ''), getattr(token, 'lineno', None)
    if not name or name.startswith('<') or not lineno:
        return ''
    source = _TAG.get(token.token_type.name, '%s') % token.contents
    return '  File "%s", line %d, in template\n    %s\n' % (name, lineno, ' '.join(source.split()))


def _jinja2_frame(frame):
    """A traceback entry with the template line for a frame of a compiled Jinja2 template, or ''.

    Jinja2 runs templates as generated Python whose frames carry the template's
    file name but the generated code's line number, so the line and source
    shown would be wrong without mapping them back.
    """
    template = frame.f_globals.get('__jinja_template__')
    filename = getattr(template, 'filename', None)
    if not filename:
        return ''
    lineno = template.get_corresponding_lineno(frame.f_lineno)
    return '  File "%s", line %d, in template\n    %s\n' % (filename, lineno, linecache.getline(filename, lineno).strip())


def _safe(entry_for, frame):
    """entry_for(frame), or '' if it fails: reading template state must never break the query being recorded."""
    try:
        return entry_for(frame)
    except Exception:
        return ''


def _stack():
    """The caller's stack formatted like traceback.format_stack(), innermost call first, with template lines."""
    out = []
    for frame, lineno in traceback.walk_stack(sys._getframe(1)):
        jinja2 = _safe(_jinja2_frame, frame)
        if jinja2:
            out.append(jinja2)
            continue
        out.append(_safe(_template_frame, frame))
        out.extend(traceback.StackSummary.extract([(frame, lineno)]).format())
    return ''.join(out)


def _should_wrap(sql_query):
    if not DataCollector().request:
        return False

    for ignore_str in SilkyConfig().SILKY_IGNORE_QUERIES:
        if ignore_str in sql_query:
            return False
    return True


def _unpack_explanation(result):
    for row in result:
        if not isinstance(row, str):
            yield ' '.join(str(c) for c in row)
        else:
            yield row


def _is_select(q):
    return q.lstrip(' (').upper().startswith('SELECT')


def _explain_query(connection, q, params):
    if connection.features.supports_explaining_query_execution:
        if SilkyConfig().SILKY_ANALYZE_QUERIES:
            # Work around some DB engines not supporting analyze option
            try:
                prefix = connection.ops.explain_query_prefix(
                    analyze=True, **(SilkyConfig().SILKY_EXPLAIN_FLAGS or {})
                )
            except ValueError as error:
                error_str = str(error)
                if error_str.startswith("Unknown options:"):
                    Logger.warning(
                        "Database does not support analyzing queries with provided params. %s."
                        "SILKY_ANALYZE_QUERIES option will be ignored",
                        error_str
                    )
                    prefix = connection.ops.explain_query_prefix()
                else:
                    raise error
        else:
            prefix = connection.ops.explain_query_prefix()

        # currently we cannot use explain() method
        # for queries other than `select`
        if q.upper().startswith(prefix.upper()):
            # to avoid "EXPLAIN EXPLAIN", do not add prefix
            prefixed_query = q
        else:
            prefixed_query = f"{prefix} {q}"
        with connection.cursor() as cur:
            cur.execute(prefixed_query, params)
            result = _unpack_explanation(cur.fetchall())
            return '\n'.join(result)
    return None


def _safe_explain_query(connection, q, params):
    """EXPLAIN output for a SELECT that already ran, or None. Never raises.

    EXPLAIN ANALYZE executes the statement again, so writes are never
    explained. In a transaction the EXPLAIN runs in a savepoint: on PostgreSQL
    a failed statement aborts the whole transaction, which would make the
    host's next query fail.
    """
    if not SilkyConfig().SILKY_EXPLAIN_QUERIES or not _is_select(q):
        return None
    try:
        if connection.needs_rollback:
            return None
        if connection.features.uses_savepoints and not connection.get_autocommit():
            with transaction.atomic(using=connection.alias):
                return _explain_query(connection, q, params)
        return _explain_query(connection, q, params)
    except Exception:
        Logger.debug('Could not explain query %s', q, exc_info=True)
        return None


def execute_sql(self, *args, **kwargs):
    """wrapper around real execute_sql in order to extract information"""
    if DataCollector().request is None:
        return self._execute_sql(*args, **kwargs)

    try:
        q, params = self.as_sql()
        if not q:
            raise EmptyResultSet
    except EmptyResultSet:
        try:
            result_type = args[0]
        except IndexError:
            result_type = kwargs.get('result_type', 'multi')
        if result_type == 'multi':
            return iter([])
        else:
            return
    try:
        sql_query = q % tuple(force_str(param) for param in params)
    except UnicodeDecodeError:
        # Sometimes `force_str` can still raise a UnicodeDecodeError
        # Reference: https://github.com/jazzband/django-silk/issues?q=encoding
        # This could log a warning but given this is run in the hot path, logging could be too expensive.
        return self._execute_sql(*args, **kwargs)
    if _should_wrap(sql_query):
        tb = _stack()
        query_dict = {
            'query': sql_query,
            'start_time': timezone.now(),
            'traceback': tb
        }
        succeeded = False
        try:
            result = self._execute_sql(*args, **kwargs)
            succeeded = True
            return result
        finally:
            query_dict['end_time'] = timezone.now()
            request = DataCollector().request
            if request:
                query_dict['request'] = request
            if getattr(self.query.model, '__module__', '') != 'silk.models':
                if succeeded:
                    query_dict['analysis'] = _safe_explain_query(self.connection, q, params)
                DataCollector().register_query(query_dict)
            else:
                DataCollector().register_silk_query(query_dict)
    return self._execute_sql(*args, **kwargs)
