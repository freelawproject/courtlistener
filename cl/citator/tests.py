"""Tests for the citator app."""

from cl.citator.taxonomy import (
    CITED_BY,
    LABEL_METADATA,
    Disposition,
    ReferenceDirection,
    Treatment,
)
from cl.tests.cases import SimpleTestCase


class LabelMetadataTest(SimpleTestCase):
    """Check that the label enums and LABEL_METADATA stay in sync."""

    def test_every_label_has_metadata(self) -> None:
        """Each slug has one metadata entry, and no entry lacks a label."""
        slugs = [*Disposition.values, *Treatment.values, CITED_BY]
        self.assertCountEqual(slugs, LABEL_METADATA)

    def test_direction_matches_enum(self) -> None:
        """Each label's direction fits its enum and its slug."""
        for slug in Disposition.values:
            with self.subTest(slug=slug):
                self.assertEqual(
                    LABEL_METADATA[slug].direction,
                    ReferenceDirection.DIRECT_HISTORY,
                )
        for slug in Treatment.values:
            with self.subTest(slug=slug):
                self.assertEqual(
                    LABEL_METADATA[slug].direction,
                    ReferenceDirection.RELATED_REFERENCE
                    if slug.endswith("_as_recognized_by")
                    else ReferenceDirection.CITING_REFERENCE,
                )
