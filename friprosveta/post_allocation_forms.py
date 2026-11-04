"""Options for published-timetable maintenance commands in Solver setup."""

import shlex

from django import forms

from friprosveta.models import Subject


class MaintenanceForm(forms.Form):
    command_name = None

    def options(self):
        raise NotImplementedError

    def command(self, timetable_slug, *, apply=False):
        tokens = ["python3", "manage.py", self.command_name, timetable_slug]
        options = self.options()
        if apply:
            options["apply"] = True
        for name, value in options.items():
            flag = "--{}".format(name.replace("_", "-"))
            if isinstance(value, bool):
                if value:
                    tokens.append(flag)
            elif isinstance(value, list):
                tokens.extend("{}={}".format(flag, item) for item in value)
            else:
                tokens.append("{}={}".format(flag, value))
        return shlex.join(tokens)


class PublishedMaintenanceForm(MaintenanceForm):
    command_name = 'maintain_published_timetable'
    details = forms.BooleanField(required=False, label='Show detailed results')
    max_extra_students = forms.IntegerField(required=False, min_value=0, initial=2, label='Extra students per section')

    def options(self):
        extra = self.cleaned_data['max_extra_students']
        return {'details': self.cleaned_data['details'], 'max_extra_students': 2 if extra is None else extra}


class CourseMaintenanceForm(MaintenanceForm):
    subject_code = forms.ChoiceField(required=False, label="Course", choices=())

    def __init__(self, *args, timetable, **kwargs):
        super().__init__(*args, **kwargs)
        subjects = Subject.objects.filter(activities__activityset=timetable.activityset).distinct().order_by("code")
        self.fields["subject_code"].choices = [("", "All courses"), *(
            (subject.code, "{} — {}".format(subject.code, subject.name)) for subject in subjects
        )]

    def subject_options(self):
        return {"subject": [self.cleaned_data["subject_code"]]} if self.cleaned_data["subject_code"] else {}


class PrepareLateGroupsForm(CourseMaintenanceForm):
    command_name = "prepare_late_exercise_groups"
    lv_size = forms.IntegerField(min_value=1, initial=15, label="New LV group size")
    av_size = forms.IntegerField(min_value=1, initial=30, label="New AV group size")
    lab_size = forms.IntegerField(min_value=1, initial=15, label="New LAB group size")
    details = forms.BooleanField(required=False, label="Show details (including student IDs)")

    def options(self):
        return {**self.subject_options(), **{
            key: self.cleaned_data[key] for key in ("lv_size", "av_size", "lab_size", "details")
        }}


class PrepareLectureMembershipsForm(CourseMaintenanceForm):
    command_name = 'prepare_lecture_memberships'
    accept_clashes = forms.BooleanField(required=False, label='Accept reported new regular-student lecture clashes')
    details = forms.BooleanField(required=False, label='Show student and course details')

    def options(self):
        return {**self.subject_options(), 'accept_clashes': self.cleaned_data['accept_clashes'],
                'details': self.cleaned_data['details']}


class AssignLateGroupsForm(MaintenanceForm):
    command_name = "assign_late_exercise_groups"
    time_limit = forms.IntegerField(min_value=1, initial=5, label="Solver seconds per activity")
    same_cohort_only = forms.BooleanField(required=False, label="Same study/year cohort only")
    accept_clashes = forms.BooleanField(required=False, label="Accept reported new student clash pairs")
    details = forms.BooleanField(required=False, label="Show group details")

    def options(self):
        return {key: self.cleaned_data[key] for key in (
            "time_limit", "same_cohort_only", "accept_clashes", "details",
        )}


class RedistributeStudentsForm(MaintenanceForm):
    command_name = "redistribute_students"
    time_limit = forms.IntegerField(min_value=1, initial=3, label="Solver seconds per cohort/activity")
    max_extra_students = forms.IntegerField(min_value=0, initial=2, label="Extra students per section")
    passes = forms.IntegerField(min_value=1, initial=2, label="Optimization passes")
    allow_new_clashes = forms.BooleanField(required=False, label="Allow new student clashes")
    details = forms.BooleanField(required=False, label="Show moved student/group IDs")

    def options(self):
        return {key: self.cleaned_data[key] for key in (
            "time_limit", "max_extra_students", "passes", "allow_new_clashes", "details",
        )}


class BalanceAllExercisesForm(MaintenanceForm):
    command_name = 'balance_exercise_groups'
    type = forms.ChoiceField(required=False, choices=(('', 'LV and AV'), ('LV', 'LV'), ('AV', 'AV')),
                             label='Exercise type')
    time_limit = forms.IntegerField(min_value=1, initial=10, label='Solver seconds per course and joint completion')
    details = forms.BooleanField(required=False, label='Show remaining students and placement blockers')
    max_extra_students = forms.IntegerField(required=False, min_value=0, initial=2, label='Extra students per section')

    def options(self):
        extra = self.cleaned_data['max_extra_students']
        return {'all_subjects': True, 'time_limit': self.cleaned_data['time_limit'],
                'max_extra_students': 2 if extra is None else extra,
                'details': self.cleaned_data['details'],
                **({'type': self.cleaned_data['type']} if self.cleaned_data['type'] else {})}


class ReconcilePadExercisesForm(CourseMaintenanceForm):
    command_name = "reconcile_pad_exercises"
    details = forms.BooleanField(required=False, label="Show course and group details")

    def options(self):
        return {**self.subject_options(), "details": self.cleaned_data["details"]}


class PlaceMissingCyclesForm(CourseMaintenanceForm):
    command_name = 'place_missing_cycles'

    def options(self):
        return self.subject_options()


class RetireSurplusCyclesForm(CourseMaintenanceForm):
    command_name = 'retire_surplus_cycles'
    details = forms.BooleanField(required=False, label='Show detailed results')

    def options(self):
        return {**self.subject_options(), 'details': self.cleaned_data['details']}
