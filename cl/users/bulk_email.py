"""Helpers for sending an approved, pre-written email to a list of recipients.

Each mailing is a directory on the media volume, under
``MEDIA_ROOT/bulk_email/<slug>/``, so staff can send one by uploading files
rather than by deploying code, and none of it ends up in git:

- ``message.txt``: required. The plain-text body.
- ``message.html``: optional. Becomes the text/html alternative.

  Both are Django templates rendered once per recipient against that
  recipient's row of the recipients CSV.

- ``metadata.yaml``: required. The subject, and optionally the sender,
  reply-to addresses and extra headers. The same for everybody and not
  rendered.
- ``recipients.csv``: required. A header row with an ``email`` column; every
  other column is available to the bodies as a template variable.
- ``sent.log``: written by the command, one address per line, so a run that
  stops partway can be resumed without sending anybody the mailing twice.

There's an example of each file to start from in
``cl/users/test_assets/bulk_email/example/``.
"""

import csv
import hashlib
import re
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.template import Context, Template, TemplateSyntaxError

from cl.lib.command_utils import logger

#: Where mailings live, relative to MEDIA_ROOT.
MAILINGS_DIR = "bulk_email"

TEXT_FILE = "message.txt"
HTML_FILE = "message.html"
METADATA_FILE = "metadata.yaml"
RECIPIENTS_FILE = "recipients.csv"
SENT_LOG_FILE = "sent.log"

#: Keys metadata.yaml may set. Anything else is a typo we refuse to
#: ignore, because silently dropping a `reply_to` sends mail nobody answers.
ALLOWED_METADATA_KEYS = frozenset(
    {"subject", "from_email", "reply_to", "headers"}
)

SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]*\Z")


class BulkEmailError(Exception):
    """A mailing or its recipient list is unusable.

    Raised while loading, so that a bad file stops the run before anything is
    sent.
    """


@dataclass(frozen=True)
class Mailing:
    """A mailing: its copy, its metadata, and a fingerprint of its files.

    Attributes:
        slug: The mailing's name, used for its directory and the
            ``X-Entity-Ref-ID`` header.
        directory: The media directory holding the mailing's files.
        subject: The subject line.
        from_email: The sender.
        reply_to: Addresses replies should go to, if not the sender.
        headers: Extra headers to put on every message.
        text: The text/plain body, compiled.
        html: The text/html body, compiled, if the mailing has one.
        checksum: SHA-256 of the bodies, the metadata and the recipients
            CSV. Sending requires it, so what goes out is what was reviewed
            in the dry run.
    """

    slug: str
    directory: Path
    subject: str
    from_email: str
    reply_to: tuple[str, ...]
    headers: dict[str, str]
    text: Template
    html: Template | None
    checksum: str

    @property
    def sent_log(self) -> Path:
        """The file listing the addresses already sent this mailing."""
        return self.directory / SENT_LOG_FILE

    @property
    def approval_code(self) -> str:
        """A short prefix of the checksum, for typing on the command line."""
        return self.checksum[:12]


@dataclass(frozen=True)
class Recipient:
    """One row of the recipients CSV.

    Attributes:
        email: The address to send to, as written in the CSV but stripped.
            Compare it with ``.lower()``; send to it unchanged.
        context: The row's other columns, available to the templates.
    """

    email: str
    context: dict[str, str]


def mailing_directory(slug: str) -> Path:
    """Return the media directory holding a mailing's files.

    Args:
        slug: The mailing's name.

    Returns:
        ``MEDIA_ROOT/bulk_email/<slug>``.

    Raises:
        BulkEmailError: The slug isn't a plain directory name, which keeps it
            from reaching outside MAILINGS_DIR.
    """
    if not SLUG_RE.match(slug):
        raise BulkEmailError(
            f"{slug!r} isn't a valid mailing name. Use letters, digits, "
            "hyphens and underscores."
        )
    return Path(settings.MEDIA_ROOT) / MAILINGS_DIR / slug


