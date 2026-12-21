"""Template context processors for settings, tips, and email ban status."""

import random
from typing import Never, TypedDict, cast

from django.conf import settings
from django.urls import reverse
lazy from django.contrib.auth.models import User
lazy from django.http import HttpRequest

from cl.search.models import SEARCH_TYPES
from cl.users.models import EMAIL_NOTIFICATIONS, FLAG_TYPES, EmailFlag


class _SettingsInjection(TypedDict):
    DEBUG: bool
    MIN_DONATION: dict[str, int]
    MAX_ALERT_RESULTS_PER_DAY: int
    MAX_FREE_DOCKET_ALERTS: int
    DOCKET_ALERT_RECAP_BONUS: int
    SEARCH_TYPES: type[SEARCH_TYPES]
    WIKI_API_URL: str
    WIKI_HELP_URL: str
    WIKI_TERMS_URL: str
    WIKI_REMOVAL_URL: str
    WIKI_COVERAGE_URL: str
    WIKI_COVERAGE_FDS_URL: str
    WIKI_COVERAGE_OA_URL: str
    WIKI_COVERAGE_OPINIONS_URL: str
    WIKI_COVERAGE_RECAP_URL: str
    WIKI_COVERAGE_SCOTUS_URL: str
    WIKI_COVERAGE_TEXAS_URL: str
    WIKI_COVERAGE_FLORIDA_URL: str


def inject_settings(request: HttpRequest) -> _SettingsInjection:
    """Use this function to inject specific settings into every page."""
    return {
        "DEBUG": settings.DEBUG,
        "MIN_DONATION": settings.MIN_DONATION,
        "MAX_ALERT_RESULTS_PER_DAY": settings.MAX_ALERT_RESULTS_PER_DAY,
        "MAX_FREE_DOCKET_ALERTS": settings.MAX_FREE_DOCKET_ALERTS,
        "DOCKET_ALERT_RECAP_BONUS": settings.DOCKET_ALERT_RECAP_BONUS,
        "SEARCH_TYPES": SEARCH_TYPES,
        "WIKI_API_URL": settings.WIKI_API_BASE_URL,
        "WIKI_HELP_URL": settings.WIKI_HELP_BASE_URL,
        "WIKI_TERMS_URL": settings.WIKI_TERMS_URL,
        "WIKI_REMOVAL_URL": settings.WIKI_REMOVAL_URL,
        "WIKI_COVERAGE_URL": settings.WIKI_COVERAGE_URL,
        "WIKI_COVERAGE_FDS_URL": settings.WIKI_COVERAGE_FDS_URL,
        "WIKI_COVERAGE_OA_URL": settings.WIKI_COVERAGE_OA_URL,
        "WIKI_COVERAGE_OPINIONS_URL": settings.WIKI_COVERAGE_OPINIONS_URL,
        "WIKI_COVERAGE_RECAP_URL": settings.WIKI_COVERAGE_RECAP_URL,
        "WIKI_COVERAGE_SCOTUS_URL": settings.WIKI_COVERAGE_SCOTUS_URL,
        "WIKI_COVERAGE_TEXAS_URL": settings.WIKI_COVERAGE_TEXAS_URL,
        "WIKI_COVERAGE_FLORIDA_URL": settings.WIKI_COVERAGE_FLORIDA_URL,
    }


