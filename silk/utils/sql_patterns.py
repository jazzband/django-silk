"""Aggregate recorded SQL by query shape (pattern) and by calling line (hotspot).

Grouping uses SQLQuery.pattern_hash and SQLQuery.code_location, which are
filled when a query is saved, so everything here is a GROUP BY in the database.
No aggregate touches the SQL text column itself: it is a LOB on Oracle, which
cannot be grouped or compared.
"""
import re
from collections import Counter

import sqlparse
from django.db import connections
from django.db.models import Avg, Count, Max, Min, Sum

from silk.utils import aggregate_cache
from silk.utils.insights import app_frame, repeat_kind, suggest_fix
from silk.utils.prefs import N1_MIN

# A pattern that runs this many times inside one request is flagged as repeating.
# This is the default; each viewer can change it in Settings.
REPEAT_MIN = N1_MIN
P95_SAMPLE = 20000      # newest queries read to estimate each pattern's p95
SLOW_PATTERN_MS = 100   # the "p95 ≥" chip on the SQL page
_TABLE = re.compile(r'\b(?:FROM|INTO|UPDATE)\s+[`"\[]?([\w.]+)', re.I)
_TYPE = re.compile(r'^\s*(SELECT|INSERT|UPDATE|DELETE)\b', re.I)


def sql_type(sql):
    m = _TYPE.match(sql or '')
    return m.group(1).upper() if m else 'OTHER'


def sql_table(sql):
    m = _TABLE.search(sql or '')
    return m.group(1) if m else '?'


def _queries():
    from silk.models import SQLQuery
    return SQLQuery.objects.order_by()


def _repeat_counts(column, repeat_min, queries=None):
    """{value of *column*: number of requests in which it ran repeat_min or more times}.

    Two-level GROUP BY so the database returns one row per value; the
    (column, request_id) index makes the inner grouping cheap. The inner query
    is built by the ORM so blank values are excluded in the backend's own
    terms: Oracle stores '' as NULL, where ``<> ''`` is never true.
    """
    inner = (
        (_queries() if queries is None else queries)
        .filter(request__isnull=False)
        .values(column, 'request_id')
        .annotate(repeats=Count('pk'))
        .filter(repeats__gte=repeat_min)
        .values(column)
    )
    connection = connections[inner.db]
    col = connection.ops.quote_name(column)
    sql, params = inner.query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT t.{col}, COUNT(*) FROM ({sql}) t GROUP BY t.{col}', params)
        return dict(cursor.fetchall())


def repeating_patterns(repeat_min=REPEAT_MIN, hashes=None):
    """{pattern_hash: number of requests in which it ran repeat_min or more times}.

    Pass *hashes* to count only those patterns.
    """
    queries = None if hashes is None else _queries().filter(pattern_hash__in=hashes)
    return _repeat_counts('pattern_hash', repeat_min, queries)


def looping_locations(repeat_min=REPEAT_MIN):
    """{code_location: number of requests in which that line ran repeat_min or more queries}.

    A line that runs several queries in one request sits in a loop: the usual N+1 shape.
    """
    return _repeat_counts('code_location', repeat_min, _queries().exclude(code_location=''))


def _samples(ids):
    rows = _queries().filter(pk__in=ids).values('pk', 'query', 'traceback')
    return {r['pk']: r for r in rows}


def patterns(repeat_min=REPEAT_MIN):
    """One dict per query pattern: calls, timings, requests, table, type, repeat count."""
    rows = list(
        _queries().values('pattern_hash').annotate(
            calls=Count('id'), total=Sum('time_taken'), avg=Avg('time_taken'), max=Max('time_taken'),
            requests=Count('request', distinct=True), sample=Min('id'),
        ).order_by('-total')
    )
    samples = _samples([r['sample'] for r in rows])
    repeats = repeating_patterns(repeat_min)
    for r in rows:
        sql = samples.get(r['sample'], {}).get('query', '')
        r.update(sql=sql, table=sql_table(sql), type=sql_type(sql), repeats=repeats.get(r['pattern_hash'], 0),
                 total=r['total'] or 0, avg=r['avg'] or 0, max=r['max'] or 0)
    return rows


def pattern_list(repeat_min=REPEAT_MIN):
    """patterns() with each row's p95, cached per time bucket for the SQL page and its row clicks."""
    def compute():
        rows = patterns(repeat_min)
        p95 = p95_by_pattern()
        for r in rows:
            r['p95'] = p95.get(r['pattern_hash'], r['avg'])
        return rows
    return aggregate_cache.cached('sqlpatterns', (repeat_min,), compute)


def p95_by_pattern():
    """p95 query time per pattern, over the newest P95_SAMPLE queries (bounded cost on big tables)."""
    by = {}
    for h, t in _queries().order_by('-id').values_list('pattern_hash', 'time_taken')[:P95_SAMPLE]:
        by.setdefault(h, []).append(t or 0)
    out = {}
    for h, vals in by.items():
        vals.sort()
        out[h] = vals[min(len(vals) - 1, int(.95 * len(vals)))]
    return out


def tables(pattern_rows):
    """DB time per table, largest first."""
    by = Counter()
    calls = Counter()
    for p in pattern_rows:
        by[p['table']] += p['total']
        calls[p['table']] += p['calls']
    return [{'table': t, 'total': ms, 'calls': calls[t]} for t, ms in by.most_common()]


def histogram(values, bins=24):
    values = [v for v in values if v is not None]
    if not values:
        return {'bars': [], 'max': 0}
    top = max(values) or 1
    counts = [0] * bins
    for v in values:
        counts[min(bins - 1, int(v / top * bins))] += 1
    peak = max(counts) or 1
    return {'bars': [max(4, round(c / peak * 100)) if c else 0 for c in counts], 'max': top}


