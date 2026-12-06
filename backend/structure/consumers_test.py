import json
import time
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import async_to_sync
import cachalot.signals
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django import test

from checkmate.testing import IsolatedTestMixin, isolated_settings

from . import consumers, models, routing


class ConsumerTestCase(test.SimpleTestCase):
    def test_diff_equal(self):
        data, update = consumers.diff(
            {
                "key1": [1, 2, 3],
                "key2": {
                    "subkey1": False,
                },
            },
            {
                "key1": [1, 2, 3],
                "key2": {
                    "subkey1": False,
                },
            },
        )
        self.assertEqual(update, False)
        self.assertEqual(data, None)

    def test_diff_not_equal(self):
        data, update = consumers.diff(
            {
                "key1": [1, 2, 3],
                "key2": {
                    "subkey1": False,
                    "subkey2": False,
                },
            },
            {
                "key1": [1, 2, 3],
                "key2": {
                    "subkey1": None,
                    "subkey2": False,
                },
            },
        )
        self.assertEqual(
            update,
            {
                "key2": {
                    "subkey1": True,
                },
            },
        )
        self.assertEqual(
            data,
            {
                "key2": {
                    "subkey1": None,
                },
            },
        )

    @isolated_settings()
    def test_asgi_application_routes(self):
        from checkmate.asgi import application

        self.assertTrue(
            {"http", "websocket", "channel"}.issubset(application.application_mapping)
        )


@isolated_settings()
class ClientConsumerWebsocketTestCase(test.SimpleTestCase):
    async def test_websocket_lifecycle_notify_and_activity(self):
        channel_layer = get_channel_layer()
        await channel_layer.flush()
        comm = WebsocketCommunicator(URLRouter(routing.websocket_urlpatterns), "/ws/")
        comm.scope["user"] = SimpleNamespace(id=77, is_authenticated=True)

        connected, _ = await comm.connect()
        self.assertTrue(connected)

        init_query = await channel_layer.receive(consumers.MASTER_CHANNEL_NAME)
        self.assertEqual(
            (init_query["type"], init_query["fetch"]), ("client.query", True)
        )
        client_channel = init_query["channel"]

        snapshot = {
            "prev_version": None,
            "version": 1,
            "data": {"puzzles": {}},
            "roots": True,
            "activities": [],
        }
        await channel_layer.send(
            client_channel,
            {
                "type": "client.update",
                "version": 1,
                "timestamp": time.time(),
                "update": json.dumps(snapshot),
            },
        )
        self.assertEqual(await comm.receive_json_from(), snapshot)

        # Invalid JSON ignored; force refetch triggers master query
        await comm.send_to(text_data="not-json{{{")
        await comm.send_json_to({"force": True})
        force_q = await channel_layer.receive(consumers.MASTER_CHANNEL_NAME)
        self.assertEqual((force_q["type"], force_q["fetch"]), ("client.query", True))

        # Activity broadcast to group + forwarded to master; cleared on disconnect
        await comm.send_json_to({"activity": {"puzzle": "my-puzzle", "tab": 42}})
        self.assertEqual(
            await comm.receive_json_from(),
            {"activities": [{"uid": 77, "tab": 42, "puzzle": "my-puzzle"}]},
        )
        master_act = await channel_layer.receive(consumers.MASTER_CHANNEL_NAME)
        self.assertEqual(
            master_act["activity"], {"uid": 77, "tab": 42, "puzzle": "my-puzzle"}
        )

        await comm.disconnect()
        clear_act = await channel_layer.receive(consumers.MASTER_CHANNEL_NAME)
        self.assertEqual(clear_act["activity"], {"uid": 77, "tab": 42, "puzzle": None})


@isolated_settings()
class BroadcastMasterConsumerTestCase(IsolatedTestMixin, test.TestCase):
    def test_snapshot_delta_and_cachalot_invalidation_hook(self):
        channel_layer = get_channel_layer()
        master = consumers.BroadcastMasterConsumer()
        master.channel_layer = channel_layer

        reply_chan, listener = "test-client", "test-listener"
        async_to_sync(channel_layer.group_add)(consumers.CLIENT_GROUP_NAME, listener)
        self.addCleanup(
            async_to_sync(channel_layer.group_discard),
            consumers.CLIENT_GROUP_NAME,
            listener,
        )

        master.client_query(
            {
                "type": "client.query",
                "fetch": True,
                "channel": reply_chan,
                "activity": {"uid": 1, "tab": 7, "puzzle": "p1"},
            }
        )
        snap = json.loads(async_to_sync(channel_layer.receive)(reply_chan)["update"])
        self.assertEqual(
            (snap["prev_version"], snap["version"], snap["roots"]), (None, 1, True)
        )

        puzzle = models.Puzzle.objects.create(name="Live Puzzle", link="/p/live")
        with mock.patch(
            "structure.consumers.cachalot.api.get_last_invalidation",
            return_value=master.timestamp + 10.0,
        ):
            master.server_maybe_update({"type": "server.maybe_update"})

        delta = json.loads(async_to_sync(channel_layer.receive)(listener)["update"])
        self.assertEqual((delta["prev_version"], delta["version"]), (1, 2))
        self.assertIn(puzzle.slug, delta["data"]["puzzles"])
        self.assertTrue(delta["roots"]["puzzles"][puzzle.slug])

        cachalot.signals.post_invalidation.send(sender=models.Puzzle)
        self.assertEqual(
            async_to_sync(channel_layer.receive)(consumers.MASTER_CHANNEL_NAME),
            {"type": "server.maybe_update"},
        )
