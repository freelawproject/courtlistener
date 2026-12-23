import datetime
import logging
import re
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django import forms
from django.conf import settings
from django.http import HttpResponse
from django.middleware.csp import ContentSecurityPolicyMiddleware, get_nonce
from django.template import Context, TemplateSyntaxError
from django.template.utils import get_app_template_dirs
from django.test import RequestFactory, override_settings
from lxml.html import fromstring

from cl.custom_filters.templatetags import component_tags
from cl.custom_filters.templatetags.component_tags import (
    _coerce_defer,
    _resolved_path,
    _script_problems,
    _warn_about_unusable_scripts,
    render_required_scripts,
    require_script,
)
from cl.custom_filters.templatetags.extras import (
    column_sort,
    get_canonical_element,
    get_full_host,
    get_item,
    granular_date,
    highlight_query,
    http_url,
    humanize_number,
    render_field_with_id,
)
from cl.custom_filters.templatetags.svg_tags import svg
from cl.custom_filters.templatetags.text_filters import (
    naturalduration,
    oxford_join,
)
from cl.lib.widgets import NEW_STACK_WIDGET_CLASSES, TextInput
from cl.people_db.models import (
    GRANULARITY_DAY,
    GRANULARITY_MONTH,
    GRANULARITY_YEAR,
)
from cl.search.forms import CorpusSearchForm
from cl.tests.cases import SimpleTestCase


class TestOxfordJoinFilter(SimpleTestCase):
    def test_oxford(self) -> None:
        # Zero items
        self.assertEqual(oxford_join([]), "")

        # One item
        self.assertEqual(oxford_join(["a"]), "a")

        # Two items
        self.assertEqual(oxford_join(["a", "b"]), "a and b")

        # Three items
        self.assertEqual(oxford_join(["a", "b", "c"]), "a, b, and c")

        # Custom separator
        self.assertEqual(
            oxford_join(["a", "b", "c"], separator=";"), "a; b; and c"
        )

        # Custom conjunction(self) -> None:
        self.assertEqual(
            oxford_join(["a", "b", "c"], conjunction="or"), "a, b, or c"
        )


class TestNaturalDuration(SimpleTestCase):
    def test_conversion_to_strings(self) -> None:
        """Can we get the str output right?"""
        test_cases = (
            ("01", "1"),
            ("61", "1:01"),
            ("3601", "1:00:01"),
            ("86401", "1:00:00:01"),
            ("90061", "1:01:01:01"),
        )
        for test, result in test_cases:
            self.assertEqual(naturalduration(test), result)

    def test_input_as_int_or_str(self) -> None:
        """Can we take input as either an int or a str?"""
        test_cases = (
            ("62", "1:02"),
            (62, "1:02"),
        )
        for test, result in test_cases:
            self.assertEqual(naturalduration(test), result)

    def test_conversion_to_dict(self) -> None:
        """Can we get the numbers right when it's a dict?"""
        test_cases = (
            ("01", {"d": 0, "h": 0, "m": 0, "s": 1}),
            ("61", {"d": 0, "h": 0, "m": 1, "s": 1}),
            ("3601", {"d": 0, "h": 1, "m": 0, "s": 1}),
            ("86401", {"d": 1, "h": 0, "m": 0, "s": 1}),
            ("90061", {"d": 1, "h": 1, "m": 1, "s": 1}),
        )
        for test, expected_result in test_cases:
            actual_result = naturalduration(test, as_dict=True)
            self.assertEqual(
                actual_result,
                expected_result,
                msg=f"Could not convert {test} to dict.\n"
                f"  Got:      {actual_result}\n"
                f"  Expected: {expected_result}",
            )

    def test_weird_values(self) -> None:
        test_cases = (
            (None, "0"),  # None
            (0, "0"),  # Zero
            (22.2, "22"),  # Float
        )
        for test, expected_result in test_cases:
            actual_result = naturalduration(test)
            self.assertEqual(
                actual_result,
                expected_result,
                msg=f"Error with weird value: {test}.\n"
                f"  Got:      {actual_result}\n"
                f"  Expected: {expected_result}",
            )


class DummyObject:
    pass


class SimpleForm(forms.Form):
    """Helper form for testing get_item and render_field_with_id."""

    name = forms.CharField()
    email = forms.EmailField()


