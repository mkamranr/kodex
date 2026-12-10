class KodexError(Exception):
    """Base error for user-facing failures."""


class ConfigError(KodexError):
    pass


class ModelError(KodexError):
    def __init__(self, message: str, *, transient: bool = False, status: int | None = None):
        super().__init__(message)
        self.transient = transient
        self.status = status


class PolicyError(KodexError):
    pass


class WorkspaceError(KodexError):
    """Raised when a path or operation would leave the workspace boundary."""


class CancelledByUser(KodexError):
    pass
