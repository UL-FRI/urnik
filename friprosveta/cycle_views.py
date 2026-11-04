import json
import re

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django.utils.translation import gettext as _

from friprosveta.cycle_forms import CycleChangeForm, CycleSettingsForm, TeachingSharesForm
from friprosveta.models import Activity, CycleChangeProposal, CycleReconciliationSettings, Student, Subject
from friprosveta.services.cycle_reconciliation import (
    CycleBlocked, CycleReconciler, accessible_subjects, can_manage, studis_manager_subject_codes,
)
from timetable.models import ActivityRealization, Classroom, Group, Teacher, Timetable, WEEKDAYS
from frinajave.models import CycleSourceSnapshot


def _proposal_display(proposals):
    """Resolve names for visible plans without changing stored proposal data."""
    room_ids, teacher_ids, group_ids, student_ids = set(), set(), set(), set()
    for proposal in proposals:
        plan = proposal.plan
        if plan.get('room'):
            room_ids.add(plan['room'])
        teacher_ids.update(int(tid) for tid in plan.get('unit', {}).get('shares', {}))
        group_ids.update(move['group'] for move in plan.get('groups', []))
        student_ids.update(item['student'] for item in plan.get('new_clashes', []))
    rooms = {room.pk: room for room in Classroom.objects.filter(pk__in=room_ids)}
    teachers = {teacher.pk: teacher for teacher in Teacher.objects.filter(pk__in=teacher_ids).select_related('user')}
    groups = {group.pk: group for group in Group.objects.filter(pk__in=group_ids)}
    student_numbers = dict(Student.objects.filter(pk__in=student_ids).values_list('pk', 'studentId'))
    for proposal in proposals:
        plan = proposal.plan
        proposal.display = {
            'room': rooms.get(plan.get('room')),
            'day': dict(WEEKDAYS).get(plan.get('day'), plan.get('day')),
            'shares': [{'teacher': teachers.get(int(tid)), 'teacher_id': tid, 'credit': credit}
                       for tid, credit in plan.get('unit', {}).get('shares', {}).items()],
            'groups': [{'group': groups.get(move['group']), 'group_id': move['group'],
                         'from': move['from'], 'to': move['to']} for move in plan.get('groups', [])],
            'new_clashes': [{**item, 'student_number': student_numbers.get(item['student'])}
                             for item in plan.get('new_clashes', [])],
            'retired_history': json.dumps(plan['retired_history'], ensure_ascii=False, indent=2)
                               if plan.get('retired_history') else '',
        }
    return proposals


