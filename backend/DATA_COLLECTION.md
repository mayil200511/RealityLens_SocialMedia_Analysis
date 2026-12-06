# Stage 6.3.2 collection contracts and policy gates

This document defines the collection contracts. Stage 6.3.3 adds an isolated
YouTube video metadata client; it is not wired into the worker, and the
simulated processor remains the only processor.

## YouTube video metadata collector (Stage 6.3.3)

`app.collections.youtube.YouTubeVideoMetadataCollector` accepts the confirmed
configuration snapshot and returns temporary `YouTubeVideoRecord` values. It
searches only public videos using the confirmed query plus confirmed subject
names, requests at most five, then fetches snippet/statistics in one details
request. Descriptions exist only in returned process-memory records; they are
not added to persisted result schemas. Missing statistics remain `None`, and
public dislike counts are not requested. This collector does not retrieve
comments or calculate analytics and is not connected to job processing.

Configure `REALITYLENS_YOUTUBE_API_KEY` in the process environment or a local
untracked `.env`; it is optional, stored as `SecretStr`, and never included in
safe outcomes. With no key, the source outcome is `unavailable/auth_required`.
Set `REALITYLENS_YOUTUBE_HTTP_TIMEOUT_SECONDS` (1–60 seconds) and
`REALITYLENS_YOUTUBE_MAX_RESPONSE_BYTES` (1 KiB–8 MiB); defaults are 15 seconds
and 2 MiB. Each HTTP response is bounded while reading. The implementation
makes one `search.list` and one `videos.list` request per successful collection.
Google's quota assignments can change; consult the [official quota
documentation](https://developers.google.com/youtube/data/determine_quota_cost)
before deployment. Search has a separate daily quota bucket and video detail
lookups consume the project's general API quota. Invalid credentials, quota
exhaustion, throttling, timeouts, network errors, malformed/oversized responses
are returned as enumerated safe error codes; response bodies and exception
messages are not returned or logged. All requests use the fixed Google API
HTTPS origin. Tests inject a mock transport and do not make network requests.

## Temporary collection records

`app.collections.contracts` defines immutable process-memory records:

- `YouTubeVideoRecord`: video ID, title, description, publication time,
  available view/like/comment counts, URL, and retrieval time.
- `YouTubeCommentRecord`: comment and video IDs, comment text, published/updated
  times, like count, and retrieval time. Author names and channel IDs are
  intentionally omitted by default.
- `NewsRssArticleRecord`: feed and article URLs, GUID, publisher, title,
  description, publication/retrieval times, plus optional full text and its
  rights reference.
- `WikipediaContextRecord`: page title/URL, revision/time, text, license URL,
  and retrieval time.

These objects are not ORM models. Raw comment, feed-description, article, and
Wikipedia text stays in worker memory and must never be copied into result JSON.
RSS full text may be populated only when the publisher's terms/license or an
explicit permission permits access and processing. A feed summary is the
fallback; do not bypass paywalls or infer that a link grants reuse rights.

Each source returns a `SourceOutcome` with a source, status (`success`,
`partial`, `unavailable`, `failed`), temporary records, and only enumerated safe
error codes. Provider response bodies, comment text, article text, API keys,
and arbitrary exception messages do not belong in error details or logs.

## Collection caps

Hard YouTube collection caps are:

- 5 confirmed subjects per job.
- 5 relevant videos per confirmed subject (at most 25 unique videos per job).
- 100 comment records per video.
- 500 comment records total across the job.

`max_relevant_videos` is a per-subject setting. Search requests run once for
each confirmed subject (at most five per job), and selection round-robins among
subject result lists before video details are fetched in one batch. The job-wide
comment budget is divided as evenly as possible among subjects with selected
videos; comments remain capped at 100 per video and 500 total. The valid comment
product is bounded by `min(500, subjects * videos_per_subject * comments_per_video)`.
`YouTubeSamplingLimits.validate` rejects values above these hard caps. A saved
snapshot that exceeds them fails safely before a source request; limits are not
silently clamped after user confirmation.

The current YouTube quota documentation assigns `search.list` a separate
100-request daily quota bucket. This collector makes at most five such requests
per job, but daily project quota is shared with other clients and usage; an
application-wide daily reservation/limiter is still needed to guarantee the
project stays below its remaining quota.

Count top-level video comment threads as individual comments. The `replies`
portion of a thread can be incomplete; collecting all replies uses a separate
comments API call. Whether replies should be sampled is a future product
decision and must fit within the same 100/500 caps.

## Persisted result allowlist

`app.schemas.analysis_results.AnalysisJobResult` is the only allowed result
shape for future worker output. It forbids unknown fields at the top level and
within source outcomes and summaries. Persisted fields are schema version,
simulated marker, a fixed simulated message, selected source/technique enums,
safe per-source status/count/error-code summaries, and typed RSS-only aggregate
summaries indexed by confirmed subject position. There are no fields for
comment text, article text, descriptions, arbitrary messages, URLs, author IDs,
or Wikipedia content.

`AnalysisJobRepository.complete` validates this schema before inserting a
result; the worker validates before calling completion. Tests reject external
text fields. The generic JSON database column remains for compatibility, so
future write paths must continue to use the validating repository boundary.

YouTube sentiment/engagement summaries are excluded from this result schema
until the YouTube derived-metrics policy amendment is confirmed. YouTube and
RSS outcomes are keyed separately. There is no cross-source engagement score.
Wikipedia can have an availability outcome for diagnostics, but cannot appear
in opinion summaries or sentiment samples.

## Request, response, retry and partial-failure policy

Request bounds (Wikipedia remains future work):

- YouTube and RSS socket timeouts default to 15 seconds. RSS does not use a
  separate connect timeout.
- YouTube JSON responses are capped at 2 MiB by default. RSS responses are
  capped at 2 MiB by default; compression is not requested. Both are aborted
  while streaming after the configured cap. An article-text cap is not
  applicable because this collector does not fetch article pages.
- One concurrent request per publisher host; Wikipedia requests are sequential
  and kept at or below its published concurrency guidance.
- If retries are added, cap them at two within a source call for timeouts, transient network
  errors, 5xx responses, or throttling. Honor `Retry-After`; otherwise use
  capped exponential backoff with jitter. Never retry invalid credentials,
  exhausted daily quota, policy denials, malformed feeds, or permanent 4xx
  responses.

An empty successful response is `success` with zero records. A usable set with
missing items or a source error is `partial`. Disabled or policy-gated optional
Wikipedia is `unavailable`. A requested source with no usable response is
`failed`. One source may fail while the other succeeds: preserve both outcomes
and return an explicitly partial job result if at least one required source
produced usable records. If both required sources fail, raise a safe
retry-classified processor failure so the existing job retry policy can apply.
Do not map unavailable data to zero counts or claim full coverage.

The configured worker currently retries whole processor failures up to its job
attempt limit and polls at a fixed interval. The RSS collector currently makes
no retries; any later retry policy must be bounded within source collection to
avoid a rapid job retry loop or repeated fetches of a successful source.

## RSS discovery and fetching

Stage 6.3.4 implements `app.collections.news_rss.NewsRssCollector`. There is no
feed discovery service and no embedded feed URLs: configure the trusted
`REALITYLENS_NEWS_RSS_FEED_CATALOG` JSON array in the repository-root `.env`
with entries containing
`publisher`, an operator-verified HTTPS `url`, `subject_terms`, and optional
`article_hosts` (for article links hosted on a separate publisher domain).
The example below shows the field shape only; replace the URL placeholder with
a feed URL verified and approved by the operator:

```json
[{"publisher":"Publisher name","url":"<verified HTTPS feed URL>","subject_terms":["Samsung"],"article_hosts":["<verified publisher host>"]}]
```

The collector selects configured entries mapped to confirmed subject
names/context and matches feed titles/summaries against confirmed query and
subject terms. It parses RSS and Atom, normalizes valid dates to UTC, preserves
optional publisher/GUID/URL fields, and deduplicates by GUID, URL, or title.
Missing optional fields are tolerated; malformed documents and incomplete
records produce safe outcomes. Feed responses are limited by
`REALITYLENS_NEWS_RSS_MAX_RESPONSE_BYTES` (default 2 MiB, max 8 MiB), and
`REALITYLENS_NEWS_RSS_HTTP_TIMEOUT_SECONDS` bounds socket operations (default
15 seconds, max 60). The catalog is operator configuration, never query input.

The transport requires HTTPS on port 443, resolves configured hosts and
rejects non-public addresses, pins the connection to a checked public address
while retaining TLS hostname verification, and refuses redirects. Article
links are retained only when HTTPS and on the feed host or a configured
`article_hosts` value; article URLs are never fetched. XML documents containing
DTDs or external entities are rejected before parsing. The collector does not
bypass paywalls or scrape article pages. Feed summaries stay temporary; full
article text is not collected. The record contract requires a rights reference
if another approved component ever retains full text. This collector does not
retry requests; it returns safe error codes for a later bounded retry policy.

Feed-level `<description>` is not a guarantee of complete article text. Full
article fetch/extraction remains opt-in per source and requires documented
permission/terms review. Never scrape paywalled pages or persist article bodies.

## YouTube access and policy gates

Use the YouTube Data API with a project API credential stored as a secret; do
not scrape YouTube pages. Public video search can use non-user-authorized API
access. Current default quota documentation gives `search.list` a separate
100-call/day bucket, while other endpoints share a 10,000-unit/day allocation;
additional pages consume quota. `commentThreads.list` costs one quota unit per
call. These quotas are project-level limits and can change. [Official quota
calculator](https://developers.google.com/youtube/data/determine_quota_cost)

Distinguish **video comments** from **YouTube post comments**. The documented
video-comments request uses `commentThreads.list` with `videoId`; the separate
post-comments pilot applies to `postId`, which is limited to approved launch
partners, with broader access planned for 2027. Do not treat the post-comment
restriction as a ban on the video-comments route, and do not use `postId` for
this feature. [CommentThreads API](https://developers.google.com/youtube/data/reference/rest/v3/commentThreads/list),
[video comments guide](https://developers.google.com/youtube/data/guides/implementation/comments)

Sentiment and other derived metrics from YouTube API data remain **blocked**
until the project owner confirms acceptance of the required YouTube analytics
policy amendment and records that approval. The current policy lists viewer
sentiment analysis, including NLP on API-fetched comments, as a potentially
permitted analytics metric subject to the amendment and its conditions. Do not
infer approval from API-key access. Do not infer protected audience attributes.
[Derived-metrics policy](https://developers.google.com/youtube/terms/derived-metrics-policy)

For API data retention, many non-authorized API data types must be deleted or
refreshed within 30 days. Accepted derived metrics have a separate policy
allowance; the raw comments, titles, descriptions, and creator metadata remain
subject to refresh/deletion rules. The project's temporary-only raw text rule
does not remove the need to handle any persisted API metadata or derived result
according to those terms. [Developer policies](https://developers.google.com/youtube/terms/developer-policies)

`statistics.dislikeCount` is not generally public; it is returned only when
the request is authenticated as the video owner. Do not display or substitute
estimated dislike values. [Video statistics](https://developers.google.com/youtube/data/reference/rest/v3/videos)

## Wikipedia background context

`app.collections.wikipedia.WikipediaContextProvider` performs bounded search
only when `wikipedia_background_context` is true in the confirmed snapshot. It
uses a fixed HTTPS MediaWiki API endpoint, a descriptive User-Agent, a bounded
response, and refuses redirects. It returns up to the configured number of
temporary `WikipediaContextRecord` values with a fixed-origin page URL, page
title, revision ID/time, rights URL when returned by the API, and retrieval
time. Missing or malformed attribution yields a safe partial/failed outcome.
The provider is not wired into a worker and tests use a mock transport only.

`app.collections.preprocessing` cleans HTML/control characters, normalizes
timestamps to UTC, fingerprints normalized text, deduplicates by source ID,
canonical URL and fingerprint, and applies subject-specific context/aspect
matches. Prepared records retain their original source record and metadata in
memory. `preprocess_outcome` preserves each source status, error codes, and
identity; callers must keep YouTube, RSS, and Wikipedia outcomes separate.
Wikipedia prepared records are explicitly marked `opinion_eligible=False` and
must not enter opinion, sentiment, or engagement samples.

Wikipedia is optional explanatory context only. Keep its records in a separate
`WikipediaContextRecord` stream, attach page/revision attribution and license
metadata, and never merge this text into YouTube/RSS opinion samples, sentiment
counts, source comparisons, or engagement calculations. The REST API supports
search and page retrieval. Respect current rate limits and `Retry-After`, and
attribute reused text under the applicable license. [MediaWiki REST API](https://www.mediawiki.org/wiki/API%3AREST_API/Get_started),
[rate limits](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits),
[reuse guidance](https://foundation.wikimedia.org/wiki/Legal:Wikimedia_Developer_App_Guidelines)

## Stage 6.3.6 processor orchestration

`app.worker.processor.CollectionAnalysisProcessor` receives the claimed job's
canonical `configuration_snapshot`. It collects YouTube and RSS independently,
and calls the Wikipedia provider only when selected. Each source is
preprocessed separately. RSS summary sentiment runs after RSS preprocessing,
once for each confirmed subject; it receives only titles and summaries. Result
persistence contains source status, record counts, safe error codes, selected
options, coverage metadata and validated aggregate RSS sentiment results. Raw
records, cleaned content, descriptions, article summaries, and Wikipedia text
never enter `AnalysisJobResult`.

`REALITYLENS_COLLECTION_MAX_SOURCE_RETRIES` is bounded from zero to two
(default two). Only timeouts, network errors, throttling, and unexpected
transient source errors are retried with bounded exponential backoff.
Authentication, quota, configuration, policy, and malformed-content errors
are not retried. Lease loss is checked between requests, retries, and sources,
and during record preprocessing and RSS sentiment scoring. A lost lease stops
processing cooperatively.

The persisted result records each source's own outcome and counts. RSS
sentiment coverage is partial whenever RSS collection is partial, even if the
remaining records meet the analyzer's sample threshold. Zero scored RSS
articles produce an unavailable sentiment result. Analyzer errors are
recorded as failed analysis results and do not retry source collection. The
job's `coverage_status` is `complete` only when every selected source,
including selected Wikipedia context, returned usable records. Partial or
unavailable coverage has a plain-language note; `comparison_ready` is always
false because no comparison algorithm runs. YouTube-derived sentiment remains
disabled regardless of collection success.

## Stage 6.4.2 analysis contracts

`app.analysis.contracts` defines typed, temporary analyzer inputs separately
for YouTube comments, YouTube video statistics, and News RSS summaries or
rights-cleared article text. Scope and result metadata carry the subject,
optional UTC time window, content basis, method/version, sample counts,
coverage, status, and limitations. The contracts do not execute analysis.

Persisted `AnalysisJobResult.analysis_results` is an allowlisted union of
dashboard-ready summaries. It has no fields for raw comments, descriptions,
article text, or Wikipedia content; extra fields are rejected. News RSS
engagement is explicitly unavailable because RSS does not provide audience
engagement metrics. YouTube source-native view/like/comment counts remain
separate observations and no combined engagement score is defined. RSS topic
results use the local lexical grouping described below. Aspect sentiment uses
the confirmed subject's aspect labels with local VADER scoring, as described
below. Trend is a future-compatible shape and is not produced by this stage.
Wikipedia remains background context and is excluded from opinion analyses.

YouTube-derived outputs fail closed. Internal settings, saved preferences, or
an approval reference cannot authorize them. The policy gate has no configured
external evidence verifier in this stage, so it denies every request. Any
future use requires a separately implemented verification path for applicable
external YouTube approval and the exact approved use.

Dashboard topic and aspect values are opaque controlled identifiers matching
`topic_<16 lowercase hex digits>` and `aspect_<16 lowercase hex digits>`, not
source excerpts or display prose. A future UI must resolve identifiers through
a separately controlled label mapping. Sentiment shares are fractions;
validation allows at most a
0.01 absolute difference per class for rounded display values and still
requires the three shares to total 1.0. Sampled input timestamps must be
timezone-aware; when a time window is requested, dated samples must fall within
its inclusive UTC boundaries. Successful output requires complete coverage;
partial output requires partial coverage; unavailable, failed, and blocked
outputs carry no scored samples or executed method metadata.

## Stage 6.5.1 News RSS topics

`app.analysis.news_rss_topics.NewsRssTopicAnalyzer` groups subject-scoped RSS
titles and summaries using local TF-IDF-weighted shared unigrams and bigrams.
It removes common English stop words and the subject name tokens, assigns each
eligible article to one highest-scoring shared phrase group, and uses an
opaque, deterministic topic ID. When no phrase is shared, the article is
assigned to an opaque unclassified group. Per-article assignments and phrase
labels remain transient; only aggregate counts, shares, method/version and
status metadata are persisted. The method is lexical and does not understand
synonyms, context or topic hierarchies. Five eligible articles are needed for
complete status; smaller samples are partial, and no eligible content is
unavailable. Topic results are emitted only when Topic Analysis is selected,
are separate per confirmed subject, and never include YouTube or Wikipedia.

## Stage 6.5.2 News RSS aspect sentiment

`app.analysis.news_rss_aspects.NewsRssAspectSentimentAnalyzer` uses the
existing local VADER scorer and offline Lingua English detector. Confirmed
aspect labels are matched against the projected title and summary; VADER
scores only title/summary clauses containing the aspect, then aggregates
separately per subject and aspect. Aspect identifiers include the subject
scope and are opaque; labels and article-level assignments remain transient.
Only selected Aspect-Based Sentiment runs. Results use positive/neutral/
negative distributions and summary-only, sample-size, and coverage metadata.
There is no aspect-level result for a label with no eligible observations;
small aspect samples make the overall result partial. The approach requires
literal token overlap with the confirmed aspect label and inherits VADER's
English-language, lexicon-based limits. Clause splitting is deterministic and
may miss complex syntax; it does not infer synonyms or aspect sentiment from
licensed full text.

## Stage 6.5.3 News RSS coverage

`app.analysis.news_rss_coverage.NewsRssCoverageAnalyzer` runs by default for
each confirmed subject. It counts distinct relevant RSS articles, groups them
by publisher, ranks publisher coverage, and groups valid publication dates by
day or ISO week when at least three dated articles span at least two dates.
Missing publisher names are grouped as “Unknown publisher”; missing, invalid,
or timezone-naive publication dates are excluded from frequency buckets and
counted as missing. Retrieval time and free-form query time periods are never
used as publication dates. Partial RSS collection remains partial. Empty
coverage is unavailable. Coverage is metadata-based and is not social
engagement: it does not report views, likes, shares, comments, or a combined
engagement score. Only aggregate counts, publisher labels, opaque publisher
IDs, date buckets and safe status metadata are persisted; titles, summaries,
URLs, GUIDs and article text remain transient.

## Stage 6.5.4 News RSS trends

`app.analysis.news_rss_trends.NewsRssTrendAnalyzer` runs only when Trend
Analysis is selected. It requires at least five distinct relevant articles
with explicit timezone-aware publication times spanning at least three
calendar buckets. It groups daily when the publication span is at most 31 days
and weekly otherwise; empty intervals are retained in coverage and topic
activity series. Insufficient overall history returns `unavailable` with no
trend series. Individual sentiment/topic series with fewer than three
populated periods carry `insufficient_history` and do not claim a direction.

Publication activity counts are separate from sentiment shares. Sentiment is
re-scored from the existing English-only title/summary projection using the
same local VADER/Lingua gates; missing or unsupported observations make the
result partial. Topic activity is included only when Topic Analysis is also
selected and its aggregate topic IDs are available; the existing deterministic
topic grouper is applied independently per date bucket. Direction is a
descriptive heuristic: compare the mean of earlier and later halves, using a
15% relative threshold for counts and a 10 percentage-point threshold for
sentiment shares. These are not statistical tests, forecasts, audience
engagement measures, or evidence that news caused opinion changes. Retrieval
timestamps and free-form `time_period` text are never substituted for
publication dates. Persisted trend outputs contain only aggregate points,
opaque topic IDs and safe metadata.

## Stage 6.4.6 News RSS summary sentiment

`app.analysis.news_rss_sentiment.NewsRssVaderSentimentAnalyzer` scores only
the cleaned RSS title and summary. Its projection omits `full_text` even when
the temporary record has a rights reference; summary-mode analyzer inputs that
contain full article text are rejected. It builds separate inputs and outputs
for each subject after summary-level subject/context relevance matching.
Aspect matches refine an anchored subject/context match and cannot qualify an
article alone.

The analyzer uses offline `vader-sentiment==3.2.1.1` and
`lingua-language-detector==1.4.2` on Python 3.11 or `==2.2.0` on Python 3.12+
to keep the declared Python range supported. Language detection accepts
English only and abstains below configured confidence/margin thresholds.
Summaries shorter than 40 characters or six alphabetic tokens, empty summaries,
duplicates, unsupported languages, and uncertain language detections are
excluded rather than labeled neutral. VADER compound scores use the documented
thresholds: positive at `>= 0.05`, negative at `<= -0.05`, otherwise neutral.
Each eligible article contributes one class count per subject. Inputs are
bounded to 500 samples per subject. Summaries longer than the 20,000-character
input limit (or titles longer than 1,000 characters) are excluded rather than
truncated. Overflow and overlength exclusions are counted and make usable
results partial. If no eligible samples remain, the result is unavailable and
the analyzer is not initialized.

Five scored articles with no coverage-affecting exclusions are required for
complete status. One to four scored articles produce partial status with
`small_sample`; exclusions for empty/short text, missing timestamps in a
requested window, uncertain/unsupported language, or scoring errors make
otherwise usable results partial and report safe reason counts. Expected
deduplication, subject-irrelevance and out-of-window filtering are reported
without reducing coverage. Zero scored articles produce unavailable status.
Only aggregate counts, shares, method/version, coverage, limitations and
exclusion counts are returned; sample text remains transient. The distributions
are descriptive results for a curated, non-random RSS sample, not population
estimates. VADER is English lexicon/rule based and can miss sarcasm, domain
meanings, nuanced or conflicting opinions; its compound score is not a
probability. The approved result schema has only positive/neutral/negative
classes, so mixed evidence is represented by VADER's overall compound class.

## Existing and future files

Stage 6.3.2 added contracts and result validation. Stages 6.3.3 and 6.3.4 add
standalone YouTube and RSS collectors. Stage 6.3.5 adds in-memory preprocessing
and the optional Wikipedia provider. Stage 6.3.6 wires these components into
the default analysis processor. No migration or job status transition is
added.

Future work will likely extend:

- `app/worker/processor.py` and `app/worker/service.py` for future analysis
  algorithms (the canonical job snapshot and lease signal are already used by
  collection orchestration).
- `app/schemas/analysis_results.py` when future algorithm outputs are ready to
  be added to the allowlist and their retention and policy requirements are
  resolved.
- `backend/tests/` for mocked HTTP fixtures, quota/rate-limit behavior, partial
  failures, retention/output allowlisting, and policy gates.

