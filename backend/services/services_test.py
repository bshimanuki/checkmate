import asyncio
import json
from unittest import mock

import bs4
import jwt
import redis.lock
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

import checkmate
from checkmate.testing import IsolatedTestMixin, isolated_settings
from services import redis_manager, scraper, scraper_examples, scraper_types, tasks
from structure import models

JWT_TEST_SECRET = "checkmate-unit-test-hmac-secret-32b!"


class _FakeResp:
    def __init__(self, body=b"", status=200):
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def read(self):
        return self._body


class CeleryDepsAndScraperTestCase(SimpleTestCase):
    def test_celery_pyjwt_and_redis_rlock(self):
        app = checkmate.celery_app
        self.assertEqual(
            (app.main, app.conf.task_serializer, app.conf.result_serializer),
            ("checkmate", "json", "json"),
        )
        self.assertIn("auto_create_new_puzzles", app.conf.beat_schedule)
        for name in [
            "services.tasks.create_puzzle",
            "services.tasks.populate_puzzle",
            "services.tasks.create_round",
            "services.tasks.post_solve_puzzle",
            "services.tasks.unsolve_puzzle",
            "services.tasks.cleanup_puzzle",
            "services.tasks.auto_create_new_puzzles",
            "services.subprocess_tasks.subprocess_create_new_puzzles",
        ]:
            self.assertIn(name, app.tasks)

        payload = {"sub": "solver-1", "scope": "checkmate"}
        token = jwt.encode(payload, JWT_TEST_SECRET, algorithm="HS256")
        self.assertEqual(
            jwt.decode(token, JWT_TEST_SECRET, algorithms=["HS256"]), payload
        )

        rmgr = redis_manager.RedisManager.__new__(redis_manager.RedisManager)
        rmgr._semaphores = {}
        enters, exits = [], []
        with (
            mock.patch.object(
                redis.lock.Lock, "__enter__", lambda s: enters.append(s.name) or s
            ),
            mock.patch.object(
                redis.lock.Lock, "__exit__", lambda s, *a: exits.append(s.name)
            ),
        ):
            l1 = redis_manager.RedisManager.RLock(rmgr, mock.Mock(), "k")
            l2 = redis_manager.RedisManager.RLock(rmgr, mock.Mock(), "k")
            with l1:
                self.assertEqual(rmgr._semaphores["k"], 1)
                with l2:
                    self.assertEqual(rmgr._semaphores["k"], 2)
            self.assertNotIn("k", rmgr._semaphores)
        self.assertEqual((enters, exits), (["k"], ["k"]))

    @isolated_settings()
    async def test_bs4_scraper_and_mocked_aiohttp(self):
        soup = bs4.BeautifulSoup(
            "<html><body><div class='r'><a href='/p/1'>One</a></div></body></html>",
            "html5lib",
        )
        self.assertEqual(soup.select_one("div.r > a")["href"], "/p/1")
        self.assertEqual(
            tasks.canonical_link_pair("https://h.com/p/foo/", "https://h.com/"),
            ("/p/foo", True),
        )
        self.assertEqual(
            tasks.reduced_name("Café: The_Meta! (2026)"), "cafethemeta2026"
        )

        all_state = {
            "rounds": [
                {
                    "slug": "no-name",
                    "title": "Land of No Name",
                    "puzzles": [
                        {
                            "slug": "3842",
                            "title": "Mystery",
                            "answer": "ALPHA",
                            "is_meta": False,
                            "desc": "Hint",
                        },
                        {
                            "slug": "extra",
                            "title": "Extra",
                            "state": "unlockable",
                            "is_meta": True,
                        },
                    ],
                }
            ]
        }
        team_state = {
            "rounds": {
                "no-name": {
                    "title": "Land of No Name",
                    "slots": {"s1": {"slug": "3842"}},
                }
            },
            "puzzles": {
                "3842": {"title": "Mystery", "solved": True},
                "extra": {"locked": "unlockable"},
            },
        }
        html = (
            f"<html><head><script>window.initialAllPuzzlesState = {json.dumps(all_state)};"
            f"window.initialTeamState = {json.dumps(team_state)};</script></head></html>"
        ).encode("utf-8")

        fake_client = mock.AsyncMock()
        fake_client.try_fetch.return_value = html
        hunt = await scraper_examples.parse_html_mh26(
            fake_client, "https://hunt.example.com/puzzles"
        )
        self.assertEqual([r.name for r in hunt.rounds], ["Land of No Name"])
        self.assertEqual(
            (hunt.puzzles[0].name, hunt.puzzles[0].is_solved, hunt.puzzles[0].answer),
            ("[A] Mystery (3842)", True, "ALPHA"),
        )
        self.assertEqual(
            (hunt.puzzles[1].is_meta, hunt.puzzles[1].is_locked), (True, True)
        )
        fake_client.try_fetch.return_value = b"<html><body>no script</body></html>"
        with self.assertRaises(ValueError):
            await scraper_examples.parse_html_mh26(
                fake_client, "https://hunt.example.com/puzzles"
            )

        cfg = models.BotConfig(
            puzzles_page="https://h.com/puzzles",
            login_page="https://h.com/login",
            login_api_endpoint="https://h.com/api/login",
            login_followup_endpoint="https://h.com/after",
        )
        sess = mock.MagicMock()
        sess.get.side_effect = [
            _FakeResp('<form><input name="csrfmiddlewaretoken" value="tok" /></form>'),
            _FakeResp(b"ok"),
            _FakeResp(b"<html>puzzles</html>"),
            _FakeResp(b"", status=302),
        ]
        sess.post.return_value = _FakeResp(b"logged-in")
        with mock.patch.object(scraper_types.Session, "instance", return_value=sess):
            client = scraper_types.Client(cfg)
            self.assertEqual(await client.fetch(), b"<html>puzzles</html>")
            await client.login()  # 302 short-circuits
        sess.post.assert_called_once_with(
            "https://h.com/api/login",
            data={
                "username": "test-hunt-user",
                "password": "test-hunt-password",
                "csrfmiddlewaretoken": "tok",
            },
            headers={"Referer": "https://h.com/login"},
        )


