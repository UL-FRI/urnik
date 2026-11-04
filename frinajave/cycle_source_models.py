from django.conf import settings
from django.db import models


class CycleSourceSnapshot(models.Model):
    """A semester-scoped revision of one course's Studis teaching entitlement."""

    timetable_set = models.ForeignKey("timetable.TimetableSet", on_delete=models.CASCADE)
    subject_code = models.CharField(max_length=16)
    year = models.PositiveSmallIntegerField()
    semester = models.PositiveSmallIntegerField()
    revision = models.CharField(max_length=64)
    entries = models.JSONField(default=list)
    manager_codes = models.JSONField(default=list)
    previous_entries = models.JSONField(default=list)
    imported_at = models.DateTimeField(auto_now_add=True)
    checked_at = models.DateTimeField(auto_now_add=True)
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "frinajave"
        ordering = ("-pk",)
