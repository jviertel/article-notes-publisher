import os
import re
import unittest
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from browser_manager import browser
from clipboard_utils import paste, paste_image
from config import EASTERN, GODADDY_URL, MEDIUM_ACCOUNT_NAME, SUBSTACK_AUTHOR, SUBSTACK_SUBTITLE, SUBSTACK_TAGS
from content_loader import Article, DailyContent
from main import run_workflow
from publishers.common import (
    ArticleDraft, ExistingDraft, Placement, WorkflowError, list_match, loaded_image, select_calendar,
    set_schedule_fields, verify_body, verify_note,
)
from publishers.godaddy import GoDaddy
from publishers.medium import Medium
from publishers.substack_articles import SubstackArticles
from publishers.substack_notes import SubstackNotes


@unittest.skipUnless(os.getenv("BTG_TEST_CHROME"), "Set BTG_TEST_CHROME=1 to run the Chrome checks.")
class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch(channel="chrome")
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context(permissions=["clipboard-write"], timezone_id=EASTERN.key)
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()

    def show(self, html):
        self.page.route("http://localhost/**", lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=html,
        ))
        self.page.goto("http://localhost/")

    def test_rich_clipboard_preserves_structure(self):
        self.show('<main contenteditable="true"></main>')
        editor = self.page.locator("main")
        html = ('<p>Introduction</p><h2>Heading</h2><p><strong>Bold</strong> and <em>italic</em> '
                '<a href="https://example.test/">link</a>.</p><ul><li>Item</li></ul>')
        article = Article("Title", html, "Introduction\nHeading\nBold and italic link.\nItem")
        paste(self.page, editor, article.text, html=article.html)
        verify_body(editor, article)
        with self.assertRaisesRegex(WorkflowError, "preserve"):
            editor.evaluate("el => el.querySelector('a').replaceWith('link')")
            verify_body(editor, article)

    def test_note_and_image_clipboard(self):
        self.show('<main contenteditable="true"></main>')
        editor = self.page.locator("main")
        body = "First line\n\nhttps://example.test/\nLast line"
        paste(self.page, editor, body)
        verify_note(editor, body)
        with TemporaryDirectory() as root:
            path = Path(root) / "infographic.png"
            Image.new("RGB", (8, 10)).save(path, "PNG")
            paste_image(self.page, path)
            uploaded = loaded_image(editor.locator("img"))
            self.assertEqual(uploaded.evaluate("img => [img.naturalWidth, img.naturalHeight]"), [8, 10])

    def test_medium_recognizes_its_writing_starter_screen_as_empty_drafts(self):
        def stories(route):
            if "tab=posts-scheduled" in route.request.url:
                listing = '<button>Currently Table view</button><p>You have no scheduled stories.</p>'
            else:
                listing = ('<h2>Write, grow, and reach readers on Medium</h2>'
                           '<a href="/new-story">Or just start writing!</a>')
            route.fulfill(content_type="text/html", body=(
                f'<h1>Stories</h1><img width="20" height="20" alt="{MEDIUM_ACCOUNT_NAME}">{listing}'
            ))

        self.page.route("https://medium.com/me/stories**", stories)
        when = datetime(2027, 1, 2, 12, tzinfo=EASTERN)
        content = DailyContent(when.date(), article=Article("Title", "<p>Body</p>", "Body"))
        self.assertIsNone(Medium(self.page).existing(Placement("medium", when), content))

    def test_medium_drops_the_file_on_the_first_body_line(self):
        html = '''
            <main contenteditable="true" ondragover="event.preventDefault()" ondrop="showImage(event)">
                <h1>Title</h1><p><br></p>
            </main>
            <script>
                function showImage(event) {
                    event.preventDefault();
                    const file = event.dataTransfer.files[0];
                    if (event.isTrusted && event.target.closest('p') && file?.name === 'infographic.png') {
                        const preview = URL.createObjectURL(file);
                        document.querySelector('main p').outerHTML = `<figure><img src="${preview}"></figure>`;
                        setTimeout(() => {
                            document.querySelector('figure img').outerHTML = '<img src="/image.png">';
                            URL.revokeObjectURL(preview);
                        }, 800);
                    }
                }
            </script>
        '''
        with TemporaryDirectory() as root:
            asset = Path(root) / "infographic.png"
            Image.new("RGB", (8, 10)).save(asset)
            self.page.route("https://medium.com/image.png", lambda route: route.fulfill(path=asset))
            self.page.route("https://medium.com/new-story", lambda route: route.fulfill(
                content_type="text/html", body=html,
            ))
            self.page.goto("https://medium.com/new-story")
            image = Medium(self.page)._upload_infographic(self.page.locator("main"), asset)
            expect(image).to_have_attribute("src", "/image.png")

    def test_medium_saves_alt_text_in_its_unnamed_editable_overlay(self):
        self.show('''
            <main contenteditable="true">
                <figure><img id="photo" style="display:block;width:50px;height:50px"><figcaption></figcaption></figure>
            </main>
            <textarea aria-label="Other description">Preserve this</textarea>
            <button onclick="overlay.hidden = false">Alt text</button>
            <section id="overlay" hidden>
                <h2>Alternative text</h2>
                <p>Write a brief description of this image for readers with visual impairments</p>
                <div id="editor_22" role="textbox" contenteditable="true" style="min-height:24px"><br></div>
                <button onclick="photo.alt = editor_22.textContent; overlay.hidden = true">Save</button>
            </section>
        ''')
        image = self.page.locator("#photo")
        Medium(self.page)._set_alt_text(image, "A guide for choosing after-hours care.")
        expect(image).to_have_attribute("alt", "A guide for choosing after-hours care.")
        expect(self.page.locator("figcaption")).to_have_text("")
        expect(self.page.get_by_role("textbox", name="Other description")).to_have_value("Preserve this")

    def test_medium_reuses_an_image_from_its_legacy_resized_cdn(self):
        with TemporaryDirectory() as root:
            asset = Path(root) / "infographic.png"
            preview = Path(root) / "preview.png"
            Image.new("RGB", (20, 30), "black").save(asset)
            Image.new("RGB", (10, 15), "black").save(preview)
            url = "https://cdn-images-1.medium.com/max/800/1*fixture.png"
            self.page.route(url, lambda route: route.fulfill(path=preview, content_type="image/png"))
            self.show(f'<main contenteditable="true"><h1>Title</h1><figure><img src="{url}"></figure></main>')
            response = Mock(ok=True)
            response.body.return_value = asset.read_bytes()
            content = DailyContent(datetime(2027, 1, 2).date(),
                                   article=Article("Title", "<p>Body</p>", "Body"), infographic=asset)
            with patch.object(self.page.request, "get", return_value=response) as request:
                image, body_saved = Medium(self.page)._verify_draft(self.page.locator("main"), content)
                request.assert_called_once_with("https://miro.medium.com/v2/1*fixture.png",
                                                timeout=8000, max_redirects=0)
            expect(image).to_have_attribute("src", url)
            self.assertFalse(body_saved)

    def test_medium_checks_the_destination_stored_on_its_draft_link(self):
        self.show('''
            <main contenteditable="true">
                <h1>Title</h1><p><a class="markup--anchor markup--p-anchor"
                    data-href="https://example.test/newsletter">Newsletter</a></p>
            </main>
        ''')
        editor = self.page.locator("main")
        article = Article("Title", '<p><a href="https://example.test/newsletter">Newsletter</a></p>', "Newsletter")
        verify_body(editor, article, separate_title=True, medium_links=True)
        with self.assertRaisesRegex(WorkflowError, r"a\[href\]"):
            verify_body(editor, article, separate_title=True)
        for placeholder in ("", "#"):
            editor.locator("a").evaluate("(link, href) => link.setAttribute('href', href)", placeholder)
            verify_body(editor, article, separate_title=True, medium_links=True)
        editor.locator("a").evaluate("""link => link.href =
            'https://medium.com/r/?url=' + encodeURIComponent(link.dataset.href)""")
        verify_body(editor, article, separate_title=True, medium_links=True)
        editor.locator("a").evaluate("link => link.href = link.href.replace('medium.com', 'example.test')")
        with self.assertRaisesRegex(WorkflowError, "a different destination"):
            verify_body(editor, article, separate_title=True, medium_links=True)
        editor.locator("a").evaluate("link => link.setAttribute('href', 'https://example.test/different')")
        with self.assertRaisesRegex(WorkflowError, "a different destination"):
            verify_body(editor, article, separate_title=True, medium_links=True)
        editor.locator("a").evaluate("link => link.replaceWith(link.textContent)")
        with self.assertRaisesRegex(WorkflowError, "No anchor has the source link text"):
            verify_body(editor, article, separate_title=True, medium_links=True)

    def test_medium_reopens_a_saved_draft_when_the_preview_is_initially_blocked(self):
        url = "https://medium.com/p/example/edit"
        self.page.route(url, lambda route: route.fulfill(content_type="text/html", body='''
            <main contenteditable="true"><h1>Title</h1><img alt="Caption"><p>Body</p></main>
            <p>Saved</p>
            <button onclick="openPreview()">Publish</button>
            <h2 id="preview" hidden>Story preview</h2>
            <p id="blocked" hidden>Publishing will become available after you start writing.</p>
            <script>
                const reopened = sessionStorage.getItem('submit-preview');
                function openPreview() {
                    if (reopened) document.querySelector('#preview').hidden = false;
                    else {
                        sessionStorage.setItem('submit-preview', 'yes');
                        document.querySelector('#blocked').hidden = false;
                    }
                }
            </script>
        '''))
        self.page.goto(url)
        publisher = Medium(self.page)
        editor = self.page.locator("main")
        content = DailyContent(datetime(2027, 1, 2).date(),
                               article=Article("Title", "<p>Body</p>", "Body"), caption="Caption")
        with patch.object(publisher, "_verify_draft", return_value=(editor.locator("img"), True)) as verify:
            publisher._open_story_preview(editor, content)
            verify.assert_called_once_with(editor, content)
        expect(self.page.get_by_role("heading", name="Story preview")).to_be_visible()

    def test_medium_confirms_an_exact_topic_when_there_is_no_suggestion(self):
        self.show('''
            <main>
                <h2>Story preview</h2><h2>Topics</h2>
                <p id="chips"></p>
                <input id="topic" role="combobox" placeholder="Add a topic...">
                <div role="listbox" aria-label="Topic suggestions">
                    <button role="option" id="existing" hidden onclick="addTopic('Human Resources')">Human Resources (1,200)</button>
                </div>
            </main>
            <script>
                const field = document.querySelector('#topic');
                const option = document.querySelector('#existing');
                let typed = '';
                field.addEventListener('keyup', event => {
                    if (event.key === 'Enter') return;
                    typed = field.value;
                    option.hidden = typed !== 'Human Resources';
                });
                field.addEventListener('keydown', event => {
                    if (event.key === 'Enter' && option.hidden && typed === field.value) addTopic(typed);
                });
                function addTopic(name) {
                    const chip = document.createElement('span');
                    chip.textContent = name;
                    document.querySelector('#chips').append(chip);
                    field.value = '';
                    field.placeholder = 'Add more topics...';
                    option.hidden = true;
                }
            </script>
        ''')
        with patch("publishers.medium.MEDIUM_TOPICS", ("Employee Benefits", "Human Resources")):
            Medium(self.page)._set_topics()
        expect(self.page.locator("#chips span")).to_have_text(["Employee Benefits", "Human Resources"])

    def test_substack_article_selects_image_from_toolbar_menu(self):
        html = '''
            <main contenteditable="true"><p>Article body</p></main>
            <button aria-label="Insert image" onclick="document.querySelector('#menu').hidden = false">+</button>
            <div id="menu" role="menu" hidden>
                <button role="menuitem" onclick="document.querySelector('#file').click()"><span>Image</span></button>
                <button role="menuitem">Gallery</button>
            </div>
            <input id="file" type="file" hidden onchange="showImage()">
            <script>
                function showImage() {
                    document.querySelector('main').insertAdjacentHTML('beforeend', '<img src="/image.png">');
                }
            </script>
        '''
        with TemporaryDirectory() as root:
            asset = Path(root) / "infographic.png"
            Image.new("RGB", (8, 10)).save(asset)
            self.page.route("https://substack.com/image.png", lambda route: route.fulfill(path=asset))
            self.page.route("https://substack.com/publish/post", lambda route: route.fulfill(
                content_type="text/html", body=html,
            ))
            self.page.goto("https://substack.com/publish/post")
            image = SubstackArticles(self.page)._append_infographic(self.page.locator("main"), asset)
            expect(image).to_have_attribute("src", "/image.png")

    def test_substack_note_drafts_can_open_a_separate_dialog(self):
        value = "An existing Note with the same text"
        html = f'''
            <button>{SUBSTACK_AUTHOR}</button>
            <button onclick="document.querySelector('#menu').hidden = false">Create</button>
            <div id="menu" role="menu" hidden>
                <button role="menuitem" onclick="composer.showModal()">Note</button>
            </div>
            <dialog id="composer" aria-label="New note">
                <button onclick="composer.close(); drafts.showModal()">Drafts 1</button>
                <p role="textbox" aria-label="What's on your mind?" contenteditable="true">{value}</p>
            </dialog>
            <dialog id="drafts" aria-label="Drafts">
                <h2>Drafts</h2>
                <button>Create new</button>
                <button onclick="drafts.close(); composer.showModal()">{value}</button>
            </dialog>
        '''
        self.page.route("https://substack.com/**", lambda route: route.fulfill(
            content_type="text/html", body=html,
        ))
        when = datetime(2027, 1, 2, 9, tzinfo=EASTERN)
        item = Placement("substack-notes", when, number=1)
        publisher = SubstackNotes(self.page)
        with self.assertRaisesRegex(ExistingDraft, "An identical Note draft already exists"):
            publisher.existing(item, DailyContent(item.date, notes={1: value}))
        self.assertIsNone(publisher.existing(item, DailyContent(item.date, notes={1: "A different Note"})))

    def test_note_schedule_uses_the_calendar_icon_and_stops_before_submit(self):
        self.show('''
            <dialog id="composer" aria-label="New note" open>
                <button aria-label="Schedule note" onclick="calendar.showModal()">📅</button>
                <button id="submit" onclick="window.submitted = true">Post</button>
            </dialog>
            <dialog id="calendar" aria-label="Schedule note">
                <div role="grid" aria-label="Calendar, January 2027">
                    <div role="row">
                        <button role="gridcell" aria-label="Saturday, January 2" onclick="dayChosen = true">2</button>
                    </div>
                </div>
                <input type="time" oninput="updateSummary(this.value)">
                <p id="summary">Schedule for Friday, January 1 at 9:00 AM</p>
                <button onclick="calendar.close(); submit.textContent = 'Schedule'">Save</button>
            </dialog>
            <script>
                let dayChosen = false;
                function updateSummary(value) {
                    if (dayChosen && value === '13:00') {
                        summary.textContent = 'Schedule for Saturday, January 2 at 1:00 PM';
                    }
                }
            </script>
        ''')
        publisher = SubstackNotes(self.page)
        publisher.composer = self.page.get_by_role("dialog", name="New note")
        publisher._set_schedule(datetime(2027, 1, 2, 13, tzinfo=EASTERN))
        expect(publisher.composer.get_by_role("button", name="Schedule", exact=True)).to_be_enabled()
        self.assertIsNone(self.page.evaluate("window.submitted"))

    def test_draft_checks_allow_rehearsal_content_and_preserve_other_edits(self):
        self.show(f'''
            <section id="drafts"><div role="row"><a href="/p/example/edit">Title</a></div></section>
            <main id="editor_medium" contenteditable="true">
                <section class="section section--body section--first section--last">
                    <div class="section-divider"><hr class="section-divider"></div>
                    <div class="section-content"><h1>Article&nbsp;Title</h1><p>Tell your story…</p></div>
                </section>
                <span contenteditable="false" role="toolbar"><button>Add an image</button></span>
            </main>
            <input id="title" value="Title"><input id="subtitle" value="{SUBSTACK_SUBTITLE}">
            <main id="substack" contenteditable="true">
                <p>Article <strong>body</strong></p>
                <div class="subscription-widget-wrap-editor" data-component-name="SubscribeWidgetToDOM">
                    <div contenteditable="false"><button>Subscribe</button><p>Sign up for this publication.</p></div>
                </div>
            </main>
        ''')
        drafts = self.page.locator("#drafts")
        for role in ("row", "link"):
            match = list_match("Title", datetime(2027, 1, 2, 12, tzinfo=EASTERN), scheduled=False,
                               rows=drafts.get_by_role(role), empty=drafts.get_by_text("No drafts"))
            self.assertEqual(match, ArticleDraft("http://localhost/p/example/edit"), role)
        medium = self.page.locator("#editor_medium")
        when = datetime(2027, 1, 2, 12, tzinfo=EASTERN)
        medium_content = DailyContent(when.date(), article=Article("Article Title", "<p>Body</p>", "Body"))
        publisher = Medium(self.page)
        self.assertEqual(publisher._verify_draft(medium, medium_content), (None, False))
        medium.locator(".section-content").evaluate("node => node.append(document.createElement('hr'))")
        with self.assertRaisesRegex(ExistingDraft, "extra or unrecognized media"):
            publisher._verify_draft(medium, medium_content)
        medium.locator(".section-content hr").evaluate("node => node.remove()")
        medium.locator("p").evaluate("node => node.textContent = 'Body'")
        self.assertEqual(publisher._verify_draft(medium, medium_content), (None, True))
        medium.locator("p").evaluate("node => node.textContent = 'A manual edit'")
        with self.assertRaisesRegex(ExistingDraft, "body differs"):
            publisher._verify_draft(medium, medium_content)

        substack = self.page.locator("#substack")
        draft = (self.page.locator("#title"), self.page.locator("#subtitle"), substack)
        article = Article("Title", "<p>Article <strong>body</strong></p>", "Article body")
        content = DailyContent(datetime(2027, 1, 2).date(), article=article)
        articles = SubstackArticles(self.page)
        articles._verify_draft(*draft, content)
        substack.evaluate("node => node.insertAdjacentHTML('beforeend', '<div contenteditable=false>Manual widget</div>')")
        with self.assertRaisesRegex(ExistingDraft, "extra media"):
            articles._verify_draft(*draft, content)
        substack.locator("div[contenteditable=false]").last.evaluate("node => node.remove()")
        substack.locator("strong").evaluate("node => node.textContent = 'edited body'")
        with self.assertRaisesRegex(ExistingDraft, "body differs"):
            articles._verify_draft(*draft, content)

    def test_substack_recognizes_the_original_infographic_in_an_existing_draft(self):
        with TemporaryDirectory() as root:
            asset = Path(root) / "infographic.png"
            Image.new("RGB", (8, 10), "black").save(asset)
            url = "https://substackcdn.com/image/fetch/https%3A%2F%2Fsubstack-post-media.s3.amazonaws.com%2Fimage.png"
            self.page.route(url, lambda route: route.fulfill(path=asset, content_type="image/png"))
            self.show(f'<main><img src="{url}"></main>')
            response = Mock(ok=True)
            response.body.return_value = asset.read_bytes()
            publisher = SubstackArticles(self.page)
            with patch.object(self.page.request, "get", return_value=response) as request:
                self.assertTrue(publisher._matches_infographic(self.page.locator("img"), asset))
                request.assert_called_once_with("https://substack-post-media.s3.amazonaws.com/image.png",
                                                timeout=8000, max_redirects=0)
                Image.new("RGB", (8, 10), "white").save(asset)
                self.assertFalse(publisher._matches_infographic(self.page.locator("img"), asset))

    def test_substack_closes_the_tag_portal_before_setting_delivery_and_time(self):
        self.page.set_default_timeout(8000)
        choices = "".join(f'<button role="option" aria-selected="{str(index == 0).lower()}" '
                          f'onclick="choose(this)">{tag}</button>' for index, tag in enumerate(SUBSTACK_TAGS))
        self.show(f'''
            <button onclick="publish.hidden = false">Continue</button>
            <section role="dialog" aria-label="Publish" id="publish" hidden>
                <h2>Who can see your full post</h2>
                <label><input type="radio" name="audience">Everyone Anyone who visits</label>
                <label><input type="radio" name="comments">Everyone Anyone who can read this post</label>
                <button onclick="openTags()" aria-label="Select or create tags">Add tags</button>
                <div id="selected"></div>
                <label id="delivery"><input type="checkbox" checked>Send via email and the Substack app</label>
                <label><input type="checkbox" onchange="schedule.hidden = !this.checked">Schedule time to publish</label>
                <section id="schedule" hidden>
                    <input type="datetime-local"><p>Time zone: EST</p>
                </section>
                <button onclick="window.submitted = true">Publish in 1 day</button>
            </section>
            <div role="listbox" id="tagList" hidden>{choices}</div>
            <script>
                document.addEventListener('keydown', event => {{
                    if (event.key === 'Escape') publish.hidden = true;
                }});
                document.querySelector('#publish h2').addEventListener('click', () => {{
                    tagList.hidden = true;
                    delivery.hidden = false;
                    const preselected = tagList.querySelector('[aria-selected="true"]');
                    if (preselected) addChip(preselected.textContent);
                }});
                function openTags() {{
                    tagList.hidden = false;
                    delivery.hidden = true;
                }}
                function choose(option) {{
                    if (option.getAttribute('aria-selected') === 'true') {{
                        option.setAttribute('aria-selected', 'false');
                        return;
                    }}
                    addChip(option.textContent);
                    option.remove();
                }}
                function addChip(tag) {{
                    const chip = document.createElement('button');
                    chip.textContent = tag + ' ×';
                    selected.append(chip);
                }}
            </script>
        ''')
        publisher = SubstackArticles(self.page)
        when = datetime(2027, 1, 2, 12, tzinfo=EASTERN)
        publisher._settings(Placement("substack-articles", when))
        expect(publisher.settings.get_by_role("button", name=re.compile(r" ×$"))).to_have_count(len(SUBSTACK_TAGS))
        expect(self.page.locator('#delivery input')).not_to_be_checked()
        expect(self.page.locator('#schedule input')).to_have_value("2027-01-02T12:00")
        self.assertIsNone(self.page.evaluate("window.submitted"))

    def test_substack_schedule_waits_for_acknowledgement_after_subscribe_prompt(self):
        self.show('''
            <a href="/publish/posts/drafts">Drafts</a>
            <section id="settings">
                <label><input type="checkbox">Send via email and the Substack app</label>
                <label><input type="checkbox" checked>Schedule time to publish</label>
                <button onclick="submitSchedule()">Publish in 1 day</button>
            </section>
            <dialog id="subscribe">
                <h2>Add subscribe buttons to your post</h2>
                <button onclick="subscribe.close()">Add subscribe buttons</button>
            </dialog>
            <p id="status" hidden>Your post is scheduled</p>
            <script>
                let submits = 0;
                function submitSchedule() {
                    if (++submits === 1) subscribe.showModal();
                    else setTimeout(() => document.getElementById('status').hidden = false, 350);
                }
            </script>
        ''')
        publisher = SubstackArticles(self.page)
        publisher.settings = self.page.locator("#settings")
        placement = Placement("substack-articles", datetime(2099, 1, 2, 12, tzinfo=EASTERN))
        log_submit = Mock()
        with patch.object(publisher, "_settings") as restore_settings:
            publisher.submit(placement, log_submit)
        restore_settings.assert_called_once_with(placement)
        self.assertEqual(log_submit.call_count, 2)
        self.assertTrue(self.page.locator("#status").is_visible())

    def test_publisher_attaches_to_chrome_and_preserves_existing_tabs(self):
        with TemporaryDirectory() as root:
            data_dir = Path(root) / "Google" / "Chrome" / "User Data"
            personal = self.playwright.chromium.launch_persistent_context(
                str(data_dir), channel="chrome", args=["--remote-debugging-port=0"],
                timezone_id=EASTERN.key,
            )
            try:
                personal.route("http://localhost/**", lambda route: route.fulfill(
                    status=200, content_type="text/html", body='<main contenteditable="true"></main>',
                ))
                existing = personal.pages[0]
                existing.goto("http://localhost/regular-tab")
                existing.evaluate("document.cookie = 'session=already-signed-in; path=/'")
                personal.route(
                    "https://blog.marketing.godaddy.com/**",
                    lambda route: route.fulfill(content_type="text/html", body="<main>Signed-in Blog</main>"),
                )
                godaddy = personal.new_page()
                godaddy.goto(GODADDY_URL)
                godaddy.evaluate("window.manuallyOpened = true")
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": root}),
                    patch.dict("browser_manager.START_URLS", {"medium": "http://localhost/publisher-tab"}),
                    patch("browser_manager.sync_playwright", return_value=nullcontext(self.playwright)),
                    patch("builtins.input"),
                ):
                    with browser(("godaddy", "medium", "medium"), mode="existing") as pages:
                        publisher_tab = pages["medium"]
                        self.assertEqual(len(personal.pages), 3)
                        self.assertTrue(pages["godaddy"].evaluate("window.manuallyOpened"))
                        self.assertEqual(publisher_tab.evaluate("document.cookie"), "session=already-signed-in")
                        self.assertEqual(
                            publisher_tab.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone"), EASTERN.key,
                        )
                        editor = publisher_tab.locator("main")
                        paste(publisher_tab, editor, "Formatted", html="<p><strong>Formatted</strong></p>")
                        expect(editor.locator("strong")).to_have_text("Formatted")
                self.assertEqual(personal.pages, [existing, godaddy])
                self.assertTrue(godaddy.evaluate("window.manuallyOpened"))
                self.assertEqual(existing.url, "http://localhost/regular-tab")
                self.assertEqual(
                    existing.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone"), EASTERN.key,
                )
                self.assertEqual(existing.evaluate("document.cookie"), "session=already-signed-in")
            finally:
                personal.close()

    def test_schedule_fields_require_exact_future_value(self):
        self.show('<main><input type="date"><input type="time"></main>')
        when = datetime(2027, 1, 2, 13, tzinfo=EASTERN)
        set_schedule_fields(self.page.locator("main"), when)
        expect(self.page.locator('[type="date"]')).to_have_value("2027-01-02")
        expect(self.page.locator('[type="time"]')).to_have_value("13:00")
        self.assertEqual(self.page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone"), EASTERN.key)

    def test_note_calendar_can_cross_year(self):
        self.show('''
            <main>
                <button onclick="chooseMonth(0)">Previous month</button>
                <button onclick="chooseMonth(1)">Next month</button>
                <div role="grid" aria-label="Calendar, December 2026" style="min-height: 20px"></div>
                <output></output>
            </main>
            <script>
                const grid = document.querySelector("[role=grid]");
                function chooseMonth(next) {
                    grid.setAttribute("aria-label", "Calendar, " + (next ? "January 2027" : "December 2026"));
                    grid.innerHTML = next ? '<button aria-label="Saturday, January 2, 2027">2</button>' : '';
                    if (next) grid.firstChild.addEventListener("click", () => {
                        document.querySelector("output").textContent = "selected";
                    });
                }
            </script>
        ''')
        select_calendar(self.page.locator("main"), datetime(2027, 1, 2, 13, tzinfo=EASTERN))
        expect(self.page.locator("output")).to_have_text("selected")

    def test_godaddy_rehearsal_stops_at_a_verified_schedule(self):
        fixture = '''
            <style>
                #body { display: grid; grid-template-columns: 160px 120px; padding-right: 100px; }
                #body > p, #body > h2 { grid-column: 1; margin: 4px 0; }
                #body > figure { grid-column: 1; grid-row: 1 / span 3; margin: 0; }
            </style>
            <main><button onclick="editor.showModal()">Start from Scratch</button></main>
            <dialog id="editor">
                <button onclick="leave.showModal()">Close</button>
                <textarea placeholder="Type Your Title Here"></textarea>
                <div id="body" contenteditable="true"></div>
                <button id="add" onclick="library.showModal()">Add</button>
                <div id="featured" hidden><button>Change</button></div>
                <label><input type="checkbox">Articles</label>
                <label><input type="checkbox">Newsletter</label>
                <input type="text" placeholder="Category name"><button disabled>Add</button>
                <label><input type="radio" name="mode" id="radio-now" checked>Publish Now</label>
                <label><input type="radio" name="mode" id="radio-schedule">Schedule</label>
                <input type="date">
                <input type="time">
                <p>Timezone: America/New_York</p>
                <button id="schedule" onclick="window.submitted = true">Schedule</button>
                <aside id="image-settings" hidden>
                    <h2>Edit image</h2>
                    <button onclick="picture.style.gridColumn = '2'">right</button>
                    <label>Caption <textarea id="caption"></textarea></label>
                    <textarea id="description" placeholder="For SEO and accessibility"></textarea>
                    <button onclick="finishImage()">Done</button>
                </aside>
            </dialog>
            <dialog id="library">
                <h2>Select an image</h2>
                <input id="im-search-input" placeholder="Search">
                <input hidden id="other-file" type="file" onchange="window.wrongPicker = true">
                <ul><li>
                    <input id="file" type="file" onchange="selected.hidden = insert.hidden = false">
                    <h3>Add images</h3>
                </li></ul>
                <p id="selected" hidden>1 image selected</p>
                <button id="insert-selected-media" hidden onclick="attach()">Insert</button>
            </dialog>
            <dialog id="leave">
                <h2>Are you sure you want to leave?</h2>
                <button onclick="leave.close(); editor.close()">Exit</button>
            </dialog>
            <script>
                const get = id => document.getElementById(id);
                const editor = get('editor'), library = get('library'), leave = get('leave');
                const selected = get('selected'), insert = get('insert-selected-media');
                const body = get('body'), caption = get('caption'), description = get('description');
                let picture;
                function attach() {
                    picture = document.createElement('figure');
                    picture.innerHTML = '<img src="/infographic.png"><figcaption></figcaption>';
                    body.prepend(picture);
                    get('add').hidden = true;
                    get('featured').hidden = false;
                    get('featured').style.backgroundImage = 'url("/infographic.png?size=thumbnail")';
                    get('image-settings').hidden = false;
                    library.close();
                }
                function finishImage() {
                    picture.querySelector('img').alt = description.value;
                    picture.querySelector('figcaption').textContent = caption.value;
                    get('image-settings').hidden = true;
                }
            </script>
        '''
        with TemporaryDirectory() as root:
            asset = Path(root) / "infographic.png"
            Image.new("RGB", (15, 20)).save(asset, "PNG")
            self.page.route(
                "https://blog.marketing.godaddy.com/**",
                lambda route: route.fulfill(path=asset, content_type="image/png")
                if "/infographic.png" in route.request.url
                else route.fulfill(content_type="text/html", body=fixture),
            )
            when = datetime(2026, 12, 15, 12, tzinfo=EASTERN)
            item = Placement("godaddy", when)
            article = Article("Rehearsal", "<p>Lead</p><h2>Heading</h2><p><b>Example</b></p>", "Lead\nHeading\nExample")
            content = DailyContent(item.date, article=article, infographic=asset, caption="Rehearsal caption")
            self.page.goto(GODADDY_URL)
            self.page.evaluate("window.manuallyOpened = true")
            publisher = GoDaddy(self.page)
            publisher.prepare(item, content)
            self.assertIsNone(self.page.evaluate("window.wrongPicker"))
            expect(self.page.locator("input[type=date]")).to_have_value("2026-12-15")
            expect(self.page.locator("input[type=time]")).to_have_value("12:00")
            expect(self.page.get_by_role("checkbox", name="Articles")).to_be_checked()
            self.assertIn("as a draft", publisher.finish_test())
            self.assertIsNone(self.page.evaluate("window.submitted"))
            self.assertTrue(self.page.evaluate("window.manuallyOpened"))

    def test_godaddy_checks_title_status_and_exact_scheduled_time(self):
        self.page.route(
            "https://blog.marketing.godaddy.com/**",
            lambda route: route.fulfill(
                content_type="text/html",
                body="""<main>
                <p>Post by Date</p><div><button aria-label="Rehearsal"><img alt="Rehearsal"></button>
                <p>Tue, Dec 15, 2026 at 12:00 pm</p><p>Rehearsal</p><p>SCHEDULED</p>
                <button>Edit</button></div><button disabled>Go to next page</button></main>""",
            ),
        )
        self.page.goto(GODADDY_URL)
        publisher = GoDaddy(self.page)
        when = datetime(2026, 12, 15, 12, tzinfo=EASTERN)
        item = Placement("godaddy", when)
        content = DailyContent(item.date, article=Article("Rehearsal", "", ""))
        self.assertEqual(publisher.existing(item, content, scheduled_only=True), "verified")
        with self.assertRaisesRegex(ExistingDraft, "scheduled time"):
            publisher.existing(Placement("godaddy", when.replace(hour=13)), content, scheduled_only=True)

    def test_godaddy_reuses_verified_media_when_the_editor_footer_covers_insert(self):
        asset_url = "https://img1.wsimg.com/isteam/ip/library/infographic-ab123.png"
        self.page.route(asset_url + "**", lambda route: route.fulfill(
            content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50"/>',
        ))
        self.show(f'''
            <div id="editor"><button onclick="picker.showModal()">Add</button></div>
            <dialog id="picker">
                <h2>Select an image</h2><input id="im-search-input">
                <ul><li><input type="file" onchange="window.uploaded = true"><h3>Add images</h3></li></ul>
                <img class="img-container" src="{asset_url}/:/rs=h:175,m" onclick="selectImage(this)">
                <p id="selection" hidden>1 image selected</p>
                <div style="position:relative; width:max-content;">
                    <button id="insert" onclick="window.inserted = true; picker.close()">Insert</button>
                    <div class="ux-disrupt-backdrop" style="position:absolute; inset:0;">
                        <div class="blog-sidebar-footer" style="height:100%;"></div>
                    </div>
                </div>
            </dialog>
            <script>
                function selectImage(image) {{
                    image.classList.add('active-selector-item');
                    document.getElementById('selection').hidden = false;
                }}
            </script>
        ''')
        publisher = GoDaddy(self.page)
        publisher.editor = self.page.locator("#editor")
        with patch("publishers.godaddy.matches_image_file", return_value=True) as matches:
            publisher._attach(self.page.get_by_role("button", name="Add"), Path("infographic.png"))
        self.assertEqual(matches.call_count, 2)
        self.assertEqual(matches.call_args.args[2], [asset_url])
        self.assertIsNone(self.page.evaluate("window.uploaded"))
        self.assertTrue(self.page.evaluate("window.inserted"))

    def test_godaddy_verifies_consecutive_articles_with_the_confirmation_still_open(self):
        self.page.set_default_timeout(4000)
        fixture = '''
            <main>
                <button onclick="document.getElementById('editor').hidden = false">Start from Scratch</button>
                <section id="posts"><p>No items to display</p></section>
            </main>
            <section id="editor" role="dialog" hidden>
                <input id="title">
                <label><input id="schedule-mode" type="radio" checked>Schedule</label>
                <input type="date">
                <input type="time">
                <p>Timezone: America/New_York</p>
                <div contenteditable="true"><h2>Your blog post has been scheduled!</h2></div>
                <button onclick="scheduleArticle()">Schedule</button>
            </section>
            <div id="confirmation" hidden>
                <h2>Your blog post has been scheduled!</h2>
                <div role="button" aria-label="Done">Continue</div>
            </div>
            <script>
                const posts = JSON.parse(sessionStorage.getItem('posts') || '[]');
                if (location.pathname.endsWith('/scheduled') && posts.length) {
                    document.getElementById('posts').innerHTML = '<p>Post by Date</p>' + posts.map(post =>
                        '<div><p>' + post.title + '</p><time datetime="' + post.when + '">' + post.when +
                        '</time><p>Scheduled</p><button>Edit</button></div>'
                    ).join('');
                }
                function scheduleArticle() {
                    const title = document.getElementById('title').value;
                    const when = document.querySelector('input[type=date]').value + 'T' +
                        document.querySelector('input[type=time]').value;
                    posts.push({title, when});
                    sessionStorage.setItem('posts', JSON.stringify(posts));
                    document.getElementById('confirmation').hidden = false;
                }
            </script>
        '''
        self.page.route(
            "https://blog.marketing.godaddy.com/**",
            lambda route: route.fulfill(content_type="text/html", body=fixture),
        )
        self.page.goto(GODADDY_URL)
        publisher = GoDaddy(self.page)
        publisher.editor = self.page.locator("#editor")
        publisher.schedule = self.page.locator("#schedule-mode")
        placements = [Placement("godaddy", datetime(2099, 1, day, 12, tzinfo=EASTERN)) for day in (2, 3)]
        contents = {
            item.date: DailyContent(item.date, article=Article(f"Rehearsal {item.date.day}", "", ""))
            for item in placements
        }
        self.page.get_by_role("button", name="Start from Scratch").click()
        with self.assertRaisesRegex(WorkflowError, "Close the open GoDaddy Blog dialog"):
            publisher.existing(placements[0], contents[placements[0].date], scheduled_only=True)
        self.page.reload()

        def prepare(placement, content):
            self.page.get_by_role("button", name="Start from Scratch").click()
            self.page.locator("#title").fill(content.article.title)
            set_schedule_fields(publisher.editor, placement.when)

        with (
            TemporaryDirectory() as root,
            patch("main.RUN_LOG", Path(root) / "placements.jsonl"),
            patch.object(publisher, "prepare", side_effect=prepare) as prepare_article,
            patch("main.screenshot"),
        ):
            history = {}
            result = list(run_workflow(publisher, placements, contents, "live", history))
            self.assertEqual([row["status"] for row in result], ["scheduled", "scheduled"])
            self.assertEqual(prepare_article.call_count, 2)
            repeats = list(run_workflow(publisher, placements, contents, "live", history))
            self.assertEqual([row["status"] for row in repeats], ["already scheduled", "already scheduled"])
            self.assertEqual(prepare_article.call_count, 2)
        expect(publisher.editor).to_be_hidden()
        self.assertEqual(self.page.evaluate("JSON.parse(sessionStorage.getItem('posts'))"), [
            {"title": "Rehearsal 2", "when": "2099-01-02T12:00"},
            {"title": "Rehearsal 3", "when": "2099-01-03T12:00"},
        ])
