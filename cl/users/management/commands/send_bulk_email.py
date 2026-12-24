"""Send an approved mailing to the addresses in its recipients CSV.

A mailing is a directory on the media volume, under
``MEDIA_ROOT/bulk_email/<slug>/``, holding its bodies, metadata and recipients
(see ``cl.users.bulk_email`` for the files), so sending one needs no deploy.
Examples of each file are in ``cl/users/test_assets/bulk_email/example/``.

A run is a dry run unless ``--send`` is given, and ``--send`` needs the
approval code that the dry run prints, so what goes out is what somebody
looked at. ``--preview-to`` sends the rendered mailing to staff first.

Each address is added to the mailing's ``sent.log`` once it's sent, so a run
that dies partway through can be restarted with the same command and will
pick up where it left off. That also covers the run being stopped by the
emergency brake in ``cl.lib.email_backends``, which halts all outgoing email,
alerts included, as we approach our daily quota: use ``--limit`` to spread a
large mailing over several days instead of tripping it.
"""

import fcntl
import os
import time
from typing import Any
lazy import argparse

from django.core.mail import get_connection
from django.core.management.base import CommandError
from django.views.decorators.debug import sensitive_variables

from cl.lib.command_utils import VerboseCommand, logger
from cl.users.bulk_email import (
    BulkEmailError,
    Mailing,
    Recipient,
    load_mailing,
    load_recipients,
    make_message,
    read_sent_log,
)

#: Messages per second to aim for, so a mailing doesn't starve alert email of
#: our sending quota.
RATE = 10.0


class Command(VerboseCommand):
    """Send one approved mailing to the recipients in its CSV."""

    help = (
        "Send a mailing uploaded to MEDIA_ROOT/bulk_email/<slug>/ to the "
        "addresses in its recipients.csv. Reports what it would do unless "
        "--send is given."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the mailing and the sending options."""
        parser.add_argument(
            "mailing",
            help="The mailing's slug: its directory under "
            "MEDIA_ROOT/bulk_email/.",
        )
        parser.add_argument(
            "--send",
            action="store_true",
            default=False,
            help="Actually send the emails. Requires --approve.",
        )
        parser.add_argument(
            "--approve",
            metavar="CODE",
            help="The approval code printed by the dry run. Sending is "
            "refused if the templates or the recipients have changed since.",
        )
        parser.add_argument(
            "--preview-to",
            nargs="+",
            default=[],
            metavar="EMAIL",
            help="Send the rendered mailing to these addresses, using the "
            "first recipient's variables, and stop. For checking how it "
            "looks before a real run.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Send at most this many messages, then stop. Re-run the "
            "command later to send the rest.",
        )

    # Our Sentry hook drops the local variables of every frame under this,
    # which here hold the recipient list. Logs name no addresses either.
    @sensitive_variables()
    def handle(self, *args: Any, **options: Any) -> None:
        """Load the mailing and the list, report on them, then send."""
        super().handle(*args, **options)
        if (limit := options["limit"]) is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        try:
            mailing = load_mailing(options["mailing"])
            if not (recipients := load_recipients(mailing)):
                raise BulkEmailError(
                    "The recipients CSV has no usable addresses."
                )
            # Building the MIME message makes Django check the headers, such
            # as refusing a multi-line subject, before the run rather than on
            # its first send.
            make_message(mailing, recipients[0]).message()
        except (BulkEmailError, ValueError) as error:
            raise CommandError(str(error)) from error

        already_sent = read_sent_log(mailing)
        unsent = [r for r in recipients if r.email.lower() not in already_sent]
        pending = unsent[:limit]

        self.stdout.write(
            f"{mailing.slug} (sha256:{mailing.checksum})\n"
            f"Subject:  {mailing.subject}\n"
            f"From:     {mailing.from_email}\n"
            f"Reply-To: {', '.join(mailing.reply_to) or '(none)'}\n"
            f"Headers:  {mailing.headers or '(none)'}\n"
            f"HTML:     {'yes' if mailing.html else 'no, text only'}\n"
            f"{len(recipients)} usable address(es), "
            f"{len(recipients) - len(unsent)} already sent; "
            f"{len(pending)} to send."
        )

        if preview_to := options["preview_to"]:
            self.send_preview(mailing, recipients[0], preview_to)
            return

        if not options["send"]:
            message = make_message(mailing, recipients[0])
            self.stdout.write(
                f"\nFirst message, as {recipients[0].email}:\n\n"
                f"{message.body}\n\n"
                f"Dry run. To send it: --send --approve "
                f"{mailing.approval_code}"
            )
            return

        if options["approve"] != mailing.approval_code:
            raise CommandError(
                "--approve doesn't match the mailing's files. Do a dry run, "
                "review it, and pass the approval code it prints."
            )
        if not pending:
            self.stdout.write("Nothing to send.")
            return
        self.send(mailing, pending)

    def send_preview(
        self, mailing: Mailing, recipient: Recipient, addresses: list[str]
    ) -> None:
        """Send the mailing to the given addresses for a look at it.

        Args:
            mailing: The mailing to render.
            recipient: The recipient whose variables to render it with.
            addresses: Where to send the preview.
        """
        message = make_message(mailing, recipient)
        message.to = addresses
        message.subject = f"[PREVIEW] {message.subject}"
        get_connection().send_messages([message])
        self.stdout.write(
            f"Previewed as {recipient.email} to {', '.join(addresses)}."
        )

    def send(self, mailing: Mailing, pending: list[Recipient]) -> None:
        """Send the mailing one message at a time, logging each address.

        Messages go out one by one because a failure partway through a batch
        can't tell us which of its messages were sent, so neither recording
        nor forgetting the whole batch would be right. An address is logged
        once its message is accepted; a message that fails isn't, and the run
        stops so a re-run can retry it.

        The email backend drops banned addresses and queues the ones waiting
        out a bounce backoff, sending neither now. Those are logged too, so a
        re-run doesn't retry them, but they're reported apart from the sent.

        The sent log is locked for the whole run, so two runs of the same
        mailing can't both send to the same people.

        Args:
            mailing: The mailing to send.
            pending: The recipients to send it to.
        """
        connection = get_connection()
        sent = suppressed = 0
        with mailing.sent_log.open("a", encoding="utf-8") as log:
            try:
                fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise CommandError(
                    f"Another run of {mailing.slug} is in progress."
                ) from error
            # Another run may have finished while this one loaded the list.
            already_sent = read_sent_log(mailing)
            for recipient in pending:
                if recipient.email.lower() in already_sent:
                    continue
                started = time.monotonic()
                try:
                    delivered = connection.send_messages(
                        [make_message(mailing, recipient)]
                    )
                except Exception as error:
                    logger.exception(
                        "Stopped %s after %s message(s).", mailing.slug, sent
                    )
                    raise CommandError(
                        f"Sending to {recipient.email} failed after {sent} "
                        f"message(s): {error}. Re-run the command to retry "
                        "from there."
                    ) from error
                log.write(f"{recipient.email.lower()}\n")
                log.flush()
                os.fsync(log.fileno())
                if delivered:
                    sent += 1
                else:
                    suppressed += 1
                if (done := sent + suppressed) % 100 == 0:
                    logger.info(
                        "Processed %s/%s of %s.",
                        done,
                        len(pending),
                        mailing.slug,
                    )
                if (nap := 1 / RATE - (time.monotonic() - started)) > 0:
                    time.sleep(nap)

        self.stdout.write(
            f"Sent {sent} message(s); {suppressed} suppressed or queued by "
            "the email backend."
        )
