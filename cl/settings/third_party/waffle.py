"""Settings for Waffle feature flags, switches, and samples."""

import environ

env = environ.FileAwareEnv()

# Waffle re-caches a flag every time its key expires, on whatever request
# looks it up next. Use the non-essential alias so a full Redis can't turn that
# lookup into a 500; waffle already has the value from the database.
WAFFLE_CACHE_NAME = "non_essential"
WAFFLE_CREATE_MISSING_FLAGS = True
WAFFLE_CREATE_MISSING_SWITCHES = True
WAFFLE_CREATE_MISSING_SAMPLES = True
WAFFLE_FLAG_DEFAULT = env("WAFFLE_FLAG_DEFAULT", default=False)
WAFFLE_SWITCH_DEFAULT = env("WAFFLE_SWITCH_DEFAULT ", default=True)
