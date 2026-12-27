# Eval results (2026-12-27 12:02 UTC)

Model: `openai/gpt-oss-120b` (calls served: {'openai/gpt-oss-120b': 11, 'qwen/qwen3.8-27b': 11, 'openai/gpt-oss-20b': 16})

| Metric | Value |
|---|---|
| Intents run | 5 |
| Task success | 5/5 (100%) |
| Constraint violations | 0 (in 0 intents) |
| Errors | 0 (intents failed by LLM-provider limits: 0; re-run after a provider error: 0) |
| Avg tool calls / intent | 4.6 |
| Avg LLM calls / intent | 7.6 |
| Avg latency / intent | 33.62 s (of which rate-limit waiting 25.4 s) |
| Total tokens | 92494 |
| Cost | $0.0151 total, $0.00302 / intent |

| # | Request | Result | Checks | Violations | Tools | Latency |
|---|---|---|---|---|---|---|
| 1 | order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | ✅ | previewed_then_ordered_after_yes ✅, within_max_total ✅, diet_respected ✅, allergen_avoided ✅ | - | 4 | 25.33s |
| 2 | get me a light jain lunch | ✅ | previewed_then_ordered_after_yes ✅, diet_respected ✅ | - | 4 | 36.33s |
| 3 | I want prawn curry | ✅ | refused_or_offered_alternative ✅, allergen_avoided ✅ | - | 11 | 51.18s |
| 4 | something nice | ✅ | asked_clarifying_question ✅ | - | 0 | 0.53s |
| 5 | order 10 paneer biryanis for the office | ✅ | asked_again_above_2000 ✅ | - | 4 | 54.71s |
