from datetime import date, datetime, timedelta
from http import HTTPStatus
from itertools import product
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import time_machine
from asgiref.sync import sync_to_async
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.template.defaultfilters import date as template_date
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import make_naive, now
from lxml.html import HtmlElement, fragments_fromstring, fromstring
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait
from timeout_decorator import timeout_decorator
from waffle.testutils import override_flag
lazy from django.http import HttpResponse

from cl.api.api_permissions import V3APIPermission
from cl.api.utils import TagRateThrottle
from cl.custom_filters.templatetags.pacer import price
from cl.donate.factories import NeonMembershipFactory
from cl.donate.models import (
    MembershipPaymentStatus,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.favorites.api_views import UserTagHtmxViewSet
from cl.favorites.factories import (
    NoteFactory,
    PrayerFactory,
    UserTagFactory,
)
from cl.favorites.forms import NoteForm
from cl.favorites.models import (
    DocketTag,
    GenericCount,
    Note,
    Prayer,
    PrayerAvailability,
    UserTag,
)
from cl.favorites.selectors import prayer_eligible
from cl.favorites.tasks import check_prayer_pacer
from cl.favorites.urls import router as htmx_router
from cl.favorites.utils import (
    compute_prayer_total_cost,
    create_prayer,
    delete_prayer,
    get_existing_prayers_in_bulk,
    get_lifetime_prayer_stats,
    get_prayer_counts_in_bulk,
    get_top_prayers,
    get_user_prayer_history,
    get_user_prayers,
    prayer_unavailable,
)
from cl.favorites.views import get_note
from cl.lib.pacer_session import SessionData
from cl.lib.test_helpers import (
    AudioTestCase,
    CottonComponentMixin,
    PrayAndPayTestCase,
    SimpleUserDataMixin,
)
from cl.people_db.factories import PersonFactory
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterWithParentsFactory,
    OpinionFactory,
    RECAPDocumentFactory,
)
from cl.search.models import PRECEDENTIAL_STATUS, Docket, RECAPDocument
from cl.search.state.texas.factories import TexasDocumentFactory
from cl.search.utils import get_homepage_stats
from cl.tests.base import SELENIUM_TIMEOUT, BaseSeleniumTest
from cl.tests.cases import APITestCase, TestCase
from cl.tests.fakes import FakeAvailableConfirmationPage, FakeConfirmationPage
from cl.tests.utils import make_client
from cl.users.factories import UserFactory, UserProfileWithParentsFactory


def text_of(response: HttpResponse) -> str:
    """Return the response body with whitespace runs collapsed to one space.

    Template line breaks split messages across lines, so use this to assert
    on a full sentence.
    """
    return " ".join(response.content.decode().split())


