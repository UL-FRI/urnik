from django import forms
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.db.models import Q
from django.forms.utils import ErrorList
from django.utils.translation import gettext_lazy as _

import frinajave
import friprosveta.models
import timetable.models
from timetable.models import Allocation


class ActivityAntiDemocraticForm(forms.ModelForm):
    class Meta:
        model = timetable.models.Activity
        exclude = ("groups", "locations", "mustNotOverlap")
        widgets = {
            "name": forms.HiddenInput(),
            "short_name": forms.HiddenInput(),
            "activityset": forms.HiddenInput(),
            "type": forms.HiddenInput(),
            "duration": forms.HiddenInput(),
        }


class AllocationMoveForm(forms.ModelForm):
    class Meta:
        model = Allocation
        fields = ("id", "start", "day", "classroom")


class AllocationNoIdPlaceForm(forms.ModelForm):
    class Meta:
        model = Allocation
        fields = ("start", "day", "classroom")


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = friprosveta.models.Activity
        fields = ("teachers",)
        widgets = {"teachers": FilteredSelectMultiple("Izvajalci", is_stacked=False)}

    class Media:
        extend = False  # remove this once django is fixed. See below.
        css = {"all": ("admin/css/forms.css",)}
        # This is an ugly workaround because SelectFilter depends on jquery which is not in Media
        # js = ('/admin/jsi18n/', 'admin/js/jquery.js', 'admin/js/jquery.init.js',
        #    'admin/js/core.js', 'admin/js/SelectBox.js', 'admin/js/SelectFilter2.js')
        js = (
            "admin/js/jsi18n.js",
            "admin/js/jquery.js",
            "admin/js/jquery.init.js",
            "admin/js/core.js",
            "admin/js/SelectBox.js",
            "admin/js/SelectFilter2.js",
        )


class NajavePercentageForm(forms.ModelForm):
    class Meta:
        model = frinajave.models.TeacherSubjectCycles
        fields = ("cycles", "cycles_on_site", "instruction_type", "comment")
        widgets = {
            "comment": forms.Textarea(attrs={"rows": 1, "cols": 20}),
        }

    def clean_cycles_on_site(self):
        cycles_on_site = self.cleaned_data.get("cycles_on_site")
        cycles = self.cleaned_data.get("cycles")
        if cycles_on_site is None:
            return cycles
        if cycles is not None and cycles_on_site > cycles:
            raise forms.ValidationError("On-site cycles cannot exceed this teacher's cycles.")
        return cycles_on_site


class ActivityLongRequirementsForm(forms.ModelForm):
    class Meta:
        model = friprosveta.models.Activity
        exclude = ("groups", "locations", "mustNotOverlap", "before", "teachers")

    class Media:
        js = ("js/jquery-1.7.1.min.js", "js/activities.js")

    def __init__(
        self,
        data=None,
        files=None,
        auto_id="id_%s",
        prefix=None,
        initial=None,
        error_class=ErrorList,
        label_suffix=":",
        empty_permitted=False,
        instance=None,
    ):
        super(ActivityLongRequirementsForm, self).__init__(
            data,
            files,
            auto_id,
            prefix,
            initial,
            error_class,
            label_suffix,
            empty_permitted,
            instance,
        )


class ActivityMinimalForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        self.teacher = kwargs.pop("teacher", None)
        self.timetable = kwargs.pop("timetable", None)
        self.min_physical_cycle_percentage = kwargs.pop(
            "min_physical_cycle_percentage", 100
        )
        super().__init__(*args, **kwargs)
        # Set up the requirements field but don't make it globally required
        # We'll validate per resource group instead
        self.fields['requirements'].required = False
        self.fields['requirements'].queryset = self.fields['requirements'].queryset.filter(
            archived=False
        )
        if self.is_bound:
            # Radio groups submit their value directly as well as through the
            # checkbox mirrors. Normalize it on the server for no-JS clients.
            requirements_name = self.add_prefix("requirements")
            submitted = self.data.getlist(requirements_name) if hasattr(self.data, "getlist") else self.data.get(requirements_name, [])
            selected = list(submitted) if isinstance(submitted, (list, tuple)) else [submitted] if submitted else []
            data = self.data.copy()
            for group in timetable.models.ResourceGroup.objects.filter(exactly_one=True):
                radio_name = "{}_group_{}_{}".format(requirements_name, group.pk, self.instance.pk)
                if radio_name in data:
                    group_ids = {str(pk) for pk in group.resources.values_list("pk", flat=True)}
                    selected = [value for value in selected if str(value) not in group_ids]
                    if data[radio_name]:
                        selected.append(data[radio_name])
            if hasattr(data, "setlist"):
                data.setlist(requirements_name, selected)
            else:
                data[requirements_name] = selected
            self.data = data
        if "lecture_split" in self.fields:
            if self.instance.type == "P" and self.instance.duration == 3:
                self.fields["lecture_split"].required = False
                self.fields["lecture_split"].help_text = (
                    "Če vam tri ure skupaj ne ustrezajo, izberite želeno razdelitev."
                )
            else:
                self.fields["lecture_split"].widget = forms.HiddenInput()

    def resource_validation_data(self):
        """The same explicit and room-capability rules used by browser and server."""
        if hasattr(self, "_resource_validation_data"):
            return self._resource_validation_data
        resource_ids = set(self.fields["requirements"].queryset.values_list("pk", flat=True))
        conflicts = list(timetable.models.ResourceIncompatibility.objects.filter(
            resource_a_id__in=resource_ids, resource_b_id__in=resource_ids,
        ).values_list("resource_a_id", "resource_b_id"))
        profiles = None
        if self.timetable is not None and self.timetable.classroomset_id and self.instance.pk:
            rooms = self.timetable.classrooms.filter(is_virtual=False)
            if self.instance.required_rooms.exists():
                rooms = rooms.filter(pk__in=self.instance.required_rooms.values("pk"))
            else:
                rooms = rooms.filter(location__in=self.instance.locations.all())
            rooms = list(rooms.prefetch_related("resources"))
            if rooms:
                profiles = sorted({tuple(sorted(resource.pk for resource in room.resources.all())) for room in rooms})
        self._resource_validation_data = {
            "conflicts": conflicts, "room_profiles": profiles,
            "messages": {
                "required": _("Choose at least one option in '%(group)s'."),
                "exactly_one": _("Choose exactly one option in '%(group)s'."),
                "conflict": _("'%(first)s' cannot be combined with '%(second)s'."),
                "no_room": _("No available classroom supports this resource combination: %(resources)s."),
                "change_selection": _("Unselect the conflicting option first to choose this resource."),
            },
        }
        return self._resource_validation_data
    
    def clean_requirements(self):
        """Validate that at least one resource is selected from each required group."""
        selected_resources = self.cleaned_data.get('requirements')
        if selected_resources is None:
            selected_resources = []
        
        # Get all resource groups with constraints
        required_groups = timetable.models.ResourceGroup.objects.filter(
            required=True, resources__archived=False
        ).distinct()
        exactly_one_groups = timetable.models.ResourceGroup.objects.filter(
            exactly_one=True, resources__archived=False
        ).distinct()
        
        errors = []
        
        # Check required groups (at least one)
        for group in required_groups:
            group_resources = group.resources.filter(archived=False)
            selected_count = sum(1 for resource in selected_resources if resource in group_resources)
            
            if selected_count == 0:
                errors.append(f"Prosimo, izberite vsaj eno zahtevo iz skupine '{group.name}'")
        
        # Check exactly_one groups (exactly one)
        for group in exactly_one_groups:
            group_resources = group.resources.filter(archived=False)
            selected_count = sum(1 for resource in selected_resources if resource in group_resources)
            
            if selected_count == 0:
                errors.append(f"Prosimo, izberite natančno eno zahtevo iz skupine '{group.name}'")
            elif selected_count > 1:
                errors.append(f"Iz skupine '{group.name}' lahko izberete samo eno zahtevo (trenutno izbranih: {selected_count})")
        selected_ids = [resource.id for resource in selected_resources]
        incompatible_resources = timetable.models.ResourceIncompatibility.objects.filter(
            Q(resource_a_id__in=selected_ids, resource_b_id__in=selected_ids)
            | Q(resource_b_id__in=selected_ids, resource_a_id__in=selected_ids)
        ).select_related("resource_a", "resource_b")
        for incompatibility in incompatible_resources:
            errors.append(
                "Zahtev '{}' in '{}' ni mogoče izbrati skupaj".format(
                    incompatibility.resource_a,
                    incompatibility.resource_b,
                )
            )

        profiles = self.resource_validation_data()["room_profiles"]
        if not errors and selected_ids and profiles is not None and not any(
            set(selected_ids).issubset(profile) for profile in profiles
        ):
            errors.append(_("No available classroom supports this resource combination: %(resources)s.") % {
                "resources": ", ".join(resource.name for resource in selected_resources),
            })
        
        if errors:
            raise forms.ValidationError(errors)
        
        return selected_resources

    def save(self, commit=True):
        instance = super().save(commit=False)
        if commit:
            instance.save()
            self.save_m2m()
        return instance

    class Meta(ActivityLongRequirementsForm.Meta):
        model = friprosveta.models.Activity
        exclude = (
            "groups",
            "short_name",
            "locations",
            "mustNotOverlap",
            "before",
            "teachers",
            "activityRealizations",
            "requirements_per_student",
            "ready_to_schedule",
            "lecture_type",
            "subject",
            "required_rooms",
            "cycles_on_site",
        )
        widgets = {
            "requirements": FilteredSelectMultiple("Zahteve", is_stacked=False),
            "name": forms.HiddenInput(),
            "short_name": forms.HiddenInput(),
            "activityset": forms.HiddenInput(),
            "type": forms.HiddenInput(),
            "duration": forms.HiddenInput(),
        }

    class Media:
        extend = False  # remove this once django is fixed. See below.
        css = {"all": ("admin/css/forms.css",)}
        js = (
            "admin/js/jsi18n.js",
            "admin/js/vendor/jquery/jquery.js",
            "admin/js/jquery.init.js",
            "admin/js/core.js",
            "admin/js/SelectBox.js",
            "admin/js/SelectFilter2.js",
        )


ActivityMinimalFormset = forms.models.modelformset_factory(
    friprosveta.models.Activity, form=ActivityMinimalForm, extra=0, can_delete=False
)