class TestExtras(SimpleTestCase):
    factory = RequestFactory()

    def test_get_full_host(self) -> None:
        """Does get_full_host return the right values."""
        c = Context({"request": self.factory.request()})
        self.assertEqual(get_full_host(c), "http://testserver")

        self.assertEqual(
            get_full_host(c, username="billy", password="crystal"),
            "http://billy:crystal@testserver",
        )

    def test_get_canonical_element(self) -> None:
        """Do we get a simple canonical element?"""
        c = Context({"request": self.factory.get("/some-path/")})
        self.assertEqual(
            get_canonical_element(c),
            '<link rel="canonical" href="http://testserver/some-path/" />',
        )

    def test_granular_dates(self) -> None:
        """Can we get the correct values for granular dates?"""
        q_a = (
            ((GRANULARITY_DAY, True), "1982-06-09"),
            ((GRANULARITY_MONTH, True), "1982-06"),
            ((GRANULARITY_YEAR, True), "1982"),
            ((GRANULARITY_DAY, False), "June 9, 1982"),
            ((GRANULARITY_MONTH, False), "June, 1982"),
            ((GRANULARITY_YEAR, False), "1982"),
        )
        d = datetime.date(year=1982, month=6, day=9)
        obj = DummyObject()
        for q, a in q_a:
            setattr(obj, "date_start", d)
            setattr(obj, "date_granularity_start", q[0])
            result = granular_date(obj, "date_start", *q)
            self.assertEqual(
                result,
                a,
                msg=(
                    f"Incorrect granular date conversion. Got: {result} instead of {a}"
                ),
            )

    def test_old_granular_dates(self) -> None:
        """Can we parse dates older than 1900 without strftime barfing?"""
        obj = DummyObject()
        d = datetime.date(year=1899, month=1, day=23)
        obj.date_start = d
        obj.date_granularity_start = GRANULARITY_DAY

        try:
            granular_date(obj, "date_start")
        except ValueError:
            self.fail("Granular date failed while parsing date prior to 1900.")

    def test_granularity_missing_date(self) -> None:
        """Does granularity code work with missing data?"""
        obj = DummyObject()
        d = ""
        obj.date_start = d
        obj.date_granularity_start = GRANULARITY_DAY

        # Missing date value
        self.assertEqual(granular_date(obj, "date_start"), "Unknown")

    def test_granularity_dict_or_obj(self) -> None:
        """Can you pass a dict or an object and will both work?

        This is important because some objects in Django templates are dicts...
        others are objects.
        """
        obj = {}
        d = ""
        obj["date_start"] = d
        obj["date_granularity_start"] = GRANULARITY_DAY

        self.assertEqual(granular_date(obj, "date_start"), "Unknown")

    def test_humanize_number(self):
        """Test multiple values for the humanize_number function.

        Test cases includes multiple examples to see when the function rounds up or down a number, validate when a
        invalid value is passed and some edge cases.
        """
        test_cases = [
            # Input value, Expected output
            (500, "500"),
            (999, "999"),
            (1000, "1K"),
            (1040, "1K"),
            (1050, "1K"),
            (1060, "1.1K"),
            (1500, "1.5K"),
            (10987, "11K"),
            (999999, "1M"),  # Edge case for thousands
            (1000000, "1M"),
            (1500000, "1.5M"),
            (999999999, "1B"),  # Edge case for millions
            (1000000000, "1B"),
            (1500000000, "1.5B"),
            (2000000000, "2B"),
            ("3.1416", "3.1416"),
            ("abc", "abc"),
            ("", ""),
        ]

        for value, expected in test_cases:
            with self.subTest(value=value, expected=expected):
                result = humanize_number(value)
                self.assertEqual(
                    result,
                    expected,
                    msg=f"Number formatted incorrectly. Input: {value} - Result: {result} - Expected: {expected}",
                )

    def test_get_item_with_various_types(self):
        """Test get_item retrieves values from different object types.

        Validates:
        - Dict key access (string keys, returns value or empty string)
        - List index access (integer indices, returns item or empty string)
        - Form field access (returns BoundField object)
        - Invalid key handling (None returns empty string)
        """
        # Test with dict
        test_dict = {"foo": "bar", "num": 123}
        self.assertEqual(get_item(test_dict, "foo"), "bar")
        self.assertEqual(get_item(test_dict, "num"), 123)
        self.assertEqual(get_item(test_dict, "missing"), "")

        # Test with list
        test_list = ["a", "b", "c"]
        self.assertEqual(get_item(test_list, 0), "a")
        self.assertEqual(get_item(test_list, 2), "c")
        self.assertEqual(get_item(test_list, 10), "")

        # Test with form
        form = SimpleForm()
        name_field = get_item(form, "name")
        self.assertIsNotNone(name_field)
        self.assertEqual(name_field.name, "name")

        # Test with invalid key type
        self.assertEqual(get_item(test_dict, None), "")

    def test_render_field_with_custom_id(self):
        """Test render_field_with_id renders form fields with custom IDs.

        Validates:
        - Custom ID attribute is applied to rendered HTML
        - Field name attribute is preserved
        - Field type attribute is correct (text, email, etc.)
        - Default Django ID (id_fieldname) is NOT present
        - Works with form_prefix pattern (desktop_namespace_field)
        """
        form = SimpleForm()

        # Test text input with custom ID
        rendered = render_field_with_id(form["name"], "custom_name_id")
        self.assertIn('id="custom_name_id"', rendered)
        self.assertIn('name="name"', rendered)
        self.assertIn('type="text"', rendered)

        # Test email input with custom ID
        rendered = render_field_with_id(form["email"], "my_email_field")
        self.assertIn('id="my_email_field"', rendered)
        self.assertIn('name="email"', rendered)
        self.assertIn('type="email"', rendered)

        # Test with prefix-style ID (like in our form_prefix pattern)
        rendered = render_field_with_id(form["name"], "desktop_opinions_name")
        self.assertIn('id="desktop_opinions_name"', rendered)

        # Ensure default ID is NOT present when custom ID is provided
        rendered = render_field_with_id(form["name"], "custom_id")
        self.assertNotIn('id="id_name"', rendered)

    def test_render_field_with_id_points_invalid_field_at_error(self) -> None:
        """Does render_field_with_id point an invalid field at its error?

        Django adds ``aria-invalid`` itself; the filter only overrides
        ``aria-describedby``.
        """
        form = SimpleForm({"name": "Jane", "email": "not-an-email"})
        form.is_valid()

        rendered = render_field_with_id(form["email"], "custom_email")
        self.assertIn('aria-invalid="true"', rendered)
        self.assertIn('aria-describedby="custom_email-error"', rendered)

        rendered = render_field_with_id(form["name"], "custom_name")
        self.assertNotIn("aria-invalid", rendered)
        self.assertNotIn("aria-describedby", rendered)

    def test_render_field_with_corpus_search_form(self) -> None:
        """Test render_field_with_id works with actual CorpusSearchForm.

        Validates all field types used in corpus search:
        - TextInput fields (case_name, docket_number, etc.)
        - Select/ChoiceField (dob_state, selection_method, etc.)
        - CheckboxInput (available_only)

        Ensures custom IDs are applied and default Django IDs are removed.
        """
        form = CorpusSearchForm()
        common_classes = NEW_STACK_WIDGET_CLASSES
        placeholders = {
            "filed_after": "mm/dd/yyyy",
            "filed_before": "mm/dd/yyyy",
            "entry_date_filed_after": "After",
            "entry_date_filed_before": "Before",
            "born_after": "mm/dd/yyyy",
            "born_before": "mm/dd/yyyy",
            "argued_after": "mm/dd/yyy",
            "argued_before": "mm/dd/yyy",
        }

        for field_name, field in form.fields.items():
            if not isinstance(field.widget, TextInput):
                continue
            with self.subTest(field=field_name):
                self.assertEqual(field.widget.attrs["class"], common_classes)
                self.assertEqual(field.widget.attrs["autocomplete"], "off")

        for field_name, placeholder in placeholders.items():
            with self.subTest(placeholder=field_name):
                self.assertEqual(
                    form.fields[field_name].widget.attrs["placeholder"],
                    placeholder,
                )

        rendered = render_field_with_id(form["case_name"], "test_case_name_id")
        self.assertEqual(
            rendered.partition(">")[0] + ">",
            '<input type="text" name="case_name" '
            f'class="{common_classes}" autocomplete="off" '
            'id="test_case_name_id">',
        )
        rendered = render_field_with_id(
            form["filed_after"], "test_filed_after_id"
        )
        self.assertEqual(
            rendered.partition(">")[0] + ">",
            '<input type="text" name="filed_after" '
            'placeholder="mm/dd/yyyy" '
            f'class="{common_classes}" autocomplete="off" '
            'id="test_filed_after_id">',
        )

        # Test Select/ChoiceField
        select_classes = {
            "dob_state": f"{common_classes} input-text",
            "selection_method": common_classes,
            "political_affiliation": f"{common_classes} input-text",
        }
        for field_name, expected_classes in select_classes.items():
            with self.subTest(field=field_name):
                self.assertEqual(
                    form.fields[field_name].widget.attrs,
                    {"class": expected_classes},
                )

        rendered = render_field_with_id(
            form["dob_state"], "mobile_judges_dob_state"
        )
        self.assertEqual(
            rendered.partition(">")[0] + ">",
            '<select name="dob_state" '
            f'class="{common_classes} input-text" '
            'id="mobile_judges_dob_state">',
        )
        rendered = render_field_with_id(
            form["selection_method"], "mobile_judges_selection_method"
        )
        self.assertEqual(
            rendered.partition(">")[0] + ">",
            '<select name="selection_method" '
            f'class="{common_classes}" '
            'id="mobile_judges_selection_method">',
        )

        # Test CheckboxInput
        checkbox_id = "desktop_recap_available_only"
        rendered = render_field_with_id(form["available_only"], checkbox_id)
        self.assertIn(f'id="{checkbox_id}"', rendered)
        self.assertIn('name="available_only"', rendered)
        self.assertIn('type="checkbox"', rendered)

    def test_get_item_with_corpus_search_form(self):
        """Test get_item filter works with actual CorpusSearchForm.

        Validates field access for all field types in corpus search:
        - Text fields return BoundField with correct name
        - Select fields return BoundField with correct name
        - Checkbox fields return BoundField with correct name
        - Non-existent fields return empty string
        """
        form = CorpusSearchForm()

        # Test accessing various field types
        case_name_field = get_item(form, "case_name")
        self.assertIsNotNone(case_name_field)
        self.assertEqual(case_name_field.name, "case_name")

        # Test select field
        dob_state_field = get_item(form, "dob_state")
        self.assertIsNotNone(dob_state_field)
        self.assertEqual(dob_state_field.name, "dob_state")

        # Test checkbox field
        available_field = get_item(form, "available_only")
        self.assertIsNotNone(available_field)
        self.assertEqual(available_field.name, "available_only")

        # Test non-existent field
        missing_field = get_item(form, "non_existent_field")
        self.assertEqual(missing_field, "")