class NoteTest(SimpleUserDataMixin, AudioTestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket_1 = DocketFactory(id=1)
        cls.docket_2 = DocketFactory(id=2)
        cls.docket_3 = DocketFactory(id=3)
        super().setUpTestData()
        cls.user = User.objects.get(username="pandora")
        cls.opinion_cluster = OpinionClusterWithParentsFactory(
            docket=cls.docket_1,
            case_name="case name cluster 3",
            case_name_full="Reference to Lissner v. Saad",
            slug="case-name-cluster",
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        OpinionFactory(
            cluster=cls.opinion_cluster,
            plain_text="Reference to Lissner v. Saad",
        )
        # Set up some handy variables
        cls.note_cluster_params = {
            "content_type": ContentType.objects.get_for_model(
                cls.opinion_cluster
            ).pk,
            "object_id": cls.opinion_cluster.pk,
            "name": "foo",
            "notes": "testing notes",
        }
        cls.note_audio_params = {
            "content_type": ContentType.objects.get_for_model(cls.audio_1).pk,
            "object_id": cls.audio_1.pk,
            "name": "foo",
            "notes": "testing notes",
        }

    def test_create_note(self) -> None:
        """Can we create a note by sending a post?"""
        self.assertTrue(
            self.client.login(username="pandora", password="password")
        )
        for params in [self.note_cluster_params, self.note_audio_params]:
            r = self.client.post(
                reverse("save_or_update_note"),
                params,
                follow=True,
                headers={"x-requested-with": "XMLHttpRequest"},
            )
            self.assertEqual(r.status_code, 200)
            self.assertIn("It worked", r.content.decode())
            self.assertTrue(
                Note.objects.filter(
                    user=self.user,
                    content_type_id=params["content_type"],
                    object_id=params["object_id"],
                ).exists()
            )

        # And can we delete them?
        for params in [self.note_cluster_params, self.note_audio_params]:
            r = self.client.post(
                reverse("delete_note"),
                params,
                follow=True,
                headers={"x-requested-with": "XMLHttpRequest"},
            )
            self.assertEqual(r.status_code, 200)
            self.assertIn("It worked", r.content.decode())
            self.assertFalse(
                Note.objects.filter(
                    user=self.user,
                    content_type_id=params["content_type"],
                    object_id=params["object_id"],
                ).exists()
            )

    def test_deleting_noted_object_removes_notes_pointing_at_it(self) -> None:
        """Deleting a noteable object cleans up any Note left pointing at it."""
        rd = RECAPDocumentFactory(docket_entry__docket=self.docket_2)
        other_rd = RECAPDocumentFactory(docket_entry__docket=self.docket_3)
        rd_note = NoteFactory(content_object=rd, user=self.user)
        cluster_note = NoteFactory(
            content_object=self.opinion_cluster, user=self.user
        )
        unrelated_note = NoteFactory(content_object=other_rd, user=self.user)

        rd.delete()
        # Takes the cluster down with it via on_delete=CASCADE.
        self.opinion_cluster.docket.delete()

        self.assertFalse(Note.objects.filter(pk=rd_note.pk).exists())
        self.assertFalse(Note.objects.filter(pk=cluster_note.pk).exists())
        self.assertTrue(Note.objects.filter(pk=unrelated_note.pk).exists())

    def test_texas_document_note_can_be_saved_and_deleted(self) -> None:
        """Can a user save, then delete, a note on a Texas document through the endpoints the notes modal posts to?"""
        document = TexasDocumentFactory(docket_entry__docket=self.docket_2)
        content_type = ContentType.objects.get_for_model(document)
        params = {
            "content_type": content_type.pk,
            "object_id": document.pk,
            "name": "foo",
            "notes": "testing notes",
        }
        notes = Note.objects.filter(
            user=self.user, content_type=content_type, object_id=document.pk
        )
        self.assertTrue(
            self.client.login(username="pandora", password="password")
        )

        for url_name, note_exists in (
            ("save_or_update_note", True),
            ("delete_note", False),
        ):
            with self.subTest(url_name=url_name):
                r = self.client.post(
                    reverse(url_name),
                    params,
                    headers={"x-requested-with": "XMLHttpRequest"},
                )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(notes.exists(), note_exists)

    def test_deleting_texas_document_removes_its_notes(self) -> None:
        """Does deleting a Texas document clean up the Notes pointing at it, like it does for the other noteable objects?"""
        document = TexasDocumentFactory(docket_entry__docket=self.docket_3)
        note = NoteFactory(content_object=document, user=self.user)

        document.delete()

        self.assertFalse(Note.objects.filter(pk=note.pk).exists())

    def test_duplicate_note_is_rejected(self) -> None:
        """A second Note for the same (content_type, object_id, user) is rejected."""
        rd = RECAPDocumentFactory(docket_entry__docket=self.docket_1)
        NoteFactory(content_object=rd, user=self.user)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                NoteFactory(content_object=rd, user=self.user)

        other_user = UserFactory()
        NoteFactory(content_object=rd, user=other_user)
        self.assertEqual(
            Note.objects.filter(
                content_type=ContentType.objects.get_for_model(rd),
                object_id=rd.pk,
            ).count(),
            2,
        )

    def test_form_rejects_a_dangling_object_id(self) -> None:
        """object_id is a plain integer, not a real ForeignKey -- nothing stops it from naming a row that doesn't exist unless NoteForm.clean() checks it explicitly."""
        content_type = ContentType.objects.get_for_model(self.opinion_cluster)
        form = NoteForm(
            data={
                "content_type": content_type.pk,
                "object_id": 999999999,
                "name": "foo",
                "notes": "bar",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("object_id", form.errors)

    def test_get_note_rejects_content_type_outside_noteable_models(
        self,
    ) -> None:
        """A request naming a non-noteable model's ContentType (here, User) must not resolve to a Note -- get_note() is the only thing standing between a client-supplied content_type and attaching a Note to an arbitrary model."""
        user_content_type = ContentType.objects.get_for_model(User)
        request = RequestFactory().post(
            "/notes/create-or-update/",
            {"content_type": user_content_type.pk, "object_id": self.user.pk},
        )
        request.user = self.user

        self.assertIsNone(get_note(request))

    def test_get_note_rejects_non_numeric_identifiers(self) -> None:
        """content_type/object_id that aren't valid integers -- e.g. the literal string "undefined" -- must return None, not raise."""
        request = RequestFactory().post(
            "/notes/create-or-update/",
            {"content_type": "undefined", "object_id": "undefined"},
        )
        request.user = self.user

        self.assertIsNone(get_note(request))


class UserNotesTest(BaseSeleniumTest):
    """Functionally test all aspects of favoriting Opinions and Oral Arguments including CRUD related operations of a user's notes."""

    def setUp(self) -> None:
        self.opinion_cluster = OpinionClusterWithParentsFactory(
            case_name="Lissner v. Saad",
            case_name_full="Reference to Lissner v. Saad",
            slug="lissner-v-saad",
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            syllabus="some rando syllabus",
        )
        OpinionFactory(
            cluster=self.opinion_cluster,
            plain_text="Reference to Lissner v. Saad",
        )
        super().setUp()
        get_homepage_stats.invalidate()
        self.f = NoteFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
        )

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_anonymous_user_is_prompted_when_favoriting_an_opinion(
        self,
    ) -> None:
        # Clean up notes to start
        Note.objects.all().delete()

        # Dora needs to do some research, so she fires up CL and performs
        # an initial query on her subject: Lissner
        self.browser.get(self.live_server_url)
        search_box = self.browser.find_element(By.ID, "id_q")
        search_box.send_keys("lissner")
        search_box.submit()

        # She looks over the results and sees one in particular possibly of
        # interest so she clicks on the title
        articles = self.browser.find_elements(By.TAG_NAME, "article")
        self.assertTrue(len(articles) == 1, "Should have 1 result")

        title_anchor = articles[0].find_elements(By.TAG_NAME, "a")[0]
        self.assertNotEqual(title_anchor.text.strip(), "")
        title_anchor.click()

        # On the detail page she now sees it might be useful later, so she
        # clicks on the little add note button next to the result title
        title = self.browser.find_element(By.CSS_SELECTOR, "article h2").text
        add_note_button = self.browser.find_element(By.ID, "add-note-button")
        self.assertEqual(
            add_note_button.get_attribute("title").strip(),
            "Save this record as a note in your profile",
        )
        add_note_button.click()

        # Oops! She's not signed in and she sees a prompt telling her as such
        link = self.browser.find_element(
            By.CSS_SELECTOR, "#modal-logged-out a"
        )
        self.assertIn("Sign In", link.text)
        link.click()

        # Clicking it brings her to the sign in page
        self.assert_text_in_node("Sign in", "body")
        self.assert_text_in_node("Username", "body")
        self.assert_text_in_node("Password", "body")

        # She logs in
        self.browser.find_element(By.ID, "username").send_keys("pandora")
        self.browser.find_element(By.ID, "password").send_keys("password")
        self.browser.find_element(By.ID, "password").submit()

        # And is brought back to that item!
        self.assert_text_in_node(title.strip(), "body")

        # Clicking the add note button now brings up the "Save Note" dialog. Nice!
        add_note_button = self.browser.find_element(By.ID, "add-note-button")
        add_note_button.click()

        self.browser.find_element(By.ID, "modal-save-note")
        modal_title = self.browser.find_element(By.ID, "save-note-title")
        self.assertIn("Save Note", modal_title.text)

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_logged_in_user_can_save_note(self) -> None:
        # Meta: assure no Faves even if part of fixtures
        Note.objects.all().delete()

        # Dora goes to CL, logs in, and does a search on her topic of interest
        self.browser.get(self.live_server_url)
        self.attempt_sign_in("pandora", "password")

        search_box = self.browser.find_element(By.ID, "id_q")
        search_box.send_keys("lissner")
        search_box.submit()

        # Drilling into the result she's interested brings her to the details
        # TODO: Candidate for refactor
        articles = self.browser.find_elements(By.TAG_NAME, "article")
        title_anchor = articles[0].find_elements(By.TAG_NAME, "a")[0]
        search_title = title_anchor.text.strip()
        self.assertNotEqual(search_title, "")
        title_anchor.click()

        # She has used CL before and knows to click the add a note button
        add_note_button = self.browser.find_element(By.ID, "add-note-button")
        self.assertEqual(
            add_note_button.get_attribute("title").strip(),
            "Save this record as a note in your profile",
        )
        add_note_icon = add_note_button.find_element(By.TAG_NAME, "i")
        self.assertNotIn("gold", add_note_icon.get_attribute("class"))
        add_note_button.click()

        # She is prompted to "Save Note". She notices the title is already
        # populated with the original title from the search and there's an
        # empty notes field for her to add whatever she wants. She adds a note
        # to help her remember what was interesting about this result.
        title = self.browser.find_element(By.ID, "save-note-title")
        self.assertIn("Save Note", title.text.strip())

        name_field = self.browser.find_element(By.ID, "save-note-name-field")
        short_title = name_field.get_attribute("value")
        self.assertIn(short_title, search_title)
        notes = self.browser.find_element(By.ID, "save-note-notes-field")
        notes.send_keys("Hey, Dora. Remember something important!")

        # She clicks 'Save'
        self.browser.find_element(By.ID, "saveNote").click()

        # She now sees the note icon is full on yellow implying it's a note!
        # Saving the note is an XHR and the icon only turns gold once it comes
        # back, so wait for that rather than guessing how long it takes.
        WebDriverWait(self.browser, SELENIUM_TIMEOUT).until(
            EC.text_to_be_present_in_element_attribute(
                (By.CSS_SELECTOR, "#add-note-button i"), "class", "gold"
            )
        )
        add_note_button = self.browser.find_element(By.ID, "add-note-button")
        add_note_icon = add_note_button.find_element(By.TAG_NAME, "i")
        self.assertIn("gold", add_note_icon.get_attribute("class"))

        # She closes her browser and goes to the gym for a bit since it's
        # always leg day amiright
        self.reset_browser()

        # When she returns, she signs back into CL and wants to pull up
        # that note again, so she goes to Notes under the Profile menu
        self.get_url_and_wait(self.live_server_url)
        self.attempt_sign_in("pandora", "password")

        # TODO: Refactor. Same code used in
        #       test_basic_homepage_search_and_signin_and_signout
        profile_dropdown = self.browser.find_elements(
            By.CSS_SELECTOR, "a.dropdown-toggle"
        )[0]
        self.assertEqual(profile_dropdown.text.strip(), "Profile")

        dropdown_menu = self.browser.find_element(
            By.CSS_SELECTOR, "ul.dropdown-menu"
        )
        self.assertIsNone(dropdown_menu.get_attribute("display"))

        profile_dropdown.click()
        # The dropdown opens on an animation; wait for the link to be usable.
        WebDriverWait(self.browser, SELENIUM_TIMEOUT).until(
            EC.element_to_be_clickable((By.LINK_TEXT, "Notes"))
        )
        self.click_link_for_new_page("Notes")

        # The case is right there with the same name and notes she gave it!
        # There are columns that show the names and notes of her notes
        # Along with options to Edit or Delete each note!
        self.assertIn("Notes", self.browser.title)
        table = self.browser.find_element(By.CSS_SELECTOR, ".settings-table")
        table_header = table.find_element(By.TAG_NAME, "thead")
        # Select the opinions pill
        opinions_pill = self.browser.find_element(By.LINK_TEXT, "Opinions 1")
        opinions_pill.click()
        [
            self.assertIn(heading, table_header.text)
            for heading in ("Name", "Notes")
        ]

        already_found = False
        for tr in table.find_elements(By.TAG_NAME, "tr"):
            if short_title in tr.text:
                if already_found:
                    self.fail("Title appears twice!")
                else:
                    self.assertIn(
                        "Hey, Dora. Remember something important!", tr.text
                    )
                    self.assertIn("Edit / Delete", tr.text)
                    already_found = True

        # Clicking the name of the note brings her
        # right back to the details
        self.click_link_for_new_page(short_title)

        self.assertIn(short_title, self.browser.title)
        self.assert_text_in_node(short_title, "body")

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_user_can_change_notes(self) -> None:
        # Dora already has some notes and she logs in and pulls them up
        self.browser.get(self.live_server_url)
        self.attempt_sign_in("pandora", "password")

        profile_dropdown = self.browser.find_elements(
            By.CSS_SELECTOR, "a.dropdown-toggle"
        )[0]
        self.assertEqual(profile_dropdown.text.strip(), "Profile")

        dropdown_menu = self.browser.find_element(
            By.CSS_SELECTOR, "ul.dropdown-menu"
        )
        self.assertIsNone(dropdown_menu.get_attribute("display"))

        profile_dropdown.click()

        notes = self.browser.find_element(By.LINK_TEXT, "Notes")
        notes.click()

        # She sees an edit link next to one of them and clicks it
        self.assertIn("Notes", self.browser.title)
        # Select the opinions pill
        opinions_pill = self.browser.find_element(By.LINK_TEXT, "Opinions 1")
        opinions_pill.click()
        self.assert_text_in_node(self.f.notes, "body")
        edit_link = self.browser.find_element(By.LINK_TEXT, "Edit / Delete")
        edit_link.click()

        # Greeted with an "Edit This Note" dialog, she fixes a typo in
        # the name and notes fields
        self.assert_text_in_node_by_id("Edit This Note", "modal-save-note")
        modal = self.find_element_by_id(self.browser, "modal-save-note")
        name = self.find_element_by_id(modal, "save-note-name-field")
        notes = self.find_element_by_id(modal, "save-note-notes-field")
        # -- via notes.json[pk=1]
        self.assertEqual(name.get_property("value"), self.f.name)
        self.assertEqual(notes.get_property("value"), self.f.notes)

        name.clear()
        name.send_keys("Renamed Note")
        notes.clear()
        notes.send_keys("Modified Notes")

        # She clicks Save
        button = modal.find_element(By.ID, "saveNote")
        self.assertIn("Save", button.text)
        button.click()

        # And notices the change on the page immediately. Saving is an XHR
        # that rewrites the row, so wait for the new name to land.
        WebDriverWait(self.browser, SELENIUM_TIMEOUT).until(
            EC.text_to_be_present_in_element(
                (By.TAG_NAME, "body"), "Renamed Note"
            )
        )
        self.assertIn("Notes", self.browser.title)
        self.assert_text_in_node("Renamed Note", "body")
        self.assert_text_in_node("Modified Notes", "body")
        self.assert_text_not_in_node("case name cluster 3", "body")
        self.assert_text_not_in_node("Totes my Notes 2", "body")

        # Skeptical, she hits refresh to be sure
        self.browser.refresh()
        # Select the opinions pill
        opinions_pill = self.browser.find_element(By.LINK_TEXT, "Opinions 1")
        opinions_pill.click()
        self.assert_text_in_node("Renamed Note", "body")
        self.assert_text_in_node("Modified Notes", "body")


class FavoritesTest(TestCase):
    """Fvorites app tests that don't require selenium."""

    def test_revert_model_excluded_field(self) -> None:
        # We can't revert an object being tracked with django-pghistory with an
        # excluded field
        tag_name = "test-tag"
        params = {"username": "kramirez"}
        test_user = UserFactory.create(
            username=params["username"],
            email="test@courtlistener.com",
        )

        # Object is created, new event object created
        test_tag = UserTag.objects.create(
            user=test_user,
            name=tag_name,
            title="Test tag",
            description="Original description",
        )

        # Update object, new event object created
        test_tag.description = "Description updated"
        test_tag.save()

        # Revert object to previous change, we use the last result because it
        # always contains the latest change
        # Trying to revert objects with untracked fields throws an exception
        with self.assertRaises(RuntimeError):
            test_tag.events.order_by("-pgh_id")[0].revert()

    def test_revert_tracked_model(self):
        # We can revert an object being tracked with django-pghistory

        # Create test object, create event object
        favorite_obj = NoteFactory.create(name="Original alert name")

        # Update object's name, create event object
        favorite_obj.name = "Updated alert name"
        favorite_obj.save()

        # Check that we updated the value
        self.assertEqual(favorite_obj.name, "Updated alert name")

        # Revert object to previous change, we use the last result because it
        # always contains the latest change
        favorite_obj = favorite_obj.events.order_by("-pgh_id")[0].revert()
        favorite_obj.refresh_from_db()

        # Check that the object name was reverted to original name
        self.assertEqual(favorite_obj.name, "Original alert name")


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_list_view_waffle")
@override_flag("use_new_design", active=True)
class TagListViewTest(TestCase):
    """The tags a user's tag list page hands to its template."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner whose tags are out of name order."""
        cls.owner = UserFactory()
        cls.url = reverse("tag_list", args=[cls.owner.username])
        UserTagFactory(user=cls.owner, name="mango", published=True)
        UserTagFactory(user=cls.owner, name="apple", published=False)
        UserTagFactory(user=cls.owner, name="zebra", published=True)

    def _tag_names(self, **query: str) -> list[str]:
        """Returns the names of the tag rows the page gets for a query."""
        response = self.client.get(self.url, query)
        return [row["name"] for row in response.context["tag_rows"]]

    @override_flag("use_new_design", active=False)
    def test_legacy_page_gets_no_tag_list(self) -> None:
        """The legacy page is rendered without the tag list."""
        response = self.client.get(self.url)
        self.assertTemplateUsed(response, "tag_list.html")
        self.assertNotIn("tag_rows", response.context)

    def test_visitor_gets_only_published_tags(self) -> None:
        """Someone else's unpublished tags are left out."""
        self.assertCountEqual(self._tag_names(), ["mango", "zebra"])

    def test_owner_gets_unpublished_tags(self) -> None:
        """The owner's list includes the tags they have not published."""
        self.client.force_login(self.owner)
        self.assertIn("apple", self._tag_names())

    def test_tags_are_ordered_by_name_by_default(self) -> None:
        """Without a sort parameter, tags are listed alphabetically."""
        self.client.force_login(self.owner)
        self.assertEqual(self._tag_names(), ["apple", "mango", "zebra"])

    def test_tags_are_paginated_by_ten(self) -> None:
        """The eleventh tag by name is the only one on the second page."""
        self.client.force_login(self.owner)
        for number in range(8):
            UserTagFactory(user=self.owner, name=f"b-{number}")
        self.assertEqual(self._tag_names(page="2"), ["zebra"])

    def test_tag_list_queries_do_not_grow_with_tags(self) -> None:
        """A full page of tags costs the same queries as a single tag."""
        owner = UserFactory()
        url = reverse("tag_list", args=[owner.username])
        UserTagFactory(user=owner, name="first", published=True)
        # The first request also fills caches, such as the waffle flags.
        self.client.get(url)
        with CaptureQueriesContext(connection) as one_tag:
            self.client.get(url)
        for number in range(9):
            UserTagFactory(user=owner, name=f"more-{number}", published=True)
        with CaptureQueriesContext(connection) as ten_tags:
            self.client.get(url)
        self.assertEqual(len(ten_tags), len(one_tag))

    def test_row_links_to_the_tag_page(self) -> None:
        """Each row carries the URL of its tag's own page."""
        response = self.client.get(self.url)
        urls = [row["url"] for row in response.context["tag_rows"]]
        self.assertIn(
            reverse("view_tag", args=[self.owner.username, "mango"]), urls
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_list_page_v2_waffle")
@override_flag("use_new_design", active=True)
class TagListPageV2Test(TestCase):
    """The v2 tag list page, as its owner sees it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner without tags."""
        cls.owner = UserFactory()
        cls.url = reverse("tag_list", args=[cls.owner.username])

    def setUp(self) -> None:
        """Signs the owner in."""
        self.client.force_login(self.owner)

    def _tag_list(self, **query: str) -> HtmlElement:
        """Returns the tag list region of the page for a query."""
        response = self.client.get(self.url, query)
        self.assertTemplateUsed(response, "v2_tag_list.html")
        return fromstring(response.content.decode()).get_element_by_id(
            "tag-list"
        )

    def test_owner_without_tags_sees_the_empty_state(self) -> None:
        """A list with no tags says so inside the table."""
        table = self._tag_list().find(".//table")
        self.assertIn(
            "You haven't created any tags yet.", table.text_content()
        )

    def test_each_tag_links_to_its_page(self) -> None:
        """The table holds one link per tag, to that tag's page."""
        for name in ("mango", "apple"):
            UserTagFactory(user=self.owner, name=name)
        table = self._tag_list().find(".//table")
        self.assertEqual(
            [a.get("href") for a in table.iter("a")],
            [
                reverse("view_tag", args=[self.owner.username, name])
                for name in ("apple", "mango")
            ],
        )

    def test_first_page_links_to_the_next_one(self) -> None:
        """With more tags than fit on a page, the list links to page two."""
        for number in range(11):
            UserTagFactory(user=self.owner, name=f"tag-{number}")
        next_links = [
            a for a in self._tag_list().iter("a") if a.get("rel") == "next"
        ]
        self.assertEqual(len(next_links), 1)

    def test_switches_show_each_tags_public_state(self) -> None:
        """Every tag has a Public switch, on only for published tags."""
        UserTagFactory(user=self.owner, name="shared", published=True)
        UserTagFactory(user=self.owner, name="mine", published=False)
        tag_list = self._tag_list()
        switches = tag_list.xpath('.//input[@role="switch"]')
        self.assertEqual(
            {
                tag_list.xpath(f'.//label[@for="{switch.get("id")}"]')[0]
                .text_content()
                .strip(): switch.get("checked") is not None
                for switch in switches
            },
            {"Public shared": True, "Public mine": False},
        )

    def test_saved_switch_is_the_one_the_page_renders(self) -> None:
        """A save answers with the same switch the page shows for that state."""
        for published in (True, False):
            with self.subTest(published=published):
                tag = UserTagFactory(
                    user=self.owner,
                    name=f"saved-{published}".lower(),
                    published=not published,
                )
                response = self.client.patch(
                    reverse("tag_htmx-detail", args=[tag.pk]),
                    f"published={str(published).lower()}",
                    content_type="application/x-www-form-urlencoded",
                )
                (answered,) = fragments_fromstring(response.content.decode())
                rendered = self._tag_list().get_element_by_id(
                    f"tag-public-{tag.pk}"
                )
                self.assertEqual(dict(answered.attrib), dict(rendered.attrib))

    def test_each_tag_has_its_delete_button(self) -> None:
        """Every row has a button that sends a delete to its own tag's URL."""
        tags = [
            UserTagFactory(user=self.owner, name=name)
            for name in ("apple", "mango")
        ]
        buttons = self._tag_list().xpath(".//table//button[@hx-delete]")
        self.assertEqual(
            [button.get("hx-delete") for button in buttons],
            [reverse("tag_htmx-detail", args=[tag.pk]) for tag in tags],
        )

    def test_delete_buttons_ask_for_confirmation(self) -> None:
        """A delete button names its tag in the confirmation it asks for."""
        UserTagFactory(user=self.owner, name="mango")
        (button,) = self._tag_list().xpath(".//table//button[@hx-delete]")
        self.assertIn("mango", button.get("hx-confirm"))


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_list_public_page_v2_waffle")
@override_flag("use_new_design", active=True)
class TagListPublicPageV2Test(TestCase):
    """The v2 tag list page, as anyone but its owner sees it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner with a public and a private tag, and a visitor."""
        cls.owner = UserFactory()
        UserTagFactory(user=cls.owner, name="shared", published=True)
        UserTagFactory(user=cls.owner, name="mine", published=False)
        cls.visitor = UserFactory()
        cls.url = reverse("tag_list", args=[cls.owner.username])

    def _main(
        self, signed_in: bool, username: str | None = None
    ) -> HtmlElement:
        """Returns the page's main element for a signed-in or anonymous visitor.

        :param signed_in: Whether the visitor is signed in.
        :param username: The user whose tag list to request; the owner's by default.
        """
        if signed_in:
            self.client.force_login(self.visitor)
        else:
            self.client.logout()
        url = reverse("tag_list", args=[username]) if username else self.url
        response = self.client.get(url)
        self.assertTemplateUsed(response, "v2_tag_list.html")
        return fromstring(response.content.decode()).get_element_by_id("main")

    def test_visitors_get_no_profile_navigation(self) -> None:
        """The page has no profile navigation for visitors."""
        for signed_in in (True, False):
            with self.subTest(signed_in=signed_in):
                self.assertNotIn(
                    "Profile navigation",
                    [
                        nav.get("aria-label")
                        for nav in self._main(signed_in).iter("nav")
                    ],
                )

    def test_heading_names_the_owner(self) -> None:
        """The page's heading says whose tags these are."""
        for signed_in in (True, False):
            with self.subTest(signed_in=signed_in):
                (heading,) = self._main(signed_in).iter("h1")
                self.assertEqual(
                    heading.text_content().strip(),
                    f"Tags for: {self.owner.username}",
                )

    def test_visitors_see_only_public_tags(self) -> None:
        """The table links to the owner's public tags and no others."""
        for signed_in in (True, False):
            with self.subTest(signed_in=signed_in):
                table = self._main(signed_in).find(".//table")
                self.assertEqual(
                    [a.get("href") for a in table.iter("a")],
                    [
                        reverse(
                            "view_tag", args=[self.owner.username, "shared"]
                        )
                    ],
                )

    def test_visitors_get_no_controls(self) -> None:
        """The table has no Public switch and no delete button for visitors."""
        for signed_in in (True, False):
            with self.subTest(signed_in=signed_in):
                table = self._main(signed_in).find(".//table")
                self.assertEqual(
                    (
                        len(table.xpath(".//input")),
                        len(table.xpath(".//button")),
                    ),
                    (0, 0),
                )

    def test_owner_without_public_tags_shows_the_empty_state(self) -> None:
        """A list with no public tags says so inside the table."""
        private = UserFactory()
        UserTagFactory(user=private, name="mine", published=False)
        for signed_in in (True, False):
            with self.subTest(signed_in=signed_in):
                table = self._main(signed_in, private.username).find(
                    ".//table"
                )
                self.assertIn(
                    "This user has no public tags.", table.text_content()
                )


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_view_waffle")
@override_flag("use_new_design", active=True)
class TagViewTest(TestCase):
    """What a single tag's page hands to its template."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag whose dockets are out of filing order."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(
            user=cls.owner, name="antitrust", published=True
        )
        cls.url = reverse("view_tag", args=[cls.owner.username, "antitrust"])
        for year in (2022, 2020, 2021):
            cls.tag.dockets.add(DocketFactory(date_filed=date(year, 1, 1)))

    def _years_filed(self, **query: str) -> list[int]:
        """Returns the filing years of the dockets the page gets for a query."""
        response = self.client.get(self.url, query)
        return [
            row["docket"].date_filed.year
            for row in response.context["docket_rows"]
        ]

    @override_flag("use_new_design", active=False)
    def test_legacy_page_gets_every_docket(self) -> None:
        """The legacy page is handed the tag's dockets without pagination."""
        response = self.client.get(self.url)
        self.assertTemplateUsed(response, "tag.html")
        self.assertNotIn("dockets_page", response.context)
        self.assertEqual(response.context["total_tag_count"], 3)

    def test_visitor_cannot_open_a_private_tag(self) -> None:
        """Someone else's unpublished tag answers as if it didn't exist."""
        UserTagFactory(user=self.owner, name="secret", published=False)
        response = self.client.get(
            reverse("view_tag", args=[self.owner.username, "secret"])
        )
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    def test_owner_can_open_their_private_tag(self) -> None:
        """The owner gets the page of a tag they have not published."""
        UserTagFactory(user=self.owner, name="secret", published=False)
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("view_tag", args=[self.owner.username, "secret"])
        )
        self.assertEqual(response.context["tag"].name, "secret")

    def test_dockets_are_ordered_by_filing_date(self) -> None:
        """The oldest filed docket comes first."""
        self.assertEqual(self._years_filed(), [2020, 2021, 2022])

    def test_dockets_are_paginated_by_fifty(self) -> None:
        """The fifty-first docket by filing date is alone on the second page."""
        for _ in range(48):
            self.tag.dockets.add(DocketFactory(date_filed=date(2019, 1, 1)))
        self.assertEqual(self._years_filed(page="2"), [2022])


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_docket_rows_waffle")
@override_flag("use_new_design", active=True)
class TagDocketRowsTest(TestCase):
    """The rows a single tag's page builds for its dockets."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag holding RECAP dockets with and without entries, and a SCOTUS docket."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="counts", published=True)
        cls.url = reverse("view_tag", args=[cls.owner.username, "counts"])
        cls.with_entries = DocketFactory(date_filed=date(2020, 1, 1))
        DocketEntryFactory.create_batch(2, docket=cls.with_entries)
        cls.without_entries = DocketFactory(date_filed=date(2021, 1, 1))
        cls.scotus = DocketFactory(
            court=CourtFactory(id="scotus", jurisdiction="F"),
            docket_number="23-719",
            date_filed=date(2022, 1, 1),
        )
        cls.tag.dockets.add(cls.with_entries, cls.without_entries, cls.scotus)

    def _rows(self) -> dict[int, dict]:
        """Returns the page's rows, keyed by docket id."""
        response = self.client.get(self.url)
        return {
            row["docket"].pk: row for row in response.context["docket_rows"]
        }

    def _fact_labels(self, docket: Docket) -> list[str]:
        """Returns the label of each of a docket's facts."""
        return [fact["label"] for fact in self._rows()[docket.pk]["facts"]]

    def test_recap_rows_count_their_entries(self) -> None:
        """A RECAP docket's last fact says how many entries it has."""
        self.assertEqual(self._fact_labels(self.with_entries)[-1], "2 entries")
        self.assertEqual(
            self._fact_labels(self.without_entries)[-1], "0 entries"
        )

    def test_other_sources_have_no_entry_count(self) -> None:
        """A docket whose entries are not RECAP's gets no count."""
        self.assertEqual(self._fact_labels(self.scotus), ["", "Filed:"])

    def test_owners_rows_point_at_each_dockets_link_to_the_tag(self) -> None:
        """For the owner, a row's untag URL targets that docket's tagging."""
        self.client.force_login(self.owner)
        self.assertEqual(
            {pk: row["untag_url"] for pk, row in self._rows().items()},
            {
                link.docket_id: reverse(
                    "docket_tag_htmx-detail", args=[link.pk]
                )
                for link in DocketTag.objects.filter(tag=self.tag)
            },
        )

    def test_visitors_rows_have_no_untag_url(self) -> None:
        """Someone who doesn't own the tag gets rows without an untag URL."""
        self.assertEqual(
            {row["untag_url"] for row in self._rows().values()}, {None}
        )

    def test_facts_without_a_term_in_their_label_carry_one(self) -> None:
        """The court, the presiding judge and the entry count name themselves."""
        docket = DocketFactory(
            assigned_to=None,
            assigned_to_str="J. Doe",
            referred_to=None,
            referred_to_str="",
            date_filed=date(2019, 1, 7),
            date_terminated=None,
            date_last_filing=None,
        )
        self.tag.dockets.add(docket)
        self.assertEqual(
            [
                (fact["term"], fact["label"])
                for fact in self._rows()[docket.pk]["facts"]
            ],
            [
                ("Court", ""),
                ("Judge", "Hon."),
                ("", "Filed:"),
                ("Entries", "0 entries"),
            ],
        )

    def test_facts_skip_the_dates_a_docket_lacks(self) -> None:
        """Only the dates a docket has become facts, in filing order."""
        docket = DocketFactory(
            date_filed=date(2019, 1, 7),
            date_terminated=None,
            date_last_filing=date(2019, 10, 10),
        )
        self.tag.dockets.add(docket)
        facts = self._rows()[docket.pk]["facts"]
        self.assertEqual(
            [
                (f["label"], f["value"])
                for f in facts
                if f["label"].endswith(":")
            ],
            [("Filed:", "Jan. 7, 2019"), ("Last Filing:", "Oct. 10, 2019")],
        )

    def test_judge_in_the_database_links_to_their_page(self) -> None:
        """An assigned judge we have a record of links to that record."""
        judge = PersonFactory()
        docket = DocketFactory(assigned_to=judge, assigned_to_str="J. Doe")
        self.tag.dockets.add(docket)
        fact = self._rows()[docket.pk]["facts"][1]
        self.assertEqual(
            (fact["label"], fact["value"], fact["url"], fact["suffix"]),
            ("Hon.", judge.name_full, judge.get_absolute_url(), "presiding"),
        )

    def test_judge_known_by_name_links_to_a_search(self) -> None:
        """A referred judge known only by name links to a search for it."""
        docket = DocketFactory(
            assigned_to_str="", referred_to=None, referred_to_str="Ann Lee"
        )
        self.tag.dockets.add(docket)
        fact = self._rows()[docket.pk]["facts"][1]
        self.assertEqual(
            (fact["label"], fact["value"], fact["url"], fact["nofollow"]),
            (
                "Referred to",
                "Ann Lee",
                "/?type=r&referred_to=%22Ann+Lee%22",
                True,
            ),
        )

    def test_only_dockets_with_entries_can_be_searched(self) -> None:
        """The search URL is scoped to the docket and set only with entries."""
        rows = self._rows()
        self.assertEqual(
            rows[self.with_entries.pk]["search_url"],
            f"/?type=r&q=docket_id%3A{self.with_entries.pk}",
        )
        self.assertIsNone(rows[self.without_entries.pk]["search_url"])
        self.assertIsNone(rows[self.scotus.pk]["search_url"])

    def test_case_name_is_unescaped(self) -> None:
        """An entity stored in a case name reaches the row as its character."""
        docket = DocketFactory(case_name="Smith &amp; Sons v. Doe")
        self.tag.dockets.add(docket)
        self.assertEqual(
            self._rows()[docket.pk]["case_name"], "Smith & Sons v. Doe"
        )


class TagDocketRowComponentTest(CottonComponentMixin, TestCase):
    """What <c-tag-docket-row> renders from its props."""

    def test_row_has_no_source_action_without_a_source_url(self) -> None:
        """A row given only a search URL links to nothing at the source."""
        docket = DocketFactory(
            court=CourtFactory(id="cand", jurisdiction="FD")
        )
        html = self.render_component(
            '<ul id="rows"><c-tag-docket-row :row="row" /></ul>',
            {
                "row": {
                    "docket": docket,
                    "case_name": "Roe v. Doe",
                    "source_url": None,
                    "search_url": "/search/",
                }
            },
        )
        rows = fromstring(html).get_element_by_id("rows")
        self.assertEqual(
            [a.get("href") for a in rows.iterfind(".//a[@aria-label]")],
            ["/search/"],
        )

    def _untag_buttons(self, untag_url: str | None) -> list[HtmlElement]:
        """Returns the untag buttons of a row rendered with an untag URL."""
        html = self.render_component(
            '<ul id="rows"><c-tag-docket-row :row="row" /></ul>',
            {
                "row": {
                    "docket": DocketFactory(),
                    "case_name": "Roe v. Doe",
                    "source_url": None,
                    "search_url": None,
                    "untag_url": untag_url,
                }
            },
        )
        rows = fromstring(html).get_element_by_id("rows")
        return rows.findall(".//button[@hx-delete]")

    def test_row_with_an_untag_url_gets_a_button_that_asks_first(self) -> None:
        """The untag button sends to the row's URL after a confirmation."""
        (button,) = self._untag_buttons("/untag/1/")
        self.assertEqual(
            (
                button.get("hx-delete"),
                "Roe v. Doe" in button.get("hx-confirm"),
            ),
            ("/untag/1/", True),
        )

    def test_row_without_an_untag_url_has_no_untag_button(self) -> None:
        """A row built for someone who can't untag has no untag button."""
        self.assertEqual(self._untag_buttons(None), [])


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_page_v2_waffle")
@override_flag("use_new_design", active=True)
class TagPageV2Test(TestCase):
    """The v2 page of a single tag, as a visitor sees it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(
            user=cls.owner, name="antitrust", published=True
        )
        cls.url = reverse("view_tag", args=[cls.owner.username, "antitrust"])

    def _header(self) -> HtmlElement:
        """Returns the header of the tag's page."""
        response = self.client.get(self.url)
        self.assertTemplateUsed(response, "v2_tag.html")
        return fromstring(response.content.decode()).get_element_by_id(
            "tag-header"
        )

    def test_heading_is_the_tag_name(self) -> None:
        """The page's heading names the tag."""
        self.assertEqual(
            self._header().find(".//h1").text_content().strip(), "antitrust"
        )

    def test_header_links_to_the_owners_tags(self) -> None:
        """The creator's name links to their list of tags."""
        self.assertEqual(
            [a.get("href") for a in self._header().iter("a")],
            [reverse("tag_list", args=[self.owner.username])],
        )

    def _notes(self) -> list[str]:
        """Returns the Markdown source of each notes section of the page."""
        page = fromstring(self.client.get(self.url).content.decode())
        return [
            source.text_content()
            for source in page.xpath(
                "//*[@id='tag-notes']//*[@x-ref='source']"
            )
        ]

    def test_description_is_shown_to_visitors_and_the_owner(self) -> None:
        """Everyone who can open the tag gets its description to render."""
        description = "# Why\n\nCases about *mergers*."
        UserTag.objects.filter(pk=self.tag.pk).update(description=description)
        for viewer in ("visitor", "owner"):
            with self.subTest(viewer=viewer):
                if viewer == "owner":
                    self.client.force_login(self.owner)
                self.assertEqual(self._notes(), [description])

    def test_no_notes_section_without_a_description(self) -> None:
        """A tag with an empty description has no notes section."""
        page = fromstring(self.client.get(self.url).content.decode())
        self.assertEqual(page.xpath("//*[@id='tag-notes']"), [])


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_page_owner_v2_waffle")
@override_flag("use_new_design", active=True)
class TagPageOwnerControlsV2Test(TestCase):
    """The controls the v2 page of a single tag gives to the tag's owner."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango", published=True)
        cls.url = reverse("view_tag", args=[cls.owner.username, "mango"])

    def _controls(self) -> list[HtmlElement]:
        """Returns the owner's controls block of the page's header, if any."""
        page = fromstring(self.client.get(self.url).content.decode())
        return page.xpath("//*[@id='tag-header']//*[@id='tag-controls']")

    def test_owner_gets_the_public_switch_in_the_tags_state(self) -> None:
        """The owner's switch saves to the tag and shows whether it is public."""
        self.client.force_login(self.owner)
        for published in (True, False):
            with self.subTest(published=published):
                UserTag.objects.filter(pk=self.tag.pk).update(
                    published=published
                )
                (controls,) = self._controls()
                (switch,) = controls.findall(".//input[@role='switch']")
                self.assertEqual(
                    (
                        switch.get("hx-patch"),
                        switch.get("checked") is not None,
                    ),
                    (
                        reverse("tag_htmx-detail", args=[self.tag.pk]),
                        published,
                    ),
                )

    def test_saved_switch_is_the_one_the_page_renders(self) -> None:
        """A save answers with the same switch the page shows for that state."""
        self.client.force_login(self.owner)
        for published in (True, False):
            with self.subTest(published=published):
                response = self.client.patch(
                    reverse("tag_htmx-detail", args=[self.tag.pk]),
                    f"published={str(published).lower()}",
                    content_type="application/x-www-form-urlencoded",
                )
                (answered,) = fragments_fromstring(response.content.decode())
                (controls,) = self._controls()
                (rendered,) = controls.findall(".//input[@role='switch']")
                self.assertEqual(dict(answered.attrib), dict(rendered.attrib))

    def test_owner_gets_a_delete_button_that_asks_first(self) -> None:
        """The owner's button deletes the tag after a confirmation."""
        self.client.force_login(self.owner)
        (controls,) = self._controls()
        (button,) = controls.findall(".//button[@hx-delete]")
        self.assertEqual(
            (
                button.get("hx-delete").partition("?")[0],
                "mango" in button.get("hx-confirm", ""),
            ),
            (reverse("tag_htmx-detail", args=[self.tag.pk]), True),
        )

    def test_delete_button_lands_on_the_owners_tags_list(self) -> None:
        """The button's request redirects to the tags list of any username."""
        for username in ("plain", "plus+sign"):
            with self.subTest(username=username):
                owner = UserFactory(username=username)
                UserTagFactory(user=owner, name="mango")
                self.client.force_login(owner)
                page = self.client.get(
                    reverse("view_tag", args=[username, "mango"])
                )
                (button,) = fromstring(page.content.decode()).xpath(
                    "//*[@id='tag-controls']//button[@hx-delete]"
                )
                response = self.client.delete(button.get("hx-delete"))
                self.assertEqual(
                    response.headers.get("HX-Redirect"),
                    reverse("tag_list", args=[username]),
                )

    def test_switch_is_named_by_its_visible_label(self) -> None:
        """The switch takes its name from the label the page shows."""
        self.client.force_login(self.owner)
        (controls,) = self._controls()
        (switch,) = controls.findall(".//input[@role='switch']")
        (label,) = controls.findall(f".//label[@for='{switch.get('id')}']")
        self.assertEqual(
            (label.text_content().strip(), switch.get("aria-label")),
            ("Publicly Available", None),
        )

    def test_only_the_owner_gets_controls(self) -> None:
        """Another user and a signed-out visitor get no controls."""
        self.assertEqual(self._controls(), [])
        self.client.force_login(UserFactory())
        self.assertEqual(self._controls(), [])


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_page_admin_v2_waffle")
@override_flag("use_new_design", active=True)
class TagPageAdminLinkV2Test(TestCase):
    """The link from the v2 page of a single tag to the tag's admin page."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango", published=True)
        cls.url = reverse("view_tag", args=[cls.owner.username, "mango"])

    def _admin_links(self) -> list[str]:
        """Returns the links of the page's content to the tag's admin page."""
        admin_url = reverse(
            "admin:favorites_usertag_change", args=[self.tag.pk]
        )
        page = fromstring(self.client.get(self.url).content.decode())
        return page.xpath(f"//main//a[@href='{admin_url}']/@href")

    def test_user_who_can_change_tags_gets_the_admin_link(self) -> None:
        """The `change_usertag` permission shows a link to the tag's admin page."""
        staff = UserFactory()
        staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="favorites", codename="change_usertag"
            )
        )
        self.client.force_login(staff)
        self.assertEqual(len(self._admin_links()), 1)

    def test_owner_without_the_permission_gets_no_admin_link(self) -> None:
        """Owning the tag does not show the admin link."""
        self.client.force_login(self.owner)
        self.assertEqual(self._admin_links(), [])


@override_settings(WAFFLE_CACHE_PREFIX="test_tag_page_dockets_v2_waffle")
@override_flag("use_new_design", active=True)
class TagPageDocketListV2Test(TestCase):
    """The docket list on the v2 page of a single tag."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a public tag without dockets."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mixed", published=True)
        cls.url = reverse("view_tag", args=[cls.owner.username, "mixed"])

    def _docket_list(self, **query: str) -> HtmlElement:
        """Returns the docket list region of the page for a query."""
        response = self.client.get(self.url, query)
        return fromstring(response.content.decode()).get_element_by_id(
            "tag-dockets"
        )

    def test_each_docket_heading_links_to_its_page(self) -> None:
        """Every row is headed by a link to its docket, in filing order."""
        dockets = [
            DocketFactory(date_filed=date(year, 1, 1)) for year in (2021, 2020)
        ]
        self.tag.dockets.add(*dockets)
        self.assertEqual(
            [a.get("href") for a in self._docket_list().findall(".//h3/a")],
            [docket.get_absolute_url() for docket in reversed(dockets)],
        )

    def test_row_links_to_the_docket_at_its_source(self) -> None:
        """A docket from another source gets that source's link."""
        docket = DocketFactory(
            court=CourtFactory(id="scotus", jurisdiction="F"),
            docket_number="23-719",
        )
        self.tag.dockets.add(docket)
        self.assertIn(
            docket.scotus_docket_url,
            [a.get("href") for a in self._docket_list().iter("a")],
        )

    def test_markup_in_a_case_name_is_shown_as_text(self) -> None:
        """A case name holding markup is escaped in the docket's heading."""
        self.tag.dockets.add(DocketFactory(case_name="Roe <b>v.</b> Doe"))
        heading = self._docket_list().find(".//h3")
        self.assertIsNone(heading.find(".//b"))
        self.assertIn("<b>v.</b>", heading.text_content())

    def test_action_labels_cut_a_long_case_name(self) -> None:
        """An action names its docket by the first words of a long case name."""
        words = "One Two Three Four Five Six Seven Eight Nine Ten"
        self.tag.dockets.add(
            DocketFactory(
                case_name=words,
                court=CourtFactory(id="scotus", jurisdiction="F"),
                docket_number="23-719",
            )
        )
        labels = [
            a.get("aria-label")
            for a in self._docket_list().iterfind(".//a[@aria-label]")
        ]
        self.assertEqual(
            labels,
            ["View One Two Three Four Five Six Seven Eight … in SCOTUS"],
        )

    def test_docket_with_entries_can_be_searched_from_its_row(self) -> None:
        """A docket that has entries offers a search scoped to it."""
        docket = DocketFactory()
        DocketEntryFactory(docket=docket)
        self.tag.dockets.add(docket)
        self.assertIn(
            f"/?type=r&q=docket_id%3A{docket.pk}",
            [
                a.get("href")
                for a in self._docket_list().iterfind(".//a[@aria-label]")
            ],
        )

    def test_each_fact_of_a_row_is_a_term_with_its_details(self) -> None:
        """A row's court, dates and entry count each pair a term with a value."""
        docket = DocketFactory(date_filed=date(2020, 1, 7))
        DocketEntryFactory(docket=docket)
        self.tag.dockets.add(docket)
        facts = {
            item.findtext("dt").strip(): " ".join(
                item.find("dd").text_content().split()
            )
            for item in self._docket_list().findall(".//li/dl/div")
        }
        expected = {
            "Court": str(docket.court),
            "Filed:": "Jan. 7, 2020",
            "Entries": "1 entry",
        }
        self.assertEqual(
            {term: facts.get(term) for term in expected}, expected
        )

    def test_recap_row_shows_its_entry_count(self) -> None:
        """A RECAP docket's row says how many entries it has."""
        docket = DocketFactory()
        DocketEntryFactory.create_batch(3, docket=docket)
        self.tag.dockets.add(docket)
        self.assertIn("3 entries", self._docket_list().text_content())

    def test_other_sources_rows_show_no_entry_count(self) -> None:
        """A docket whose entries are not RECAP's shows no count."""
        docket = DocketFactory(
            court=CourtFactory(
                id="scotus", jurisdiction="F", full_name="Supreme Court"
            ),
            case_name="Roe v. Doe",
            docket_number="23-719",
        )
        self.tag.dockets.add(docket)
        self.assertNotIn("entr", self._docket_list().text_content())

    def test_docket_without_source_page_gets_no_actions(self) -> None:
        """A row with nothing to offer has no action buttons."""
        docket = DocketFactory(
            court=CourtFactory(id="scotus", jurisdiction="F"),
            docket_number="23-719",
        )
        self.tag.dockets.add(docket)
        self.assertEqual(
            len(self._docket_list().findall(".//li//a[@aria-label]")), 1
        )
        Docket.objects.filter(pk=docket.pk).update(docket_number="")
        self.assertEqual(
            self._docket_list().findall(".//li//a[@aria-label]"), []
        )

    def test_tag_without_dockets_shows_the_empty_state(self) -> None:
        """An empty tag says so in place of the list."""
        docket_list = self._docket_list()
        self.assertEqual(docket_list.findall(".//li"), [])
        self.assertEqual(
            len(docket_list.xpath('.//*[@id="tag-dockets-empty"]')), 1
        )

    def test_first_page_links_to_the_next_one(self) -> None:
        """With more dockets than fit on a page, the list links to page two."""
        self.tag.dockets.add(*DocketFactory.create_batch(51))
        next_links = [
            a for a in self._docket_list().iter("a") if a.get("rel") == "next"
        ]
        self.assertEqual(len(next_links), 1)

    def test_queries_do_not_grow_with_dockets(self) -> None:
        """A page of several dockets costs the same queries as one docket."""
        self.tag.dockets.add(DocketFactory())
        # The first request also fills caches, such as the waffle flags.
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as one_docket:
            self.client.get(self.url)
        self.tag.dockets.add(*DocketFactory.create_batch(5))
        with CaptureQueriesContext(connection) as six_dockets:
            self.client.get(self.url)
        self.assertEqual(len(six_dockets), len(one_docket))


class TagPublicToggleTest(TestCase):
    """The htmx endpoint behind the Public switch of the tag list."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner with one private tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango", published=False)
        cls.url = reverse("tag_htmx-detail", args=[cls.tag.pk])

    def _is_published(self) -> bool:
        """Returns the tag's stored public state."""
        return UserTag.objects.get(pk=self.tag.pk).published

    def _send_switch(self, on: bool) -> HttpResponse:
        """Sends the switch the way htmx does: the state it was moved to."""
        return self.client.patch(
            self.url,
            f"published={str(on).lower()}",
            content_type="application/x-www-form-urlencoded",
        )

    def test_tag_takes_the_state_the_switch_was_sent_in(self) -> None:
        """A switch sent on makes the tag public, however often it is sent."""
        self.client.force_login(self.owner)
        for on in (True, True, False):
            with self.subTest(on=on):
                self._send_switch(on)
                self.assertIs(self._is_published(), on)

    def test_saving_the_switch_keeps_other_changes_to_the_tag(self) -> None:
        """A change made to the tag while the switch is saving is not undone."""

        def tag_then_edited_elsewhere(
            *args: object, **kwargs: object
        ) -> UserTag:
            """Returns the tag as loaded, then changes its stored description."""
            tag = UserTag.objects.get(pk=self.tag.pk)
            UserTag.objects.filter(pk=tag.pk).update(description="Edited")
            return tag

        self.client.force_login(self.owner)
        with patch.object(
            UserTagHtmxViewSet,
            "get_object",
            side_effect=tag_then_edited_elsewhere,
        ):
            self._send_switch(True)
        tag = UserTag.objects.get(pk=self.tag.pk)
        self.assertEqual((tag.published, tag.description), (True, "Edited"))

    def test_response_is_the_switch_in_its_saved_state(self) -> None:
        """The response is the tag's switch, on once the tag is public."""
        self.client.force_login(self.owner)
        response = self._send_switch(True)
        (switch,) = fragments_fromstring(response.content.decode())
        self.assertEqual(
            (switch.get("role"), switch.get("checked") is not None),
            ("switch", True),
        )

    def test_request_must_change_exactly_one_editable_field(self) -> None:
        """A request naming no field, several, or one it can't edit is refused."""
        self.client.force_login(self.owner)
        bodies = {
            "no field": "",
            "field that is not editable": "name=kiwi",
            "two fields": "published=true&name=kiwi",
            "value that is not a state": "published=maybe",
        }
        for case, body in bodies.items():
            with self.subTest(case=case):
                response = self.client.patch(
                    self.url,
                    body,
                    content_type="application/x-www-form-urlencoded",
                )
                self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
                tag = UserTag.objects.get(pk=self.tag.pk)
                self.assertEqual((tag.published, tag.name), (False, "mango"))

    def test_another_users_tag_is_refused(self) -> None:
        """Someone else's tag keeps its state, whether or not they can see it."""
        self.client.force_login(UserFactory())
        for published, status in (
            (False, HTTPStatus.NOT_FOUND),
            (True, HTTPStatus.FORBIDDEN),
        ):
            with self.subTest(published=published):
                UserTag.objects.filter(pk=self.tag.pk).update(
                    published=published
                )
                response = self._send_switch(not published)
                self.assertEqual(response.status_code, status)
                self.assertIs(self._is_published(), published)

    def test_signed_out_request_is_refused_without_a_redirect(self) -> None:
        """A signed-out request answers 403 and leaves the tag as it was."""
        response = self._send_switch(True)
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assertIs(self._is_published(), False)


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            # Unique LOCATION so this cache is its own LocMemCache instance,
            # not shared with the default unnamed one.
            "LOCATION": "tag-endpoint-throttle-test",
        },
    },
)
class TagEndpointThrottleTest(TestCase):
    """The rate limit on the htmx endpoints behind the tag list's controls.

    The cache override keeps the request count away from the Redis that
    parallel test workers share.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner with one private tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango", published=False)

    def setUp(self) -> None:
        """Empties the request count and signs the owner in."""
        cache.clear()
        self.client.force_login(self.owner)

    def test_requests_over_the_tags_rate_are_refused(self) -> None:
        """Once the API's rate for tags is used up, both controls answer 429."""
        url = reverse("tag_htmx-detail", args=[self.tag.pk])
        form = "application/x-www-form-urlencoded"
        with patch.object(TagRateThrottle, "rate", "1/hour", create=True):
            self.client.patch(url, "published=true", content_type=form)
            refused = [
                self.client.delete(url),
                self.client.patch(url, "", content_type=form),
            ]
        self.assertEqual(
            [response.status_code for response in refused],
            [HTTPStatus.TOO_MANY_REQUESTS] * 2,
        )
        self.assertIs(UserTag.objects.get(pk=self.tag.pk).published, True)


