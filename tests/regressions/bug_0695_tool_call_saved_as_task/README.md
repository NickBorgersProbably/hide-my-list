# Bug 0695: Invented Tool Call Saved as a Task

**PR:** #695

## Bug Story

The intake prompt described the duplicate check the application runs. `qwen4-4bit`
sometimes tried to run it, and answered with an invented tool call instead of an
intake object. The JSON parsed, but it had no `action`. The node treated every
action it did not know as a save, so it stored a task titled with the user's
raw message and confirmed it as a normal add.

## Fix

The prompt says the application does the check and the model has no tools. An
answer without a known `action` is unusable: the node asks once more within 40
seconds, then takes the existing honest capture path.

## Regression Tests

`test_tool_call_saved_as_task.py`