class TestHighlightQuery(SimpleTestCase):
    """Tests for the highlight_query template filter."""

    def test_quoted_phrase_highlighted(self) -> None:
        """Quoted phrases are highlighted as a unit."""
        result = highlight_query(
            "The court applied fair use analysis.",
            '"fair use"',
        )
        self.assertIn("<mark>fair use</mark>", result)

    def test_unquoted_words_not_highlighted(self) -> None:
        """Unquoted words are NOT highlighted (they drive semantic ranking, not keyword matching)."""
        result = highlight_query(
            "The copyright holder filed suit.",
            "copyright holder",
        )
        self.assertNotIn("<mark>", str(result))

    def test_case_insensitive(self) -> None:
        """Matching is case-insensitive."""
        result = highlight_query(
            "Fair Use is a defense.",
            '"fair use"',
        )
        self.assertIn("<mark>Fair Use</mark>", result)

    def test_html_tags_not_highlighted(self) -> None:
        """Phrases inside HTML tag attributes are left alone."""
        result = highlight_query(
            'Click <a href="fair use">here</a> for fair use info.',
            '"fair use"',
        )
        # The phrase in the tag attribute should be untouched
        self.assertIn('<a href="fair use">', result)
        # The phrase in text content should be highlighted
        self.assertIn("<mark>fair use</mark> info", result)

    def test_only_quoted_phrases_highlighted_in_mixed_query(self) -> None:
        """Only quoted phrases are highlighted; unquoted words ignored."""
        result = highlight_query(
            "The fair use doctrine protects transformative works.",
            '"fair use" transformative',
        )
        self.assertIn("<mark>fair use</mark>", result)
        self.assertNotIn("<mark>transformative</mark>", str(result))

    def test_empty_query_returns_unchanged(self) -> None:
        """Empty query returns text as-is."""
        text = "Some text here."
        result = highlight_query(text, "")
        self.assertEqual(str(result), text)

    def test_no_quotes_returns_safe_unchanged(self) -> None:
        """Query without quotes returns safe, unhighlighted text."""
        result = highlight_query("Nothing to see here.", "semantic only query")
        self.assertNotIn("<mark>", str(result))

    def test_html_entities_in_text(self) -> None:
        """Ampersands in text (already escaped) are handled properly."""
        result = highlight_query("AT&amp;T filed the brief.", '"AT&T"')
        self.assertIn("<mark>AT&amp;T</mark>", result)

    def test_read_more_html_preserved(self) -> None:
        """HTML from read_more filter is not corrupted."""
        text = (
            'word1 word2 <span class="read-more">&hellip;'
            '<a href="#"><i class="fa fa-plus-square gray"'
            ' title="Show All"></i></a></span>'
            '<span class="more hidden">fair use word4</span>'
        )
        result = highlight_query(text, '"fair use"')
        # The read_more structure should be intact
        self.assertIn('<span class="read-more">', result)
        self.assertIn('<span class="more hidden">', result)
        # The phrase inside the hidden span should be highlighted
        self.assertIn("<mark>fair use</mark>", result)

    def test_multiple_occurrences(self) -> None:
        """All occurrences of a quoted phrase are highlighted."""
        result = highlight_query(
            "Fair use applies. Courts consider fair use broadly.",
            '"fair use"',
        )
        self.assertEqual(str(result).count("<mark>"), 2)

    def test_whitespace_only_phrase_ignored(self) -> None:
        """Whitespace-only quoted phrases are not highlighted."""
        result = highlight_query(
            "The copyright holder filed suit.",
            'copyright " "',
        )
        self.assertNotIn("<mark>", str(result))

    def test_word_boundaries_prevent_partial_match(self) -> None:
        """Quoted phrases only match at word boundaries."""
        result = highlight_query(
            "She has experience in the field.",
            '"per"',
        )
        self.assertNotIn("<mark>", str(result))

    def test_word_boundaries_match_whole_word(self) -> None:
        """Whole-word matches at word boundaries still work."""
        result = highlight_query(
            "The per curiam opinion was brief.",
            '"per"',
        )
        self.assertIn("<mark>per</mark>", result)

    def test_longer_phrases_matched_first(self) -> None:
        """Longer phrases take priority over shorter sub-phrases."""
        result = highlight_query(
            "The married couple filed jointly.",
            '"married" "married couple"',
        )
        self.assertIn("<mark>married couple</mark>", result)


