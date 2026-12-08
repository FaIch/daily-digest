# tech-digest

Daily digest of Kotlin / Kafka / AI / Azure / OpenShift / Grafana news. Stdlib-only Python.

    python3 digest.py            # new items since last run (lookback_days in config.json)
    python3 digest.py --all      # ignore seen-state
    python3 digest.py --days 7   # wider window
    python3 digest.py --no-llm   # force keyword scoring

Output in `digests/YYYY-MM-DD.{md,html,json}`: ranked list with score = 0.6*relevance + 0.4*magnitude.

**Scoring**: with `ANTHROPIC_API_KEY` set, Claude (model in config.json) rates each item and writes the summary
and a "why it matters" line, using the `profile` text. Otherwise keyword heuristics (`topics`, `magnitude_keywords`).

**Tune**: edit `config.json` — add feeds, change topic weights, tweak `must_read_max`.

**Schedule (macOS)**: `cp com.joakim.techdigest.plist ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/com.joakim.techdigest.plist`
(runs 07:30 daily; uncomment the API key line for Claude scoring).
