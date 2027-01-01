"""Miscellaneous settings: credentials for outside services, wiki URLs, and assorted limits."""

from datetime import date
from pathlib import Path

import environ

env = environ.FileAwareEnv()
DEVELOPMENT = env.bool("DEVELOPMENT", default=True)

# Plausible Analytics token (used for reporting API)
PLAUSIBLE_API_URL = "https://plausible.io/api/v1/stats/breakdown"
PLAUSIBLE_API_TOKEN = env("PLAUSIBLE_API_TOKEN", default="")


###################
#     Private     #
###################
# PACER
PACER_USERNAME = env("PACER_USERNAME", default="")
PACER_PASSWORD = env("PACER_PASSWORD", default="")

# Internet Archive
# See: https://archive.org/details/uscourtsoralargumentsdev
IA_ACCESS_KEY = env("IA_ACCESS_KEY", default="")
IA_SECRET_KEY = env("IA_SECRET_KEY", default="")
IA_COLLECTIONS: list[str] = env(
    "IA_COLLECTIONS",
    default=["usfederalcourtsdev"],
)
IA_OA_COLLECTIONS: list[str] = env(
    "IA_OA_COLLECTIONS",
    default=["uscourtsoralargumentsdev"],
)

# LASC
LASC_USERNAME = env("LASC_USERNAME", default="")
LASC_PASSWORD = env("LASC_PASSWORD", default="")

# TAMES (Texas courts CaseMail)
TAMES_USER = env("TAMES_USER", default="")

# Google auth
here = Path(__file__).resolve().parent
GOOGLE_AUTH = {
    "PATH": str(here / "google_auth.json"),
    "PROJECT": "courtlistener-development",
}


################
# Stats / Metrics
################
STAT_METRICS_PREFIX = "prometheus:stat:"


########
# Wiki #
########
WIKI_HELP_BASE_URL = "https://wiki.free.law/c/courtlistener/help"
WIKI_API_BASE_URL = f"{WIKI_HELP_BASE_URL}/api"
WIKI_TERMS_URL = "https://wiki.free.law/c/terms/courtlistener/courtlistenercom-terms-of-service-and-policies"
WIKI_REMOVAL_URL = "https://wiki.free.law/c/terms/courtlistener/courtlistenercom-content-removal-policy"
# Coverage help pages moved to the wiki (#7766).
WIKI_COVERAGE_BASE_URL = f"{WIKI_HELP_BASE_URL}/data-coverage"
WIKI_COVERAGE_URL = WIKI_COVERAGE_BASE_URL
WIKI_COVERAGE_FDS_URL = (
    f"{WIKI_COVERAGE_BASE_URL}/judicial-financial-disclosures"
)
WIKI_COVERAGE_OA_URL = f"{WIKI_COVERAGE_BASE_URL}/oral-argument-recordings"
WIKI_COVERAGE_OPINIONS_URL = f"{WIKI_COVERAGE_BASE_URL}/case-law"
WIKI_COVERAGE_RECAP_URL = f"{WIKI_COVERAGE_BASE_URL}/federal-cases-and-filings"
WIKI_COVERAGE_SCOTUS_URL = (
    f"{WIKI_COVERAGE_BASE_URL}/supreme-court-cases-and-filings"
)
WIKI_COVERAGE_TEXAS_URL = (
    f"{WIKI_COVERAGE_BASE_URL}/state-court-cases-and-filings#texas"
)
WIKI_COVERAGE_FLORIDA_URL = (
    f"{WIKI_COVERAGE_BASE_URL}/state-court-cases-and-filings#florida"
)

##############
# Super Misc #
##############

# Key for Follow the Money API
FTM_KEY = env("FTM_KEY", default="")
FTM_LAST_UPDATED = env("FTM_LAST_UPDATED", default=date.today())

# Pay and Pray quota
ALLOWED_PRAYER_COUNT = env.int("ALLOWED_PRAYER_COUNT", default=5)


# CAP
CAP_R2_ENDPOINT_URL = env("CAP_R2_ENDPOINT_URL", default="")
CAP_R2_ACCESS_KEY_ID = env("CAP_R2_ACCESS_KEY_ID", default="")
CAP_R2_SECRET_ACCESS_KEY = env("CAP_R2_SECRET_ACCESS_KEY", default="")
CAP_R2_BUCKET_NAME = env("CAP_R2_BUCKET_NAME", default="cap-static")

# Webhooks
WEBHOOK_V1_DEPRECATION_DATE = env(
    "WEBHOOK_V1_DEPRECATION_DATE", default="2024-11-18"
)

# OCR extraction
# Minimum number of characters between common headers to consider that the page
# does not need OCR.
CHARS_THRESHOLD_OCR_PER_PAGE = env.int(
    "CHARS_THRESHOLD_OCR_PER_PAGE", default=200
)

# SCOTUS email subscription
SCOTUS_RECAP_EMAIL = env(
    "SCOTUS_RECAP_EMAIL", default="notifications@scotus.recap.email"
)

# User agent for requests from Courtlistener to court websites
COURT_REQUEST_USER_AGENT = env(
    "REQUEST_USER_AGENT", default="Courtlistener (Free Law Project)"
)
