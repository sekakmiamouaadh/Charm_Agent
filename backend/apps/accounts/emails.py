from django.conf import settings
from django.core import signing
from django.core.mail import EmailMessage
from django.urls import reverse
from django.utils.translation import gettext as _
from apps.core.outbox import enqueue


def queue_verification(enrollment):
    token = signing.dumps({'user': enrollment.user_id, 'email': enrollment.email}, salt='beta-email')
    url = settings.PUBLIC_SITE_URL + reverse('accounts:verify_email', kwargs={'token': token})
    enqueue(EmailMessage(_('Confirm your email for Charm'),
        _('Confirm this email address to activate your Charm Home Agent account. This link expires in 24 hours.')
        + '\n\n' + url + '\n\n' + _('If you did not request this, you can ignore this email.'),
        settings.DEFAULT_FROM_EMAIL, [enrollment.email]))
