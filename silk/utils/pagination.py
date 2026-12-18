from django.core.paginator import Paginator

__author__ = 'mtford'

DEFAULT_PER_PAGE = 25


def clean_per_page(value, options):
    """`value` as a page size between 1 and the largest of `options`, or None when it is not one."""
    try:
        per_page = int(value)
    except (TypeError, ValueError):
        return None
    return per_page if 0 < per_page <= max(options) else None


def get_page(request, query_set, per_page=DEFAULT_PER_PAGE):
    """The page named by ?page=, the first page when it is not a number, the last when it is out of range."""
    try:
        per_page = int(per_page)
    except (TypeError, ValueError):
        per_page = DEFAULT_PER_PAGE
    if per_page < 1:
        per_page = DEFAULT_PER_PAGE
    return Paginator(query_set, per_page).get_page(request.GET.get('page'))


# Backward-compatible alias
_page = get_page
