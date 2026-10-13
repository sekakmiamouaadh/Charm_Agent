from django.contrib import admin, messages
from django.core.mail import EmailMessage
from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from apps.core.outbox import enqueue
from .models import BetaEnrollment


@admin.register(BetaEnrollment)
class BetaEnrollmentAdmin(admin.ModelAdmin):
    list_display = ('email', 'status', 'joined_at', 'verified_at', 'invited_at')
    search_fields = ('email', 'user__first_name', 'user__last_name')
    list_filter = ('verified_at', 'invited_at')
    readonly_fields = ('user', 'email', 'joined_at', 'verified_at', 'invited_at')
    actions = ['invite']

    def has_add_permission(self, request):
        return False

    @admin.action(description='Invite verified customers and queue onboarding notice')
    def invite(self, request, queryset):
        count = 0
        for pk in queryset.values_list('pk', flat=True):
            with transaction.atomic():
                row = BetaEnrollment.objects.select_for_update().select_related('user').get(pk=pk)
                if not row.is_verified or row.invited_at:
                    continue
                enqueue(EmailMessage('Your Charm beta invitation',
                    'You have been invited to the Charm beta. Our team will contact you with onboarding details. '
                    'The assistant is not yet available on the website.\n\n' + settings.PUBLIC_SITE_URL + reverse('accounts:beta_status'),
                    settings.DEFAULT_FROM_EMAIL, [row.email]))
                row.invited_at = timezone.now()
                row.save(update_fields=['invited_at'])
                count += 1
        self.message_user(request, f'{count} invitation(s) queued.', messages.SUCCESS)
