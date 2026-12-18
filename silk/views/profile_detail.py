from django.shortcuts import get_object_or_404, render
from django.utils.decorators import method_decorator
from django.views.generic import View

from silk.auth import login_possibly_required, permissions_possibly_required
from silk.models import Profile
from silk.views.code import _code_context


class ProfilingDetailView(View):

    @method_decorator(login_possibly_required)
    @method_decorator(permissions_possibly_required)
    def get(self, request, *_, **kwargs):
        profile_id = kwargs['profile_id']
        request_id = kwargs.get('request_id')
        context = {
            'request': request
        }
        if request_id:
            profile = get_object_or_404(Profile, pk=profile_id, request__pk=request_id)
        else:
            profile = get_object_or_404(Profile, pk=profile_id)
        file_path = profile.file_path
        line_num = profile.line_num

        context['profile'] = profile
        context['file_path'] = file_path
        context['line_num'] = line_num
        context['file_column'] = 5

        if profile.request:
            context['silk_request'] = profile.request
        if file_path and line_num:
            context.update(_code_context(file_path, line_num, profile.end_line_num))
            if not context['code']:
                context['code_error'] = file_path + ' could not be read on this host.'

        return render(request, 'silk/profile_detail.html', context)
