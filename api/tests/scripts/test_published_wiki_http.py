"""Transport failure boundaries for the public article and inventory reader."""

from unittest.mock import Mock

import httpx
import pytest
from app.services import published_wiki
from app.services.published_wiki import INDEX_URL, _fetch

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ConnectError])
@pytest.mark.parametrize("fail_twice", [False, True])
def test_one_retry_only_for_failed_connection(error, fail_twice):
    attempts = []

    def handler(request):
        attempts.append(request.url)
        if len(attempts) == 1 or fail_twice:
            raise error("connection unavailable", request=request)
        return httpx.Response(
            200, headers={"Last-Modified": "stamp"}, content=b"published"
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if fail_twice:
            with pytest.raises(error):
                _fetch(client, INDEX_URL)
        else:
            assert _fetch(client, INDEX_URL) == (b"published", "stamp")
    assert attempts == [httpx.URL(INDEX_URL)] * 2


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError]
)
def test_response_transfer_failures_are_not_retried(error):
    attempts = []

    class FailedBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b"incomplete"
            raise error("read interrupted")

    def handler(request):
        attempts.append(request.url)
        return httpx.Response(200, stream=FailedBody())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(error):
            _fetch(client, INDEX_URL)
    assert len(attempts) == 1


def test_permanent_http_failure_is_not_retried():
    attempts = []

    def handler(request):
        attempts.append(request.url)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            _fetch(client, INDEX_URL)
    assert len(attempts) == 1


@pytest.mark.parametrize("status", [502, 503, 504])
@pytest.mark.parametrize("exhausted", [False, True])
def test_transient_response_has_one_retry(status, exhausted, monkeypatch):
    wait = Mock()
    monkeypatch.setattr(published_wiki.time, "sleep", wait)
    first = httpx.Response(status, headers={"Retry-After": "2"})
    replies = iter(
        [first, httpx.Response(status if exhausted else 200, content=b"article")]
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: next(replies))
    ) as client:
        if exhausted:
            with pytest.raises(httpx.HTTPStatusError):
                _fetch(client, INDEX_URL)
        else:
            assert _fetch(client, INDEX_URL) == (b"article", None)
    assert first.is_closed
    wait.assert_called_once_with(2.0)


@pytest.mark.parametrize("value", ["6", "invalid", "Wed, 21 Oct 2099 07:28:00 GMT"])
def test_invalid_or_long_retry_after_preserves_failure(value, monkeypatch):
    wait = Mock()
    monkeypatch.setattr(published_wiki.time, "sleep", wait)
    request = Mock(return_value=httpx.Response(503, headers={"Retry-After": value}))
    with httpx.Client(transport=httpx.MockTransport(request)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            _fetch(client, INDEX_URL)
    request.assert_called_once()
    wait.assert_not_called()


def test_connect_failure_consumes_the_same_retry_budget(monkeypatch):
    wait = Mock()
    monkeypatch.setattr(published_wiki.time, "sleep", wait)
    request = Mock(
        side_effect=[httpx.ConnectTimeout("no connection"), httpx.Response(503)]
    )
    with httpx.Client(transport=httpx.MockTransport(request)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            _fetch(client, INDEX_URL)
    assert request.call_count == 2
    wait.assert_not_called()


def test_default_and_elapsed_retry_delays():
    assert published_wiki._retry_delay(httpx.Response(503)) == 1
    assert (
        published_wiki._retry_delay(
            httpx.Response(
                503, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}
            )
        )
        == 0
    )
