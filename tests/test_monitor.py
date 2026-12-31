import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import monitor


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = text
        self.headers = {}

    def json(self):
        return self._json


class MonitorTests(unittest.TestCase):
    def test_parsers_and_empty_rejection(self):
        ytdlp_payload = json.dumps(
            {
                "entries": [
                    {"id": "7724719050181315860", "description": "Привіт <b>світ</b>"},
                    {"id": "not-digits", "description": "bad"},
                ]
            }
        )
        v1 = monitor.parse_ytdlp_json(ytdlp_payload)
        self.assertEqual(len(v1), 1)
        self.assertEqual(v1[0]["id"], "7724719050181315860")
        self.assertEqual(v1[0]["timestamp"], int("7724719050181315860") >> 32)
        with self.assertRaises(monitor.SourceError):
            monitor.parse_ytdlp_json(json.dumps({"entries": []}))

        embed_json = json.dumps(
            {
                "source": {
                    "data": {
                        "/embed/@tenderlybaemusic": {
                            "videoList": [
                                {
                                    "id": "7724719050181315860",
                                    "desc": "Тест embed",
                                    "authorUniqueId": "tenderlybaemusic",
                                },
                                {
                                    "id": "7724409528933960981",
                                    "desc": "Чужий автор",
                                    "authorUniqueId": "other_user",
                                },
                            ]
                        }
                    }
                }
            }
        )
        embed_html = (
            f'<html><script id="__FRONTITY_CONNECT_STATE__" type="application/json">'
            f"{embed_json}</script></html>"
        )
        v2 = monitor.parse_embed_html(embed_html)
        self.assertEqual([x["id"] for x in v2], ["7724719050181315860"])

        rss_xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Clip &amp; News &lt;1&gt;</title>
            <link>/@tenderlybaemusic/video/7724719050181315860</link>
            <guid>7724719050181315860</guid>
            <pubDate>Tue, 29 Dec 2026 13:35:18 +0000</pubDate>
          </item>
        </channel></rss>"""
        v3 = monitor.parse_rss_xml(rss_xml)
        self.assertEqual(len(v3), 1)
        self.assertEqual(v3[0]["desc"], "Clip & News <1>")
        with self.assertRaises(monitor.SourceError):
            monitor.parse_rss_xml(b"<rss><channel></channel></rss>")

    def test_first_run_initializes_without_old_video_spam(self):
        videos = [
            monitor.normalize_video("7724719050181315860", "Video A"),
            monitor.normalize_video("7724409528933960981", "Video B"),
        ]
        sources = [monitor.SourceSpec("yt-dlp", lambda: videos)]
        sent = []
        state = monitor.default_state()
        now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)

        changed = monitor.run_cycle(
            state, sources, lambda text, **kw: (sent.append((text, kw)), True)[1], now_utc=now, retry_delay=0
        )
        self.assertTrue(changed)
        self.assertTrue(state["initialized"])
        self.assertEqual(state["high_watermark_id"], "7724719050181315860")
        self.assertEqual(len(sent), 1)
        self.assertIn("запущено", sent[0][0])

    def test_empty_run_does_not_mark_state_changed(self):
        videos = [monitor.normalize_video("7724719050181315860", "Video A")]
        sources = [monitor.SourceSpec("yt-dlp", lambda: videos)]
        sent = []
        state = monitor.default_state()
        now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)  # 12:00 Kyiv

        monitor.run_cycle(
            state, sources, lambda text, **kw: (sent.append((text, kw)), True)[1], now_utc=now, retry_delay=0
        )
        sent.clear()
        changed = monitor.run_cycle(
            state,
            sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=now + timedelta(minutes=10),
            retry_delay=0,
        )
        self.assertFalse(changed)
        self.assertEqual(sent, [])

    def test_pinned_and_deleted_videos_and_source_switch_no_duplicates(self):
        # Спочатку джерело №1 повертає 2 найсвіжіші ролики
        initial = [
            monitor.normalize_video("7724719050181315860", "Latest"),
            monitor.normalize_video("7724409528933960981", "Prev"),
        ]
        state = monitor.default_state()
        now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: initial)],
            lambda text, **kw: True,
            now_utc=now,
            retry_delay=0,
        )

        # Потім найновіший ролик видалили, перемкнулися на джерело з 3 закріпленими/старішими роликами
        after_switch = [
            monitor.normalize_video("7468601856118525202", "Pinned 2025"),
            monitor.normalize_video("7724409528933960981", "Prev"),
            monitor.normalize_video("7720382581249740053", "Older revealed"),
            monitor.normalize_video("7719487726021594389", "Even older"),
        ]
        sent = []
        changed = monitor.run_cycle(
            state,
            [
                monitor.SourceSpec("yt-dlp", lambda: (_ for _ in ()).throw(monitor.SourceError("HTTP 403"))),
                monitor.SourceSpec("ProxiTok RSS", lambda: after_switch),
            ],
            lambda text, **kw: (sent.append(text), True)[1],
            now_utc=now + timedelta(minutes=10),
            retry_delay=0,
        )
        # state оновився (бо зафіксовано перехід на запасне джерело), але нових відео-сповіщень НУЛЬ
        self.assertTrue(changed)
        self.assertEqual(sent, [])

        # А ось справді новий ролик приходить одразу й лише один раз
        brand_new = [
            monitor.normalize_video("7725999999999999999", "Brand <new> & fresh!"),
            *after_switch,
        ]
        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: brand_new)],
            lambda text, **kw: (sent.append(text), True)[1],
            now_utc=now + timedelta(minutes=20),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("https://www.tiktok.com/@Tenderlybaemusic/video/7725999999999999999", sent[0])
        self.assertIn("&lt;new&gt; &amp; fresh!", sent[0])
        self.assertIsNone(state["primary_down_since"])

    def test_partial_telegram_failure_does_not_lose_video(self):
        state = monitor.default_state()
        now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: [monitor.normalize_video("7724000000000000000", "Base")])],
            lambda text, **kw: True,
            now_utc=now,
            retry_delay=0,
        )

        new_pair = [
            monitor.normalize_video("7724500000000000000", "New 1"),
            monitor.normalize_video("7724600000000000000", "New 2"),
        ]
        attempts = []

        def flaky_notify(text, **kw):
            attempts.append(text)
            return len(attempts) == 1  # перше відео пройшло, друге тимчасово впало

        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: new_pair)],
            flaky_notify,
            now_utc=now + timedelta(minutes=10),
            retry_delay=0,
        )
        self.assertEqual(state["high_watermark_id"], "7724500000000000000")

        resent = []
        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: new_pair)],
            lambda text, **kw: (resent.append(text), True)[1],
            now_utc=now + timedelta(minutes=20),
            retry_delay=0,
        )
        self.assertEqual(len(resent), 1)
        self.assertIn("7724600000000000000", resent[0])

    def test_fallback_retry_and_12h_degradation_silent_alert(self):
        calls = {"primary": 0}

        def failing_primary():
            calls["primary"] += 1
            raise monitor.SourceError("таймаут")

        fallback_videos = [monitor.normalize_video("7724719050181315860", "OK")]
        sources = [
            monitor.SourceSpec("yt-dlp", failing_primary),
            monitor.SourceSpec("TikTok Embed", lambda: fallback_videos),
        ]
        state = monitor.default_state()
        state["initialized"] = True
        state["seen_ids"] = ["7724719050181315860"]
        state["high_watermark_id"] = "7724719050181315860"
        state["high_watermark_ts"] = int("7724719050181315860") >> 32

        sent = []
        t0 = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)  # 02:00 Kyiv, тож +13 год = 15:00 Kyiv (без пульсу)
        monitor.run_cycle(
            state, sources, lambda text, **kw: (sent.append((text, kw)), True)[1], now_utc=t0, retry_delay=0
        )
        self.assertEqual(calls["primary"], 2)  # 1 основна спроба + 1 повтор
        self.assertEqual(sent, [])  # тиша на початку деградації
        self.assertIsNotNone(state["primary_down_since"])

        # Через 11 годин ще тихо
        monitor.run_cycle(
            state,
            sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=11),
            retry_delay=0,
        )
        self.assertEqual(sent, [])

        # Через 12 год 5 хв — ОДНЕ тихе попередження
        monitor.run_cycle(
            state,
            sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=12, minutes=5),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][1].get("disable_notification"))
        self.assertIn("12 годин", sent[0][0])

        # Через 13 год — без дубля
        monitor.run_cycle(
            state,
            sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=13),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 1)

        # Основне відновилося — скидаємо статус
        monitor.run_cycle(
            state,
            [monitor.SourceSpec("yt-dlp", lambda: fallback_videos)],
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=13, minutes=10),
            retry_delay=0,
        )
        self.assertIsNone(state["primary_down_since"])
        self.assertFalse(state["degraded_notified"])

    def test_outage_alert_throttle_and_recovery(self):
        fail_sources = [
            monitor.SourceSpec("yt-dlp", lambda: (_ for _ in ()).throw(monitor.SourceError("таймаут"))),
            monitor.SourceSpec("TikTok Embed", lambda: (_ for _ in ()).throw(monitor.SourceError("HTTP 403"))),
        ]
        state = monitor.default_state()
        state["initialized"] = True
        state["seen_ids"] = ["7724719050181315860"]
        state["high_watermark_id"] = "7724719050181315860"
        state["high_watermark_ts"] = int("7724719050181315860") >> 32
        sent = []
        t0 = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)

        # 1-й і 2-й повні збої — мовчимо
        for step in (0, 10):
            monitor.run_cycle(
                state,
                fail_sources,
                lambda text, **kw: (sent.append((text, kw)), True)[1],
                now_utc=t0 + timedelta(minutes=step),
                retry_delay=0,
            )
        self.assertEqual(sent, [])

        # 3-й повний збій — ОДНА тривога
        monitor.run_cycle(
            state,
            fail_sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(minutes=20),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("Тривога", sent[0][0])
        self.assertIn("yt-dlp", sent[0][0])
        self.assertIn("TikTok Embed", sent[0][0])

        # 4-й збій через 30 хв — НЕ спамимо
        monitor.run_cycle(
            state,
            fail_sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(minutes=50),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 1)

        # Через 6+ годин — одне нагадування
        monitor.run_cycle(
            state,
            fail_sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=6, minutes=25),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 2)
        self.assertIn("Нагадування", sent[1][0])

        # Відновлення -> Відбій
        ok_videos = [monitor.normalize_video("7724719050181315860", "Back")]
        monitor.run_cycle(
            state,
            [
                monitor.SourceSpec("yt-dlp", lambda: (_ for _ in ()).throw(monitor.SourceError("HTTP 403"))),
                monitor.SourceSpec("TikTok Embed", lambda: ok_videos),
            ],
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=t0 + timedelta(hours=6, minutes=35),
            retry_delay=0,
        )
        self.assertEqual(len(sent), 3)
        self.assertIn("Відбій", sent[2][0])
        self.assertIn("TikTok Embed", sent[2][0])
        self.assertFalse(state["alert_active"])
        self.assertEqual(state["consecutive_failures"], 0)

    def test_daily_heartbeat_kyiv_time(self):
        videos = [monitor.normalize_video("7724719050181315860", "Stable")]
        sources = [monitor.SourceSpec("yt-dlp", lambda: videos)]
        state = monitor.default_state()
        state["initialized"] = True
        state["seen_ids"] = ["7724719050181315860"]
        state["high_watermark_id"] = "7724719050181315860"
        state["high_watermark_ts"] = int("7724719050181315860") >> 32
        state["daily_stats"] = {"fallback_switches": 2, "source_failures": 3, "failed_runs": 1}

        sent = []
        # 2026-12-31 17:55 UTC = 19:55 Kyiv -> ще зарано
        t_before = datetime(2026, 12, 31, 17, 55, tzinfo=timezone.utc)
        changed = monitor.run_cycle(
            state, sources, lambda text, **kw: (sent.append((text, kw)), True)[1], now_utc=t_before, retry_delay=0
        )
        self.assertFalse(changed)
        self.assertEqual(sent, [])

        # 2026-12-31 18:03 UTC = 20:03 Kyiv -> шлемо тихий пульс
        t_after = datetime(2026, 12, 31, 18, 3, tzinfo=timezone.utc)
        changed = monitor.run_cycle(
            state, sources, lambda text, **kw: (sent.append((text, kw)), True)[1], now_utc=t_after, retry_delay=0
        )
        self.assertTrue(changed)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][1].get("disable_notification"))
        self.assertIn("Щоденний пульс", sent[0][0])
        self.assertIn("перемикань — 2", sent[0][0])
        self.assertEqual(state["daily_stats"]["failed_runs"], 0)

        # Того ж дня о 21:03 Kyiv — без повтору
        changed = monitor.run_cycle(
            state,
            sources,
            lambda text, **kw: (sent.append((text, kw)), True)[1],
            now_utc=datetime(2026, 12, 31, 19, 3, tzinfo=timezone.utc),
            retry_delay=0,
        )
        self.assertFalse(changed)
        self.assertEqual(len(sent), 1)

    def test_telegram_retries_and_no_token_leak_in_logs(self):
        fake_token = "1234567890:SECRET_FAKE_TOKEN_FOR_TEST"
        logs = []
        with (
            mock.patch.object(monitor, "log", side_effect=logs.append),
            mock.patch.object(
                monitor.requests,
                "post",
                side_effect=[
                    FakeResponse(502, {"ok": False}),
                    FakeResponse(200, {"ok": True}),
                ],
            ),
        ):
            ok = monitor.send_telegram(
                "Тест",
                token=fake_token,
                chat_id="999999",
                retry_delay=0,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok)
        self.assertNotIn(fake_token, "\n".join(logs))

        logs.clear()
        with (
            mock.patch.object(monitor, "log", side_effect=logs.append),
            mock.patch.object(
                monitor.requests,
                "post",
                side_effect=monitor.requests.ConnectionError(
                    f"HTTPSConnectionPool failed for /bot{fake_token}/sendMessage"
                ),
            ),
        ):
            ok_err = monitor.send_telegram(
                "Тест",
                token=fake_token,
                chat_id="999999",
                max_attempts=2,
                retry_delay=0,
                sleep_fn=lambda _: None,
            )
        self.assertFalse(ok_err)
        self.assertNotIn(fake_token, "\n".join(logs))

    def test_state_roundtrip_contains_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            state = monitor.default_state()
            state["initialized"] = True
            state["seen_ids"] = ["7724719050181315860"]
            monitor.save_state(state, p)
            loaded = monitor.load_state(p)
            self.assertEqual(loaded["seen_ids"], ["7724719050181315860"])
            self.assertNotIn("BOT_TOKEN", p.read_text(encoding="utf-8"))
            self.assertNotIn("CHAT_ID", p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
