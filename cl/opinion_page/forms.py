"""Forms for citation lookups, docket entry filtering, and court opinion uploads."""

import logging
from datetime import datetime
from typing import Any, cast
lazy from collections.abc import MutableMapping

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, URLValidator
from django.db.models import Case, IntegerField, Q, QuerySet, Value, When
from django.utils.encoding import force_bytes
from django.utils.html import format_html, strip_tags
from juriscraper.lib.string_utils import titlecase
lazy from django.http import HttpRequest

from cl.lib.crypto import sha1
from cl.lib.file_validation import (
    NOT_A_PDF_MESSAGE,
    content_is_pdf,
    validate_file_size,
)
from cl.people_db.lookup_utils import extract_judge_last_name
from cl.people_db.models import Person
from cl.scrapers.management.commands.cl_scrape_opinions import (
    make_objects,
    save_everything,
)
from cl.scrapers.tasks import extract_opinion_content
from cl.search.cluster_sources import ClusterSources
from cl.search.fields import CeilingDateField, FloorDateField
from cl.search.models import (
    Citation,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    OriginatingCourtInformation,
)

logger = logging.getLogger(__name__)


class CitationRedirectorForm(forms.Form):
    """Form for looking up a citation by reporter, with optional volume and page, or by text."""

    volume = forms.CharField(
        widget=forms.TextInput(
            attrs={"class": "form-control input-lg", "placeholder": "Volume"}
        ),
        required=False,
    )
    # We change the placeholder to allow people to continue to use the rest
    # of the redirect API with no modifications.
    reporter = forms.CharField(
        widget=forms.TextInput(
            attrs={
                "class": "form-control input-lg",
                "placeholder": "Paste any text containing a citation",
            }
        ),
        required=True,
    )
    page = forms.IntegerField(
        widget=forms.TextInput(
            attrs={"class": "form-control input-lg", "placeholder": "Page"}
        ),
        required=False,
    )


class DocketEntryFilterForm(forms.Form):
    """Filters and sorts the entries shown on a docket page, bound to the request's GET params."""

    ASCENDING = "asc"
    DESCENDING = "desc"
    DOCKET_ORDER_BY_CHOICES = (
        (ASCENDING, "Ascending"),
        (DESCENDING, "Descending"),
    )
    entry_gte = forms.IntegerField(
        required=False,
        min_value=0,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off"}
        ),
    )
    entry_lte = forms.IntegerField(
        required=False,
        min_value=0,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off"}
        ),
    )
    filed_after = FloorDateField(
        required=False,
        label="Filed After",
        widget=forms.TextInput(
            attrs={
                "placeholder": "MM/DD/YYYY",
                "class": "form-control datepicker",
                "autocomplete": "off",
            }
        ),
    )
    filed_before = CeilingDateField(
        required=False,
        label="Filed Before",
        widget=forms.TextInput(
            attrs={
                "placeholder": "MM/DD/YYYY",
                "class": "form-control datepicker",
                "autocomplete": "off",
            }
        ),
    )
    order_by = forms.ChoiceField(
        choices=DOCKET_ORDER_BY_CHOICES,
        required=False,
        label="Ordering",
        initial=ASCENDING,
        widget=forms.Select(),
    )

    ENTRY_NUMBER_FIELDS = ("entry_gte", "entry_lte")

    def __init__(
        self,
        *args: Any,
        request: HttpRequest | None = None,
        has_entry_numbers: bool = True,
        **kwargs: Any,
    ) -> None:
        """Build the form for one docket's entries.

        Args:
            *args: Passed through to forms.Form, usually the bound data.
            request: The request being served, if any, kept for the user's
                default ordering.
            has_entry_numbers: Whether the docket's entries carry an
                entry number (DocketEntrySource.has_entry_numbers). When
                False, the "Documents" range fields are dropped, so their
                GET params are ignored instead of filtering on a field the
                entries don't have.
            **kwargs: Passed through to forms.Form.
        """
        self.request = request
        super().__init__(*args, **kwargs)
        if not has_entry_numbers:
            for name in self.ENTRY_NUMBER_FIELDS:
                del self.fields[name]

    def has_filters(self) -> bool:
        """Whether the bound data carries any filter or search param.

        Checks the raw data rather than cleaned_data so an invalid value
        (say, a non-numeric entry number) still counts: the user asked for a
        filter either way. The docket page uses this to pick between the
        "no entries yet" and the "nothing matches your filters" empty state.
        """
        # order_by only reorders the same entries, so an empty docket
        # sorted either way still gets the "no entries yet" copy.
        return any(
            self.data.get(name) for name in self.fields if name != "order_by"
        )

    def clean_order_by(self) -> str:
        """Use the given order, or descending if unset and the user prefers it."""
        data = self.cleaned_data["order_by"]
        if data:
            return data
        if self.request is None or not self.request.user.is_authenticated:
            return data
        user = self.request.user
        # pyrefly:ignore[missing-attribute]
        if user.profile.docket_default_order_desc:
            return DocketEntryFilterForm.DESCENDING
        return data


