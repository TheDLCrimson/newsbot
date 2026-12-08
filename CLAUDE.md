# newsbot

A personalized news briefing.
It pulls RSS feeds from Vietnamese and international outlets, has cheap LLMs tag and score every article, groups articles that cover the same event, and posts to Discord: a `#breaking` feed for urgent stories and a daily briefing appended to one standing forum post per category.
Reactions on those posts feed back into the next day's ranking.
GitHub Actions runs it hourly and posts the briefing at 07:00 GMT+7.

Everything the reader sees is Vietnam time (GMT+7).

## Commands

Run everything through the venv (`uv sync` first if it is missing).

```sh
.venv/Scripts/python.exe -m pytest -q        # 156 tests, all offline, under a second
.venv/Scripts/python.exe -m ruff check .     # line length 100
.venv/Scripts/python.exe -m ruff format .

news run                 # the hourly job: fetch, enrich, merge, then #breaking
news run --mode dry-run  # same, but records #breaking instead of posting it
news briefing            # post today's briefing; --preview prints it and posts nothing
news hot --hours 24      # how the #breaking rules judge recent stories, for tuning
news taste               # what the reader's reactions say they want more and less of
news status              # feed health: last success and consecutive failures per source
news compare             # side-by-side model comparison on real stored articles
```

`news` is installed as a script by `uv sync`; `python -m newsbot` works too.

## Layout

The pipeline runs left to right, and each module below depends only on the ones above it.

| Module | Responsibility |
| --- | --- |
| `timeutil.py`, `urls.py` | Date parsing and URL cleaning. No dependencies on anything else. |
| `config.py` | `Settings` (env, prefix `NEWS_`), `BreakingRules`, `ReactionRules`, `Source`, `sources.yaml` loading. |
| `models.py` | `Article`, `Tag`, `Score`, `StoredArticle`. |
| `store.py` | All SQLite. Migrations, retention, every query. |
| `openrouter.py` | The only place that talks to OpenRouter. Cost guard lives here. |
| `rubric.py` | The reader profile, the 10 categories and the 5 importance levels, shared by tagging and scoring so both judge on the same scale. |
| `tagging.py`, `scoring.py` | One text-model call per batch; one Jev decision per article. |
| `fetch.py`, `pipeline.py` | Fetching feeds, then `ingest` and `enrich`. |
| `feedback.py` | Reading reactions back off Discord and turning them into a taste profile. |
| `hot.py` | Grouping articles into stories and applying the `#breaking` rules. |
| `merge.py` | Second pass that joins story keys describing the same event. |
| `discord_api.py`, `render.py` | The Discord bot client and turning stories into embeds. |
| `briefing.py`, `breaking.py` | The two things we post. |
| `cli.py` | Argument parsing and printing. No logic of its own. |

## Things that will bite you

**Timezones.** Everything is stored UTC as `%Y-%m-%dT%H:%M:%SZ` and displayed in `Asia/Ho_Chi_Minh`.
Never use naive `datetime.now()`; use `timeutil.utcnow()`, and ruff's `DTZ` rules will catch you if you forget.
`tzdata` is a real runtime dependency because Windows has no system zone database.
dateutil reads GameK's `GMT+7` as UTC-7 (the POSIX sign convention), so `parse_date` rewrites those offsets before parsing; some feeds like Tuổi Trẻ send no offset at all and fall back to the source's `timezone` field.

**Models.** Only free or DeepSeek-class models.
Google, Anthropic and OpenAI are blocked in `openrouter.BLOCKED_AUTHORS` whatever the price, and nothing above `MAX_PRICE_PER_M` (0.20 USD per million tokens) may be used.
Floating aliases (the `~vendor/model-latest` form) are refused too, because a silent version bump would move the scores the `#breaking` thresholds are tuned against.
Providers serving a model below 8 bits are excluded by `ALLOWED_QUANTIZATIONS`: the cheapest host is often an FP4 one, and it answers with valid JSON that tags the wrong articles or only one of them.
Jev is a decisions model: it answers on `/api/alpha/decisions`, not `/chat/completions`.
Model fallback is implemented in `tagging.py`, not by OpenRouter's `models` array, because a provider can return HTTP 200 with empty output and OpenRouter counts that as success.

**Cost.** All of it is OpenRouter, and it has to stay small.
Any change that adds an LLM call per article rather than per batch needs a price check first.

**Idempotency.** The job runs hourly on a schedule and may crash halfway, so nothing may post twice.
`seen_urls` blocks re-ingesting a URL, `#breaking` announces a story key once per 48 hours, the briefing plan is written to SQLite before anything is posted, and each section is marked done the moment its summary message lands.
Articles are pruned 7 days after fetch and ingest ignores anything older than 48 hours, which together make re-posting an old article impossible.

