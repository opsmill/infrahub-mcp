"""Tests for the meaning and the message of each error of infrahub-sdk and httpx."""

import httpx
import pytest
from infrahub_sdk import Config, InfrahubClient
from infrahub_sdk.exceptions import (
    AuthenticationError,
    BranchNotFoundError,
    GraphQLError,
    JsonDecodeError,
    NodeNotFoundError,
    RateLimitError,
    SchemaNotFoundError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    URLNotFoundError,
)

from infrahub_mcp.infrahub_errors import infrahub_error_message, is_auth_error, is_outage, may_have_run

_ADDRESS = "http://infrahub.test"


def _status_error(status: int) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", f"{_ADDRESS}/api/auth/login"))
    return httpx.HTTPStatusError(f"status {status}", request=response.request, response=response)


def _authentication_error(status: int) -> AuthenticationError:
    """Return the error that the SDK raises after an answer with this HTTP status."""
    error = AuthenticationError("Expired Signature")
    error.__cause__ = _status_error(status)
    return error


def _unreachable(cause: Exception) -> ServerNotReachableError:
    """Return the error that the SDK raises for ``cause``."""
    error = ServerNotReachableError(address=_ADDRESS)
    error.__cause__ = cause
    return error


def _graphql_error(*statuses: int) -> GraphQLError:
    return GraphQLError(errors=[{"message": "Failed", "extensions": {"http_status": status}} for status in statuses])


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        pytest.param(
            ServerNotReachableError(address=_ADDRESS),
            -32002,
            "Infrahub is unreachable at http://infrahub.test. Check that the instance is running.",
            id="unreachable",
        ),
        pytest.param(
            ServerNotResponsiveError(url=f"{_ADDRESS}/graphql", timeout=60),
            -32002,
            "Infrahub is not responding: Unable to read from 'http://infrahub.test/graphql'. (timeout: 60 sec). "
            "Check that the instance is running and not overloaded.",
            id="no-answer",
        ),
        pytest.param(
            httpx.ConnectError("Connection refused"),
            -32002,
            "Cannot connect to Infrahub: Connection refused. "
            "Check that INFRAHUB_ADDRESS is correct and the instance is reachable.",
            id="httpx-connect-error",
        ),
        pytest.param(
            httpx.ReadTimeout(""),
            -32002,
            "Cannot connect to Infrahub: ReadTimeout. "
            "Check that INFRAHUB_ADDRESS is correct and the instance is reachable.",
            id="httpx-error-without-a-text",
        ),
        pytest.param(
            ConnectionResetError("Connection reset by peer"),
            -32002,
            "Cannot connect to Infrahub: Connection reset by peer. "
            "Check that INFRAHUB_ADDRESS is correct and the instance is reachable.",
            id="python-connection-error",
        ),
        pytest.param(
            RateLimitError(url=f"{_ADDRESS}/graphql", attempts=3),
            -32002,
            "Infrahub refused the request: Request to http://infrahub.test/graphql was rate-limited (HTTP 429) after "
            "3 attempt(s). Wait before you send it again.",
            id="rate-limit",
        ),
        pytest.param(
            JsonDecodeError(url=f"{_ADDRESS}/graphql", content="<html>private page</html>"),
            -32002,
            "The answer is not JSON: Infrahub failed, or a proxy answered in its place. "
            "If other requests work, change this request. If they fail too, "
            "check that INFRAHUB_ADDRESS is correct and that the instance is running.",
            id="answer-that-is-not-json",
        ),
        pytest.param(
            KeyError("data"),
            -32002,
            "The answer does not contain what Infrahub returns: a proxy answered in the place of Infrahub, or "
            "INFRAHUB_ADDRESS is the address of another service. "
            "Check that INFRAHUB_ADDRESS is correct and that the instance is running.",
            id="json-of-a-proxy",
        ),
        pytest.param(
            httpx.LocalProtocolError("Illegal header value b'secret-token\\n'"),
            -32002,
            "The request to Infrahub is not valid, so it was not sent. "
            "Check that the credentials have no space or line break at the start or the end.",
            id="credentials-with-a-line-break",
        ),
        pytest.param(
            BranchNotFoundError(identifier="gone"),
            -32002,
            "Unable to find the branch 'gone' in the Database. Read infrahub://branches for the names of the branches.",
            id="branch-not-found",
        ),
        pytest.param(
            URLNotFoundError(url=f"{_ADDRESS}/graphql/gone"),
            -32002,
            "`http://infrahub.test/graphql/gone` not found. If the request was for a branch other than the default "
            "branch, that branch may not exist: read infrahub://branches for the names of the branches. If every "
            "request fails, check that INFRAHUB_ADDRESS is correct and that the instance is running.",
            id="url-not-found",
        ),
        pytest.param(
            AuthenticationError("Invalid API token"),
            -32001,
            "Infrahub returned a 401 Unauthorized error — Invalid API token. "
            "Check your credentials (API token, username/password, or passthrough header).",
            id="refused-token",
        ),
        pytest.param(
            _authentication_error(403),
            -32001,
            "Infrahub returned a 403 Forbidden error — Expired Signature. "
            "Check that the account behind the credentials has permission for this operation.",
            id="no-permission",
        ),
        pytest.param(
            _status_error(401),
            -32001,
            "Infrahub returned a 401 Unauthorized error. "
            "Check your credentials (API token, username/password, or passthrough header).",
            id="refused-password",
        ),
        pytest.param(
            _authentication_error(503),
            -32002,
            "Infrahub answered with the HTTP status 503. Check that the instance is running and not overloaded.",
            id="login-not-renewed-during-an-outage",
        ),
        pytest.param(
            _status_error(502),
            -32002,
            "Infrahub answered with the HTTP status 502. Check that the instance is running and not overloaded.",
            id="failure-of-infrahub",
        ),
    ],
)
def test_error_that_has_the_same_message_in_every_tool(error: Exception, code: int, message: str) -> None:
    assert infrahub_error_message(error) == (code, message)


