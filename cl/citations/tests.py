import itertools
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from unittest import mock
from unittest.mock import Mock, patch

import time_machine
from asgiref.sync import async_to_sync, sync_to_async
from bs4 import BeautifulSoup
from celery.exceptions import Retry
from django.apps import apps
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache import cache as default_cache
from django.core.management import CommandError, call_command
from django.db import DEFAULT_DB_ALIAS, OperationalError
from django.db.models import QuerySet
from django.db.models.signals import post_delete, post_save
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from elasticsearch import NotFoundError
from eyecite import get_citations
from eyecite.models import CitationBase, FullCaseCitation
from eyecite.test_factories import (
    case_citation,
    id_citation,
    journal_citation,
    law_citation,
    supra_citation,
    unknown_citation,
)
from eyecite.tokenizers import HyperscanTokenizer
from factory import RelatedFactory
from lxml import etree

from cl.citations.annotate_citations import create_cited_html
from cl.citations.filter_parentheticals import (
    clean_parenthetical_text,
    is_parenthetical_descriptive,
)
from cl.citations.group_parentheticals import (
    compute_parenthetical_groups,
    get_graph_component,
    get_parenthetical_tokens,
    get_representative_parenthetical,
)
from cl.citations.management.commands.find_citations import (
    REPLICA_DB_ALIAS,
)
from cl.citations.match_citations import (
    MULTIPLE_MATCHES_FLAG,
    MULTIPLE_MATCHES_RESOURCE,
    NO_MATCH_RESOURCE,
    do_resolve_citations,
    resolve_fullcase_citation,
)
from cl.citations.match_citations_queries import es_search_db_for_full_citation
from cl.citations.models import (
    UnmatchedCitation,
    UnmatchedCitationFromRECAPDocument,
)
from cl.citations.score_parentheticals import parenthetical_score
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
    store_opinion_citations_and_update_parentheticals,
    store_recap_citations,
)
from cl.citations.types import MatchedResourceType
from cl.citations.unmatched_citations_utils import (
    handle_unmatched_citations,
    update_unmatched_citations_status,
)
from cl.citations.utils import (
    make_get_citations_kwargs,
)
from cl.lib.test_helpers import SearchTestCase
from cl.search.documents import (
    ES_CHILD_ID,
    OpinionClusterDocument,
    ParentheticalGroupDocument,
)
from cl.search.factories import (
    CitationWithParentsFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionClusterWithChildrenAndParentsFactory,
    OpinionClusterWithMultipleOpinionsFactory,
    OpinionFactory,
    OpinionWithChildrenFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
)
from cl.search.models import (
    SEARCH_TYPES,
    Citation,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    OpinionsCitedByRECAPDocument,
    Parenthetical,
    ParentheticalGroup,
    RECAPDocument,
)
from cl.search.tasks import (
    index_parent_and_child_docs,
    index_single_opinion_embeddings,
    queue_opinion_embeddings,
)
from cl.tests.cases import (
    ESIndexTestCase,
    TestCase,
    TransactionTestCase,
)
from cl.users.factories import UserProfileWithParentsFactory

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")


class CitationTextTest(TestCase):
    def test_make_html_from_plain_text(self) -> None:
        """Can we convert the plain text of an opinion into HTML?"""
        # fmt: off

        test_pairs = [
            # Simple example for full citations
            ('asdf 22 U.S. 33 asdf',
             '<pre class="inline">asdf </pre><span class="'
             'citation no-link">22 U.S. 33</span><pre class="'
             'inline"> asdf</pre>'),

            # Using a variant format for U.S. (Issue #409)
            ('asdf 22 U. S. 33 asdf',
             '<pre class="inline">asdf </pre><span class="'
             'citation no-link">22 U. S. 33</span><pre class="'
             'inline"> asdf</pre>'),

            # Full citation across line break
            ('asdf John v. Doe, 123\nU.S. 456, upholding foo bar',
             '<pre class="inline">asdf John v. Doe, </pre><span class="'
             'citation no-link">123\nU.S. 456</span><pre class="inline">, '
             'upholding foo bar</pre>'),

            # Basic short form citation
            ('existing text asdf, 515 U.S., at 240. foobar',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">515 U.S., at 240</span><pre class="inline">. '
             'foobar</pre>'),

            # Short form citation with no comma after reporter in original
            ('existing text asdf, 1 U. S. at 2. foobar',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">1 U. S. at 2</span><pre class="inline">. '
             'foobar</pre>'),

            # Short form citation across line break
            ('asdf.’ ” 123 \n U.S., at 456. Foo bar foobar',
             '<pre class="inline">asdf.’ ” </pre><span class="citation '
             'no-link">123 \n U.S., at 456</span><pre class="inline">. Foo '
             'bar foobar</pre>'),

            # First kind of supra citation (standard kind)
            ('existing text asdf, supra, at 2. foobar',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">supra, at 2</span><pre class="inline">. '
             'foobar</pre>'),

            # Second kind of supra citation (with volume)
            ('existing text asdf, 123 supra, at 2. foo bar',
             '<pre class="inline">existing text asdf, 123 </pre><span class="'
             'citation no-link">supra, at 2</span><pre class="inline">. foo '
             'bar</pre>'),

            # Third kind of supra citation (sans page)
            ('existing text asdf, supra, foo bar',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">supra,</span><pre class="inline"> foo bar'
             '</pre>'),

            # Fourth kind of supra citation (with period)
            ('existing text asdf, supra. foo bar',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">supra.</span><pre class="inline"> foo bar'
             '</pre>'),

            # Supra citation across line break
            ('existing text asdf, supra, at\n99 (quoting foo)',
             '<pre class="inline">existing text asdf, </pre><span class="'
             'citation no-link">supra,</span><pre class="inline"> at\n99'
             ' (quoting foo)</pre>'),

            # Id. citation ("Id., at 123")
            ('asdf, id., at 123. Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf, </pre><span class="citation no-link">'
             'id., at 123</span><pre class="inline">. Lorem ipsum dolor sit '
             'amet</pre>'),

            # Duplicate Id. citation
            ('asd, id., at 123. Lo rem ip sum. asdf, id., at 123. Lo rem ip.',
             '<pre class="inline">asd, </pre><span class="citation no-link">'
             'id., at 123</span><pre class="inline">. Lo rem ip sum. asdf, '
             '</pre><span class="citation no-link">id., at 123</span><pre '
             'class="inline">. Lo rem ip.</pre>'),

            # Id. citation across line break
            ('asdf." Id., at 315.\n       Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf.&quot; </pre><span class="citation '
             'no-link">Id., at 315</span><pre class="inline">.\n       Lorem '
             'ipsum dolor sit amet</pre>'),

            # Ibid. citation ("... Ibid.")
            ('asdf, Ibid. Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf, </pre><span class="citation no-link">'
             'Ibid.</span><pre class="inline"> Lorem ipsum dolor sit amet'
             '</pre>'),

            # NonopinionCitation
            ('Lorem ipsum dolor sit amet. U.S. Code §3617. Foo bar.',
             '<pre class="inline">Lorem ipsum dolor sit amet. U.S. Code </pre>'
             '<span class="citation no-link">§3617.</span><pre class="inline">'
             ' Foo bar.</pre>'),

            # Plaintext with HTML text (see Alexis Hunley v. Instagram, LLC)
            ('<script async src="//www.instagram.com/embed.js"></script>',
             '<pre class="inline">&lt;script async src=&quot;//www.instagram.com/embed.js&quot;&gt;&lt;/script&gt;</pre>'),
        ]
        # fmt: on
        for s, expected_html in test_pairs:
            with self.subTest(
                f"Testing plain text to html conversion for {s}...",
                s=s,
                expected_html=expected_html,
            ):
                opinion = Opinion(plain_text=s)
                # take advantage of this test to double check that
                # `find_reference_citations_from_markup` is not being called
                # with plain text input
                with mock.patch(
                    "eyecite.find.find_reference_citations_from_markup"
                ) as mock_func:
                    get_citations_kwargs = make_get_citations_kwargs(opinion)[
                        0
                    ]
                    citations = get_citations(
                        tokenizer=HYPERSCAN_TOKENIZER,
                        **get_citations_kwargs,
                    )
                    mock_func.assert_not_called()

                # Stub out fake output from do_resolve_citations(), since the
                # purpose of this test is not to test that. We just need
                # something that looks like what create_cited_html() expects
                # to receive.
                if not citations:
                    continue
                citation_resolutions: dict[
                    MatchedResourceType, list[CitationBase]
                ] = {NO_MATCH_RESOURCE: citations}

                created_html = create_cited_html(citation_resolutions, {})
                self.assertEqual(
                    created_html,
                    expected_html,
                    msg=f"\n{created_html}\n\n    !=\n\n{expected_html}",
                )

    def test_create_html_with_citations_if_chunked(self):
        """Test create html split over chunks."""
        opinion = OpinionWithChildrenFactory(
            html="<html>Something something 1 U.S. 1 something something 1 U.S. 1 something something</html>",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=CourtFactory(id="ca")),
                case_name="Foo v. Bar",
                date_filed=date(2025, 4, 25),
            ),
        )

        expected = (
            "<html>Something something "
            '<span class="citation no-link">1 U.S. 1</span> '
            "something something "
            '<span class="citation no-link">1 U.S. 1</span> '
            "something something</html>"
        )

        # override default 200_000 with 50 to prove works
        with (
            patch(
                "cl.citations.tasks.make_get_citations_kwargs",
                side_effect=lambda op: make_get_citations_kwargs(
                    op, chunk_size=50
                ),
            ),
            patch(
                "cl.citations.tasks.do_resolve_citations",
                side_effect=lambda citations, _opinion: {
                    NO_MATCH_RESOURCE: citations
                },
            ),
        ):
            store_opinion_citations_and_update_parentheticals(
                opinion,
                update_citation_count=False,
                disable_parenthetical_groups=True,
            )

        self.assertEqual(opinion.html_with_citations, expected)

    def test_no_citations_found_or_resolved(self) -> None:
        """Ensure that we get `html_with_citations` when no citations are found."""
        # when no citations were found in `get_citations`
        self.assertEqual(do_resolve_citations([], None), {})

        # citations may be found, but there were no resolutions
        get_citations_kwargs = {"markup_text": "<html>Something</html>"}
        self.assertEqual(
            create_cited_html({}, get_citations_kwargs),
            get_citations_kwargs["markup_text"],
        )

        get_citations_kwargs = {"plain_text": "A Plain Text"}
        self.assertEqual(
            create_cited_html({}, get_citations_kwargs),
            '<pre class="inline">A Plain Text</pre>',
        )

        # end to end
        opinion = OpinionWithChildrenFactory(
            plain_text="No citations found here",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=CourtFactory(id="ca")),
                case_name="Some placeholder",
                date_filed=date(2025, 4, 25),
            ),
        )
        store_opinion_citations_and_update_parentheticals(opinion)
        opinion.refresh_from_db()
        self.assertEqual(
            opinion.html_with_citations,
            '<pre class="inline">No citations found here</pre>',
        )

    def test_make_html_from_html(self) -> None:
        """Can we convert the HTML of an opinion into modified HTML?"""
        # fmt: off

        test_pairs = [
            # Id. citation with HTML tags
            ('<div><p>the improper views of the Legislature.\" 2 <i>id., at '
             '73.</i></p>\n<p>Nathaniel Gorham of Massachusetts</p></div>',
             '<div><p>the improper views of the Legislature." 2 <i><span '
             'class="citation no-link">id., at 73</span>.</i></p>\n<p>'
             'Nathaniel Gorham of Massachusetts</p></div>'),

            # Id. citation with an intervening HTML tag
            #  (We expect the HTML to be unchanged, since it's too risky to
            #   modify with another tag in the way)
            ('<div><p>the improper views of the Legislature.\" 2 <i>id.,</i> '
             'at <b>73, bolded</b>.</p>\n<p>Nathaniel Gorham of Massachusetts'
             '</p></div>',
             '<div><p>the improper views of the Legislature.\" 2 <span class="citation no-link"><i>id.,</i> '
             'at <b>73, bolded</b></span>.</p>\n<p>Nathaniel Gorham of Massachusetts'
             '</p></div>'),

            # Ibid. citation with HTML tags
            ('<div><p>possess any peculiar knowledge of the mere policy of '
             'public measures.\" <i>Ibid.</i> Gerry of Massachusetts '
             'like</p></div>',
             '<div><p>possess any peculiar knowledge of the mere policy of '
             'public measures." <i><span class="citation no-link">Ibid.'
             '</span></i> Gerry of Massachusetts like</p></div>'),

            # test that reference extraction from HTML is working
            ('<div>In Jones v. Smith, 1 U.S. 1 ... . As said in <em>Jones</em>'
             '...</div>',
             '<div>In Jones v. Smith, <span class="citation no-link">1 U.S. 1'
             '</span> ... . As said in <em><span class="citation no-link">'
             'Jones</span></em>...</div>'),
        ]

        # fmt: on
        for s, expected_html in test_pairs:
            with self.subTest(
                f"Testing html to html conversion for {s}...",
                s=s,
                expected_html=expected_html,
            ):
                opinion = Opinion(html=s)
                get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
                citations = get_citations(
                    tokenizer=HYPERSCAN_TOKENIZER,
                    **get_citations_kwargs,
                )

                # Stub out fake output from do_resolve_citations(), since the
                # purpose of this test is not to test that. We just need
                # something that looks like what create_cited_html() expects
                # to receive.
                citation_resolutions: dict[
                    MatchedResourceType, list[CitationBase]
                ] = {NO_MATCH_RESOURCE: citations}

                created_html = create_cited_html(
                    citation_resolutions, get_citations_kwargs
                )
                self.assertEqual(
                    created_html,
                    expected_html,
                    msg=f"\n{created_html}\n\n    !=\n\n{expected_html}",
                )

    def test_pincite_annotation(self) -> None:
        """Can we render matched citation objects as HTML?"""
        # This test case is similar to the above tests, except it tests our
        # ability to annotate citations in unbalanced html tags and adds a test
        # for reference cite. (No matching is performed in the previous cases.)
        # fmt: off
        case_name = "Example vs. Example"
        aria_description = f'aria-description="Citation for case: {case_name}"'
        test_pairs = [
            # full span helps with unbalanced tags issue in supra citation
            ('Something. In <em>Twombly, supra, </em>at 553-554, the Court found it...</p>',
             'Something. In <span class="citation" data-id="MATCH_ID"><a href="MATCH_URL#553" '
             f'{aria_description}>'
             '<em>Twombly, supra, </em>at 553-554</a></span>, the Court found it...</p>'),

            # Pincited reference
            ('See <em>Bivens </em>v. <em>Six Unknown Fed. Narcotics Agents, </em>403 U. S. 388 (1971). '
             ' The legal issue there was whether a <em>Bivens </em> at 122, action can be employed...',

             'See <em>Bivens </em>v. <em>Six Unknown Fed. Narcotics Agents, </em>'
             '<span class="citation" data-id="MATCH_ID">'
             f'<a href="MATCH_URL" {aria_description}>403 U. S. 388</a></span> (1971).  '
             'The legal issue there was whether a <span class="citation" data-id="MATCH_ID">'
             f'<a href="MATCH_URL#122" {aria_description}>'
             '<em>Bivens </em> at 122</a></span>, action can be employed...'
            ),
            # pin cite before citation with S.Ct.
            (
                "something Something; In <em>Nobelman </em>at 332, 113 S.Ct. 2106 (2010); Something else",
                f'something Something; In <span class="citation" data-id="MATCH_ID"><a href="MATCH_URL#332" {aria_description}>'
                '<em>Nobelman </em>at 332, 113 S.Ct. 2106'
                '</a></span> (2010); Something else'
            ),
            # Pincited full citation, pincite after nucleus
            (
                "Something. Jones v. Smith, 2023 CO 11 at 322 (Colo. 2012). Something else...",
                f'Something. Jones v. Smith, <span class="citation" data-id="MATCH_ID"><a href="MATCH_URL#322" {aria_description}>'
                '2023 CO 11 at 322</a></span> (Colo. 2012). Something else...'
            ),
            # Pincited ShortCase Citation
            (
                "See also <em>Wilkie, </em>551 U. S., at 549-550. That",
                'See also <em>Wilkie, </em><span class="citation" data-id="MATCH_ID">'
                f'<a href="MATCH_URL#549" {aria_description}>551 U. S., at 549-550</a></span>. That'
            )
        ]

        # fmt: on
        for s, expected_html in test_pairs:
            with self.subTest(
                f"Testing object to HTML rendering for {s}...",
                s=s,
                expected_html=expected_html,
            ):
                opinion = Opinion(html=s)
                get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
                citations = get_citations(
                    tokenizer=HYPERSCAN_TOKENIZER,
                    **get_citations_kwargs,
                )

                # Stub out fake output from do_resolve_citations(), since the
                # purpose of this test is not to test that. We just need
                # something that looks like what create_cited_html() expects
                # to receive. Also make sure that the "matched" opinion is
                # mocked appropriately.
                opinion.pk = "MATCH_ID"
                opinion.cluster = Mock(
                    OpinionCluster(id=24601), case_name=case_name
                )
                opinion.cluster.get_absolute_url.return_value = "MATCH_URL"
                citation_resolutions = {opinion: citations}

                created_html = create_cited_html(
                    citation_resolutions, get_citations_kwargs
                )

                self.assertEqual(
                    created_html,
                    expected_html,
                    msg=f"\n{created_html}\n\n    !=\n\n{expected_html}",
                )

    def test_make_html_from_harvard_and_scan_xml(self) -> None:
        """Can we convert the Harvard or scanned XML of an opinion into modified HTML?"""
        # fmt: off

        test_pairs = [
            # Citation with XML encoding
            ('<?xml version="1.0" encoding="utf-8"?><opinion type="majority">'
             '<p id="b148-5"> <em> Swift &amp; Co. </em>v. '
             '<em> United States,</em> 196 U. S. 375:</p></opinion>',
             '<?xml version="1.0" encoding="utf-8"?><opinion type="majority">'
             '<p id="b148-5"> <em> Swift &amp; Co. </em>v. '
             '<em> United States,</em> '
             '<span class="citation no-link">196 U. S. 375</span>:</p>'
             '</opinion>'),
        ]

        # fmt: on
        for (s, expected_html), field in itertools.product(
            test_pairs, ["xml_harvard", "xml_scan"]
        ):
            with self.subTest(
                f"Testing html to html conversion for {s}...",
                s=s,
                field=field,
            ):
                opinion = Opinion(**{field: s})
                get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
                citations = get_citations(
                    tokenizer=HYPERSCAN_TOKENIZER,
                    **get_citations_kwargs,
                )

                # Stub out fake output from do_resolve_citations(), since the
                # purpose of this test is not to test that. We just need
                # something that looks like what create_cited_html() expects
                # to receive.
                citation_resolutions: dict[
                    MatchedResourceType, list[CitationBase]
                ] = {NO_MATCH_RESOURCE: citations}

                created_html = create_cited_html(
                    citation_resolutions, get_citations_kwargs
                )
                self.assertEqual(
                    created_html,
                    expected_html,
                    msg=f"\n{created_html}\n\n    !=\n\n{expected_html}",
                )

    def test_make_html_from_matched_citation_objects(self) -> None:
        """Can we render matched citation objects as HTML?"""
        # This test case is similar to the two above, except it allows us to
        # test the rendering of citation objects that we assert are correctly
        # matched. (No matching is performed in the previous cases.)
        # fmt: off
        case_name = "Example vs. Example"
        aria_description = f'aria-description="Citation for case: {case_name}"'
        test_pairs = [
            # Id. citation with page number ("Id., at 123, 124")
            ('asdf, Id., at 123, 124. Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf, </pre><span class="citation" data-id="'
             f'MATCH_ID"><a href="MATCH_URL#123" {aria_description}>'
             'Id., at 123, 124</a></span><pre class="inline">. '
             'Lorem ipsum dolor sit amet</pre>'),

            # Id. citation with complex page number ("Id. @ 123:1, ¶¶ 124")
            ('asdf, Id. @ 123:1, ¶¶ 124. Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf, </pre><span class="citation" data-id='
             f'"MATCH_ID"><a href="MATCH_URL" {aria_description}>Id.</a></span><pre class='
             '"inline"> @ 123:1, ¶¶ 124. Lorem ipsum dolor sit amet</pre>'),

            # Id. citation without page number ("Id. Something else")
            ('asdf, Id. Lorem ipsum dolor sit amet',
             '<pre class="inline">asdf, </pre><span class="citation" data-id="'
             f'MATCH_ID"><a href="MATCH_URL" {aria_description}>Id.</a></span><pre class="inline">'
             ' Lorem ipsum dolor sit amet</pre>'),
        ]

        # fmt: on
        for s, expected_html in test_pairs:
            with self.subTest(
                f"Testing object to HTML rendering for {s}...",
                s=s,
                expected_html=expected_html,
            ):
                opinion = Opinion(plain_text=s)
                get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
                citations = get_citations(
                    tokenizer=HYPERSCAN_TOKENIZER,
                    **get_citations_kwargs,
                )

                # Stub out fake output from do_resolve_citations(), since the
                # purpose of this test is not to test that. We just need
                # something that looks like what create_cited_html() expects
                # to receive. Also make sure that the "matched" opinion is
                # mocked appropriately.
                opinion.pk = "MATCH_ID"
                opinion.cluster = Mock(
                    OpinionCluster(id=24601), case_name=case_name
                )
                opinion.cluster.get_absolute_url.return_value = "MATCH_URL"
                citation_resolutions = {opinion: citations}

                created_html = create_cited_html(
                    citation_resolutions, get_citations_kwargs
                )

                self.assertEqual(
                    created_html,
                    expected_html,
                    msg=f"\n{created_html}\n\n    !=\n\n{expected_html}",
                )

    def test_unsafe_case_names(self) -> None:
        """Test unsafe characters in aria descriptions."""
        case_names = [
            (
                # ampersand
                "Farmers ' High Line Canal & Reservoir Co. v. New Hampshire Real Estate Co.",
                "Citation for case: Farmers ' High Line Canal & Reservoir Co. v. New...",
            ),
            (
                # single quote
                "Barmore v '",
                "Citation for case: Barmore v '",
            ),
            (
                # Question mark, and double quotes
                """Shamokin, Pa.", (Leaflet in Case) Misnamed? ',""",  # Question marks and double quotes with single quotes
                """Citation for case: Shamokin, Pa.", (Leaflet in Case) Misnamed? ',""",
            ),
        ]
        for case_name, expected_aria in case_names:
            html_opinion = "foo v. bar, 1 U.S. 1 baz"
            opinion = Opinion(
                plain_text=html_opinion,
                pk="MATCH_ID",
                cluster=Mock(OpinionCluster(id=1234), case_name=case_name),
            )
            get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
            citations = get_citations(
                tokenizer=HYPERSCAN_TOKENIZER,
                **get_citations_kwargs,
            )
            opinion.cluster.get_absolute_url.return_value = "/opinion/1/foo/"
            citation_resolutions = {opinion: citations}
            created_html = create_cited_html(
                citation_resolutions, get_citations_kwargs
            )

            # extract out aria description
            soup = BeautifulSoup(created_html, "html.parser")
            citation_link = soup.find("a", {"aria-description": True})
            aria_description = (
                citation_link["aria-description"] if citation_link else None
            )

            self.assertEqual(
                aria_description,
                expected_aria,
                msg=f"\n{aria_description}\n\n    !=\n\n{expected_aria}",
            )


