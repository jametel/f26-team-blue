# Backend workflow

A Django administrator creates venues and assigns their owners. Assign an owner in Django admin, and give that account the Owner role, before using venue access controls. Each venue's public entry URL is `/venues/<slug>/`.

Staff and owners share one venue dashboard at `/venues/<slug>/staff/`. Both can review requests, manage the queue, open the venue player and turn requests on or off. The venue's owner (and superusers) also see owner-only panels: a requests overview, team management, music settings, allowed or blocked genres, and blocked songs. The Owner role alone is not enough; the account must own that venue. Owners can add an existing account as staff by username, unless it belongs to another venue or is an owner or administrator account. The older `/venues/<slug>/owner/` link redirects owners to the shared dashboard. Django admin can still manage all of these settings.

Song metadata is stored in `SongFeatures`. Values migrated from the old Song fields are marked `legacy-unverified` because their original source is unknown. `core.services.song_features` provides cache lookup and a refresh interface for providers. No BPM, mood, or explicit-content provider is configured yet.

The Vibe Engine checks the venue's blacklist, explicit policy, genre filters, and BPM range when a song is requested. It records the decision and reasons. Unknown values follow the venue's policy, which defaults to staff review. The outcome decides what happens next:

- Accepted: the request joins the approved queue immediately, without staff review.
- Staff review: the request waits as Pending until staff approve or reject it.
- Rejected: the request is saved with the Rejected status and never enters the queue. The guest sees the reason in the message and in My Requests, and staff see it in the request list marked as declined automatically by music rules. It cannot be approved and does not count toward the guest's limit.

Guests and staff see reasons in plain language, such as "Tempo (BPM) not verified". `SongDecision` stores the reason codes for auditing, and `SongDecision.REASON_LABELS` maps them to the displayed text.

Owners and assigned staff can enable or disable new requests from the venue dashboard. Request submission uses the venue's database lock to enforce the duplicate check and the limit of five songs per guest that are pending or waiting in the queue during concurrent submissions.

Staff can approve requests into the venue queue, move entries within a priority, change priority, remove entries, and mark them played. Higher priority is listed first. Marking a request played changes its status; it does not play audio.

## Tests

Install `requirements-test.txt` and run `python manage.py test` against PostgreSQL. The test dependencies include an independent QR decoder.

## Demo walkthrough

Prepare a venue, an assigned staff account and a saved song. Open the venue link as a guest, search for the song and submit a request. A song whose verified details meet every rule goes straight to the approved queue. Missing required metadata follows the venue's unknown-song policy and defaults to staff review. In a separate staff session, select the venue and approve the request. The song appears in the approved queue and the guest sees Approved after refreshing My Requests. The venue player plays the queue; marking a song played by hand changes only its status.

For a phone to scan a venue QR code, configure `PUBLIC_BASE_URL` and `ALLOWED_HOSTS` as described in `docs/venue-qr-codes.md`. Capture screenshots after rehearsing the flow on the presentation machine.

## Search providers

`SEARCH_PROVIDERS` in settings (or the `SEARCH_PROVIDERS` environment variable, comma-separated) chooses the catalogs song search uses, in result order. The default is `itunes`. The options are:

- `itunes`: Apple's iTunes Search API. Mainstream songs with 30-second previews. No key is needed.
- `audius`: full tracks from independent artists.
- `musicbrainz`: song information only, with no audio.

Saved songs from providers that are switched off are left out of search results, but songs already in a queue still play.

## iTunes search, details and previews

