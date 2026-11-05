from django import forms
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from timetable.models import CourseExerciseDeliveryPreference

from .services.course_delivery import (
    assignment_signature, assistants_are_assigned, can_edit_course_delivery, course_delivery_realizations,
    course_exercise_count, course_online_limit, course_request_status,
)


class CourseExerciseDeliveryForm(forms.Form):
    online_cycles = forms.IntegerField(label=_("Online exercise cycles"), min_value=0, required=False)

    def __init__(self, *args, timetable, subject, user, require_selection=False, profile_teacher=None, allow_staff=False, **kwargs):
        super().__init__(*args, auto_id="id_course_{}_%s".format(subject.pk), **kwargs)
        self.timetable, self.subject, self.user = timetable, subject, user
        self.require_selection = require_selection
        self.profile_teacher, self.allow_staff = profile_teacher, allow_staff
        self.preference = CourseExerciseDeliveryPreference.objects.filter(timetable=timetable, subject=subject).first()
        holder_access = can_edit_course_delivery(
            user, subject, timetable, profile_teacher=profile_teacher, allow_staff=allow_staff,
        )
        self.can_edit = holder_access and (
            user.is_staff or (timetable.preferenceset is not None and not timetable.preferenceset.locked)
        )
        self.source_error = ""
        try:
            self.total = course_exercise_count(timetable, subject)
        except ValueError as error:
            self.total, self.source_error = 0, str(error)
        self.maximum = course_online_limit(self.total, timetable)
        field = self.fields["online_cycles"]
        field.initial = self.preference.online_cycles if self.preference else 0
        field.disabled = not self.can_edit or bool(self.source_error)
        field.widget.attrs.update({
            "min": "0", "max": str(self.maximum), "step": "1", "inputmode": "numeric", "data-online-cycles": "true",
            "data-range-message": _("Enter an online cycle count between %(min)s and %(max)s."),
            "data-step-message": _("Enter a whole number of online cycles."),
        })
        if require_selection:
            self.fields["online_realizations"] = RealizationChoiceField(
                queryset=course_delivery_realizations(timetable, subject), required=False,
                widget=forms.CheckboxSelectMultiple,
                label=_("Select the cycles and assistants for online delivery"),
                initial=self.preference.online_realizations.all() if self.preference else [],
                disabled=not self.can_edit,
            )

    def clean(self):
        data = super().clean()
        if self.require_selection and "online_cycles" in data:
            cycles = data.get("online_realizations")
            if cycles is not None and len(cycles) != data["online_cycles"]:
                self.add_error("online_realizations", _("Select exactly %(count)s online exercise cycles.") % {"count": data["online_cycles"]})
            if cycles is not None and not assistants_are_assigned(cycles):
                self.add_error("online_realizations", _("Assign the actual assistants before confirming online delivery."))
        return data

    def clean_online_cycles(self):
        value = self.cleaned_data.get("online_cycles") or 0
        if self.source_error:
            raise forms.ValidationError(self.source_error)
        if value > self.maximum:
            raise forms.ValidationError(_("At most %(maximum)s exercise cycles may be online.") % {"maximum": self.maximum})
        return value

    @transaction.atomic
    def save(self):
        try:
            self.user.refresh_from_db(fields=['is_active', 'is_staff'])
        except self.user.DoesNotExist:
            raise ValueError(_("Only the course holder can make this declaration.")) from None
        if not self.can_edit or not can_edit_course_delivery(
            self.user, self.subject, self.timetable,
            profile_teacher=self.profile_teacher, allow_staff=self.allow_staff,
        ):
            raise ValueError(_("Only the course holder can make this declaration."))
        if not self.is_valid():
            raise ValueError("Cannot save an invalid course declaration.")
        total = course_exercise_count(self.timetable, self.subject)
        value = self.cleaned_data["online_cycles"]
        self.timetable.refresh_from_db(fields=["min_physical_cycle_percentage"])
        if value > course_online_limit(total, self.timetable):
            raise ValueError(_("The course's online-cycle declaration exceeds the timetable's limit. Update the declaration."))
        preference, _created = CourseExerciseDeliveryPreference.objects.select_for_update().get_or_create(
            timetable=self.timetable, subject=self.subject,
        )
        changed = preference.online_cycles != value
        preference.online_cycles, preference.announced_cycles = value, total
        preference.requested_by = self.user
        if changed or value == 0:
            preference.assignment_confirmed = value == 0
            preference.assigned_by = preference.assigned_at = None
            preference.assignment_signature = ""
        preference.save()
        if self.require_selection:
            if value and course_delivery_realizations(self.timetable, self.subject).count() < total:
                raise ValueError(_("Create the announced exercise realizations before assigning online delivery."))
            cycles = list(course_delivery_realizations(self.timetable, self.subject).filter(
                pk__in=self.cleaned_data["online_realizations"].values("pk"),
            ))
            if len(cycles) != value or not assistants_are_assigned(cycles):
                raise ValueError(_("The lecturer changed the declaration. Refresh before assigning assistants."))
            preference.online_realizations.set(cycles)
            preference.assignment_confirmed = True
            preference.assignment_signature = assignment_signature(cycles)
            preference.assigned_by, preference.assigned_at = self.user, timezone.now()
            preference.save()
        elif value == 0:
            preference.online_realizations.clear()
        self.preference = preference
        return preference


class RealizationChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, cycle):
        teachers = ", ".join(str(teacher) for teacher in cycle.teachers.all()) or str(_("No assistant assigned"))
        return "{} #{} ({} h) — {}".format(cycle.activity.type, cycle.pk, cycle.activity.duration, teachers)


class CourseExerciseAssignmentForm(forms.Form):
    online_realizations = RealizationChoiceField(
        queryset=None, required=False, widget=forms.CheckboxSelectMultiple,
        label=_("Select the cycles and assistants for online delivery"),
    )

    def __init__(self, *args, preference, user, profile_teacher=None, allow_staff=False, **kwargs):
        super().__init__(*args, auto_id="id_course_assignment_{}_%s".format(preference.subject_id), **kwargs)
        self.preference, self.user = preference, user
        self.profile_teacher = profile_teacher
        self.allow_staff = allow_staff
        self.expected = preference.online_cycles
        self.fields["online_realizations"].queryset = course_delivery_realizations(preference.timetable, preference.subject)
        self.fields["online_realizations"].initial = preference.online_realizations.all()

    def clean_online_realizations(self):
        cycles = self.cleaned_data["online_realizations"]
        total = course_exercise_count(self.preference.timetable, self.preference.subject)
        if self.preference.online_cycles > course_online_limit(total, self.preference.timetable):
            raise forms.ValidationError(_("The course's online-cycle declaration exceeds the timetable's limit. Update the declaration."))
        if self.fields["online_realizations"].queryset.count() < total:
            raise forms.ValidationError(_("Create the announced exercise realizations before assigning online delivery."))
        if len(cycles) != self.expected:
            raise forms.ValidationError(_("Select exactly %(count)s online exercise cycles.") % {"count": self.expected})
        if not assistants_are_assigned(cycles):
            raise forms.ValidationError(_("Assign the actual assistants before confirming online delivery."))
        return cycles

    @transaction.atomic
    def save(self):
        try:
            self.user.refresh_from_db(fields=['is_active', 'is_staff'])
        except self.user.DoesNotExist:
            raise ValueError(_("Only the course holder can select online cycles.")) from None
        if not can_edit_course_delivery(self.user, self.preference.subject, self.preference.timetable,
                                        profile_teacher=self.profile_teacher, allow_staff=self.allow_staff):
            raise ValueError(_("Only the course holder can select online cycles."))
        timetable = self.preference.timetable
        if not self.user.is_staff and (timetable.preferenceset is None or timetable.preferenceset.locked):
            raise ValueError("Course preferences are locked.")
        if not self.is_valid():
            raise ValueError("Cannot save invalid assistant assignments.")
        current = CourseExerciseDeliveryPreference.objects.select_for_update().get(pk=self.preference.pk)
        if current.online_cycles != self.expected:
            raise ValueError(_("The lecturer changed the declaration. Refresh before assigning assistants."))
        total = course_exercise_count(current.timetable, current.subject)
        if current.online_cycles > course_online_limit(total, current.timetable):
            raise ValueError(_("The course's online-cycle declaration exceeds the timetable's limit. Update the declaration."))
        if course_delivery_realizations(current.timetable, current.subject).count() < total:
            raise ValueError(_("Create the announced exercise realizations before assigning online delivery."))
        cycles = list(course_delivery_realizations(current.timetable, current.subject).filter(
            pk__in=self.cleaned_data["online_realizations"].values("pk"),
        ))
        if len(cycles) != current.online_cycles or not assistants_are_assigned(cycles):
            raise ValueError(_("The lecturer changed the declaration. Refresh before assigning assistants."))
        current.online_realizations.set(cycles)
        current.assignment_confirmed = True
        current.assignment_signature = assignment_signature(cycles)
        current.assigned_by, current.assigned_at = self.user, timezone.now()
        current.save()
        return current


def course_delivery_panel(timetable, subject, user, *, data=None, action=None, profile_teacher=None, allow_staff=False):
    form = CourseExerciseDeliveryForm(data if action == "save_course_online" else None,
                                    timetable=timetable, subject=subject, user=user, require_selection=True,
                                    profile_teacher=profile_teacher, allow_staff=allow_staff)
    preference = form.preference
    status, error = course_request_status(preference)
    assignment = None
    if form.can_edit and preference and preference.online_cycles:
        assignment = CourseExerciseAssignmentForm(
            data if action == "assign_course_online" else None, preference=preference, user=user,
            profile_teacher=profile_teacher, allow_staff=allow_staff,
        )
    return {
        "subject": subject, "form": form, "preference": preference,
        "total": form.total, "maximum": form.maximum,
        "status": status, "error": error or form.source_error, "assignment": assignment,
        "can_declare": form.can_edit, "is_staff": user.is_staff,
    }
