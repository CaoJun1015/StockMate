"""Typed application-service failures."""


class ServiceError(RuntimeError):
    pass


class ValidationError(ServiceError):
    def __init__(self, message, *, diagnostic_code=None):
        super().__init__(message)
        self.diagnostic_code = diagnostic_code


class NotFoundError(ServiceError):
    pass


class InvalidTransitionError(ServiceError):
    pass


class InsufficientStockError(ServiceError):
    pass


class DataConflictError(ServiceError):
    pass

