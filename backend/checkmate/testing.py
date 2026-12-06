from contextlib import nullcontext
import os
from unittest import mock

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import caches
from django.test import override_settings
from django.test.runner import DiscoverRunner

TEST_SECRETS = {
    "SECRET_KEY": "test-secret-key",
    "LOGIN": {"username": "test-hunt-user", "password": "test-hunt-password"},
    "DISCORD_CREDENTIALS": {
        "client_id": "1234567890",
        "secret": "test-discord-secret",
        "key": "",
        "server_id": 111222333444,
        "bot_token": "test-bot-token",
    },
    "DRIVE_SETTINGS": {
        "template_id": "test-template-id",
        "puzzle_folder_id": "test-folder-id",
        "oauth": {
            "client_id": "test-google-client-id",
            "secret": "test-google-secret",
            "key": "",
        },
        "credentials": {},
    },
}

TEST_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "checkmate-test-cache",
    }
}

TEST_CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
        "CONFIG": {"capacity": 1000},
    }
}


def isolated_settings(**extra):
    """Override caches, channel layers, and secrets so tests never touch live Redis or real creds."""
    opts = {
        "CACHES": TEST_CACHES,
        "CHANNEL_LAYERS": TEST_CHANNEL_LAYERS,
        "SECRETS": TEST_SECRETS,
        "DISCORD_CREDENTIALS": TEST_SECRETS["DISCORD_CREDENTIALS"],
        "DRIVE_SETTINGS": TEST_SECRETS["DRIVE_SETTINGS"],
        "STATIC_ROOT": os.path.join(settings.BACKEND_DIR, "static"),
        **extra,
    }
    return override_settings(**opts)


class IsolatedTestMixin:
    """Prevents Django tests from leaking writes to live Redis DBs or the Celery broker."""

    def setUp(self):
        super().setUp()
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        channel_layer = get_channel_layer()
        if hasattr(channel_layer, "flush"):
            async_to_sync(channel_layer.flush)()
            self.addCleanup(async_to_sync(channel_layer.flush))
        for attr, target, kwargs in [
            (
                "mock_entity_lock",
                "structure.models.Entity.get_lock",
                {"return_value": nullcontext()},
            ),
            ("mock_send_task", "structure.models.app.send_task", {}),
        ]:
            patcher = mock.patch(target, **kwargs)
            setattr(self, attr, patcher.start())
            self.addCleanup(patcher.stop)


class TestRunner(DiscoverRunner):
    """DiscoverRunner that defaults test discovery to ``*_test.py`` files."""

    DEFAULT_PATTERN = "*_test.py"

    def __init__(self, pattern=None, **kwargs):
        super().__init__(pattern=pattern or self.DEFAULT_PATTERN, **kwargs)

    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.set_defaults(pattern=cls.DEFAULT_PATTERN)