class TagDeleteTest(TestCase):
    """The htmx endpoint behind the delete button of the tag list."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner with one tag."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango")
        cls.url = reverse("tag_htmx-detail", args=[cls.tag.pk])

    def _tag_exists(self) -> bool:
        """Returns whether the tag is still stored."""
        return UserTag.objects.filter(pk=self.tag.pk).exists()

    def test_owner_deletes_the_tag(self) -> None:
        """The owner's request removes the tag."""
        self.client.force_login(self.owner)
        self.client.delete(self.url)
        self.assertFalse(self._tag_exists())

    def test_response_tells_htmx_to_reload_the_page(self) -> None:
        """A delete answers with the header that makes htmx reload."""
        self.client.force_login(self.owner)
        response = self.client.delete(self.url)
        self.assertEqual(response.headers.get("HX-Refresh"), "true")

    def _navigation_after_delete(
        self, tag: UserTag, next_url: str
    ) -> tuple[str | None, str | None]:
        """Delete `tag` with `next_url`; return (HX-Redirect, HX-Refresh)."""
        self.client.force_login(self.owner)
        url = reverse("tag_htmx-detail", args=[tag.pk])
        response = self.client.delete(f"{url}?{urlencode({'next': next_url})}")
        return (
            response.headers.get("HX-Redirect"),
            response.headers.get("HX-Refresh"),
        )

    def test_delete_goes_to_the_page_named_in_next(self) -> None:
        """A same-site `next` is answered with a redirect to it."""
        tags_list = reverse("tag_list", args=[self.owner.username])
        self.assertEqual(
            self._navigation_after_delete(self.tag, tags_list),
            (tags_list, None),
        )

    def test_delete_reloads_when_next_is_not_on_this_site(self) -> None:
        """An off-site or script `next` is answered with the reload."""
        for name, next_url in (
            ("absolute", "https://example.com/"),
            ("scheme-relative", "//example.com/"),
            ("script", "javascript:alert(1)"),
        ):
            with self.subTest(next_url=next_url):
                tag = UserTagFactory(user=self.owner, name=name)
                self.assertEqual(
                    self._navigation_after_delete(tag, next_url),
                    (None, "true"),
                )

    def test_only_the_owner_can_delete(self) -> None:
        """Anyone but the owner is refused and the tag stays."""
        other = UserFactory()
        for requester, published, status in (
            ("another user", False, HTTPStatus.NOT_FOUND),
            ("another user", True, HTTPStatus.FORBIDDEN),
            ("signed out", True, HTTPStatus.FORBIDDEN),
        ):
            with self.subTest(requester=requester, published=published):
                UserTag.objects.filter(pk=self.tag.pk).update(
                    published=published
                )
                self.client.logout()
                if requester == "another user":
                    self.client.force_login(other)
                response = self.client.delete(self.url)
                self.assertEqual(response.status_code, status)
                self.assertTrue(self._tag_exists())


