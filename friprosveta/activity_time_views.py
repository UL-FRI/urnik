from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.utils.translation import gettext as _

from friprosveta.models import Activity, Teacher
from timetable.models import PreferenceSet, Timetable

from .activity_time_forms import TeacherActivityTimeForm, activity_time_editor_context


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def teacher_activity_time_preferences(request, timetable_slug, teacher_id, activity_id):
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    teacher = get_object_or_404(Teacher, pk=teacher_id)
    if not (request.user.is_staff or teacher.user_id == request.user.pk):
        raise PermissionDenied
    if timetable.preferenceset_id is None:
        raise Http404("The timetable has no preference set.")
    activity = get_object_or_404(
        Activity.objects.filter(activityset=timetable.activityset).filter(
            Q(teachers=teacher) | Q(realizations__teachers=teacher),
        ).distinct(), pk=activity_id,
    )
    if request.method == "POST":
        timetable.preferenceset = PreferenceSet.objects.select_for_update().get(pk=timetable.preferenceset_id)
    editable = request.user.is_staff or not timetable.preferenceset.locked
    if request.method == "POST" and not editable:
        raise PermissionDenied("Settings are locked.")
    form = TeacherActivityTimeForm(
        request.POST if request.method == "POST" else None,
        timetable=timetable, teacher=teacher, activity=activity, editable=editable,
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Activity time preferences saved."))
        return redirect(
            "teacher_activity_time_preferences", timetable_slug=timetable.slug,
            teacher_id=teacher.pk, activity_id=activity.pk,
        )
    editor = activity_time_editor_context(form, editable=editable)
    return render(request, "friprosveta/teacher_activity_time_preferences.html", {
        **editor, "editor": editor, "timetable_slug": timetable.slug,
    })
