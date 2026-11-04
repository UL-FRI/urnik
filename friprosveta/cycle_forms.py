from decimal import Decimal
from textwrap import shorten

from django import forms
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from friprosveta.models import CycleReconciliationSettings, ExerciseCycleMetadata
from timetable.models import ActivityRealization, Classroom, Teacher, WEEKDAYS, WORKHOURS


class CompactCycleSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, 'instance', None)
        if instance is not None:
            # Native popup menus can size themselves to the longest option. Keep
            # the label short and retain the full name in the option tooltip.
            full_name = getattr(instance, 'name', None)
            if full_name is None and isinstance(instance, ActivityRealization):
                full_name = instance.activity.name
            option['attrs']['title'] = full_name or str(instance)
        return option


class CycleTimetableSetChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, timetable_set):
        return '{} (#{})'.format(shorten(timetable_set.name, width=48, placeholder='…'), timetable_set.pk)


class CycleSettingsForm(forms.ModelForm):
    timetable_set = CycleTimetableSetChoiceField(queryset=None, label=_("Timetable set"), widget=CompactCycleSelect)
    year = forms.IntegerField(min_value=2000, max_value=2200, label=_("Academic year starts in"),
                              help_text=_("For 2026/2027, enter 2026."))
    class Meta:
        model = CycleReconciliationSettings
        fields = ("timetable_set", "year", "semester")
        labels = {'timetable_set': _('Timetable set'), 'semester': _('Semester')}

    def __init__(self, *args, timetable, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["timetable_set"].queryset = timetable.timetable_sets.all()


class CycleActivityChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, activity):
        name = shorten(activity.short_name or activity.name, width=32, placeholder='…')
        return '{} — {} (#{})'.format(activity.type, name, activity.pk)


class CycleTeacherChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, teacher):
        return '{} ({})'.format(shorten(str(teacher), width=36, placeholder='…'), teacher.code)


class CycleRoomChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, room):
        return '{} — {}'.format(shorten(room.short_name, width=24, placeholder='…'),
                                shorten(room.name, width=32, placeholder='…'))


class CycleRealizationChoiceField(forms.ModelChoiceField):
    timetable_id = None

    def label_from_instance(self, realization):
        placements = ['{} {} ({})'.format(allocation.get_day_display(), allocation.start,
                                         allocation.classroom.short_name if allocation.classroom else _('No room'))
                      for allocation in realization.allocations.all()
                      if allocation.timetable_id == self.timetable_id]
        return '#{} — {} — {}'.format(
            realization.pk,
            shorten(', '.join(str(teacher) for teacher in realization.teachers.all()), width=24, placeholder='…'),
            shorten('; '.join(placements), width=28, placeholder='…') if placements else _('Not yet scheduled'),
        )