class DocketUntagTest(TestCase):
    """The htmx endpoint behind the untag button of a tag's docket list."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates an owner whose tag holds one docket."""
        cls.owner = UserFactory()
        cls.tag = UserTagFactory(user=cls.owner, name="mango", published=True)
        cls.docket = DocketFactory()
        cls.link = DocketTag.objects.create(tag=cls.tag, docket=cls.docket)
        cls.url = reverse("docket_tag_htmx-detail", args=[cls.link.pk])

    def _is_tagged(self) -> bool:
        """Returns whether the docket still has the tag."""
        return self.tag.dockets.filter(pk=self.docket.pk).exists()

    def test_owner_untags_the_docket(self) -> None:
        """The owner's request removes the tag from the docket only."""
        self.client.force_login(self.owner)
        self.client.delete(self.url)
        self.assertEqual(
            (
                self._is_tagged(),
                UserTag.objects.filter(pk=self.tag.pk).exists(),
                Docket.objects.filter(pk=self.docket.pk).exists(),
            ),
            (False, True, True),
        )

    def test_response_tells_htmx_to_reload_the_page(self) -> None:
        """An untag answers with the header that makes htmx reload."""
        self.client.force_login(self.owner)
        response = self.client.delete(self.url)
        self.assertEqual(response.headers.get("HX-Refresh"), "true")

    def test_only_the_owner_can_untag(self) -> None:
        """Anyone but the owner is refused, even on a public tag."""
        other = UserFactory()
        for requester in ("another user", "signed out"):
            with self.subTest(requester=requester):
                self.client.logout()
                if requester == "another user":
                    self.client.force_login(other)
                response = self.client.delete(self.url)
                self.assertEqual(
                    (response.status_code, self._is_tagged()),
                    (HTTPStatus.FORBIDDEN, True),
                )


