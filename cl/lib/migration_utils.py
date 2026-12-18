"""Helpers for data migrations."""

lazy from collections.abc import Iterable

from django.contrib.auth.hashers import make_password
from django.contrib.auth.management import create_permissions
from django.core.management import call_command
from django.core.serializers import base, python
from django.utils import timezone
from rest_framework.authtoken.models import Token
lazy from django.apps.registry import Apps
lazy from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def load_migration_fixture(
    apps: Apps,
    schema_editor: BaseDatabaseSchemaEditor,
    fixture: str,
    app_label: str,
) -> None:
    """Load a fixture during a migration.

    This is a rather un-fun utility to load a fixture during a migration. It
    works by monkey patching the normal fixture code with code that can load
    fixtures at a certain point in a migration, ie, not using the current state
    of the models.

    For more information, see this answer:

    https://stackoverflow.com/a/39743581/64911

    Args:
        apps: Apps at the state of the migration.
        schema_editor: The schema at the time of the migration.
        fixture: A path to the fixture to be loaded.
        app_label: The app label the fixture should be loaded into.
    """
    # Save the old _get_model_from_node() function. django-stubs omit this
    # private method.
    # pyrefly: ignore[missing-attribute]
    old_get_model = python.Deserializer._get_model_from_node

    # Define new _get_model_from_node() function here, which utilizes the apps
    # argument to get the historical version of a model. This piece of code is
    # directly stolen from python.Deserializer._get_model_from_node, unchanged.
    def _get_model_from_node(model_identifier):
        try:
            return apps.get_model(model_identifier)
        except LookupError, TypeError:
            raise base.DeserializationError(
                f"Invalid model identifier: '{model_identifier}'"
            )

    # Replace the _get_model_from_node() function on the module so loaddata can use it
    python.Deserializer._get_model_from_node = staticmethod(
        _get_model_from_node
    )

    try:
        # Call loaddata command
        call_command("loaddata", fixture, app_label=app_label)
    finally:
        # Restore old _get_model_from_node() function
        python.Deserializer._get_model_from_node = staticmethod(old_get_model)


def make_new_user(
    apps: Apps,
    schema_editor: BaseDatabaseSchemaEditor,
    username: str,
    email: str,
    permission_codenames: Iterable[str],
) -> None:
    """Create a user with an unusable password, a confirmed profile, and the given permissions."""
    User = apps.get_model(
        "auth",
        "User",
    )
    UserProfile = apps.get_model("users", "UserProfile")
    Permission = apps.get_model("auth", "Permission")
    new_user = User.objects.create(
        username=username,
        email=email,
        password=make_password(None),  # Unusable password
        date_joined=timezone.now(),
    )
    UserProfile.objects.create(
        user=new_user,
        email_confirmed=True,
    )

    # Give the user permissions
    # https://stackoverflow.com/a/41564061/64911
    for app_config in apps.get_app_configs():
        # create_permissions() skips apps without a models module, which
        # includes every app in historical migration state. Any truthy value
        # gets past that check.
        # pyrefly: ignore[bad-assignment]
        app_config.models_module = True
        create_permissions(app_config, verbosity=0)
        app_config.models_module = None

    for codename in permission_codenames:
        p = Permission.objects.get(codename=codename)
        new_user.user_permissions.add(p)

    Token.objects.get_or_create(user_id=new_user.id)
