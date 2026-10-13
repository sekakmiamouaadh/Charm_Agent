from django.contrib import admin

from .models import TokenBudget, TokenUsage


class TokenUsageInline(admin.TabularInline):
    model = TokenUsage
    extra = 0
    fields = ("month", "prompt_tokens", "completion_tokens", "held_tokens")
    readonly_fields = ("month", "prompt_tokens", "completion_tokens")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(TokenBudget)
class TokenBudgetAdmin(admin.ModelAdmin):
    list_display = ("user", "guest_label", "monthly_cap", "current_usage", "current_hold")
    list_select_related = ("user",)
    search_fields = ("user__username", "user__email", "guest_token")
    autocomplete_fields = ("user",)
    fields = ("user", "guest_token", "monthly_cap")
    inlines = (TokenUsageInline,)

    @admin.display(description="Guest session")
    def guest_label(self, obj):
        return obj.guest_token[:8] if obj.guest_token else "—"

    @admin.display(description="Used this month")
    def current_usage(self, obj):
        from .quota import current_month
        usage = obj.months.filter(month=current_month()).first()
        return usage.used_tokens if usage else 0

    @admin.display(description="Held this month")
    def current_hold(self, obj):
        from .quota import current_month
        usage = obj.months.filter(month=current_month()).first()
        return usage.held_tokens if usage else 0