class RECAPDocumentObjectTest(ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("search.OpinionCluster")
        super().setUpTestData()
        plain_text = """
        In Fisher v. SD Protection Inc., 948 F.3d 593 (2d Cir. 2020), the
        Second Circuit held  that in the context of settlement of FLSA and NYLL
        cases, which must be approved by the trial court in accordance with
        Cheeks v. Freeport Pancake House, Inc., 796 F.3d 199 (2d Cir. 2015),
        the district court abused its discretion in limiting the amount of
        recoverable fees to a percentage of the recovery by the successful
        plaintiffs. But also: sdjnfdsjnk. Fisher, 948 F.3d at 597.
        This will be an UnmatchedCitation; Doe, 1 U.S. 1 (2025)
        """
        cls.recap_doc = RECAPDocumentFactory.create(
            plain_text=plain_text,
            ocr_status=RECAPDocument.OCR_UNNECESSARY,
            docket_entry=DocketEntryFactory(),
        )
        # Courts
        court_ca2 = cls.court_ca2 = CourtFactory(id="ca2")

        # Citation 1
        cls.citation1 = CitationWithParentsFactory.create(
            volume="948",
            reporter="F.3d",
            page="593",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=court_ca2),
                case_name="Fisher v. SD Protection Inc.",
                date_filed=date(2020, 1, 1),
            ),
        )

        # Citation 2
        cls.citation2 = CitationWithParentsFactory.create(
            volume="796",
            reporter="F.3d",
            page="199",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=court_ca2),
                case_name="Cheeks v. Freeport Pancake House, Inc.",
                date_filed=date(2015, 1, 1),
            ),
        )
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def test_opinionscited_recap_creation(self):
        """Tests that OpinionsCitedByRECAPDocument and UnmatchedCitationFromRECAP objects are created in the database, with correct citation counts."""
        test_recap_document = self.recap_doc

        store_recap_citations(test_recap_document)

        opinion1 = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        opinion2 = Opinion.objects.get(cluster__pk=self.citation2.cluster_id)

        citation_test_pairs = [
            (opinion1, 2),
            (opinion2, 1),
        ]

        for cited_op, depth in citation_test_pairs:
            with self.subTest(
                f"Testing OpinionsCitedByRECAPDocument creation for {cited_op}...",
                cited=cited_op,
                depth=depth,
            ):
                citation_obj = OpinionsCitedByRECAPDocument.objects.get(
                    citing_document=test_recap_document, cited_opinion=cited_op
                )
                self.assertEqual(citation_obj.depth, depth)

        # Test UnmatchedCitationsFromRECAPDocument saving
        unmatched_citation = UnmatchedCitationFromRECAPDocument.objects.get(
            citing_recapdocument=self.recap_doc
        )
        self.assertEqual(
            unmatched_citation.citation_string,
            "1 U.S. 1",
            "UnmatchedCitationFromRECAP does not have proper citation_string value",
        )
        self.assertEqual(
            unmatched_citation.year,
            2025,
            "UnmatchedCitationFromRECAP does not have proper year value",
        )

        # Test status update when the Citation is found
        CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=self.court_ca2),
                case_name="Something",
                date_filed=date(2025, 1, 1),
            ),
        )
        unmatched_citation.refresh_from_db()
        self.assertEqual(
            unmatched_citation.status, UnmatchedCitationFromRECAPDocument.FOUND
        )


