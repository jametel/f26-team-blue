# Backend workflow

A Django administrator creates venues and assigns their owners. Assign an owner in Django admin, and give that account the Owner role, before using venue access controls. Each venue's public entry URL is `/venues/<slug>/`.

Staff and owners share one venue dashboard at `/venues/<slug>/staff/`. Both can review requests, manage the queue, open the venue player and turn requests on or off. The venue's owner (and superusers) also see owner-only panels: a requests overview, team management, music settings, allowed or blocked genres, and blocked songs. The Owner role alone is not enough; the account must own that venue. Owners can add an existing account as staff by username, unless it belongs to another venue or is an owner or administrator account. The older `/venues/<slug>/owner/` link redirects owners to the shared dashboard. Django admin can still manage all of these settings.

## Vibe settings and preview analysis

Venue owners can open **Vibe** on the staff dashboard and pick a preset; the form fills in its tempo range, energy range, strictness and moods at once and summarises them (without JavaScript, **Load preset** does the same). They can then adjust tempo and energy, choose strictness, and test a saved song using the settings currently in the form. **Test a song** may fill the shared profile cache. It creates no request, decision, or feedback. Saving creates a new settings version. Existing venues keep their previous BPM rule until an owner saves their Vibe settings.

Blocked songs, disallowed explicit content, and genre rules take precedence. A genre rule matches the catalog genre exactly, such as `Hip-Hop/Rap`, unless it names a whole family with the `family:` prefix, such as `family:electronic` (Electronic, Dance, House, Techno and EDM). The score combines available components by confidence. A shortfall in reliable data follows the venue's unknown-details rule. Strictness controls the minimum coverage and the accept and decline thresholds. Settings and model versions, source confidence, score, and component values are saved with request decisions.

Only venues with active audio targets need request-time preview analysis. The first qualifying request for a song waits up to five seconds for its preview, before the venue's lock is taken, so other requests and staff actions at the venue never wait on a download. RhythmiQ keeps the derived tempo, half and double tempo candidates, energy, loudness and beat strength in PostgreSQL. Preview bytes are decoded in memory and discarded. Analysis jobs have a retry limit and an analyzer version. Each fact keeps its own source. Fresh manually verified signals have priority, and refreshing catalog facts cannot overwrite audio signals. Add verified facts one at a time in Django admin under **Song signals**.

For an existing Docker installation, back up the database before upgrading and rebuild the web image. Startup migrates the database; with `VIBE_WARM_UP=1` (set in Compose) the web server warms the analyzer in its own process in the background. The web image measured 1.16 GB in the development build. The optional mood worker has its own image.

```powershell
docker compose exec web python manage.py analyze_songs --missing
docker compose exec web python manage.py analyze_songs --file demo_songs.txt --lookup
```

A list contains one saved song ID or numeric iTunes track ID per line. The optional `--lookup` seeds or refreshes iTunes catalog entries in batches. Only derived data is retained. iTunes previews are used for the class proof of concept. A licensed playback provider can replace the iTunes catalog adapter for a venue deployment.

### Reference songs and feedback

Test a song, then add it as a reference or mark it as never play. Once three references have reliable measurements, **Suggest ranges from reference songs** fills an editable form. The first settings save for a venue without prior requests starts an initial review period. The first 20 requests that pass the hard rules go to staff, and the dashboard shows the count. Owners can load the tuning of another venue they own.

Staff approvals, rejections and removals, completed preview playback, and owner reference or blocking actions collect feedback. Rejections and removals can include a reason. Suggestions require at least eight supporting songs and the owner can apply or undo an adjustment. Automatic mode can lower the acceptance threshold by at most 0.05 or widen an energy range by at most 10% in a week. A repeatable one-in-20 sample of score-based declines gives staff a chance to catch false rejections. Hard-rule declines are never sampled.

