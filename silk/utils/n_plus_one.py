import hashlib
import re

# Only replace single-quoted string *literals* (values).
# Double-quoted identifiers like "table"."column" are kept intact
# so the fingerprint remains human-readable for grouping.
_RE_STRINGS    = re.compile(r"'[^']*'")
_RE_NUMBERS    = re.compile(r'\b\d+\b')
_RE_WHITESPACE = re.compile(r'\s+')


def fingerprint_query(sql: str) -> str:
    s = _RE_STRINGS.sub('?', sql)
    s = _RE_NUMBERS.sub('?', s)
    return _RE_WHITESPACE.sub(' ', s).strip().lower()


def pattern_hash(sql: str) -> str:
    """Stable id for a query's shape: SHA-1 of its fingerprint (values replaced by ?)."""
    return hashlib.sha1(fingerprint_query(sql or '').encode('utf-8')).hexdigest()


class NPlusOneGroup:
    __slots__ = ('fingerprint', 'queries', 'count', 'representative', 'total_time_taken')

    def __init__(self, fingerprint, queries):
        self.fingerprint = fingerprint
        self.queries = queries
        self.count = len(queries)
        self.representative = queries[0]
        self.total_time_taken = sum(q.time_taken for q in queries)


class NPlusOneResult:
    __slots__ = ('groups', 'flagged_query_ids', 'has_n_plus_one')

    def __init__(self, groups):
        self.groups = groups
        self.flagged_query_ids = {q.pk for g in groups for q in g.queries}
        self.has_n_plus_one = bool(groups)


def detect_n_plus_one(queries, threshold=3) -> NPlusOneResult:
    buckets = {}
    for q in queries:
        buckets.setdefault(fingerprint_query(q.query), []).append(q)
    flagged = [NPlusOneGroup(fp, qs) for fp, qs in buckets.items() if len(qs) >= threshold]
    flagged.sort(key=lambda g: g.count, reverse=True)
    return NPlusOneResult(flagged)


class RepeatedPattern:
    __slots__ = ('count', 'total_time_taken', 'representative')

    def __init__(self, count, total_time_taken, representative):
        self.count = count
        self.total_time_taken = total_time_taken
        self.representative = representative


class RepeatedPatterns:
    __slots__ = ('groups', 'flagged_query_ids', 'has_n_plus_one')

    def __init__(self, groups, flagged_query_ids):
        self.groups = groups
        self.flagged_query_ids = flagged_query_ids
        self.has_n_plus_one = bool(groups)


def detect_n_plus_one_in_db(queries, threshold=3):
    """detect_n_plus_one for a SQLQuery queryset, grouped by pattern_hash in the database.

    Reads one row per repeated shape, its representative's SQL and the ids of
    the flagged queries, instead of every query with its traceback.
    """
    from django.db.models import Count, Min, Sum

    queries = queries.order_by()
    rows = list(
        queries.values('pattern_hash')
        .annotate(count=Count('pk'), total=Sum('time_taken'), first=Min('pk'))
        .filter(count__gte=threshold)
        .order_by('-count', 'first')
    )
    if not rows:
        return RepeatedPatterns([], set())
    reps = queries.model.objects.using(queries.db).only('pk', 'query', 'pattern_hash').in_bulk([r['first'] for r in rows])
    groups = [RepeatedPattern(r['count'], r['total'] or 0, reps[r['first']]) for r in rows]
    flagged = set(queries.filter(pattern_hash__in=[r['pattern_hash'] for r in rows]).values_list('pk', flat=True))
    return RepeatedPatterns(groups, flagged)
