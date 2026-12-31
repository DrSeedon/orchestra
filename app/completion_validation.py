"""Fixed task completion diagnostics shared by HTTP and stdio."""

REVISION_PATTERN = r"^[a-f0-9]{64}$"
REVISION_MESSAGE = "Use the 64 lowercase hex characters from task_get.task_revision for expected_revision."


class CompletionValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def evidence_message(outcome: str) -> str:
    if outcome == "verified":
        return "Use the accepted verification operation ID as evidence_id. A task-run ID is invalid for verified."
    if outcome == "reported":
        return "Use the active task_run_id from task_get or a preserved workflow candidate ID as evidence_id."
    return "Use the active task_run_id from task_get as evidence_id."
