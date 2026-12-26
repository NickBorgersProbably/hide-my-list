# Bug 0695: Cloud Model Counted as Local

**PR:** #695

## Bug Story

`classify_task_motif()` sends a task title to the model only when
`is_local_tier("cheap")` is true. That check accepted any model name starting
with `gemma`. The proxy also serves cloud models under names of the same
family, so a tier pointed at one of them would have sent task titles off the
network with no warning. Review found this; no tier was configured that way.

## Fix

Self-hosted models are an exact list, `_LOCAL_MODELS` in `app/models.py`. The
prefix list `_VALID_MODEL_PREFIXES` only catches typos at startup. It says
nothing about where the data goes.

## Regression Tests

The test lives in `tests/unit/test_rewards.py`:
`TestNonLocalTierGuard::test_only_exact_self_hosted_aliases_are_local`.
It checks that cloud names from the `gemma` and `qwen` families are not local.
