"""Validate a maintenance command request and render its Kubernetes Job.

Used by .github/workflows/maintenance.yml. Standard library only, so the
runner needs no dependencies installed.

Two rules keep this safe:

1. Only commands in COMMANDS can run, and only with the arguments listed for
   them. Anything else is rejected before a Job is created.
2. Arguments never go through a shell. They are split with shlex here and
   handed to Kubernetes as an argv array.

To allow a new command, add it to COMMANDS and to the `command` choices in
the workflow file (a test checks that the two lists match).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

NAMESPACE = "court-listener"
ENV_SECRET = "cl-env"
INPUT_DIR = "/tmp/maintenance"

# The Job is killed after this long. Commands that need more are out of scope
# for this workflow.
ACTIVE_DEADLINE_SECONDS = 60 * 60
# Finished Jobs are removed after this long. Their logs stay in Loki.
TTL_SECONDS_AFTER_FINISHED = 60 * 60

IMAGE_RE = re.compile(r"freelawproject/courtlistener:[0-9a-f]{7,40}-prod")
JOB_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
INPUT_KEY_RE = re.compile(r"uploads/[A-Za-z0-9][A-Za-z0-9._-]{0,200}")

# Value patterns. Each is matched against the whole value.
COURT = r"[A-Za-z0-9_.]{1,200}"
SMALL_INT = r"[0-9]{1,5}"
# Scrapers parse these themselves: a year, a date, etc.
BACKSCRAPE_BOUND = r"[A-Za-z0-9_./:-]{1,40}"

#: Marks an argument that is a bare flag and takes no value.
FLAG = None


@dataclass(frozen=True)
class Command:
    """One allowlisted management command.

    :param args: Allowed arguments, mapped to the pattern their value must
        match, or FLAG if they take no value.
    :param required: Arguments that must be present.
    :param file_arg: The argument that receives the path of the uploaded
        input file. Commands without one cannot take an input file.
    """

    args: Mapping[str, str | None]
    required: tuple[str, ...] = ()
    file_arg: str | None = None


BACKSCRAPE_ARGS = {
    "--courts": COURT,
    "--backscrape-start": BACKSCRAPE_BOUND,
    "--backscrape-end": BACKSCRAPE_BOUND,
    "--days-interval": SMALL_INT,
    "--backscrape-wait": SMALL_INT,
}

COMMANDS: dict[str, Command] = {
    # --daemon is left out on purpose: it loops until it gets a SIGTERM.
    "cl_scrape_opinions": Command(
        args={"--courts": COURT, "--rate": SMALL_INT, "--fullcrawl": FLAG},
        required=("--courts",),
    ),
    "cl_back_scrape_opinions": Command(
        args=BACKSCRAPE_ARGS, required=("--courts",)
    ),
    "cl_back_scrape_citations": Command(
        args=BACKSCRAPE_ARGS, required=("--courts",)
    ),
}


class ValidationError(Exception):
    """The request is not allowed. The message is safe to show the user."""


def parse_args(command_name: str, raw_args: str) -> list[str]:
    """Check the user's arguments against the allowlist.

    :param command_name: The management command to run.
    :param raw_args: The arguments as typed, e.g. "--courts ca1 --fullcrawl".
    :return: The arguments as an argv list, e.g.
        ["--courts", "ca1", "--fullcrawl"].
    :raises ValidationError: If the command or any argument is not allowed.
    """
    command = COMMANDS.get(command_name)
    if command is None:
        raise ValidationError(f"Command not allowed: {command_name!r}")

    try:
        tokens = shlex.split(raw_args)
    except ValueError as exc:
        raise ValidationError(f"Could not parse arguments: {exc}") from exc

    argv: list[str] = []
    seen: set[str] = set()
    position = 0
    while position < len(tokens):
        token = tokens[position]
        position += 1

        name, has_inline_value, value = token.partition("=")
        if name not in command.args:
            allowed = ", ".join(sorted(command.args))
            raise ValidationError(
                f"Argument not allowed for {command_name}: {name!r}. "
                f"Allowed: {allowed}"
            )
        if name in seen:
            raise ValidationError(f"Argument given twice: {name}")
        seen.add(name)

        pattern = command.args[name]
        if pattern is FLAG:
            if has_inline_value:
                raise ValidationError(f"{name} does not take a value")
            argv.append(name)
            continue

        if not has_inline_value:
            if position >= len(tokens):
                raise ValidationError(f"{name} needs a value")
            value = tokens[position]
            position += 1
        # A value starting with "-" would be read by the command as another
        # argument, which would get around the allowlist.
        if value.startswith("-") or not re.fullmatch(pattern, value):
            raise ValidationError(f"Invalid value for {name}: {value!r}")
        argv.extend([name, value])

    missing = [name for name in command.required if name not in seen]
    if missing:
        raise ValidationError(f"Missing required: {', '.join(missing)}")
    return argv


def input_file_args(command_name: str, input_key: str) -> list[str]:
    """Build the argument that points the command at its input file.

    :param command_name: The management command to run.
    :param input_key: S3 key of the uploaded file, or "" if there is none.
    :return: e.g. ["--file", "/tmp/maintenance/courts.csv"], or [] if there
        is no input file.
    :raises ValidationError: If the key is malformed or the command does not
        take a file.
    """
    if not input_key:
        return []
    command = COMMANDS[command_name]
    if command.file_arg is None:
        raise ValidationError(f"{command_name} does not take an input file")
    if not INPUT_KEY_RE.fullmatch(input_key):
        raise ValidationError(f"Invalid input file key: {input_key!r}")
    file_name = PurePosixPath(input_key).name
    return [command.file_arg, f"{INPUT_DIR}/{file_name}"]


def render_job(
    *,
    job_name: str,
    image: str,
    command_name: str,
    argv: list[str],
    actor: str,
    run_url: str,
    input_key: str = "",
    input_url: str = "",
) -> dict:
    """Build the Job manifest that runs one management command.

    :param job_name: Name of the Job. Must be a valid DNS label.
    :param image: The CourtListener image to run.
    :param command_name: The management command to run.
    :param argv: Validated arguments, from parse_args.
    :param actor: GitHub login of whoever triggered the run.
    :param run_url: URL of the Actions run, for the audit trail.
    :param input_key: S3 key of the uploaded file, or "".
    :param input_url: Presigned URL to download input_key from. Required if
        input_key is set.
    :return: The Job manifest, ready for `kubectl create -f -`.
    """
    if not JOB_NAME_RE.fullmatch(job_name):
        raise ValidationError(f"Invalid job name: {job_name!r}")
    if not IMAGE_RE.fullmatch(image):
        raise ValidationError(f"Unexpected image: {image!r}")
    if bool(input_key) != bool(input_url):
        raise ValidationError("Input file key and URL must be set together")

    file_args = input_file_args(command_name, input_key)
    main_container: dict = {
        "name": "maintenance",
        "image": image,
        # Setting `command` skips the image's entrypoint script, same as
        # `kubectl exec ... -- ./manage.py` does.
        "command": ["./manage.py", command_name, *argv, *file_args],
        "envFrom": [{"secretRef": {"name": ENV_SECRET}}],
        # TODO: placeholder values, see "Resource limits" in the proposal.
        "resources": {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"memory": "2Gi"},
        },
    }
    pod_spec: dict = {
        "restartPolicy": "Never",
        "containers": [main_container],
    }

    if input_key:
        volume = {"name": "input", "mountPath": INPUT_DIR}
        main_container["volumeMounts"] = [{**volume, "readOnly": True}]
        pod_spec["volumes"] = [{"name": "input", "emptyDir": {}}]
        pod_spec["initContainers"] = [
            {
                "name": "download-input",
                "image": image,
                # No secrets here: this container only needs the URL.
                "command": [
                    "python",
                    "-c",
                    "import sys, urllib.request;"
                    "urllib.request.urlretrieve(sys.argv[1], sys.argv[2])",
                    "$(INPUT_URL)",
                    file_args[1],
                ],
                "env": [{"name": "INPUT_URL", "value": input_url}],
                "volumeMounts": [volume],
            }
        ]

    labels = {
        "app.kubernetes.io/name": "maintenance",
        "maintenance/command": command_name,
    }
    annotations = {
        "maintenance/actor": actor,
        "maintenance/run-url": run_url,
        "maintenance/input-file": input_key,
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": NAMESPACE,
            "labels": labels,
            "annotations": annotations,
        },
        "spec": {
            # Never retry: a command that failed halfway must not run again
            # on its own.
            "backoffLimit": 0,
            "activeDeadlineSeconds": ACTIVE_DEADLINE_SECONDS,
            "ttlSecondsAfterFinished": TTL_SECONDS_AFTER_FINISHED,
            "template": {
                "metadata": {"labels": labels, "annotations": annotations},
                "spec": pod_spec,
            },
        },
    }


def main(cli_args: list[str] | None = None) -> int:
    """Validate the request, or validate it and print the Job manifest.

    The request is read from environment variables rather than CLI arguments
    so the workflow never interpolates user input into a shell command.
    """
    parser = argparse.ArgumentParser(
        description="Validate a maintenance request or render its Job."
    )
    parser.add_argument("action", choices=["validate", "render"])
    action = parser.parse_args(cli_args).action

    env = os.environ
    command_name = env.get("MAINTENANCE_COMMAND", "")
    input_key = env.get("MAINTENANCE_INPUT_FILE", "").strip()
    try:
        argv = parse_args(command_name, env.get("MAINTENANCE_ARGS", ""))
        file_args = input_file_args(command_name, input_key)
        if action == "validate":
            print(shlex.join(["./manage.py", command_name, *argv, *file_args]))
            return 0
        job = render_job(
            job_name=env.get("JOB_NAME", ""),
            image=env.get("IMAGE", ""),
            command_name=command_name,
            argv=argv,
            actor=env.get("ACTOR", ""),
            run_url=env.get("RUN_URL", ""),
            input_key=input_key,
            input_url=env.get("INPUT_URL", ""),
        )
    except ValidationError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    json.dump(job, sys.stdout, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
