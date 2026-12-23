"""Admin behaviour for things that are for every region or only some (RegionScoped models).

Registration questions and document types: administrators manage all of them, including the
ones for every region; an organizer sees those read-only and manages ones whose regions are
all theirs. An item shared with a region they don't run is read-only for them too, so one
region can't change what another region's teams are asked.
"""

from django.core.exceptions import PermissionDenied

from accounts.roles import ALL_REGIONS, Role, has_role, region_scope


def manages_everything(user):
    """Administrators manage every question and document type, like the rest of the admin."""
    return has_role(user, Role.ADMINISTRATOR)


def own_regions(user):
    """ALL_REGIONS (everything, including every-region items), or the set of region IDs the
    user manages items for. ALL_REGIONS is None, so test with `is`, not truthiness."""
    if manages_everything(user):
        return ALL_REGIONS
    scope = region_scope(user, Role.ORGANIZER)
    if scope is ALL_REGIONS:  # an organizer for every region still can't change every-region items
        from core.models import Region

        return set(Region.objects.values_list("pk", flat=True))
    return set(scope)


def may_manage(user, region_ids):
    """Whether `user` may create or change an item limited to `region_ids` (empty: every region)."""
    regions = own_regions(user)
    if regions is ALL_REGIONS:
        return True
    return bool(region_ids) and set(region_ids) <= regions


class RegionOwnedAdminMixin:
    """For admins of RegionScoped models: lists, permissions and the Regions picker."""

    def get_queryset(self, request):
        qs = super().get_queryset(request).prefetch_related("regions")
        regions = own_regions(request.user)
        return qs if regions is ALL_REGIONS else qs.for_region(regions)

    def _may_change(self, request, obj):
        if obj is None:
            regions = own_regions(request.user)
            return regions is ALL_REGIONS or bool(regions)
        return may_manage(request.user, obj.region_ids)

    def has_view_permission(self, request, obj=None):
        regions = own_regions(request.user)
        return regions is ALL_REGIONS or bool(regions) or super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return self._may_change(request, None)

    def has_change_permission(self, request, obj=None):
        return self._may_change(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._may_change(request, obj) and super().has_delete_permission(request, obj)

    def get_changelist_instance(self, request):
        changelist = super().get_changelist_instance(request)
        if own_regions(request.user) is not ALL_REGIONS:
            changelist.list_editable = ()  # the list mixes in rows they can't change
        return changelist

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        field = super().formfield_for_manytomany(db_field, request, **kwargs)
        if db_field.name == "regions" and field is not None:
            regions = own_regions(request.user)
            if regions is not ALL_REGIONS:
                field.queryset = field.queryset.filter(pk__in=regions)
                field.required = True
                field.help_text = "Only these regions' teams. Pick one or more of your regions."
        return field

    def save_related(self, request, form, formsets, change):
        # The picker already limits the choices; this is the server-side check (the admin view is
        # one transaction, so refusing here undoes the save).
        if not may_manage(request.user, {r.pk for r in form.cleaned_data.get("regions", [])}):
            raise PermissionDenied
        super().save_related(request, form, formsets, change)

    def region_label(self, obj):
        return obj.regions_label