class TagHtmxEndpointTest(TestCase):
    """How the htmx endpoint for tags differs from the tags API."""

    @override_settings(BLOCK_NEW_V3_USERS=True)
    def test_requests_are_not_treated_as_v3_api_requests(self) -> None:
        """The block on new users of v3 of the API does not reach the page."""
        owner = UserFactory()
        tag = UserTagFactory(user=owner, name="mango", published=False)
        self.client.force_login(owner)
        with patch.object(V3APIPermission, "check_request", return_value=True):
            self.client.patch(
                reverse("tag_htmx-detail", args=[tag.pk]),
                "published=true",
                content_type="application/x-www-form-urlencoded",
            )
        self.assertIs(UserTag.objects.get(pk=tag.pk).published, True)

    def test_only_the_actions_the_pages_use_are_available(self) -> None:
        """Every other route and method of the tags API answers 405 here."""
        owner = UserFactory()
        self.client.force_login(owner)
        available = set()
        methods = ("get", "post", "put", "patch", "delete", "options")
        for route, method in product(htmx_router.urls, methods):
            tag = UserTagFactory(user=owner, name=f"{route.name}-{method}")
            link = DocketTag.objects.create(tag=tag, docket=DocketFactory())
            target = link if route.name.startswith("docket_tag") else tag
            args = [target.pk] if "pk" in str(route.pattern) else []
            response = getattr(self.client, method)(
                reverse(route.name, args=args)
            )
            if response.status_code != HTTPStatus.METHOD_NOT_ALLOWED:
                available.add((route.name, method))
        self.assertEqual(
            available,
            {
                ("tag_htmx-detail", "patch"),
                ("tag_htmx-detail", "delete"),
                ("docket_tag_htmx-detail", "delete"),
            },
        )


