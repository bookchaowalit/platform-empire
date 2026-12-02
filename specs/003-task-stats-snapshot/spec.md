# SPEC-003 Tasks statistics snapshot

`GET /v1/tasks/stats` returns a total and optional groups over the task filters and the caller's workspace. A grouped response uses one aggregate statement so its total always equals the sum of the group counts, even when another request changes the matching tasks concurrently.

| ID | Acceptance | Evidence |
| --- | --- | --- |
| AC-01 | A grouped request uses one aggregate over the filtered task rows. A concurrent write can appear in a later response, while the first response keeps its total and groups consistent. | `test_grouped_stats_use_one_snapshot_with_concurrent_write` |
| AC-02 | A null grouping value remains a group, and zero matches return zero with an empty group list. Count-only calls still return the total and an empty group list. | `test_grouped_stats_use_one_snapshot_with_concurrent_write` and `test_stats_count_and_group` |

Grouped and count-only calls apply the task filters in the caller's workspace. Groups are sorted by descending count and then by key.