class TestSvgTag(SimpleTestCase):
    """Tests for the svg template tag."""

    def test_svg_renders_without_escaping(self) -> None:
        """Ensure svg tag returns unescaped SVG markup."""
        result = svg("heart")
        # Should contain actual SVG tags, not HTML-escaped versions
        self.assertIn("<svg", result)
        self.assertNotIn("&lt;svg", result)

    def test_missing_svg_raises_in_development_and_tests(self) -> None:
        """A missing SVG raises where someone can fix it."""
        for environment in ({"DEVELOPMENT": True}, {"TESTING": True}):
            with (
                self.subTest(**environment),
                self.settings(
                    **{"DEVELOPMENT": False, "TESTING": False, **environment}
                ),
                self.assertRaises(FileNotFoundError),
            ):
                svg("nonexistent_svg_that_does_not_exist")

    def test_svg_not_found_in_production(self) -> None:
        """Missing SVG returns empty string in production."""
        with self.settings(DEVELOPMENT=False, TESTING=False):
            result = svg("nonexistent_svg_that_does_not_exist")
            self.assertEqual(result, "")

    def test_attribute_values_are_escaped(self) -> None:
        """A value with quotes or markup can't break out of its attribute."""
        result = svg(
            "heart", aria_label='A "b" <c>', **{"class": '" onload="x'}
        )
        icon = fromstring(result)
        self.assertEqual(icon.get("aria-label"), 'A "b" <c>')
        self.assertIsNone(icon.get("onload"))
        self.assertNotIn("<c>", result)