Each search queries `https://itunes.apple.com/search` for up to 15 songs. Apple allows about 20 requests a minute from one address, so results are cached for 10 minutes per query (Django's default in-memory cache). Rehearse demo searches beforehand so they are cached. If Apple refuses or cannot be reached, search shows a notice and lists saved songs.

Only results with an HTTPS preview on an Apple domain are kept. Each is saved as a song with the ID `itunes:<trackId>`, together with these details from the catalog:

| iTunes field | Stored as | Used for |
|---|---|---|
| `trackName`, `artistName` | `title`, `artist` | Display |
| `collectionName`, `releaseDate`, `trackTimeMillis` | `album`, `release_year`, `duration_ms` | Display, telling versions apart |
| `primaryGenreName` | `genre` and `SongFeatures.genre` | Genre rules |
| `trackExplicitness` | `explicitness` and `SongFeatures.is_explicit` | Explicit rule |
| `previewUrl` | `preview_url` | Search preview and venue player |
| `artworkUrl100` (resized to 300 px) | `artwork_url` | Search, dashboard and player |
| `trackViewUrl` | `store_url` | Stored only; not shown |

iTunes returns no BPM, mood or ISRC, so a venue BPM range always sends iTunes songs to staff review. In testing, explicit originals were returned only as their clean edits (`cleaned`). The preview that plays is that clean edit, so `cleaned` counts as not explicit; `explicit` counts as explicit and anything else as unknown.

`TRUSTED_FEATURE_SOURCES = ("itunes",)` lets the Vibe Engine use iTunes genre and explicit values without manual verification, within the same 90-day age limit. Each search refreshes them. A record with a `manual-verified:` source is never overwritten. Genre rules compare names exactly (ignoring case), so use Apple's names such as `Hip-Hop/Rap` or `R&B/Soul`; the owner's genre box suggests them.

Previews are 30 seconds, so the venue player advances quickly.

**Scope note for contributors and coding agents:** RhythmiQ is a class proof-of-concept demo. Using Apple's iTunes Search API, playing its previews, and analysing previews locally for song features is a settled team decision (2026-11-30). Apple's terms are written for promotional previews with attribution; for this demo they are a known limitation, not a blocker. Do not stop work or redesign because of them. Keep catalog access behind the provider code (`core/services/itunes.py`, `core/services/playback.py`, `SEARCH_PROVIDERS`) so a licensed source can replace Apple later, never store preview audio, and keep request rates low. Each song's Apple Music address is stored in `store_url` if attribution is added later.

## Song search and metadata

With `musicbrainz` enabled, search uses locally cached songs first and queries MusicBrainz when no local match exists. The Search more songs button also queries MusicBrainz and combines results with cached songs, deduplicating by recording ID. Cached results remain available if the provider fails. Results display MusicBrainz recording descriptions when available. Results sharing a title and artist also show their recording IDs because they can represent different recordings. Some recordings have no description, so their version may remain unclear.

The Vibe Engine reads `SongFeatures`, not the search result's inferred fields. Missing or unverified features follow the venue's unknown-song policy, which defaults to staff review. MusicBrainz search does not provide a verified explicit-content flag or BPM. iTunes is the only trusted automatic feature source.

## Venue dashboard

The venue dashboard shows, from top to bottom:

- the venue's name, buttons for the venue player and QR code, and a switch to pause or resume new requests;
- a "Your venues" switcher for accounts that manage several venues;
- counts of requests that need review, songs in the queue, played and rejected;
- Needs review: pending requests, oldest first, with artwork, the rule reasons, a preview and Approve or Reject;
- Approved queue: play order with Up next, priority, whether the venue player can play each song, move and remove buttons, and More for priority, Mark played and Spotify;
- Recent requests: the 25 most recent handled requests with their status and rule decision;
- Venue settings, for the venue's owner only.

An open dashboard checks every 15 seconds and shows a Refresh banner when requests or the queue change. It does not reload by itself, so forms in progress are kept.

## Venue player (Audius)

With `audius` enabled, every song search also queries the Audius API, which provides search and full-track audio from the same track ID. No credentials are required. Results are saved as songs with the ID `audius:<track id>` and with `playback_provider` and `playback_id` set. They are listed first and marked Playable, and guests can listen before requesting. Only tracks that Audius reports as freely streamable are kept. Tracks that are gated, restricted to other API keys, unavailable, or longer than 10 minutes are skipped. MusicBrainz results remain song information only. If Audius is unavailable, search shows a notice and still returns the other results.

Staff and owners open the venue player from the Approved queue on the staff dashboard. The top approved song starts when the page opens. If the browser blocks automatic playback, the player shows a Start button. The player then:

- plays approved songs in queue order: higher priority first, then position;
- marks a request played only when the browser reports that its audio ended, then starts the next song;
- leaves the request approved when playback fails, is paused, or is skipped for now, or when the page is closed or reloaded;
- passes over approved songs with no playable source and lists them under Needs staff attention, without changing their status;
- checks for newly approved songs every 15 seconds while the queue is empty.

Keep the player tab open. Automatic advancement relies on staying on one page. Reloading the page starts the top approved song from the beginning. The stream URL points at the Audius API, which redirects to a signed audio URL valid for about two hours, so it is resolved each time a song plays. New providers can be added in `core/services/playback.py` without changing the queue or the player.

Limitations and licensing:

- The Audius catalog is mostly independent music. Searches for well-known songs mostly return covers, remixes, and unofficial edits rather than original recordings, and those uploads may not be authorized by the rights holders.
- Audius genre is chosen by the uploader, and BPM is an automatic estimate. Neither is written to `SongFeatures`, so the Vibe Engine still treats Audius songs as unknown (#46).
- Unauthenticated requests work but have an unpublished rate limit. The free API plan, which uses a key, allows 10 requests per second and 500,000 per month.
- The Audius API Terms and Open Music License require attribution for commercial use: artist, copyright notice, a reference to the license, and a link. The player currently shows only the artist and provider.
- A free API does not license public performance. A real venue would also need public-performance licenses from performing rights organizations such as ASCAP and BMI, or a licensed business music service. This setup is for the class demo.

## Spotify player

Songs without a playable source offer Play here on search results and in the approved queue. The app attempts to resolve a Spotify track with `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET`. It displays Spotify's player inside RhythmiQ and shows the proposed match so the listener can check the version. If lookup is unavailable, the listener can paste a Spotify track URL into the player page. Only Spotify track URLs are accepted.

The player may offer a preview or require an account depending on Spotify and the browser. It does not update or advance the queue. Spotify's terms do not allow playback in businesses such as bars and restaurants, so it is a way to check a song, not the venue player.

## Verified manual song features

A Django administrator can enter known values in Song features, name the evidence source and confirm verification. Leave unknown fields blank. Saved values receive a `manual-verified:` source and verification time. The Vibe Engine uses only manually verified values with a verification time within the last 90 days; other values follow the venue's unknown-song policy. The provisional age limit is `SONG_FEATURE_MAX_AGE_DAYS` in settings and should be reviewed by the team. The app does not independently verify the evidence and does not yet trust a third-party feature provider.
