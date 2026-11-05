"""A small independently saved grid for one teacher/activity pair."""

from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from timetable.models import TeacherActivityTimePreference, WEEKDAYS, WORKHOURS


ACTIVITY_TIME_LEVELS = (
    ("", _("No activity preference")),
    ("HATE", _("Prefer to avoid")),
    ("CANT", _("Unavailable for this activity")),
    ("WANT", _("Prefer this time")),
)
MAX_ACTIVITY_HATE = 5
MAX_ACTIVITY_WANT = 15


class TeacherActivityTimeForm(forms.Form):
    class Media:
        js = ("js/jquery-1.7.1.min.js", "js/preferences.js")
        css = {"all": ("css/teacher_preferences.css",)}

    def __init__(self, *args, timetable, teacher, activity, editable=True, **kwargs):
        kwargs.setdefault("auto_id", "id_activity_{}_%s".format(activity.pk))
        super().__init__(*args, **kwargs)
        self.timetable, self.teacher, self.activity = timetable, teacher, activity
        from .services.activity_time_preferences import activity_time_overlay
        self.overlay = activity_time_overlay(timetable, activity, teacher)
        self.group_locked_slots = set(self.overlay["slots"]) if activity.type == "P" else set()
        self.preferences = TeacherActivityTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, teacher=teacher, activity=activity,
        )
        existing = {}
        self.original_slots = {}
        for preference in self.preferences:
            for hour in preference.hours():
                existing[(preference.day, hour)] = preference.level
                self.original_slots[(preference.day, hour)] = (preference.level, preference.weight)
        self.rows = []
        for hour_index, (hour, hour_label) in enumerate(WORKHOURS):
            cells = []
            for day, day_label in WEEKDAYS:
                name = "slot_{}_{}".format(day, hour_index)
                group_locked = (day, hour) in self.group_locked_slots
                self.fields[name] = forms.ChoiceField(
                    choices=ACTIVITY_TIME_LEVELS, required=False, disabled=not editable or group_locked,
                    initial="" if group_locked else existing.get((day, hour), ""),
                    label="{} {}".format(day_label, hour_label),
                    widget=forms.Select(attrs={
                        "class": "activity-time-choice", "aria-label": "{} {}".format(day_label, hour_label),
                    }),
                )
                cells.append({"field": self[name], "day": day, "hour": hour, "group_locked": group_locked})
            self.rows.append({"hour": hour_label, "cells": cells})

    def clean(self):
        cleaned = super().clean()
        for level, limit in (("HATE", MAX_ACTIVITY_HATE), ("WANT", MAX_ACTIVITY_WANT)):
            if sum(value == level for value in cleaned.values()) > limit:
                label = dict(ACTIVITY_TIME_LEVELS)[level]
                self.add_error(None, _("Choose at most %(limit)s hours of '%(level)s' per activity.") % {
                    "limit": limit, "level": label,
                })
        return cleaned

    @transaction.atomic
    def save(self):
        if not self.is_valid():
            raise ValueError("Cannot save an invalid activity preference grid.")
        preferences = []
        for day, _label in WEEKDAYS:
            previous, start, duration = ("", 1.0), WORKHOURS[0][0], 0
            for hour_index in range(len(WORKHOURS) + 1):
                level = self.cleaned_data.get("slot_{}_{}".format(day, hour_index), "")
                original = self.original_slots.get((day, WORKHOURS[hour_index][0])) if hour_index < len(WORKHOURS) else None
                weight = original[1] if original and original[0] == level else 1.0
                value = (level, weight)
                if value != previous:
                    if previous[0]:
                        preferences.append(TeacherActivityTimePreference(
                            teacher=self.teacher, activity=self.activity,
                            preferenceset=self.timetable.preferenceset,
                            day=day, start=start, duration=duration, level=previous[0], weight=previous[1],
                        ))
                    start = WORKHOURS[hour_index][0] if hour_index < len(WORKHOURS) else None
                    previous, duration = value, 0
                duration += 1
        self.preferences.delete()
        TeacherActivityTimePreference.objects.bulk_create(preferences)
        return preferences


def activity_time_editor_context(form, *, editable):
    """Share the same editor and overlay between teacher settings and its direct URL."""
    overlay = form.overlay
    for row in form.rows:
        for cell in row["cells"]:
            slot = (cell["day"], cell["hour"])
            cell["group_reasons"] = overlay["slots"].get(slot, [])
            cell["blocked_group_count"] = len({
                group_id for reason in cell["group_reasons"] for group_id in reason["group_ids"]
            })
            cell["all_groups_blocked"] = bool(overlay["groups"]) and cell["blocked_group_count"] == len(overlay["groups"])
            cell["global_unavailable"] = slot in overlay["global_unavailable"]
    return {
        "form": form, "timetable": form.timetable, "activity": form.activity,
        "teacher": form.teacher, "overlay": overlay, "editable": editable, "weekdays": WEEKDAYS,
        "has_group_locked_slots": bool(form.group_locked_slots),
    }
