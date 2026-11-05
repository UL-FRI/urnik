"""
Timetable-related models: Timetable, TimetableSet, TimetableSite, and Allocation.
"""
import datetime

from django.contrib.sites.models import Site
from django.contrib.sites.shortcuts import get_current_site
from django.core.validators import MaxValueValidator
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy

from .constants import WEEKDAYS, WEEKDAYSSLO, WORKHOURS, AFTERHOURS


class PreferenceSet(models.Model):
    def __str__(self):
        return self.name

    # children = models.ManyToManyField(PreferenceSet, symetrical = False)
    created = models.DateTimeField(default=datetime.datetime.now)
    slug = models.SlugField()
    name = models.CharField(max_length=64)
    locked = models.BooleanField(default=False)


class TimetableSet(models.Model):
    def __str__(self):
        return self.name

    slug = models.SlugField()
    public = models.BooleanField(default=False)
    name = models.CharField(max_length=64)
    modified = models.DateTimeField(auto_now_add=True)
    timetables = models.ManyToManyField("Timetable", related_name="timetable_sets")

    @property
    def allocations(self):
        return Allocation.objects.filter(
            Q(timetable__timetable_sets__pk=self.pk)
            | Q(timetable__respected_by__timetable_sets__pk=self.pk)
        ).distinct()


def default_timetable_set():
    return TimetableSet.objects.filter(public=True).order_by("-modified")[0]


def default_timetable(request):
    """
    Get the default Timetable for the given site.
    When more than one Timetable is default the latest is chosen.
    When no public Timetable is default for the given Site the exception is thrown.

    The exception is:
    - Site.NotFoundException when site is not found.
    - IndexError when no public timetable exists for a given site.
    """
    all_timetables = Timetable.objects.all()
    current_site = get_current_site(request)
    current_site_default_timetables = all_timetables.filter(
        timetablesite__site=current_site, public=True, timetablesite__default=True
    )
    return current_site_default_timetables.order_by("-start")[0]


class TimetableSite(models.Model):
    """
    Mapping between sites and timetables. Only timetables connected to the given site
    are available on the site. Some timetables for the site can be marked as default.
    """

    timetable = models.ForeignKey(
        "Timetable",
        on_delete=models.CASCADE,
        help_text=_("Timetable to show on the given site"),
        verbose_name=_("Timetable"),
    )
    site = models.ForeignKey(Site, on_delete=models.CASCADE)
    default = models.BooleanField()

    def __str__(self):
        desc = "{} => {}".format(self.site.domain, self.timetable.name)
        if self.default:
            desc += " (DEFAULT)"
        return desc


class Timetable(models.Model):
    def __str__(self):
        return self.name

    # respects = models.ManyToManyField('self', blank=True)
    activityset = models.ForeignKey(
        "ActivitySet", blank=True, null=True, on_delete=models.CASCADE
    )

    preferenceset = models.ForeignKey(
        "PreferenceSet", blank=True, null=True, on_delete=models.CASCADE
    )
    groupset = models.ForeignKey(
        "GroupSet",
        blank=True,
        null=True,
        related_name="timetables",
        on_delete=models.CASCADE,
    )
    classroomset = models.ForeignKey(
        "ClassroomSet",
        blank=True,
        null=True,
        related_name="timetables",
        on_delete=models.CASCADE,
    )

    respects = models.ManyToManyField(
        "self", related_name="respected_by", symmetrical=False, blank=True
    )

    @property
    def allocations(self):
        return Allocation.objects.filter(
            Q(timetable__pk=self.pk) | Q(timetable__respected_by__pk=self.pk)
        )

    @property
    def classrooms(self):
        return self.classroomset.classrooms

    @property
    def realizations(self):
        from .activities import ActivityRealization
        return ActivityRealization.objects.filter(
            activity__activityset=self.activityset
        )

    @property
    def preferences(self):
        return self.preferenceset.preferences

    name = models.CharField(max_length=64)
    slug = models.SlugField()
    public = models.BooleanField(default=False)
    start = models.DateField(default=datetime.date.today)
    end = models.DateField(default=datetime.date.today)
    preference_deadline = models.DateField(default=datetime.date.today)
    min_physical_cycle_percentage = models.PositiveSmallIntegerField(
        default=100,
        validators=[MaxValueValidator(100)],
        help_text=gettext_lazy(
            "On-site percentage used to calculate a course's remote exercise-cycle allowance."
        ),
    )
    trading_enabled = models.BooleanField(default=True, help_text="Allow teachers to create and manage trade requests")

    @property
    def activities(self):
        return self.activityset.activities

    @property
    def teachers(self):
        return self.activityset.teachers

    @property
    def groups(self):
        return self.groupset.groups