class CitationObjectTest(ESIndexTestCase, TestCase):
    fixtures: list = []

    @classmethod
    def setUpTestData(cls) -> None:
        cls.rebuild_index("search.OpinionCluster")
        cls.rebuild_index("search.ParentheticalGroup")
        super().setUpTestData()
        # Courts
        cls.court_scotus = CourtFactory(id="scotus")
        court_ca1 = CourtFactory(id="ca1")
        cls.court_ca5 = CourtFactory(id="ca5")
        cls.court_illappct = CourtFactory(id="illappct")
        cls.court_nj = CourtFactory(id="nj")
        cls.court_dc = CourtFactory(id="dc")

        # Citation 1
        cls.citation1 = CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_scotus),
                case_name="Foo v. Bar",
                date_filed=date(
                    2000, 1, 1
                ),  # Year must equal text in citation4
            ),
        )

        # Citation 2
        cls.citation2 = CitationWithParentsFactory.create(
            volume="2",
            reporter="F.3d",
            page="2",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=court_ca1),
                case_name="Qwerty v. Uiop",
                date_filed=date(2000, 1, 1),  # F.3d must be after 1993
            ),
        )
        cls.citation2a = CitationWithParentsFactory.create(  # Extra citation for same OpinionCluster as above
            volume="9",
            reporter="F",
            page="1",
            cluster=OpinionCluster.objects.get(pk=cls.citation2.cluster_id),
        )

        # Citation 3
        cls.citation3 = CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="50",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_scotus),
                case_name="Lorem v. Ipsum",
            ),
        )

        # Citation 4
        cls.citation4 = CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="999",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_scotus),
                case_name="Abcdef v. Ipsum",
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="Blah blah Foo v. Bar, 1 U.S. 1, 4, 2 S.Ct. 2, 5 (2000) (holding something happened that was at least five words)",
                ),
            ),
        )

        # Citation 5
        cls.citation5 = CitationWithParentsFactory.create(
            volume="123",
            reporter="U.S.",
            page="123",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_scotus),
                case_name="Bush v. Gore",
                date_filed=date.today(),  # Must be later than any cited opinion
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="America v. Maxwell, Bush v. John, Blah blah Foo v. Bar 1 U.S. 1, 77 blah blah. Asdf asdf Qwerty v. Uiop 2 F.3d 2, 555. Also check out Foo, 1 U.S. at 99 (holding that crime is illegal). Then let's cite Qwerty, supra, at 666 (noting that CourtListener is a great tool and everyone should use it). See also Foo, supra, at 101 as well. Another full citation is Lorem v. Ipsum 1 U. S. 50. Quoting Qwerty, “something something”, 2 F.3d 2, at 59. This case is similar to Fake, supra, and Qwerty supra, as well. This should resolve to the foregoing. Ibid. This should also convert appropriately, see Id., at 57. This should fail to resolve because the reporter and citation is ambiguous, 1 U. S., at 51. However, this should succeed, Lorem, 1 U.S., at 52.",
                ),
            ),
        )

        # It includes a self citation in the title (like lawbox opinions)
        cls.citation5a = CitationWithParentsFactory.create(
            volume="123",
            reporter="U.S.",
            page="123",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_scotus),
                case_name="Bush v. Gore",
                date_filed=date.today(),  # Must be later than any cited opinion
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="123 U.S. 123 Bush v. Gore America v. Maxwell, Bush v. John, Blah blah Foo v. Bar 1 U.S. 1, 77 blah blah. Asdf asdf Qwerty v. Uiop 2 F.3d 2, 555. Also check out Foo, 1 U.S. at 99 (holding that crime is illegal). Then let's cite Qwerty, supra, at 666 (noting that CourtListener is a great tool and everyone should use it). See also Foo, supra, at 101 as well. Another full citation is Lorem v. Ipsum 1 U. S. 50. Quoting Qwerty, “something something”, 2 F.3d 2, at 59. This case is similar to Fake, supra, and Qwerty supra, as well. This should resolve to the foregoing. Ibid. This should also convert appropriately, see Id., at 57. This should fail to resolve because the reporter and citation is ambiguous, 1 U. S., at 51. However, this should succeed, Lorem, 1 U.S., at 52.",
                ),
            ),
        )

        cls.citation6 = CitationWithParentsFactory.create(
            volume="114",
            reporter="F.3d",
            page="1182",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="Foo v. Bar",
                date_filed=date(1997, 4, 10),
            ),
        )

        cls.citation7 = CitationWithParentsFactory.create(
            volume="114",
            reporter="F.3d",
            page="1182",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="Lorem v. Ipsum",
                date_filed=date(1997, 4, 8),
            ),
        )

        cls.citation8 = CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="John v. Doe",
                date_filed=date(1997, 4, 9),
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="""Lorem ipsum, 114 F.3d 1182""",
                ),
            ),
        )

        cls.citation9 = CitationWithParentsFactory.create(
            volume="114",
            reporter="F.3d",
            page="1181",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="Lorem v. Ipsum",
                date_filed=date(1997, 4, 8),
            ),
        )

        cls.citation10 = CitationWithParentsFactory.create(
            volume="114",
            reporter="F.3d",
            page="1181",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="Lorem v. Ipsum",
                date_filed=date(1997, 4, 8),
            ),
        )

        cls.citation11 = CitationWithParentsFactory.create(
            volume="1",
            reporter="U.S.",
            page="1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.court_ca5),
                case_name="Foo v. Bar",
                date_filed=date(1997, 4, 9),
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="""Lorem ipsum, 114 F.3d 1182, consectetur adipiscing elit, 114 F.3d 1181""",
                ),
            ),
        )

        cls.citation12 = CitationWithParentsFactory.create(
            volume="8",
            reporter="Barb.",
            page="415",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                case_name="Shaffer v. Lee",
                date_filed=date(1850, 4, 9),
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    xml_harvard="""Lorem ipsum,*415 114 F.3d 1182, consectetur *416 adipiscing elit, 114 F.3d 1181""",
                ),
            ),
        )

        cls.cluster_1 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_illappct,
                case_name="People v. Williams",
            ),
            case_name="People v. Williams",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
                {"type": "020lead", "ordering_key": 1},
                {"type": "030concurrence", "ordering_key": 2},
            ],
        )

        cls.cluster_2 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_illappct,
                case_name="People v. Jackson",
            ),
            case_name="People v. Jackson",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
                {"type": "020lead", "ordering_key": 1},
                {"type": "030concurrence", "ordering_key": 2},
            ],
        )

        cls.cluster_3 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_nj,
                case_name="State v. Gatson",
            ),
            case_name="State v. Gatson",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
                {"type": "020lead", "ordering_key": 1},
                {"type": "030concurrence", "ordering_key": 2},
            ],
        )

        cls.cluster_4 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_nj,
                case_name="State v. Gerrard",
            ),
            case_name="State v. Gerrard",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
            ],
        )

        cls.cluster_5 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_dc,
                case_name="Good v. United States",
            ),
            case_name="Good v. United States",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
            ],
        )

        cls.cluster_6 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=cls.court_dc,
                case_name="Duncan v. United States",
            ),
            case_name="Duncan v. United States",
            date_filed=date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
            ],
        )

        cls.same_citation_1_clusters = [cls.cluster_1, cls.cluster_2]

        cls.same_citation_2_clusters = [cls.cluster_3, cls.cluster_4]

        cls.same_citation_3_clusters = [cls.cluster_5, cls.cluster_6]

        for cluster in cls.same_citation_1_clusters:
            Citation.objects.create(
                cluster=cluster,
                volume="307",
                reporter="Ill. Dec.",
                page=312,
                type=Citation.STATE,
            )

        for cluster in cls.same_citation_2_clusters:
            Citation.objects.create(
                cluster=cluster,
                volume="203",
                reporter="N.J.",
                page=92,
                type=Citation.STATE,
            )

        for cluster in cls.same_citation_3_clusters:
            Citation.objects.create(
                cluster=cluster,
                volume="172",
                reporter="A.3d",
                page=459,
                type=Citation.STATE_REGIONAL,
            )

        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def test_case_name_and_reverse_match_query(self) -> None:
        """Test refining match by case_name_query and reverse_match if full citations results are > 1."""
        # Create 3 citations that match full_citation
        for i in range(3):
            with self.captureOnCommitCallbacks(execute=True):
                CitationWithParentsFactory.create(
                    volume="3",
                    reporter="U.S.",
                    page="888",
                    cluster=OpinionClusterWithChildrenAndParentsFactory(
                        docket=DocketFactory(court=self.court_scotus),
                        case_name="Obama v. Clinton",
                        date_filed=date.today(),
                        # Must be later than any cited opinion
                        sub_opinions=RelatedFactory(
                            OpinionWithChildrenFactory,
                            factory_related_name="cluster",
                            plain_text="Blah blah Foo v. Bar 1 U.S. 1, 77 blah blah.",
                        ),
                    ),
                )

        # Create the expected match Citation.
        with self.captureOnCommitCallbacks(execute=True):
            match_citation = CitationWithParentsFactory.create(
                volume="3",
                reporter="U.S.",
                page="888",
                cluster=OpinionClusterWithChildrenAndParentsFactory(
                    docket=DocketFactory(court=self.court_scotus),
                    case_name="America v. Maxwell",
                    date_filed=date.today(),
                    # Must be later than any cited opinion
                    sub_opinions=RelatedFactory(
                        OpinionWithChildrenFactory,
                        factory_related_name="cluster",
                        plain_text="Blah blah Foo v. Bar 1 U.S. 1, 77 blah blah.",
                    ),
                ),
            )

        full_citation = case_citation(
            volume="3",
            reporter="U.S.",
            page="888",
            index=1,
            reporter_found="U.S.",
            metadata={
                "court": "scotus",
                "defendant": "Maxwell",
                "plaintiff": "Brown",
            },
        )
        citing_opinion = Opinion.objects.get(
            cluster__pk=self.citation5.cluster_id
        )
        match_opinion = Opinion.objects.get(
            cluster__pk=match_citation.cluster_id
        )

        # Compare expected_resolutions.
        citation_resolutions = do_resolve_citations(
            [full_citation], citing_opinion
        )
        expected_resolutions = {match_opinion: [full_citation]}
        self.assertEqual(
            citation_resolutions,
            expected_resolutions,
            msg=f"\n{citation_resolutions}\n\n    !=\n\n{expected_resolutions}",
        )

    def test_citation_resolution(self) -> None:
        """Tests whether different types of citations (i.e., full, short form, supra, id) resolve correctly to opinion matches."""
        opinion1 = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        opinion2 = Opinion.objects.get(cluster__pk=self.citation2.cluster_id)
        opinion3 = Opinion.objects.get(cluster__pk=self.citation3.cluster_id)
        opinion4 = Opinion.objects.get(cluster__pk=self.citation4.cluster_id)
        opinion5 = Opinion.objects.get(cluster__pk=self.citation5.cluster_id)

        full1 = case_citation(
            volume="1",
            reporter="U.S.",
            page="1",
            index=1,
            reporter_found="U.S.",
            metadata={"court": "scotus"},
        )
        full2 = case_citation(
            volume="2",
            reporter="F.3d",
            page="2",
            index=1,
            reporter_found="F.3d",
            metadata={"court": "ca1"},
        )
        full3 = case_citation(
            volume="1",
            reporter="U.S.",
            page="50",
            index=1,
            reporter_found="U.S.",
            metadata={"court": "scotus"},
        )
        full4 = case_citation(
            volume="1",
            reporter="U.S.",
            page="999",
            index=1,
            reporter_found="U.S.",
            metadata={"court": "scotus"},
        )
        full_na = case_citation(
            volume="1",
            reporter="U.S.",
            page="99",
            index=1,
            reporter_found="U.S.",
            metadata={"court": "scotus"},
        )

        supra1 = supra_citation(
            index=1,
            metadata={
                "antecedent_guess": "Bar",
                "pin_cite": "99",
                "volume": "1",
            },
        )
        supra3_or_4 = supra_citation(
            index=1,
            metadata={
                "antecedent_guess": "Ipsum",
                "pin_cite": "99",
                "volume": "1",
            },
        )

        short1 = case_citation(
            reporter="U.S.",
            page="99",
            volume="1",
            index=1,
            short=True,
            metadata={"antecedent_guess": "Bar,"},
        )
        short1_or_3_tiebreaker = case_citation(
            reporter="U.S.",
            page="99",
            volume="1",
            index=1,
            short=True,
            metadata={"antecedent_guess": "Bar"},
        )
        short1_or_3_bad_antecedent = case_citation(
            reporter="U.S.",
            page="99",
            volume="1",
            index=1,
            short=True,
            metadata={"antecedent_guess": "somethingwrong"},
        )
        short3_or_4_common_antecedent = case_citation(
            reporter="U.S.",
            page="99",
            volume="1",
            index=1,
            short=True,
            metadata={"antecedent_guess": "Ipsum"},
        )
        short_na = case_citation(
            reporter="F.3d",
            page="99",
            volume="1",
            index=1,
            short=True,
            metadata={"antecedent_guess": "somethingwrong"},
        )

        id = id_citation(index=1)
        unknown = unknown_citation(index=1, source_text="§99")
        journal = journal_citation(reporter="Minn. L. Rev.")
        law = law_citation(
            source_text="1 Stat. 2",
            reporter="Stat.",
            groups={"volume": "1", "page": "2"},
        )

        test_pairs = [
            # Simple test for matching a single, full citation
            ([full1], {opinion1: [full1]}),
            # Test matching multiple full citations to different documents
            ([full1, full2], {opinion1: [full1], opinion2: [full2]}),
            # Test matching an unmatchacble full citation
            ([full_na], {NO_MATCH_RESOURCE: [full_na]}),
            # Test resolving a supra citation
            ([full1, supra1], {opinion1: [full1, supra1]}),
            # Test resolving a supra citation when its antecedent guess matches
            # two possible candidates. We expect the supra citation to not
            # be matched.
            (
                [full3, full4, supra3_or_4],
                {opinion3: [full3], opinion4: [full4]},
            ),
            # Test resolving a supra citation when the previous citation
            # match failed.
            # We expect the supra citation to not be matched.
            ([full_na, supra1], {NO_MATCH_RESOURCE: [full_na]}),
            # Test resolving a short form citation with a meaningful antecedent
            ([full1, short1], {opinion1: [full1, short1]}),
            # Test resolving a short form citation when its reporter and
            # volume match two possible candidates. We expect its antecedent
            # guess to provide the correct tiebreaker.
            (
                [full1, full3, short1_or_3_tiebreaker],
                {opinion1: [full1, short1_or_3_tiebreaker], opinion3: [full3]},
            ),
            # Test resolving a short form citation when its reporter and
            # volume match two possible candidates, and when it lacks a
            # meaningful antecedent.
            # We expect the short form citation to not be matched.
            (
                [full1, full3, short1_or_3_bad_antecedent],
                {opinion1: [full1], opinion3: [full3]},
            ),
            # Test resolving a short form citation when its reporter and
            # volume match two possible candidates, and when its antecedent
            # guess also matches multiple possibilities.
            # We expect the short form citation to not be matched.
            (
                [full3, full4, short3_or_4_common_antecedent],
                {opinion3: [full3], opinion4: [full4]},
            ),
            # Test resolving a short form citation when its reporter and
            # volume are erroneous.
            # We expect the short form citation to not be matched.
            ([full1, short_na], {opinion1: [full1]}),
            # Test resolving a short form citation when the previous citation
            # match failed.
            # We expect the short form citation to not be matched.
            ([full_na, short1], {NO_MATCH_RESOURCE: [full_na]}),
            # Test resolving an Id. citation
            ([full1, id], {opinion1: [full1, id]}),
            # Test resolving an Id. citation when the previous citation match
            # failed because there is no clear antecedent. We expect the Id.
            # citation to also not be matched.
            (
                [full1, short_na, id],
                {opinion1: [full1]},
            ),
            # Test resolving an Id. citation when the previous citation match
            # failed because a normal full citation lookup returned nothing.
            # We expect the Id. citation to be matched to the
            # NO_MATCH_RESOURCE placeholder object.
            (
                [full1, full_na, id],
                {opinion1: [full1], NO_MATCH_RESOURCE: [full_na, id]},
            ),
            # Test resolving an Id. citation when the previous citation is to a
            # unknown document. Since we can't match those documents (yet),
            # we expect the Id. citation to also not be matched.
            (
                [full1, unknown, id],
                {opinion1: [full1]},
            ),
            # Test resolving an Id. citation when it is the first citation
            # found. Since there is nothing before it, we expect no matches to
            # be returned.
            ([id], {}),
            # Test resolving a law citation. Since we don't support these yet,
            # we expect no matches to be returned.
            ([law], {NO_MATCH_RESOURCE: [law]}),
            # Test resolving a journal citation. Since we don't support these
            # yet, we expect no matches to be returned.
            ([journal], {NO_MATCH_RESOURCE: [journal]}),
        ]

        # fmt: on
        for citations, expected_resolutions in test_pairs:
            with self.subTest(
                f"Testing citation matching for {citations}...",
                citations=citations,
                expected_resolutions=expected_resolutions,
            ):
                # The citing opinion must contain the name of the cited case
                # if a reverse_match() call is required
                citing_opinion = opinion5

                citation_resolutions = do_resolve_citations(
                    citations, citing_opinion
                )
                self.assertEqual(
                    citation_resolutions,
                    expected_resolutions,
                    msg=f"\n{citation_resolutions}\n\n    !=\n\n{expected_resolutions}",
                )

    def test_citation_matching_issue621(self) -> None:
        """Make sure that a citation like 1 Wheat 9 doesn't match 9 Wheat 1."""
        # citation2a is 9 F. 1, so we expect no results.
        citation_str = "1 F. 9 (1795)"
        citation = get_citations(citation_str, tokenizer=HYPERSCAN_TOKENIZER)[
            0
        ]
        assert isinstance(citation, FullCaseCitation)
        results = resolve_fullcase_citation(citation)
        self.assertEqual(NO_MATCH_RESOURCE, results)

    def test_citation_resolve_with_corrected_reporter(self) -> None:
        """Resolve to corrected reporter."""
        cite_str = "8 B. 415"
        citation = get_citations(cite_str, tokenizer=HYPERSCAN_TOKENIZER)[0]
        assert isinstance(citation, FullCaseCitation)
        setattr(citation, "citing_opinion", Opinion.objects.all()[0])
        results = resolve_fullcase_citation(citation)
        opinion12 = Opinion.objects.get(cluster__pk=self.citation12.cluster_id)
        citation.citing_opinion = (
            Opinion.objects.exclude(pk=opinion12.pk).order_by("pk").first()
        )
        results = resolve_fullcase_citation(citation)
        self.assertEqual(results.pk, opinion12.pk, msg=results)

    def test_citation_resolve_to_pincite(self) -> None:
        """Resolve to corrected reporter and pin cite inside xml harvard?"""
        cite_str = "8 B. 416"
        citation = get_citations(cite_str, tokenizer=HYPERSCAN_TOKENIZER)[0]
        assert isinstance(citation, FullCaseCitation)
        setattr(citation, "citing_opinion", Opinion.objects.all()[0])
        results = resolve_fullcase_citation(citation)
        opinion12 = Opinion.objects.get(cluster__pk=self.citation12.cluster_id)
        citation.citing_opinion = (
            Opinion.objects.exclude(pk=opinion12.pk).order_by("pk").first()
        )
        results = resolve_fullcase_citation(citation)
        self.assertEqual(results.pk, opinion12.pk, msg=results)

    def test_citation_multiple_matches(self) -> None:
        """Make sure that we can identify multiple matches for a single citation."""
        citation_str = "114 F.3d 1182"
        citation = get_citations(citation_str, tokenizer=HYPERSCAN_TOKENIZER)[
            0
        ]
        assert isinstance(citation, FullCaseCitation)
        results = resolve_fullcase_citation(citation)
        self.assertEqual(MULTIPLE_MATCHES_RESOURCE, results)

        # Verify if the annotated citation is correct
        opinion = self.citation8.cluster.sub_opinions.all().first()
        get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
        citations = get_citations(
            tokenizer=HYPERSCAN_TOKENIZER, **get_citations_kwargs
        )
        citation_resolutions = do_resolve_citations(citations, opinion)
        new_html = create_cited_html(
            citation_resolutions, get_citations_kwargs
        )

        expected_citation_annotation = '<pre class="inline">Lorem ipsum, </pre><span class="citation multiple-matches"><a href="/c/F.3d/114/1182/">114 F.3d 1182</a></span><pre class="inline"></pre>'
        self.assertIn(expected_citation_annotation, new_html, msg="Failed!!")

        # Verify if we can annotate multiple citations that can't be
        # disambiguated
        opinion = self.citation11.cluster.sub_opinions.all().first()
        get_citations_kwargs = make_get_citations_kwargs(opinion)[0]
        citations = get_citations(
            tokenizer=HYPERSCAN_TOKENIZER, **get_citations_kwargs
        )
        self.assertEqual(len(citations), 2)
        citation_resolutions = do_resolve_citations(citations, opinion)
        new_html = create_cited_html(
            citation_resolutions, get_citations_kwargs
        )
        expected_citation_annotation = '<pre class="inline">Lorem ipsum, </pre><span class="citation multiple-matches"><a href="/c/F.3d/114/1182/">114 F.3d 1182</a></span><pre class="inline">, consectetur adipiscing elit, </pre><span class="citation multiple-matches"><a href="/c/F.3d/114/1181/">114 F.3d 1181</a></span><pre class="inline"></pre>'
        self.assertIn(expected_citation_annotation, new_html)

    def test_citation_increment(self) -> None:
        """Make sure that found citations update the increment on the cited opinion's citation count."""
        opinion1 = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        opinion5 = Opinion.objects.get(cluster__pk=self.citation5.cluster_id)

        # Updates cited opinion's citation count in a Celery task
        find_citations_and_parentheticals_for_opinion_by_pks.delay(
            [opinion5.pk]
        )

        cited = Opinion.objects.get(pk=opinion1.pk)
        expected_count = 1
        self.assertEqual(
            cited.cluster.citation_count,
            expected_count,
            msg="'cited' was not updated by a citation found in 'citing', or "
            f"the citation was not found. Count was: {cited.cluster.citation_count} instead of {expected_count}",
        )

    def test_opinionscited_creation(self) -> None:
        """Make sure that found citations are stored in the database as OpinionsCited objects with the appropriate references and depth."""
        # Here, opinion5 is our mock citing opinion, containing a number of references
        # to other mocked opinions, mixed about. It's hard to exhaustively
        # test all combinations, but this test case is made to be deliberately
        # complex, in an effort to "trick" the algorithm. Cited opinions:
        # opinion1: 1 FullCaseCitation, 1 ShortCaseCitation, 1 SupraCitation (depth=3)
        # (case name Foo)
        # opinion2: 1 FullCaseCitation, 2 IdCitation (one Id. and one Ibid.),
        #   1 ShortCaseCitation, 2 SupraCitation (depth=6) (case name Qwerty)
        # opinion3: 1 FullCaseCitation, 1 ShortCaseCitation (depth=2) (case name Lorem)
        opinion1 = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        opinion2 = Opinion.objects.get(cluster__pk=self.citation2.cluster_id)
        opinion3 = Opinion.objects.get(cluster__pk=self.citation3.cluster_id)
        opinion5 = Opinion.objects.get(cluster__pk=self.citation5.cluster_id)

        citing = opinion5
        find_citations_and_parentheticals_for_opinion_by_pks.delay(
            [opinion5.pk]
        )

        citation_test_pairs = [
            (opinion1, 3),
            (opinion2, 6),
            (opinion3, 2),
        ]

        for cited, depth in citation_test_pairs:
            with self.subTest(
                f"Testing OpinionsCited creation for {cited}...",
                cited=cited,
                depth=depth,
            ):
                self.assertEqual(
                    OpinionsCited.objects.get(
                        citing_opinion=citing, cited_opinion=cited
                    ).depth,
                    depth,
                )

        description_test_pairs = [
            (opinion1, 1),
            (opinion2, 1),
            (opinion3, 0),
        ]
        for described, num_parentheticals in description_test_pairs:
            with self.subTest(
                f"Testing Parenthetical and ParentheticalGroup creation for {described}...",
                described=described,
                num_descriptions=num_parentheticals,
            ):
                self.assertEqual(
                    Parenthetical.objects.filter(
                        describing_opinion=citing, described_opinion=described
                    ).count(),
                    num_parentheticals,
                )
                # Make sure at least one ParentheticalGroup is created if
                # there is at least one parenthetical
                if num_parentheticals > 0:
                    self.assertGreaterEqual(
                        ParentheticalGroup.objects.filter(
                            opinion=described
                        ).count(),
                        1,
                    )

    def test_opinionscited_no_self_creation(self) -> None:
        """Make sure no OpinionsCited have been created when self citation is included in opinion content from cluster."""
        opinion5a = Opinion.objects.get(cluster__pk=self.citation5a.cluster_id)

        citing = opinion5a
        find_citations_and_parentheticals_for_opinion_by_pks.delay(
            [opinion5a.pk]
        )

        # Verify that self citation is in opinion text
        citation_str = f"{self.citation5a.volume} {self.citation5a.reporter} {self.citation5a.page}"
        self.assertIn(
            citation_str,
            opinion5a.plain_text,
            "Self citation is not in plain text object",
        )

        # Verify no OpinionsCited was created to self opinion form same cluster
        results = OpinionsCited.objects.filter(cited_opinion=citing)
        self.assertEqual(
            results.count(), 0, "OpinionsCited created to self opinion"
        )

    def test_no_duplicate_parentheticals_from_parallel_cites(self) -> None:
        citing = Opinion.objects.get(cluster__pk=self.citation4.cluster_id)
        cited = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        find_citations_and_parentheticals_for_opinion_by_pks.delay([citing.pk])
        self.assertEqual(
            Parenthetical.objects.filter(
                describing_opinion=citing, described_opinion=cited
            ).count(),
            1,
        )

    def test_citation_results_ordering(self) -> None:
        """Test opinion matching prioritization logic.

        Verifies:
        1. Documents with ordering_key appear before those without
        2. When ordering_key exists, documents are sorted by its value (ascending)
        3. When ordering_key is missing, documents fall back to ID-based sorting
        4. Cluster deduplication returns at most 2 results (size=2)
        """
        # Test Case 1: Both results have ordering_key (should sort by ordering_key)
        full_citation = case_citation(
            volume="307",
            reporter="Ill. Dec.",
            page="312",
            index=1,
            reporter_found="Ill. Dec.",
        )

        results, citation_found = es_search_db_for_full_citation(full_citation)

        # Should return exactly 2 results due to size=2 in fetch_citations
        self.assertEqual(len(results), 2)

        # Get expected opinions in correct order
        opinion_cluster1 = Opinion.objects.get(
            cluster=self.cluster_1, ordering_key=1
        )
        opinion_cluster2 = Opinion.objects.get(
            cluster=self.cluster_2, ordering_key=1
        )

        expected_ids = [opinion_cluster1.pk, opinion_cluster2.pk]

        self.assertEqual(
            [r["id"] for r in results],
            expected_ids,
            "Should sort by ordering_key when both documents have it",
        )

        # Test case 2: Mixed case - one result with ordering_key, one without
        full_citation = case_citation(
            volume="203",
            reporter="N.J.",
            page="92",
            index=1,
            reporter_found="N.J.",
        )

        results, citation_found = es_search_db_for_full_citation(full_citation)

        # Verify documents with ordering_key appear before those without
        opinion_cluster3 = Opinion.objects.get(
            cluster=self.cluster_3, ordering_key=1
        )
        opinion_cluster4 = Opinion.objects.get(
            cluster=self.cluster_4, ordering_key=None
        )

        expected_ids = [opinion_cluster3.pk, opinion_cluster4.pk]

        self.assertEqual(
            [r["id"] for r in results],
            expected_ids,
            "Document with ordering_key should always appear first",
        )

        # Test Case 3: No ordering_keys exist (should fall back to ID sorting)
        full_citation = case_citation(
            volume="172",
            reporter="A.3d",
            page="459",
            index=1,
            reporter_found="A.3d",
        )

        results, citation_found = es_search_db_for_full_citation(full_citation)

        opinion_cluster5 = Opinion.objects.get(
            cluster=self.cluster_5, ordering_key=None
        )
        opinion_cluster6 = Opinion.objects.get(
            cluster=self.cluster_6, ordering_key=None
        )

        expected_ids = [opinion_cluster5.pk, opinion_cluster6.pk]

        self.assertEqual(
            [r["id"] for r in results],
            expected_ids,
            "Should fall back to ID sorting when no ordering_keys exist",
        )

    def test_signal_disconnection(self) -> None:
        """Can ParentheticalGroup signals be disconnected and reconnected?"""
        # from `test_opinionscited_creation` we know that opinion5 should
        # have Parentheticals for
        opinion5 = Opinion.objects.get(cluster__pk=self.citation5.cluster_id)
        find_citations_and_parentheticals_for_opinion_by_pks(
            opinion_pks=[opinion5.pk], disable_parenthetical_groups=True
        )
        self.assertEqual(
            post_save.receivers[-1][0][0],
            "update_related_parentheticalgroup_documents_in_es_index_parentheticalgroup",
        )
        self.assertEqual(
            post_delete.receivers[-1][0][0],
            "remove_parentheticalgroup_from_es_index_parentheticalgroup",
        )
        par = Parenthetical.objects.first()
        pg = ParentheticalGroup(
            opinion=par.described_opinion,
            representative=par,
            score=0.5,
            size=1,
        )
        pg.save()
        pg_id = pg.id
        self.rebuild_index("search.ParentheticalGroup")
        try:
            ParentheticalGroupDocument.get(id=pg_id)
        except NotFoundError:
            self.fail(
                "Signal should create a ParentheticalGroupDocument on ParentheticalGroup save"
            )

        pg.delete()
        try:
            ParentheticalGroupDocument.get(id=pg_id)
            self.fail(
                "Signal should delete the ParentheticalGroupDocument on ParentheticalGroup delete"
            )
        except NotFoundError:
            pass

    def test_citation_count_not_updated(self) -> None:
        """Can we disable citation count updates?"""
        opinion5 = Opinion.objects.get(cluster__pk=self.citation5.cluster_id)
        # for a citation count to be updated, there needs to be no
        # OpinionsCited from that citing opinion
        OpinionsCited.objects.filter(citing_opinion_id=opinion5).delete()
        cited_count = OpinionCluster(
            id=self.citation2.cluster_id
        ).citation_count

        find_citations_and_parentheticals_for_opinion_by_pks(
            opinion_pks=[opinion5.pk], disable_citation_count_update=True
        )
        new_count = OpinionCluster(id=self.citation2.cluster_id).citation_count
        self.assertEqual(
            cited_count,
            new_count,
            "citation_count was update even when update was disabled",
        )

    def test_citation_string_volume(self) -> None:
        """Can we store volume numbers with letters or additional characters?"""
        self.alphanumeric_citation = CitationWithParentsFactory.create(
            volume="71A",
            reporter="A.F.T.R.2d (RIA)",
            page="3011",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=self.court_scotus),
                case_name="Foo v. Bar",
                date_filed=date(2025, 7, 31),
            ),
        )

        self.assertEqual(self.alphanumeric_citation.volume, "71A")
        self.assertEqual(
            str(self.alphanumeric_citation), "71A A.F.T.R.2d (RIA) 3011"
        )


