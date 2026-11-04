from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from friprosveta.models import Subject
from timetable.models import PreferenceSet, Timetable

from .course_delivery_forms import course_delivery_panel
from .services.course_delivery import can_declare_course_delivery


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def course_exercise_delivery(request, timetable_slug, subject_code):
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    subject = get_object_or_404(Subject.objects.filter(activities__activityset=timetable.activityset).distinct(), code=subject_code)
    can_declare = request.user.is_staff or can_declare_course_delivery(request.user, subject, timetable)
    assigned = subject.activities.filter(activityset=timetable.activityset).filter(
        Q(teachers__user=request.user) | Q(realizations__teachers__user=request.user),
    ).exists()
    if not can_declare and not assigned:
        raise PermissionDenied
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST":
        preference_set = get_object_or_404(PreferenceSet.objects.select_for_update(), pk=timetable.preferenceset_id)
        if preference_set.locked and not request.user.is_staff:
            raise PermissionDenied
        if action == "save_course_online" and not can_declare:
            raise PermissionDenied
        if action == "assign_course_online" and not can_declare:
            raise PermissionDenied
    panel = course_delivery_panel(timetable, subject, request.user, data=request.POST, action=action,
                                  allow_staff=True)
    selected = panel["form"] if action == "save_course_online" else panel["assignment"] if action == "assign_course_online" else None
    if selected is not None and selected.is_valid():
        try:
            selected.save()
        except ValueError as error:
            selected.add_error(None, str(error))
        else:
            messages.success(request, _("Course online-delivery settings saved."))
            return redirect("course_exercise_delivery", timetable_slug=timetable.slug, subject_code=subject.code)
    return render(request, "friprosveta/course_exercise_delivery.html", {
        "timetable": timetable, "timetable_slug": timetable.slug, "panel": panel,
    })
