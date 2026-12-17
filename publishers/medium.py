import re
from calendar import Calendar, SUNDAY
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import TimeoutError, expect

from clipboard_utils import paste
from config import MEDIUM_ACCOUNT_NAME, MEDIUM_STORIES_URL, MEDIUM_TOPICS, MEDIUM_URL
from publishers.common import (
    ArticleDraft, ExistingDraft, Publisher, WorkflowError, button, check_origin, confirms_time, guard, list_match,
    loaded_image, matches_image_file, named, one, only_click_exact, set_text, text, verify_body,
)

MONTH_HEADING = re.compile(r"^(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}$")
EMPTY_LINE = re.compile(r"^\s*(?:Tell your story(?:…|\.\.\.))?\s*$")


class Medium(Publisher):
    def existing(self, placement, content, *, scheduled_only=False):
        page = self.page
        views = (True,) if scheduled_only else (True, False)
        for scheduled in views:
            self.step = "check Medium scheduled stories" if scheduled else "check Medium drafts"
            url = MEDIUM_STORIES_URL + ("?tab=posts-scheduled&view=table" if scheduled else "")
            page.goto(url, wait_until="domcontentloaded")
            check_origin(page, "medium.com", path="/me/stories")
            expect(named(page, "heading", "Stories")).to_be_visible()
            expect(named(page, "img", MEDIUM_ACCOUNT_NAME).first).to_be_visible()
            if scheduled:
                expect(button(page, re.compile(r"currently Table view", re.I))).to_be_visible()
            table_rows = page.get_by_role("row").filter(has=page.locator('a[href*="/edit"]'))
            empty = text(page, re.compile(
                r"^(?:You have no (?:scheduled stories|drafts|draft stories)|No (?:scheduled stories|drafts))\.?$", re.I,
            ))
            if not scheduled:
                empty = empty.or_(named(page, "heading", "Write, grow, and reach readers on Medium"))
            match = list_match(
                content.article.title, placement.when, scheduled=scheduled,
                rows=table_rows, empty=empty, next_page=button(page, re.compile(r"^Next(?: page)?$")),
            )
            if isinstance(match, ArticleDraft):
                return match
            if match:
                return match if match == "verified" else urljoin(page.url, match)
        return None

    def prepare(self, placement, content, *, draft=None):
        self.step = "open the Medium editor and verify the account"
        page = self.page
        editor_url = draft.url if draft else MEDIUM_URL
        url = urlsplit(editor_url)
        if draft and (url.scheme != "https" or url.netloc != "medium.com"
                      or not re.fullmatch(r"/p/[\w-]+/edit/?", url.path)):
            raise ExistingDraft("The matching Medium draft's editor link could not be verified.")
        page.goto(editor_url, wait_until="domcontentloaded")
        check_origin(page, "medium.com", path=url.path)
        expect(named(page, "img", MEDIUM_ACCOUNT_NAME).first).to_be_visible()
        editor = one(page.locator('[contenteditable="true"]:is([id^="editor_"], [role="textbox"])'))
        expect(editor).to_be_visible()
        self.screenshot_region = editor
        image = None
        body_saved = False
        if draft:
            self.step = "verify the existing Medium draft"
            image, body_saved = self._verify_draft(editor, content)
        else:
            paste(page, named(editor, "heading", "Title"), content.article.title)
            expect(named(editor, "heading", content.article.title)).to_be_visible()
        if image is None:
            if body_saved:
                heading = named(editor, "heading", content.article.title)
                heading.click()
                heading.evaluate("node => document.getSelection().selectAllChildren(node)")
                page.keyboard.press("ArrowRight")
                page.keyboard.press("Enter")
            image = self._upload_infographic(editor, content.infographic)
        if image.get_attribute("alt") != content.caption:
            self._set_alt_text(image, content.caption)

        if not body_saved:
            self.step = "paste the formatted Medium article"
            insertion = image.locator("xpath=ancestor::figure[1]/following-sibling::*[1]").filter(visible=True)
            if not insertion.count():
                editor.press("Control+End")
                page.keyboard.press("Enter")
            else:
                insertion.click()
            paste(page, editor, content.article.text, html=content.article.html, click=False)
        self.step = "verify Medium article formatting and image placement"
        verify_body(editor, content.article, separate_title=True, medium_links=True)
        if not image.evaluate("""image => {
            const figure = image.closest('figure');
            let before = figure.previousElementSibling;
            let after = figure.nextElementSibling;
            while (before?.matches('p') && !before.textContent.trim()) before = before.previousElementSibling;
            while (after?.matches('p') && !after.textContent.trim()) after = after.nextElementSibling;
            return before?.matches('h1,h2,h3') && Boolean(after?.textContent.trim());
        }"""):
            raise WorkflowError("Medium did not place the infographic between the title and the body.")

        self._open_story_preview(editor, content)
        self._set_topics()

        self.step = "set and verify Medium date and time"
        button(page, "Schedule for later").click()
        self.picker = button(page, "Schedule a time to publish")
        self.picker.click()
        self._select_date_time(placement.when)
        self._verify_time(placement.when)
        self.screenshot_region = None

    def _open_story_preview(self, editor, content):
        self.step = "open the Medium story preview"
        page = self.page
        preview = named(page, "heading", re.compile(r"^Story preview$", re.I))
        # The editor's Publish control opens the non-final Story preview.
        button(page, "Publish").click()
        try:
            expect(preview).to_be_visible()
            return
        except AssertionError:
            if not one(text(page, "Publishing will become available after you start writing.")).count():
                raise
        self.step = "reopen the saved Medium draft before opening the story preview"
        expect(text(page, "Saved").first).to_be_visible(timeout=15000)
        path = urlsplit(page.url).path
        if not re.fullmatch(r"/p/[\w-]+/edit/?", path):
            raise WorkflowError("Medium did not provide a saved story URL for opening the preview.")
        page.reload(wait_until="domcontentloaded")
        check_origin(page, "medium.com", path=path)
        expect(editor).to_be_visible()
        image, body_saved = self._verify_draft(editor, content)
        if image is None or not body_saved:
            raise WorkflowError("Medium has not saved the complete story yet.")
        expect(image).to_have_attribute("alt", content.caption)
        self.step = "open the Medium story preview"
        button(page, "Publish").click()
        expect(preview).to_be_visible()

    def _set_topics(self):
        page = self.page
        self.screenshot_region = named(page, "heading", re.compile(r"^Story preview$", re.I)).locator(
            "xpath=ancestor::*[.//*[normalize-space(.)='Topics']][1]"
        )
        entry = one(page.get_by_placeholder(re.compile(r"^Add (?:a topic|more topics)\b", re.I)))
        suggestions = named(page, "listbox", "Topic suggestions")
        selected = {}
        for topic in MEDIUM_TOPICS:
            self.step = f"set the Medium topic {topic}"
            label = re.compile(rf"^{re.escape(topic)}$", re.I)
            chip = one(text(page, label).and_(page.locator(':not([role="listbox"] *)')))
            selected[topic] = chip
            if chip.count():
                continue
            entry.press("Control+a")
            entry.press("Backspace")
            entry.press_sequentially(topic)
            option_label = re.compile(rf"^{re.escape(topic)}(?:\s+\(\d[\d,.]*[KM]?\))?$", re.I)
            choice = one(named(suggestions, "option", option_label))
            try:
                choice.wait_for(timeout=1500)
            except TimeoutError:
                if entry.get_attribute("aria-activedescendant"):
                    entry.press("Escape")
                    expect(entry).to_have_value(topic)
                entry.press("Enter")
            else:
                choice.click()
            expect(chip.first).to_be_visible()
        for topic, chip in selected.items():
            self.step = f"verify the Medium topic {topic}"
            expect(chip.first).to_be_visible()

    def _set_alt_text(self, image, caption):
        self.step = "open the Medium image alt-text editor"
        page = self.page
        image.click()
        button(page, "Alt text").click()
        heading = one(named(page, "heading", "Alternative text"))
        expect(heading).to_be_visible()
        overlay = heading.locator("xpath=ancestor::*[.//button[normalize-space(.)='Save']][1]")
        previous_region = self.screenshot_region
        self.screenshot_region = overlay
        self.step = "enter and save the Medium image alt text"
        description = one(overlay.locator(
            'textarea, input:not([type]), input[type="text"], [contenteditable="true"], [contenteditable="plaintext-only"]'
        ))
        expect(description).to_have_count(1)
        set_text(page, description, caption)
        button(overlay, "Save").click()
        expect(heading).to_be_hidden()
        self.step = "verify the saved Medium image alt text"
        expect(image).to_have_attribute("alt", caption)
        self.screenshot_region = previous_region

    def _verify_draft(self, editor, content):
        heading = named(editor, "heading", content.article.title)
        if heading.count() != 1:
            raise ExistingDraft("The Medium draft title differs from the source. Review the draft before rerunning.")
        images = editor.locator("figure img")
        if (images.count() > 1 or editor.locator(
            'img:not(figure img), figure:not(:has(img)), iframe, video, audio, '
            'hr:not(section.section--first > div.section-divider > hr.section-divider)'
        ).count()):
            raise ExistingDraft("The Medium draft contains extra or unrecognized media. Review it before rerunning.")
        lines = editor.evaluate(r"""(root, title) => {
            const body = root.cloneNode(true);
            const clean = value => value.replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
            Array.from(body.querySelectorAll('h1,h2,h3,h4,h5,h6')).find(node => clean(node.textContent) === title)?.remove();
            body.querySelectorAll('figure, button, [role=toolbar], [aria-hidden=true]').forEach(node => node.remove());
            return clean(body.textContent);
        }""", content.article.title)
        body_saved = not EMPTY_LINE.fullmatch(lines)
        if body_saved:
            try:
                verify_body(editor, content.article, separate_title=True, medium_links=True)
            except WorkflowError as error:
                raise ExistingDraft("The Medium draft body differs from the source. Review it before rerunning.") from error
        if not images.count():
            return None, body_saved
        candidates = []
        for source in images.evaluate("img => [img.src, img.currentSrc].filter(Boolean)"):
            url = urlsplit(source)
            if url.scheme == "https" and url.netloc in {"miro.medium.com", "cdn-images-1.medium.com"}:
                # Older editor URLs identify the same asset but serve a resized copy.
                filename = url.path.rsplit("/", 1)[-1]
                candidates.append(f"https://miro.medium.com/v2/{filename}")
                if url.netloc == "miro.medium.com":
                    candidates.append(source)
        if not candidates or not matches_image_file(self.page, content.infographic, candidates):
            raise ExistingDraft("The Medium draft image could not be matched to the source infographic.")
        if (images.get_attribute("alt") or "") not in ("", content.caption):
            raise ExistingDraft("The Medium draft has different alt text. Review it before rerunning.")
        return loaded_image(images, remote=True), body_saved

    def _upload_infographic(self, editor, path):
        page = self.page
        self.step = "focus the Medium body below the title"
        line = editor.locator("p").first
        expect(line).to_have_text(EMPTY_LINE)
        page.bring_to_front()
        line.click()
        bounds = line.bounding_box()
        if bounds is None:
            raise WorkflowError("Medium's empty body line was no longer visible for the image drop.")

        self.step = "drop the Medium infographic below the title"
        session = page.context.new_cdp_session(page)
        try:
            for event in ("dragEnter", "dragOver", "drop"):
                session.send("Input.dispatchDragEvent", {
                    "type": event,
                    "x": bounds["x"] + min(12, bounds["width"] / 2),
                    "y": bounds["y"] + bounds["height"] / 2,
                    "data": {"items": [], "files": [str(path.resolve())], "dragOperationsMask": 1},
                })
        finally:
            session.detach()
        self.step = "verify the uploaded Medium infographic"
        images = editor.locator("figure img")
        root = editor.element_handle()
        try:
            # Medium can replace the local preview's image element when the upload completes.
            page.wait_for_function("""root => {
                const image = root.querySelector('figure img');
                return image?.complete && image.naturalWidth > 0 && image.currentSrc.startsWith('https:');
            }""", arg=root, timeout=20000).dispose()
            expect(images).to_have_count(1)
            return images
        except TimeoutError:
            self.step = "reopen the saved Medium draft to verify its uploaded infographic"
            expect(text(page, "Saved").first).to_be_visible(timeout=10000)
            story_path = urlsplit(page.url).path
            if not re.fullmatch(r"/p/[\w-]+/edit/?", story_path):
                raise WorkflowError("Medium did not provide a saved story URL for verifying the image.") from None
            page.reload(wait_until="domcontentloaded")
            check_origin(page, "medium.com", path=story_path)
            return loaded_image(images, remote=True)
        finally:
            root.dispose()

    def _select_date_time(self, when):
        dialog = named(self.page, "dialog", "Schedule a time to publish")
        heading = named(dialog, "heading", MONTH_HEADING)
        expect(heading).to_be_visible()
        for _ in range(24):
            month = datetime.strptime(heading.inner_text(), "%B %Y")
            current = (month.year, month.month)
            target = (when.year, when.month)
            if current == target:
                break
            # The date picker exposes its previous/next arrows as the first two unnamed buttons.
            arrows = dialog.get_by_role("button", name="", exact=True)
            expect(arrows).to_have_count(2)
            arrows.nth(int(target > current)).click()
            expect(heading).not_to_have_text(month.strftime("%B %Y"))
        else:
            raise WorkflowError("Medium did not expose the requested calendar month.")
        dates = [day for week in Calendar(SUNDAY).monthdatescalendar(when.year, when.month) for day in week]
        numbers = dialog.get_by_role("button", name=re.compile(r"^\d{1,2}$"))
        values = numbers.all_text_contents()
        if [str(day.day) for day in dates] != [value.strip() for value in values[:len(dates)]]:
            raise WorkflowError("Medium's calendar date grid differs from the displayed month.")
        numbers.nth(next(index for index, day in enumerate(dates) if day == when.date())).click()

        # Medium presents time as two scrolling columns of numeric buttons.
        # Identify a column from its siblings so a day button can never be used as a time control.
        for limit, target in ((23, when.hour), (59, when.minute)):
            await_column = dialog.locator("button").evaluate_all(
                r"""(buttons, [maximum, wanted]) => {
                    const groups = [...new Set(buttons.map(button => button.parentElement))];
                    const matches = [];
                    for (const group of groups) {
                        const children = [...group.children].filter(node => node.matches('button'));
                        const values = children.map(node => node.textContent.trim());
                        if (values.length !== maximum + 1 || values.some(
                            (value, index) => !/^\d{1,2}$/.test(value) || Number(value) !== index
                        )) continue;
                        matches.push(buttons.indexOf(children[wanted]));
                    }
                    return matches;
                }""",
                [limit, target],
            )
            if len(await_column) != 1:
                raise WorkflowError("Medium's hour or minute column could not be verified.")
            dialog.locator("button").nth(await_column[0]).click()
        if dialog.is_visible():
            self.picker.click()
        expect(dialog).to_be_hidden()

    def _verify_time(self, when):
        summary = self.picker.inner_text()
        if not confirms_time(summary, when) or not re.search(rf"\b{when.tzname()}\b", summary):
            raise WorkflowError("Medium did not show the requested date and Eastern time.")
        expect(button(self.page, "Schedule to publish")).to_be_enabled()

    def submit(self, placement, before_click):
        self.step = "submit the scheduled Medium article"
        guard(self.page, placement.when)
        self._verify_time(placement.when)
        before_click()
        only_click_exact(button(self.page, "Schedule to publish"))
        expect(button(self.page, "Schedule to publish")).to_be_hidden(timeout=18000)
