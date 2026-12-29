"""Settings for search and docket alerts."""

import environ

env = environ.FileAwareEnv()

##########################
# Scheduled alert hits   #
##########################
# How many ScheduledAlertHit rows go into each INSERT when a percolated
# document's hits are written. Each in-flight row costs roughly 100 KiB while
# psycopg builds the statement's parameter array, so 100 bounds that at ~10 MiB
# regardless of how many alerts one document matches. None sends them all in
# one statement.
SCHEDULED_ALERT_HIT_BATCH_SIZE = env.int(
    "SCHEDULED_ALERT_HIT_BATCH_SIZE", default=100
)

##########################
# SCOTUS alerts          #
##########################
# Keeps SCOTUS docket and search alert webhooks off until the SCOTUS APIs they
# point to launch. It also hides webhook v3, the only version that gets SCOTUS
# content, from the webhook form. Alert emails are not affected.
SCOTUS_ALERT_WEBHOOKS_ENABLED = env.bool(
    "SCOTUS_ALERT_WEBHOOKS_ENABLED", default=False
)

##########################
# Florida alerts         #
##########################
# Keeps Florida docket alert webhooks off until the Florida API they point to
# launches. They only go to v3 webhooks, which users can only create while
# SCOTUS_ALERT_WEBHOOKS_ENABLED is on. Alert emails are not affected.
FLORIDA_ALERT_WEBHOOKS_ENABLED = env.bool(
    "FLORIDA_ALERT_WEBHOOKS_ENABLED", default=False
)
