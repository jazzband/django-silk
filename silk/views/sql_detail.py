import re

from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.utils.decorators import method_decorator
from django.views.generic import View

from silk.auth import login_possibly_required, permissions_possibly_required
from silk.models import Profile, Request, SQLQuery
from silk.utils.insights import app_frame, parse_frames
from silk.views.code import _code
from silk.views.sql import _offset_ms


class SQLDetailView(View):
    def _urlify(self, str):
        files = []
        r = re.compile(r'"(?P<src>.*\.py)", line (?P<num>[0-9]+).*')
        m = r.search(str)
        n = 1
        while m:
            group = m.groupdict()
            src = group['src']
            files.append(src)
            num = group['num']
            start = m.start('src')
            end = m.end('src')
            rep = '<a name={name} href="?pos={pos}&file_path={src}&line_num={num}#{name}">{src}</a>'.format(
                pos=n,
                src=src,
                num=num,
                name='c%d' % n,
            )
            str = str[:start] + rep + str[end:]
            m = r.search(str)
            n += 1
        return str, files

    @method_decorator(login_possibly_required)
    @method_decorator(permissions_possibly_required)
    def get(self, request, *_, **kwargs):
        sql_id = kwargs.get('sql_id', None)
        request_id = kwargs.get('request_id', None)
        profile_id = kwargs.get('profile_id', None)
        sql_query = get_object_or_404(SQLQuery, pk=sql_id)
        try:
            pos = int(request.GET.get('pos', 0))
            line_num = int(request.GET.get('line_num', 0))
        except ValueError:
            return HttpResponseBadRequest('pos and line_num must be whole numbers')
        file_path = request.GET.get('file_path', '')
        analysis = sql_query.analysis
        _, files = self._urlify(sql_query.traceback_ln_only)
        if file_path and file_path not in files:
            raise PermissionDenied
        frames = parse_frames(sql_query.traceback)
        top = app_frame(sql_query.traceback)
        n = 0
        for f in frames:
            # _urlify only links .py files, so template frames get no source link and no number.
            n += f['file'].endswith('.py')
            f['pos'] = n if f['file'].endswith('.py') else None
            f['is_top'] = top is not None and (f['file'], f['line']) == (top['file'], top['line'])
        context = {
            'frames': frames,
            'app_frames': sum(1 for f in frames if f['app']),
            'sql_query': sql_query,
            'pos': pos,
            'line_num': line_num,
            'file_path': file_path,
            'analysis': analysis,
        }
        if request_id:
            context['silk_request'] = get_object_or_404(Request, pk=request_id)
            context['offset_ms'] = _offset_ms(sql_query, context['silk_request'])
        if profile_id:
            context['profile'] = get_object_or_404(Profile, pk=int(profile_id))
        if pos and file_path and line_num:
            actual_line, code = _code(file_path, line_num)
            context['code'] = code
            context['actual_line'] = actual_line
            context['code_error'] = not code
        return render(request, 'silk/sql_detail.html', context)
