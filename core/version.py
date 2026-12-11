"""Single source of truth for product and release metadata."""

APP_NAME = "OBSPlay"
APP_VERSION = "0.2.0"
PUBLISHER = "OBSPlay Project"
REPOSITORY_URL = "https://github.com/FleuWhite/OBSPlay"

# Signed manifest attached to the newest GitHub release of the public repo.
# An empty value disables automatic checks.
UPDATE_FEED_URL = (
    "https://github.com/FleuWhite/OBSPlay/releases/latest/download/obsplay-update.json"
)
UPDATE_CHANNEL = "stable"
# Base64-encoded raw Ed25519 public key. An empty key disables updates safely.
UPDATE_PUBLIC_KEY = "qzyKjDBDlsdhVNJg0Q0CLlEKcvggDLE1nFBtXjhFE9M="

# These move independently: installing a new application build must not by
# itself rewrite user settings or the dedicated OBS profile.
CONFIG_SCHEMA_VERSION = 1
OBS_PROFILE_SCHEMA_VERSION = 1
