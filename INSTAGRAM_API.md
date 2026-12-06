# Importing posts through the Instagram API

"Import new posts" reads your profile through Meta's official Instagram Graph API
(Business Discovery). It does not log in to Instagram, use a browser, or read
Instagram's website. It walks the configured profile newest first, 50 posts per page,
and imports every post that is not in the cookbook yet. Hidden posts count as already
seen and are never imported again.

Menu paths below were written in December 2026 and may change. Check Meta's current
documentation if a screen looks different.

## Requirements

- Both accounts must be professional accounts (business or creator).
- The account you import from must be public and not age-restricted.
- You need a Meta developer account and a business portfolio.

## Setup

1. Register as a Meta developer at developers.facebook.com.
2. Create an app of the **Business** type and link it to your business portfolio.
3. Add the **Instagram** product to the app, then choose **API setup with Unified login**.
4. Request the permissions `instagram_basic` and `instagram_manage_insights`.
   Meta also adds `instagram_manage_messages` to the app, and it cannot be removed.
   The cookbook never calls any messaging endpoint, and its client has no code path
   that could.
5. Give your own Instagram account the **Instagram Tester** role. Then accept the
   invitation at instagram.com → Apps and websites → Tester Invites.
6. Generate an access token. A system-user token that does not expire was used for
   this project.
7. Put the token in `.env` (the file is git-ignored):

   ```sh
   INSTAGRAM_API_TOKEN=<your token>
   ```

The token is read on every run, so you can rotate it without restarting anything.

Development mode with Standard Access was enough for this use.

## What the token can do

Treat the token like a password. With the permissions above it can read your account's
insights, read and send your direct messages, and read public professional accounts.
The cookbook only uses the last of these.

To revoke it, do one of the following in Meta's business settings:
- delete the system user's token, or remove the system user;
- remove the app;
- delete the app.

## What a run does

1. Reads the token from `.env`.
2. Looks up the Instagram account the token belongs to.
3. Reads the configured profile's posts, 50 per page, newest first.
4. For each post not already in the cookbook: saves it, then downloads its photo and
   fills the recipe fields from the caption.
5. Saves each post as it goes, so a stop loses at most the post in progress. The next
   run continues where this one stopped.

