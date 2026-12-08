# tech-digest

Daily digest from a short list of trusted publishers (kode24, Digi.no, Claude Blog, Kotlin Blog, InfoQ, The New Stack, Azure, Grafana, Red Hat and a few more). At most 12 picks a day; general publishers are filtered to your topics.

    python3 digest.py            # new items since last run (lookback_days in config.json)
    python3 digest.py --all      # ignore seen-state
    python3 digest.py --days 7   # wider window
    python3 digest.py --no-llm   # force keyword scoring

Output in `digests/`: one page per day (Top stories, Notable, Also new), `index.html` = latest, `archive.html` = all days. Security advisories, CVEs, patch/RC/dev releases and bug-fix-only releases are filtered out. Re-render with `--render-only`.

**Scoring**: an AI model reads `interests.md` (edit it in plain language) and rates each item for relevance and
magnitude, writes a summary and a "why it matters" line, and skips what you said you don't want. `"scoring"` in
config.json picks the provider: `github` = GitHub Models (free, uses the Actions token, model `github_model`),
`anthropic` = Claude (needs `ANTHROPIC_API_KEY` secret), `auto` = Claude if a key exists, else GitHub Models.
Without either, keyword heuristics are used.

**Tune**: edit `config.json` — add feeds, change topic weights, tweak `must_read_max`.

**Schedule (macOS)**: `cp com.joakim.techdigest.plist ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/com.joakim.techdigest.plist`
(runs 07:30 daily; uncomment the API key line for Claude scoring).