LOGGER = component_tags.logger.name


class TestComponentTags(SimpleTestCase):
    """Tests for the require_script / render_required_scripts tag pair."""

    def setUp(self) -> None:
        self.request = RequestFactory().get("/")
        self.context = Context({"request": self.request})

        # Our test runner disables logging unless --enable-logging is
        # passed (see cl.tests.runner), so opt back in here.
        previous_level = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous_level)

    def _render(self) -> str:
        return render_required_scripts(self.context)

    def _file(self, content: bytes) -> str:
        """Writes a throwaway script file and returns its path."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        path = tmp / "script.js"
        path.write_bytes(content)
        return str(path)

    def _resolver(self, files: dict[str, str]):
        """A finders.find stand-in resolving only the given static paths."""
        return files.get

    def _static_dir(self, files: dict[str, bytes]) -> str:
        """Builds a throwaway static dir holding *files* under ``js/``."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "js").mkdir()
        for name, content in files.items():
            (root / "js" / name).write_bytes(content)
        return str(root)

    def test_extension_resolution(self) -> None:
        """The extension resolves to .js under DEBUG, .min.js otherwise."""
        test_cases = (
            # (path, DEBUG, expected)
            ("js/alpine/plugins/focus", True, "js/alpine/plugins/focus.js"),
            (
                "js/alpine/plugins/focus",
                False,
                "js/alpine/plugins/focus.min.js",
            ),
            # An explicit extension is used verbatim in both environments,
            # even when it's already minified.
            ("js/foo.js", True, "js/foo.js"),
            ("js/foo.js", False, "js/foo.js"),
            ("js/foo.min.js", False, "js/foo.min.js"),
        )
        for path, debug, expected in test_cases:
            with self.subTest(path=path, debug=debug):
                with self.settings(DEBUG=debug):
                    self.assertEqual(_resolved_path(path), expected)

    def test_defer_flag_coercion(self) -> None:
        """Booleans and their string spellings coerce; anything else raises."""
        for value, expected in (
            (True, True),
            (False, False),
            ("true", True),
            ("false", False),
            ("True", True),
            ("FALSE", False),
        ):
            with self.subTest(value=value):
                self.assertEqual(_coerce_defer(value, "js/foo.js"), expected)

        for invalid in ("yes", "1", None, 2):
            with self.subTest(value=invalid):
                with self.assertRaises(TemplateSyntaxError):
                    _coerce_defer(invalid, "js/foo.js")

    def test_conflicting_defer_flags_raise(self) -> None:
        """Requiring one script with conflicting defer flags is an error."""
        require_script(self.context, "js/foo.js", defer=True)
        with self.assertRaises(TemplateSyntaxError):
            require_script(self.context, "js/foo.js", defer=False)

    def test_requiring_after_render_raises(self) -> None:
        """A script required after the registry printed would be dropped, so it raises."""
        require_script(self.context, "js/foo.js")
        self._render()
        with self.assertRaises(TemplateSyntaxError):
            require_script(self.context, "js/bar.js")

    def test_scripts_are_deduplicated(self) -> None:
        """Repeated requires render a single script tag."""
        require_script(self.context, "js/foo.js")
        require_script(self.context, "js/foo.js")
        self.assertEqual(self._render().count("<script"), 1)

    def test_render_emits_defer_and_nonce(self) -> None:
        """Rendered tags carry the defer attribute and the CSP nonce.

        The nonce comes from the real middleware rather than a stubbed
        attribute, since that seam is what breaks if the two drift apart.
        """
        ContentSecurityPolicyMiddleware(
            lambda request: HttpResponse()
        ).process_request(self.request)
        nonce = get_nonce(self.request)

        require_script(self.context, "js/foo.js")
        require_script(self.context, "js/bar.js", defer=True)
        rendered = self._render()

        self.assertIn(f'src="/static/js/foo.js" nonce="{nonce}"', rendered)
        self.assertIn(
            f'src="/static/js/bar.js" defer nonce="{nonce}"', rendered
        )

    def test_render_omits_the_nonce_without_the_middleware(self) -> None:
        """A request the CSP middleware never touched renders no nonce.

        An empty nonce="" would be worse than none at all, since a browser
        enforcing a nonce-based policy would refuse the script.
        """
        require_script(self.context, "js/foo.js")
        rendered = self._render()

        self.assertIn('src="/static/js/foo.js"', rendered)
        self.assertNotIn("nonce", rendered)

    def test_no_request_in_context_is_a_noop(self) -> None:
        """Both tags are no-ops without a request in the context."""
        empty = Context({})
        self.assertEqual(require_script(empty, "js/foo"), "")
        self.assertEqual(render_required_scripts(empty), "")

    def test_render_without_required_scripts(self) -> None:
        """Rendering with nothing required returns an empty string."""
        self.assertEqual(self._render(), "")

    def test_logger_lives_under_the_project_hierarchy(self) -> None:
        """The module logs under "cl", which owns the console handler."""
        self.assertTrue(LOGGER.startswith("cl."))

    def test_detects_missing_and_empty_variants(self) -> None:
        """A stub needs a .js and a .min.js, and both must hold code."""
        code = b"a=1"
        cases = [
            # (files sitting in the static dir, expected problems)
            ({"thing.js": code, "thing.min.js": code}, []),
            ({"thing.js": code}, ["js/thing.min.js is missing"]),
            ({"thing.min.js": code}, ["js/thing.js is missing"]),
            ({}, ["js/thing.js is missing", "js/thing.min.js is missing"]),
            (
                {"thing.js": code, "thing.min.js": b"\n"},
                ["js/thing.min.js is empty"],
            ),
            (
                {"thing.js": b" \t\n", "thing.min.js": code},
                ["js/thing.js is empty"],
            ),
        ]
        for files, expected in cases:
            with self.subTest(files=sorted(files)):
                with override_settings(
                    STATICFILES_DIRS=[self._static_dir(files)]
                ):
                    self.assertEqual(_script_problems("js/thing"), expected)

    def test_problems_surface_as_warnings(self) -> None:
        """Each problem with a stub's files becomes one warning."""
        find = self._resolver({"js/ghost.js": self._file(b"a=1")})
        with mock.patch.object(component_tags.finders, "find", find):
            with self.settings(DEBUG=True):
                require_script(self.context, "js/ghost")
                with self.assertLogs(LOGGER, level="WARNING") as logs:
                    rendered = self._render()

        self.assertEqual(len(logs.records), 1)
        self.assertIn("js/ghost.min.js is missing", logs.output[0])
        # The page still loads the unminified file.
        self.assertIn("js/ghost.js", rendered)

    def test_no_warning_when_both_variants_hold_content(self) -> None:
        """A stub whose files are both real logs nothing."""
        find = self._resolver(
            {
                "js/ghost.js": self._file(b"a=1"),
                "js/ghost.min.js": self._file(b"a=1"),
            }
        )
        with mock.patch.object(component_tags.finders, "find", find):
            with self.settings(DEBUG=True):
                require_script(self.context, "js/ghost", defer=True)
                with self.assertNoLogs(LOGGER, level="WARNING"):
                    self._render()

    def test_warning_is_emitted_once_per_request(self) -> None:
        """Repeated requires warn once and hit the filesystem once."""
        find = mock.Mock(side_effect=self._resolver({}))
        with mock.patch.object(component_tags.finders, "find", find):
            with self.settings(DEBUG=True):
                require_script(self.context, "js/ghost")
                require_script(self.context, "js/ghost")
                with self.assertLogs(LOGGER, level="WARNING") as logs:
                    self._render()

        # Both variants are missing, so one warning each — not four.
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(find.call_count, 2)

    @mock.patch.object(component_tags.finders, "find", return_value=None)
    def test_explicit_extension_is_never_checked(self, mock_find) -> None:
        """An explicit .js path skips the check entirely."""
        with self.settings(DEBUG=True):
            require_script(self.context, "js/alpine/components/tabs.js")
            with self.assertNoLogs(LOGGER, level="WARNING"):
                self._render()

        mock_find.assert_not_called()

    @mock.patch.object(component_tags.finders, "find", return_value=None)
    def test_no_filesystem_check_outside_debug(self, mock_find) -> None:
        """Outside DEBUG nothing is checked and nothing is logged."""
        with self.settings(DEBUG=False):
            require_script(self.context, "js/alpine/plugins/ghost")
            with self.assertNoLogs(LOGGER, level="WARNING"):
                rendered = self._render()

        mock_find.assert_not_called()
        self.assertIn("js/alpine/plugins/ghost.min.js", rendered)

    @mock.patch.object(component_tags.finders, "find", return_value=None)
    def test_reporter_is_a_noop_outside_debug(self, mock_find) -> None:
        """_warn_about_unusable_scripts is a no-op outside DEBUG."""
        with self.settings(DEBUG=True):
            require_script(self.context, "js/alpine/plugins/ghost")

        with self.settings(DEBUG=False):
            with self.assertNoLogs(LOGGER, level="WARNING"):
                _warn_about_unusable_scripts(self.request)

        mock_find.assert_not_called()


