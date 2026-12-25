"""Generate the next chunk of pre-generated sitemap URLs."""

from django.conf import settings
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS
lazy from django.core.management.base import CommandParser

from cl.lib.command_utils import VerboseCommand, logger
from cl.sitemaps_infinite.sitemap_generator import (
    generate_urls_chunk,
    reset_sitemaps_cursor,
)

# The alias --use-replica reads from: the scanning replica, configured through
# the DB_SCANNING_REPLICA_* environment variables, which the corpus importer
# also reads from, so that batch work stays off the primary and the API's
# read pool.
REPLICA_DB_ALIAS = "scanning-replica"


class Command(VerboseCommand):
    """Generate the next chunk of sitemap URLs, continuing from the saved cursor."""

    help = """The command starts or continues the sitemap urls generation.
    The place where the generation was stopped last time is saved into the redis cache and then loaded when the command starts"""

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the force-regenerate and use-replica flags."""
        parser.add_argument(
            "--force-regenerate",
            action="store_true",
            required=False,
            help="Force all cached pages to be regenerated",
        )
        parser.add_argument(
            "--use-replica",
            action="store_true",
            default=False,
            help="Read the sitemap items from the scanning replica instead "
            "of the primary. Refused where that replica is not configured.",
        )

    def handle(self, *args, **options):
        """Generate a chunk of URLs, first resetting the cursor if forced.

        Raises:
            CommandError: When --use-replica is given but the scanning
                replica isn't configured, rather than silently reading from
                the primary.
        """
        database = DEFAULT_DB_ALIAS
        if options["use_replica"]:
            if REPLICA_DB_ALIAS not in settings.DATABASES:
                raise CommandError(
                    "--use-replica needs the scanning replica database, "
                    "which isn't set up here."
                )
            database = REPLICA_DB_ALIAS

        if options["force_regenerate"]:
            reset_sitemaps_cursor()
            logger.info("Sitemaps cursor was reset successfully.")

        generate_urls_chunk(options["force_regenerate"], database=database)