class CitationFeedTest(ESIndexTestCase, SearchTestCase, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.rebuild_index("search.OpinionCluster")
        super().setUpTestData()
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def _tree_has_content(self, content, expected_count):
        xml_tree = etree.fromstring(content)
        count = len(
            xml_tree.xpath(
                "//a:entry", namespaces={"a": "http://www.w3.org/2005/Atom"}
            )
        )
        self.assertEqual(count, expected_count)

    async def test_basic_cited_by_feed(self) -> None:
        """Can we load the cited-by feed and does it have content?"""
        r = await self.async_client.get(
            reverse("search_feed", args=["search"]),
            {"q": f"cites:{self.opinion_1.pk}"},
        )
        self.assertEqual(r.status_code, 200)

        expected_count = 1
        self._tree_has_content(r.content, expected_count)

    async def test_unicode_content(self) -> None:
        """Does the citation feed continue working even when we have a unicode case name?"""
        new_case_name = (
            "MAC ARTHUR KAMMUELLER, \u2014 v. LOOMIS, FARGO & CO., \u2014"
        )
        await OpinionCluster.objects.filter(
            pk=self.opinion_cluster_1.pk
        ).aupdate(case_name=new_case_name)

        r = await self.async_client.get(
            reverse("search_feed", args=["search"]),
            {"q": f"cites:{self.opinion_1.pk}"},
        )
        self.assertEqual(r.status_code, 200)

        expected_count = 1
        self._tree_has_content(r.content, expected_count)


class CitationCommandTest(ESIndexTestCase, TestCase):
    """Test a variety of the ways that find_citations can be called."""

    fixtures: list = []

    @classmethod
    def setUpTestData(cls) -> None:
        cls.rebuild_index("search.OpinionCluster")
        super().setUpTestData()
        # Court
        court_scotus = CourtFactory(id="scotus")

        # Citation 1 - cited opinion
        cls.citation1 = CitationWithParentsFactory.create(
            volume="1",
            reporter="Yeates",
            page="1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                # Yeates was published from 1791 to 1808
                date_filed=date(1800, 1, 1),
            ),
        )

        # Citation 2 - citing opinion
        cls.citation2 = CitationWithParentsFactory.create(
            volume="56",
            reporter="F.2d",
            page="9",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=court_scotus),
                case_name="Foo v. Bar",
                date_filed=date.today(),  # Must be later than any cited opinion
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="Blah blah 1 Yeates 1",
                ),
            ),
        )

        # Citation 3
        cls.citation3 = CitationWithParentsFactory.create(
            volume="56",
            reporter="F.2d",
            page="11",
        )

        # Opinions IDs
        cls.opinion_id2 = Opinion.objects.get(
            cluster__pk=cls.citation2.cluster_id
        ).pk
        cls.opinion_id3 = Opinion.objects.get(
            cluster__pk=cls.citation3.cluster_id
        ).pk

        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def call_command_and_test_it(self, args):
        call_command("find_citations", *args)
        cited = Opinion.objects.get(cluster__pk=self.citation1.cluster_id)
        expected_count = 1
        self.assertEqual(
            cited.cluster.citation_count,
            expected_count,
            msg="'cited' was not updated by a citation found in 'citing', or "
            f"the citation was not found. Count was: {cited.cluster.citation_count} instead of {expected_count}",
        )

    def test_index_by_doc_id(self) -> None:
        args = [
            "--doc-id",
            f"{self.opinion_id2}",
        ]
        self.call_command_and_test_it(args)

    def test_index_by_doc_ids(self) -> None:
        args = [
            "--doc-id",
            f"{self.opinion_id3}",
            f"{self.opinion_id2}",
        ]
        self.call_command_and_test_it(args)

    def test_index_by_start_only(self) -> None:
        args = [
            "--start-id",
            f"{min(self.opinion_id2, self.opinion_id3)}",
        ]
        self.call_command_and_test_it(args)

    def test_index_by_start_and_end(self) -> None:
        args = [
            "--start-id",
            f"{min(self.opinion_id2, self.opinion_id3)}",
            "--end-id",
            f"{max(self.opinion_id2, self.opinion_id3)}",
        ]
        self.call_command_and_test_it(args)

    def test_filed_after(self) -> None:
        args = [
            "--filed-after",
            f"{OpinionCluster.objects.get(pk=self.citation2.cluster_id).date_filed - timedelta(days=1)}",
        ]
        self.call_command_and_test_it(args)

    @patch("cl.citations.tasks.queue_opinion_embeddings")
    def test_embeddings_queue_and_skip(self, queue_embeddings_mock) -> None:
        """Are embeddings queued on --queue, or skipped with --skip-embeddings?"""
        with self.subTest("default"):
            call_command(
                "find_citations",
                "--doc-id",
                f"{self.opinion_id2}",
                "--queue",
                "batch1",
            )
            queue_embeddings_mock.assert_called_once_with(
                self.opinion_id2, "batch1"
            )

        queue_embeddings_mock.reset_mock()
        # Embeddings are only queued when the HTML changes, so clear it to
        # make the flag the only reason nothing is queued.
        Opinion.objects.filter(pk=self.opinion_id2).update(
            html_with_citations=""
        )
        with self.subTest("--skip-embeddings"):
            call_command(
                "find_citations",
                "--doc-id",
                f"{self.opinion_id2}",
                "--skip-embeddings",
            )
            queue_embeddings_mock.assert_not_called()


