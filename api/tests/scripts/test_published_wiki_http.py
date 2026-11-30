"""Transport failure boundaries for the public article and inventory reader."""

import httpx
import pytest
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


def test_failed_http_status_is_not_retried():
    attempts = []

    def handler(request):
        attempts.append(request.url)
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            _fetch(client, INDEX_URL)
    assert len(attempts) == 1
