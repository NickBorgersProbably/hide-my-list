# Bug 0695: Rejection Assumes 30 Minutes

**PR:** #695

## Bug Story

The user turned down a suggestion and never said how much time they had. The
rejection node told the model "30 minutes" anyway. The model then ruled out the
only other task, because it was longer, and offered nothing.

## Fix

Unknown time and mood reach the prompt as "not stated", which excludes nothing.
Tasks declined in the current streak are left out of the candidates. Without
that, two tasks could be offered in turn forever: the ledger keeps one event per
page, so each new offer erased the earlier rejection and held the streak below
the exit ramp.

## Regression Tests

- `test_rejection_time.py`
- Live: `tests/evals/fixtures/rejection/no_time_stated_offers_long_task.yaml`