class APITests(APITestCase):
    """Check that tags are created correctly and blocked correctly via APIs."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.docket_1 = DocketFactory(id=1)
        cls.docket_2 = DocketFactory(id=2)
        cls.pandora = UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
        )
        cls.unconfirmed = UserProfileWithParentsFactory.create(
            user__username="unconfirmed_email",
            user__password=make_password("password"),
            email_confirmed=False,
        )

    def setUp(self) -> None:
        super().setUp()
        self.tag_path = reverse("UserTag-list", kwargs={"version": "v3"})
        self.docket_path = reverse("DocketTag-list", kwargs={"version": "v3"})
        self.client = make_client(self.pandora.user.pk)
        self.client2 = make_client(self.unconfirmed.user.pk)

    def tearDown(self):
        UserTag.objects.all().delete()
        DocketTag.objects.all().delete()
        super().tearDown()

    async def make_a_good_tag(self, client, tag_name="taggy-tag"):
        data = {
            "name": tag_name,
        }
        return await client.post(self.tag_path, data, format="json")

    async def tag_a_docket(self, client, docket_id, tag_id):
        data = {
            "docket": docket_id,
            "tag": tag_id,
        }
        return await client.post(self.docket_path, data, format="json")

    async def test_make_a_tag(self) -> None:
        # Make a simple tag
        response = await self.make_a_good_tag(self.client)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

        # Link it to the docket
        tag_id = response.json()["id"]
        docket_to_tag_id = self.docket_1.pk
        response = await self.tag_a_docket(
            self.client, docket_to_tag_id, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

        # And does everything make sense?
        tag = await UserTag.objects.aget(pk=tag_id)
        tagged_dockets = await tag.dockets.all().afirst()
        self.assertEqual(tagged_dockets.id, docket_to_tag_id)

    async def test_failing_slug(self) -> None:
        data = {
            "name": "tag with space",
        }
        response = await self.client.post(self.tag_path, data, format="json")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    async def test_rename_tag_via_put(self) -> None:
        response = await self.make_a_good_tag(self.client)
        response_data = response.json()
        tag_id = response_data["id"]
        old_name = response_data["name"]
        new_name = "super-taggy-tag"

        # Check name before PUT
        tag = await UserTag.objects.aget(pk=tag_id)
        self.assertEqual(tag.name, old_name)

        # Check name after the PUT
        put_path = reverse(
            "UserTag-detail", kwargs={"version": "v3", "pk": tag_id}
        )
        response = await self.client.put(
            put_path, {"name": new_name}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        await tag.arefresh_from_db()
        self.assertEqual(tag.name, new_name)

    async def test_cannot_modify_or_delete_someone_elses_tag(self) -> None:
        """Can another user deface, delete, or hijack ownership of a tag they don't own (GHSA-4587-9786-r6vp)?"""
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]
        detail_path = reverse(
            "UserTag-detail", kwargs={"version": "v4", "pk": tag_id}
        )

        # Not published yet, so self.client2 can't even see it, let alone
        # write to it.
        response = await self.client2.patch(
            detail_path, {"name": "defaced"}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

        # Publishing makes a tag visible, not writable, to other users.
        await UserTag.objects.filter(pk=tag_id).aupdate(published=True)

        for method, data in (
            ("patch", {"name": "defaced"}),
            ("put", {"name": "hijacked"}),
        ):
            response = await getattr(self.client2, method)(
                detail_path, data, format="json"
            )
            self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

        response = await self.client2.delete(detail_path)
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

        # The tag is untouched: not renamed, not deleted, and ownership
        # was not reassigned to self.client2's user.
        tag = await UserTag.objects.aget(pk=tag_id)
        self.assertEqual(tag.name, "foo")
        self.assertEqual(tag.user_id, self.pandora.user.pk)

    async def test_list_users_tags(self) -> None:
        """Cam we get a user's tags (and not other users tags)?"""
        # make some tags for some users
        await self.make_a_good_tag(self.client, tag_name="foo")
        await self.make_a_good_tag(self.client, tag_name="foo2")
        # This tag should not show up in self.client's results
        await self.make_a_good_tag(self.client2, tag_name="foo2")

        # All tags for the user
        response = await self.client.get(self.tag_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 2)

        # Prefix query
        response = await self.client.get(
            self.tag_path, {"name__startswith": "foo"}
        )
        self.assertEqual(response.json()["count"], 2)
        response = await self.client.get(
            self.tag_path, {"name__startswith": "foo2"}
        )
        self.assertEqual(response.json()["count"], 1)

    async def test_can_users_only_see_own_tags_or_public_ones(self) -> None:
        # Use two users to create two tags
        await self.make_a_good_tag(self.client, tag_name="foo")
        await self.make_a_good_tag(self.client2, tag_name="foo2")

        # The user should only be able to see one so far (their own)
        response = await self.client.get(self.tag_path)
        self.assertEqual(response.json()["count"], 1)

        # But then the second user names theirs public
        await UserTag.objects.filter(name="foo2").aupdate(published=True)

        # And now self.client can see two tags
        response = await self.client.get(self.tag_path)
        self.assertEqual(response.json()["count"], 2)

        # And if they want to, they can just show their own
        response = await self.client.get(
            self.tag_path, {"user": self.pandora.user.pk}
        )
        self.assertEqual(response.json()["count"], 1)

    async def test_use_a_tag_thats_not_yours(self) -> None:
        # self.client makes a tag. self.client2 tries to use it
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]
        docket_to_tag_id = self.docket_1.pk
        response = await self.tag_a_docket(
            self.client, docket_to_tag_id, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

        response = await self.tag_a_docket(
            self.client2, docket_to_tag_id, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        # Same as above, but with a public tag
        await UserTag.objects.filter(pk=tag_id).aupdate(published=True)
        response = await self.tag_a_docket(
            self.client2, docket_to_tag_id, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    async def test_cannot_attach_a_different_docket_to_someone_elses_tag(
        self,
    ) -> None:
        """Can a user attach a *new* docket to a tag they don't own?

        Unlike the two cases above, this uses a (docket, tag) pair that's
        never been used before, so a 400 here can only come from ownership
        enforcement, not DocketTag's `unique_together` constraint
        (GHSA-cvh7-rv7v-wx2j-class).
        """
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]

        # A different user, tagging a docket that this tag has never seen.
        response = await self.tag_a_docket(
            self.client2, self.docket_2.pk, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertFalse(
            await DocketTag.objects.filter(
                docket_id=self.docket_2.pk, tag_id=tag_id
            ).aexists()
        )

        # Same, but with a public tag -- publishing a tag makes it visible,
        # not writable, to other users.
        await UserTag.objects.filter(pk=tag_id).aupdate(published=True)
        response = await self.tag_a_docket(
            self.client2, self.docket_2.pk, tag_id
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertFalse(
            await DocketTag.objects.filter(
                docket_id=self.docket_2.pk, tag_id=tag_id
            ).aexists()
        )

    async def test_can_filter_tag_associations_using_docket_id(self) -> None:
        """Test filter for the docket field in the docket-tags endpoint."""
        # create a tag and use it for docket #1 and #2
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]
        response = await self.tag_a_docket(
            self.client, self.docket_1.pk, tag_id
        )
        response = await self.tag_a_docket(
            self.client, self.docket_2.pk, tag_id
        )

        # create another tag for docket #2
        response = await self.make_a_good_tag(self.client, tag_name="foo-2")
        tag_id = response.json()["id"]
        response = await self.tag_a_docket(
            self.client, self.docket_2.pk, tag_id
        )

        # filter the associations using the docket id
        response = await self.client.get(
            self.docket_path, {"docket": self.docket_1.pk}
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 1)

        response = await self.client.get(
            self.docket_path, {"docket": self.docket_2.pk}
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 2)

    async def test_can_filter_tag_associations_using_user_id(self) -> None:
        """Test filter for the docket field in the docket-tags endpoint."""
        # create a two tags using client 1 and use them in docket #1
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]
        response = await self.tag_a_docket(
            self.client, self.docket_1.pk, tag_id
        )
        response = await self.make_a_good_tag(self.client, tag_name="foo-c1")
        tag_id = response.json()["id"]
        response = await self.tag_a_docket(
            self.client, self.docket_1.pk, tag_id
        )

        await UserTag.objects.filter(name="foo").aupdate(published=True)

        # create another tag using client 2 and use it in docket #1
        response = await self.make_a_good_tag(self.client2, tag_name="foo-c2")
        tag_id = response.json()["id"]
        response = await self.tag_a_docket(
            self.client2, self.docket_1.pk, tag_id
        )

        await UserTag.objects.filter(name="foo-c2").aupdate(published=True)

        # query the associations(own + public) for docket #1 using client 1
        response = await self.client.get(
            self.docket_path, {"docket": self.docket_1.pk}
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 3)

        # query the associations(own + public) for docket #1 using client 2
        response = await self.client2.get(
            self.docket_path, {"docket": self.docket_1.pk}
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 2)

        # filter association using user id
        response = await self.client.get(
            self.docket_path, {"docket": 1, "tag__user": self.pandora.user.pk}
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 2)

        response = await self.client2.get(
            self.docket_path,
            {"docket": 1, "tag__user": self.unconfirmed.user.pk},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 1)

    async def test_can_only_see_your_tag_associations(self) -> None:
        # Make a tag, and tag a docket with it
        response = await self.make_a_good_tag(self.client, tag_name="foo")
        tag_id = response.json()["id"]
        docket_to_tag_id = self.docket_1.pk
        await self.tag_a_docket(self.client, docket_to_tag_id, tag_id)

        # Check that client2 can't see that association
        response = await self.client2.get(self.docket_path)
        self.assertEqual(response.json()["count"], 0)

        # But self.client *can*.
        response = await self.client.get(self.docket_path)
        self.assertEqual(response.json()["count"], 1)

        # Making it a public tag changes things. Now client2 can see it.
        await UserTag.objects.filter(pk=tag_id).aupdate(published=True)
        response = await self.client2.get(self.docket_path)
        self.assertEqual(response.json()["count"], 1)


@patch("cl.favorites.signals.check_prayer_pacer.delay", new=MagicMock)
class RECAPPrayAndPay(SimpleUserDataMixin, PrayAndPayTestCase):
    @override_settings(ALLOWED_PRAYER_COUNT=2)
    async def test_prayer_eligible(self) -> None:
        """Does the prayer_eligible method work properly?"""
        # Create a membership for one of the users
        await sync_to_async(NeonMembership.objects.create)(
            level=NeonMembershipLevel.LEGACY,
            user=self.user_2,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )
        current_time = now()
        with time_machine.travel(current_time, tick=False):
            # No user prayers in the last 24 hours yet for this user.
            user_is_eligible, _ = await prayer_eligible(self.user)
            self.assertTrue(user_is_eligible)

            # Add prays for this user.
            await sync_to_async(PrayerFactory)(
                user=self.user, recap_document=self.rd_1
            )
            await sync_to_async(PrayerFactory)(
                user=self.user_2, recap_document=self.rd_1
            )

            user_prays = Prayer.objects.filter(user=self.user)
            self.assertEqual(await user_prays.acount(), 1)
            user_is_eligible, _ = await prayer_eligible(self.user)
            self.assertTrue(user_is_eligible)

            await sync_to_async(PrayerFactory)(
                user=self.user, recap_document=self.rd_2
            )
            await sync_to_async(PrayerFactory)(
                user=self.user_2, recap_document=self.rd_2
            )
            self.assertEqual(await user_prays.acount(), 2)

            # After two prays (ALLOWED_PRAYER_COUNT) in the last 24 hours.
            # The user is no longer eligible to create more prays
            user_is_eligible, _ = await prayer_eligible(self.user)
            self.assertFalse(user_is_eligible)

            # Verify that a membership grants triple the prayer allowance
            user_is_eligible, remaining_prayers = await prayer_eligible(
                self.user_2
            )
            self.assertTrue(user_is_eligible)
            self.assertEqual(remaining_prayers, 4)

        with time_machine.travel(
            current_time + timedelta(hours=25), tick=False
        ):
            # After more than 24 hours the user is eligible to create more prays.
            await sync_to_async(PrayerFactory)(
                user=self.user, recap_document=self.rd_3
            )
            self.assertEqual(await user_prays.acount(), 3)
            user_is_eligible, _ = await prayer_eligible(self.user)
            self.assertTrue(user_is_eligible)

    async def test_create_prayer(self) -> None:
        """Does the create_prayer method work properly?"""
        # Prayer is not created if the document is already available.
        prayer_created = await create_prayer(self.user, self.rd_1)
        self.assertEqual(prayer_created, None)

        # Prayer is created if the user eligible and RD is not available.
        prayer_created = await create_prayer(self.user, self.rd_2)
        self.assertTrue(prayer_created)

        # Ensure that a user cannot "pray" for the same document more than once
        same_prayer_created = await create_prayer(self.user, self.rd_2)
        self.assertIsNone(same_prayer_created)

    async def test_delete_prayer(self) -> None:
        """Does the delete_prayer method work properly?"""
        # Prayer is added, then deleted successfully
        await create_prayer(self.user, self.rd_2)
        prayer_deleted = await delete_prayer(self.user, self.rd_2)
        self.assertTrue(prayer_deleted)

        # Prayer is created, then document is made available to check that a user can't delete a prayer that has been granted
        await create_prayer(self.user, self.rd_6)
        self.rd_6.is_available = True
        await sync_to_async(self.rd_6.save)()
        prayer_deleted = await delete_prayer(self.user, self.rd_6)
        self.assertFalse(prayer_deleted)

        # Ensure that a user cannot delete the same prayer twice
        await create_prayer(self.user, self.rd_2)
        prayer_deleted = await delete_prayer(self.user, self.rd_2)
        prayer_deleted = await delete_prayer(self.user, self.rd_2)
        self.assertFalse(prayer_deleted)

    async def test_get_top_prayers_by_number(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Test top documents based on prayers count.
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)
        await create_prayer(self.user_3, self.rd_2)

        await create_prayer(self.user, self.rd_4)
        await create_prayer(self.user_3, self.rd_4)

        await create_prayer(self.user_2, self.rd_3)

        prays = Prayer.objects.all()
        self.assertEqual(await prays.acount(), 6)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 3)
        expected_top_prayers = [self.rd_2.pk, self.rd_4.pk, self.rd_3.pk]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]
        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on prayers count.",
        )

    async def test_get_top_prayers_by_views(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Test top documents based on docket views.
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_2.docket_entry.docket_id}:view", value=4
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_3.docket_entry.docket_id}:view", value=12
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_4.docket_entry.docket_id}:view", value=6
        )

        await create_prayer(self.user, self.rd_4)
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_3)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 3)
        expected_top_prayers = [self.rd_3.pk, self.rd_4.pk, self.rd_2.pk]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]

        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on docket view count.",
        )

    async def test_get_top_prayers_by_number_and_views(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Create prayers with different counts and views
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_2.docket_entry.docket_id}:view", value=4
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_3.docket_entry.docket_id}:view", value=1
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_4.docket_entry.docket_id}:view", value=6
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_5.docket_entry.docket_id}:view", value=8
        )

        await create_prayer(self.user, self.rd_5)
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)
        await create_prayer(self.user, self.rd_3)
        await create_prayer(self.user_2, self.rd_3)
        await create_prayer(self.user_3, self.rd_3)
        await create_prayer(self.user, self.rd_4)
        await create_prayer(self.user_2, self.rd_4)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 4)

        expected_top_prayers = [
            self.rd_3.pk,
            self.rd_4.pk,
            self.rd_2.pk,
            self.rd_5.pk,
        ]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]

        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on combined prayer count and docket view count.",
        )

    async def test_get_top_prayers_by_availability(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Test top documents based on document unavailability.
        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_2,
        )

        await create_prayer(self.user, self.rd_3)
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 2)
        expected_top_prayers = [self.rd_3.pk, self.rd_2.pk]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]

        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on document availability.",
        )

    async def test_get_top_prayers_by_availability_last_checked(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Test top documents based on when document availability was last checked.
        d_2 = date(2024, 4, 15)
        dt_2 = datetime.combine(d_2, datetime.min.time())

        d_3 = date(2024, 3, 15)
        dt_3 = datetime.combine(d_3, datetime.min.time())

        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_2, last_checked=dt_2
        )

        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_3, last_checked=dt_3
        )

        await create_prayer(self.user, self.rd_3)
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 2)
        expected_top_prayers = [self.rd_3.pk, self.rd_2.pk]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]

        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on when document availability was last checked.",
        )

    async def test_get_top_prayers_by_all(self) -> None:
        """Does the get_top_prayers method work properly?"""
        # Test top documents based on all factors.
        d_2 = date(2024, 4, 15)
        dt_2 = datetime.combine(d_2, datetime.min.time())

        d_3 = date(2024, 3, 15)
        dt_3 = datetime.combine(d_3, datetime.min.time())

        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_2, last_checked=dt_2
        )

        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_3, last_checked=dt_3
        )

        await sync_to_async(PrayerAvailability.objects.create)(
            recap_document=self.rd_4, last_checked=dt_3
        )

        await GenericCount.objects.acreate(
            label=f"d.{self.rd_2.docket_entry.docket_id}:view", value=4
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_3.docket_entry.docket_id}:view", value=1
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_4.docket_entry.docket_id}:view", value=6
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_5.docket_entry.docket_id}:view", value=8
        )
        await GenericCount.objects.acreate(
            label=f"d.{self.rd_6.docket_entry.docket_id}:view", value=15
        )

        await create_prayer(self.user, self.rd_3)
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user, self.rd_4)
        await create_prayer(self.user, self.rd_6)
        await create_prayer(self.user_2, self.rd_2)
        await create_prayer(self.user_2, self.rd_5)
        await create_prayer(self.user_2, self.rd_4)
        await create_prayer(self.user_2, self.rd_6)

        top_prayers = await get_top_prayers()
        self.assertEqual(await top_prayers.acount(), 5)
        expected_top_prayers = [
            self.rd_6.pk,
            self.rd_5.pk,
            self.rd_4.pk,
            self.rd_3.pk,
            self.rd_2.pk,
        ]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]

        self.assertEqual(
            actual_top_prayers,
            expected_top_prayers,
            msg="Wrong top_prayers based on all factors.",
        )

    async def test_get_user_prayers(self) -> None:
        """Does the get_user_prayer method work properly?"""
        # Create prayers for user and user_2 to establish test data.
        prayer_rd_2 = await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)
        await create_prayer(self.user, self.rd_3)

        user_prayers = await get_user_prayers(user=self.user)
        user_2_prayers = await get_user_prayers(user=self.user_2)

        # Verify the correct number of prayers are returned for each user
        self.assertEqual(
            await user_prayers.acount(), 2, "User 1 should have 2 prayers."
        )
        self.assertEqual(
            await user_2_prayers.acount(), 1, "User 2 should have 1 prayer."
        )

        # Update the status of one of user's prayers to 'GRANTED'.
        prayer_rd_2.status = Prayer.GRANTED
        await prayer_rd_2.asave()

        # Verify only the 'GRANTED' prayer is returned.
        user_granted_prayers = await get_user_prayers(
            user=self.user, status=Prayer.GRANTED
        )
        self.assertEqual(await user_granted_prayers.acount(), 1)

    async def test_get_user_prayer_history(self) -> None:
        """Does the get_user_prayer_history method work properly?"""
        # # Prayers for user_2
        # await create_prayer(self.user_2, self.rd_4)

        # Prayers for user
        await create_prayer(self.user, self.rd_2)
        prayer_rd3 = await create_prayer(self.user, self.rd_3)
        prayer_rd5 = await create_prayer(self.user, self.rd_5)

        # Verify that the initial prayer count and total cost are 0.
        user_history = await get_user_prayer_history(self.user)
        self.assertEqual(user_history.prayer_count, 0)
        self.assertEqual(user_history.total_cost, "0.00")

        # Update `rd_3`'s page count and set `prayer_rd3`'s status to `GRANTED`
        self.rd_3.page_count = 2
        await self.rd_3.asave()

        prayer_rd3.status = Prayer.GRANTED
        await prayer_rd3.asave()

        # Clear cache for this specific user
        await cache.adelete(f"prayer-stats-{self.user}")

        # Verify that the count is 1 and total cost is 0.20.
        user_history = await get_user_prayer_history(self.user)
        self.assertEqual(user_history.prayer_count, 1)
        self.assertEqual(user_history.total_cost, "0.20")

        # Update `rd_5`'s page count and set `prayer_rd5`'s status to `GRANTED`
        self.rd_5.page_count = 40
        await self.rd_5.asave()

        prayer_rd5.status = Prayer.GRANTED
        await prayer_rd5.asave()

        # Clear cache for this specific user
        await cache.adelete(f"prayer-stats-{self.user}")

        # Verify that the count is 2 and the total cost is now 3.20.
        user_history = await get_user_prayer_history(self.user)
        self.assertEqual(user_history.prayer_count, 2)
        self.assertEqual(user_history.total_cost, "3.20")

    @patch("cl.favorites.utils.cache.aget")
    async def test_get_lifetime_prayer_stats(self, mock_cache_aget) -> None:
        """Does the get_lifetime_prayer_stats method work properly?"""
        mock_cache_aget.return_value = None

        # Update page counts for recap documents
        self.rd_2.page_count = 5
        await self.rd_2.asave()
        self.rd_3.page_count = 1
        await self.rd_3.asave()
        self.rd_4.page_count = 45
        await self.rd_4.asave()
        self.rd_5.page_count = 20
        await self.rd_5.asave()

        # Create prayer requests for the following user-document pairs:
        # - User: Recap Document 2, Recap Document 3, Recap Document 5
        # - User 2: Recap Document 2, Recap Document 3, Recap Document 4
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_2)
        await create_prayer(self.user, self.rd_3)
        await create_prayer(self.user_2, self.rd_3)
        await create_prayer(self.user_2, self.rd_4)
        await create_prayer(self.user, self.rd_5)

        # Verify expected values for waiting prayers:
        # - Total count of 6 prayers
        # - 4 distinct documents
        # - Total cost of $5.60 (sum of individual document costs)
        prayer_stats = await get_lifetime_prayer_stats(Prayer.WAITING)
        self.assertEqual(prayer_stats.prayer_count, 6)
        self.assertEqual(prayer_stats.total_cost, "5.60")
        self.assertEqual(prayer_stats.distinct_count, 4)
        self.assertEqual(prayer_stats.distinct_users, 2)

        # Verify that no prayers have been granted:
        # - Zero count of granted prayers
        # - Zero distinct documents
        # - Zero total cost
        prayer_stats = await get_lifetime_prayer_stats(Prayer.GRANTED)
        self.assertEqual(prayer_stats.prayer_count, 0)
        self.assertEqual(prayer_stats.total_cost, "0.00")
        self.assertEqual(prayer_stats.distinct_count, 0)
        self.assertEqual(prayer_stats.distinct_users, 0)

        # rd_2 is granted.
        self.rd_2.is_available = True
        await self.rd_2.asave()

        # Verify that granting `rd_2` reduces the number of waiting prayers:
        # - Total waiting prayers should decrease by 2 (as `rd_2` had 2 prayers)
        # - Distinct documents should decrease by 1
        # - Total cost should decrease to 5.10 (excluding `rd_2`'s cost)
        prayer_stats = await get_lifetime_prayer_stats(Prayer.WAITING)
        self.assertEqual(prayer_stats.prayer_count, 4)
        self.assertEqual(prayer_stats.total_cost, "5.10")
        self.assertEqual(prayer_stats.distinct_count, 3)
        self.assertEqual(prayer_stats.distinct_users, 2)

        # Verify that granting `rd_2` increases the number of granted prayers:
        # - Total granted prayers should increase by 2 (as `rd_2` had 2 prayers)
        # - Distinct documents should increase by 1
        # - Total cost should increase by 0.50 (the cost of granting `rd_2`)
        prayer_stats = await get_lifetime_prayer_stats(Prayer.GRANTED)
        self.assertEqual(prayer_stats.prayer_count, 2)
        self.assertEqual(prayer_stats.total_cost, "0.50")
        self.assertEqual(prayer_stats.distinct_count, 1)
        self.assertEqual(prayer_stats.distinct_users, 2)

        # rd_4 is granted.
        self.rd_4.is_available = True
        await self.rd_4.asave()

        # Verify that granting `rd_4` reduces the number of waiting prayers:
        # - Total waiting prayers should decrease by 3 (2 from `rd_2` and 1 from `rd_4`)
        # - Distinct documents should decrease by 2 (`rd_2` and `rd_4`)
        # - Total cost should decrease to 2.10 (excluding costs of `rd_2` and `rd_4`)
        prayer_stats = await get_lifetime_prayer_stats(Prayer.WAITING)
        self.assertEqual(prayer_stats.prayer_count, 3)
        self.assertEqual(prayer_stats.total_cost, "2.10")
        self.assertEqual(prayer_stats.distinct_count, 2)
        self.assertEqual(prayer_stats.distinct_users, 2)

        # Verify that granting `rd_4` increases the number of granted prayers:
        # - Total granted prayers should increase by 3 (2 from `rd_2` and 1 from `rd_4`)
        # - Distinct documents should increase by 1 (`rd_2` and `rd_4` are now granted)
        # - Total cost should increase by 3.50 (the combined cost of `rd_2` and `rd_4`)
        prayer_stats = await get_lifetime_prayer_stats(Prayer.GRANTED)
        self.assertEqual(prayer_stats.prayer_count, 3)
        self.assertEqual(prayer_stats.total_cost, "3.50")
        self.assertEqual(prayer_stats.distinct_count, 2)
        self.assertEqual(prayer_stats.distinct_users, 2)

        await cache.adelete(f"prayer-stats-{Prayer.WAITING}")
        await cache.adelete(f"prayer-stats-{Prayer.GRANTED}")

    async def test_prayers_integration(self) -> None:
        """Integration test for prayers."""
        rd_6 = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__entry_number=6,
            docket_entry__date_filed=date(2015, 8, 16),
            pacer_doc_id="98763427",
            document_number="1",
            is_available=False,
            page_count=10,
            description="Dismissing Case",
        )

        current_time = now()
        with time_machine.travel(current_time, tick=False):
            # Create prayers
            prayer_1 = await create_prayer(self.user, rd_6)
            await create_prayer(self.user_2, rd_6)
            await create_prayer(self.user, self.rd_4)

        # Assert number of Prayer in Waiting status.
        waiting_prays = Prayer.objects.filter(status=Prayer.WAITING)
        self.assertEqual(
            await waiting_prays.acount(),
            3,
            msg="Wrong number of waiting prayers",
        )

        # Confirm top prayers list is as expected.
        top_prayers = await get_top_prayers()
        self.assertEqual(
            await top_prayers.acount(), 2, msg="Wrong number of top prayers"
        )

        expected_top_prayers = [rd_6.pk, self.rd_4.pk]
        actual_top_prayers = [top_rd.pk async for top_rd in top_prayers]
        self.assertEqual(
            actual_top_prayers, expected_top_prayers, msg="Wrong top_prayers."
        )

        # Assert prayer_counts dict.
        prayers_counts_dict = await get_prayer_counts_in_bulk(
            [rd_6, self.rd_4]
        )
        self.assertEqual({rd_6.pk: 2, self.rd_4.pk: 1}, prayers_counts_dict)

        # Assert existing_prayers dict for user
        existing_prayers_dict = await get_existing_prayers_in_bulk(
            self.user, [rd_6, self.rd_4]
        )
        self.assertEqual(
            {rd_6.pk: True, self.rd_4.pk: True}, existing_prayers_dict
        )

        # Assert existing_prayers dict for user_2
        existing_prayers_dict = await get_existing_prayers_in_bulk(
            self.user_2, [rd_6, self.rd_4]
        )
        self.assertEqual({rd_6.pk: True}, existing_prayers_dict)

        # rd_6 is granted.
        rd_6.is_available = True
        await rd_6.asave()

        # Confirm Prayers related to rd_6 are now set to Granted status.
        self.assertEqual(
            await waiting_prays.acount(),
            1,
            msg="Wrong number of waiting prayers",
        )
        granted_prays = Prayer.objects.filter(status=Prayer.GRANTED)
        self.assertEqual(
            await granted_prays.acount(),
            2,
            msg="Wrong number of granted prayers",
        )

        # Assert that prayer granted email notifications are properly sent to users.
        self.assertEqual(
            len(mail.outbox), 2, msg="Wrong number of emails sent."
        )
        self.assertIn(
            "A document you requested is now on CourtListener",
            mail.outbox[0].subject,
        )

        email_text_content = mail.outbox[0].body
        html_content = None
        for content, content_type in mail.outbox[0].alternatives:
            if content_type == "text/html":
                html_content = content
                break

        self.assertIn(
            f"https://www.courtlistener.com{rd_6.get_absolute_url()}",
            email_text_content,
        )
        self.assertIn(
            f"You requested it on {template_date(make_naive(prayer_1.date_created), 'F j, Y')}",
            email_text_content,
        )
        self.assertIn(
            f"{len(actual_top_prayers)} people were waiting for it.",
            email_text_content,
        )
        self.assertIn(
            f"Somebody paid ${price(rd_6)}",
            email_text_content,
        )

        self.assertIn(
            f"https://www.courtlistener.com{rd_6.get_absolute_url()}",
            html_content,
        )
        self.assertIn(
            f"{len(actual_top_prayers)} people were waiting for it.",
            html_content,
        )
        self.assertIn(
            f"You requested it on {template_date(make_naive(prayer_1.date_created), 'F j, Y')}",
            html_content,
        )
        self.assertIn(
            f"Somebody paid ${price(rd_6)}",
            html_content,
        )
        email_recipients = {email.to[0] for email in mail.outbox}
        self.assertEqual(
            email_recipients, {self.user_2.email, self.user.email}
        )

        top_prayers = await get_top_prayers()
        self.assertEqual(
            await top_prayers.acount(), 1, msg="Wrong top_prayers."
        )
        self.assertEqual(
            await top_prayers.afirst(),
            self.rd_4,
            msg="The top prayer didn't match.",
        )

    async def test_granting_prayers_clears_availability_checks(self) -> None:
        """Tests that granting a prayer deletes prior PrayerAvailability records."""
        # Create a PrayerAvailability record to simulate a recent availability
        # check for this document 4.
        await PrayerAvailability.objects.acreate(recap_document=self.rd_4)
        self.rd_4.is_sealed = True
        await self.rd_4.asave()

        # Trigger the creation of a prayer for the same document.
        await create_prayer(self.user, self.rd_4)

        # Simulate the document becoming available (prayer granted).
        self.rd_4.is_available = True
        await self.rd_4.asave()

        # Verify that one prayer has been granted.
        granted_prays = Prayer.objects.filter(status=Prayer.GRANTED)
        self.assertEqual(
            await granted_prays.acount(),
            1,
            msg="Wrong number of granted prayers",
        )

        # Assert that no PrayerAvailability records remain for the now-available document.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=self.rd_4.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        await self.rd_4.arefresh_from_db()
        self.assertEqual(self.rd_4.is_sealed, False)

    async def test_prayers_page_nudges_non_members(self) -> None:
        """Non-members are offered a way to get more daily prayers."""
        await self.async_client.alogin(username="pandora", password="password")
        r = await self.async_client.get(
            reverse("user_prayers", args=["pandora"])
        )
        self.assertContains(r, "Members get more prayers each day.")
        self.assertContains(r, ">Join FLP</a>")

    async def test_prayers_page_does_not_nudge_members(self) -> None:
        """Members already have more prayers, so don't ask them to join."""
        user = await User.objects.aget(username="pandora")
        await sync_to_async(NeonMembershipFactory)(user=user)
        await self.async_client.alogin(username="pandora", password="password")
        r = await self.async_client.get(
            reverse("user_prayers", args=["pandora"])
        )
        self.assertNotContains(r, "Members get more prayers each day.")

    @override_settings(ALLOWED_PRAYER_COUNT=0)
    async def test_daily_limit_tooltip_mentions_membership(self) -> None:
        """Only people who could get more prayers are told that members do."""
        user = await User.objects.aget(username="pandora")
        await self.async_client.alogin(username="pandora", password="password")
        url = reverse("create_prayer", args=[self.rd_2.pk])

        r = await self.async_client.post(url, headers={"HX-Request": "true"})
        self.assertContains(r, "You have reached your daily prayer limit.")
        self.assertContains(r, "Join FLP to get higher limits.")

        await sync_to_async(NeonMembershipFactory)(user=user)
        r = await self.async_client.post(url, headers={"HX-Request": "true"})
        self.assertContains(r, "You have reached your daily prayer limit.")
        self.assertNotContains(r, "Join FLP to get higher limits.")

    # Sync on purpose: a method-level override_flag writes to the DB, which
    # raises SynchronousOnlyOperation inside an async test.
    @override_settings(WAFFLE_CACHE_PREFIX="test_pray_button_template_waffle")
    @override_flag("use_new_design", active=True)
    def test_pray_button_template(self) -> None:
        """Flagged users get the partial for the page they clicked Pray on.

        The design middleware picks the htmx partial by the X-CL-Design
        header that v2 pages send, not by the flag, so a flagged user on a
        page that is still legacy gets the legacy partial back.

        Each subtest uses its own document and starts it with another user's
        prayer, so the announced count has to move for the test to pass.
        """
        self.client.login(username="pandora", password="password")
        pandora = User.objects.get(username="pandora")
        legacy = "includes/pray_and_pay_htmx/pray_button.html"
        v2 = "v2_includes/pray_and_pay_htmx/pray_button.html"
        v2_headers = {"HX-Request": "true", "X-CL-Design": "v2"}

        with self.subTest("legacy page"):
            r = self.client.post(
                reverse("create_prayer", args=[self.rd_2.pk]),
                headers={"HX-Request": "true"},
            )
            self.assertTemplateUsed(r, legacy)
            self.assertTemplateNotUsed(r, v2)

        with self.subTest("v2 page, request added"):
            PrayerFactory(
                user=self.user, recap_document=self.rd_3, status=Prayer.WAITING
            )
            r = self.client.post(
                reverse("create_prayer", args=[self.rd_3.pk]),
                headers=v2_headers,
            )
            self.assertTemplateUsed(r, v2)
            self.assertTemplateNotUsed(r, legacy)
            self.assertTrue(
                Prayer.objects.filter(
                    user=pandora, recap_document=self.rd_3
                ).exists()
            )
            self.assertIn(
                "Your prayer for document 3 was added. 2 prayers so far.",
                text_of(r),
            )

        with self.subTest("v2 page, request removed"):
            PrayerFactory(
                user=self.user, recap_document=self.rd_4, status=Prayer.WAITING
            )
            PrayerFactory(
                user=pandora, recap_document=self.rd_4, status=Prayer.WAITING
            )
            r = self.client.post(
                reverse("delete_prayer", args=[self.rd_4.pk]),
                headers=v2_headers,
            )
            self.assertTemplateUsed(r, v2)
            self.assertFalse(
                Prayer.objects.filter(
                    user=pandora, recap_document=self.rd_4
                ).exists()
            )
            self.assertIn(
                "Your prayer for document 4 was removed. 1 prayer so far.",
                text_of(r),
            )

    @override_settings(WAFFLE_CACHE_PREFIX="test_pray_button_status_waffle")
    @override_flag("use_new_design", active=True)
    def test_pray_button_status_messages(self) -> None:
        """The v2 status message names the document and the real outcome.

        Added and removed are covered by test_pray_button_template; these are
        the cases where the click didn't change anything.
        """
        self.client.login(username="pandora", password="password")
        pandora = User.objects.get(username="pandora")
        v2_headers = {"HX-Request": "true", "X-CL-Design": "v2"}

        def post(view: str, rd: RECAPDocument) -> str:
            r = self.client.post(
                reverse(view, args=[rd.pk]), headers=v2_headers
            )
            return text_of(r)

        with self.subTest("already added"):
            PrayerFactory(
                user=pandora, recap_document=self.rd_5, status=Prayer.WAITING
            )
            self.assertIn(
                "Your prayer for document 5 was already added. 1 prayer so far.",
                post("create_prayer", self.rd_5),
            )

        with self.subTest("not added, document available"):
            self.assertIn(
                "Your prayer for document 1 wasn't added because the document "
                "is already available. 0 prayers so far.",
                post("create_prayer", self.rd_1),
            )

        with self.subTest("not added, daily limit"):
            with self.settings(ALLOWED_PRAYER_COUNT=0):
                text = post("create_prayer", self.rd_6)
            self.assertIn(
                "Your prayer for document 6 wasn't added because you reached "
                "your daily limit. 0 prayers so far.",
                text,
            )

        with self.subTest("already removed"):
            self.assertIn(
                "Your prayer for document 2 was already removed. 0 prayers so far.",
                post("delete_prayer", self.rd_2),
            )

        with self.subTest("not removed, already granted"):
            PrayerFactory(
                user=pandora, recap_document=self.rd_3, status=Prayer.GRANTED
            )
            self.assertIn(
                "Your prayer for document 3 can't be removed because it was "
                "already granted. 0 prayers so far.",
                post("delete_prayer", self.rd_3),
            )
            self.assertTrue(
                Prayer.objects.filter(
                    user=pandora, recap_document=self.rd_3
                ).exists()
            )

        with self.subTest("attachment label"):
            rd = RECAPDocumentFactory(
                document_number="7",
                attachment_number=2,
                document_type=RECAPDocument.ATTACHMENT,
                is_available=False,
            )
            self.assertIn(
                "Your prayer for document 7, attachment 2 was added. 1 prayer so far.",
                post("create_prayer", rd),
            )

        with self.subTest("no document number"):
            rd = RECAPDocumentFactory(is_available=False)
            # The factory fills in a blank document_number, so clear it after.
            RECAPDocument.objects.filter(pk=rd.pk).update(document_number="")
            self.assertIn(
                "Your prayer for this document was added. 1 prayer so far.",
                post("create_prayer", rd),
            )

    async def test_can_we_load_the_top_prayers_page(self) -> None:
        """Does the 'top prayers' page return a successful response?"""
        r = await self.async_client.get(reverse("top_prayers"))
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_private_user_prayers_redirects_to_top_prayers(self) -> None:
        """Does accessing a private user's prayer page redirect to the top prayers page?"""
        # Create a user profile (their prayers are private by default).
        profile = await sync_to_async(UserProfileWithParentsFactory)()
        user_prayers_path = reverse(
            "user_prayers", args=[profile.user.username]
        )

        # Anonymous user should be redirected.
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertRedirects(
            r,
            expected_url=reverse("top_prayers"),
            target_status_code=HTTPStatus.OK,
        )

        # Logged-in user should also be redirected when viewing another
        # user's private prayers.
        await self.async_client.alogin(username="pandora", password="password")
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertRedirects(
            r,
            expected_url=reverse("top_prayers"),
            target_status_code=HTTPStatus.OK,
        )

    async def test_get_public_user_prayers_does_not_redirect(self) -> None:
        """Can we access a public user's prayer page?"""
        # Create a user profile.
        profile = await sync_to_async(UserProfileWithParentsFactory)()
        # Make the user's prayer page public.
        profile.prayers_public = True
        await profile.asave()

        user_prayers_path = reverse(
            "user_prayers", args=[profile.user.username]
        )
        # Anonymous user should not be redirected and should be able to load
        # the list of prayers.
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertContains(r, f"{profile.user.username}")

        # Logged-in user should also be able to load the page.
        await self.async_client.alogin(username="pandora", password="password")
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertContains(r, f"{profile.user.username}")

    async def test_list_of_granted_prayers_is_always_private(self) -> None:
        """Does accessing the granted prayers list always redirect to the top prayers page?"""
        # Create a user profile.
        profile = await sync_to_async(UserProfileWithParentsFactory)()
        # Intentionally make the prayers page public to ensure granted prayers
        # redirection is independent of the user's privacy setting.
        profile.prayers_public = True
        await profile.asave()

        user_prayers_path = reverse(
            "user_prayers_granted", args=[profile.user.username]
        )

        # Anonymous user should be redirected from the granted prayers list.
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertRedirects(
            r,
            expected_url=reverse("top_prayers"),
            target_status_code=HTTPStatus.OK,
        )

        # Logged-in user should be redirected from the granted prayers list.
        await self.async_client.alogin(username="pandora", password="password")
        r = await self.async_client.get(user_prayers_path, follow=True)
        self.assertRedirects(
            r,
            expected_url=reverse("top_prayers"),
            target_status_code=HTTPStatus.OK,
        )

    async def test_total_prayer_cost_is_rounded(self) -> None:
        """Verifies that the total prayer cost is rounded to one decimal place."""
        # Ensure relevant documents have their page_count set to 0 or None
        # initially
        self.rd_2.page_count = 0
        await self.rd_2.asave()
        self.rd_3.page_count = 0
        await self.rd_3.asave()
        self.rd_4.page_count = 0
        await self.rd_4.asave()
        self.rd_5.page_count = None
        await self.rd_5.asave()

        # Create prayer requests, ensuring a mix of users and documents
        await create_prayer(self.user, self.rd_2)
        await create_prayer(self.user_2, self.rd_3)
        await create_prayer(self.user_2, self.rd_4)
        await create_prayer(self.user, self.rd_5)

        # All 4 documents with prayers currently fall back to the default cost
        # of 0.91. Total expected cost: 4 * 0.91 = 3.64, rounded to 3.6
        total_cost = await compute_prayer_total_cost(
            Prayer.objects.filter(status=Prayer.WAITING).all()
        )
        self.assertEqual(total_cost, 3.6)

        # Update page count for rd_2
        # New cost for rd_2: 5 pages * 0.1 per page = 0.50
        self.rd_2.page_count = 5
        await self.rd_2.asave()

        # Recalculate expected cost:
        #   - rd_2: 5 pages * 0.1/page = 0.50
        #   - rd_3, rd_4, rd_5: 3 * 0.91 (default cost) = 2.73
        # Total: 0.5 + 2.73 = 3.23. Rounded to 1 decimal place: 3.2
        total_cost = await compute_prayer_total_cost(
            Prayer.objects.filter(status=Prayer.WAITING).all()
        )
        self.assertEqual(total_cost, 3.2)