DONATE_URL = "https://donate.free.law/forms/supportflp"
info_tips = (
    # Other Projects
    'CourtListener is powered by <a href="https://github.com/freelawproject/juriscraper">more than 200 screen scrapers</a> that run every hour of every day.',
    'We are collecting <a href="https://github.com/freelawproject/seal-rookery">all of the court seals in the U.S.</a> You can help contribute seals.',
    'We <a href="https://github.com/freelawproject/judge-pics">have a collection of more than 1,200 judicial portraits</a> and we need volunteers to help collect them all.',
    # History
    f'CourtListener was started in 2009 to create alerts for the federal appeals courts. It has since grown into the <a href="{DONATE_URL}?referrer=tip">user-supported</a> non-profit Free Law Project.',
    'We host and maintain <a href="https://free.law/2020/03/10/courts-db-a-new-open-database/">a massive database of court identifiers and information</a> we call the Court-DB',
    # Non-profit and fundraising
    f'Free Law Project is a 501(c)(3) non-profit that relies on your support to operate. Please <a href="{DONATE_URL}?referrer=tip">donate</a> to support this site</a>. <i class="fa fa-heart red"></i>',
    f'CourtListener serves more than 200 million requests per year, but has a lean staff of only a handful of developers. Please <a href="{DONATE_URL}?referrer=tip">donate</a> to support our work making the judiciary more equitable. <i class="fa fa-heart red"></i>',
    f'CourtListener is supported by <a href="{DONATE_URL}?referrer=tip">user donations</a> and small grants. More donations result in less time spent seeking grants and more time adding features. <i class="fa fa-heart red"></i>',
    f'Free Law Project is a member of the <a href="http://www.falm.info/">Free Access to Law Movement</a> and relies heavily on <a href="{DONATE_URL}?referrer=tip">your donations</a>. <i class="fa fa-heart red"></i>',
    'Free Law Project, the non-profit behind CourtListener, provides <a href="https://free.law/data-consulting/">data consulting and client services</a> for those that need help with our data.',
    'If you have a GitHub account, you <a href="https://github.com/sponsors/freelawproject/">can sponsor our work</a> so we can do more of it. <i class="fa fa-heart red"></i>',
    # Recognition
    'Free Law Project\'s founders were <a href="https://free.law/2014/07/14/free-law-project-co-founders-named-to-fastcase-50-for-2014/">selected as FastCase 50 winners in 2014</a>.',
    'Oral Arguments were <a href="https://free.law/2014/12/04/free-law-project-recognized-in-two-of-top-ten-legal-hacks-of-2014-by-dc-legal-hackers/">selected as a Top Ten Legal Hack of 2014</a>.',
    'In 2017, Free Law Project <a href="https://free.law/2017/01/10/le-hackie-2016/">was awarded a Le Hackie from D.C. Legal Hackers</a> for our research and blogging about PACER.'
    # Open source
    'All of the code powering CourtListener is <a href="https://github.com/freelawproject/courtlistener">open source</a> and can be copied, shared, and contributed to.',
    'We need volunteers to help us with coding, design, and legal research. <a href="{}">Contact us for more info</a>.'.format(
        reverse("contact")
    ),
    'The current design of CourtListener was <a href="https://free.law/2014/11/13/check-out-courtlisteners-new-paint-and-features/">created by a volunteer</a>.',
    # Neutral Citations
    'WestLaw currently has a monopoly on citations. This hinders legal innovation but few courts have adopted <a href="https://free.law/advocacy/neutral-citations">neutral citations</a>.',
    # Features
    f'You can <a href="{settings.WIKI_HELP_BASE_URL}/alerts/search-alerts-for-case-law-and-filings">create an alert</a> for any query to receive an email if the query has new results.',
    f'There is an <a href="{settings.WIKI_HELP_BASE_URL}/general/using-atom-and-rss-feeds-for-the-latest-updates">RSS feed</a> for every query so you can easily stay up to date.',
    f'You can make sophisticated queries using a number of <a href="{settings.WIKI_HELP_BASE_URL}/search/advanced-search-and-query-techniques">advanced search features</a>.',
    'You can get an alert whenever an opinion is cited by <a href="https://free.law/2020/02/20/citation-alerts/">using a Citation Search</a>.',
    'We <a href="https://free.law/2016/02/22/viz/">partnered with University of Baltimore</a> to make a system of visualizing Supreme Court Cases.',
    'Information from the Supreme Court Database <a href="https://free.law/2016/09/06/legacy-scdb/">is available for nearly every SCOTUS case</a>, making it easy to get in-depth analysis.',
    # Oral Arguments
    'A podcast is created for every oral argument query that you make using <a href="{}">the oral Argument search engine</a>.'.format(
        reverse("advanced_oa")
    ),
    f'CourtListener has an <a href="{settings.WIKI_API_BASE_URL}">API</a> so anybody can easily use our data.',
    f'Oral argument podcasts <a href="{settings.WIKI_HELP_BASE_URL}/general/custom-podcasts-of-oral-argument-audio-recordings">are available wherever you get your podcasts</a>.',
    "We have more than a million minutes of oral argument audio. More than anywhere else on the Internet.",
    # RECAP & PACER
    '<a href="https://free.law/recap/">RECAP</a> is our browser extension that saves you money whenever you use PACER.',
    'Using the <a href="https://free.law/recap/">RECAP project</a> means never paying for the same PACER document twice.',
    'RECAP was originally created at <a href="https://citp.princeton.edu">The Center for Information Technology Policy at Princeton University</a>.',
    "PACER was created by Congress and makes around $140,000,000/year selling public domain legal documents.",
    "With an estimated 1 billion documents, PACER is the largest paywall in the world.",
    'The average PACER document is <a href="https://x.com/RECAPtheLaw/status/771585725875691520">9.1 pages long</a>. The longest we\'ve seen so far is over 4,000 pages.',
    'Downloading everything in PACER <a href="https://free.law/2016/10/10/pacer-costs-a-billion-dollars/">would cost around $1,000,000,000</a>.',
    'We extract text from every PACER document so that it is searchable. <a href="https://free.law/2016/09/26/extracting-text-millions-of-pacer-documents/">This takes months</a>!',
    'CourtListener has <a href="https://free.law/2017/08/15/we-have-all-free-pacer/">every free opinion and order available in PACER</a> and gets the latest ones every night.',
    'Want to learn more about PACER? <a href="https://free.law/pacer-facts/">We have an extensive fact sheet</a>.',
    'You can <a href="https://free.law/recap/hacking-recap-links/">use the link to any RECAP PDF to pull up the docket</a>.',
    "We have more than 200 million pages of PACER documents searchable in the RECAP Archive.",
    f'You can <a href="{settings.WIKI_HELP_BASE_URL}/alerts/docket-alerts-for-pacer">create an alert for any docket in the RECAP Archive</a>. Just press the "Get Alerts" button.',
)