class CycleChangeForm(forms.Form):
    operation = forms.ChoiceField(label=_("Operation"), choices=(("add", _("Add missing cycle")), ("schedule", _("Schedule existing cycle")), ("retire", _("Retire surplus cycle")), ("transfer", _("Transfer teaching assignment"))))
    activity = CycleActivityChoiceField(queryset=None, label=_("Teaching type / activity"), widget=CompactCycleSelect)
    teacher = CycleTeacherChoiceField(queryset=Teacher.objects.none(), label=pgettext_lazy('exercise cycles', 'Teacher'), widget=CompactCycleSelect)
    realization = CycleRealizationChoiceField(queryset=ActivityRealization.objects.none(), required=False, label=_("Existing cycle"), widget=CompactCycleSelect)
    replacement_teacher = CycleTeacherChoiceField(queryset=Teacher.objects.none(), required=False, widget=CompactCycleSelect)
    day = forms.ChoiceField(label=_("Day"), choices=(("", "---"), *WEEKDAYS), required=False)
    start = forms.ChoiceField(label=_("Start time"), choices=(("", "---"), *WORKHOURS), required=False)
    room = CycleRoomChoiceField(queryset=Classroom.objects.none(), required=False, widget=CompactCycleSelect)
    allow_retirement_clashes = forms.BooleanField(
        required=False, label=_("Allow new student clashes when retiring this cycle"),
        help_text=_("Course managers and staff only. Preview will list each new clash before you confirm."),
    )

    def __init__(self, *args, reconciler, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["activity"].queryset = reconciler.activities.order_by("type", "pk")
        if self.fields["activity"].queryset.count() == 1:
            self.fields["activity"].initial = self.fields["activity"].queryset.first().pk
        rows = list(reconciler.config.timetable_set.teachersubjectcycles_set.filter(
            subject_code=reconciler.subject.code
        ))
        from django.db.models import Q
        teachers = Teacher.objects.filter(
            Q(pk__in=reconciler._teacher_ids(rows).values()) | Q(activity_realizations__activity__in=reconciler.activities)
        ).distinct().order_by("user__last_name", "pk")
        realizations = ActivityRealization.objects.filter(activity__in=reconciler.activities)
        if not reconciler.manager:
            teachers = teachers.filter(pk=reconciler.actor_teacher.pk if reconciler.actor_teacher else -1)
            realizations = realizations.filter(teachers=reconciler.actor_teacher)
            self.fields["operation"].choices = (("add", _("Add missing cycle")), ("schedule", _("Schedule existing cycle")), ("retire", _("Retire surplus cycle")))
            self.fields["replacement_teacher"].widget = forms.HiddenInput()
            self.fields["allow_retirement_clashes"].widget = forms.HiddenInput()
        self.fields["teacher"].queryset = teachers
        self.fields["replacement_teacher"].queryset = teachers if reconciler.manager else Teacher.objects.none()
        self.fields["realization"].queryset = realizations.distinct().order_by("pk")
        self.fields['realization'].queryset = self.fields['realization'].queryset.prefetch_related(
            'teachers__user', 'allocations__classroom',
        ).select_related('activity')
        self.fields['realization'].timetable_id = reconciler.timetable.pk
        self.fields["room"].queryset = reconciler.timetable.classroomset.classrooms.order_by("short_name") if reconciler.timetable.classroomset_id else Classroom.objects.none()
        if reconciler.actor_teacher:
            self.fields["teacher"].initial = reconciler.actor_teacher.pk
        elif teachers.count() == 1:
            self.fields["teacher"].initial = teachers.first().pk
        self.fields['teacher'].label = pgettext_lazy('exercise cycles', 'Teacher')
        self.fields['replacement_teacher'].label = _('Replacement teacher')
        self.fields['start'].label = _('Start time')
        self.fields['room'].label = _('Classroom')
        # The slot list supplies a complete choice; server-side choice validation
        # and the preview/apply checks remain authoritative.
        for name in ('day', 'start', 'room'):
            self.fields[name].widget = forms.HiddenInput()

    def parameters(self):
        values = self.cleaned_data
        return {key: value.pk if hasattr(value, "pk") else value
                for key, value in values.items() if key != "operation"
                and (key != "allow_retirement_clashes" or values.get("operation") == "retire")}

    def clean(self):
        values = super().clean()
        if values.get("operation") in ("schedule", "retire", "transfer") and not values.get("realization"):
            self.add_error("realization", _("Select an existing cycle."))
        if values.get("operation") == "transfer" and not values.get("replacement_teacher"):
            self.add_error("replacement_teacher", _("Select a replacement teacher."))
        if values.get("allow_retirement_clashes") and values.get("operation") != "retire":
            self.add_error("allow_retirement_clashes", _("Clash override is available only for retiring a cycle."))
        return values


class TeachingSharesForm(forms.Form):
    instruction_type = forms.ChoiceField(label=_("Teaching style"), choices=((1, _("Single/fractional")), (2, _("Two assistants")), (3, _("With demonstrator"))))

    def __init__(self, *args, realization, **kwargs):
        # Keep POST names stable while giving each form unique label/input IDs.
        kwargs.setdefault('auto_id', 'shares-{}_%s'.format(realization.pk))
        super().__init__(*args, **kwargs)
        self.realization = realization
        metadata = ExerciseCycleMetadata.objects.filter(realization=realization).first()
        if metadata:
            self.fields["instruction_type"].initial = metadata.instruction_type
        for teacher in realization.teachers.all():
            self.fields[f"share_{teacher.pk}"] = forms.DecimalField(
                label=str(teacher), min_value=Decimal(".000000001"), max_value=2,
                decimal_places=9, initial=metadata.shares.get(str(teacher.pk)) if metadata else None,
            )

    def shares(self):
        return {name[6:]: str(value) for name, value in self.cleaned_data.items() if name.startswith("share_")}
