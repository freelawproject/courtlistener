"""Pydantic model for structured LLM case name extraction responses."""

from pydantic import BaseModel


class CaseNameExtractionResponse(BaseModel):
    """The names an LLM extracts from the caption of a RECAP document.

    Both fields are required, so a reply without a short name fails
    validation instead of being saved as an empty name. Both are empty
    strings when the text has no caption.

    :ivar case_name_full: The caption as printed.
    :ivar case_name: The Bluebook-style short name.
    """

    case_name_full: str
    case_name: str
