"""Bedrock-shaped errors. botocore reads the type from x-amzn-ErrorType."""

from __future__ import annotations


class BedrockError(Exception):
    def __init__(self, error_type: str, message: str, status: int) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.status = status


def validation(message: str) -> BedrockError:
    return BedrockError("ValidationException", message, 400)


def from_upstream(status: int, message: str) -> BedrockError:
    """Map an upstream HTTP status to the Bedrock error botocore retries the same way."""
    if status == 429:
        return BedrockError("ThrottlingException", message, 429)
    if status in (408, 504):
        return BedrockError("ModelTimeoutException", message, 408)
    if status in (400, 404, 413, 422):
        return BedrockError("ValidationException", message, 400)
    if status in (401, 403):
        return BedrockError("AccessDeniedException", message, 403)
    if status == 529 or status >= 500:
        return BedrockError("ServiceUnavailableException", message, 503)
    return BedrockError("ModelErrorException", message, 424)
