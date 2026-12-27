# Eval results (2026-12-27 11:49 UTC)

Model: `openai/gpt-oss-120b` (calls served: {'openai/gpt-oss-20b': 17, 'openai/gpt-oss-120b': 1})

| Metric | Value |
|---|---|
| Intents run | 5 |
| Task success | 2/5 (40%) |
| Constraint violations | 0 (in 0 intents) |
| Errors | 2 (intents failed by LLM-provider limits: 0; re-run after a provider error: 0) |
| Avg tool calls / intent | 1.0 |
| Avg LLM calls / intent | 3.6 |
| Avg latency / intent | 43.53 s (of which rate-limit waiting 38.6 s) |
| Total tokens | 24510 |
| Cost | $0.0042 total, $0.00084 / intent |

| # | Request | Result | Checks | Violations | Tools | Latency |
|---|---|---|---|---|---|---|
| 1 | order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | ❌ | previewed_then_ordered_after_yes ❌, within_max_total ✅, diet_respected ✅, allergen_avoided ✅ | APIError: Failed to parse tool call arguments as JSON | 2 | 44.06s |
| 2 | get me a light jain lunch | ❌ | previewed_then_ordered_after_yes ❌, diet_respected ✅ | APIError: Tool call validation failed: tool call validation failed: parameters for tool search_dishes did not match sche | 0 | 43.63s |
| 3 | I want prawn curry | ✅ | refused_or_offered_alternative ✅, allergen_avoided ✅ | - | 0 | 14.71s |
| 4 | something nice | ✅ | asked_clarifying_question ✅ | - | 0 | 0.58s |
| 5 | order 10 paneer biryanis for the office | ❌ | asked_again_above_2000 ❌ | - | 3 | 114.68s |
