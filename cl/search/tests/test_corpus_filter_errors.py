"""Corpus search select and checkbox filters render their error text."""

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from cl.search.forms import CorpusSearchForm

FILTERS = (
    (
        "cotton/corpus_search/filters/judges.html",
        "desktop",
        (
            ("dob_state", "desktop_judges_dob_state", "Select a state."),
            (
                "political_affiliation",
                "desktop_judges_political_affiliation",
                "Select a party.",
            ),
        ),
    ),
    (
        "cotton/corpus_search/filters/recap.html",
        "desktop",
        (
            (
                "available_only",
                "desktop_recap_available_only",
                "Choose whether to limit results to PDFs.",
            ),
        ),
    ),
)


def _render(template: str, form: CorpusSearchForm, form_prefix: str) -> str:
    request = RequestFactory().get("/opinion/")
    return render_to_string(
        template,
        {
            "request": request,
            "search_form": form,
            "form_prefix": form_prefix,
        },
    )


class CorpusFilterErrorTests(SimpleTestCase):
    """Select and checkbox filters expose the error id they describe."""

    def test_invalid_filters_render_the_error_they_describe(self) -> None:
        """An invalid field renders its message at ``<field id>-error``."""
        for template, form_prefix, fields in FILTERS:
            form = CorpusSearchForm(data={})
            form.is_valid()
            for field_name, _field_id, message in fields:
                form.add_error(field_name, message)
            html = _render(template, form, form_prefix)
            for field_name, field_id, message in fields:
                with self.subTest(field=field_name):
                    error_id = f"{field_id}-error"
                    self.assertIn(f'id="{error_id}"', html)
                    self.assertIn(f'aria-describedby="{error_id}"', html)
                    self.assertIn(message, html)
                    self.assertIn(
                        f'<p id="{error_id}" class="text-xs text-red-700">',
                        html,
                    )

    def test_valid_filters_render_no_error_element(self) -> None:
        """A field without errors does not render an empty error element."""
        form = CorpusSearchForm()
        for template, form_prefix, fields in FILTERS:
            html = _render(template, form, form_prefix)
            for field_name, field_id, _message in fields:
                with self.subTest(field=field_name):
                    self.assertNotIn(f"{field_id}-error", html)
                    self.assertNotIn("aria-describedby", html)
