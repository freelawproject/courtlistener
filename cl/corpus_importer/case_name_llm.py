"""The LLM call that reads case names from the caption of a RECAP document."""

import instructor

from cl.corpus_importer.llm_models import CaseNameExtractionResponse
from cl.corpus_importer.prompts.system import CASE_NAME_EXTRACT_SYSTEM
from cl.lib.llm import call_llm

# These settings are the ones measured in the case-name evaluation
# (freelawproject/ai-research, case_name_eval/readme.md). Change them
# together with the prompt, and measure the change on that set first.
CASE_NAME_MODEL = "openai/gpt-6-luna"
# One caption in twelve of the evaluation sample runs past 2,000 characters.
CASE_NAME_INPUT_CHARS = 4000
# Includes the tokens the model spends on reasoning. A reply cut off by the
# limit is asked for once more with twice the limit.
CASE_NAME_MAX_COMPLETION_TOKENS = 2000


def extract_case_names(
    plain_text: str, api_key: str | None = None
) -> CaseNameExtractionResponse:
    """Ask the LLM for the two case names in the caption of a document.

    :param plain_text: The text of the document. Only its first
        CASE_NAME_INPUT_CHARS characters are sent.
    :param api_key: The OpenAI API key; the provider's environment variable
        is used when None.
    :return: The full caption and the short name. Both are empty strings
        when the text has no caption.
    """
    return call_llm(
        system_prompt=CASE_NAME_EXTRACT_SYSTEM,
        user_prompt=plain_text[:CASE_NAME_INPUT_CHARS],
        model=CASE_NAME_MODEL,
        response_model=CaseNameExtractionResponse,
        # The model is a reasoning model: it rejects `temperature`, and it
        # returns structured output through a JSON schema, not a tool call.
        temperature=None,
        mode=instructor.Mode.JSON_SCHEMA,
        max_completion_tokens=CASE_NAME_MAX_COMPLETION_TOKENS,
        double_tokens_on_limit=True,
        api_key=api_key,
    )