class RequireScriptAssetsTest(SimpleTestCase):
    """Guards the state of the templates and static files in this repo.

    The rule itself is exercised in TestComponentTags; this only asks
    whether what is committed today satisfies it.
    """

    _REQUIRE_SCRIPT_RE = re.compile(
        r"""\{%\s*require_script\s+["']([^"']+)["']"""
    )

    @staticmethod
    def _project_templates() -> list[Path]:
        """Every template file Django can load from the project's own dirs."""
        dirs = [Path(d) for d in settings.TEMPLATES[0]["DIRS"]]
        dirs += [
            Path(d)
            for d in get_app_template_dirs("templates")
            if Path(d).is_relative_to(settings.INSTALL_ROOT)
        ]
        return sorted({f for d in dirs for f in d.rglob("*.html")})

    def _extensionless_requires(self) -> list[tuple[str, int, str]]:
        """Finds every extension-less require as (template, line, stub)."""
        found = []
        for template in self._project_templates():
            content = template.read_text(encoding="utf-8")
            for match in self._REQUIRE_SCRIPT_RE.finditer(content):
                stub = match.group(1)
                if stub.endswith(".js"):
                    # Explicit extension: used verbatim in every environment.
                    continue
                line = content.count("\n", 0, match.start()) + 1
                relative = template.relative_to(settings.INSTALL_ROOT)
                found.append((str(relative), line, stub))
        return found

    def test_every_extensionless_require_ships_both_variants(self) -> None:
        """The templates only omit the extension for scripts that ship both."""
        requires = self._extensionless_requires()
        self.assertGreater(
            len(requires), 0, "the template scan found nothing to check"
        )

        problems = [
            f"{template}:{line}: {problem}"
            for template, line, stub in requires
            for problem in _script_problems(stub)
        ]
        if problems:
            self.fail(
                "Scripts required without an extension need a .js for DEBUG "
                "and a .min.js for production:\n" + "\n".join(problems)
            )


