"""Pydantic model for structured LLM case name extraction responses."""

from typing import Self

from pydantic import BaseModel, model_validator


class CaseNameExtractionResponse(BaseModel):
    """The names an LLM extracts from the caption of a RECAP document.

    Both names are filled, or both are empty strings when the text has no
    caption. A reply that leaves a field out, or fills one name and leaves
    the other empty, fails validation, so one name is never saved without
    the other.

    :ivar case_name_full: The caption as printed.
    :ivar case_name: The Bluebook-style short name.
    """

    case_name_full: str
    case_name: str

    @model_validator(mode="after")
    def both_names_or_neither(self) -> Self:
        """Reject a reply with one name filled and the other empty.

        Raises:
            ValueError: If exactly one of the two names is empty.
        """
        if bool(self.case_name.strip()) != bool(self.case_name_full.strip()):
            raise ValueError(
                "Give both case_name_full and case_name, or leave both "
                "empty when the text has no caption."
            )
        return self