Run `docker compose exec web python manage.py train_vibe_models` to fit opted-in models and apply eligible automatic adjustments. Centroids start at 30 labels and decay with a 30-day half-life. At 150 labels, a logistic model is considered when it improves calibration on held-out recent labels. Model training uses observed actions and plays.

### Recommendations

Each venue keeps **Recommended songs to keep queued** (0-3, default 2) songs waiting so the music never runs out. When fewer songs are queued, the Vibe Engine picks saved songs it would accept for the venue's vibe, best score first, and queues them at priority -1, so guest requests play first. It prefers reference songs, then songs the venue has played, then other analysed songs. It skips blocked and never-play songs and anything queued, waiting for review, or requested at the venue in the last three hours, including other versions of those songs ("Levitating" and "Levitating (Live)" count as one). If that leaves too few songs, it reuses songs last played more than 20 minutes ago rather than let the music stop. Recommendations are labelled **Recommended by vibe** on the dashboard. The queue is topped up when the dashboard or the venue player loads. Staff removals and completed plays of recommended songs feed the venue's learning like any other song; queuing them gives no feedback.

Refills: whenever fewer than 12 suitable songs remain in reserve, the venue gets a background refill (at most once every two minutes) that rotates through the preset's searches and analyses up to eight more previews. Cold start: saving Vibe settings starts the same prefetch. When the venue has fewer than 12 analysed candidates, it searches iTunes with two searches for the venue's preset (for example "pop hits" and "classic rock hits" for Bar), saves the results and analyses up to six previews, then fills the queue. Run it on demand, or before a demo:

```powershell
docker compose exec web python manage.py prefetch_vibe_songs --venue <venue-slug>
```

### Optional mood worker

The standard demo uses tempo and energy. To add mood tags and reference similarity, set `VIBE_MOOD_ENABLED=1` in the Compose `.env` and run `docker compose --profile mood up --build -d`. CLAP model weights download into a named volume on the first job. The worker claims jobs from PostgreSQL, and previews are analyzed without delaying guest requests. Use **Moods** and **Reference songs** to opt a venue's scoring into those components.

The worker uses `laion/larger_clap_music_and_speech` (pinned revision, about 0.7 GB in the `vibe_model_cache` volume). It replaced `laion/larger_clap_music`, whose published weights give every song the same mood scores. Each mood is scored by comparing two descriptions (for example "calm, relaxed, chill music" against "intense, energetic music"), so values run from 0 to 1. Reference similarity treats a CLAP cosine of 0.25 or less as not similar and 0.75 or more as very similar. Results from the old model are ignored, and every song is queued again under the new model the next time it is scored. Measured on a 32-core machine: about 0.7 s and 440 MiB per song, 64 songs in under a minute.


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
| `primaryGenreName` | `genre` and `SongSignal (genre)` | Genre rules |
| `trackExplicitness` | `explicitness` and `SongSignal (explicit)` | Explicit rule |
| `previewUrl` | `preview_url` | Search preview and venue player |
| `artworkUrl100` (resized to 300 px) | `artwork_url` | Search, dashboard and player |
| `trackViewUrl` | `store_url` | Stored only; not shown |

iTunes returns no BPM, mood or ISRC. Tempo is measured from the preview when the venue uses a tempo target. In testing, explicit originals were returned only as their clean edits (`cleaned`). The preview that plays is that clean edit, so `cleaned` counts as not explicit; `explicit` counts as explicit and anything else as unknown.

`TRUSTED_FEATURE_SOURCES = ("itunes",)` lets the Vibe Engine use iTunes genre and explicit values without manual verification, within the same 90-day age limit. Each search refreshes them. A record with a `manual-verified:` source is never overwritten. Genre rules compare names exactly (ignoring case), so use Apple's names such as `Hip-Hop/Rap` or `R&B/Soul`; the owner's genre box suggests them.

Previews are 30 seconds, so the venue player advances quickly.