@login_required
@require_http_methods(["GET", "POST"])
def cycle_dashboard(request, timetable_slug):
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    subjects = accessible_subjects(request.user, timetable).order_by("name")
    if not request.user.is_staff and not subjects.exists():
        raise PermissionDenied
    config = CycleReconciliationSettings.objects.filter(timetable=timetable).first()
    initial = {}
    match = re.search(r"(20\d\d)", timetable.slug)
    if match:
        initial = {"year": int(match[1]), "semester": 1 if "zimski" in timetable.slug else 2}
    settings_form = CycleSettingsForm(instance=config, timetable=timetable, initial=initial)
    if request.method == "POST":
        if not request.user.is_staff:
            raise PermissionDenied
        settings_form = CycleSettingsForm(request.POST, instance=config, timetable=timetable)
        if settings_form.is_valid():
            instance = settings_form.save(commit=False)
            instance.timetable = timetable
            instance.save()
            return redirect("cycle_dashboard", timetable_slug=timetable.slug)
    exceptions = CycleChangeProposal.objects.filter(
        timetable=timetable, subject__in=subjects, status__in=("BLOCKED", "STALE")
    )
    if not request.user.is_staff:
        from django.db.models import Q
        exceptions = exceptions.filter(
            Q(requested_by=request.user) |
            Q(subject__code__in=studis_manager_subject_codes(request.user, timetable))
        ).distinct()
    discrepancies = []
    course_rows = []
    checked = {}
    cycle_totals = {'add': 0, 'remove': 0, 'unavailable_courses': 0}
    exercise_subject_ids = set(Activity.objects.filter(
        activityset=timetable.activityset, type__in=('LV', 'AV', 'LAB'),
    ).values_list('subject_id', flat=True)) if request.user.is_staff else set()
    if config:
        for record in CycleSourceSnapshot.objects.filter(
                timetable_set=config.timetable_set, subject_code__in=subjects.values('code')
        ).order_by('-pk').values('subject_code', 'year', 'semester', 'checked_at'):
            checked.setdefault(record['subject_code'], record)
        for subject in subjects:
            record = checked.get(subject.code)
            row = {'subject': subject, 'issues': [], 'checked_at': None, 'status': 'refresh'}
            if record and (record['year'], record['semester']) == (config.year, config.semester):
                row.update(checked_at=record['checked_at'], status='ready')
            try:
                snapshot, sections, _warnings = CycleReconciler(timetable, subject, request.user).summary()
                for section in sections:
                    if section["issue"]:
                        row['issues'].append(section['issue'])
                        discrepancies.append({"subject": subject, "activity": section["activity"], "message": section["issue"]})
                    for item in section["items"]:
                        if item["difference"]:
                            row['issues'].append(_("%(teacher)s: %(entitlement)s required credits, %(current)s recorded.") % {
                                'teacher': item['teacher'], 'entitlement': item['entitlement'], 'current': item['current'],
                            })
                            discrepancies.append({"subject": subject, "activity": section["activity"],
                                                  "message": "{}: entitlement {}, current {}, difference {}".format(
                                                      item["teacher"], item["entitlement"], item["current"], item["difference"],
                                                  )})
                        elif item["scheduled"] < item["current"]:
                            row['issues'].append(_("%(teacher)s: %(current)s recorded credits, %(scheduled)s placed.") % {
                                'teacher': item['teacher'], 'current': item['current'], 'scheduled': item['scheduled'],
                            })
                            discrepancies.append({"subject": subject, "activity": section["activity"],
                                                  "message": "{}: {} current credits but only {} scheduled; schedule the existing cycle.".format(
                                                      item["teacher"], item["current"], item["scheduled"],
                                                  )})
            except CycleBlocked as error:
                row['issues'].append(str(error))
                discrepancies.append({"subject": subject, "message": str(error)})
                if subject.pk in exercise_subject_ids:
                    cycle_totals['unavailable_courses'] += 1
            else:
                row['issues'].extend(_warnings)
                if request.user.is_staff:
                    # Studis entitlement is shared by all activities of a teaching
                    # type. Count physical cycles once, not individual teacher credits.
                    counts = {}
                    for section in sections:
                        key = section['activity'].lecture_type_id
                        counts.setdefault(key, [section['desired_count'], 0])
                        counts[key][1] += section['realizations'].count()
                    if any(required is None for required, current in counts.values()):
                        cycle_totals['unavailable_courses'] += 1
                    for required, current in counts.values():
                        if required is not None:
                            cycle_totals['add'] += max(required - current, 0)
                            cycle_totals['remove'] += max(current - required, 0)
            if row['issues'] and row['status'] == 'ready':
                row['status'] = 'attention'
            course_rows.append(row)
    else:
        course_rows = [{'subject': subject, 'status': 'unconfigured', 'issues': []} for subject in subjects]
    return render(request, "friprosveta/cycle_dashboard.html", {
        "timetable": timetable, "timetable_slug": timetable.slug,
        "subjects": subjects, "config": config, "settings_form": settings_form,
        "exceptions": exceptions.select_related("subject", "requested_by")[:50],
        "discrepancies": discrepancies,
        'course_rows': course_rows,
        'cycle_totals': cycle_totals if request.user.is_staff else None,
        'needs_refresh': sum(row['status'] == 'refresh' for row in course_rows),
        'needs_attention': sum(row['status'] == 'attention' for row in course_rows),
    })