@pytest.mark.parametrize(
    "error",
    [
        ServerNotReachableError(address="https://proxy-user:proxy-secret@infrahub.test"),
        ServerNotResponsiveError(url="https://proxy-user:proxy-secret@infrahub.test/graphql"),
        RateLimitError(url="https://proxy-user:proxy-secret@infrahub.test/graphql", attempts=1),
        URLNotFoundError(url="https://proxy-user:proxy-secret@infrahub.test/graphql/user@site"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_message_does_not_show_the_password_of_the_address(error: Exception) -> None:
    _, message = infrahub_error_message(error) or (0, "")

    assert "https://infrahub.test" in message
    assert "proxy-user" not in message
    assert "proxy-secret" not in message


@pytest.mark.parametrize(
    "error",
    [
        GraphQLError(errors=[{"message": "Field 'x' does not exist"}]),
        NodeNotFoundError(identifier="gone"),
        SchemaNotFoundError(identifier="Unknown"),
        _status_error(400),
        KeyError("a mistake in the code of a tool"),
        ValueError("not an error of Infrahub"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_error_whose_message_depends_on_the_tool_has_none_here(error: Exception) -> None:
    assert infrahub_error_message(error) is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthenticationError("Invalid API token"), True),
        (_authentication_error(503), True),
        (_status_error(401), True),
        (_status_error(403), True),
        (_status_error(404), False),
        (_status_error(500), False),
        (ServerNotReachableError(address=_ADDRESS), False),
    ],
    ids=repr,
)
def test_error_of_the_credentials(error: Exception, *, expected: bool) -> None:
    assert is_auth_error(error) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ServerNotReachableError(address=_ADDRESS), True),
        (ServerNotResponsiveError(url=_ADDRESS), True),
        (httpx.ReadError("connection lost"), True),
        (JsonDecodeError(url=_ADDRESS), True),
        (KeyError("data"), True),
        (RateLimitError(url=_ADDRESS, attempts=1), True),
        (URLNotFoundError(url=_ADDRESS), True),
        (_authentication_error(503), True),
        (_status_error(500), True),
        (_authentication_error(401), False),
        (AuthenticationError("Invalid API token"), False),
        (_status_error(403), False),
        (BranchNotFoundError(identifier="gone"), False),
    ],
    ids=repr,
)
def test_outage_without_a_graphql_answer(error: Exception, *, expected: bool) -> None:
    assert is_outage(error) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(_graphql_error(500), True, id="one-error"),
        pytest.param(_graphql_error(503, 504), True, id="two-errors"),
        pytest.param(_graphql_error(500, 403), False, id="refused-in-part"),
        pytest.param(GraphQLError(errors=[{"message": "Failed", "extensions": None}]), False, id="null-extensions"),
        pytest.param(GraphQLError(errors=[]), False, id="no-error"),
    ],
)
def test_outage_reported_in_a_graphql_answer(error: GraphQLError, *, expected: bool) -> None:
    assert is_outage(error) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(_unreachable(httpx.ReadError("connection lost")), True, id="connection-lost"),
        pytest.param(ServerNotResponsiveError(url=_ADDRESS), True, id="timeout"),
        pytest.param(JsonDecodeError(url=_ADDRESS), True, id="answer-of-a-proxy"),
        pytest.param(_unreachable(httpx.ConnectError("Connection refused")), False, id="connection-refused"),
        pytest.param(_unreachable(httpx.ConnectTimeout("no answer")), False, id="connection-timeout"),
        pytest.param(httpx.ProxyError("403 Forbidden"), False, id="refused-by-a-proxy"),
        pytest.param(httpx.LocalProtocolError("Illegal header value"), False, id="not-valid"),
        pytest.param(_authentication_error(401), False, id="refused"),
    ],
)
def test_mutation_that_may_have_run(error: Exception, *, expected: bool) -> None:
    client = InfrahubClient(config=Config(address=_ADDRESS))
    assert may_have_run(client, error) is expected


def test_mutation_that_the_sdk_sends_again_may_have_run_before_the_last_failure() -> None:
    client = InfrahubClient(config=Config(address=_ADDRESS, retry_on_failure=True))
    assert may_have_run(client, _unreachable(httpx.ConnectError("Connection refused")))