class TestHttpUrlFilter(SimpleTestCase):
    """Tests for the http_url template filter."""

    def test_allows_http_and_https(self) -> None:
        self.assertEqual(
            http_url("https://example.com"), "https://example.com"
        )
        self.assertEqual(http_url("http://example.com"), "http://example.com")

    def test_blocks_javascript_scheme(self) -> None:
        self.assertEqual(http_url("javascript:alert(1)"), "")

    def test_blocks_empty_and_none(self) -> None:
        self.assertEqual(http_url(""), "")
        self.assertEqual(http_url(None), "")


class TestColumnSort(SimpleTestCase):
    """Tests for the column_sort template tag."""

    @staticmethod
    def context(ordering: str | None = None) -> Context:
        """A template context for a request with ``ordering`` as its order_by parameter."""
        query = {} if ordering is None else {"order_by": ordering}
        return Context({"request": RequestFactory().get("/", query)})

    def test_column_without_sortable_by_has_no_sort(self) -> None:
        """A column that declares no ordering can't be sorted."""
        for sortable_by in ("", None):
            with self.subTest(sortable_by=sortable_by):
                self.assertIsNone(
                    column_sort(self.context("name"), sortable_by)
                )

    def test_sortable_column_without_a_request_raises(self) -> None:
        """A sortable column is an error when the context has no request."""
        for context in ({}, {"request": None}):
            with (
                self.subTest(context=context),
                self.assertRaises(TemplateSyntaxError),
            ):
                column_sort(Context(context), "name")

    def test_plain_column_without_a_request_has_no_sort(self) -> None:
        """A column that can't be sorted needs no request."""
        self.assertIsNone(column_sort(Context({}), ""))

    def test_unsorted_column_links_to_its_own_ordering(self) -> None:
        """A column the table isn't sorted by has no direction and applies its own ordering."""
        for sortable_by, ordering in (
            ("name", ""),
            ("name", None),
            ("name", "-hit"),
            ("-date_filed", "name"),
        ):
            with self.subTest(sortable_by=sortable_by, ordering=ordering):
                self.assertEqual(
                    column_sort(self.context(ordering), sortable_by),
                    {"direction": "", "order_by": sortable_by},
                )

    def test_sorted_column_links_to_the_opposite_direction(self) -> None:
        """The column the table is sorted by reports its direction and flips it."""
        for sortable_by, ordering, direction, flipped in (
            ("name", "name", "ascending", "-name"),
            ("name", "-name", "descending", "name"),
            ("-date_filed", "-date_filed", "descending", "date_filed"),
            ("-date_filed", "date_filed", "ascending", "-date_filed"),
        ):
            with self.subTest(sortable_by=sortable_by, ordering=ordering):
                self.assertEqual(
                    column_sort(self.context(ordering), sortable_by),
                    {"direction": direction, "order_by": flipped},
                )
