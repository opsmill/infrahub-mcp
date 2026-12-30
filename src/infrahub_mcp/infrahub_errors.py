"""What an error of infrahub-sdk or httpx means, and the message that a client receives for it.

``infrahub_error_message`` returns the message of each error that has the same next step in
every tool and resource. A GraphQL error, other than an unknown branch, needs a next step
that depends on the tool: see ``errors.explain_errors``.
"""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

from httpx import (
    ConnectError,
    ConnectTimeout,
    HTTPStatusError,
    LocalProtocolError,
    ProxyError,
    TransportError,
    UnsupportedProtocol,
)
from infrahub_sdk.exceptions import (
    AuthenticationError,
    BranchNotFoundError,
    GraphQLError,
    JsonDecodeError,
    RateLimitError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    URLNotFoundError,
)

if TYPE_CHECKING:
    from infrahub_sdk.client import InfrahubClient

_UNAVAILABLE = -32002
_REFUSED = -32001
# INFRAHUB_ADDRESS can contain the user and the password of a proxy.
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/\s]*@")

# No usable answer came back, so it is not known whether Infrahub received the request.
# KeyError: the SDK reads ``data`` from any JSON body, including a proxy's error page.
ANSWER_LOST_ERRORS = (JsonDecodeError, KeyError, ServerNotReachableError, ServerNotResponsiveError, TransportError)
# No connection to Infrahub was established, or the request is not valid.
_NOT_SENT_ERRORS = (ConnectError, ConnectTimeout, LocalProtocolError, ProxyError, UnsupportedProtocol)

# For another key, ``KeyError`` can be a mistake in the code of a tool.
_KEYS_READ_BY_THE_SDK = (("data",), ("access_token",))
_NO_DATA_MSG = (
    "The answer does not contain what Infrahub returns: a proxy answered in the place of Infrahub, or "
    "INFRAHUB_ADDRESS is the address of another service. "
    "Check that INFRAHUB_ADDRESS is correct and that the instance is running."
)
_MESSAGES: tuple[tuple[type[Exception] | tuple[type[Exception], ...], str], ...] = (
    (ServerNotReachableError, "Infrahub is unreachable at {exc.address}. Check that the instance is running."),
    (
        ServerNotResponsiveError,
        "Infrahub is not responding: {reason}. Check that the instance is running and not overloaded.",
    ),
    (RateLimitError, "Infrahub refused the request: {reason}. Wait before you send it again."),
    (
        JsonDecodeError,
        "The answer is not JSON: Infrahub failed, or a proxy answered in its place. "
        "If other requests work, change this request. If they fail too, "
        "check that INFRAHUB_ADDRESS is correct and that the instance is running.",
    ),
    (BranchNotFoundError, "{reason}. Read infrahub://branches for the names of the branches."),
    (
        URLNotFoundError,
        "{reason}. If the request was for a branch other than the default branch, that branch may not exist: "
        "read infrahub://branches for the names of the branches. "
        "If every request fails, check that INFRAHUB_ADDRESS is correct and that the instance is running.",
    ),
    # The text of this error can contain the header that holds the credentials.
    (
        LocalProtocolError,
        "The request to Infrahub is not valid, so it was not sent. "
        "Check that the credentials have no space or line break at the start or the end.",
    ),
    (
        (ConnectionError, TransportError),
        "Cannot connect to Infrahub: {reason}. Check that INFRAHUB_ADDRESS is correct and the instance is reachable.",
    ),
)


def _http_status(exc: BaseException) -> int | None:
    """Return the HTTP status that Infrahub answered, when it is the reason for ``exc``."""
    answer = exc.__cause__ if isinstance(exc, AuthenticationError) else exc
    return answer.response.status_code if isinstance(answer, HTTPStatusError) else None


def _is_server_error(exc: BaseException) -> bool:
    status = _http_status(exc)
    return status is not None and status >= HTTPStatus.INTERNAL_SERVER_ERROR