The page shows "Posts reviewed: n of total" and "Imported: n". Photos are downloaded
about one per second. A first run over about 1,700 posts took about 1 h 51 min on one
profile (see [Observed](#observed-on-one-profile-december-2026)). A repeat run only reads
the profile and took about 2 minutes.

Instagram can ask the client to slow down. The run then waits (at most 60 minutes per
request, up to three times) and the page counts down the wait. The whole job stops after
6 hours; posts already imported are kept.

## Observed on one profile, December 2026

These are measurements from one live run. They are not Meta's documented limits.

- The API reported 1,730 posts for the profile, but returned 1,735 items across its pages.
  The reason is unexplained; no duplicate was stored.
- The first run imported 1,689 posts in 6,643 seconds (about 1 h 51 min). About 3,600
  seconds of that was one rate-limit wait, which began after 31 page requests made over
  47 minutes. The run resumed by itself and finished.
- A repeat run right after imported nothing: 128 seconds, 36 requests, no wait.
- Right after those runs, a URL import returned `rate_limited` in under 2 seconds.
- Recipe photos took about 270 MB in PostgreSQL for about 1,740 photos. Two imported
  posts had no photo.
- The page showed "about 60 min" for the whole wait, because the wait length is sent once.
  The page now counts it down.
- Nothing was logged when the wait began or when the URL import was limited, so the
  cause could not be diagnosed from the log. The log lines below were added for that.

## Known limitations

- A run that walks the whole profile uses most of the hourly allowance. For up to about
  an hour afterwards, a URL import or "Refresh Instagram source" can fail with the
  rate-limit message, and another run may pause.
- Every run walks the whole profile: about 36 requests and about 2 minutes for 1,735
  posts when nothing is new.
- Meta does not document the allowance per endpoint. It was only observed.

## Troubleshooting

| Message or reason code | Meaning and fix |
|---|---|
| `token_missing` | `INSTAGRAM_API_TOKEN` is not set in `.env`. Add it (step 7). |
| `token_invalid` | The token is malformed, expired, or revoked. Check for stray spaces, then create a new token. |
| `permission_missing` | The token lacks the permission needed for business discovery. Check the app's permissions. |
| `no_account` | The token is not linked to a professional Instagram account. Check the Tester invitation and the account type. |
| `profile_unavailable` | The configured profile is not public, is not professional, does not exist, or its username in `cookbook.toml` is wrong. |
| `rate_limited` | Instagram's rate limit is still in effect after the automatic waits. Try again later. |
| `unavailable` | Instagram could not be reached after retries. Check the network and try again. |
| `paging_stalled` | Instagram returned an unexpected page sequence. Posts already imported are kept. Try again later. |
| `api_error` | Instagram returned an unexpected response. Posts already imported are kept. Try again later. |

Meta's own error text is never logged or shown, because it can contain account names.

## Log lines

The server log gets only these numbers-only lines. The waiting and stopped lines are
printed when they happen. The usage line is printed at the end of every run.

- `Instagram API waiting: http=<n> code=<n> subcode=<n> wait=<s> requests=<n> app_usage=<a>/<b>/<c> buc_usage=<a>/<b>/<c>`
  when a rate-limit wait starts.
- `Instagram API usage: requests=<n> app_usage=<a>/<b>/<c> buc_usage=<a>/<b>/<c>` at the
  end of every run, whatever the outcome.
- `Instagram API stopped: reason=<code> http=<n> code=<n> subcode=<n>` when a run stops.
- `Instagram URL import stopped: reason=<code> http=<n> code=<n> subcode=<n>` when a URL
  import fails.

`-` stands for a number Meta did not send. The URL, shortcode, username and Meta's
message are never in these lines.

`app_usage` is the app's usage as Meta reports it in the `x-app-usage` header: three
integer percentages of the app's allowance, for `call_count`, `total_cputime` and
`total_time`. `buc_usage` takes the same three numbers from the
`x-business-use-case-usage` header, its first entry. The numbers come from the most
recent response that carried the header.

## URL import

In the recipe editor, pasting an Instagram post link fills in that post. Only posts from
the configured profile can be imported this way. Any other link returns "not found" and
the recipe is saved as a manual recipe with its link.

A URL import never waits. A network error, a rate limit or an unexpected response fails
at once, and the recipe is saved as a manual recipe with its link. The client never
follows redirects, so the token is never sent to another address.

## Unverified

These points were not checked against live data:

- **Rate limits.** Business Discovery falls under Meta's platform rate limits, which Meta
  documents as a rolling one-hour window. The waits and their limits are based on that
  documentation, not on measurements. The one observed wait is listed above.
- **Rate-limit error codes and the usage header.** The codes (4, 17, 32, 613, 80001–80014)
  and the `x-business-use-case-usage` header were not confirmed on Business Discovery.
  The observed wait was not logged with its code, so the code is still unknown.
- **Code 110** for non-professional or unknown accounts (`profile_unavailable`) is
  Meta's documented "invalid user" error. It was not observed on this endpoint.
- **CDN photo links** expire. A photo that cannot be downloaded leaves the post imported
  without a photo. "Refresh Instagram source" fetches a fresh link. The lifetime of a
  link has not been measured.
- **Meta Platform Terms.** Whether the terms allow storing another account's captions and
  photos in a local database was **not verified**. Checking this, and deciding whether
  the import is allowed, is your responsibility.

Observed once on the live run (see [Observed](#observed-on-one-profile-december-2026)):
the `name` field of Business Discovery works; the `after` cursor ends on the last page;
a rate limit was hit, and the wait-and-resume path worked.