class BaseCourtUploadForm(forms.Form):
    """Base form to be used with court uploads.

    Here we define the minimum required fields and some methods to add extra fields,
    in case of require something special those can be redefined on each court form.
    """

    initial: MutableMapping[str, Any]

    court_str = forms.CharField(required=True, widget=forms.HiddenInput())
    case_title = forms.CharField(
        label="Case Title",
        required=True,
        help_text=Docket.case_name_full.field.help_text,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Apple v. Google",
                "autocomplete": "off",
            }
        ),
    )
    docket_number = forms.CharField(
        label="Docket Number",
        required=True,
        help_text="The docket number for the case.",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Docket Number",
                "autocomplete": "off",
            }
        ),
    )
    publication_date = forms.DateField(
        label="Publication Date",
        required=True,
        help_text=OpinionCluster.date_filed.field.help_text,
        widget=forms.TextInput(
            attrs={
                "class": "form-control datepicker",
                "placeholder": "Publication Date",
                "autocomplete": "off",
            }
        ),
    )
    pdf_upload = forms.FileField(
        label="Opinion PDF",
        required=True,
        validators=[FileExtensionValidator(["pdf"]), validate_file_size],
        widget=forms.FileInput(attrs={"accept": ".pdf"}),
    )

    def __init__(
        self, *args: Any, pk: str | None = None, **kwargs: Any
    ) -> None:
        """Build the form for the court with ID ``pk``."""
        self.pk = pk
        super().__init__(*args, **kwargs)
        self.initial["court_str"] = self.pk
        self.initial["court"] = Court.objects.get(pk=self.pk)

    def clean(self) -> dict[str, Any] | None:
        """Strip HTML out of every free-text field (GHSA-cvh7-rv7v-wx2j-class: these render with the `safe` filter wherever case metadata is shown)."""
        cleaned_data = super().clean()
        if cleaned_data is None:
            return None
        for name, field in self.fields.items():
            if isinstance(field, forms.CharField) and cleaned_data.get(name):
                cleaned_data[name] = strip_tags(cleaned_data[name])
        return cleaned_data

    def add_author_field(self, required: bool = False) -> None:
        """Add author field to form.

        Args:
            required: field is required or not
        """
        self.fields["lead_author"] = forms.ModelChoiceField(
            queryset=Person.objects.none(),
            required=required,
            label="Lead Author",
            help_text=Opinion.author.field.help_text,
            widget=forms.Select(
                attrs={
                    "class": "form-control",
                    "placeholder": "Choose Lead Author",
                }
            ),
        )

    def add_author_str_field(self, required: bool = True) -> None:
        """Add author str field to form.

        Args:
            required: field is required or not
        """
        self.fields["author_str"] = forms.CharField(
            label="Author String",
            help_text=Opinion.author_str.field.help_text,
            required=required,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Roberts, CJ.",
                    "autocomplete": "off",
                }
            ),
        )

    def add_judges_field(self, required: bool = True) -> None:
        """Add judges field to form.

        Args:
            required: field is required or not
        """
        self.fields["judges"] = forms.CharField(
            label="Judges",
            required=required,
            help_text=OpinionCluster.judges.field.help_text,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Roberts, Ginsburg, Scalia",
                    "autocomplete": "off",
                }
            ),
        )

    def add_panel_field(self, required: bool = True) -> None:
        """Add panel field to form.

        Args:
            required: field is required or not
        """
        self.fields["panel"] = forms.ModelMultipleChoiceField(
            queryset=Person.objects.none(),
            required=required,
            label="Panel",
            help_text=OpinionCluster.panel.field.help_text,
            widget=forms.SelectMultiple(
                attrs={
                    "class": "form-control input-lg",
                    "height": "100%",
                    "size": "10",
                }
            ),
        )

    def add_argue_fields(self, required: bool = True) -> None:
        """Add argued/reargued field to form.

        Args:
            required: field is required or not
        """
        self.fields["date_argued"] = forms.DateField(
            label="Argued Date",
            help_text=Docket.date_argued.field.help_text,
            required=required,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control datepicker",
                    "placeholder": "Argued Date",
                    "autocomplete": "off",
                }
            ),
        )
        self.fields["date_reargued"] = forms.DateField(
            label="Reargued Date",
            help_text=Docket.date_reargued.field.help_text,
            required=required,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control datepicker",
                    "placeholder": "Reargued Date",
                    "autocomplete": "off",
                }
            ),
        )

    def add_citation_fields(self, required: bool = True) -> None:
        """Add citations fields to form.

        Args:
            required: fields are required or not
        """
        self.fields["cite_volume"] = forms.IntegerField(
            label="Cite Year",
            required=required,
            widget=forms.Select(
                choices=[(x, x) for x in range(datetime.now().year, 2013, -1)],
                attrs={"class": "form-control"},
            ),
        )
        self.fields["cite_reporter"] = forms.CharField(
            label="Cite Reporter",
            required=required,
        )
        self.fields["cite_page"] = forms.IntegerField(
            label="Cite Page",
            required=required,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "off",
                }
            ),
        )

    def add_download_url(self, required: bool = False) -> None:
        """Add download url field to form.

        Args:
            required: field is required or not
        """
        self.fields["download_url"] = forms.URLField(
            validators=[URLValidator()],
            label="Download URL",
            help_text=Opinion.download_url.field.help_text,
            required=required,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "",
                    "autocomplete": "off",
                }
            ),
        )

    @staticmethod
    def person_label(obj: Person) -> str:
        """Get person full name.

        Args:
            obj: Person object

        Returns:
            person full name
        """
        return obj.name_full

    def make_panel(self) -> None:
        """Build panel from lead_author and panel field."""
        if not self.cleaned_data.get("panel") and self.cleaned_data.get(
            "lead_author"
        ):
            # No panel field or no panel field data, use lead author
            self.cleaned_data["panel"] = [self.cleaned_data["lead_author"]]
        else:
            self.cleaned_data["panel"] = self.cleaned_data.get("panel", [])

    def get_judges_qs(self) -> QuerySet[Person]:
        """Get judges from specific court.

        Returns:
            list of judges from specific court
        """
        return Person.objects.filter(
            positions__court_id=self.pk,
            is_alias_of=None,
            positions__date_retirement=None,
        ).order_by("name_first")

    def set_judges_qs(self) -> None:
        """Set Person queryset for panel/judge fields."""
        judges_qs = self.get_judges_qs()

        for field_name in [
            "lead_author",
            "second_judge",
            "third_judge",
            "panel",
        ]:
            field = self.fields.get(field_name)
            if isinstance(field, forms.ModelChoiceField):
                field.queryset = judges_qs
                field.label_from_instance = self.person_label

    def validate_neutral_citation(self) -> None:
        """Validate if we already have the neutral citation in the system."""
        volume = self.cleaned_data.get("cite_volume")
        reporter = self.cleaned_data.get("cite_reporter")
        page = self.cleaned_data.get("cite_page")

        if volume and reporter and page:
            c = Citation.objects.filter(
                volume=volume, reporter=reporter, page=page
            )
            if c.exists():
                cite = c.first()
                self.add_error(
                    "cite_page",
                    ValidationError(
                        format_html(
                            'Citation already in database. See: <a href="{}">{}</a>',
                            cite.get_absolute_url(),
                            cite.cluster.case_name,
                        )
                    ),
                )
            self.cleaned_data["citations"] = f"{volume} {reporter} {page}"

    def clean_pdf_upload(self) -> bytes:
        """Check the upload is a PDF we don't already have.

        The field's validators cover the file's extension and size, but the
        uploader picks the extension, so check the contents too before
        reading the file into memory.

        Returns:
            pdf data

        Raises:
            ValidationError: If the file isn't a PDF.
        """
        pdf_file = self.cleaned_data["pdf_upload"]
        if not content_is_pdf(pdf_file):
            raise ValidationError(NOT_A_PDF_MESSAGE)

        pdf_data = pdf_file.read()
        sha1_hash = sha1(force_bytes(pdf_data))
        ops = Opinion.objects.filter(sha1=sha1_hash)
        if len(ops) > 0:
            op = ops[0]
            self.add_error(
                "pdf_upload",
                ValidationError(
                    format_html(
                        'Document already in database. See: <a href="{}">{}</a>',
                        op.get_absolute_url(),
                        op.cluster.case_name,
                    )
                ),
            )
        return pdf_data

    def make_item_dict(self) -> None:
        """Make item dictionary for adding to our DB."""
        lead_author = self.cleaned_data.get("lead_author")

        judges_list = [
            j.name_full for j in self.cleaned_data.get("panel", []) if j
        ]
        if self.cleaned_data.get("judges"):
            # We can have additional judges from char field that are not in the system
            judges_list.append(self.cleaned_data.get("judges"))

        judges_str = ", ".join(list(set(judges_list)))
        nomalized_judges = titlecase(
            ", ".join(extract_judge_last_name(judges_str))
        )

        self.cleaned_data["item"] = {
            "source": Docket.DIRECT_INPUT,
            "cluster_source": ClusterSources.DIRECT_COURT_INPUT,
            "disposition": self.cleaned_data.get("disposition", ""),
            "case_names": self.cleaned_data.get("case_title"),
            "case_dates": self.cleaned_data.get("publication_date"),
            "precedential_statuses": "Published",
            "docket_numbers": self.cleaned_data.get("docket_number"),
            "judges": nomalized_judges,
            "author_id": lead_author.id if lead_author else None,
            "author": lead_author,
            "date_filed_is_approximate": False,
            "blocked_statuses": False,
            "citations": self.cleaned_data.get("citations", ""),
            "summary": self.cleaned_data.get("summary", ""),
            "download_urls": self.cleaned_data.get("download_url", ""),
            "author_str": self.cleaned_data.get("author_str", ""),
        }

    def save(self) -> OpinionCluster:
        """Save court decision data to db.

        Returns:
            Cluster
        """
        self.make_panel()
        self.make_item_dict()

        sha1_hash = sha1(force_bytes(self.cleaned_data.get("pdf_upload")))
        court = Court.objects.get(pk=self.cleaned_data.get("court_str"))
        cleaned_item = cast("dict[str, Any]", self.cleaned_data.get("item"))

        docket, opinions, cluster, citations, _ = make_objects(
            cleaned_item,
            court,
            [
                (
                    cleaned_item,
                    cast("bytes", self.cleaned_data.get("pdf_upload")),
                    sha1_hash,
                )
            ],
        )

        if not citations:
            logger.warning(
                "Citation not found for court id: %s form",
                self.cleaned_data.get("court_str"),
            )

        save_everything(
            items={
                "docket": docket,
                "opinions": opinions,
                "cluster": cluster,
                "citations": citations,
            }
        )

        if lower_dn := self.cleaned_data.get("lower_court_docket_number"):
            originating_court = OriginatingCourtInformation.objects.create(
                docket_number=lower_dn,
                docket_number_raw=lower_dn,
            )
            docket.originating_court_information = originating_court
            docket.save()

        extract_opinion_content.delay(opinions[0].pk, ocr_available=True)

        logger.info(
            "Successfully added object cluster: %s for %s",
            cluster.id,
            self.cleaned_data.get("court_str"),
        )

        return cluster


