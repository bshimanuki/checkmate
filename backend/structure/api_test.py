from types import SimpleNamespace
from unittest import mock

import cachalot.api
import discord
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from rest_framework.test import APIClient

from checkmate.testing import IsolatedTestMixin, isolated_settings
from structure import models


@isolated_settings()
class ApiTestCase(IsolatedTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username="api_solver", password="pw", first_name="Ada"
        )
        self.client = APIClient()

    def _post(self, path, data):
        return self.client.post(path, data, format="json", secure=True)

    def _patch(self, path, data):
        return self.client.patch(path, data, format="json", secure=True)

    def test_unauthenticated_api_endpoints_rejected(self):
        for path in [
            "/api/",
            "/api/everything",
            "/api/hunt_config/",
            "/api/rounds/",
            "/api/puzzles/",
            "/api/users/",
        ]:
            self.assertEqual(self.client.get(path, secure=True).status_code, 403, path)
        self.assertEqual(
            self._post("/api/discord_voice_move", {"channel_id": 123}).status_code, 403
        )

    def test_hunt_config_round_and_puzzle_crud(self):
        self.client.force_login(self.user)

        # HuntConfig singleton replacement + optional trailing slash
        c1 = self._post(
            "/api/hunt_config/",
            {"root": "https://h1.com", "role_colors": {"1": "#f00"}, "tag_colors": {}},
        )
        c2 = self._post(
            "/api/hunt_config/",
            {"root": "https://h2.com", "role_colors": {}, "tag_colors": {"t": "#00f"}},
        )
        self.assertEqual(
            (c1.status_code, c2.status_code, models.HuntConfig.objects.count()),
            (201, 201, 1),
        )
        self.assertNotEqual(c1.data["id"], c2.data["id"])
        patch_hc = self._patch(
            f"/api/hunt_config/{c2.data['id']}", {"block_metas_on_feeders": True}
        )
        self.assertEqual(
            (patch_hc.status_code, patch_hc.data["block_metas_on_feeders"]), (200, True)
        )

        # Round CRUD: django-autoslug dedup, django-crum user tracking, soft-delete
        r1 = self._post(
            "/api/rounds/",
            {
                "name": "Galaxy Round!",
                "link": "/r/g1",
                "round_tags": ["type"],
                "tags": {"p": "hi"},
            },
        )
        r2 = self._post("/api/rounds/", {"name": "Galaxy Round!", "link": "/r/g2"})
        slug = r1.data["slug"]
        self.assertEqual(
            (r1.status_code, slug, r1.data["created_by"], r1.data["modified_by"]),
            (201, "galaxy-round", self.user.id, self.user.id),
        )
        self.assertNotEqual(r2.data["slug"], slug)
        self.assertEqual(
            self._patch(f"/api/rounds/{slug}/", {"notes": "ok"}).data["notes"], "ok"
        )
        self.assertEqual(
            self.client.delete(f"/api/rounds/{slug}/", secure=True).status_code, 204
        )
        self.assertTrue(models.Round.objects.get(pk=slug).hidden)

        # Puzzle CRUD: solve/unsolve Celery dispatch + soft-delete
        p = self._post(
            "/api/puzzles/",
            {"name": "Crossword", "link": "/p/cw", "tags": {"type": "cw"}},
        )
        pslug = p.data["slug"]
        self.assertEqual(p.status_code, 201)
        self.mock_send_task.assert_not_called()

        solve = self._patch(
            f"/api/puzzles/{pslug}/", {"status": "solved", "answer": "CHECKMATE"}
        )
        self.assertEqual(
            (solve.status_code, solve.data["solved_by"]), (200, self.user.id)
        )
        self.assertIsNotNone(solve.data["solved"])
        self.mock_send_task.assert_called_once_with(
            "services.tasks.post_solve_puzzle", args=[pslug]
        )

        self.mock_send_task.reset_mock()
        self.assertEqual(
            self._patch(f"/api/puzzles/{pslug}/", {"status": "stuck"}).status_code, 200
        )
        self.mock_send_task.assert_called_once_with(
            "services.tasks.unsolve_puzzle", args=[pslug], countdown=60.0
        )

        self.assertEqual(
            self.client.delete(f"/api/puzzles/{pslug}/", secure=True).status_code, 204
        )
        self.assertTrue(models.Puzzle.objects.get(pk=pslug).hidden)

    def test_relations_users_and_create_and_populate(self):
        self.client.force_login(self.user)
        r = models.Round.objects.create(
            name="Rel Round", link="/r/rel", auto_assign_puzzles_to_meta=True
        )
        p1 = models.Puzzle.objects.create(name="F1", link="/p/1")
        p2 = models.Puzzle.objects.create(name="F2", link="/p/2")
        p3 = models.Puzzle.objects.create(name="F3", link="/p/3")
        meta = models.Puzzle.objects.create(name="Big Meta", link="/p/m", is_meta=True)
        url = f"/api/rounds/{r.slug}/puzzles/"

        self.assertEqual(
            self._post(
                url, {"action": "add", "puzzles": [p1.slug, p2.slug, meta.slug]}
            ).status_code,
            204,
        )
        self.assertEqual(
            [
                x["slug"]
                for x in self.client.get(
                    f"/api/puzzles/{meta.slug}/feeders/", secure=True
                ).data
            ],
            [p1.slug, p2.slug],
        )
        self.assertEqual(
            self._post(
                url, {"action": "move", "puzzles": [p2.slug], "order": 0}
            ).status_code,
            204,
        )
        self.assertEqual(
            [x["slug"] for x in self.client.get(url, secure=True).data],
            [p2.slug, p1.slug, meta.slug],
        )
        self.assertEqual(
            self._post(
                url, {"action": "set", "puzzles": [p3.slug, p1.slug]}
            ).status_code,
            204,
        )
        self.assertEqual(
            self._post(url, {"action": "remove", "puzzles": [p3.slug]}).status_code, 204
        )
        self.assertEqual(
            [x["slug"] for x in self.client.get(url, secure=True).data], [p1.slug]
        )

        for bad in [
            {"action": "add", "puzzles": [p1.slug]},
            {"action": "bogus", "puzzles": [p1.slug]},
            {"action": "add", "puzzles": ["nope"]},
        ]:
            self.assertEqual(self._post(url, bad).status_code, 406)
        self.assertEqual(
            self.client.get("/api/rounds/missing/puzzles/", secure=True).status_code,
            404,
        )
        with self.assertRaises(ValidationError):
            models.MetaFeeder(meta=meta, feeder=meta).clean()

        SocialAccount.objects.create(
            user=self.user, provider="discord", uid="555", extra_data={"nick": "Ada"}
        )
        users = self.client.get("/api/users/", secure=True)
        self.assertEqual(
            (users.status_code, users.data[0]["socialaccounts"][0]["provider"]),
            (200, "discord"),
        )
        self.assertEqual(self._post("/api/users/", {"username": "x"}).status_code, 405)

        self.assertEqual(
            self._post("/api/rounds/create_and_populate/", {}).status_code, 406
        )
        self.assertEqual(
            self._post(
                "/api/puzzles/create_and_populate/",
                {"name": "P", "link": "/p", "bad": 1},
            ).status_code,
            406,
        )
        with (
            mock.patch("structure.api.tasks.create_round.delay") as m_r,
            mock.patch("structure.api.tasks.create_puzzle.delay") as m_p,
        ):
            self.assertEqual(
                self._post(
                    "/api/rounds/create_and_populate/", {"name": "AR", "link": "/r/a"}
                ).status_code,
                204,
            )
            self.assertEqual(
                self._post(
                    "/api/puzzles/create_and_populate/", {"name": "AP", "link": "/p/a"}
                ).status_code,
                204,
            )
        m_r.assert_called_once_with(name="AR", link="/r/a")
        m_p.assert_called_once_with(name="AP", link="/p/a")

    def test_everything_cachalot_and_discord_voice_move(self):
        self.client.force_login(self.user)
        models.HuntConfig.objects.create(
            root="https://hunt.example.com", tag_colors={"grid": "#123456"}
        )
        r = models.Round.objects.create(
            name="Alpha", link="/r/a", auto_assign_puzzles_to_meta=False
        )
        f = models.Puzzle.objects.create(name="F1", link="/p/f1")
        m = models.Puzzle.objects.create(name="M1", link="/p/m1", is_meta=True)
        models.RoundPuzzle.objects.create(round=r, puzzle=f)
        models.RoundPuzzle.objects.create(round=r, puzzle=m)
        models.MetaFeeder.objects.create(meta=m, feeder=f)

        payload = self.client.get("/api/everything", secure=True).json()
        self.assertEqual(
            set(payload),
            {
                "hunt",
                "users",
                "rounds",
                "round_order",
                "puzzles",
                "extension_version",
                "login",
            },
        )
        self.assertEqual(
            (
                payload["rounds"][r.slug]["puzzles"],
                payload["puzzles"][m.slug]["feeders"],
            ),
            ([f.slug, m.slug], [f.slug]),
        )

        before_ts = cachalot.api.get_last_invalidation()
        new_p = models.Puzzle.objects.create(name="Brand New", link="/p/new")
        self.assertGreaterEqual(cachalot.api.get_last_invalidation(), before_ts)
        self.assertIn(
            new_p.slug,
            self.client.get("/api/everything", secure=True).json()["puzzles"],
        )

        self.assertEqual(
            self._post("/api/discord_voice_move", {"channel_id": 1}).status_code, 406
        )
        SocialAccount.objects.create(
            user=self.user, provider="discord", uid="24680", extra_data={}
        )
        self.assertEqual(
            self._post("/api/discord_voice_move", {"channel_id": "bad"}).status_code,
            400,
        )
        with mock.patch(
            "structure.api.DiscordManager.sync_threadsafe_move_member"
        ) as m_move:
            self.assertEqual(
                self._post(
                    "/api/discord_voice_move", {"channel_id": "999"}
                ).status_code,
                204,
            )
        m_move.assert_called_once_with("24680", 999)
        err = discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"), "Not in voice"
        )
        with mock.patch(
            "structure.api.DiscordManager.sync_threadsafe_move_member", side_effect=err
        ):
            self.assertEqual(
                self._post("/api/discord_voice_move", {"channel_id": 999}).status_code,
                406,
            )
