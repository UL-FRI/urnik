"""Superuser-only previews and applications of published-timetable commands."""

from io import StringIO

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from timetable.models import Timetable

from .post_allocation_forms import (
    AssignLateGroupsForm, BalanceAllExercisesForm, CourseMaintenanceForm, PrepareLateGroupsForm, ReconcilePadExercisesForm,
    RedistributeStudentsForm, PrepareLectureMembershipsForm, PublishedMaintenanceForm, PlaceMissingCyclesForm,
    RetireSurplusCyclesForm,
)


WORKFLOWS = {
    form.command_name: form for form in (
        PublishedMaintenanceForm, ReconcilePadExercisesForm, PrepareLectureMembershipsForm,
        PrepareLateGroupsForm, AssignLateGroupsForm, PlaceMissingCyclesForm, BalanceAllExercisesForm,
        RetireSurplusCyclesForm, RedistributeStudentsForm,
    )
}
MAX_RESULT_LENGTH = 64 * 1024


@login_required
@require_http_methods(["GET", "POST"])
def post_allocation_workflows(request, timetable_slug):
    if not request.user.is_superuser:
        raise PermissionDenied
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    forms = {
        name: form_type(auto_id="{}_%s".format(name), **(
            {"timetable": timetable} if issubclass(form_type, CourseMaintenanceForm) else {}
        ))
        for name, form_type in WORKFLOWS.items()
    }
    command = output = succeeded = None
    result_key = "post_allocation_result_{}".format(timetable.pk)
    if request.method == "GET":
        result = request.session.pop(result_key, None)
        if result is not None:
            command, output, succeeded = result["command"], result["output"], result["succeeded"]
    if request.method == "POST":
        workflow = request.POST.get("workflow")
        action = request.POST.get("action")
        if workflow not in WORKFLOWS or action not in ("preview", "apply"):
            raise PermissionDenied
        form_type = WORKFLOWS[workflow]
        kwargs = {"timetable": timetable} if issubclass(form_type, CourseMaintenanceForm) else {}
        kwargs["auto_id"] = "{}_%s".format(workflow)
        form = form_type(request.POST, **kwargs)
        forms[workflow] = form
        if form.is_valid():
            apply = action == "apply"
            command = form.command(timetable_slug, apply=apply)
            stream = StringIO()
            try:
                call_command(workflow, timetable_slug, stdout=stream, stderr=stream,
                             **form.options(), apply=apply)
                succeeded = True
            except CommandError as error:
                stream.write("ERROR: {}\n".format(error))
                succeeded = False
            output = stream.getvalue() or "Command completed without output."
            if apply:
                if len(output) > MAX_RESULT_LENGTH:
                    output = output[:MAX_RESULT_LENGTH] + "\n... Output truncated; use a course filter for details."
                request.session[result_key] = {
                    "command": command, "output": output, "succeeded": succeeded,
                }
                return redirect("post_allocation_workflows", timetable_slug=timetable_slug)
    return render(request, "friprosveta/post_allocation_workflows.html", {
        "timetable": timetable, "timetable_slug": timetable_slug,
        "forms": forms, "command": command, "output": output, "succeeded": succeeded,
    })
