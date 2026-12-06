import datetime
import json
import re
from types import SimpleNamespace
from unittest import mock

import discord
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.utils import timezone

from accounts.admin import AccountAdapter, SocialAccountAdapter
from checkmate.testing import IsolatedTestMixin, isolated_settings
from structure import models


def _json_script(resp, element_id="__DATA__"):
    m = re.search(
        rf'<script id="{re.escape(element_id)}" type="application/json">(.*?)</script>',
        resp.content.decode(),
        re.DOTALL,
    )
    return json.loads(m.group(1)) if m else None


@isolated_settings()
class HttpViewsTestCase(IsolatedTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="solver", password="pw")
        self.staff = User.objects.create_superuser(
            username="adminuser", email="a@example.com", password="pw"
        )
        self.round = models.Round.objects.create(
            name="Intro Round", link="/rounds/intro"
        )
        self.puzzle = models.Puzzle.objects.create(
            name="First Puzzle", link="/puzzles/first-puzzle"
        )
        models.RoundPuzzle.objects.create(round=self.round, puzzle=self.puzzle)

    def test_redirects_public_login_and_permissions_policy(self):
        r_http = self.client.get("/", secure=False)
        self.assertEqual(r_http.status_code, 301)
        self.assertTrue(r_http["Location"].startswith("https://"))

        for path in [
            "/",
            f"/puzzles/{self.puzzle.slug}",
            "/extension/",
            "/getting-started/",
            "/google/",
        ]:
            resp = self.client.get(path, secure=True)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/accounts/login/", resp["Location"])

        for path in ["/accounts/login/", "/admin/login/"]:
            resp = self.client.get(path, secure=True)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Permissions-Policy", resp)

    def test_authenticated_views_and_admin_hstore_widgets(self):
        self.client.force_login(self.user)
        master = self.client.get("/", secure=True)
        self.assertEqual(
            (master.status_code, _json_script(master)["page"]), (200, "master")
        )
        self.assertIn(self.puzzle.slug, _json_script(master)["data"]["puzzles"])

        puz = self.client.get(f"/puzzles/{self.puzzle.slug}", secure=True)
        self.assertEqual(
            (puz.status_code, _json_script(puz)["slug"]), (200, self.puzzle.slug)
        )
        for redirect_path in ["/puzzles/does-not-exist", "/puzzles/"]:
            r = self.client.get(redirect_path, secure=True)
            self.assertEqual((r.status_code, r["Location"]), (302, "/"))

        ext = self.client.get("/extension/", secure=True)
        self.assertEqual(ext.status_code, 200)
        self.assertIn("extension_version", _json_script(ext))
        self.assertEqual(
            self.client.get("/getting-started/", secure=True).status_code, 200
        )

        self.assertIsNone(
            _json_script(self.client.get("/google/", secure=True))["owner"]
        )
        models.GoogleSheetOwner.objects.create(
            name="Owner",
            email="owner@example.com",
            uid="g1",
            scopes="s1",
            refresh_token="rt",
            access_token="at",
            expires_at=timezone.now() + datetime.timedelta(hours=1),
        )
        self.assertEqual(
            _json_script(self.client.get("/google/", secure=True))["owner"]["email"],
            "owner@example.com",
        )

        self.client.force_login(self.staff)
        for path in [
            "/admin/",
            "/admin/structure/huntconfig/add/",
            "/admin/structure/botconfig/add/",
            f"/admin/structure/round/{self.round.slug}/change/",
            f"/admin/structure/puzzle/{self.puzzle.slug}/change/",
        ]:
            self.assertEqual(self.client.get(path, secure=True).status_code, 200, path)


@isolated_settings()
class AccountAdaptersTestCase(IsolatedTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(username="discorduser", password="pw")

    def _req(self, path="/"):
        req = self.factory.get(path)
        req.session = {}
        req._messages = FallbackStorage(req)
        return req

    def test_allauth_adapters_discord_and_google(self):
        req = self._req()
        self.assertFalse(AccountAdapter().is_open_for_signup(req))
        adapter = SocialAccountAdapter()
        self.assertTrue(adapter.is_open_for_signup(req, sociallogin=None))

        account = SocialAccount.objects.create(
            user=self.user, provider="discord", uid="987", extra_data={}
        )
        with mock.patch(
            "accounts.admin.DiscordManager.sync_threadsafe_get_member",
            return_value={"nick": "PuzzleNick", "roles": ["111"]},
        ) as m:
            adapter.pre_social_login(req, SimpleNamespace(account=account))
        m.assert_called_once_with("987")
        account.refresh_from_db()
        self.assertEqual(
            (account.extra_data["nick"], account.extra_data["roles"]),
            ("PuzzleNick", ["111"]),
        )

        not_found = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown"
        )
        with mock.patch(
            "accounts.admin.DiscordManager.sync_threadsafe_get_member",
            side_effect=not_found,
        ):
            with self.assertRaises(ImmediateHttpResponse) as ctx:
                adapter.pre_social_login(req, SimpleNamespace(account=account))
        self.assertEqual(
            ctx.exception.response["Location"], "/accounts/social/login/error/"
        )

        bad_g = SimpleNamespace(
            account=SimpleNamespace(provider="google", uid="g1", extra_data={}),
            token=SimpleNamespace(token="a", token_secret="r"),
        )
        with self.assertRaises(ImmediateHttpResponse) as ctx:
            adapter.pre_social_login(self._req("/?scope=email"), bad_g)
        self.assertEqual(
            ctx.exception.response["Location"], "/accounts/social/login/error/"
        )

        scopes = " ".join(settings.SOCIALACCOUNT_PROVIDERS["google"]["SCOPE"])
        exp = int((timezone.now() + datetime.timedelta(hours=1)).timestamp())
        ok_g = SimpleNamespace(
            account=SimpleNamespace(
                provider="google",
                uid="g42",
                extra_data={"name": "Owner", "email": "owner@example.com", "exp": exp},
            ),
            token=SimpleNamespace(token="at", token_secret="rt"),
        )
        with mock.patch(
            "accounts.admin.GoogleManager.sync_check_access", return_value=True
        ):
            with self.assertRaises(ImmediateHttpResponse) as ctx:
                adapter.pre_social_login(self._req(f"/?scope={scopes}"), ok_g)
        self.assertEqual(ctx.exception.response["Location"], "/google")
        self.assertEqual(models.GoogleSheetOwner.get().refresh_token, "rt")
