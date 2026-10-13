"""
Log-in and sign-up forms.

Accounts are keyed on email. Django's stock user model still needs a unique
`username`, so sign-up stores the lower-cased address there as well as in
`email`. Two things follow, both deliberate:

* the database's unique constraint on `username` is what finally stops two
  accounts sharing an address — including two submissions that race past the
  form's own check; and
* the stock `ModelBackend` authenticates an email log-in as it stands, with no
  custom authentication backend to maintain.

`aria-invalid` and `aria-describedby` are left to Django, which adds both to
rendered widgets; `templates/accounts/_field.html` renders the help and error
text under the ids it points at.
"""

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, BaseUserCreationForm
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

#: Keyboard and autofill hints for an email input. Addresses are Latin script,
#: so they stay left-to-right in the Arabic layout too.
EMAIL_ATTRS = {
    "inputmode": "email",
    "spellcheck": "false",
    "autocapitalize": "off",
    "dir": "ltr",
    "placeholder": "name@example.com",
}


def _style(form):
    """Give every control the design system's input class."""
    for field in form.fields.values():
        field.widget.attrs.setdefault("class", "field-input")


class LoginForm(AuthenticationForm):
    """Log in with the email address the account was created with."""

    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": _(
            "That email address and password do not match an account. Check "
            "both and try again."
        ),
    }

    def __init__(self, request=None, *args, **kwargs):
        super().__init__(request, *args, **kwargs)

        email = self.fields["username"]
        email.label = _("Email")
        email.widget.input_type = "email"
        email.widget.attrs.update({**EMAIL_ATTRS, "autocomplete": "username"})
        email.error_messages["required"] = _("Please enter the email address you signed up with.")

        self.fields["password"].error_messages["required"] = _("Please enter your password.")
        _style(self)

    def clean_username(self):
        value = self.cleaned_data["username"].strip()
        # Accounts store their address lower-cased. A staff username with no @
        # in it is left exactly as typed.
        return value.lower() if "@" in value else value


class SignUpForm(BaseUserCreationForm):
    """
    A customer account: name, email and password.

    Built on `BaseUserCreationForm` for its password handling — the two entries
    matching, validation against the person's own details, hashing — with the
    username field replaced by an email address.
    """

    #: Hidden field. Bots fill every input they find; people never see this one.
    HONEYPOT_FIELD_NAME = "company_website"

    #: Set by `clean()`. The view then pretends the account was created, for the
    #: reason given on `QuoteRequestForm.clean()`.
    is_spam = False

    error_messages = {
        **BaseUserCreationForm.error_messages,
        "password_mismatch": _(
            "The two passwords do not match. Please type the same password twice."
        ),
        "duplicate_email": _(
            "An account already uses this email address. Log in instead, or use "
            "a different address."
        ),
        "email_too_long": _("Please use an email address of %(max)s characters or fewer."),
    }

    company_website = forms.CharField(
        label=_("Company website"),
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "off", "tabindex": "-1"}),
    )

    class Meta:
        model = get_user_model()
        fields = ("first_name", "last_name", "email")
        labels = {
            "first_name": _("First name"),
            "last_name": _("Last name"),
            "email": _("Email"),
        }
        widgets = {
            "email": forms.EmailInput(attrs={**EMAIL_ATTRS, "autocomplete": "email"}),
        }
        error_messages = {
            "first_name": {"required": _("Please tell us your first name.")},
            "last_name": {"required": _("Please tell us your last name.")},
            "email": {
                "required": _("Please enter an email address for your account."),
                "invalid": _("That does not look like an email address — please check it."),
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Optional on the model, which the admin's own forms rely on; required
        # for a customer signing themselves up.
        for name in ("first_name", "last_name", "email"):
            self.fields[name].required = True

        self.fields["first_name"].widget.attrs.update({"autocomplete": "given-name", "autofocus": True})
        self.fields["last_name"].widget.attrs["autocomplete"] = "family-name"

        password = self.fields["password1"]
        password.help_text = _(
            "At least 8 characters. Avoid common passwords, numbers on their own, "
            "or anything close to your name or email."
        )
        password.error_messages["required"] = _("Please choose a password.")

        confirm = self.fields["password2"]
        confirm.label = _("Confirm password")
        confirm.help_text = ""
        confirm.error_messages["required"] = _("Please type your password a second time.")

        _style(self)

    def clean_first_name(self):
        return " ".join(self.cleaned_data["first_name"].split())

    def clean_last_name(self):
        return " ".join(self.cleaned_data["last_name"].split())

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        user_model = self._meta.model

        # The address is stored as the username too, which is shorter than the
        # email column. Better said here than raised by the database.
        max_length = user_model._meta.get_field(user_model.USERNAME_FIELD).max_length
        if len(email) > max_length:
            raise ValidationError(
                self.error_messages["email_too_long"],
                code="email_too_long",
                params={"max": max_length},
            )

        # Both columns, case-insensitively: an account made in the admin may
        # hold the address in either, in any case.
        if user_model.objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exists():
            raise ValidationError(self.error_messages["duplicate_email"], code="duplicate_email")
        return email

    def clean(self):
        """Record whether the honeypot was filled. See `QuoteRequestForm.clean()`."""
        cleaned_data = super().clean()
        self.is_spam = bool((cleaned_data.get(self.HONEYPOT_FIELD_NAME) or "").strip())
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = user.email
        if commit:
            user.save()
        return user


from django.contrib.auth.forms import PasswordResetForm, SetPasswordForm
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from apps.core.outbox import enqueue


class RecoveryForm(PasswordResetForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)
        self.fields['email'].widget.attrs.update(EMAIL_ATTRS)

    def get_users(self, email):
        # Admin-created users may have duplicate emails. Recover only accounts
        # whose username is the submitted email, following the customer model.
        return (user for user in super().get_users(email.strip())
                if user.username.lower() == email.strip().lower())

    def send_mail(self, subject_template_name, email_template_name, context,
                  from_email, to_email, html_email_template_name=None):
        subject = ''.join(render_to_string(subject_template_name, context).splitlines())
        enqueue(EmailMessage(subject, render_to_string(email_template_name, context), from_email, [to_email]))


class NewPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)