@isolated_settings()
class ServicesTasksTestCase(IsolatedTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(loop.close)
        self.addCleanup(asyncio.set_event_loop, None)

    def test_create_puzzle_post_solve_and_unsolve(self):
        models.HuntConfig.objects.create(
            root="", block_metas_on_feeders=True, create_voice_channels_by_default=False
        )
        models.BotConfig.objects.create(
            alert_solved_puzzle_webhook="https://discord.example.com/wh"
        )
        r = models.Round.objects.create(
            name="R1",
            link="/r/1",
            discord_category_id=55,
            auto_assign_puzzles_to_meta=True,
        )
        feeder = models.Puzzle.objects.create(
            name="F1", link="/p/f1", discord_text_channel_id=1001
        )
        models.RoundPuzzle.objects.create(round=r, puzzle=feeder)

        with mock.patch("services.tasks.populate_puzzle") as m_pop:
            tasks.create_puzzle(
                name="Meta", link="/p/meta", rounds=[r.slug], is_meta=True
            )
            tasks.create_puzzle(
                name="Meta Dup", link="/p/meta/", rounds=[r.slug], is_meta=True
            )
        meta = models.Puzzle.objects.get(link="/p/meta")
        self.assertEqual(meta.status, models.Puzzle.BLOCKED_STATUS)
        self.assertEqual(
            [c.kwargs["created"] for c in m_pop.call_args_list], [True, False]
        )

        feeder.status, feeder.solved = "solved", timezone.now()
        feeder.save()
        fake_sess = mock.AsyncMock()
        fake_dmgr = mock.MagicMock(
            rename_channel=mock.AsyncMock(),
            get_session=mock.AsyncMock(return_value=fake_sess),
        )
        with (
            mock.patch("services.tasks.cleanup_puzzle.apply_async") as m_clean,
            mock.patch(
                "services.tasks.DiscordManager.instance", return_value=fake_dmgr
            ),
        ):
            tasks.post_solve_puzzle(feeder.slug)
        m_clean.assert_called_once_with(args=[feeder.slug], countdown=5 * 60.0)
        meta.refresh_from_db()
        self.assertEqual(meta.status, "")
        fake_dmgr.rename_channel.assert_awaited_once_with(1001, f"♔{feeder.slug}")
        fake_sess.post.assert_awaited_once()

        feeder.status = "working"
        feeder.save()
        fake_dmgr.rename_channel.reset_mock()
        with mock.patch(
            "services.tasks.DiscordManager.instance", return_value=fake_dmgr
        ):
            tasks.unsolve_puzzle(feeder.slug)
        feeder.refresh_from_db()
        self.assertIsNone(feeder.solved)
        fake_dmgr.rename_channel.assert_awaited_once_with(1001, feeder.slug)

    def test_auto_create_new_puzzles_smoke(self):
        with mock.patch(
            "services.scraper.models.BotConfig.get",
            return_value=models.BotConfig(puzzles_page=""),
        ):
            with self.assertRaises(scraper.NotConfiguredError):
                asyncio.get_event_loop().run_until_complete(scraper.fetch_site_data())

        models.HuntConfig.objects.create(
            root="https://hunt.example.com", enable_discord_channels=False
        )
        bc = models.BotConfig.objects.create(
            puzzles_page="https://hunt.example.com/puzzles", enable_scraping=False
        )
        self.assertIsNone(tasks.auto_create_new_puzzles(dry_run=True, manual=False))

        bc.enable_scraping = True
        bc.save()
        r_old = models.Round.objects.create(name="Existing", link="/r/old")
        p_old = models.Puzzle.objects.create(
            name="Old", link="/p/old", status=models.Puzzle.LOCKED_STATUS
        )
        models.RoundPuzzle.objects.create(round=r_old, puzzle=p_old)
        scraped = scraper_types.Hunt(
            rounds=[
                scraper_types.Round(name="Existing", link="/r/old"),
                scraper_types.Round(name="Fresh", link="/r/new"),
            ],
            puzzles=[
                scraper_types.Puzzle(
                    name="Renamed",
                    link="https://hunt.example.com/p/old",
                    round_names=["Existing"],
                    is_solved=True,
                    is_locked=False,
                    answer="ANS",
                ),
                scraper_types.Puzzle(
                    name="Fresh P", link="/p/new", round_names=["Fresh"]
                ),
            ],
        )
        with mock.patch(
            "services.tasks.scraper.fetch_site_data",
            new=mock.AsyncMock(return_value=scraped),
        ):
            dry = tasks.auto_create_new_puzzles(dry_run=True, manual=False)
        self.assertEqual(
            (
                len(dry["rounds_new"]),
                len(dry["puzzles_new"]),
                len(dry["puzzles_updated"]),
            ),
            (1, 1, 1),
        )
        self.assertFalse(models.Round.objects.filter(name="Fresh").exists())

        with (
            mock.patch(
                "services.tasks.scraper.fetch_site_data",
                new=mock.AsyncMock(return_value=scraped),
            ),
            mock.patch("services.tasks.create_puzzle.delay") as m_cp,
            mock.patch(
                "services.tasks.post_autodetected_solve_puzzle.delay"
            ) as m_solve,
        ):
            tasks.auto_create_new_puzzles(dry_run=False, manual=False)
        p_old.refresh_from_db()
        self.assertTrue(models.Round.objects.filter(name="Fresh").exists())
        self.assertEqual((p_old.name, p_old.answer), ("Renamed", "ANS"))
        m_solve.assert_called_once_with(p_old.slug)
        self.assertEqual(m_cp.call_count, 2)