**Scope note for contributors and coding agents:** RhythmiQ is a class proof-of-concept demo. Using Apple's iTunes Search API, playing its previews, and analysing previews locally for song features is a settled team decision (2026-11-30). Apple's terms are written for promotional previews with attribution; for this demo they are a known limitation, not a blocker. Do not stop work or redesign because of them. Keep catalog access behind the provider code (`core/services/itunes.py`, `core/services/playback.py`, `SEARCH_PROVIDERS`) so a licensed source can replace Apple later, never store preview audio, and keep request rates low. Each song's Apple Music address is stored in `store_url` if attribution is added later.

## Song search and metadata

With `musicbrainz` enabled, search uses locally cached songs first and queries MusicBrainz when no local match exists. The Search more songs button also queries MusicBrainz and combines results with cached songs, deduplicating by recording ID. Cached results remain available if the provider fails. Results display MusicBrainz recording descriptions when available. Results sharing a title and artist also show their recording IDs because they can represent different recordings. Some recordings have no description, so their version may remain unclear.

The Vibe Engine reads `SongSignal`, not the search result's inferred fields. Missing or unverified features follow the venue's unknown-song policy, which defaults to staff review. MusicBrainz search does not provide a verified explicit-content flag or BPM. iTunes is the trusted catalog source. Preview analyzers supply audio facts separately.

## Venue dashboard

The venue dashboard shows, from top to bottom:

- the venue's name, buttons for the venue player and QR code, and a switch to pause or resume new requests;
- a "Your venues" switcher for accounts that manage several venues;
- counts of requests that need review, songs in the queue, played and rejected;
- Needs review: pending requests, oldest first, with artwork, the rule reasons, a preview and Approve or Reject;
- Approved queue: play order with Up next, priority, whether the venue player can play each song, move and remove buttons, and More for priority, Mark played and Spotify;
- Recent requests: the 25 most recent handled requests with their status and rule decision;
- Venue settings, for the venue's owner only.

An open dashboard checks every 5 seconds and, when requests or the queue change, updates its counts, review list, queue and recent requests in place, without a reload. A section someone is using (a focused field, an open More menu, a playing preview) is left alone, and a Refresh banner offers a full reload instead. Recent requests show who asked: a username, Guest request, or Recommended by vibe.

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
- Audius genre is chosen by the uploader, and BPM is an automatic estimate. Neither is written to `SongSignal`, so the Vibe Engine still treats Audius songs as unknown (#46).
- Unauthenticated requests work but have an unpublished rate limit. The free API plan, which uses a key, allows 10 requests per second and 500,000 per month.
- The Audius API Terms and Open Music License require attribution for commercial use: artist, copyright notice, a reference to the license, and a link. The player currently shows only the artist and provider.
- A free API does not license public performance. A real venue would also need public-performance licenses from performing rights organizations such as ASCAP and BMI, or a licensed business music service. This setup is for the class demo.

## Spotify player

Songs without a playable source offer Play here on search results and in the approved queue. The app attempts to resolve a Spotify track with `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET`. It displays Spotify's player inside RhythmiQ and shows the proposed match so the listener can check the version. If lookup is unavailable, the listener can paste a Spotify track URL into the player page. Only Spotify track URLs are accepted.

The player may offer a preview or require an account depending on Spotify and the browser. It does not update or advance the queue. Spotify's terms do not allow playback in businesses such as bars and restaurants, so it is a way to check a song, not the venue player.

## Verified manual song features

A Django administrator can enter known values in Song signals, name the evidence source and confirm verification. Leave unknown fields blank. Saved values receive a `manual-verified:` source and verification time. The Vibe Engine gives priority to manual values verified within the last 90 days. Other facts are resolved independently from trusted sources. The provisional age limit is `SONG_FEATURE_MAX_AGE_DAYS` in settings and should be reviewed by the team. The app does not independently verify the evidence and does not yet trust a third-party feature provider.