class FindCitationsUseReplicaTest(TestCase):
    """Test the --use-replica option of find_citations."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the one opinion the command selects."""
        super().setUpTestData()
        cls.opinion = OpinionWithParentsFactory()

    def test_use_replica_selects_the_opinions_from_the_replica(self) -> None:
        """Do the count and the pk iterator read the scanning replica?"""
        reads: list[tuple[str, str]] = []
        real_count, real_iterator = QuerySet.count, QuerySet.iterator

        # The replica isn't set up in tests, so each read is noted with the
        # database it was sent to and then answered by the default database
        def count(queryset: QuerySet) -> int:
            """Note the database of a count and run it on the default."""
            reads.append(("count", queryset.db))
            return real_count(queryset.using(DEFAULT_DB_ALIAS))

        def iterator(queryset: QuerySet) -> Iterator:
            """Note the database of an iterator and run it on the default."""
            reads.append(("iterator", queryset.db))
            return real_iterator(queryset.using(DEFAULT_DB_ALIAS))

        # --all builds its query apart from the other selections
        for message, selection, disabled in [
            ("a list of opinions", {"doc_id": [self.opinion.pk]}, False),
            ("all the opinions", {"all": True}, True),
        ]:
            reads.clear()
            # The name is spelled out, rather than read from
            # REPLICA_DB_ALIAS, so the test fails if the command is pointed
            # at another replica
            with (
                self.subTest(message),
                mock.patch.dict(
                    settings.DATABASES,
                    {"scanning-replica": settings.DATABASES["default"]},
                ),
                mock.patch.object(
                    QuerySet, "count", autospec=True, side_effect=count
                ),
                mock.patch.object(
                    QuerySet, "iterator", autospec=True, side_effect=iterator
                ),
                mock.patch(
                    "cl.citations.management.commands.find_citations."
                    "find_citations_and_parentheticals_for_opinion_by_pks"
                ) as mock_task,
            ):
                call_command("find_citations", use_replica=True, **selection)
                self.assertEqual(
                    reads,
                    [
                        ("count", "scanning-replica"),
                        ("iterator", "scanning-replica"),
                    ],
                )
                mock_task.apply_async.assert_called_once_with(
                    args=([self.opinion.pk], disabled, disabled),
                    kwargs={
                        "compute_embeddings": True,
                        "embeddings_queue": "batch1",
                    },
                    queue="batch1",
                )

    def test_use_replica_needs_the_replica_database(self) -> None:
        """Is --use-replica refused where no replica is set up?"""
        with mock.patch.dict(settings.DATABASES):
            settings.DATABASES.pop(REPLICA_DB_ALIAS, None)
            with self.assertRaises(CommandError):
                call_command(
                    "find_citations",
                    doc_id=[self.opinion.pk],
                    use_replica=True,
                )


class FilterParentheticalTest(SimpleTestCase):
    def test_is_not_descriptive(self):
        fixtures = [
            "Gonzales II",
            "Third Circuit 2013",
            "3d. Cir. 1776",
            "emphasis in original",
            "quotation altered",
            "internal citations and quotations omitted",
            "citations and internal ellipses omitted",
            "quotation marks omitted; ellipses ours",
            "headings and internal quotations omitted, emphasis and citations altered",
            "plurality opinion",
            "opinion of Breyer, J.",
            "opinion of Mister Justice Black",
            "supplemental opinion",
            "majority continuance in part",
            "dicta",
            "denying cert",
            "denying certiorari",
            "as amended",
            "contra",
            "authority below",
            "statement below",
            "citing Raich v. Conzales, 123 F.3d 123 (2019)",
            "third circuit",
            "hereinafter, this rules applies.",
            "Scalia, J., concurring in the judgment",
            "Sotomayor, J., statement respecting denial of certiorari",
            "Roberts, C.J., concurring in part and dissenting in part",
            "Friendly, J., concurring in the judgment, concurring in part, and dissenting in part",
            "Scalia, J., specially concurring in the judgment on this issue",
            "en banc",
            "per curiam",
            "same",
            "standard of review",
            "opinion of O'Connor, J., respecting the granting of an injunction",
            "no",
            "n. 3",
            "No. 12-345",
            "TILA",
            "citing Jones",
            "cited in Heart of Atlanta Motel v. United States",
            "quoting Hart Steel Co. v. Railroad Supply Co., 244 U.S. 294, 299, 37 S. Ct. 506, 508, 61 L. Ed. 1148 (1917)",
            "collecting cases",
            "holding that too short",
            "First Amendment",
            "mislabeled product",
            "Section 403(d)(2)",
        ]
        for i, parenthetical_text in enumerate(fixtures):
            with self.subTest(
                f"Testing {parenthetical_text} is not descriptive...", i=i
            ):
                self.assertFalse(
                    is_parenthetical_descriptive(parenthetical_text),
                    f"Got incorrect result from is_parenthetical_descriptive for text (expected False): {parenthetical_text}",
                )

    def test_is_descriptive(self):
        fixtures = [
            "holding that 2 + 2 = 5",
            "accountant who gave lay opinion testimony might have qualified as expert",
            "where plaintif's complaint alleges facts which, if proven, would entitle plaintiff to relief under the Eighth Amendment, dismissal of complaint was inappropriate",
            "ruling that there is nothing either legal or illegal, only thinking makes it so",
            "testing that the mere presence of the word quotation doesn't get a parenthetical filtered out if it's long enough",
            '"Look on my Works, ye Mighty, and despair"',
            '"Texas does not seek to have the Court interpret the Constitution, so much as disregard it."',
            "questioning whether he who made the Lamb made thee",
            "holding that just long enough",
        ]

        for i, parenthetical_text in enumerate(fixtures):
            with self.subTest(
                f"Testing {parenthetical_text} is descriptive...", i=i
            ):
                self.assertTrue(
                    is_parenthetical_descriptive(parenthetical_text),
                    f"Got incorrect result from is_parenthetical_descriptive for text (expected True): {parenthetical_text}",
                )

    def test_clean_text(self):
        test_pairs = [
            (
                "This parenthetical is as it should be",
                "This parenthetical is as it should be",
            ),
            (
                "Does not remove part of a reporter citation. See Hurley, 583 U.S. ---",
                "Does not remove part of a reporter citation. See Hurley, 583 U.S. ---",
            ),
            (
                "Gets rid of ------- divider characters properly",
                "Gets rid of divider characters properly",
            ),
            (
                "Replaces    \n extra whitespace\r\r\r\r with a single space",
                "Replaces extra whitespace with a single space",
            ),
            (
                "Removes *389 star pagination * 456 marks in the text",
                "Removes star pagination marks in the text",
            ),
            (
                "Deals properly *123 with a mix of ---- \r\n \n ------ different issues",
                "Deals properly with a mix of different issues",
            ),
        ]

        for i, (input_text, expected_clean_text) in enumerate(test_pairs):
            with self.subTest(
                f"Testing description text cleaning for {input_text}...", i=i
            ):
                self.assertEqual(
                    clean_parenthetical_text(input_text),
                    expected_clean_text,
                    f"Got incorrect result from clean_parenthetical_text for text: {input_text}",
                )


DescriptionUtilityTestCase = tuple[tuple[str, int], tuple[str, int], int]


class DescriptionScoreTest(SimpleTestCase):
    def test_description_score_h2h(self) -> None:
        """Tests the functionality of the description utility metric by comparing its accuracy at picking the better of two descriptions (as determined by a human)."""
        minimum_accuracy = 0.9
        test_cases: list[DescriptionUtilityTestCase] = [
            (
                (
                    "holding that a State may not require a parade to include a group if the parade's organizer disagrees with the group's message",
                    110,
                ),
                (
                    "state law cannot require a parade to include a group whose message the parade's organizer does not wish to send",
                    1043,
                ),
                0,
            ),
            (
                (
                    "ruling that failure to Mirandize a witness before his confession automatically results in exclusion of the statement's use in the prosecution's case in chief",
                    15,
                ),
                (
                    'holding that statements obtained in violation of Miranda are irrebuttably presumed involuntary "for purposes of the prosecution\'s case in chief"',
                    603,
                ),
                1,
            ),
            (
                (
                    'holding that pursuant to the trial judge\'s "gatekeeping responsibility," she "must ensure that any and all scientific testimony or evidence admitted is not only relevant, but reliable"',
                    28,
                ),
                (
                    "overruling Frye",
                    48,
                ),
                0,
            ),
            (
                (
                    'discussing the legislative history to the 1986 amendments as demonstrating a congressional intent to encourage qui tam suits brought "by insiders, such as employees who come across information of fraud in the course of their employment"',
                    58,
                ),
                (
                    "detailing the history of the FCA",
                    93,
                ),
                0,
            ),
            (
                (
                    "focusing upon interstate effects",
                    45,
                ),
                (
                    "specific statutory provisions overcome inferences to contrary from general, ambiguous legislative declarations",
                    49,
                ),
                1,
            ),
            (
                (
                    "Like other sanctions, attorney's fees should not be assessed lightly or without fair notice and an opportunity for a hearing on the record",
                    18,
                ),
                (
                    "inherent power of court",
                    49,
                ),
                0,
            ),
            (
                (
                    'determining that error is not harmless if court "is left in grave doubt"',
                    9,
                ),
                (
                    'concluding that error had sufficient influence if court "is left in grave doubt"',
                    1500,
                ),
                1,
            ),
            (
                (
                    "construing Title III's requirements that the government identify probable wiretap subjects and that it give subsequent notice to those whose conversations were intercepted",
                    33,
                ),
                (
                    '"It is not a constitutional requirement that all those likely to be overheard engaging in incriminating conversations be named."',
                    472,
                ),
                0,
            ),
            (
                (
                    'holding that a defendant\'s "desire to exchange one mandatory counsel for another . . . does not signify that he was abandoning his Sixth Amendment right to have none"',
                    94,
                ),
                (
                    "right is unqualified if request made before start of trial",
                    99,
                ),
                0,
            ),
            (
                (
                    '"New York has no power to project its legislation into Vermont by regulating the price to be paid in that state for milk acquired there."',
                    956,
                ),
                (
                    'declaring that "one state in its dealings with another may not place itself in a position of economic isolation"',
                    13,
                ),
                1,
            ),
        ]
        num_correct = 0
        failed_cases = []
        for desc_a, desc_b, correct_idx in test_cases:
            score_a, score_b = (
                parenthetical_score(
                    desc[0], OpinionCluster(citation_count=desc[1])
                )
                for desc in (desc_a, desc_b)
            )
            higher_score_idx = 0 if score_a >= score_b else 1
            if higher_score_idx == correct_idx:
                num_correct += 1
            else:
                failed_cases.append((desc_a, desc_b, correct_idx))
        actual_accuracy = num_correct / len(test_cases)
        self.assertGreaterEqual(
            actual_accuracy,
            minimum_accuracy,
            f"Description score head-to-head test failed because the accuracy was below the required threshold. Failed test cases: {self._print_failed_cases(failed_cases)}",
        )

    def test_handles_zero_citation_count(self):
        # Just a basic smoke test to ensure it doesn't blow up when the citation count is 0
        cluster = OpinionCluster(citation_count=0)
        result = parenthetical_score(
            "some parenthetical, it's not important what", cluster
        )
        self.assertGreater(result, 0)

    def _print_failed_cases(
        self, failed_cases: list[DescriptionUtilityTestCase]
    ) -> str:
        output = ""
        for case in failed_cases:
            output += f"\nDescription 0: {case[0]}\nDescription 1: {case[1]}\nExpected Winner: {case[2]}\n"
        return output