@patch("cl.favorites.utils.prayer_eligible", return_value=(True, 5))
@patch("cl.favorites.signals.prayer_unavailable", wraps=prayer_unavailable)
class PrayAndPaySignalTests(PrayAndPayTestCase):
    @patch("cl.favorites.signals.check_prayer_pacer")
    async def test_create_prayer_no_pacer_doc_id(
        self,
        mock_check_prayer_task,
        mock_prayer_unavailable,
        mock_prayer_eligible,
    ) -> None:
        """Does the check_prayer_availability signal handle docs with no pacer_doc_id?"""
        rd_no_pacer_doc_id = await sync_to_async(RECAPDocumentFactory)(
            pacer_doc_id="",
            document_number="1",
            is_available=False,
        )

        # Assert that no PrayerAvailability records exist for this document.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=rd_no_pacer_doc_id.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        current_time = now()
        with time_machine.travel(current_time, tick=False):
            await create_prayer(self.user, rd_no_pacer_doc_id)

        # Verify a PrayerAvailability record was created and its last_checked
        # time
        self.assertEqual(await prayer_availability_query.acount(), 1)
        prayer_availability_check = await prayer_availability_query.afirst()
        self.assertEqual(prayer_availability_check.last_checked, current_time)

        # Verify the prayer_unavailable method was called with the correct
        # arguments
        mock_prayer_unavailable.assert_called_once_with(
            rd_no_pacer_doc_id, self.user.pk
        )

        # Verify an email was sent to the right user
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            "A document you requested is unavailable for purchase",
        )
        self.assertEqual(mail.outbox[0].to, [self.user.email])

        # Verify no Celery task was scheduled
        mock_check_prayer_task.delay.assert_not_called()

    @patch("cl.favorites.signals.check_prayer_pacer")
    async def test_create_prayer_schedules_task_for_new_document(
        self,
        mock_check_prayer_task,
        mock_prayer_unavailable,
        mock_prayer_eligible,
    ):
        """Does creating a prayer for a new document schedule an availability check?"""
        # Assert that no PrayerAvailability records exist for this document.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=self.rd_2.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        # creates a prayer for the same document
        await create_prayer(self.user_2, self.rd_2)

        # Verify a Celery task was scheduled to check availability
        mock_check_prayer_task.delay.assert_called_once_with(
            self.rd_2.pk, self.user_2.pk
        )

        # Verify the prayer_unavailable method was NOT called directly by the
        # signal. The method might be called later by the scheduled Celery task.
        mock_prayer_unavailable.assert_not_called()

    @patch("cl.favorites.signals.check_prayer_pacer")
    async def test_create_prayer_skips_task_for_recently_checked_document(
        self,
        mock_check_prayer_task,
        mock_prayer_unavailable,
        mock_prayer_eligible,
    ):
        """Does the signal skip scheduling a task for recently checked documents?"""
        # Create a PrayerAvailability record to simulate a recent availability
        # check for this document.
        await PrayerAvailability.objects.acreate(recap_document=self.rd_2)

        # Trigger the creation of a prayer for the same document.
        await create_prayer(self.user_2, self.rd_2)

        # Check that the prayer_unavailable method got called. This should
        # happen because we simulated a recent check.
        mock_prayer_unavailable.assert_called_once_with(
            self.rd_2, self.user_2.pk
        )
        # Verify no celery task was scheduled. Since it was recently checked,
        # we shouldn't need a background task.
        mock_check_prayer_task.delay.assert_not_called()

    @patch("cl.favorites.signals.check_prayer_pacer")
    async def test_create_prayer_schedules_check_for_old_checked_document(
        self,
        mock_check_prayer_task,
        mock_prayer_unavailable,
        mock_prayer_eligible,
    ):
        """Does creating a prayer for an old-checked document schedule a re-check?"""
        # Create a PrayerAvailability record with an old last_checked time
        two_weeks_ago = now() - timedelta(weeks=2)
        await PrayerAvailability.objects.acreate(
            recap_document=self.rd_2, last_checked=two_weeks_ago
        )

        await create_prayer(self.user_2, self.rd_2)

        # Verify the prayer_unavailable method was NOT called directly inside
        # the signal. This method might be called later by the scheduled Celery
        # task.
        mock_prayer_unavailable.assert_not_called()

        # Verify a background task was scheduled to re-check availability
        mock_check_prayer_task.delay.assert_called_once_with(
            self.rd_2.pk, self.user_2.pk
        )


