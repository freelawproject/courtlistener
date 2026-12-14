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
# Keeps SCOTUS docket alert webhooks off until send_docket_alert_webhook_events
# can serialize SCOTUSDocketEntry rows, and SCOTUS search alert webhooks off
# until SCOTUS ids are exposed in the search API (#8153). Alert emails are not
# affected.
SCOTUS_ALERT_WEBHOOKS_ENABLED = env.bool(
    "SCOTUS_ALERT_WEBHOOKS_ENABLED", default=False
)

##########################
# Texas alerts           #
##########################
# Keeps Texas search alert webhooks off until Texas hits are sent only to the
# webhook version that carries their uid. Alert emails are not affected.
TEXAS_ALERT_WEBHOOKS_ENABLED = env.bool(
    "TEXAS_ALERT_WEBHOOKS_ENABLED", default=False
)
