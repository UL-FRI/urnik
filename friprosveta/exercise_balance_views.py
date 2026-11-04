"""Superuser preview/confirmation of course-specific exercise balancing."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from friprosveta.models import Activity, Student
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from timetable.models import Allocation, Timetable


class BalanceOptionsForm(forms.Form):
    subject_code = forms.ChoiceField(label="Course")
    kind = forms.ChoiceField(label="Exercise type", choices=(("LV", "LV"), ("AV", "AV")))
    time_limit = forms.IntegerField(min_value=1, max_value=60, initial=10, label="Search seconds")

    def __init__(self, *args, timetable, **kwargs):
        super().__init__(*args, **kwargs)
        activities = Activity.objects.filter(activityset=timetable.activityset, type__in=("LV", "AV"))
        courses = activities.values_list("subject__code", "subject__name").distinct().order_by("subject__code")
        self.fields["subject_code"].choices = [(code, "{} — {}".format(code, name)) for code, name in courses]


@login_required
@require_http_methods(["GET", "POST"])
def exercise_balance_preview(request, timetable_slug):
    if not request.user.is_superuser:
        raise PermissionDenied
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    key = "exercise_balance_preview_{}".format(timetable.pk)
    form = BalanceOptionsForm(request.POST or None, timetable=timetable)
    plan = None
    if request.method == "POST" and form.is_valid():
        choices = {field: form.cleaned_data[field] for field in ("subject_code", "kind", "time_limit")}
        balancer = ExerciseGroupBalancer(
            timetable, choices["subject_code"], choices["kind"], time_limit=choices["time_limit"],
        )
        try:
            if request.POST.get("action") == "preview":
                plan = balancer.preview()
                if not plan.error:
                    request.session[key] = {**choices, "fingerprint": plan.fingerprint}
            elif request.POST.get("action") == "apply":
                previewed = request.session.get(key)
                if (not previewed or previewed != {**choices, "fingerprint": request.POST.get("fingerprint")}):
                    raise BalanceBlocked("Preview these exact options before applying the balance.")
                applied = balancer.apply(previewed["fingerprint"],
                                         accept_clashes=request.POST.get("accept_clashes") == "on")
                request.session.pop(key, None)
                messages.success(request, "Balanced {} students across {} {} cycles without changing allocation placements.".format(
                    applied.students, applied.scheduled_cycles, choices["kind"],
                ))
                return redirect("exercise_balance_preview", timetable_slug=timetable_slug)
            else:
                raise BalanceBlocked("Choose preview or apply.")
        except TimetableOperationBusy as error:
            form.add_error(None, str(error))
        except BalanceBlocked as error:
            form.add_error(None, str(error))
            if request.POST.get("action") == "apply":
                request.session.pop(key, None)
    clash_display = []
    if plan and plan.new_clashes:
        student_ids = {item["student"] for item in plan.new_clashes}
        students = dict(Student.objects.filter(pk__in=student_ids)
                         .values_list("pk", "studentId"))
        allocation_ids = {item["other_allocation"] for item in plan.new_clashes}
        allocations = {row.pk: row for row in Allocation.objects.filter(pk__in=allocation_ids).select_related(
            "activityRealization__activity",
        )}
        changed_allocations = any(
            (other.timetable_id, other.day, other.start, other.activityRealization_id,
             other.activityRealization.activity_id, other.activityRealization.activity.duration * 60) !=
            (original["timetable"], original["day"], "{:02d}:{:02d}".format(*divmod(original["start"], 60)),
             original["realization"], original["activity"], original["end"] - original["start"])
            for aid, other in allocations.items() for original in [balancer.world.allocations[aid]]
        )
        if student_ids - students.keys() or allocation_ids - allocations.keys() or changed_allocations:
            form.add_error(None, "Timetable changed while preparing the preview; preview the balance again.")
            request.session.pop(key, None)
            plan = None
        else:
            subjects = dict(Activity.objects.filter(pk__in={row.activityRealization.activity_id for row in allocations.values()})
                            .values_list("pk", "subject__code"))
            for item in plan.new_clashes:
                other = allocations[item["other_allocation"]]
                target = balancer.placements[item["realization"]]
                clash_display.append({**item, "student_number": students[item["student"]],
                                      "new_time": "{} {}".format(target["day"],
                                                                    "{:02d}:{:02d}".format(*divmod(target["start"], 60))),
                                      "other_subject": subjects.get(other.activityRealization.activity_id)
                                                       or other.activityRealization.activity.name,
                                      "other_time": "{} {}".format(other.day, other.start)})
    return render(request, "friprosveta/exercise_balance_preview.html", {
        "timetable": timetable, "timetable_slug": timetable_slug, "form": form,
        "plan": plan, "clash_display": clash_display,
    })
