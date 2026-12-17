import json
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from browser_manager import resume_login
from config import EASTERN
from content_loader import Article, ContentError, DailyContent, load_week, parse_article, plain_document
from google_drive import DOC_MIME, FOLDER_MIME
from main import (
    RESET_AFTER_DELETION, WORKFLOWS, generate_plan, main, next_monday, placement_key, read_history,
    run_workflow, source_error,
)
from publishers.common import ArticleDraft, Placement, WorkflowError, confirms_time, matches_image_file


def run(value, **style):
    return {"textRun": {"content": value, "textStyle": style}}


def paragraph(*runs, style="NORMAL_TEXT", list_id=None, depth=0):
    formatting = {"namedStyleType": style}
    if list_id:
        formatting["bullet"] = {"listId": list_id, "nestingLevel": depth}
    return {"paragraph": {"paragraphStyle": formatting, "elements": list(runs)}}


def doc(*blocks, **values):
    return {"tabs": [{"documentTab": {"body": {"content": blocks}, **values}}]}


DAY = date(2026, 12, 14)
ARTICLE = doc(
    paragraph(run("Headline\n"), style="TITLE"),
    paragraph(run("Introduction & ", bold=True), run("more.\n", italic=True)),
    paragraph(run("Section\n"), style="HEADING_2"),
    paragraph(run("One\n"), list_id="list"),
    paragraph(run("Child\n", link={"url": "https://example.test/?x=1&y=2"}), list_id="list", depth=1),
    paragraph(run("Two\n"), list_id="list"),
    lists={"list": {"listProperties": {"nestingLevels": [{"glyphType": "DECIMAL"}, {"glyphSymbol": "●"}]}}},
)