@login_required
@require_http_methods(["GET", "POST"])
def course_cycles(request, timetable_slug, subject_code):
    timetable = get_object_or_404(Timetable, slug=timetable_slug)
    subject = get_object_or_404(accessible_subjects(request.user, timetable), code=subject_code)
    if request.method == "POST" and request.POST.get("action") in ("save_course_online", "assign_course_online"):
        from .course_delivery_views import course_exercise_delivery
        return course_exercise_delivery(request, timetable_slug, subject_code)
    context = {"timetable": timetable, "timetable_slug": timetable.slug, "subject": subject,
               "manager": can_manage(request.user, subject, timetable), "error": "", "suggestions": []}
    from .course_delivery_forms import course_delivery_panel
    panel = course_delivery_panel(timetable, subject, request.user)
    if panel["can_declare"] or panel["preference"] and panel["preference"].online_cycles:
        context["delivery_panel"] = panel
    try:
        reconciler = CycleReconciler(timetable, subject, request.user)
    except CycleBlocked as error:
        context["error"] = str(error)
        return render(request, "friprosveta/course_cycles.html", context)
    form = CycleChangeForm(reconciler=reconciler)
    context['config'] = reconciler.config
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "refresh":
                reconciler.refresh()
                return redirect("course_cycles", timetable_slug=timetable.slug, subject_code=subject.code)
            if action in ("apply", "cancel"):
                proposal = get_object_or_404(CycleChangeProposal, pk=request.POST.get("proposal"), timetable=timetable, subject=subject)
                if not reconciler.manager and proposal.requested_by_id != request.user.pk:
                    raise PermissionDenied
                if action == "apply":
                    if (proposal.operation == 'retire' and proposal.plan.get('allow_retirement_clashes')
                            and proposal.plan.get('new_clashes')
                            and (not reconciler.manager or request.POST.get('confirm_retirement_clashes') != 'on')):
                        raise CycleBlocked(_("Confirm that you accept the listed student clashes before applying."))
                    reconciler.apply(proposal)
                else:
                    CycleChangeProposal.objects.filter(pk=proposal.pk, status__in=("PREVIEW", "BLOCKED", "STALE")).update(status="CANCELLED")
                return redirect("course_cycles", timetable_slug=timetable.slug, subject_code=subject.code)
            if action == "preview_shares":
                if not reconciler.manager:
                    raise PermissionDenied
                realization = get_object_or_404(
                    ActivityRealization,
                    pk=request.POST.get("realization"), activity__in=reconciler.activities,
                )
                shares_form = TeachingSharesForm(request.POST, realization=realization)
                if shares_form.is_valid():
                    first_teacher = realization.teachers.first()
                    if first_teacher is None:
                        raise CycleBlocked(_("Assign a teaching team before confirming its shares."))
                    reconciler.preview("shares", {
                        "activity": realization.activity_id, "teacher": first_teacher.pk,
                        "realization": realization.pk, "shares": shares_form.shares(),
                        "style": int(shares_form.cleaned_data["instruction_type"]),
                    })
                    return redirect("course_cycles", timetable_slug=timetable.slug, subject_code=subject.code)
                context["error"] = str(shares_form.errors)
            elif action in ("preview", "auto_preview", "suggest", "available_slots"):
                form = CycleChangeForm(request.POST, reconciler=reconciler)
                if form.is_valid():
                    if action == 'auto_preview':
                        if form.cleaned_data['operation'] not in ('add', 'schedule'):
                            raise CycleBlocked(_('Choose add or schedule to automatically place an exercise cycle.'))
                        reconciler.preview_automatic(
                            form.cleaned_data['activity'], form.cleaned_data['teacher'],
                            realization=(form.cleaned_data['realization']
                                         if form.cleaned_data['operation'] == 'schedule' else None),
                        )
                        return redirect('course_cycles', timetable_slug=timetable.slug, subject_code=subject.code)
                    if action == 'available_slots':
                        if form.cleaned_data['operation'] not in ('add', 'schedule'):
                            return JsonResponse({'error': _('Choose add or schedule to list available placements.')}, status=400)
                        slots = reconciler.available_slots(
                            form.cleaned_data['activity'], form.cleaned_data['teacher'],
                            realization=form.cleaned_data['realization'] if form.cleaned_data['operation'] == 'schedule' else None,
                        )
                        return JsonResponse({'slots': slots})
                    elif action == "suggest":
                        context["suggestions"] = reconciler.suggest_slots(
                            form.cleaned_data["activity"], form.cleaned_data["teacher"],
                            realization=form.cleaned_data["realization"] if form.cleaned_data["operation"] == "schedule" else None,
                        )
                        if not context["suggestions"]:
                            context["error"] = _("No safe time/room combination was found; the course manager must resolve the constraints or capacity.")
                    else:
                        reconciler.preview(form.cleaned_data["operation"], form.parameters())
                        return redirect("course_cycles", timetable_slug=timetable.slug, subject_code=subject.code)
                elif action == 'available_slots':
                    return JsonResponse({'error': ' '.join(str(message) for errors in form.errors.values()
                                                          for message in errors)}, status=400)
            else:
                raise CycleBlocked(_("Unknown cycle operation."))
        except (CycleBlocked, ValueError, OSError) as error:
            if action == 'available_slots':
                return JsonResponse({'error': str(error)}, status=400)
            context["error"] = str(error)
    try:
        snapshot, summary, warnings = reconciler.summary()
        for section in summary:
            section['cycles'] = [{
                'realization': realization,
                'placements': [allocation for allocation in realization.allocations.all()
                               if allocation.timetable_id == timetable.pk],
                'teachers': list(realization.teachers.all()),
                'groups': list(realization.groups.all()),
            } for realization in section['realizations']]
        context.update(snapshot=snapshot, summary=summary, source_warnings=warnings)
    except CycleBlocked as error:
        context["error"] = context["error"] or str(error)
    proposals = CycleChangeProposal.objects.filter(timetable=timetable, subject=subject)
    if not reconciler.manager:
        proposals = proposals.filter(requested_by=request.user)
    context.update(form=form, proposals=_proposal_display(list(
        proposals.select_related('requested_by', 'source_snapshot', 'activity', 'realization', 'applied_by')[:30]
    )))
    if reconciler.manager:
        context["share_forms"] = [(r, TeachingSharesForm(realization=r)) for r in ActivityRealization.objects.filter(activity__in=reconciler.activities).prefetch_related("teachers")]
    return render(request, "friprosveta/course_cycles.html", context)
