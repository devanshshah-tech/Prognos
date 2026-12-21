from allauth.account.adapter import DefaultAccountAdapter
from allauth.mfa.utils import is_mfa_enabled
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialAccount
from allauth.core.exceptions import ImmediateHttpResponse
from django.shortcuts import redirect
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from allauth.account.models import EmailAddress
from allauth.mfa.adapter import DefaultMFAAdapter
from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings
from django.utils.crypto import salted_hmac
from django.urls import reverse
import base64
from .access import active_grant, can_review
from .workspace_access import (
    authoritative_google_email, recent_admin_google_signin, workspace_invitation_pending, workspace_signin_allowed,
)


class ClosedAccountAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request):
        return False

    def authenticate(self, request, **credentials):
        return None

    def is_reauthentication_required(self, *, app, **kwargs):
        request = self.request
        if (app == 'allauth.mfa' and request and request.user.is_authenticated
                and request.resolver_match and request.resolver_match.url_name == 'mfa_activate_totp'
                and not is_mfa_enabled(request.user) and recent_admin_google_signin(request)):
            return False
        return super().is_reauthentication_required(app=app, **kwargs)


class EncryptedMFAAdapter(DefaultMFAAdapter):
    def cipher(self):
        return MultiFernet([Fernet(base64.urlsafe_b64encode(salted_hmac(
            'patientrecords.mfa.v1', '', secret=secret, algorithm='sha256').digest()))
            for secret in [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]])

    def encrypt(self, text):
        return self.cipher().encrypt(text.encode()).decode()

    def decrypt(self, encrypted_text):
        return self.cipher().decrypt(encrypted_text.encode()).decode()


class InvitedSocialAdapter(DefaultSocialAccountAdapter):
    def can_authenticate_by_email(self, login, email):
        # Google is authoritative for Gmail and verified Workspace identities
        # carrying its hosted-domain claim. An arbitrary third-party Google
        # account's email_verified flag alone is insufficient for linking.
        profile = login.account.extra_data or {}
        authoritative = authoritative_google_email(profile, email)
        if login.account.provider != 'google' or not authoritative:
            return False
        if not any(e.verified and e.email.lower() == email.lower() for e in login.email_addresses):
            return False
        candidates = list(get_user_model().objects.filter(email__iexact=email)[:2])
        return len(candidates) == 1 and candidates[0].is_active and (
            can_review(candidates[0]) or active_grant(email) or workspace_invitation_pending(email))

    def allowed(self, sociallogin):
        if sociallogin.account.provider != 'google':
            return False
        verified = [e.email for e in sociallogin.email_addresses if e.verified]
        return bool(verified) and (any(active_grant(e) for e in verified) or
            (sociallogin.is_existing and can_review(sociallogin.user)) or
            workspace_signin_allowed(sociallogin, verified) or self.applicant_login_allowed(sociallogin, verified))

    def applicant_login_allowed(self, sociallogin, verified):
        if not settings.WORKSPACE_APPLICATIONS_ENABLED:
            return False
        state = sociallogin.state or {}
        profile = sociallogin.account.extra_data or {}
        email = profile.get('email')
        return bool(state.get('next') == reverse('workspace_applications') and state.get('process', 'login') == 'login'
            and sociallogin.user.is_active and not sociallogin.user.is_staff and not sociallogin.user.is_superuser
            and sociallogin.account.uid and isinstance(email, str)
            and (profile.get('email_verified') is True or profile.get('verified_email') is True)
            and authoritative_google_email(profile, email)
            and email.lower() in {value.lower() for value in verified})

    def pre_social_login(self, request, sociallogin):
        if not self.allowed(sociallogin):
            raise ImmediateHttpResponse(redirect('access_denied'))
        # Email authentication can select a pre-created user without creating
        # an EmailAddress. Persist only the matching identity verified by Google,
        # so request-time checks can enforce that user's invitation afterward.
        if sociallogin.is_existing:
            for identity in sociallogin.email_addresses:
                if identity.verified and identity.email.lower() == sociallogin.user.email.lower():
                    try:
                        with transaction.atomic():
                            if EmailAddress.objects.filter(email__iexact=identity.email).exclude(user=sociallogin.user).exists():
                                raise IntegrityError
                            EmailAddress.objects.update_or_create(user=sociallogin.user,
                                email__iexact=identity.email,
                                defaults={'email': identity.email.lower(), 'verified': True})
                            profile = sociallogin.account.extra_data or {}
                            profile_email = profile.get('email')
                            if (not sociallogin.account.pk and authoritative_google_email(profile, identity.email)
                                    and isinstance(profile_email, str) and profile_email.lower() == identity.email.lower()
                                    and workspace_invitation_pending(identity.email)):
                                account, _ = SocialAccount.objects.get_or_create(
                                    provider='google', uid=sociallogin.account.uid,
                                    defaults={'user': sociallogin.user, 'extra_data': profile})
                                if account.user_id != sociallogin.user.pk:
                                    raise IntegrityError
                                sociallogin.account = account
                            changed = []
                            for field, key in [('first_name', 'given_name'), ('last_name', 'family_name')]:
                                value = profile.get(key)
                                if not getattr(sociallogin.user, field) and isinstance(value, str) and value.strip():
                                    limit = sociallogin.user._meta.get_field(field).max_length
                                    setattr(sociallogin.user, field, value.strip()[:limit])
                                    changed.append(field)
                            if changed:
                                sociallogin.user.save(update_fields=changed)
                    except IntegrityError:
                        raise ImmediateHttpResponse(redirect('access_denied')) from None

    def is_open_for_signup(self, request, sociallogin):
        return self.allowed(sociallogin)