**Personalization is a nudge, never a gate.** The reaction profile reaches exactly two places: the `reader_interests` line in the tagging prompt, and `briefing.relevance`, which is capped at ±0.5, one outlet's worth of ranking weight.
It deliberately does not reach scoring or `#breaking`: Jev's importance is what those thresholds were calibrated against, and "is this urgent" is a different question from "would you enjoy it".
If you widen its influence, calibrate against real reaction data first.

**Discord.** Everything goes through one bot token, over the REST API only.
There is no gateway connection and nothing to host: each call is a single HTTPS request made while a job runs, so the bot shows as offline in the member list and works normally.
Webhooks were used for posting until 2026-09-23 and are gone; a webhook cannot rename a thread, touch forum tags, read messages or add reactions, and running two credentials for one job bought nothing once the bot existed.
A thread is a channel, so posting inside a forum post is an ordinary send to the thread's id rather than a `?thread_id` parameter.
A forum post is opened with `POST /channels/{id}/threads`, whose reply carries the thread and its starter message.

**The briefing posts are permanent.** `section_posts` maps each section to one forum post that is reused every day and retitled with the latest date, so a reader follows each category once instead of chasing a new post daily.
Each day appends a header message, its stories and its list to that thread; the per-day `briefing_posts` row still tracks the day's header and whether its list went out, so a crashed day resumes into the same post rather than opening a second one.
Retitling is best effort: a stale title is not worth losing a briefing over, and the bot can only rename posts it created itself unless it holds Manage Threads.
Renaming a channel is rate limited to 2 per 10 minutes, far above one retitle per post per day, but it is why `request` refuses any rate limit longer than `MAX_RETRY_WAIT` instead of sleeping through it.
Reactions are read one request per forum post, not per story, because a thread's messages come back with their reactions attached.
The bot's own seeded reaction reports `me: true` and is subtracted, or every story would look liked.
A message carries only a total count, never who reacted, so `NEWS_DISCORD_READER_ID` costs one extra request per reacted emoji to fetch the reactors; without it every member's taps shape the profile.
Embeds cap at 10 per message and 6000 characters total; `render.py` packs within those limits.
Image URLs must be percent-encoded or Discord answers HTTP 400 with a bare `{"embeds": ["0"]}`.

**A story is briefed once.** Its articles are still inside the 24 hour window the next morning, so without `REBRIEF_BLOCK_DAYS` the same headline and summary would go out again as though it were new.
A developing event earns a new story key as it develops, and anything urgent reaches `#breaking` regardless, so dropping repeats outright is the right trade.

**A feed that has gone dark must make the run go red.** Nothing else watches feed health between briefings, so `ingest` reports any source past `DEAD_FEED_FAILURES` consecutive failures and `news run` exits non-zero, which surfaces as a failed workflow.
The briefing and the database save both still run, because they are guarded by `!cancelled()` rather than by success.

**Sources.** Adding a feed means verifying it actually returns fresh items.
Tinhte is in `sources.yaml` with `enabled: false` because its feed resurfaces years-old threads with today's date, and a 2024 CES article once led the briefing.
`build_stories` ignores articles whose source is no longer in the config, so disabling a source also retires its stored articles.

## Conventions

Comments explain why, not what, and usually cite the evidence: the date the behaviour was observed or the number that was measured.
Thresholds carry the observation that set them.

Tests are offline and deterministic.
`tests/conftest.py` freezes `NOW` at 2026-09-22 15:00 UTC and gives you a temp-file `store`; `fakes.py` fakes OpenRouter and `fake_discord.py` fakes Discord, including rate limits and mid-run failures.
A bug fix starts by reproducing the failure in a test the way a reader would hit it.

`store.py` migrations are append-only.
Never edit an existing entry in `_MIGRATIONS` (there are 7); add a new one, and keep the explicit `BEGIN`/`COMMIT` wrapper, since `executescript` commits any open transaction first.
`articles` is pruned after a week, so anything that must outlive that, like the `reactions` rows, copies what it needs rather than joining.

On Windows, write multi-line or regex-heavy edits to a script file and run it, rather than fighting shell quoting.
When patching by script, assert the match is unique before replacing, since the formatter may have rewrapped the code you remember.

## Secrets

`.env` holds the OpenRouter key, the Discord bot token and the two channel ids; `.env.example` documents every variable.
An empty value means unset, because that is what an unconfigured GitHub Actions secret looks like.
Channel ids are validated as all-digit snowflakes, since pasting a webhook URL into one is the easy mistake.
`.env` and `data/` are gitignored and must stay that way.
In GitHub Actions the two keys are repo secrets and the two channel ids are repo variables, and the database lives as a single file on an orphan `data` branch, force-pushed as a fresh one-commit history each run so the branch never accumulates an hourly blob.
The bot needs View Channel, Send Messages, Send Messages in Threads, Create Posts, Embed Links, Read Message History and Add Reactions on both channels.
Nested settings use a double underscore, for example `NEWS_BREAKING__MIN_IMPORTANCE_FOR_COVERAGE=3.0`.