@dataclass(frozen=True)
class DummyParenthetical:
    """A simple dummy version of the Parenthetical class that doesn't require describing_opinion and described_opinion, and is hashable. It is useful for testing GroupParenthetical functionality."""

    id: int
    text: str
    score: float

    def __hash__(self):
        return self.id

    def __str__(self):
        return str(self.id)

    def __repr__(self):
        return str(self.id)


class GroupParentheticalsTest(SimpleTestCase):
    def test_get_parenthetical_groups(self):
        """Test whether get_parenthetical_groups correctly sub-divides a given list of parentheticals into clusters of parentheticals that are textually similar to each other."""
        expected_groups = [
            (
                [
                    DummyParenthetical(
                        text='Holding that inmate must establish actual injury, rather than "theoretical deficiency" with legal library or legal assistance program to state constitutional claim for interference with access to courts',
                        id=0,
                        score=0,
                    ),
                    DummyParenthetical(
                        text="Holding that a prisoner must show an actual injury to state a claim for denial of access to courts",
                        id=1,
                        score=0,
                    ),
                ],
                [
                    DummyParenthetical(
                        text="Holding further that the legal claim affected must be one that either directly or collaterally attacks plaintiff’s conviction or sentence, or one that challenges the conditions of his confinement",
                        id=2,
                        score=0,
                    )
                ],
            ),
            (
                [
                    DummyParenthetical(
                        text="Reiterating that the Excessive Fines Clause has its 13 roots in the Magna Carta, which “required that economic sanctions ‘be proportioned to the wrong’ and ‘not be so large as to deprive [an offender] of his livelihood’”",
                        id=3,
                        score=0,
                    )
                ],
            ),
            (
                [
                    DummyParenthetical(
                        text='Finding that forfeitures are fines "if they constitute punishment for an offense"',
                        id=4,
                        score=0,
                    ),
                ],
                [
                    DummyParenthetical(
                        text="Despite differing facts emphasized by the majority and dissent, the majority held that “Respondent’s crime was solely a reporting offense”",
                        id=5,
                        score=0,
                    ),
                ],
                [
                    DummyParenthetical(
                        text="“[D]espite the differences between restitution and a traditional fine, restitution still implicates the prosecutorial powers of government[.]”",
                        id=6,
                        score=0,
                    ),
                ],
            ),
            (
                [
                    DummyParenthetical(
                        text="Finding valid a federal law criminalizing the destruction or mutilation of a draft registration against a First Amendment challenge",
                        id=10,
                        score=0,
                    ),
                ],
                [
                    DummyParenthetical(
                        text="Applying medium scrutiny test to state action having an incidental effect on right to free expression ",
                        id=11,
                        score=0,
                    )
                ],
            ),
            (
                [
                    DummyParenthetical(
                        text="The loss of First Amendment freedoms, for even minimal period of time, unquestionably constitutes irreparable injury.",
                        id=11,
                        score=0,
                    ),
                    DummyParenthetical(
                        text="The loss of First Amendment freedoms, for even minimal period of time, unquestionably constitutes irreparable injury.",
                        id=12,
                        score=0,
                    ),
                    DummyParenthetical(
                        text="The loss of First Amendment freedoms, for even minimal period of time, unquestionably constitutes irreparable injury.",
                        id=13,
                        score=0,
                    ),
                ],
                [
                    DummyParenthetical(
                        text=" Holding public employees could not be fired because of their politics unless they held “policymaking” or “confidential” positions ",
                        id=14,
                        score=0,
                    ),
                ],
            ),
        ]
        for i, groups in enumerate(expected_groups):
            with self.subTest(f"Testing {groups} are grouped correctly.", i=i):
                # `groups` has the parentheticals divided into the correct groups.
                # We flatten it into a single list and see if the algorithm
                # comes up with the same groupings when we pass it the flat list
                flat = list(itertools.chain.from_iterable(groups))
                output_groups = compute_parenthetical_groups(flat)
                output_sets = frozenset(
                    [frozenset(pg.parentheticals) for pg in output_groups]
                )
                input_sets = frozenset([frozenset(g) for g in groups])
                self.assertEqual(
                    input_sets,
                    output_sets,
                    f"Got incorrect result from get_parenthetical_groups for: {groups}",
                )

    def test_get_representative_parenthetical(self):
        """Tests whether get_representative parenthetical identifies the correct parenthetical as the most representative of the given list of parentheticals based on its similarity to others and descriptiveness score."""
        simgraph = {
            "0": ["3"],
            "1": ["2", "3", "7"],
            "2": ["1"],
            "3": ["0", "1"],
            "4": ["5"],
            "5": ["4"],
            "6": [],
            "7": ["1"],
        }

        parentheticals = [
            DummyParenthetical(id=0, text="par0", score=1),
            DummyParenthetical(id=1, text="par1", score=1),
            DummyParenthetical(id=2, text="par2", score=1),
            DummyParenthetical(id=3, text="par3", score=1),
            DummyParenthetical(id=4, text="par4", score=1),
            DummyParenthetical(id=5, text="par5", score=1),
            DummyParenthetical(id=6, text="par6", score=1),
            DummyParenthetical(id=7, text="par7", score=1),
        ]
        # Test pair format:
        # (
        #   (list of parentheticals to find the most representative one from, similarity graph),
        #   correct representative parenthetical
        #  )
        test_pairs = [
            ((parentheticals[0:3], simgraph), parentheticals[0]),
            ((parentheticals[0:6], simgraph), parentheticals[1]),
            ((parentheticals[0:1], simgraph), parentheticals[0]),
            ((parentheticals[7:], simgraph), parentheticals[7]),
        ]

        for i, (
            (parentheticals_to_test, simgraph_to_test),
            representative,
        ) in enumerate(test_pairs):
            with self.subTest(
                "Testing that representative connected parenthetical is selected correctly.",
                i=i,
            ):
                self.assertEqual(
                    get_representative_parenthetical(
                        parentheticals_to_test, simgraph_to_test
                    ),
                    representative,
                    f"Got incorrect result from get_best_parenthetical_of_group for text (expected {representative}): {(parentheticals_to_test, simgraph_to_test)}",
                )

    def test_get_parenthetical_tokens(self):
        """Tests whether get_parenthetical_tokens correctly converts the text of a parenthetical to a list of tokens."""
        test_pairs = [
            (
                "Concluding that a TDCA claim failed because the plaintiffs always knew the answers to those questions",
                [
                    "tdca",
                    "claim",
                    "fail",
                    "plaintiff",
                    "alway",
                    "knew",
                    "answer",
                    "question",
                ],
            ),
            (
                "Holding that in ruling upon an RCFC 12(b)(6) motion, the Court must accept as true the undisputed factual allegations in the complaint",
                [
                    "rule",
                    "upon",
                    "rcfc",
                    "12b6",
                    "motion",
                    "court",
                    "must",
                    "accept",
                    "true",
                    "undisput",
                    "factual",
                    "alleg",
                    "complaint",
                ],
            ),
            ("", []),
        ]
        for i, (parenthetical_text, tokens) in enumerate(test_pairs):
            with self.subTest(
                f"Testing {parenthetical_text} is tokenized correctly.", i=i
            ):
                self.assertEqual(
                    get_parenthetical_tokens(parenthetical_text),
                    tokens,
                    f"Got incorrect result from get_parnethetical_tokens for text (expected {tokens}): {parenthetical_text}",
                )

    def test_get_graph_component(self):
        """Tests whether get_graph_component correctly identifies the full "connected component" of a given node in the graph (i.e. a list of itself plus any nodes directly or indirectly connected to it)."""
        test_pairs = [
            (("1", {"1": []}, set()), ["1"]),
            (("1", {"1": ["2"], "2": "1", "3": []}, set()), ["1", "2"]),
            (
                (
                    "1",
                    {
                        "1": ["2", "3"],
                        "2": "1",
                        "3": ["1"],
                        "4": ["5"],
                        "5": ["4"],
                    },
                    set(),
                ),
                ["1", "2", "3"],
            ),
            (
                (
                    "2",
                    {
                        "1": ["2", "3"],
                        "2": "1",
                        "3": ["1"],
                        "4": ["5"],
                        "5": ["4"],
                    },
                    set(),
                ),
                ["1", "2", "3"],
            ),
            (
                (
                    "3",
                    {
                        "1": ["2", "3"],
                        "2": "1",
                        "3": ["1"],
                        "4": ["5"],
                        "5": ["4"],
                    },
                    set(),
                ),
                ["1", "2", "3"],
            ),
        ]
        for i, (inputs, output) in enumerate(test_pairs):
            with self.subTest(
                f"Testing {inputs} connections are recognized correctly.", i=i
            ):
                self.assertEqual(
                    sorted(get_graph_component(*inputs)),
                    sorted(output),
                    f"Got incorrect result from get_graph_component for inputs (expected {output}): {inputs}",
                )


