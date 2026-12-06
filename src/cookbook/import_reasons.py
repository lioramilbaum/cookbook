"""Why an import stopped early, keyed by a code the UI can localize."""

from __future__ import annotations

# The English text is for logs and API clients; the page shows a translation of the code.
# None of these texts may contain a token, a username, a caption or Meta's own message.
REASONS: dict[str, str] = {
    "token_missing": "INSTAGRAM_API_TOKEN is not set. Add it to .env as described in INSTAGRAM_API.md.",
    "token_invalid": "INSTAGRAM_API_TOKEN is not a valid access token, or it has expired or been revoked. See INSTAGRAM_API.md.",
    "permission_missing": "The access token does not have the permission needed to read the profile. See INSTAGRAM_API.md.",
    "no_account": "The access token is not linked to an Instagram professional account. See INSTAGRAM_API.md.",
    "profile_unavailable": "The configured Instagram profile could not be read. It must be a public professional account. See INSTAGRAM_API.md.",
    "rate_limited": "Instagram's rate limit is still in effect. Try again later.",
    "unavailable": "Instagram could not be reached. Try again later.",
    "paging_stalled": "Instagram returned an unexpected page sequence. Try again later.",
    "api_error": "Instagram returned an unexpected response. See INSTAGRAM_API.md, then try again later.",
}
