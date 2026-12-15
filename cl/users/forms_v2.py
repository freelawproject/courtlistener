"""Forms for the user's profile pages on the new stack (v2)."""

from django import forms

from cl.lib import widgets
from cl.users.forms import PasswordConfirmForm as V1PasswordConfirmForm


class PasswordConfirmForm(V1PasswordConfirmForm):
    """The v1 password confirmation form, with the new-stack widget.

    The password check comes from the v1 form, so the two cannot drift
    apart. The v1 widget carries Bootstrap classes, a placeholder and
    autofocus; this one leaves the label to describe the field and doesn't
    move focus past the page's content on load. Once the password is
    rejected, the re-rendered field takes focus, so screen readers announce
    its error.
    """

    password = forms.CharField(
        label="Confirm your password to continue...",
        strip=False,
        widget=widgets.PasswordInput(),
    )

    def full_clean(self) -> None:
        """Validates the form, then focuses the password field if it failed."""
        super().full_clean()
        if "password" in self.errors:
            self.fields["password"].widget.attrs["autofocus"] = True