@patch(
    "cl.api.utils.CitationCountRateThrottle.get_cache_key_for_citations",
    return_value="citations_tests",
)
class CitationLookUpApiTest(SearchTestCase, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        UserProfileWithParentsFactory.create(
            user__username="citation-user",
            user__password=make_password("password"),
        )
        super().setUpTestData()

    @async_to_sync
    async def setUp(self) -> None:
        await self.async_client.alogin(
            username="citation-user", password="password"
        )
        await default_cache.adelete_many(
            ["citations_tests", "citation_throttle_test"]
        )

    async def test_can_handle_requests_with_no_citation_or_reporter(
        self, cache_key_mock
    ):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"})
        )
        j = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "Either 'text' or 'reporter' is required",
            j["non_field_errors"][0],
        )

    async def test_can_handle_requests_with_only_reporter(
        self, cache_key_mock
    ):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "ark"},
        )
        j = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "This field is required",
            j["volume"][0],
        )
        self.assertIn(
            "This field is required",
            j["page"][0],
        )

    async def test_can_handle_requests_with_big_pieces_of_text(
        self, cache_key_mock
    ):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "test" * 17_000},
        )
        j = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "Ensure this field has no more than 64000 characters.",
            j["text"][0],
        )

    async def test_can_handle_random_text_as_a_citation(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "this is a text"},
        )
        data = json.loads(r.content)
        # The response should be an empty json object and a success HTTP code.
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

    async def test_can_handle_invalid_text_citations(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "Maryland Code, Criminal Law § 11-208"},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "§ 97-29-63"},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

    async def test_can_filter_non_case_law_citations(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            # Journal Citation
            {
                "text": (
                    "The Structural Constitution: Unitary Executive, Plural"
                    " Judiciary, 105 Harv. L. Rev. 1155, 1158 (1992)."
                )
            },
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            # two Journal Citations and one opinion citation
            {
                "text": (
                    "Frank H. Easterbrook, Substance and Due Process, 1982 Sup."
                    " Ct. Rev. 85, 114. Kootenai Env't All., Inc. v. Panhandle"
                    " Yacht Club, Inc., 671 P.2d 1085 (Idaho 1983). Naomi R."
                    " Cahn, Civil Images of Battered Women: The Impact of"
                    " Domestic Violence on Child Custody Decisions, 44 Vand."
                    " L. Rev. 1041 (1991)."
                )
            },
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "671 P.2d 1085")

    async def test_can_filter_out_citation_with_no_volume(
        self, cache_key_mock
    ):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "Thomp. Cas., 21"},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            # two Journal Citations and one opinion citation
            {
                "text": (
                    "Perlman v. Swiss Bank Corp. Comprehensive Disability Prot."
                    " Plan, 979 F. Supp. 726 (N.D. Ill. 1997). Thomp. Cas., 21"
                )
            },
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "979 F. Supp. 726")

    async def test_can_filter_out_citation_with_no_page(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": "592 U.S. _"},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)

        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            # two Journal Citations and one opinion citation
            {"text": "592 U.S. __, 141 S. Ct. 1017"},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "141 S. Ct. 1017")

    async def test_can_handle_invalid_reporter(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {
                "reporter": "bad-reporter",
                "volume": "1",
                "page": "1",
            },
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)

        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "1 bad-reporter 1")
        self.assertEqual(first_citation["status"], HTTPStatus.BAD_REQUEST)
        self.assertEqual(
            first_citation["error_message"],
            "Unable to find reporter with abbreviation of 'bad-reporter'",
        )
        # The normalized citations list is empty because the reporter is invalid
        self.assertEqual(len(first_citation["normalized_citations"]), 0)

    async def test_can_handle_ambiguous_reporter_variations(
        self, cache_key_mock
    ) -> None:
        handy_citation = await sync_to_async(
            CitationWithParentsFactory.create
        )(volume="1", reporter="Handy", page="150", type=1)
        haw_citation = await sync_to_async(CitationWithParentsFactory.create)(
            volume="1", reporter="Haw.", page="150", type=1
        )
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {
                "reporter": "H.",
                "volume": "1",
                "page": "150",
            },
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "1 H. 150")
        self.assertEqual(first_citation["status"], HTTPStatus.MULTIPLE_CHOICES)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 3)
        for citation in normalized_citations:
            self.assertIn(
                citation,
                [str(handy_citation), str(haw_citation), "1 Hill 150"],
            )

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 2)
        for cluster in clusters:
            self.assertIn(
                cluster["absolute_url"],
                [
                    handy_citation.cluster.get_absolute_url(),
                    haw_citation.cluster.get_absolute_url(),
                ],
            )

    async def test_can_handle_invalid_page_number(
        self, cache_key_mock
    ) -> None:
        """Do we fail gracefully with invalid page numbers?"""
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {
                "reporter": "f2d",
                "volume": "1",
                "page": "asdf",
            },
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "1 f2d asdf")
        self.assertEqual(first_citation["status"], HTTPStatus.NOT_FOUND)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 1)
        self.assertEqual(normalized_citations[0], "1 F.2d asdf")
        self.assertIn("Citation not found:", first_citation["error_message"])

    async def test_can_match_citation_with_reporter_volume_page(
        self, cache_key_mock
    ):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "f2d", "volume": "56", "page": "9"},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "56 f2d 9")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 1)

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"],
            self.opinion_cluster_2.get_absolute_url(),
        )

        # Here opinion cluster 2 has the citation 56 F.2d 9, but the
        # HTML with citations contains star pagination for pages 9 and 10.
        # This tests if we can find opinion cluster 2 with page 9 and 10
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "f2d", "volume": "56", "page": "10"},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "56 f2d 10")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"],
            self.opinion_cluster_2.get_absolute_url(),
        )

    async def test_can_handle_page_as_a_number(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "f2d", "volume": "56", "page": 9},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "56 f2d 9")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 1)
        self.assertEqual(normalized_citations[0], "56 F.2d 9")

    async def test_can_handle_reporter_typos(self, cache_key_mock):
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "F2d", "volume": "56", "page": "9"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "56 F2d 9")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 1)
        self.assertEqual(normalized_citations[0], "56 F.2d 9")

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"],
            self.opinion_cluster_2.get_absolute_url(),
        )

        # Introduce a space into the reporter
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"reporter": "f 2d", "volume": "56", "page": "9"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "56 f 2d 9")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)

        normalized_citations = first_citation["normalized_citations"]
        self.assertEqual(len(normalized_citations), 1)
        self.assertEqual(normalized_citations[0], "56 F.2d 9")

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"],
            self.opinion_cluster_2.get_absolute_url(),
        )

    async def test_can_handle_full_citation_within_text(
        self, cache_key_mock
    ) -> None:
        """Do we get redirected to the correct URL when we pass in a full citation?"""
        text_citation = (
            "Reference to Lissner v. Saad, 56 F.2d 9 11 (1st Cir. 2015)"
        )
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": text_citation},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(
            first_citation["citation"],
            "56 F.2d 9",
        )
        self.assertEqual(first_citation["status"], HTTPStatus.OK)
        self.assertEqual(first_citation["start_index"], 30)
        self.assertEqual(first_citation["end_index"], 39)

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"],
            self.opinion_cluster_2.get_absolute_url(),
        )

    async def test_can_extract_all_citations_within_text(
        self, cache_key_mock
    ) -> None:
        la_rue_citation = await sync_to_async(
            CitationWithParentsFactory.create
        )(volume="139", reporter="U.S.", page="601", type=1)

        text_citation = (
            "the majority of the court was of opinion that the transfer of the "
            "Martin device to windmills for the purpose named in the patent "
            "involved invention within the cases of the Western Electric Co. v. "
            "La Rue, 139 U.S. 601; Crane v. Price, Webster's Pat. Cases, 393, "
            "and Potts v. Creager, 155 U.S. 597."
        )

        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": text_citation},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        # the response should include two citations ("139 U.S. 601"
        # and "155 U.S. 597")
        self.assertEqual(len(data), 2)

        first_citation = data[0]
        self.assertEqual(first_citation["citation"], "139 U.S. 601")
        self.assertEqual(first_citation["status"], HTTPStatus.OK)
        self.assertEqual(first_citation["start_index"], 204)
        self.assertEqual(first_citation["end_index"], 216)

        clusters = first_citation["clusters"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(
            clusters[0]["absolute_url"], la_rue_citation.get_absolute_url()
        )

        second_citation = data[1]
        self.assertEqual(second_citation["citation"], "155 U.S. 597")
        self.assertEqual(second_citation["status"], HTTPStatus.NOT_FOUND)
        self.assertEqual(second_citation["start_index"], 283)
        self.assertEqual(second_citation["end_index"], 295)

        clusters = second_citation["clusters"]
        self.assertEqual(len(clusters), 0)

    @override_settings(MAX_CITATIONS_PER_REQUEST=10)
    async def test_can_look_up_max_citations_per_request(
        self, cache_key_mock
    ) -> None:
        ten_citations = "56 F.2d 9, " * 10
        text_citation = f"{ten_citations} 139 U.S. 601, 155 U.S. 597"
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": text_citation},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = json.loads(r.content)
        self.assertEqual(len(data), 12)

        # This test limits citations to a maximum of 10 per request.
        # Citations exceeding this limit will still be included in the response
        # but will be marked with an error message and a status code of 429
        # (Too Many Requests).
        second_to_last_citation = data[-2]
        self.assertEqual(second_to_last_citation["citation"], "139 U.S. 601")
        self.assertEqual(
            second_to_last_citation["status"], HTTPStatus.TOO_MANY_REQUESTS
        )
        self.assertEqual(
            second_to_last_citation["error_message"],
            "Too many citations requested.",
        )

        last_citation = data[-1]
        self.assertEqual(last_citation["citation"], "155 U.S. 597")
        self.assertEqual(last_citation["status"], HTTPStatus.TOO_MANY_REQUESTS)
        self.assertEqual(
            last_citation["error_message"], "Too many citations requested."
        )

    @patch(
        "cl.api.utils.CitationCountRateThrottle.get_citations_rate",
        return_value=["20/m"],
    )
    async def test_can_throttle_user_when_querying_exact_rate_limit(
        self, get_rate_mock, throttle_logic_mock
    ) -> None:
        throttle_logic_mock.return_value = "citation_throttle_test"
        # Throttle users for 1 minute if they query for the exact number of
        # citations allowed by the rate limit.
        test_date = datetime(1970, 1, 1, 0, 0, tzinfo=UTC)
        with time_machine.travel(test_date, tick=False) as traveler:
            ten_citations = "56 F.2d 9, " * 10
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": ten_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 10)

            # Ten more citations, This request should be allowed
            traveler.shift(timedelta(seconds=5))
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": ten_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 10)

            # This request must not be allowed.
            # User has reached the maximum number of citations allowed by the
            # rate limit. Access will be restored one minute after the first
            # request.
            traveler.shift(timedelta(seconds=10))
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": ten_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)
            data = json.loads(r.content)

            expected_time = test_date + timedelta(minutes=1)
            self.assertEqual(data["wait_until"], expected_time.isoformat())

    @patch(
        "cl.api.utils.CitationCountRateThrottle.get_citations_rate",
        return_value=["20/m"],
    )
    async def test_can_throttle_user_exceeding_citation_limit_by_small_number(
        self, get_rate_mock, throttle_logic_mock
    ) -> None:
        throttle_logic_mock.return_value = "citation_throttle_test"
        test_date = datetime(1970, 1, 1, 0, 1, tzinfo=UTC)
        with time_machine.travel(test_date, tick=False) as traveler:
            fifteen_citations = "56 F.2d 9, " * 15
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": fifteen_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 15)

            # fifteen more citations, This request should be allowed but the user
            # will be throttle after making this request.
            traveler.shift(timedelta(seconds=5))
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": fifteen_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 15)

            # This request must be rate limited. User has exceeded the lookup
            # limit of 20 citations per minute with 30 citations. They must
            # wait for previous requests to expire to free up citations in
            # history. The first request(oldest one) added 15 citations to
            # the cache, once this request is expire the user should be allowed
            # to use the API again.
            traveler.shift(timedelta(seconds=5))
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": fifteen_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)
            data = json.loads(r.content)
            expected_time = test_date + timedelta(minutes=1)
            self.assertEqual(data["wait_until"], expected_time.isoformat())

        test_date = datetime(1970, 1, 1, 0, 2, tzinfo=UTC)
        with time_machine.travel(test_date, tick=False) as traveler:
            fifteen_citations = "56 F.2d 9, " * 15
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": fifteen_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 15)

            # twenty more citations, ten seconds after the first one. This
            # request should be allowed but the user will be throttle after
            # making this request.
            traveler.shift(timedelta(seconds=15))
            twenty_citations = "56 F.2d 9, " * 20
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": twenty_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 20)

            # This request must be rate limited. User has exceeded the lookup
            # limit of 20 citations per minute with 35 citations. They must
            # wait for previous requests to expire to free up citations in
            # history. The first request(oldest one) added 15 citations to the
            # cache. However, even if this request expires, it will leave 20
            # citations in history. This means the user need to wait for the
            # second request to expire before making further requests.
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": fifteen_citations},
            )
            self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)
            data = json.loads(r.content)
            expected_time = (
                test_date + timedelta(minutes=1) + timedelta(seconds=15)
            )
            self.assertEqual(data["wait_until"], expected_time.isoformat())

    @patch(
        "cl.api.utils.CitationCountRateThrottle.get_citations_rate",
        return_value=["20/m"],
    )
    async def test_can_throttle_user_exceeding_citation_limit_by_big_margin(
        self, get_rate_mock, throttle_logic_mock
    ) -> None:
        throttle_logic_mock.return_value = "citation_throttle_test"
        # throttle users that exceeds the max number of citations by a
        # significant margin.
        test_date = datetime(1970, 1, 1, 4, 0, tzinfo=UTC)
        with time_machine.travel(test_date, tick=False):
            sixty_citations = "56 F.2d 9, " * 60
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": sixty_citations},
            )

            self.assertEqual(r.status_code, HTTPStatus.OK)
            data = json.loads(r.content)
            self.assertEqual(len(data), 60)

            # This test only allows 20 citations per minute, but the last request
            # had 60. This request must be rate limited.
            ten_citations = "56 F.2d 9, " * 10
            r = await self.async_client.post(
                reverse("citation-lookup-list", kwargs={"version": "v3"}),
                {"text": ten_citations},
            )

            self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)
            data = json.loads(r.content)
            self.assertEqual(
                data["error_message"],
                "Too many requests (allowed rate: 20/m).",
            )
            # User throttled for 3 minutes because the request contained 3
            # times the allowed number of citations.
            expected_time = test_date + timedelta(minutes=3)
            self.assertEqual(data["wait_until"], expected_time.isoformat())

    async def test_can_filter_out_citation_with_string_volume(
        self, cache_key_mock
    ):
        """Can we filter using a citation with a character in the volume?"""
        r = await self.async_client.post(
            reverse("citation-lookup-list", kwargs={"version": "v3"}),
            {"text": ("71A A.F.T.R.2d (RIA) 4660")},
        )

        data = json.loads(r.content)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 1)

        first_citation = data[0]
        self.assertEqual(
            first_citation["citation"], "71A A.F.T.R.2d (RIA) 4660"
        )


class UnmatchedCitationTest(TransactionTestCase):
    """Test UnmatchedCitation model and related logic."""

    # this will produce 6 citations: 5 FullCase and 1 Id
    # last 2 should be ignored:
    # the last cite has a null page and would cause an error when storing
    plain_text = """
    0-index 62 Tex. Sup. Ct. J. 313 (Jan. 18, 2019).
    1-index Frost Natl Bank v. Fernandez, 315 S.W.3d 494, 508 (Tex. 2010) (citation omitted);
    2-index Valence Operating Co. v. Dorsett, 164 S.W.3d 656, 661 (Tex. 2005) (citation omitted).
    3-index the fact that State Farm complied with the Insurance Code . . . . Id.
    4-index 182 A.3d ____________________________________________
    """
    eyecite_citations = get_citations(
        plain_text, tokenizer=HYPERSCAN_TOKENIZER
    )
    # select one to mark as ambiguous; as happens on the resolution flow
    # to MULTIPLE_RESOURCE_MATCH citations
    ambiguous_citations = [eyecite_citations.pop(2)]
    setattr(ambiguous_citations[0], MULTIPLE_MATCHES_FLAG, True)
    cluster = None
    opinion: Opinion

    def setUp(self) -> None:
        self.cluster = OpinionClusterWithChildrenAndParentsFactory()
        self.opinion = self.cluster.sub_opinions.all()[0]

    def test_1st_creation(self) -> None:
        """Can we save unmatched citations?"""
        handle_unmatched_citations(
            self.opinion, self.eyecite_citations + self.ambiguous_citations, {}
        )
        unmatched_citations = list(
            UnmatchedCitation.objects.filter(citing_opinion=self.opinion).all()
        )
        self.assertEqual(
            len(unmatched_citations),
            3,
            "Incorrect number of citations saved",
        )
        self.assertTrue(
            unmatched_citations[1].court_id == "tex",
            "court_id was not saved",
        )
        self.assertTrue(
            unmatched_citations[0].year == 2019, "year was not saved"
        )
        self.assertEqual(
            unmatched_citations[-1].status,
            UnmatchedCitation.FAILED_AMBIGUOUS,
            "ambiguous UnmatchedCitation was not marked properly",
        )

        # Test signal on matching Citation created
        unmatched_citation = UnmatchedCitation.objects.first()
        Citation.objects.create(
            cluster=self.cluster,
            reporter=unmatched_citation.reporter,
            volume=unmatched_citation.volume,
            page=unmatched_citation.page,
            type=unmatched_citation.type,
        )

        unmatched_citation.refresh_from_db()
        self.assertTrue(
            unmatched_citation.status == UnmatchedCitation.FOUND,
            "`update_unmatched_citation` was not executed on post_save signal",
        )

        # Simulate that only 1 citation was resolved
        citation_resolutions = {1: [self.eyecite_citations[0]]}

        should_resolve = UnmatchedCitation.objects.first()
        should_not_resolve = UnmatchedCitation.objects.last()
        should_not_resolve.status = UnmatchedCitation.FOUND
        should_not_resolve.save()

        found_count = UnmatchedCitation.objects.filter(
            status=UnmatchedCitation.FOUND
        ).count()
        self.assertTrue(
            found_count == 2,
            f"There should be 2 found UnmatchedCitations, there are {found_count}",
        )
        existing_unmatched_citations = list(
            self.opinion.unmatched_citations.all()
        )
        resolved_citations = {
            c.matched_text() for v in citation_resolutions.values() for c in v
        }
        update_unmatched_citations_status(
            resolved_citations, existing_unmatched_citations
        )
        should_resolve.refresh_from_db()
        should_not_resolve.refresh_from_db()

        self.assertTrue(
            should_resolve.status == UnmatchedCitation.RESOLVED,
            f"UnmatchedCitation.status should be UnmatchedCitation.RESOLVED, is {should_resolve.status}",
        )
        self.assertTrue(
            should_not_resolve.status == UnmatchedCitation.FAILED,
            f"UnmatchedCitation.status should be UnmatchedCitation.FAILED is {should_not_resolve.status}",
        )

    def test_self_citation(self) -> None:
        """Can we prevent a self citation being stored as UnmatchedCitation?"""
        cluster = OpinionClusterWithChildrenAndParentsFactory()
        CitationWithParentsFactory.create(
            volume="948",
            reporter="F.3d",
            page="593",
            cluster=cluster,
        )
        eyecite_citations = get_citations(
            "something... 948 F.3d 593 something more...",
            tokenizer=HYPERSCAN_TOKENIZER,
        )
        opinion = cluster.sub_opinions.first()
        handle_unmatched_citations(opinion, eyecite_citations, {})
        count = UnmatchedCitation.objects.filter(
            citing_opinion=opinion
        ).count()
        self.assertEqual(
            count, 0, "Self-cite has been stored as UnmatchedCitation"
        )

    def test_saving_non_standard_year_format(self) -> None:
        """Can we prevent crash with atypical year format?"""
        cluster = OpinionClusterWithChildrenAndParentsFactory()
        eyecite_citations = get_citations(
            """2018 WL 1915078, at *2 (Mass. 1993-94).""",
            tokenizer=HYPERSCAN_TOKENIZER,
        )
        opinion = cluster.sub_opinions.first()
        handle_unmatched_citations(opinion, eyecite_citations, {})
        unmatched_citations = list(
            UnmatchedCitation.objects.filter(citing_opinion=opinion).all()
        )
        self.assertEqual(
            len(unmatched_citations),
            1,
            "Incorrect number of citations saved",
        )

    def test_saving_volume_string(self) -> None:
        """Can we save volume numbers with letters or additional characters?"""
        cluster = OpinionClusterWithChildrenAndParentsFactory()
        eyecite_citations = get_citations(
            """71A A.F.T.R.2d (RIA) 3011""",
            tokenizer=HYPERSCAN_TOKENIZER,
        )
        opinion = cluster.sub_opinions.first()
        handle_unmatched_citations(opinion, eyecite_citations, {})
        unmatched_citations = list(
            UnmatchedCitation.objects.filter(citing_opinion=opinion).all()
        )
        self.assertEqual(
            len(unmatched_citations),
            1,
            "Incorrect number of citations saved",
        )
        self.assertEqual(
            str(unmatched_citations[0]), "71A A.F.T.R.2d (RIA) 3011"
        )


