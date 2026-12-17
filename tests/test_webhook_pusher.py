import httpx
import pytest

from live_ai_viewer.server.webhook_pusher import WebhookPusher


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:80/notify",
        "https://example.com:80/notify",
        "http://0.0.0.0:1/notify",
        "http://127.0.0.1:8000/notify?token=x",
        "http://127.0.0.1:80/../../x",
        "http://127.0.0.1:0/notify",
    ],
)
def test_hook_rejects_unapproved_destination(url):
    with pytest.raises(ValueError):
        WebhookPusher(url)


@pytest.mark.asyncio
async def test_disabled_and_opaque_notifications():
    seen = []

    def receive(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://example.com/"})

    t = httpx.MockTransport(receive)
    off = WebhookPusher(transport=t)
    off.offer("binding_changed")
    await off.drain()
    assert not seen
    hook = WebhookPusher("http://127.0.0.1:5555/notify", transport=t)
    with pytest.raises(ValueError):
        hook.offer("private chat")
    hook.offer("binding_changed")
    await hook.drain()
    assert len(seen) == 1 and seen[0].content == b'{"kind":"binding_changed"}'
    assert "Authorization" not in seen[0].headers and hook.failed == 1 and hook.delivered == 0
    await hook.close()
