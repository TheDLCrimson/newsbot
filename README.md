# newsbot

A personalized news reporter that reads the day's Vietnamese and international press for you and delivers it to Discord.

It follows 29 RSS feeds across Vietnamese news, world news, finance, technology and games.
Cheap language models tag and score every article, group the ones covering the same event, and decide what is urgent enough to interrupt you for.
Two things come out of it:

- **#breaking** - a live feed, checked hourly, for stories that genuinely cannot wait.
- **The daily briefing** - posted at 07:00 GMT+7 into a Discord forum, one standing post per category, each with a clickable list that jumps to any story.

Every date the reader sees is Vietnam time.

## How it decides what matters

Two models look at each article, and they are asked different questions on purpose.

A text model (DeepSeek, with a free model and then a cheap one as backups) reads a batch of articles and returns a category, a country, an importance rating, a one-line summary, and a **story key** naming the underlying event.
Articles sharing a key are one story, whether they come from VnExpress or the BBC, in Vietnamese or English.
A second pass asks the model to propose merges between story keys and has a decision model verify each one, because a single pass merged things like a UN summit preview into a speech given at it.

A decision model (Jev) scores the same article independently for importance, category and whether it is breaking news.
Its importance is calibrated, so it is what the `#breaking` rules are tuned against.

A story reaches `#breaking` when any of these hold, counting only coverage from the last 6 hours:

| Rule | Why |
| --- | --- |
| 3+ separate outlets cover it, and importance ≥ 3.0 | Newsrooms agreeing is the strongest signal there is. The floor stops the daily VN-Index report firing every afternoon. |
| Importance ≥ 4.5 | Historic on its own. |
| Importance ≥ 3.5 with a second outlet, or an editor-curated feed picked it | Major, with corroboration. |

The last two also require Jev to put the breaking probability above 0.5.
On a real day of data that gate was what separated actual events from opinion columns and product verdicts, which importance alone rated just as highly.

## Personalization

The bot puts 👍 and 👎 on every story it posts.
Whatever you tap is read back on the next hourly run and becomes a profile of what you actually open, which goes into the tagging prompt.
The model then rates each new article for how likely *you* are to read it, separately from how important it is in general: a patch note for a game you follow can beat a foreign election result.

That rating only reorders the briefing, and only by ±0.5, which is what one extra outlet covering a story is worth.
It never touches `#breaking`, because "is this urgent" is a different question from "would you enjoy it".

## Running it

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env    # then fill it in
uv run news status      # check every feed is answering
uv run news run         # fetch, enrich, post #breaking
uv run news briefing    # post the day's briefing
```

`.env` needs an [OpenRouter](https://openrouter.ai) key, a Discord bot token, and the two channel ids.
`.env.example` explains each one, including the permissions the bot needs.

Other commands: `news briefing --preview` prints the briefing without posting, `news hot` shows how the `#breaking` rules judge recent stories, `news taste` shows what your reactions have taught it, and `news compare` puts the configured models side by side on real stored articles.

In production a GitHub Actions workflow runs `news run` hourly and the briefing at 07:00 GMT+7, keeping the SQLite database on a `data` branch between runs.

## Cost

All of it is OpenRouter, and the design keeps it small.

Nothing is hosted. The Discord bot makes REST calls while a job runs and then the process exits, so there is no server, no gateway connection and no uptime to pay for.
Expensive models are refused outright: no Google, Anthropic or OpenAI at any price, nothing above $0.20 per million tokens, and no floating version aliases that could silently become pricier.

## Design notes

- **A crash does not cause repeats.** Every URL is remembered for 30 days, a story reaches `#breaking` once per 48 hours, and the briefing's plan is written to SQLite before a single message is sent, so a run that dies half way finishes cleanly on the next attempt rather than duplicating what it already did.
- **Feeds of one newsroom count as one outlet.** Three VnExpress feeds agreeing is not three outlets agreeing.
- **Vietnam stories lead with a Vietnamese headline** when a local outlet covers them about as well as a foreign one.
- **Dates are parsed defensively.** One source labels GMT+7 in a way the standard parser reads as UTC-7, and others send no offset at all, so each feed carries its own timezone.
- **Articles are kept 7 days**, which is all the briefing and `#breaking` windows need. Your reactions are kept indefinitely, since they are the only lasting record of what you care about.

Architecture, and the traps worth knowing before changing anything, are in [CLAUDE.md](CLAUDE.md).

## License

[MIT](LICENSE)
