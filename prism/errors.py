"""Gateway errors and their OpenAI-style wire format.

Every rejection the gateway produces is a ``GatewayError`` subclass. Each one
knows its HTTP status, its OpenAI ``type``/``code`` and the request-log status
it should be recorded with, so the HTTP layer never has to map errors by hand.

| Error                 | HTTP | type                   | log status            |
|-----------------------|------|------------------------|-----------------------|
| InvalidRequest        | 400  | invalid_request_error  | rejected_invalid      |
| AuthenticationFailed  | 401  | authentication_error   | rejected_auth         |
| BudgetExceeded        | 402  | budget_exceeded        | rejected_budget       |
| ModelNotAllowed       | 403  | model_not_allowed      | rejected_allowlist    |
| ModelNotFound         | 404  | not_found_error        | rejected_unknown_model|
| RateLimitExceeded     | 429  | rate_limit_exceeded    | rejected_rate_limit   |
| UpstreamError         | 502  | upstream_error         | upstream_error        |
"""

from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    status_code = 500
    error_type = "internal_error"
    log_status = "internal_error"

    def __init__(self, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.message = message
        self.headers = headers or {}

    def to_body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.error_type, "code": self.error_type}}


class InvalidRequest(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"
    log_status = "rejected_invalid"


class AuthenticationFailed(GatewayError):
    status_code = 401
    error_type = "authentication_error"
    log_status = "rejected_auth"


class BudgetExceeded(GatewayError):
    # 402 (not 429) so clients can tell "slow down" apart from "out of money"
    # by status code alone, not only by the body.
    status_code = 402
    error_type = "budget_exceeded"
    log_status = "rejected_budget"


class ModelNotAllowed(GatewayError):
    status_code = 403
    error_type = "model_not_allowed"
    log_status = "rejected_allowlist"


class ModelNotFound(GatewayError):
    status_code = 404
    error_type = "not_found_error"
    log_status = "rejected_unknown_model"


class RateLimitExceeded(GatewayError):
    status_code = 429
    error_type = "rate_limit_exceeded"
    log_status = "rejected_rate_limit"


class UpstreamError(GatewayError):
    status_code = 502
    error_type = "upstream_error"
    log_status = "upstream_error"


class AdminUnauthorized(GatewayError):
    status_code = 401
    error_type = "authentication_error"
    log_status = "rejected_auth"