def inject_random_tip(request: HttpRequest) -> dict[str, str]:
    """Add a random tip to the context as ``TIP``."""
    return {"TIP": random.choice(info_tips)}


PERMANENT = {
    EMAIL_NOTIFICATIONS.GENERAL: "Your email provider sent a hard "
    "bounce message indicating we can't continue sending messages to your "
    "current email address. "
    "Please consider changing your email address.",
    EMAIL_NOTIFICATIONS.NO_EMAIL: "Your email provider sent a bounce "
    "message indicating that your email address doesn't exist. Please "
    "consider changing your email address.",
    EMAIL_NOTIFICATIONS.COMPLAINT: "We've received a complaint from "
    "your email provider indicating that you don't want to receive emails "
    "from us. Please consider changing your email address.",
}

TRANSIENT = {
    EMAIL_NOTIFICATIONS.GENERAL: "The last messages we sent to your email "
    "address have bounced back. We are still attempting to fix this problem "
    "by resending messages.",
    EMAIL_NOTIFICATIONS.MAILBOX_FULL: "Your email provider sent a "
    "bounce message because your inbox was full. Please consider clearing out "
    "your inbox.",
}


class _EmailBanStatus(TypedDict):
    EMAIL_BAN_PERMANENT: bool
    EMAIL_BAN_REASON: str


def inject_email_ban_status(
    request: HttpRequest,
) -> _EmailBanStatus | dict[Never, Never]:
    """This function injects the status of the user's email address.

    Args:
        request: Contains the user for checking if their email is valid.

    Returns:
        dict: The message and date for the user's email status.
    """
    user = request.user
    if user.is_authenticated:
        user = cast(
            "User", user
        )  # Cast here since according to Django (https://docs.djangoproject.com/en/6.1/ref/request-response/) the `is_authenticated` property should act as a type guard
        email = user.email
        email_banned = EmailFlag.objects.filter(
            email_address=email, flag_type=FLAG_TYPES.BAN
        )
        if email_banned.exists():
            msg = PERMANENT.get(
                email_banned[0].notification_subtype,
                PERMANENT[EMAIL_NOTIFICATIONS.GENERAL],
            )
            return {"EMAIL_BAN_PERMANENT": True, "EMAIL_BAN_REASON": msg}
        backoff_event = EmailFlag.objects.filter(
            email_address=email, flag_type=FLAG_TYPES.BACKOFF
        )
        if backoff_event.exists():
            # Only show the failed transient email banner if the backoff event
            # is active
            if backoff_event[0].under_waiting_period:
                msg = TRANSIENT.get(
                    backoff_event[0].notification_subtype,
                    TRANSIENT[EMAIL_NOTIFICATIONS.GENERAL],
                )
                return {"EMAIL_BAN_PERMANENT": False, "EMAIL_BAN_REASON": msg}
    return {}