def parse_metadata(source: str, name: str) -> dict[str, Any]:
    """Parse and validate a mailing's ``metadata.yaml``.

    Args:
        source: The file's contents.
        name: The file's path, for error messages.

    Returns:
        The metadata as a mapping.

    Raises:
        BulkEmailError: The file is malformed, has unknown keys, or doesn't
            set a subject.
    """
    try:
        metadata = yaml.safe_load(source) or {}
    except yaml.YAMLError as error:
        raise BulkEmailError(f"Couldn't parse {name}: {error}") from error
    if not isinstance(metadata, dict):
        raise BulkEmailError(f"{name} must be a mapping of keys to values.")
    if unknown := set(metadata) - ALLOWED_METADATA_KEYS:
        raise BulkEmailError(
            f"Unknown key(s) in {name}: "
            f"{', '.join(sorted(map(str, unknown)))}. Allowed: "
            f"{', '.join(sorted(ALLOWED_METADATA_KEYS))}."
        )
    if not metadata.get("subject"):
        raise BulkEmailError(f"{name} doesn't set a subject.")
    return metadata


def compile_template(source: str, name: str) -> Template:
    """Compile a mailing body, turning syntax errors into BulkEmailErrors.

    Args:
        source: The template's source.
        name: The file it came from, for error messages.

    Returns:
        The compiled template.

    Raises:
        BulkEmailError: The template doesn't compile.
    """
    try:
        return Template(source)
    except TemplateSyntaxError as error:
        raise BulkEmailError(f"{name} doesn't compile: {error}") from error


def load_mailing(slug: str) -> Mailing:
    """Load and validate the mailing with the given slug.

    Args:
        slug: The mailing's name, matching its directory under MAILINGS_DIR.

    Returns:
        The parsed mailing, its bodies compiled.

    Raises:
        BulkEmailError: A required file is missing, or one of them is invalid.
    """
    directory = mailing_directory(slug)
    text_path = directory / TEXT_FILE
    html_path = directory / HTML_FILE
    metadata_path = directory / METADATA_FILE
    recipients_path = directory / RECIPIENTS_FILE
    for required in (text_path, metadata_path, recipients_path):
        if not required.is_file():
            raise BulkEmailError(f"No {required.name} at {required}.")

    if not (text_source := text_path.read_text(encoding="utf-8")).strip():
        raise BulkEmailError(f"{text_path} is empty.")
    html_source = (
        html_path.read_text(encoding="utf-8") if html_path.is_file() else None
    )
    metadata = parse_metadata(
        metadata_path.read_text(encoding="utf-8"), str(metadata_path)
    )

    # `or` rather than a .get() default, because YAML reads a key left blank
    # as None.
    from_email = str(metadata.get("from_email") or settings.DEFAULT_FROM_EMAIL)
    reply_to = metadata.get("reply_to") or []
    if isinstance(reply_to, str):
        reply_to = [reply_to]
    if not isinstance(reply_to, list):
        raise BulkEmailError("reply_to must be an address or a list of them.")
    reply_to = [str(address) for address in reply_to]
    # Django doesn't validate these, and SES may not either: a bad reply_to
    # would quietly bounce every answer to the mailing.
    for address in (from_email, *reply_to):
        try:
            validate_email(parseaddr(address)[1])
        except ValidationError as error:
            raise BulkEmailError(
                f"{address!r} isn't a valid address."
            ) from error
    if not isinstance(headers := metadata.get("headers") or {}, dict):
        raise BulkEmailError("headers must be a mapping.")
    # A header left blank in the YAML is None, which would go out as "None".
    if blank := sorted(
        str(name) for name, value in headers.items() if not value
    ):
        raise BulkEmailError(
            f"These headers have no value: {', '.join(blank)}."
        )

    # Every file is part of what's approved: a body, subject or CSV swapped
    # after the dry run would send something nobody looked at.
    checksum = hashlib.sha256()
    for path in (text_path, html_path, metadata_path, recipients_path):
        checksum.update(path.name.encode())
        if path.is_file():
            checksum.update(path.read_bytes())

    return Mailing(
        slug=slug,
        directory=directory,
        subject=str(metadata["subject"]),
        from_email=from_email,
        reply_to=tuple(reply_to),
        headers={str(name): str(value) for name, value in headers.items()},
        text=compile_template(text_source, str(text_path)),
        html=(
            compile_template(html_source, str(html_path))
            if html_source
            else None
        ),
        checksum=checksum.hexdigest(),
    )