class ContentTests(unittest.TestCase):
    def test_rich_article(self):
        article = parse_article(ARTICLE)
        self.assertEqual(article.title, "Headline")
        self.assertEqual(article.text, "Introduction & more.\nSection\nOne\nChild\nTwo")
        self.assertIn("<strong>Introduction &amp; </strong><em>more.</em>", article.html)
        self.assertIn("<h2>Section</h2>", article.html)
        self.assertIn('<ol type="1" start="1"><li>One<ul><li><a href="https://example.test/?x=1&amp;y=2">', article.html)
        self.assertNotIn("Headline", article.html)

    def test_reject_duplicate_title(self):
        with self.assertRaisesRegex(ContentError, "repeats"):
            parse_article(doc(paragraph(run("Title\n"), style="TITLE"), paragraph(run("Title\n"))))

    def test_godaddy_title_limit_only_affects_godaddy(self):
        placements = list(generate_plan(("godaddy", "medium", "substack-articles"), [DAY], ()))
        content = DailyContent(DAY, article=Article("x" * 65, "<p>Body</p>", "Body"))
        self.assertEqual(source_error(placements[0], content), "")
        content.article = Article("x" * 66, "<p>Body</p>", "Body")
        self.assertIn("66 characters", source_error(placements[0], content))
        self.assertEqual([source_error(item, content) for item in placements[1:]], ["", ""])

    def test_caption_and_note_line_breaks(self):
        source = doc(paragraph(run(" \n")), paragraph(run("One\n")), paragraph(run("\n")),
                     paragraph(run("Two \n")), paragraph(run("\n")))
        self.assertEqual(plain_document(source), "One\n\nTwo ")
        self.assertEqual(plain_document(source, preserve_links=True), " \nOne\n\nTwo \n")
        with self.assertRaisesRegex(ContentError, "hides a link"):
            plain_document(doc(paragraph(run("Read here\n", link={"url": "https://example.test"}))),
                           preserve_links=True)

    def test_missing_caption_and_duplicate_note_are_independent(self):
        stream = BytesIO()
        Image.new("RGB", (1080, 1350)).save(stream, "PNG")
        drive = Mock()
        drive.children.side_effect = [
            [{"name": DAY.isoformat(), "mimeType": FOLDER_MIME, "id": "folder"}],
            [{"name": "08_Article", "mimeType": DOC_MIME, "id": "article"},
             {"name": "09_Infographic", "mimeType": DOC_MIME, "id": "image"},
             {"name": "01_Text_Post_1", "mimeType": DOC_MIME, "id": "note1"},
             {"name": "02_Text_Post_2", "mimeType": DOC_MIME, "id": "note2"},
             {"name": "02_Text_Post_2", "mimeType": DOC_MIME, "id": "note2b"}],
        ]
        drive.document.side_effect = {"article": ARTICLE, "image": doc(), "note1": doc(paragraph(run("Note\n")))}.get
        drive.export_infographic.return_value = stream.getvalue()
        with tempfile.TemporaryDirectory() as folder:
            result = load_week(drive, [DAY], Path(folder), articles=True, captions=True, note_numbers=(1, 2))[DAY]
            self.assertEqual(result.infographic.read_bytes(), stream.getvalue())
            self.assertEqual(result.notes, {1: "Note"})
            self.assertTrue(result.article)
            placements = list(generate_plan(("godaddy", "medium", "substack-articles", "substack-notes"), [DAY], (1, 2)))
            problems = [source_error(item, result) for item in placements]
            self.assertIn("Missing", problems[0])
            self.assertIn("Missing", problems[1])
            self.assertEqual(problems[2:4], ["", ""])
            self.assertIn("Duplicate", problems[4])


    def test_go_daddy_jpeg_conversion_preserves_local_image_detail(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "infographic.png"
            image = Image.new("RGB", (256, 256), "white")
            ImageDraw.Draw(image).rectangle((64, 72, 106, 154), fill="#f5b84a")
            image.save(source)
            response = Mock(ok=True)
            page = Mock()
            page.request.get.return_value = response
            remote = ["https://img1.wsimg.com/isteam/ip/infographic.png"]
            encoded = BytesIO()
            image.save(encoded, "JPEG", quality=80)
            response.body.return_value = encoded.getvalue()
            self.assertFalse(matches_image_file(page, source, remote))
            self.assertTrue(matches_image_file(page, source, remote, allow_jpeg_conversion=True))

            # The edited region is small enough to pass a whole-image average check.
            ImageDraw.Draw(image).rectangle((68, 80, 83, 95), fill="black")
            encoded = BytesIO()
            image.save(encoded, "JPEG", quality=80)
            response.body.return_value = encoded.getvalue()
            self.assertFalse(matches_image_file(page, source, remote, allow_jpeg_conversion=True))


class ScheduleTests(unittest.TestCase):
    def test_week_and_dst(self):
        from datetime import timedelta

        self.assertEqual(next_monday(date(2026, 12, 13)), DAY)
        self.assertEqual(next_monday(DAY), date(2026, 12, 21))
        days = [date(2026, 10, 26) + timedelta(days=offset) for offset in range(7)]
        result = list(generate_plan(("godaddy", "medium", "substack-articles", "substack-notes"), days, range(1, 6)))
        self.assertEqual(len(result), 56)
        self.assertEqual([item.when.hour for item in result[21:26]], [9, 11, 13, 15, 17])
        self.assertEqual(result[0].when.utcoffset(), timedelta(hours=-4))
        self.assertEqual(result[6].when.utcoffset(), timedelta(hours=-5))

    def test_platform_schedule_confirmation(self):
        when = datetime(2027, 1, 2, 13, tzinfo=EASTERN)
        self.assertTrue(confirms_time("Schedule for Jan 2, 1:00 PM", when))
        self.assertTrue(confirms_time("1/2/2027, 1:00 PM EST", when))
        for wrong in ("Jan 2, 1:00 AM", "Jan 21, 1:00 PM", "Jan 2, 2026 at 1:00 PM",
                      "1/2/26, 1:00 PM", "Jan 2, 1:30 PM", "Jan 2"):
            with self.subTest(wrong=wrong):
                self.assertFalse(confirms_time(wrong, when))

    def test_history_survives_validate_and_test_runs(self):
        with tempfile.TemporaryDirectory() as path:
            file = Path(path) / "log.jsonl"
            file.write_text(
                '{"key":"a","status":"scheduled"}\n{"key":"a","status":"validated"}\n{"key":"a","status":"tested"}\n',
                encoding="utf-8",
            )
            with patch("main.RUN_LOG", file):
                self.assertEqual(read_history(), {"a": "scheduled"})

    def test_deletion_reset_clears_only_the_matching_history_until_rescheduled(self):
        rows = [
            {"key": "a", "status": "scheduled"},
            {"key": "b", "status": "scheduled"},
            {"key": "a", "status": "uncertain"},
            {"key": "a", "status": RESET_AFTER_DELETION},
        ]
        with tempfile.TemporaryDirectory() as path, patch("main.RUN_LOG", file := Path(path) / "log.jsonl"):
            file.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            self.assertEqual(read_history(), {"b": "scheduled"})
            with file.open("a", encoding="utf-8") as log:
                log.write('{"key":"a","status":"submitted"}\n')
            self.assertEqual(read_history(), {"a": "submitted", "b": "scheduled"})

    def test_uncertain_submit_is_checked_without_retry(self):
        placement = Placement("medium", datetime(2099, 1, 1, 12, tzinfo=EASTERN))
        content = DailyContent(placement.date, article=Article("Headline", "<p>Body</p>", "Body"))
        publisher = Mock(screenshot_region=None, step="submit", page=Mock(url="https://medium.com/new-story"),
                         existing=Mock(side_effect=[None, None]))
        publisher.page.is_closed.return_value = False

        def fail_after_click(_, callback):
            callback()
            raise WorkflowError("The dashboard did not load.")

        publisher.submit.side_effect = fail_after_click
        with tempfile.TemporaryDirectory() as path, patch("main.RUN_LOG", Path(path) / "log.jsonl"), patch(
            "main.resume_login", return_value=None
        ):
            history = {}
            result = list(run_workflow(publisher, [placement], {placement.date: content}, "live", history))
            self.assertEqual(result[0]["status"], "uncertain")
            self.assertEqual(publisher.submit.call_count, 1)
            self.assertEqual(publisher.existing.call_count, 2)
            self.assertEqual(set(read_history().values()), {"uncertain"})

    def test_test_mode_never_calls_submit(self):
        placement = Placement("medium", datetime(2099, 1, 1, 12, tzinfo=EASTERN))
        content = DailyContent(placement.date, article=Article("Headline", "<p>Body</p>", "Body"))
        for draft in (None, ArticleDraft("https://medium.com/p/example/edit")):
            with self.subTest(draft=draft):
                publisher = Mock(existing=Mock(return_value=draft), finish_test=Mock(return_value="Draft preserved"))
                with tempfile.TemporaryDirectory() as path, patch("main.RUN_LOG", Path(path) / "log.jsonl"), patch(
                    "main.resume_login", return_value=None
                ):
                    result = list(run_workflow(publisher, [placement], {placement.date: content}, "test", {}))
                self.assertEqual(result[0]["status"], "tested")
                if draft:
                    publisher.prepare.assert_called_once_with(placement, content, draft=draft)
                else:
                    publisher.prepare.assert_called_once_with(placement, content)
                publisher.submit.assert_not_called()

    def test_substack_retries_only_a_confirmed_pending_draft(self):
        placement = Placement("substack-articles", datetime(2099, 1, 1, 12, tzinfo=EASTERN))
        content = DailyContent(placement.date, article=Article("Headline", "<p>Body</p>", "Body"))
        draft = ArticleDraft("https://example.substack.com/publish/post/123")
        for previous, confirmed, expected in (
            ("uncertain", False, "uncertain"),
            ("uncertain", True, "scheduled"),
            ("scheduled", True, "uncertain"),
        ):
            with self.subTest(previous=previous, confirmed=confirmed):
                publisher = Mock(existing=Mock(side_effect=[draft, "verified"]), step="check drafts")
                publisher.can_retry_draft.return_value = confirmed
                publisher.submit.side_effect = lambda _, before_click: before_click()
                history = {placement_key(placement, content): previous}
                with tempfile.TemporaryDirectory() as path, patch("main.RUN_LOG", Path(path) / "log.jsonl"), patch(
                    "main.resume_login", return_value=None
                ):
                    result = list(run_workflow(publisher, [placement], {placement.date: content}, "live", history))
                self.assertEqual(result[0]["status"], expected)
                if expected == "scheduled":
                    publisher.prepare.assert_called_once_with(placement, content, draft=draft)
                else:
                    publisher.submit.assert_not_called()

    def test_godaddy_browser_warning_skips_without_retrying_sign_in(self):
        placement = Placement("godaddy", datetime(2099, 1, 1, 12, tzinfo=EASTERN))
        content = DailyContent(placement.date, article=Article("Headline", "<p>Body</p>", "Body"))
        page = Mock(url="https://sso.godaddy.com/")
        page.is_closed.return_value = False
        page.get_by_text.return_value.filter.return_value.count.return_value = 1
        publisher = Mock(page=page)
        with tempfile.TemporaryDirectory() as path, patch("main.RUN_LOG", Path(path) / "log.jsonl"), patch(
            "builtins.input"
        ) as read_input:
            result = list(run_workflow(publisher, [placement], {placement.date: content}, "live", {}))
        self.assertEqual(result[0]["status"], "skipped")
        self.assertIn("Your browser is a bit unusual", result[0]["error"])
        read_input.assert_not_called()
        publisher.existing.assert_not_called()

    def test_missing_godaddy_blog_tab_preserves_the_other_workflows(self):
        day = date(2099, 1, 1)
        content = DailyContent(
            day, article=Article("Headline", "<p>Body</p>", "Body"),
            notes={number: "Note text" for number in range(1, 6)},
        )
        medium = Mock(url="https://medium.com/new-story")
        medium.is_closed.return_value = False
        substack = Mock(url="https://substack.com/home")
        substack.is_closed.return_value = False
        substack.get_by_role.return_value.is_visible.return_value = False
        pages = {"medium": medium, "substack": substack}
        publishers = {
            key: Mock(page=pages.get(workflow.site), existing=Mock(return_value=None),
                      finish_test=Mock(return_value=""))
            for key, workflow in WORKFLOWS.items()
        }
        workflows = {
            key: replace(workflow, publisher=Mock(return_value=publishers[key]))
            for key, workflow in WORKFLOWS.items()
        }
        with tempfile.TemporaryDirectory() as path:
            log = Path(path) / "log.jsonl"
            with (
                patch.dict("main.WORKFLOWS", workflows),
                patch("main.RUN_LOG", log),
                patch("main.Drive"),
                patch("main.load_week", return_value={day: content}),
                patch("main.GENERATED_CONTENT_FOLDER_ID", "test-folder"),
                patch("main.GODADDY_URL", "https://blog.marketing.godaddy.com/blog/test/posts"),
                patch("main.browser", return_value=nullcontext(pages)),
                patch("main.run_lock", return_value=nullcontext()),
                patch("builtins.input") as read_input,
                patch("builtins.print"),
            ):
                self.assertEqual(main(["--mode", "test", "--date", day.isoformat()]), 1)
            statuses = [json.loads(line)["status"] for line in log.read_text(encoding="utf-8").splitlines()]

        self.assertEqual(statuses, ["skipped"] + ["tested"] * 7)
        read_input.assert_not_called()
        workflows["godaddy"].publisher.assert_not_called()
        publishers["godaddy"].prepare.assert_not_called()
        for publisher in publishers.values():
            publisher.submit.assert_not_called()

    def test_pressing_enter_after_a_site_tab_closes_returns_a_sign_in_error(self):
        page = Mock(url="https://medium.com/signin")
        page.is_closed.side_effect = [False, True]
        with patch("builtins.input", return_value=""):
            self.assertIn("tab closed", resume_login(page, "medium"))

    def test_godaddy_sign_in_redirect_never_prompts_for_login(self):
        page = Mock(url="https://sso.godaddy.com/")
        page.is_closed.return_value = False
        page.get_by_text.return_value.filter.return_value.count.return_value = 0
        with patch("builtins.input") as read_input:
            self.assertIn("leave the configured Blog", resume_login(page, "godaddy"))
        read_input.assert_not_called()


if __name__ == "__main__":
    unittest.main()
