# Last.fm Recommendations Enhanced

Personal recommendations from Music Assistant (MA), plus general Last.fm charts,
genre selections, and dynamic playlists. Playback is handled by MA; your library,
favorites, and listening history are not modified.

## Requirements

- Set up the provider under Plugins. If you have an existing Metadata instance,
  remove it before setting up the provider again; there is no automatic migration.
- Your own [Last.fm API key](https://www.last.fm/api/account/create). No key is
  bundled, and no Last.fm login, username, or API secret is required.
- Select an enabled MA user during setup. Their listening history, favorites, and
  available music sources are used for personalization, and only that user can see
  the personalized rows. To change the user, run setup again and change the
  "Music Assistant user for recommendations" setting (`recommendation_user_id`).

## Operation

- Recommendations are built 20 seconds after startup and then refreshed in the
  background every 24 hours. Each row and its playlists become available as soon
  as that row has finished building. A row with at least one usable new item replaces
  its previous result, even if some lookups fail. An empty result keeps the previous
  row for the same user, if available. A playlist counts only if it has tracks. Failed
  rows are tried again at the next regular refresh, not on a separate timer.
  Random selections are made only during a build or refresh, not when you open a list.
- Results include only media that can be resolved through visible MA music sources.
  Bounded candidate lists, availability, and filters may leave rows short or empty.
  The provider does not scan catalogs.
- Media lookup first uses matching cache entries or MusicBrainz/library matches.
  It then searches available sources that support search, including local providers,
  in the order MA returns them. The first matching result ends the search; results
  are not distributed evenly across sources.
- All instances share a limit of 5 Last.fm requests per second. Rate limits trigger
  a shared cooldown of at least 60 seconds. A longer `Retry-After` takes precedence,
  including on retries. A timed-out Last.fm read or a timeout surfaced directly
  by a music source is retried at most twice, after 1 and 2 seconds.
- Playlists are dynamic and cannot be edited. They are not saved as permanent MA
  playlists, and their links may become invalid if the profile changes.

The [Last.fm API Terms of Service](https://www.last.fm/api/tos) apply.
Last.fm does not grant streaming rights; audio comes from MA music sources.

## Translations

All translations for this provider are maintained in these local files:

- [translations/en.json](translations/en.json): English source text and fallback.
- [translations/de.json](translations/de.json): German translations.

The provider reads these files directly when building folders and mood playlists
and uses them to translate their names. It uses the preferred language in the
server's Metadata settings, not the language of each client. Language changes
take effect on the next refresh.
For Docker, mount the entire provider directory. No changes to server code or
central translation files are needed. This also works with 2.11 Beta 7 because
it does not require the provider translation API from newer server versions.
Additional languages use the same nested JSON structure in
`translations/<language>.json`; missing entries fall back to English.
The local files are not included in the central English translation catalog.
Mood mixes use server-rendered, text-free pictograms with a distinct color pair
for each mood. Their covers are independent of the UI language and track artwork.
The bundled font is a 29-codepoint subset of [Google Material Symbols Outlined](https://github.com/google/material-design-icons/tree/master/variablefont)
(Copyright 2026 Google LLC, Apache License 2.0), extracted with fontTools from
the upstream variable font. Both use `FILL=1`, `wght=400`, and `GRAD=0`.
Mood covers use `opsz=48`; seasonal motifs use `opsz=24`.
The Apache 2.0 license is included in the repository's `LICENSE`.
Featuring mixes use `Ft. <lead artist>` as the cover heading. The lead portrait
rises above two smaller circular portraits of other artists in the mix, with no
motifs. Background-colored borders separate the overlapping portraits.
Missing portraits keep their slots rather than showing track or album artwork.
Mood, seasonal, featuring, and artist radio covers publish two thumbnails.
The first is the light/default cover (`theme-v1-<hash>.png`); the matching
`theme-v1-<hash>-dark.png` uses the same layout and preserves portrait colors.
Mashin selects the thumbnail for its active theme through the standard image
proxy. Other clients can continue using the first thumbnail. Both files are
generated on recommendation refresh and retained together.
Seasonal tag mixes scatter motifs of different sizes around a round artist
portrait cropped by the lower edge when artwork is available. Each cover repeats
one randomly selected motif from its seasonal pool, shared across both themes.
All seasons include Music Note, Star, Star Shine, and the custom four-point
sparkle. The sparkle is the only motif drawn without a font glyph.
If the third motif does not fit above the portrait, the layout tries positions
around its shoulders without reducing the minimum icon size or clearance.

## Folders and Selection Logic

MA's `week` covers the last 7 days and `month` covers the last 30 days, counted
back from the background build rather than by calendar period. MA tracks and
artists include media identities from streaming providers. Listening history and
favorites come from MA; tags and rankings come from Last.fm, as noted in the
table. Excluding current rotation removes identities from up to 500 of MA's
top items for the month.

**MA seed weighting:** The listening score for an MA track or artist is
`MA monthly plays + 2 * MA weekly plays + 0.1 * MA all-time plays`.
Scores are divided by the highest score in the selection to normalize them to 0
through 1. If the maximum is 0, they stay at 0. MA favorites then receive a bonus
of 0.2. An unplayed MA favorite therefore scores 0.2, and an MA seed score can
reach 1.2. Only available, distinct MA media items are used as seeds.

**MA track seeds** combine top MA tracks from `month`, `week`, and `all_time`
with favorite MA tracks. MA seed weighting determines their order.
**MA artist seeds** are built the same way from top and favorite MA artists.
The table gives the number of seeds used for each collection.

**Seed repeats:** MA seed items can occupy at most 20% of the result limit for
seed-based recommendations, regardless of the actual list length. Recently played
media are still eligible. Only the exact seed items count toward this cap, not
other tracks or albums by a seed artist.

**Last.fm similarity weighting:** Each Last.fm recommendation candidate receives
`MA seed score * Last.fm match`. Artist matches are used as returned. Track matches
are normalized against the strongest valid match in each response so that different
Last.fm scales do not outweigh MA seed weighting. If all matches are 0, they stay
at 0. Missing or invalid matches fall back to `1 / Last.fm list rank`, but a valid
match of 0 is kept. Contributions for the same candidate are added together, then
the totals are normalized and sorted in descending order. The inherited MA favorite
bonus is not added again.

**Random selection without quotas:** Recommendation and discovery lists take
the top `min(3 * result limit, available candidates)` after weighting to form the
selection pool. The pool is shuffled and candidates are resolved up to the result
limit. Charts and MA most-played rows keep their rankings. Rediscovery first
excludes the month's top items, then randomly selects up to 50 tracks from the
top 150 remaining historical tracks. Selections stay the same until the next
successful build. Randomization reduces repeats but does not guarantee different results.

**Personal artist playlists:** MA seed weighting determines which playlists to
build. Within each playlist, valid Last.fm `match` scores determine contributions;
the seed itself receives a score of 1. Distinct artists are processed in descending
score order, with no additional artist limit. The track quota is
`ceil(50 * artist score / sum of artist scores)`, with no minimum quota.
For each artist, fetch their Last.fm top tracks, shuffle the top
`min(3 * track quota, 25)`, and resolve tracks through MA sources up to the quota
before querying the next artist. Stop as soon as the playlist reaches 50 tracks.
Positive quotas are caps, not reserved slots. A score of 0 gives a quota of 0.
Artists with zero quotas are used only after artists with positive quotas, to fill
any remaining slots using the remaining capacity instead of a minimum quota. The
fallback pool is `min(3 * remaining capacity, 25)` and the log shows `fallback=True`.
The pool limits any artist's contribution to 25 tracks. The finished playlist is
shuffled again. There is no separate bonus for MA favorite tracks.

**Global artist radios:** The seed artist from the charts receives a score of 1.
Up to 2 distinct similar artists are selected by Last.fm match, using the list-rank
fallback for missing matches. Track quotas are calculated only after this selection,
using the sum of the selected scores. Random selection, sequential media lookup,
and the final shuffle work as in personal artist playlists, with no queries for
additional artists.

**Personal genre profile:** Last.fm tags for MA artist seeds come from
`artist.getTopTags` and are filtered to select genres. Tag weights come from Last.fm
counts or fall back to `1 / Last.fm tag rank`. Each artist's genre weights are
normalized to sum to 1, then multiplied by their MA seed score. Contributions are
added per genre and normalized. The highest-scoring genres determine the personal
genre rows and playlists.

**Related genre profile:** For each seed artist, select the closest Last.fm match
from `artist.getSimilar`. That artist receives `MA seed score * Last.fm match`,
using the list-rank fallback described above. Their Last.fm tags are weighted as
in the personal genre profile. Genres from the main profile are excluded and the
highest-scoring remaining genres are selected.

**Personal album selection:** MA artist seeds, including favorite MA artists,
provide similar artists from Last.fm's `artist.getSimilar`. Each seed has a match
of 1 for itself; similar artists use their Last.fm match with the list-rank fallback
described above. Count each artist once per seed and add `MA seed score * match`
contributions across seeds. Process all artists in descending order of total score,
without limiting the selection to 3 album sources.
The album quota is `ceil(result limit * artist score / sum of artist scores)`,
with no minimum quota. If the total score is 0, the quota is 0.
For each artist, fetch `artist.getTopAlbums`, shuffle their top
`min(3 * album quota, 10)` albums, and resolve distinct albums through MA sources
up to the quota before moving to the next artist.
Positive quotas are caps, not reserved slots. Artists with zero quotas are used to
fill remaining slots only after artists with positive quotas. Their pool is
`min(3 * remaining capacity, 10)` and the log shows `fallback=True`.
When a pool runs out, selection for that artist ends. Stop at 35 albums and
shuffle the finished selection. There are no separate MA album seeds, album scores,
or bonuses for MA favorite albums.

**Albums by popular artists:** Up to 10 top-ranked chart artists serve as sources.
Each receives the same quota, `ceil(35 / number of sources)`. For each artist,
shuffle the top `min(3 * album quota, 10)` albums and resolve them up to the quota
before querying the next artist. Stop at 35 albums and shuffle the finished
selection again. Personal scores and favorite bonuses do not apply.

**Last.fm requests and filling results:** Last.fm requests use `limit=50`, except
for tag lists with larger random pools: `tag.getTopTracks` returns up to 150
candidates, `tag.getTopArtists` up to 75, and `tag.getTopAlbums` up to 105.
Each needed list uses one cached, rate-limited request with no pagination. Local
selection limits for genres and seed artists still apply. Candidates are resolved
one at a time through MA sources in the prepared order. Missing, duplicate, or
excluded matches are skipped in favor of the next candidate. Resolution stops at
the result limit or when the pool runs out, not after a fixed number of misses.
Rate limits and temporary source errors are handled separately from ordinary misses.

**Seasonal playlists (`global_seasonal_playlists`):** Up to 12 generated playlists.
The server's local date selects the base season at refresh time: spring (March
to May), summer (June to August), autumn (September to November), or winter
(December to February). During Halloween (October 15 to 31), Christmas
(December 1 to 26), or New Year (December 27 to January 3), up to 10 mixes are
for the occasion. The base season has two reserved slots, one for its main tag
and one for a playable subtag. Outside those dates, the base season can fill
all 12 slots. Only each theme's main tag uses Last.fm `tag.getTopTracks` and
resolves tracks through MA. Curated subtags are shuffled and searched as provider
playlists. For each subtag, the top three hits are tried in random order until
one has at least 25 playable tracks. If none qualifies, the next subtag is tried.
The generated mix keeps all playable tracks in source order without a
50-track cap. Each theme fills its
quota or stops when it runs out of matches. Mixes use title-cased tag names and
seasonal artwork; the source playlists themselves are not shown.
Their covers cycle through 20 contrasting color pairs in folder order, using
every pair once before repeating any.

| Folder ID | Title | Contents | Selection logic |
| --- | --- | --- | --- |
| `user_recommendations` | Track Recommendations | Up to 50 personalized track recommendations. | Up to 15 MA track seeds, including favorites, each with up to 50 Last.fm matches from `track.getSimilar`, ranked by Last.fm similarity weighting. Form a random selection pool from distinct candidates and resolve tracks through MA sources. |
| `user_genre_playlists_monthly` | Your Genre Playlists | Up to 15 playlists for your highest-scoring genres, with up to 50 tracks each. | Up to 15 MA artist seeds with up to 5 filtered Last.fm genres each. Select the highest-weighted genres. Build a random selection pool of up to 150 tracks from `tag.getTopTracks`, weighted by normalized list rank plus a 0.2 bonus for MA favorite tracks. Limit each artist to 10 tracks. |
| `user_top_artists_monthly` | Your Most-Played Artists | Up to 50 artists ranked over the last 30 days. | Only MA's `statistics/top_items`, with `media_type=artist` and `period=month`. Keep the play-count ranking and remove unavailable or duplicate identities. No favorite bonuses or Last.fm data. |
| `user_top_tracks_monthly` | Your Most-Played Tracks | Up to 50 tracks ranked over the last 30 days. | Only MA's `statistics/top_items`, with `media_type=track` and `period=month`. Keep the play-count ranking and remove unavailable or duplicate identities. No favorite bonuses or Last.fm data. |
| `user_artist_recommendations` | Artist Recommendations | Up to 25 relevant artists you have listened to less. | Up to 10 MA artist seeds, including favorites, each with up to 50 Last.fm matches from `artist.getSimilar`, ranked by Last.fm similarity weighting. Form a random selection pool from distinct candidates and resolve artists through MA sources. |
| `user_artist_playlists_monthly` | Your Artist Playlists | Up to 18 dynamic artist playlists with up to 50 tracks each, such as Featuring Radiohead. | Up to 18 MA artist seeds, including favorites, determine the playlists. Each seed has up to 50 similar artists from `artist.getSimilar`. The seed receives a score of 1 and similar artists use their match scores to determine track quotas. For each artist needed, fetch up to 50 tracks from `artist.getTopTracks`, shuffle the top `min(3 * track quota, 25)`, and resolve tracks through MA sources up to the quota. Stop at 50 tracks and shuffle the playlist. |
| `user_album_recommendations` | Album Recommendations | Up to 35 albums that match your taste. | Up to 10 MA artist seeds, including favorites, each with up to 50 similar artists from Last.fm. Process artists by combined seed and match score. For each artist, randomly select from their top `min(3 * album quota, 10)` albums and resolve them through MA sources up to the quota. |
| `user_top_albums_monthly` | Your Most-Played Albums | Up to 50 albums ranked over the last 30 days. | Only MA's `statistics/top_items`, with `media_type=album` and `period=month`, based on MA's mapping of played tracks to albums. Keep the play-count ranking. No album favorite bonuses or Last.fm data. |
| `user_rediscovery_tracks` | Not Played in a While | Up to 50 previously often-played tracks outside your current rotation. | Only MA's `statistics/top_items`, with no MA favorite bonus or Last.fm data. Take up to 500 MA all-time top tracks and exclude up to 500 MA monthly top tracks by URI. Randomly select up to 50 from the top 150 remaining available historical track identities. The row is empty when there are 500 MA monthly results. |
| `user_genre_artists_{genre_key}` | Artists from Your Favorite Genre: {Genre} | Up to 3 rows for your top genres, with up to 25 artists each. | Use up to 15 MA artist seeds, including favorites, with up to 5 filtered Last.fm genres each. Select the 3 highest-weighted genres and fetch up to 75 candidates per genre from `tag.getTopArtists`. Up to 3 MA artist seeds contribute their MA seed scores, and up to 50 similar artists per seed from `artist.getSimilar` contribute their Last.fm similarity weights. Add and normalize contributions, then form a random pool from genre candidates only. Candidates with no contribution score 0. Do not include genre weight in the artist score. Resolve artists through MA sources. |
| `global_top_tracks` | Global Track Charts | Up to 50 top-ranked Last.fm tracks. | Only Last.fm's `chart.getTopTracks`. Keep the Last.fm ranking and resolve tracks through MA sources. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `de_top_tracks` | Germany Track Charts | Up to 50 top-ranked tracks among Last.fm listeners in Germany. | Only Last.fm's `geo.getTopTracks`, with `country=Germany`, covering the last week according to the Last.fm API documentation. Keep the Last.fm ranking. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `global_top_artists` | Global Artist Charts | Up to 25 globally popular artists. | Only Last.fm's `chart.getTopArtists`, with up to 50 candidates. Keep the Last.fm ranking. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `de_top_artists` | Germany Artist Charts | Up to 25 popular artists in Germany. | Only Last.fm's `geo.getTopArtists`, with `country=Germany` and up to 50 candidates. Keep the Last.fm ranking. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `global_popular_artist_albums` | Albums by Globally Popular Artists | Up to 35 albums, not an album chart. | Up to 10 top-ranked Last.fm artists from `chart.getTopArtists` serve as album sources. Divide the result limit evenly among the artists and round up to get the album quota. Fetch up to 50 albums per artist from `artist.getTopAlbums`, shuffle the top `min(3 * album quota, 10)`, and resolve albums through MA sources up to the quota. Stop at 35 albums and shuffle the selection. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `de_popular_artist_albums` | Albums by Popular Artists in Germany | Up to 35 albums based on the German artist ranking. | Up to 10 top-ranked Last.fm artists from `geo.getTopArtists` with `country=Germany` serve as album sources. Divide the result limit evenly among the artists and round up to get the album quota. Fetch up to 50 albums per artist from `artist.getTopAlbums`, shuffle the top `min(3 * album quota, 10)`, and resolve albums through MA sources up to the quota. Stop at 35 albums and shuffle the selection. No personal MA history, favorite bonuses, or current-rotation exclusions. |
| `global_genre_playlists` | Discover Genre Playlists | Up to 30 playlists for global discovery genres and subgenres, with up to 50 tracks each. | Select distinct, filtered global Last.fm tags from `chart.getTopTags`. Use one `tag.getTopTracks` request per tag to build a random pool of up to 150 track candidates. Shuffle distinct candidates and resolve up to 50 tracks through MA sources, replacing missing matches with more candidates. No per-artist track cap, personal MA seeds, MA history, favorite bonuses, or current-rotation exclusions. |
| `global_genre_albums_{genre_key}` | {Genre}: Discover Albums | Up to 3 rows for global discovery genres, with up to 35 albums each. | At refresh, draw three distinct genres from the first 15 filtered `chart.getTopTags` genres, or use all candidates if at most three remain. Share the selection with the artist rows. Build a random pool of up to 105 Last.fm albums per genre from `tag.getTopAlbums`. No personal MA seeds, MA history, favorite bonuses, or current-rotation exclusions. |
| `global_genre_artists_{genre_key}` | {Genre}: Discover Artists | Up to 3 rows for global discovery genres, with up to 25 artists each. | Use the same genre selection as the album rows. Build a random pool of up to 75 Last.fm artists per genre from `tag.getTopArtists`. No personal MA seeds, MA history, favorite bonuses, or current-rotation exclusions. |
| `global_artist_radio_playlists` | Artist Radios | Up to 18 playlists featuring multiple artists, with up to 50 tracks each, such as Featuring Radiohead. | Up to 18 top-ranked Last.fm artists from `chart.getTopArtists` determine the playlists. Each seed has up to 50 similar artists from `artist.getSimilar`. The seed receives a score of 1 and similar artists use their match scores to determine track quotas. For each artist needed, fetch up to 50 tracks from `artist.getTopTracks`, shuffle the top `min(3 * track quota, 25)`, and resolve tracks through MA sources up to the quota. Stop at 50 tracks and shuffle the playlist. No personal MA seeds, favorite bonuses, or current-rotation exclusions. |
| `global_mood_playlists` | Mood Playlists | Up to 10 mood playlists with up to 50 tracks each. | Fixed mood IDs: `relax`, `focus`, `energy`, `melancholy`, `love`, `party`, `happy`, `nostalgic`, `angry`, `epic`. Build a random pool of up to 150 Last.fm tracks per mood from `tag.getTopTracks`. No per-artist track cap, personal MA history, favorite bonuses, genre profiling, audio analysis, or Deezer requests. |
| `global_decade_playlists` | Decade Playlists | Up to 5 decade playlists with up to 50 tracks each. | Fixed Last.fm tags from `1980s` through `2020s`. Build a random pool of up to 150 tracks per tag from `tag.getTopTracks`. No per-artist track cap, personal MA history, or favorite bonuses. Last.fm tags do not guarantee an exact release year. |