class Allocation(models.Model):
    def __str__(self):
        # return "{0} {1} {2}".format(self.classroom, self.day, self.start)
        name = ""
        teachers = ""
        duration = "0"
        tt = "?"
        try:
            name = self.activityRealization.activity.name
            teachers = " ".join(
                [str(i) for i in self.activityRealization.teachers.all()]
            )
            duration = str(self.duration)
            tt = str(self.timetable)
        except Exception:
            return "Error"
        s = (
            teachers
            + " ["
            + name
            + "]"
            + " "
            + str(self.classroom)
            + " "
            + self.day
            + " "
            + self.start
            + " (+"
            + duration
            + ")"
            + " "
            + tt
        )
        return s

    def mail_representation_from(self):
        return "{0}, {1}, {2} ob {3}".format(
            self.activityRealization.activity.name,
            self.classroom,
            WEEKDAYSSLO[self.day],
            self.start,
        )

    def mail_representation_to(self):
        return "{0}, {1} ob {2}".format(
            self.classroom, WEEKDAYSSLO[self.day], self.start
        )

    timetable = models.ForeignKey(
        Timetable, related_name="own_allocations", on_delete=models.CASCADE
    )
    # respected_by = models.ManyToManyField(Timetable, related_name='allocations')
    activityRealization = models.ForeignKey(
        "ActivityRealization", related_name="allocations", on_delete=models.CASCADE
    )
    classroom = models.ForeignKey("Classroom", null=True, on_delete=models.CASCADE)
    day = models.CharField(max_length=3, choices=WEEKDAYS)
    start = models.CharField(max_length=5, choices=WORKHOURS)

    def clean(self):
        if (self.classroom_id and self.activityRealization_id and self.classroom.is_virtual
                and self.activityRealization.activity.type not in ("LV", "AV", "LAB")):
            raise ValidationError({"classroom": _("Only exercise activities can be taught online.")})
        if self.classroom_id and self.activityRealization_id and self.activityRealization.activity.type in ("LV", "AV", "LAB"):
            from friprosveta.services.course_delivery import check_delivery_room
            try:
                check_delivery_room(self.activityRealization.activity, self.timetable, self.activityRealization_id, self.classroom.is_virtual)
            except ValueError as error:
                raise ValidationError({"classroom": str(error)}) from error

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    @property
    def end(self):
        endi = WORKHOURS.index((self.start, self.start)) + self.duration
        if endi >= len(WORKHOURS):
            return AFTERHOURS[0]
        return WORKHOURS[endi][0]

    @property
    def duration(self):
        return self.activityRealization.duration

    @property
    def teachers(self):
        return self.activityRealization.teachers

    @property
    def groups(self):
        """
        Return the QuerySet of groups on this realization.
        """
        return self.activityRealization.groups.all()

    @property
    def hours(self):
        i = WORKHOURS.index((self.start, self.start))
        hours = WORKHOURS[i : min(len(WORKHOURS), i + self.duration)]
        return [hour[0] for hour in hours]

    @property
    def are_groups_available(self):
        """
        Return True if groups on this allocation are available according to
        their GroupTimePreferences (with level CANT).
        Returns False otherwise.
        """
        return len(self.groups_not_available) == 0

    @property
    def groups_not_available(self):
        """
        Return the list of not-available groups in the allocation timeslot.
        """
        return [
            group
            for group in self.groups
            if not group.is_available(self.day, set(self.hours))
        ]

    @property
    def start_within_working_hours(self):
        """
        Return the set of allocations that starts when this allocation is active.
        """
        return Allocation.objects.filter(
            timetable=self.timetable, day=self.day, start__in=self.hours
        ).exclude(id=self.id)

    def is_classroom_too_small(self):
        """
        Return True if the classroom is too small for this allocation.
        """
        return self.activityRealization.size > self.classroom.capacity

    def is_classroom_too_big(self, percentage):
        """
        Return True if the classroom is too big for this allocation.
        At least percentage (given as float between 0 and 1)
        has to be filled.
        """
        min_group_size = self.classroom.capacity * percentage
        return self.activityRealization.size < min_group_size