def pattern_detail(pattern_hash, repeat_min=REPEAT_MIN):
    """Everything the pattern panel shows, or None if the pattern no longer exists."""
    from silk.models import Request
    qs = _queries().filter(pattern_hash=pattern_hash)
    stats = qs.aggregate(calls=Count('id'), total=Sum('time_taken'), avg=Avg('time_taken'),
                         max=Max('time_taken'), requests=Count('request', distinct=True), sample=Min('id'))
    if not stats['calls']:
        return None
    sample = _samples([stats['sample']])[stats['sample']]
    per_request = list(qs.values('request_id').annotate(n=Count('id')).order_by('-n', '-request_id')[:40])
    reqs = Request.objects.select_related('response').in_bulk([r['request_id'] for r in per_request if r['request_id']])
    occurrences = [{'request': reqs[r['request_id']], 'n': r['n']} for r in per_request if r['request_id'] in reqs]

    top_loc = qs.exclude(code_location='').values('code_location').annotate(n=Count('id')).order_by('-n').first()
    frame = None
    if top_loc:
        tb = qs.filter(code_location=top_loc['code_location']).values_list('traceback', flat=True).first()
        frame = app_frame(tb)

    fix = None
    if occurrences and occurrences[0]['n'] >= repeat_min:
        group = list(qs.filter(request_id=occurrences[0]['request'].pk)[:50])
        fix = suggest_fix(group)
        fix['kind'] = repeat_kind(group)

    return {
        'pattern_hash': pattern_hash,
        'stats': {k: (v or 0) for k, v in stats.items()},
        'sql': sample['query'],
        'formatted': sqlparse.format(sample['query'], reindent=True, keyword_case='upper'),
        'table': sql_table(sample['query']),
        'type': sql_type(sample['query']),
        'frame': frame,
        'fix': fix,
        'hist': histogram(list(qs.values_list('time_taken', flat=True)[:5000])),
        'occurrences': occurrences,
        'repeat_min': repeat_min,
    }


def hotspots(repeat_min=REPEAT_MIN):
    """One dict per calling line: queries, requests, DB time, and whether it runs repeating patterns."""
    rows = list(
        _queries().exclude(code_location='').values('code_location').annotate(
            calls=Count('id'), total=Sum('time_taken'), requests=Count('request', distinct=True), sample=Min('id'),
        ).order_by('-total')
    )
    samples = _samples([r['sample'] for r in rows])
    looping = looping_locations(repeat_min)
    total_all = sum(r['total'] or 0 for r in rows) or 1
    for r in rows:
        frame = app_frame(samples.get(r['sample'], {}).get('traceback', '')) or {}
        r.update(
            total=r['total'] or 0,
            share=(r['total'] or 0) / total_all * 100,
            per_request=r['calls'] / r['requests'] if r['requests'] else r['calls'],
            file=frame.get('file', r['code_location'].rsplit(':', 1)[0]),
            line=frame.get('line', 0),
            func=frame.get('func', ''),
            code=frame.get('code', ''),
            repeats=looping.get(r['code_location'], 0),
        )
    return rows


def hotspot_list(repeat_min=REPEAT_MIN):
    """hotspots(), cached per time bucket for the Hotspots page and its row clicks."""
    return aggregate_cache.cached('hotspots', (repeat_min,), lambda: hotspots(repeat_min))


def hotspot_detail(location, repeat_min=REPEAT_MIN):
    """Queries a calling line runs, the endpoints that reach it, and a likely fix."""
    qs = _queries().filter(code_location=location)
    stats = qs.aggregate(calls=Count('id'), total=Sum('time_taken'), requests=Count('request', distinct=True), sample=Min('id'))
    if not stats['calls']:
        return None
    frame = app_frame(_samples([stats['sample']])[stats['sample']]['traceback']) or {}
    pats = list(qs.values('pattern_hash').annotate(calls=Count('id'), total=Sum('time_taken'), sample=Min('id')).order_by('-total'))
    samples = _samples([p['sample'] for p in pats])
    repeats = repeating_patterns(repeat_min, [p['pattern_hash'] for p in pats])
    for p in pats:
        sample = samples.get(p['sample'], {})
        sql = sample.get('query', '')
        via = (app_frame(sample.get('traceback', '')) or {}).get('via')
        p.update(sql=sql, table=sql_table(sql), type=sql_type(sql), repeats=repeats.get(p['pattern_hash'], 0), total=p['total'] or 0, via=via)
    endpoints = list(qs.values('request__view_name', 'request__path').annotate(n=Count('id')).order_by('-n')[:20])

    fix = None
    worst = next((p for p in pats if p['repeats']), None)
    if worst:
        top = (qs.filter(pattern_hash=worst['pattern_hash']).values('request_id')
               .annotate(n=Count('id')).order_by('-n').first())
        group = list(qs.filter(pattern_hash=worst['pattern_hash'], request_id=top['request_id'])[:50])
        fix = suggest_fix(group)
        fix['kind'] = repeat_kind(group)

    # One line can reach the database through several libraries; name one only when all patterns share it.
    vias = {(p['via']['short'], p['via']['line']) if p['via'] else None for p in pats}
    calls = stats['calls']
    return {
        'location': location,
        'stats': {k: (v or 0) for k, v in stats.items()},
        'per_request': calls / stats['requests'] if stats['requests'] else calls,
        'file': frame.get('file', location.rsplit(':', 1)[0]),
        'line': frame.get('line', 0),
        'func': frame.get('func', ''),
        'code': frame.get('code', ''),
        'via': frame.get('via') if len(vias) == 1 else None,
        'patterns': pats,
        'endpoints': endpoints,
        'fix': fix,
    }
