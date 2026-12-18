"""Forms for starting single sign-on."""

from typing import Any

from django import forms

from cl.users.forms import OptInConsentForm


class SSOStartForm(forms.Form):
    """The one field on the "sign in with SSO" page."""

    email = forms.EmailField(
        label="Your work email address",
        widget=forms.EmailInput(
            attrs={
                "class": "form-control input-lg",
                "autocomplete": "email",
                "autofocus": "on",
            }
        ),
    )


class SSOConsentForm(OptInConsentForm):
    """Registration's consent box, for an account SSO is about to make.

    The person has just signed in at their IdP, so the captcha is dropped.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form without the captcha field."""
        super().__init__(*args, **kwargs)
        del self.fields["hcaptcha"]
