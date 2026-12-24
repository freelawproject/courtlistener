"""HTTP request helpers."""

lazy from django.http import HttpRequest


def is_ajax(request: HttpRequest) -> bool:
    """Return whether the request was made with Ajax.

    Django 3.1 deprecated this function because browser fetch() requests don't
    always send it. It was a jQuery thing, apparently, but then it just kind of
    became a de facto standard, but now it's being slowly purged.

    Args:
        request: The HttpRequest from the user.

    Returns:
        True if ajax, else False
    """
    return request.headers.get("x-requested-with") == "XMLHttpRequest"
