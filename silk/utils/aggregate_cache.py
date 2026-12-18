"""Short-lived cache for aggregates over the whole Silk tables.

Keys hold the database alias Django's router reads Silk models from and the
current time bucket, so a cached value is never older than BUCKET_SECONDS and
a request recorded now shows up once the bucket turns over. Keying on table
contents instead (the newest id, say) misses on every view under live traffic.
"""
import hashlib
import pickle
import time

from django.core.cache import cache

BUCKET_SECONDS = 30
MAX_BYTES = 900 * 1024  # memcached refuses items over 1 MB by default


def bucket_key(name, *parts):
    from silk.models import SQLQuery

    alias = SQLQuery.objects.db
    bucket = int(time.time() // BUCKET_SECONDS)
    digest = hashlib.sha1(repr(parts).encode('utf-8')).hexdigest()[:20]
    return f'silky:{name}:{alias}:{bucket}:{digest}'


def cached(name, parts, compute):
    """compute(), cached for the current time bucket unless it pickles to more than MAX_BYTES."""
    key = bucket_key(name, *parts)
    value = cache.get(key)
    if value is None:
        value = compute()
        if len(pickle.dumps(value, pickle.HIGHEST_PROTOCOL)) <= MAX_BYTES:
            cache.set(key, value, BUCKET_SECONDS)
    return value