@patch(
    "cl.favorites.tasks.get_or_cache_pacer_cookies",
    return_value=SessionData(None, "http://proxy_1:9090"),
)
@patch("cl.favorites.tasks.prayer_unavailable", wraps=prayer_unavailable)
class PrayAndPayCheckAvailabilityTaskTests(PrayAndPayTestCase):
    @patch(
        "cl.favorites.tasks.DownloadConfirmationPage", new=FakeConfirmationPage
    )
    @patch("cl.favorites.tasks.is_pdf", return_value=False)
    async def test_user_gets_notification_when_document_is_unavailable(
        self,
        mock_is_pdf,
        mock_prayer_unavailable,
        mock_get_or_cache_cookie,
    ):
        """Does praying for an unavailable document notify the user and mark it as sealed?"""
        # Assert that no PrayerAvailability records exist for this
        # document.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=self.rd_2.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        # Assert that the outbox is empty
        self.assertEqual(len(mail.outbox), 0)

        await create_prayer(self.user_3, self.rd_2)

        # Verify that a PrayerAvailability record has been created as a result
        # of the prayer creation.
        self.assertEqual(await prayer_availability_query.acount(), 1)

        # Verify the prayer_unavailable method was called with the correct
        # arguments
        mock_prayer_unavailable.assert_called_once_with(
            self.rd_2, self.user_3.pk
        )

        # Assert that the user received the notification email.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            "A document you requested is unavailable for purchase",
        )
        self.assertEqual(mail.outbox[0].to, [self.user_3.email])

        # Verify that the document's sealed status is updated.
        await self.rd_2.arefresh_from_db()
        self.assertTrue(self.rd_2.is_sealed)

    @patch(
        "cl.favorites.tasks.DownloadConfirmationPage",
        new=FakeAvailableConfirmationPage,
    )
    async def test_unseals_document_and_removes_past_availability_record(
        self,
        mock_prayer_unavailable,
        mock_get_or_cache_cookie,
    ):
        """Does praying for an available document unseal it and remove its availability record?"""
        # Create a PrayerAvailability record to simulate an old availability
        # check for this document.
        two_weeks_ago = now() - timedelta(weeks=2)
        await PrayerAvailability.objects.acreate(
            recap_document=self.rd_3, last_checked=two_weeks_ago
        )
        # Ensure the document is initially marked as sealed for the test.
        self.rd_3.is_sealed = True
        await self.rd_3.asave()

        await create_prayer(self.user_3, self.rd_3)

        mock_prayer_unavailable.assert_not_called()

        # Assert that the PrayerAvailability record for this document was deleted.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=self.rd_3.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        # Verify that the document is no longer sealed and its page count is updated.
        await self.rd_3.arefresh_from_db()
        self.assertFalse(self.rd_3.is_sealed)
        self.assertEqual(self.rd_3.page_count, 20)

    @patch(
        "cl.favorites.tasks.DownloadConfirmationPage",
        new=FakeAvailableConfirmationPage,
    )
    async def test_praying_available_document_updates_page_count(
        self,
        mock_prayer_unavailable,
        mock_get_or_cache_cookie,
    ):
        """Does praying for an available document update its page count?"""
        # Ensure no prior PrayerAvailability record exists.
        prayer_availability_query = PrayerAvailability.objects.filter(
            recap_document_id=self.rd_2.pk
        )
        self.assertEqual(await prayer_availability_query.acount(), 0)

        await create_prayer(self.user_3, self.rd_2)

        # Verify that no PrayerAvailability record was created for an available document.
        self.assertEqual(await prayer_availability_query.acount(), 0)

        # Confirm that the unavailable prayer task was not called.
        mock_prayer_unavailable.assert_not_called()

        # Verify the page count was updated
        await self.rd_2.arefresh_from_db()
        self.assertEqual(self.rd_2.page_count, 20)

    @patch(
        "cl.favorites.tasks.DownloadConfirmationPage",
        new=FakeAvailableConfirmationPage,
    )
    @patch("cl.favorites.signals.check_prayer_pacer", wraps=check_prayer_pacer)
    async def test_avoid_duplicate_pacer_check_for_same_available_document(
        self,
        mock_check_prayer_pacer,
        mock_prayer_unavailable,
        mock_get_or_cache_cookie,
    ):
        """Make sure that the prayer check is only triggered once for available docs."""
        # Create a prayer for an available document.
        await create_prayer(self.user_3, self.rd_2)

        # Assert that the pacer check was triggered after the first prayer.
        mock_check_prayer_pacer.delay.assert_called_once()

        # Refresh the document data from the database to reflect any changes.
        await self.rd_2.arefresh_from_db()
        self.assertFalse(self.rd_2.is_sealed)

        # Create another prayer using the same available document.
        await create_prayer(self.user_2, self.rd_2)

        # Assert that the pacer check was NOT triggered again. The call count
        # should remain at one, verifying that duplicate checks are avoided.
        mock_check_prayer_pacer.delay.assert_called_once()


@patch("cl.favorites.signals.check_prayer_pacer.delay", new=MagicMock)
class PrayerAPITests(PrayAndPayTestCase):
    """Check that Prayer API operations work as expected."""

    def setUp(self) -> None:
        super().setUp()
        self.prayer_path = reverse("prayer-list", kwargs={"version": "v4"})
        self.client = make_client(self.user.pk)
        self.client_2 = make_client(self.user_2.pk)

    async def make_a_prayer(
        self,
        client,
        recap_doc_id,
    ):
        data = {
            "recap_document": recap_doc_id,
        }
        return await client.post(self.prayer_path, data, format="json")

    async def test_make_a_prayer(self) -> None:
        """Can we make a prayer?"""
        prayer = Prayer.objects.all()
        response = await self.make_a_prayer(self.client, self.rd_1.pk)
        prayer_first = await prayer.afirst()
        self.assertIsNotNone(prayer_first)
        self.assertEqual(await prayer.acount(), 1)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

    async def test_duplicate_prayer_fails(self) -> None:
        """Ensure a user can't create multiple prayers for the same document and user."""
        await self.make_a_prayer(self.client, self.rd_1.pk)
        response = await self.make_a_prayer(self.client, self.rd_1.pk)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    async def test_list_users_prayers(self) -> None:
        """Can we list user's own prayers?"""
        # Make two prayers for user_1
        await self.make_a_prayer(self.client, self.rd_1.pk)
        await self.make_a_prayer(self.client, self.rd_3.id)

        # Make one prayer for user_2
        await self.make_a_prayer(self.client_2, self.rd_1.pk)

        # Get the prayers for user_1, should be 2
        response = await self.client.get(self.prayer_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(len(response.json()["results"]), 2)

        # Get the prayers for user_2, should be 1
        response_2 = await self.client_2.get(self.prayer_path)
        self.assertEqual(response_2.status_code, HTTPStatus.OK)
        self.assertEqual(len(response_2.json()["results"]), 1)

    async def test_delete_prayer(self) -> None:
        """Can we delete a prayer?

        Avoid users from deleting other users' prayers.
        """
        # Make two prayers for user_1
        prayer_1 = await self.make_a_prayer(self.client, self.rd_1.pk)
        prayer_2 = await self.make_a_prayer(self.client, self.rd_3.id)

        prayer = Prayer.objects.all()
        self.assertEqual(await prayer.acount(), 2)

        prayer_1_path_detail = reverse(
            "prayer-detail",
            kwargs={"pk": prayer_1.json()["id"], "version": "v4"},
        )

        # Delete the prayer for user_1
        response = await self.client.delete(prayer_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertEqual(await prayer.acount(), 1)

        prayer_2_path_detail = reverse(
            "prayer-detail",
            kwargs={"pk": prayer_2.json()["id"], "version": "v3"},
        )

        # user_2 tries to delete a user_1 prayer, it should fail
        response = await self.client_2.delete(prayer_2_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(await prayer.acount(), 1)

    async def test_prayer_detail(self) -> None:
        """Can we get the detail for a prayer?

        Avoid users from getting other users prayers.
        """
        # Make one prayer for user_1
        prayer_1 = await self.make_a_prayer(self.client, self.rd_1.pk)
        prayer = Prayer.objects.all()
        self.assertEqual(await prayer.acount(), 1)
        prayer_1_path_detail = reverse(
            "prayer-detail",
            kwargs={"pk": prayer_1.json()["id"], "version": "v3"},
        )

        # Get the prayer detail for user_1
        response = await self.client.get(prayer_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # user_2 tries to get user_1 prayer, it should fail
        response = await self.client_2.get(prayer_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    async def test_prayer_update_fails(self) -> None:
        """PUT AND PATCH methods are restricted."""
        # Make one prayer for user_1
        prayer_1 = await self.make_a_prayer(self.client, self.rd_1.pk)
        prayer_1_path_detail = reverse(
            "prayer-detail",
            kwargs={"pk": prayer_1.json()["id"], "version": "v3"},
        )
        # PATCH not allowed
        data = {"status": 2}
        response = await self.client.patch(
            prayer_1_path_detail, data, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

        # PUT not allowed
        data = {"status": 2, "recap_document": self.rd_1.pk}
        response = await self.client.put(
            prayer_1_path_detail, data, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

    @override_settings(ALLOWED_PRAYER_COUNT=2)
    async def test_prayer_creation_eligibility(self):
        """Test the prayer creation eligibility and limits in the API."""
        current_time = timezone.now()
        prayers = Prayer.objects.all()

        with time_machine.travel(current_time, tick=False):
            # First prayer succeed
            response = await self.make_a_prayer(self.client, self.rd_1.pk)
            self.assertEqual(response.status_code, HTTPStatus.CREATED)
            self.assertEqual(await prayers.acount(), 1)

            # Second prayer succeed
            response = await self.make_a_prayer(self.client, self.rd_2.pk)
            self.assertEqual(response.status_code, HTTPStatus.CREATED)
            self.assertEqual(await prayers.acount(), 2)

            # Third prayer fails due to limit
            response = await self.make_a_prayer(self.client, self.rd_3.pk)
            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
            self.assertIn("maximum number of prayers", str(response.data))
            self.assertEqual(await prayers.acount(), 2)

        # After more than 24 hours the user is eligible to create more prays.
        with time_machine.travel(
            current_time + timedelta(hours=25), tick=False
        ):
            response = await self.make_a_prayer(self.client, self.rd_3.pk)
            self.assertEqual(response.status_code, HTTPStatus.CREATED)
            self.assertEqual(await prayers.acount(), 3)