class TasksTest(TestCase):
    """Test citations tasks."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()

        cls.ca_court = CourtFactory(id="ca")

        cls.opinion_1 = OpinionWithChildrenFactory(
            plain_text="Sample text 1",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.ca_court),
                case_name="Opinion 1",
                date_filed=date(2025, 4, 25),
            ),
        )

        cls.opinion_2 = OpinionWithChildrenFactory(
            plain_text="Sample text 2",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.ca_court),
                case_name="Opinion 2",
                date_filed=date(2025, 4, 26),
            ),
        )
        cls.opinion_3 = OpinionWithChildrenFactory(
            plain_text="Sample text 3",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=cls.ca_court),
                case_name="Opinion 3",
                date_filed=date(2025, 4, 27),
            ),
        )

    @patch(
        "cl.citations.tasks.store_opinion_citations_and_update_parentheticals"
    )
    @patch("celery.app.task.Task.retry", side_effect=Retry())
    def test_operational_error_does_not_cause_recursion(
        self, mock_retry, mock_store
    ):
        """Ensure retry of failed opinion ids by OperationalError triggers retry but does not cause recursion."""
        # Simulate every call raises OperationalError
        mock_store.side_effect = OperationalError()

        # Call the task once, it should raise Retry. percolate_opinion is
        # passed positionally, as the scrapers do.
        with self.assertRaises(Retry):
            find_citations_and_parentheticals_for_opinion_by_pks.apply(
                args=(
                    [self.opinion_1.id, self.opinion_2.id],
                    False,
                    False,
                    True,
                ),
                kwargs={
                    "compute_embeddings": False,
                    "embeddings_queue": "batch1",
                },
                throw=True,
            )

        # Confirm retry was triggered once with the batch of ids
        mock_retry.assert_called_once()
        retry_args = mock_retry.call_args.kwargs

        self.assertIsInstance(retry_args["exc"], OperationalError)
        self.assertEqual(
            sorted(retry_args["args"][0]),
            sorted([self.opinion_1.id, self.opinion_2.id]),
        )
        self.assertEqual(len(retry_args["args"]), 1)
        self.assertEqual(
            retry_args["kwargs"],
            {
                "disable_parenthetical_groups": False,
                "disable_citation_count_update": False,
                "percolate_opinion": True,
                "compute_embeddings": False,
                "embeddings_queue": "batch1",
            },
        )

        self.assertEqual(retry_args["countdown"], 5)

    @patch("celery.app.task.Task.retry", side_effect=Retry())
    @patch(
        "cl.citations.tasks.store_opinion_citations_and_update_parentheticals"
    )
    def test_operational_error_accumulates_failed_ids_and_retries_together(
        self, mock_store, mock_retry
    ):
        """Ensure multiple OperationalError cases are retried in batch with self.retry."""

        def side_effect(opinion, *_):
            """Mocks store_opinion_citations_and_update_parentheticals call Simulates a failure for opinion_1 and opinon_3.

            Args:
                opinion: The opinion object being processed
                *_: Ignored positional arguments passed by the task

            Returns:
                None for all other opinions to simulate success
            """
            if opinion.id in [self.opinion_2.id, self.opinion_3.id]:
                raise OperationalError()
            return

        mock_store.side_effect = side_effect

        with self.assertRaises(Retry):
            find_citations_and_parentheticals_for_opinion_by_pks.apply(
                args=(
                    [self.opinion_1.id, self.opinion_2.id, self.opinion_3.id],
                    False,
                    False,
                ),
                throw=True,
            )

        called_args = mock_retry.call_args.kwargs

        self.assertEqual(called_args["countdown"], 5)
        self.assertIsInstance(called_args["exc"], OperationalError)
        self.assertEqual(
            set(called_args["args"][0]),
            {self.opinion_2.id, self.opinion_3.id},
            "Should retry only failed opinion IDs",
        )

    @patch("cl.lib.es_signal_processor.update_es_document")
    @patch("cl.citations.tasks.queue_opinion_embeddings")
    def test_only_html_with_citations_is_saved(
        self, queue_embeddings_mock, update_es_document_mock
    ) -> None:
        """Is only `html_with_citations` written, and are embeddings queued?"""
        opinion = OpinionWithChildrenFactory(
            plain_text="Some text without citations.",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=self.ca_court),
            ),
        )
        date_modified = opinion.date_modified
        # Another process changes the opinion after the task loaded it.
        Opinion.objects.filter(pk=opinion.pk).update(per_curiam=True)
        events = apps.get_model("search", "OpinionEvent").objects
        event_count = events.filter(pgh_obj_id=opinion.pk).count()

        store_opinion_citations_and_update_parentheticals(
            opinion, embeddings_queue="batch1"
        )

        update_es_document_mock.si.assert_not_called()
        opinion.refresh_from_db()
        self.assertIn(
            "Some text without citations.", opinion.html_with_citations
        )
        self.assertGreater(opinion.date_modified, date_modified)
        self.assertTrue(
            opinion.per_curiam, "The update overwrote another column."
        )
        # pghistory skips updates that only change excluded or auto fields
        # (`html_with_citations`, `date_modified`), as it did with save().
        self.assertEqual(
            events.filter(pgh_obj_id=opinion.pk).count(), event_count
        )
        queue_embeddings_mock.assert_called_once_with(opinion.pk, "batch1")

    @patch("cl.citations.tasks.queue_opinion_embeddings")
    def test_embeddings_only_queued_when_html_changes(
        self, queue_embeddings_mock
    ) -> None:
        """Does a re-run over the same text skip the embeddings?"""
        opinion = OpinionWithChildrenFactory(
            plain_text="Some text without citations.",
            cluster=OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=self.ca_court),
            ),
        )
        store_opinion_citations_and_update_parentheticals(opinion)
        queue_embeddings_mock.assert_called_once_with(opinion.pk, None)

        queue_embeddings_mock.reset_mock()
        opinion.refresh_from_db()
        store_opinion_citations_and_update_parentheticals(opinion)
        queue_embeddings_mock.assert_not_called()

    @override_settings(ENABLE_EMBEDDING_COMPUTATION=True)
    def test_queue_opinion_embeddings_routing(self) -> None:
        """Are the computation and ES update routed to the right queues?"""
        for queue in ("batch1", None):
            with (
                self.subTest(queue=queue),
                patch("cl.search.tasks.chain") as chain_mock,
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    queue_opinion_embeddings(self.opinion_1.pk, queue)

                compute_sig, index_sig = chain_mock.call_args.args
                self.assertEqual(compute_sig.options.get("queue"), queue)
                # The index signature carries no queue, so the task's own
                # queue is used when the worker sends it.
                self.assertIsNone(index_sig.options.get("queue"))
                self.assertEqual(
                    index_single_opinion_embeddings.queue,
                    settings.CELERY_ETL_TASK_QUEUE,
                )
                chain_mock.return_value.apply_async.assert_called_once_with()


class CountCitationsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        court = CourtFactory(id="illappct")
        docket = DocketFactory.create(court=court)

        # 1 cluster with 0 citations to it
        cls.cluster1 = OpinionClusterFactory(
            docket=docket, citation_count=0, id=1_000_000
        )
        cluster1_opinion = OpinionFactory(cluster=cls.cluster1)

        # 1 cluster with 2 subopinions, each with one citation to it
        cls.cluster2 = OpinionClusterFactory(
            docket=docket, citation_count=0, id=1_000_001
        )
        cluster2_opinion1 = OpinionFactory(cluster=cls.cluster2)
        cluster2_opinion2 = OpinionFactory(cluster=cls.cluster2)

        OpinionsCited.objects.create(
            citing_opinion=cluster1_opinion,
            cited_opinion=cluster2_opinion1,
            depth=1,
        )
        OpinionsCited.objects.create(
            citing_opinion=cluster1_opinion,
            cited_opinion=cluster2_opinion2,
            depth=1,
        )

        # 1 cluster with 1 sub opinion, and 3 citations to it
        cls.cluster3 = OpinionClusterFactory(
            docket=docket, citation_count=0, id=1_000_002
        )
        cluster3_opinion = OpinionFactory(cluster=cls.cluster3)

        OpinionsCited.objects.create(
            citing_opinion=cluster1_opinion,
            cited_opinion=cluster3_opinion,
            depth=1,
        )
        OpinionsCited.objects.create(
            citing_opinion=cluster2_opinion1,
            cited_opinion=cluster3_opinion,
            depth=1,
        )
        OpinionsCited.objects.create(
            citing_opinion=cluster2_opinion2,
            cited_opinion=cluster3_opinion,
            depth=1,
        )

    def test_count_citations_from_opinions_cited(self):
        """Can we compute OpinionCluster.citation_count using OpinionsCited?"""
        call_command(
            "count_citations",
            count_from_opinions_cited=True,
            start_cluster_id=1_000_000,
            end_cluster_id=1_001_000,
        )
        self.cluster1.refresh_from_db()
        self.cluster2.refresh_from_db()
        self.cluster3.refresh_from_db()
        self.assertEqual(self.cluster1.citation_count, 0, "Count should be 0")
        self.assertEqual(
            self.cluster2.citation_count,
            2,
            "Count should be 2, 1 per each subopinion",
        )
        self.assertEqual(self.cluster3.citation_count, 3, "Count should be 3")


class ReindexESCiteFieldsTest(ESIndexTestCase, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rebuild_index("search.OpinionCluster")

    def test_cite_count_reindex(self):
        """Can we update OpinionClusterDocument.citeCount?"""
        cite_count = 10
        cluster = OpinionClusterWithChildrenAndParentsFactory.create(
            citation_count=cite_count
        )
        index_parent_and_child_docs([cluster.id], SEARCH_TYPES.OPINION)
        doc = OpinionClusterDocument.get(id=cluster.id)
        self.assertEqual(doc.citeCount, cite_count)

        # make a change that won't be caught by signals
        OpinionCluster.objects.filter(id=cluster.id).update(
            citation_count=cite_count + 1
        )

        call_command(
            "reindex_es_cite_fields",
            reindex_target="citeCount",
            start_id=cluster.id - 10,
            end_id=cluster.id + 10,
        )

        doc = OpinionClusterDocument.get(id=cluster.id)
        self.assertEqual(doc.citeCount, cite_count + 1)

    def test_cite_count_reindex_of_a_cluster_with_a_version(self) -> None:
        """Is the citeCount updated in a cluster that has an opinion version?

        Versions aren't indexed, so they have no document to update.
        """
        cite_count = 10
        cluster = OpinionClusterWithChildrenAndParentsFactory.create(
            citation_count=cite_count
        )
        opinion = cluster.sub_opinions.get()
        index_parent_and_child_docs([cluster.id], SEARCH_TYPES.OPINION)
        version = OpinionFactory.create(cluster=cluster, main_version=opinion)
        # make a change that won't be caught by signals
        OpinionCluster.objects.filter(id=cluster.id).update(
            citation_count=cite_count + 1
        )

        call_command(
            "reindex_es_cite_fields",
            reindex_target="citeCount",
            start_id=cluster.id,
            end_id=cluster.id + 1,
        )

        self.assertFalse(
            OpinionClusterDocument.exists(
                id=ES_CHILD_ID(version.pk).OPINION, routing=cluster.id
            )
        )
        for doc_id in (cluster.id, ES_CHILD_ID(opinion.pk).OPINION):
            with self.subTest(doc_id=doc_id):
                doc = OpinionClusterDocument.get(id=doc_id, routing=cluster.id)
                self.assertEqual(doc.citeCount, cite_count + 1)

    def test_cites_reindex(self):
        """Can we update the OpinionDocument.cites field?"""
        cluster = OpinionClusterWithChildrenAndParentsFactory.create()
        opinion = cluster.sub_opinions.first()
        index_parent_and_child_docs([cluster.id], SEARCH_TYPES.OPINION)

        another_cluster = OpinionClusterWithChildrenAndParentsFactory.create()
        another_opinion = another_cluster.sub_opinions.first()

        created = OpinionsCited.objects.create(
            citing_opinion=another_opinion, cited_opinion=another_opinion
        )
        # prevent triggering the signal using .update
        OpinionsCited.objects.filter(id=created.id).update(
            citing_opinion=opinion
        )

        doc = OpinionClusterDocument.get(id=ES_CHILD_ID(opinion.id).OPINION)
        self.assertFalse(another_opinion.id in doc["cites"])

        call_command(
            "reindex_es_cite_fields",
            reindex_target="cites",
            start_id=opinion.id - 10,
            end_id=opinion.id + 10,
        )
        doc = OpinionClusterDocument.get(id=ES_CHILD_ID(opinion.id).OPINION)
        self.assertTrue(another_opinion.id in doc["cites"])

    def test_cites_reindex_of_a_range_with_a_version(self) -> None:
        """Are the cites updated in a range that has an opinion version?

        Versions aren't indexed, so they have no document to update.
        """
        cluster = OpinionClusterWithChildrenAndParentsFactory.create()
        opinion = cluster.sub_opinions.get()
        cited_cluster = OpinionClusterWithChildrenAndParentsFactory.create()
        cited_opinion = cited_cluster.sub_opinions.get()
        index_parent_and_child_docs([cluster.id], SEARCH_TYPES.OPINION)
        version = OpinionFactory.create(cluster=cluster, main_version=opinion)
        # bulk_create sends no signals, so these aren't indexed
        OpinionsCited.objects.bulk_create(
            OpinionsCited(citing_opinion=citing, cited_opinion=cited_opinion)
            for citing in (opinion, version)
        )

        call_command(
            "reindex_es_cite_fields",
            reindex_target="cites",
            start_id=opinion.id,
            end_id=version.id + 1,
        )

        self.assertFalse(
            OpinionClusterDocument.exists(
                id=ES_CHILD_ID(version.pk).OPINION, routing=cluster.id
            )
        )
        doc = OpinionClusterDocument.get(
            id=ES_CHILD_ID(opinion.pk).OPINION, routing=cluster.id
        )
        self.assertIn(cited_opinion.id, doc.cites)

    def test_missing_reindex_target_is_rejected(self):
        """Is a run without --reindex-target rejected as a usage error?"""
        with self.assertRaises(CommandError):
            call_command("reindex_es_cite_fields", start_id=1, end_id=10)
