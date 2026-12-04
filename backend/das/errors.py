class ServiceError(Exception):
    """Business-rule failure surfaced to API clients as {code, message, details}."""

    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def not_found(what="resource"):
    return ServiceError(404, "not_found", f"{what} not found")


def forbidden(msg="you do not have permission to do this"):
    return ServiceError(403, "forbidden", msg)


def conflict(msg, code="conflict", details=None):
    return ServiceError(409, code, msg, details)


def invalid(msg, details=None, code="invalid"):
    return ServiceError(422, code, msg, details)
