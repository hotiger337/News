import asyncio
import copy
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from test_flow import CFG, SBS

from newsbot.alert_match import same_headline
from newsbot.bot import translation_step
from newsbot.core import Item, Store, render
from newsbot.reports import activity, scorecard, source_report
from newsbot.telegram import Telegram


class Improvements(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg = copy.deepcopy(CFG)
        cfg["settings"]["collect_all"] = True
        self.s = Store(":memory:", cfg)
        self.addCleanup(self.s.db.close)
        self.foreign = dict(
            SBS, id="wire", publisher="Wire", lang="en", rule="dedicated"
        )
        self.news = dict(SBS, rule="dedicated")
        self.url = "https://example.org/news/test1"
        for src in (self.foreign, self.news):
            self.s.ingest(src, [], {}, now=1)
        with patch.dict(
            os.environ, TELEGRAM_OWNER_ID="42", TELEGRAM_BOT_TOKEN="fixture"
        ):
            self.bot = Telegram(self.s)
        self.bot.call = AsyncMock(return_value={"message_id": 7})

    def add(self, src, title, t, uid="a"):
        self.s.ingest(src, [Item(uid, title, t, [self.url])], {}, now=t)

    async def test_translation_race(self):
        self.add(self.foreign, "Funding announcement", 2)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def pause(*args):
            started.set()
            await finish.wait()
            return "자금 조달 발표"

        with patch("newsbot.bot.asyncio.to_thread", pause):
            translating = asyncio.create_task(translation_step(self.s))
            await started.wait()
            self.add(self.news, "자금 조달 발표", 3)
            finish.set()
            await translating
        self.assertEqual(self.s.item(1)["state"], "duplicate")
        self.assertEqual(self.s.item(2)["state"], "ready")
        self.assertIn("함께 보도 · Wire", render(self.s, self.s.item(2)))
        self.assertEqual(self.s.item(1)["related"], 2)
        self.assertIsNone(self.s.item(2)["related"])

    async def test_source_edit_and_hidden_rating(self):
        self.add(self.news, "자금 조달 발표", 2)
        with self.s.db:
            self.s.db.execute(
                "update items set state='sent',sent=5,channel='42',message='7' where id=1"
            )
        self.add(self.foreign, "Funding announcement", 3)
        q = {
            "id": "a",
            "from": {"id": 42},
            "data": "news:1:up",
            "message": {"chat": {"id": 42}, "message_id": 7},
        }
        await self.bot.update({"callback_query": q})
        await self.bot.edit_step()
        method = self.bot.call.await_args
        self.assertEqual(method.args, ("editMessageText",))
        self.assertIn("함께 보도 · Wire", method.kwargs["text"])
        self.assertEqual(method.kwargs["reply_markup"], {"inline_keyboard": []})
        self.assertIn("발송 1건 · 중복 1건", activity(self.s.db, 10)[0])
        self.assertIn("SBS", activity(self.s.db, 10)[1])
        self.assertIn("단독 0", source_report(self.s.db, 42, 10))
        await self.bot.update(
            {
                "message": {
                    "from": {"id": 42},
                    "chat": {"id": 42, "type": "private"},
                    "text": "/rate 1",
                }
            }
        )
        self.assertTrue(
            self.bot.call.await_args_list[-2].kwargs["reply_markup"]["inline_keyboard"]
        )
        q["data"] = "news:1:undo"
        await self.bot.update({"callback_query": q})
        self.assertIn("아직 비교 가능한 평가가 없습니다", scorecard(self.s.db, 42))

    def test_compare_without_lookahead(self):
        self.add(self.news, "CoreWeave 자금 조달", 2)
        self.s.vote(42, 1, "up")
        self.url += "2"
        self.add(self.news, "CRWV 회사채 발행 발표", 3, "b")
        snap = self.s.db.execute("select * from predictions where item=2").fetchone()
        self.assertNotEqual(snap["score"], snap["trial"])
        self.s.vote(42, 2, "down")
        self.assertIn("평가 2건", scorecard(self.s.db, 42))
        self.assertEqual(
            snap[:],
            self.s.db.execute("select * from predictions where item=2").fetchone()[:],
        )
        self.s.vote(42, 1, "undo")
        self.assertIn("평가 1건", scorecard(self.s.db, 42))

    def test_migrate_preexisting_blocked_story(self):
        self.add(self.foreign, "Funding announcement", 2)
        self.add(self.news, "자금 조달 발표", 3)
        with self.s.db:
            self.s.db.execute(
                "update items set state='translate',related=null where id=1"
            )
            self.s.db.execute("update items set state='duplicate',related=1 where id=2")
        self.s.recover_representatives(4)
        self.s.recover_representatives(4)
        self.assertEqual(self.s.item(1)["state"], "duplicate")
        self.assertEqual(self.s.item(2)["state"], "ready")

    def test_breaking_alert_keeps_priority_over_review(self):
        self.add(self.foreign, "Funding announcement", 2)
        self.add(dict(self.news, rule="none"), "자금 조달 발표", 3)
        self.s.recover_representatives(4)
        self.assertEqual(self.s.item(1)["state"], "translate")
        self.assertEqual(self.s.item(2)["state"], "duplicate")
        self.url += "2"
        self.add(dict(self.news, rule="none"), "반도체 투자 발표", 5, "b")
        self.add(self.foreign, "Chip investment announced", 6, "b")
        self.assertEqual(self.s.item(3)["state"], "duplicate")
        self.assertEqual(self.s.item(4)["state"], "translate")

    async def test_bbc_regular_article_translated_before_send(self):
        from newsbot.bot import translation_step

        src = dict(self.foreign, rule="none", publisher="BBC")
        self.add(src, "New chip factory opens", 2)
        self.assertEqual(self.s.item(1)["state"], "translate")
        await self.bot.send_step()
        self.bot.call.assert_not_awaited()
        with patch("newsbot.bot.translate", return_value="새 반도체 공장 문 열어"):
            await translation_step(self.s)
        await self.bot.send_step()
        self.bot.call.assert_not_awaited()
        self.assertEqual(self.s.item(1)["ko"], "새 반도체 공장 문 열어")
        self.assertEqual(self.s.item(1)["state"], "ready")

    async def test_reworded_breaking_alert_edits_the_delivered_message(self):
        other = dict(self.news, id="other", publisher="다른 매체")
        self.s.ingest(other, [], {}, now=1)
        self.add(self.news, "[속보] 한은, 기준금리 2.5%로 동결", 10)
        await self.bot.send_step()
        self.url += "-wire"
        self.add(other, "[속보] 한국은행이 기준금리를 2.50%로 동결했다", 11)
        await self.bot.send_step()
        await self.bot.edit_step()
        self.assertEqual([call.args[0] for call in self.bot.call.await_args_list],
                         ["sendMessage", "editMessageText"])
        self.assertEqual(self.s.item(2)["state"], "duplicate")
        self.assertEqual(self.s.item(2)["related"], 1)
        self.assertIn("함께 보도 · 다른 매체", self.bot.call.await_args.kwargs["text"])
        self.assertIn(self.url, self.bot.call.await_args.kwargs["text"])
        wire_url = self.url

        # A rate change, a different decision, and a correction are separate alerts.
        for idx, title in enumerate((
            "한은, 기준금리 2.75%로 동결", "한은, 기준금리 2.50%로 인상",
            "[정정] 한은, 기준금리 2.50%로 동결",
        ), 3):
            self.url += str(idx)
            self.add(other, title, 20 + idx, str(idx))
            await self.bot.send_step()
            self.assertEqual(self.s.item(idx)["state"], "sent")
        self.url = wire_url
        self.add(other, "[정정] 기준금리 2.75%로 인상", 30)
        await self.bot.send_step()
        self.assertIn("갱신 #1", self.bot.call.await_args.kwargs["text"])

    async def test_translated_copy_after_restart_and_later_event(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "news.db")
        self.s = Store(path, self.s.cfg)
        self.bot.store = self.s
        for src in (self.news, self.foreign):
            self.s.ingest(src, [], {}, now=1)
        self.add(self.news, "[속보] 국회, 재난 지원 특별법 통과", 10)
        await self.bot.send_step()
        self.s.db.close()
        self.s = Store(path, self.s.cfg)
        self.addCleanup(self.s.db.close)
        self.bot.store = self.s
        self.url += "-en"
        self.add(self.foreign, "(URGENT) Parliament passes disaster relief bill", 11)
        with patch("newsbot.bot.translate", return_value="국회, 재난지원 특별법 통과"):
            await translation_step(self.s)
        await self.bot.send_step()
        self.assertEqual(self.s.item(2)["state"], "duplicate")
        self.bot.call.assert_awaited_once()

        self.url += "-next"
        self.add(self.news, "[속보] 국회, 재난지원 특별법 통과", 86411, "next")
        await self.bot.send_step()
        self.assertEqual(self.s.item(3)["state"], "sent")

    def test_headline_roles_and_facts(self):
        self.assertTrue(same_headline(
            "[속보] 경찰, 공항 화재 원인 조사", "공항 화재 원인을 경찰이 조사했다"
        ))
        self.assertTrue(same_headline(
            "공항 활주로 운영 재개…여객편 운항 정상화",
            "[속보] 여객편 운항 정상화…공항 활주로 운영 재개",
        ))
        for first, second in (
            ("정부가 기업을 제재", "정부를 기업이 제재"),
            ("국회, 특별법 의결", "국회, 특별법 의결 검토"),
            ("공항 활주로 운영 재개", "공항 활주로 운영 재개 취소"),
            ("기준금리 0.5% 인상", "기준금리 0.5%p 인상"),
            ("기준금리 0.5% 인상", "기준금리 5% 인상"),
            ("주요 산업 생산 전망 +3%", "주요 산업 생산 전망 -3%"),
            ("해외 투자 규모 ₹300", "해외 투자 규모 ₽300"),
            ("정부, 긴급 지원 결정", "정부, 긴급 지원 결정?"),
        ):
            with self.subTest(first=first, second=second):
                self.assertFalse(same_headline(first, second))

    async def test_correction_can_return_to_an_earlier_headline(self):
        for i, decision in enumerate(("동결", "인상", "동결"), 1):
            self.add(self.news, f"[속보] 한국은행 기준금리 {decision}", i + 1)
            await self.bot.send_step()
            self.assertEqual(self.s.item(i)["state"], "sent")
        self.assertEqual(self.bot.call.await_count, 3)

    async def test_cosmetic_rss_edit_then_changed_amount(self):
        for title, excerpt in (
            ("[속보] 긴급 지원금 발표", "지원 규모는 10억 원."),
            ("[속보] 긴급 지원금 발표", "지원 규모는 ‘10억 원’."),
            ("[속보] 긴급 지원금 발표했다", "지원 규모는 12억 원."),
        ):
            item = Item("same-id", title, 10, [self.url], detail=excerpt)
            self.s.ingest(self.news, [item], {}, now=11)
            await self.bot.send_step()
        self.assertEqual(self.bot.call.await_count, 2)
        text = self.bot.call.await_args.kwargs["text"]
        self.assertIn("갱신 #1", text)
        self.assertIn("10억 원", text)
        self.assertIn("12억 원", text)
