"""Tests for the maintenance Job renderer.

Run with pytest from the repo root (no Django or database needed):

    pytest .github/scripts
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

import maintenance_job
from maintenance_job import (
    Command,
    ValidationError,
    input_file_args,
    parse_args,
    render_job,
)

WORKFLOW = Path(__file__).parent.parent / "workflows" / "maintenance.yml"
IMAGE = "freelawproject/courtlistener:38bbc87d4-prod"
FILE_COMMAND = {
    "fake_import": Command(args={"--dry-run": None}, file_arg="--file")
}


def render(**overrides) -> dict:
    kwargs = {
        "job_name": "maint-123-1",
        "image": IMAGE,
        "command_name": "cl_scrape_opinions",
        "argv": ["--courts", "ca1"],
        "actor": "someone",
        "run_url": "https://github.com/o/r/actions/runs/123",
    }
    return render_job(**{**kwargs, **overrides})


class ParseArgsTest(unittest.TestCase):
    def test_accepts_allowed_args(self) -> None:
        self.assertEqual(
            parse_args("cl_scrape_opinions", "--courts ca1 --fullcrawl"),
            ["--courts", "ca1", "--fullcrawl"],
        )

    def test_accepts_inline_value_and_module_path(self) -> None:
        path = "juriscraper.opinions.united_states.federal_appellate.ca1"
        self.assertEqual(
            parse_args("cl_scrape_opinions", f"--courts={path}"),
            ["--courts", path],
        )

    def test_accepts_backscrape_range(self) -> None:
        self.assertEqual(
            parse_args(
                "cl_back_scrape_opinions",
                "--courts tex --backscrape-start 2024/01/01 "
                "--backscrape-end 2024/02/01 --days-interval 7",
            ),
            [
                "--courts",
                "tex",
                "--backscrape-start",
                "2024/01/01",
                "--backscrape-end",
                "2024/02/01",
                "--days-interval",
                "7",
            ],
        )

    def test_rejects_bad_requests(self) -> None:
        cases = {
            "unknown command": ("shell", ""),
            "daemon mode": ("cl_scrape_opinions", "--courts ca1 --daemon"),
            "unknown argument": ("cl_scrape_opinions", "--courts ca1 --x 1"),
            "positional argument": ("cl_scrape_opinions", "--courts ca1 x"),
            "missing required": ("cl_scrape_opinions", "--fullcrawl"),
            "missing value": ("cl_scrape_opinions", "--courts"),
            "value on a flag": (
                "cl_scrape_opinions",
                "--courts a --fullcrawl=1",
            ),
            "repeated argument": (
                "cl_scrape_opinions",
                "--courts a --courts b",
            ),
            "non-numeric rate": ("cl_scrape_opinions", "--courts a --rate x"),
            "shell metacharacters": ("cl_scrape_opinions", "--courts 'a; id'"),
            "command substitution": ("cl_scrape_opinions", "--courts $(id)"),
            "flag as a value": ("cl_scrape_opinions", "--courts --fullcrawl"),
            "smuggled flag": (
                "cl_back_scrape_opinions",
                "--courts a --backscrape-start --daemon",
            ),
            "unbalanced quote": ("cl_scrape_opinions", "--courts 'ca1"),
        }
        for name, (command, args) in cases.items():
            with self.subTest(name), self.assertRaises(ValidationError):
                parse_args(command, args)


class InputFileTest(unittest.TestCase):
    def test_no_file(self) -> None:
        self.assertEqual(input_file_args("cl_scrape_opinions", ""), [])

    def test_rejects_file_for_command_without_file_arg(self) -> None:
        with self.assertRaises(ValidationError):
            input_file_args("cl_scrape_opinions", "uploads/a.csv")

    @mock.patch.dict(maintenance_job.COMMANDS, FILE_COMMAND)
    def test_maps_key_to_local_path(self) -> None:
        self.assertEqual(
            input_file_args("fake_import", "uploads/courts.csv"),
            ["--file", "/tmp/maintenance/courts.csv"],
        )

    @mock.patch.dict(maintenance_job.COMMANDS, FILE_COMMAND)
    def test_rejects_bad_keys(self) -> None:
        for key in ("other/a.csv", "uploads/../a.csv", "uploads/a b.csv"):
            with self.subTest(key), self.assertRaises(ValidationError):
                input_file_args("fake_import", key)


class RenderJobTest(unittest.TestCase):
    def test_runs_command_as_argv_without_retries(self) -> None:
        job = render()
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(
            pod["containers"][0]["command"],
            ["./manage.py", "cl_scrape_opinions", "--courts", "ca1"],
        )
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(pod["restartPolicy"], "Never")
        self.assertNotIn("initContainers", pod)
        self.assertEqual(
            job["metadata"]["annotations"]["maintenance/actor"], "someone"
        )

    @mock.patch.dict(maintenance_job.COMMANDS, FILE_COMMAND)
    def test_input_file_is_downloaded_by_init_container(self) -> None:
        job = render(
            command_name="fake_import",
            argv=["--dry-run"],
            input_key="uploads/courts.csv",
            input_url="https://bucket.example/courts.csv?sig=abc",
        )
        pod = job["spec"]["template"]["spec"]
        init = pod["initContainers"][0]
        self.assertEqual(init["command"][-1], "/tmp/maintenance/courts.csv")
        self.assertNotIn("envFrom", init)
        self.assertEqual(
            pod["containers"][0]["command"][-2:],
            ["--file", "/tmp/maintenance/courts.csv"],
        )

    def test_rejects_bad_job_settings(self) -> None:
        cases = {
            "foreign image": {"image": "evil/courtlistener:abc1234-prod"},
            "non-prod tag": {"image": "freelawproject/courtlistener:latest"},
            "bad job name": {"job_name": "Maint_123"},
            "url without key": {"input_url": "https://bucket.example/x"},
        }
        for name, overrides in cases.items():
            with self.subTest(name), self.assertRaises(ValidationError):
                render(**overrides)


class WorkflowInSyncTest(unittest.TestCase):
    def test_workflow_choices_match_allowlist(self) -> None:
        """The `command` dropdown must list exactly the allowed commands."""
        text = WORKFLOW.read_text()
        block = re.search(
            r"command:.*?options:\n((?:\s+- \S+\n)+)", text, re.DOTALL
        )
        assert block is not None, "no `command` choices found in workflow"
        choices = re.findall(r"- (\S+)", block.group(1))
        self.assertEqual(sorted(choices), sorted(maintenance_job.COMMANDS))


if __name__ == "__main__":
    unittest.main()
