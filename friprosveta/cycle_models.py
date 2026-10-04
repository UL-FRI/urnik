from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class CycleReconciliationSettings(models.Model):
    """Authoritative Studis term binding for teacher self-service."""

    timetable = models.OneToOneField("timetable.Timetable", on_delete=models.CASCADE, related_name="cycle_settings")
    timetable_set = models.ForeignKey("timetable.TimetableSet", on_delete=models.PROTECT)
    year = models.PositiveSmallIntegerField()
    semester = models.PositiveSmallIntegerField(choices=((1, "Zimski"), (2, "Letni"), (3, "Celoletni"), (4, "Bločni")))


class ExerciseCycleMetadata(models.Model):
    """Explicit teaching credits for fractional and two-assistant cycles."""

    realization = models.OneToOneField("timetable.ActivityRealization", on_delete=models.CASCADE, related_name="cycle_metadata")
    instruction_type = models.PositiveSmallIntegerField()
    shares = models.JSONField(default=dict)


class CycleChangeProposal(models.Model):
    timetable = models.ForeignKey("timetable.Timetable", on_delete=models.PROTECT, related_name="cycle_proposals")
    subject = models.ForeignKey("friprosveta.Subject", on_delete=models.PROTECT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    source_snapshot = models.ForeignKey("frinajave.CycleSourceSnapshot", on_delete=models.PROTECT)
    activity = models.ForeignKey("friprosveta.Activity", on_delete=models.SET_NULL, null=True)
    realization = models.ForeignKey("timetable.ActivityRealization", on_delete=models.SET_NULL, null=True, blank=True)
    operation = models.CharField(max_length=12, choices=(("add", _("Add")), ("schedule", _("Schedule existing")), ("retire", _("Retire")), ("transfer", _("Transfer")), ("shares", _("Confirm shares"))))
    status = models.CharField(max_length=12, default="PREVIEW", choices=(("PREVIEW", _("Preview")), ("APPLIED", _("Applied")), ("BLOCKED", _("Blocked")), ("STALE", _("Stale")), ("CANCELLED", _("Cancelled"))))
    parameters = models.JSONField(default=dict)
    plan = models.JSONField(default=dict)
    baseline = models.CharField(max_length=64, blank=True)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name="applied_cycle_changes",
    )

    class Meta:
        ordering = ("-created_at", "-pk")
