from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import render, redirect
from django.urls import path, reverse
from .models import AssistantAccess, AuditEvent
from .forms import AccessForm, SemesterInviteForm
from .access import invite_legacy_assistants, legacy_grant_snapshot, record_legacy_grant_change


@admin.register(AssistantAccess)
class AssistantAccessAdmin(admin.ModelAdmin):
    form = AccessForm
    list_display = ('email', 'batch', 'starts_at', 'expires_at', 'revoked')
    search_fields = ('email', 'batch')
    list_filter = ('batch', 'revoked')
    ordering = ('batch', 'email')
    list_per_page = 100
    change_list_template = 'admin/users/assistantaccess/change_list.html'

    class Media:
        js = ('users/assistant_access_admin.js',)

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, extra_context={
            **(extra_context or {}), 'can_delete_access': self.has_delete_permission(request)})

    def get_actions(self, request):
        actions = super().get_actions(request)
        if 'delete_selected' in actions:
            action, name, _ = actions['delete_selected']
            actions['delete_selected'] = (action, name, 'Delete selected access (revoke immediately)')
        return actions

    def get_urls(self):
        return [path('invite/', self.admin_site.admin_view(self.invite_semester),
            name='users_assistantaccess_invite')] + super().get_urls()

    def invite_semester(self, request):
        if not self.has_add_permission(request):
            raise PermissionDenied
        form = SemesterInviteForm(request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and form.is_valid():
            created_count = invite_legacy_assistants(request.user, form.cleaned_data)
            existing_count = len(form.cleaned_data['emails']) - created_count
            messages.success(request, f'Processed {len(form.cleaned_data["emails"])} unique addresses: granted one-year access to {created_count} new assistants; {existing_count} already had grants. Existing grants were kept; edit them individually to extend or revoke.')
            return redirect(reverse('admin:users_assistantaccess_changelist'))
        context = {**self.admin_site.each_context(request), 'form': form, 'title': 'Invite semester assistants', 'opts': self.model._meta}
        return render(request, 'admin/users/assistantaccess/invite.html', context)

    def save_model(self, request, obj, form, change):
        previous = legacy_grant_snapshot(AssistantAccess.objects.filter(pk=obj.pk).first())
        super().save_model(request, obj, form, change)
        record_legacy_grant_change(request.user, obj, previous)

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            grants = list(queryset.select_for_update())
            for grant in grants:
                AuditEvent.objects.create(actor=request.user, action='access_delete', object_id=str(grant.pk),
                    details={'before': {'email': grant.email, 'batch': grant.batch,
                        'starts_at': grant.starts_at.isoformat(), 'expires_at': grant.expires_at.isoformat(),
                        'revoked': grant.revoked, 'reason': grant.reason},
                        'reason': 'Administrator confirmed deletion of assistant access.'})
            self.model.objects.filter(pk__in=[grant.pk for grant in grants]).delete()

    def delete_model(self, request, obj):
        self.delete_queryset(request, self.model.objects.filter(pk=obj.pk))


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'actor', 'action', 'object_id')
    readonly_fields = ('actor', 'created_at', 'action', 'object_id', 'details')

    def get_queryset(self, request):
        return super().get_queryset(request).filter(hospital__isnull=True)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
