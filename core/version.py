"""Single source of truth for product and release metadata."""

APP_NAME = "OBSPlay"
APP_VERSION = "0.1.0"
PUBLISHER = "OBSPlay Project"
REPOSITORY_URL = "https://github.com/FleuWhite/OBSPlay"

# The public, token-free update endpoint is filled once the distribution
# repository exists.  Keeping the empty value safe-disables automatic checks
# in development and in private builds.
UPDATE_FEED_URL = ""
UPDATE_CHANNEL = "stable"
# Base64-encoded raw Ed25519 public key. An empty key disables updates safely.
UPDATE_PUBLIC_KEY = "d4HjK2y+EpPSlac3XXZ/DQ4WiArejQKhuicyUZVDXAY="

# These move independently: installing a new application build must not by
# itself rewrite user settings or the dedicated OBS profile.
CONFIG_SCHEMA_VERSION = 1
OBS_PROFILE_SCHEMA_VERSION = 1
