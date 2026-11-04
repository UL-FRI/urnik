from django import template
from timetable.models import ResourceGroup

register = template.Library()


@register.inclusion_tag('friprosveta/resource_groups_widget.html')
def render_resource_groups(form_field, activity_id):
    """
    Render resources grouped by their resource groups.
    
    Args:
        form_field: The requirements form field
        activity_id: The activity ID for unique field naming
    
    Returns:
        Context for the template
    """
    # Get all resource groups ordered by order and name
    allowed_resources = list(form_field.field.queryset.select_related('group'))
    allowed_ids = {resource.pk for resource in allowed_resources}
    resource_groups = ResourceGroup.objects.prefetch_related('resources').all()
    
    # Get the selected resources (if any)
    selected_ids = []
    if form_field.value():
        selected_ids = [int(id) for id in form_field.value()]
    
    # Organize resources by group
    grouped_resources = []
    ungrouped_resources = []
    
    for group in resource_groups:
        resources = []
        for resource in group.resources.all():
            if resource.archived or resource.pk not in allowed_ids:
                continue
            resources.append({
                'id': resource.id,
                'name': resource.name,
                'selected': resource.id in selected_ids
            })
        
        if resources:
            grouped_resources.append({
                'group': group,
                'resources': resources
            })
    
    # Get ungrouped resources
    for choice in allowed_resources:
        if choice.group_id is not None or choice.archived:
            continue
        ungrouped_resources.append({
            'id': choice.id,
            'name': choice.name,
            'selected': choice.id in selected_ids
        })
    
    return {
        'form_field': form_field,
        'activity_id': activity_id,
        'grouped_resources': grouped_resources,
        'ungrouped_resources': ungrouped_resources,
        'disabled': form_field.field.disabled,
        'resource_validation': form_field.form.resource_validation_data(),
        'resource_validation_id': '{}-resource-rules'.format(form_field.auto_id),
    }