def load_recipients(mailing: Mailing) -> list[Recipient]:
    """Read a mailing's recipients CSV, validating and deduplicating it.

    Addresses are compared lowercased, and the first row wins when one
    repeats, but each is kept as written: email bans and bounce backoffs are
    stored with the casing the address was sent with and looked up exactly,
    so a lowercased ``Ada@example.com`` would slip past a ban on it. Rows that are dropped are logged with their line numbers.

    Args:
        mailing: The mailing whose recipients to read.

    Returns:
        The usable recipients, in file order.

    Raises:
        BulkEmailError: The CSV has no email column.
    """
    path = mailing.directory / RECIPIENTS_FILE
    recipients: list[Recipient] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames is None or "email" not in reader.fieldnames:
            raise BulkEmailError(
                f"{path} needs a header row with an 'email' column."
            )
        # Start at two so the numbers match what an editor shows, header
        # included.
        for row_number, row in enumerate(reader, start=2):
            email = (row.get("email") or "").strip()
            try:
                validate_email(email)
            except ValidationError:
                # Rows are logged by number, not address, to keep recipients'
                # addresses out of Sentry.
                logger.warning("Row %s isn't a valid address.", row_number)
                continue
            if email.lower() in seen:
                logger.warning(
                    "Row %s repeats an earlier address.", row_number
                )
                continue
            seen.add(email.lower())
            recipients.append(
                Recipient(
                    email=email,
                    context={
                        key: (value or "").strip()
                        for key, value in row.items()
                        if key is not None and key != "email"
                    },
                )
            )

    return recipients


def read_sent_log(mailing: Mailing) -> set[str]:
    """Return the addresses a previous run already sent the mailing to.

    Args:
        mailing: The mailing.

    Returns:
        The addresses in its sent log, lowercased, or an empty set if it has
        none yet.
    """
    if not mailing.sent_log.is_file():
        return set()
    return {
        line.strip().lower()
        for line in mailing.sent_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def make_message(
    mailing: Mailing, recipient: Recipient
) -> EmailMultiAlternatives:
    """Build the message for one recipient of a mailing.

    The text body is rendered with autoescaping off, since HTML entities
    would be visible to the reader there. The recipients CSV is compiled by
    staff, so its values aren't treated as hostile.

    Args:
        mailing: The mailing to send.
        recipient: Who to send it to, and their template variables.

    Returns:
        A message ready for a connection's ``send_messages()``.
    """
    context: dict[str, Any] = {**recipient.context, "email": recipient.email}
    message = EmailMultiAlternatives(
        subject=mailing.subject,
        body=mailing.text.render(Context(context, autoescape=False)),
        from_email=mailing.from_email,
        to=[recipient.email],
        reply_to=list(mailing.reply_to) or None,
        headers={
            **mailing.headers,
            # Keeps Gmail from collapsing a mailing into one thread for people
            # who received an earlier one, as cl_welcome_new_users does.
            "X-Entity-Ref-ID": f"bulk.email:{mailing.slug}:{recipient.email}",
        },
    )
    if mailing.html is not None:
        message.attach_alternative(
            mailing.html.render(Context(context)), "text/html"
        )
    return message
