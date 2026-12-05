class ImportErrorWithExitCode(Exception):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


class BackNavigation(Exception):
    """Raised when the user presses Esc to return to the previous prompt."""