class TradeRequest(models.Model):
    """
    Represents a request from a teacher to trade the TIME SLOT of one of their allocations
    with another teacher's allocation time slot. The subject and teacher remain the same,
    only the day/time changes. For example: Teacher A teaches "Math" on Monday 8AM and 
    wants to trade with Teacher B who teaches "Physics" on Wednesday 10AM - after the trade,
    Teacher A teaches "Math" on Wednesday 10AM and Teacher B teaches "Physics" on Monday 8AM.
    """
    
    STATUS_CHOICES = [
        ('OPEN', gettext_lazy('Open')),
        ('MATCHED', gettext_lazy('Matched')),
        ('PENDING_APPROVAL', gettext_lazy('Pending Approval')),
        ('APPROVED', gettext_lazy('Approved')),
        ('REJECTED', gettext_lazy('Rejected')),
        ('CANCELLED', gettext_lazy('Cancelled')),
        ('EXPIRED', gettext_lazy('Expired')),
    ]

    destination_invalidated = models.BooleanField(
        default=False,
        editable=False,
        help_text="The requested destination cannot be verified and must be reconfirmed in a new request.",
    )
    
    # The teacher making the request
    requesting_teacher = models.ForeignKey(
        'Teacher', 
        related_name='trade_requests_made',
        on_delete=models.CASCADE
    )
    
    # The allocation the teacher wants to give away
    offered_allocation = models.ForeignKey(
        Allocation,
        related_name='trade_requests_offering',
        on_delete=models.CASCADE
    )

    # Snapshot of the offered allocation at request time
    original_offered_day = models.CharField(
        max_length=3,
        choices=WEEKDAYS,
        null=True,
        blank=True,
        help_text="Offered allocation day at request time"
    )
    original_offered_start = models.CharField(
        max_length=5,
        choices=WORKHOURS,
        null=True,
        blank=True,
        help_text="Offered allocation start time at request time"
    )
    original_offered_classroom = models.ForeignKey(
        'Classroom',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trade_requests_original_classroom',
        help_text="Offered allocation classroom at request time"
    )
    
    # The allocation the teacher wants to receive (optional - can be "any suitable")
    desired_allocation = models.ForeignKey(
        Allocation,
        related_name='trade_requests_wanting',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text="Specific allocation desired, leave empty for 'any suitable'"
    )

    # Snapshot of the desired selection at request time
    original_desired_allocation = models.ForeignKey(
        Allocation,
        related_name='trade_requests_original_desired_allocation',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Desired allocation at request time"
    )
    
    # Alternative criteria for desired allocation when desired_allocation is None
    desired_day = models.CharField(
        max_length=3, 
        choices=WEEKDAYS, 
        null=True, 
        blank=True,
        help_text="Preferred day for the trade"
    )
    original_desired_day = models.CharField(
        max_length=3,
        choices=WEEKDAYS,
        null=True,
        blank=True,
        help_text="Preferred day at request time"
    )
    desired_start_time = models.CharField(
        max_length=5, 
        choices=WORKHOURS, 
        null=True, 
        blank=True,
        help_text="Preferred start time"
    )
    original_desired_start_time = models.CharField(
        max_length=5,
        choices=WORKHOURS,
        null=True,
        blank=True,
        help_text="Preferred start time at request time"
    )
    desired_duration = models.IntegerField(
        null=True, 
        blank=True,
        help_text="Preferred duration in hours"
    )
    original_desired_duration = models.IntegerField(
        null=True,
        blank=True,
        help_text="Preferred duration in hours at request time"
    )
    desired_classroom = models.ForeignKey(
        'Classroom',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trade_requests_desired_classroom',
        help_text="Preferred classroom for the new time slot"
    )
    original_desired_classroom = models.ForeignKey(
        'Classroom',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trade_requests_original_desired_classroom',
        help_text="Preferred classroom at request time"
    )
    
    # Request details
    reason = models.TextField(
        blank=True,
        help_text=gettext_lazy("Optional reason for the trade request")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this request expires (optional)"
    )
    
    # Status tracking
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='OPEN'
    )
    
    # For matched requests
    matched_with = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='matched_request',
        help_text="The trade request this one is matched with"
    )
    
    # Approval tracking
    approved_by = models.ForeignKey(
        'Teacher',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='approved_trades',
        help_text="Administrator who approved/rejected the trade"
    )
    approval_date = models.DateTimeField(null=True, blank=True)
    approval_notes = models.TextField(
        blank=True,
        help_text="Notes from the administrator about the approval/rejection"
    )
    
    # Teacher rejection tracking (when a teacher rejects before admin approval)
    teacher_rejected_by = models.ForeignKey(
        'Teacher',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rejected_trade_offers',
        help_text="Teacher who rejected this trade offer"
    )
    teacher_rejection_reason = models.TextField(
        blank=True,
        help_text="Reason given by teacher for rejecting the trade"
    )
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'created_at']),
            models.Index(fields=['requesting_teacher', 'status']),
            models.Index(fields=['offered_allocation']),
            models.Index(fields=['desired_allocation']),
        ]
    
    def clean(self):
        """Validate the trade request."""
        from django.core.exceptions import ValidationError
        
        # Ensure the requesting teacher actually teaches the offered allocation
        # Only check this if both fields are set (during form validation, requesting_teacher might not be set yet)
        if hasattr(self, 'offered_allocation') and self.offered_allocation and hasattr(self, 'requesting_teacher') and self.requesting_teacher:
            if not self.offered_allocation.teachers.filter(id=self.requesting_teacher.id).exists():
                raise ValidationError(_("You can only trade allocations that you teach."))
        
        # Ensure desired allocation criteria are not conflicting
        if hasattr(self, 'desired_allocation') and self.desired_allocation and (self.desired_day or self.desired_start_time or self.desired_duration or self.desired_classroom_id):
            raise ValidationError(_("Cannot specify both a specific desired allocation and desired criteria."))
    
    def save(self, *args, **kwargs):
        """Save the trade request without automatic matching to prevent admin hanging."""
        if not self.pk:
            if self.offered_allocation and not self.original_offered_day:
                self.original_offered_day = self.offered_allocation.day
                self.original_offered_start = self.offered_allocation.start
                self.original_offered_classroom = self.offered_allocation.classroom

            if self.desired_allocation and not self.original_desired_allocation:
                self.original_desired_allocation = self.desired_allocation

            if self.desired_allocation:
                if self.original_desired_day is None:
                    self.original_desired_day = self.desired_allocation.day
                if self.original_desired_start_time is None:
                    self.original_desired_start_time = self.desired_allocation.start
                if self.original_desired_duration is None:
                    self.original_desired_duration = self.desired_allocation.duration
                if self.original_desired_classroom is None:
                    self.original_desired_classroom = self.desired_allocation.classroom

            if self.original_desired_day is None:
                self.original_desired_day = self.desired_day
            if self.original_desired_start_time is None:
                self.original_desired_start_time = self.desired_start_time
            if self.original_desired_duration is None:
                self.original_desired_duration = self.desired_duration
            if self.original_desired_classroom is None:
                self.original_desired_classroom = self.desired_classroom

        # Clean the model before saving
        self.clean()
        
        # Call the original save method
        super().save(*args, **kwargs)
        
        # Note: Automatic matching is disabled to prevent performance issues in admin.
        # Use the admin action "Find potential matches" or call find_potential_matches() manually.
    
    def __str__(self):
        teacher_str = str(self.requesting_teacher) if hasattr(self, 'requesting_teacher') and self.requesting_teacher else "Unknown Teacher"
        offered_str = str(self.offered_allocation) if hasattr(self, 'offered_allocation') and self.offered_allocation else "Unknown Allocation"
        
        if self.desired_allocation:
            return f"{teacher_str} wants to trade {offered_str} for {self.desired_allocation}"
        else:
            criteria = []
            if self.desired_day:
                criteria.append(f"day:{self.desired_day}")
            if self.desired_start_time:
                criteria.append(f"time:{self.desired_start_time}")
            if self.desired_duration:
                criteria.append(f"duration:{self.desired_duration}h")
            
            criteria_str = ", ".join(criteria) if criteria else "any suitable allocation"
            return f"{teacher_str} wants to trade {offered_str} for {criteria_str}"
    
    def is_expired(self):
        """Check if this trade request has expired."""
        if self.expires_at:
            return timezone.now() > self.expires_at
        return False
    
    def can_match_with(self, other_request):
        """
        Check if this trade request can be matched with another trade request.
        Returns True if they form a valid trade pair.
        """
        if not isinstance(other_request, TradeRequest):
            return False
        
        if self.status != 'OPEN' or other_request.status != 'OPEN':
            return False

        if self.destination_invalidated or other_request.destination_invalidated:
            return False

        if self.offered_allocation.timetable_id != other_request.offered_allocation.timetable_id:
            return False
        
        if self.requesting_teacher == other_request.requesting_teacher:
            return False
        
        # Skip teacher validation check here for performance - it's validated in clean() method
        # when the TradeRequest is created
        
        # Case 1: Both have specific desired allocations and they match cross-wise
        if (self.desired_allocation and other_request.desired_allocation and
            self.desired_allocation == other_request.offered_allocation and
            other_request.desired_allocation == self.offered_allocation):
            return True
        
        # Case 2: One has specific desired allocation, the other has criteria
        if self.desired_allocation == other_request.offered_allocation:
            return self._matches_criteria(other_request, self.offered_allocation)
        
        if other_request.desired_allocation == self.offered_allocation:
            return self._matches_criteria(self, other_request.offered_allocation)
        
        # Case 3: Both have criteria - check if they mutually satisfy
        if (not self.desired_allocation and not other_request.desired_allocation):
            return (self._matches_criteria(self, other_request.offered_allocation) and
                    self._matches_criteria(other_request, self.offered_allocation))
        
        return False
    
    def _matches_criteria(self, request, allocation):
        """Check if an allocation matches the criteria specified in a trade request."""
        if request.desired_day and allocation.day != request.desired_day:
            return False
        
        if request.desired_start_time and allocation.start != request.desired_start_time:
            return False
        
        if request.desired_duration and allocation.duration != request.desired_duration:
            return False

        if request.desired_classroom_id and allocation.classroom_id != request.desired_classroom_id:
            return False
        
        return True
    
    def find_potential_matches(self):
        """Find all potential matching trade requests for this request."""
        # Use select_related and prefetch_related to avoid N+1 queries
        potential_matches = TradeRequest.objects.filter(
            status='OPEN',
            offered_allocation__timetable_id=self.offered_allocation.timetable_id,
        ).exclude(
            requesting_teacher=self.requesting_teacher
        ).exclude(
            id=self.id
        ).select_related(
            'requesting_teacher', 
            'offered_allocation__activityRealization',
            'desired_allocation__activityRealization'
        ).prefetch_related(
            'offered_allocation__activityRealization__teachers',
            'desired_allocation__activityRealization__teachers'
        )
        
        matches = []
        for request in potential_matches:
            if self.can_match_with(request):
                matches.append(request)
        
        return matches
    
    def auto_match(self):
        """
        Automatically match this trade request with the first suitable match found.
        Returns the created TradeMatch or None if no match found.
        """
        if self.status != 'OPEN':
            return None
        
        for candidate in self.find_potential_matches():
            try:
                return self.create_match(candidate)
            except ValueError:
                # A request may have been changed or cancelled after the list was built.
                continue
        return None
    
    def create_match(self, other_request):
        """Create a match between this request and another request."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope, validate_trade_terms

        if not self.pk or not other_request.pk or self.pk == other_request.pk:
            raise ValueError(_("Trade requests must be saved and different before matching."))
        with transaction.atomic():
            timetable_id = TradeRequest.objects.values_list(
                'offered_allocation__timetable_id', flat=True
            ).get(pk=self.pk)
            lock_trade_scope(timetable_id)
            requests = {
                item.pk: item for item in TradeRequest.objects.select_for_update().filter(
                    pk__in=(self.pk, other_request.pk)
                ).order_by('pk')
            }
            first, second = requests[self.pk], requests[other_request.pk]
            if not first.can_match_with(second):
                raise ValueError(_("Cannot match these trade requests"))
            allocations = {
                item.pk: item for item in Allocation.objects.select_for_update().filter(
                    pk__in=(first.offered_allocation_id, second.offered_allocation_id)
                ).order_by('pk')
            }
            offered_1 = allocations[first.offered_allocation_id]
            offered_2 = allocations[second.offered_allocation_id]
            validate_trade_terms(first, offered_1, offered_2)
            validate_trade_terms(second, offered_2, offered_1)

            first.status = second.status = 'MATCHED'
            first.matched_with = second
            second.matched_with = first
            first.save()
            second.save()
            match = TradeMatch.objects.create(request_1=first, request_2=second)
            self.status, self.matched_with = first.status, second
            other_request.status, other_request.matched_with = second.status, first
            return match

    def cancel(self, *, expired=False):
        """Close an active request and invalidate its pending match, if any."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope

        with transaction.atomic():
            lock_trade_scope(self.offered_allocation.timetable_id)
            request = TradeRequest.objects.select_for_update().get(pk=self.pk)
            if request.status not in ('OPEN', 'MATCHED', 'PENDING_APPROVAL'):
                raise ValueError(_("Only active trade requests can be closed."))
            matches = list(TradeMatch.objects.select_for_update().filter(
                Q(request_1_id=request.pk) | Q(request_2_id=request.pk),
                status='PENDING_APPROVAL',
            ).order_by('pk'))
            counterpart = None
            if request.matched_with_id:
                counterpart = TradeRequest.objects.select_for_update().get(pk=request.matched_with_id)
            for match in matches:
                match.status = 'REJECTED'
                match.reviewed_at = timezone.now()
                match.review_notes = 'A participating request expired.' if expired else 'Cancelled by a participating teacher.'
                match.save(update_fields=('status', 'reviewed_at', 'review_notes'))
            request.status = 'EXPIRED' if expired else 'CANCELLED'
            request.matched_with = None
            # Closing obsolete requests must not revalidate their allocation ownership.
            # Persist only the locked status fields, never changed trade terms.
            models.Model.save(request, update_fields=('status', 'matched_with'))
            reopened = counterpart is not None and counterpart.status == 'MATCHED'
            if reopened:
                counterpart.status = 'OPEN'
                counterpart.matched_with = None
                models.Model.save(counterpart, update_fields=('status', 'matched_with'))
            self.status = request.status
            self.matched_with = None
            return reopened
    
    def reject_by_teacher(self, teacher, reason=""):
        """Reject this trade request by a teacher (before admin approval)."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope

        with transaction.atomic():
            lock_trade_scope(self.offered_allocation.timetable_id)
            request = TradeRequest.objects.select_for_update().get(pk=self.pk)
            if request.status != 'OPEN':
                raise ValueError(_("Can only reject open trade requests"))
            if (not request.desired_allocation_id or
                    not request.desired_allocation.teachers.filter(pk=teacher.pk).exists()):
                raise ValueError(_("You cannot reject this trade request."))
            request.status = 'REJECTED'
            request.teacher_rejected_by = teacher
            request.teacher_rejection_reason = reason
            request.approval_date = timezone.now()
            models.Model.save(request, update_fields=(
                'status', 'teacher_rejected_by', 'teacher_rejection_reason', 'approval_date',
            ))
            self.status = request.status


class TradeMatch(models.Model):
    """
    Represents a matched pair of trade requests that are pending approval.
    """
    
    STATUS_CHOICES = [
        ('PENDING_APPROVAL', 'Pending Approval'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
        ('EXECUTED', 'Executed'),
    ]
    
    request_1 = models.ForeignKey(
        TradeRequest,
        related_name='matches_as_request_1',
        on_delete=models.CASCADE
    )
    request_2 = models.ForeignKey(
        TradeRequest,
        related_name='matches_as_request_2',
        on_delete=models.CASCADE
    )
    
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='PENDING_APPROVAL'
    )
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    # Approval details
    reviewed_by = models.ForeignKey(
        'Teacher',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Administrator who reviewed this match"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(
        blank=True,
        help_text="Notes from the reviewer"
    )
    
    # Execution details
    executed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the trade was actually executed"
    )
    executed_by = models.ForeignKey(
        'Teacher',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='executed_trades',
        help_text="Who executed the trade"
    )
    
    class Meta:
        ordering = ['-created_at']
        unique_together = ['request_1', 'request_2']
    
    def __str__(self):
        return f"Trade Match: {self.request_1.requesting_teacher} ↔ {self.request_2.requesting_teacher}"
    
    def approve(self, reviewer, notes=""):
        """Approve this trade match and swap the allocations."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope, validate_trade_destinations, validate_trade_terms
        
        with transaction.atomic():
            lock_trade_scope(self.request_1.offered_allocation.timetable_id)
            match = TradeMatch.objects.select_for_update().get(pk=self.pk)
            if match.status != 'PENDING_APPROVAL':
                raise ValueError(_("This trade has already been reviewed."))
            requests = {
                request.pk: request for request in TradeRequest.objects.select_for_update().filter(
                    pk__in=(match.request_1_id, match.request_2_id)
                ).order_by('pk')
            }
            first = requests[match.request_1_id]
            second = requests[match.request_2_id]
            if (first.status != 'MATCHED' or second.status != 'MATCHED' or
                    first.matched_with_id != second.pk or second.matched_with_id != first.pk):
                raise ValueError(_("This trade is no longer matched and cannot be approved."))

            # Swap the timeslots and classrooms
            locked_allocations = {
                allocation.pk: allocation for allocation in Allocation.objects.select_for_update().filter(
                    pk__in=(first.offered_allocation_id, second.offered_allocation_id)
                ).order_by('pk')
            }
            alloc1 = locked_allocations[first.offered_allocation_id]
            alloc2 = locked_allocations[second.offered_allocation_id]
            if alloc1.pk == alloc2.pk or alloc1.timetable_id != alloc2.timetable_id:
                raise ValueError(_("The allocations cannot be swapped."))
            if (not alloc1.teachers.filter(pk=first.requesting_teacher_id).exists() or
                    not alloc2.teachers.filter(pk=second.requesting_teacher_id).exists()):
                raise ValueError(_("The teachers no longer teach their offered allocations."))
            validate_trade_terms(first, alloc1, alloc2)
            validate_trade_terms(second, alloc2, alloc1)
            validate_trade_destinations([
                (alloc1, alloc2.day, alloc2.start, alloc2.classroom),
                (alloc2, alloc1.day, alloc1.start, alloc1.classroom),
            ])
            
            # Store original timeslot info
            temp_day = alloc1.day
            temp_start = alloc1.start
            temp_classroom = alloc1.classroom
            
            # Swap allocation 1 to allocation 2's timeslot
            alloc1.day = alloc2.day
            alloc1.start = alloc2.start
            alloc1.classroom = alloc2.classroom
            alloc1.save()
            
            # Swap allocation 2 to allocation 1's original timeslot
            alloc2.day = temp_day
            alloc2.start = temp_start
            alloc2.classroom = temp_classroom
            alloc2.save()
            
            # Update the trade match status
            match.status = 'APPROVED'
            match.reviewed_by = reviewer
            match.reviewed_at = timezone.now()
            match.review_notes = notes
            match.save()
            
            # Update the trade requests
            for trade_request in (first, second):
                trade_request.status = 'APPROVED'
                trade_request.approved_by = reviewer
                trade_request.approval_date = match.reviewed_at
                trade_request.approval_notes = notes
                trade_request.save()
            self.status = match.status
    
    def reject(self, reviewer, notes=""):
        """Reject this trade match."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope

        with transaction.atomic():
            lock_trade_scope(self.request_1.offered_allocation.timetable_id)
            match = TradeMatch.objects.select_for_update().get(pk=self.pk)
            if match.status != 'PENDING_APPROVAL':
                raise ValueError(_("This trade has already been reviewed."))
            requests = list(TradeRequest.objects.select_for_update().filter(
                pk__in=(match.request_1_id, match.request_2_id)
            ).order_by('pk'))
            if (len(requests) != 2 or any(request.status != 'MATCHED' for request in requests) or
                    requests[0].matched_with_id != requests[1].pk or
                    requests[1].matched_with_id != requests[0].pk):
                raise ValueError(_("This trade is no longer matched."))
            match.status = 'REJECTED'
            match.reviewed_by = reviewer
            match.reviewed_at = timezone.now()
            match.review_notes = notes
            match.save()
            for request in requests:
                request.status = 'REJECTED'
                request.approved_by = reviewer
                request.approval_date = match.reviewed_at
                request.approval_notes = notes
                request.matched_with = None
                models.Model.save(request, update_fields=(
                    'status', 'approved_by', 'approval_date', 'approval_notes', 'matched_with',
                ))
            self.status = match.status


    def execute_trade(self, executor):
        """Mark an already approved time-slot swap as executed; teachers do not change."""
        from django.db import transaction
        from timetable.trade_validation import lock_trade_scope

        with transaction.atomic():
            lock_trade_scope(self.request_1.offered_allocation.timetable_id)
            match = TradeMatch.objects.select_for_update().get(pk=self.pk)
            if match.status != 'APPROVED':
                raise ValueError(_("Can only execute approved trades"))
            if match.request_1.status != 'APPROVED' or match.request_2.status != 'APPROVED':
                raise ValueError(_("Both trade requests must be approved before execution."))
            for request, received in (
                (match.request_1, match.request_2),
                (match.request_2, match.request_1),
            ):
                allocation = request.offered_allocation
                if (allocation.day != received.original_offered_day or
                        allocation.start != received.original_offered_start or
                        allocation.classroom_id != received.original_offered_classroom_id):
                    raise ValueError(_("The approved time-slot swap has not been applied."))

            match.status = 'EXECUTED'
            match.executed_at = timezone.now()
            match.executed_by = executor
            match.save()
            self.status = match.status


# SET_NULL alone loses the distinction between an unspecified and a deleted room.
# Record invalidation before Django clears either room reference. Optional day/time
# snapshots cannot act as markers: a room-only request legitimately has neither.
@receiver(pre_delete, sender='timetable.Classroom')
def invalidate_deleted_trade_destination(sender, instance, using, **kwargs):
    TradeRequest.objects.using(using).filter(
        Q(desired_classroom_id=instance.pk) | Q(original_desired_classroom_id=instance.pk),
        status__in=('OPEN', 'MATCHED', 'PENDING_APPROVAL'),
    ).update(destination_invalidated=True)
