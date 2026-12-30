"""Forms for creating and editing notes."""

from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.forms import ModelForm
lazy from django.db import models

from cl.favorites.models import Note
from cl.favorites.utils import get_note_for_target

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from django.contrib.auth.models import AnonymousUser, User


class NoteForm(ModelForm):
    """Create/edit form for a user's Note; content_type/object_id are hidden inputs."""

    class Meta:
        model = Note
        exclude = ("user",)
        fields = (
            "id",
            "content_type",
            "object_id",
            "name",
            "notes",
        )
        widgets = {
            "id": forms.HiddenInput(),
            "content_type": forms.HiddenInput(),
            "object_id": forms.HiddenInput(),
            "name": forms.TextInput(
                attrs={
                    "id": "save-note-name-field",
                    "class": "form-control",
                    "maxlength": "100",
                }
            ),
            "notes": forms.Textarea(
                attrs={
                    "class": "bottom form-control",
                    "id": "save-note-notes-field",
                    "maxlength": "600",
                }
            ),
        }

    def clean(self) -> dict[str, Any]:
        """Confirm content_type/object_id resolve to a real row."""
        cleaned_data = super().clean() or {}
        content_type = cleaned_data.get("content_type")
        object_id = cleaned_data.get("object_id")
        if content_type and object_id is not None:
            try:
                content_type.get_object_for_this_type(pk=object_id)
            except ObjectDoesNotExist:
                self.add_error("object_id", "No such object exists.")
        return cleaned_data


async def get_note_form_for(
    obj: models.Model,
    user: AnonymousUser | User,
    name: str | Callable[[], Awaitable[str]],
    form_class: type[NoteForm] = NoteForm,
) -> NoteForm:
    """Build a NoteForm for a noteable object: bound to the user's existing Note if one exists, else blank and pre-filled.

    Args:
        obj: A noteable model instance (see NOTEABLE_MODELS).
        user: The user requesting the form, possibly anonymous.
        name: The suggested default value for the note's "name" field,
            used only when no existing Note is found. Pass an async callable
            instead of a plain string to defer computing it -- e.g. audio
            pages only know their case name via their parent Docket, so
            deferring means that extra query never runs when a Note already
            exists and the name ends up unused.
        form_class: The NoteForm subclass to build, for pages that render
            the V2 form. A form that declares default_name gets the
            suggested name even when the user has a note, so the name is
            computed then too.

    Returns:
        A form_class bound to the user's existing Note for obj, or an
        unsaved one pre-filled with obj's content_type/object_id.
    """
    note = await sync_to_async(get_note_for_target)(type(obj), obj.pk, user)
    if note is not None:
        initial = {}
        if "default_name" in form_class.base_fields:
            initial["default_name"] = await name() if callable(name) else name
        return form_class(instance=note, initial=initial)

    resolved_name = await name() if callable(name) else name
    content_type = await sync_to_async(ContentType.objects.get_for_model)(
        type(obj)
    )
    return form_class(
        initial={
            "content_type": content_type.pk,
            "object_id": obj.pk,
            "name": resolved_name,
            "default_name": resolved_name,
        }
    )