class MeCourtUploadForm(BaseCourtUploadForm):
    """Form for Supreme Judicial Court of Maine (me) Upload Portal."""

    def get_judges_qs(self) -> QuerySet[Person]:
        """Get the court's active chief, associate, and retired active justices, by seniority."""
        return (
            Person.objects.filter(
                (
                    (
                        Q(positions__position_type="c-jus")
                        | Q(positions__position_type="ass-jus")
                        | Q(positions__position_type="ret-act-jus")
                    )
                    & (
                        Q(positions__date_termination__isnull=True)
                        & Q(positions__date_retirement__isnull=True)
                    )
                ),
                positions__court_id="me",
                is_alias_of=None,
            )
            .annotate(
                custom_order=Case(
                    When(positions__position_type="c-jus", then=Value(1)),
                    When(positions__position_type="ass-jus", then=Value(2)),
                    When(
                        positions__position_type="ret-act-jus",
                        then=Value(3),
                    ),
                    output_field=IntegerField(),
                )
            )
            .order_by("custom_order", "positions__date_start")
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form with citation, argument date, and panel fields."""
        super().__init__(*args, **kwargs)

        # Add required fields for specific court
        self.add_citation_fields()
        self.add_argue_fields(required=False)
        self.add_panel_field()

        # The court requested the order of the panel match the seniority
        # of the judges, in order or date joined after sorting by pos type
        # Chief, Associate, Retired Active
        # Additionally, we only want active justices so remove them if
        # terminated or retired, without a new role being created as a
        # retired active justice
        self.set_judges_qs()

        self.fields["cite_reporter"].widget = forms.Select(
            choices=[("ME", "ME")],
            attrs={"class": "form-control", "readonly": "readonly"},
        )

        self.order_fields(
            [
                "case_title",
                "docket_number",
                "publication_date",
                "date_argued",
                "date_reargued",
                "panel",
                "cite_volume",
                "cite_reporter",
                "cite_page",
                "pdf_upload",
            ]
        )

    def clean(self) -> dict[str, Any]:
        """Clean the form and validate the neutral citation."""
        super().clean()
        self.validate_neutral_citation()
        return self.cleaned_data


class TennWorkCompClUploadForm(BaseCourtUploadForm):
    """Form for Tennessee Court of Workers' Compensation Claims (tennworkcompcl) Upload Portal."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form with author and citation fields."""
        super().__init__(*args, **kwargs)
        self.add_author_field()
        self.set_judges_qs()
        self.add_citation_fields()

        self.fields["cite_reporter"].widget = forms.Select(
            choices=[("TN WC", "TN WC")],
            attrs={"class": "form-control", "readonly": "readonly"},
        )

        self.order_fields(
            [
                "case_title",
                "docket_number",
                "publication_date",
                "lead_author",
                "cite_volume",
                "cite_reporter",
                "cite_page",
                "pdf_upload",
            ]
        )

    def clean(self) -> dict[str, Any]:
        """Clean the form and validate the neutral citation."""
        super().clean()
        self.validate_neutral_citation()
        return self.cleaned_data


class TennWorkCompAppUploadForm(BaseCourtUploadForm):
    """Form for Tennessee Workers' Compensation Appeals Board (tennworkcompapp) Upload Portal."""

    second_judge: forms.ModelChoiceField = forms.ModelChoiceField(
        queryset=Person.objects.none(),
        required=False,
        label="Second Panelist",
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    third_judge: forms.ModelChoiceField = forms.ModelChoiceField(
        queryset=Person.objects.none(),
        required=False,
        label="Third Panelist",
        widget=forms.Select(attrs={"class": "form-control"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form with author, panelist, and citation fields."""
        super().__init__(*args, **kwargs)
        self.add_author_field()
        self.set_judges_qs()
        self.add_citation_fields()

        self.fields["cite_reporter"].widget = forms.Select(
            choices=[("TN WC App.", "TN WC App.")],
            attrs={"class": "form-control", "readonly": "readonly"},
        )

        self.order_fields(
            [
                "case_title",
                "docket_number",
                "publication_date",
                "lead_author",
                "second_judge",
                "third_judge",
                "cite_volume",
                "cite_reporter",
                "cite_page",
                "pdf_upload",
            ]
        )

    def verify_unique_judges(self) -> None:
        """Add an error to the author field if a judge was selected more than once."""
        judges = [
            self.cleaned_data["lead_author"],
            self.cleaned_data["second_judge"],
            self.cleaned_data["third_judge"],
        ]
        # Remove None when judges are optional
        judges = [judge for judge in judges if judge is not None]
        flag = len(set(judges)) == len(judges)
        if not flag:
            self.add_error(
                "lead_author",
                ValidationError("Please select each judge only once."),
            )

    def make_panel(self) -> None:
        """Set the panel to the selected author and panelists."""
        self.cleaned_data["panel"] = list(
            filter(
                None,
                [
                    self.cleaned_data["lead_author"],
                    self.cleaned_data.get("second_judge"),
                    self.cleaned_data.get("third_judge"),
                ],
            )
        )

    def clean(self) -> dict[str, Any]:
        """Clean the form, then check that the judges are unique and the neutral citation is valid."""
        super().clean()
        # Special validation for compartmental
        self.verify_unique_judges()
        self.validate_neutral_citation()
        return self.cleaned_data


class MoCourtUploadForm(BaseCourtUploadForm):
    """Form for Missouri Upload Portal.

    Missouri Supreme Court [mo]
    Missouri Court of Appeals, Eastern District [moctapped]
    Missouri Court of Appeals, Southern District [moctappsd]
    Missouri Court of Appeals, Western District [moctappwd]
    """

    disposition = forms.CharField(
        label="Disposition",
        help_text=OpinionCluster.disposition.field.help_text,
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
            }
        ),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form with author, judges, author string, and download URL fields."""
        super().__init__(*args, **kwargs)
        self.add_author_field()
        self.add_judges_field(required=False)
        self.set_judges_qs()
        self.add_author_str_field(required=False)
        self.add_download_url()
        self.order_fields(
            [
                "case_title",
                "docket_number",
                "publication_date",
                "lead_author",
                "author_str",
                "judges",
                "disposition",
                "download_url",
                "pdf_upload",
            ]
        )


class MissCourtUploadForm(BaseCourtUploadForm):
    """Form for Mississippi Upload Portal.

    Mississippi Supreme Court [miss]
    Mississippi Court of Appeals [missctapp]
    """

    disposition = forms.CharField(
        label="Disposition",
        help_text=OpinionCluster.disposition.field.help_text,
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
            }
        ),
    )

    summary = forms.CharField(
        label="Summary",
        help_text=OpinionCluster.summary.field.help_text,
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form with author, judges, author string, and download URL fields."""
        super().__init__(*args, **kwargs)
        self.add_author_field()
        self.set_judges_qs()
        self.add_judges_field(required=False)
        self.add_author_str_field(required=False)
        self.add_download_url()
        self.order_fields(
            [
                "case_title",
                "docket_number",
                "publication_date",
                "lead_author",
                "author_str",
                "judges",
                "disposition",
                "summary",
                "download_url",
                "pdf_upload",
            ]
        )