def is_auth_error(exc: BaseException) -> bool:
    """Return whether Infrahub refused the credentials of the caller, or could not renew their login.

    In both cases Infrahub did not confirm who the caller is. The SDK raises ``AuthenticationError``
    for a GraphQL request and to renew a login, but ``httpx.HTTPStatusError`` for a first login and
    for a schema request.
    """
    return isinstance(exc, AuthenticationError) or _http_status(exc) in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}


def _is_graphql_failure(exc: BaseException) -> bool:
    """Return whether every error of a GraphQL answer is a failure of Infrahub, not of the request."""
    if not isinstance(exc, GraphQLError):
        return False
    statuses = [(error.get("extensions") or {}).get("http_status") for error in exc.errors]
    return bool(statuses) and all(
        isinstance(status, int) and status >= HTTPStatus.INTERNAL_SERVER_ERROR for status in statuses
    )


def is_outage(exc: BaseException) -> bool:
    """Return whether the same request can work later, because Infrahub gave no usable answer to this one.

    A GraphQL error counts when Infrahub reports a failure on its side. Infrahub also does so for
    an invalid query, so this is an outage only for a query that already worked.
    """
    # Some proxies answer 404 while no Infrahub server is behind them.
    temporary = isinstance(exc, (*ANSWER_LOST_ERRORS, RateLimitError, URLNotFoundError))
    return temporary or _is_server_error(exc) or _is_graphql_failure(exc)


def may_have_run(client: InfrahubClient, exc: BaseException) -> bool:
    """Return whether Infrahub may have run the mutation of ``client`` that failed with ``exc``."""
    not_sent = isinstance(exc, _NOT_SENT_ERRORS) or isinstance(exc.__cause__, _NOT_SENT_ERRORS)
    # With this setting the SDK sends the request several times, and ``exc`` is only the last failure.
    return isinstance(exc, ANSWER_LOST_ERRORS) and (not not_sent or client.config.retry_on_failure)


def _status_message(exc: BaseException) -> tuple[int, str] | None:
    """Return the code and message for an answer whose HTTP status is an error."""
    if _is_server_error(exc):
        return _UNAVAILABLE, (
            f"Infrahub answered with the HTTP status {_http_status(exc)}. "
            "Check that the instance is running and not overloaded."
        )
    if not is_auth_error(exc):
        return None
    reason = f" — {exc}" if isinstance(exc, AuthenticationError) else ""
    if _http_status(exc) == HTTPStatus.FORBIDDEN:
        return _REFUSED, (
            f"Infrahub returned a 403 Forbidden error{reason}. "
            "Check that the account behind the credentials has permission for this operation."
        )
    return _REFUSED, (
        f"Infrahub returned a 401 Unauthorized error{reason}. "
        "Check your credentials (API token, username/password, or passthrough header)."
    )


def infrahub_error_message(exc: BaseException) -> tuple[int, str] | None:
    """Return the JSON-RPC code and the message for ``exc``, or ``None`` when no message fits every tool."""
    if isinstance(exc, KeyError) and exc.args in _KEYS_READ_BY_THE_SDK:
        return _UNAVAILABLE, _NO_DATA_MSG
    for types, message in _MESSAGES:
        if isinstance(exc, types):
            reason = str(exc).rstrip(".") or type(exc).__name__
            return _UNAVAILABLE, _URL_CREDENTIALS.sub("", message.format(exc=exc, reason=reason))
    return _status_message(exc)


def find_infrahub_error(exc: BaseException) -> tuple[BaseException, int, str] | None:
    """Return the first of ``exc`` and its cause that has a message, with its JSON-RPC code and that message.

    FastMCP and the tools raise a ``ToolError`` from an error of the SDK, which is then only the cause.
    """
    for error in (exc, exc.__cause__):
        if error is not None and (found := infrahub_error_message(error)) is not None:
            return error, *found
    return None
