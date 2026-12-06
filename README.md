# paper-podcast

Tools for a Zotero paper library and a daily two-host podcast of one unread paper, about 15 minutes, aimed at the big picture.

- `paper-podcast enrich` adds OpenAlex keywords and `group/<last author>` as automatic tags to items changed since the last run, and `to-read` to any item with neither `to-read` nor `read`
- `paper-podcast podcast` makes one episode of an unread paper (never an article) into iCloud Drive `Podcasts/` and tags the item `podcasted`
- `paper-podcast podcast --item <key> --pdf <path>` makes the episode from a PDF you downloaded instead of fetching one
- `paper-podcast backfill-read [--apply]` one-time: tags `read` on every item lacking `to-read` (dry run unless `--apply`)
- `paper-podcast pause` / `resume` create / remove `Podcasts/paused`, which stops `podcast` (it can also be done in the iOS Files app)
- `paper-podcast progress` prints how many papers and articles are read (not tagged `to-read`), with the percentage
- `paper-pick [-n N]` prints N random `to-read` papers and N articles: the title (cmd-click to open), first author, journal, year, research group and three keywords

## Setup

Put these in `~/.config/secrets.zsh`:

```
export ZOTERO_API_KEY=...      # zotero.org/settings/keys, read and write
export ZOTERO_USER_ID=...      # same page, "your userID for use in API calls"
export ANTHROPIC_API_KEY=...   # platform.claude.com, writes the script (claude sonnet 5.5, ~$0.13 an episode)
export GEMINI_API_KEY=...      # aistudio.google.com, free tier, voices the script
export UNPAYWALL_EMAIL=...     # any address; unpaywall requires one per request
```

Then `uv sync` and `uv run pytest`.

## Scheduling on the Mac Mini

```
cp launchd/com.jewaniuk.paper-podcast.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jewaniuk.paper-podcast.plist
launchctl kickstart gui/$(id -u)/com.jewaniuk.paper-podcast   # run once now to test
```

Log: `/tmp/paper-podcast.log`. Remove with `launchctl bootout gui/$(id -u)/com.jewaniuk.paper-podcast`.
