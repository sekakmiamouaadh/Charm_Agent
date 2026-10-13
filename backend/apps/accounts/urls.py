"""
Account routes.

Inside `i18n_patterns` like every public page, so the forms are reachable at
both `/account/login/` and `/ar/account/login/`.
"""

from django.urls import path
from django.views.generic import TemplateView

from . import mobile_sessions, views

app_name = "accounts"

urlpatterns = [
    path("mobile-session/", mobile_sessions.register, name="mobile_session_register"),
    path("mobile-session/refresh/", mobile_sessions.refresh, name="mobile_session_refresh"),
    path("mobile-session/revoke/", mobile_sessions.revoke, name="mobile_session_revoke"),
    path('password-reset/', views.PasswordResetView.as_view(), name='password_reset'),
    path('password-reset/sent/', TemplateView.as_view(template_name='accounts/password_reset_done.html'), name='password_reset_done'),
    path('reset/<uidb64>/<token>/', views.PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('password-reset/complete/', TemplateView.as_view(template_name='accounts/password_reset_complete.html'), name='password_reset_complete'),
    path('beta/', views.BetaStatusView.as_view(), name='beta_status'),
    path('verify/<str:token>/', views.VerifyEmailView.as_view(), name='verify_email'),
    path("login/", views.LoginView.as_view(), name="login"),
    path("signup/", views.SignUpView.as_view(), name="signup"),
    path("logout/", views.LogoutView.as_view(), name="logout"),
]
