import re
from urllib.parse import unquote, urljoin, urlsplit

from playwright.sync_api import expect

from clipboard_utils import paste, paste_image
from config import (
    SUBSTACK_AUTHOR, SUBSTACK_DRAFTS_URL, SUBSTACK_PUBLICATION_URL, SUBSTACK_SEND_EMAIL,
    SUBSTACK_SUBTITLE, SUBSTACK_TAGS, SUBSTACK_URL,
)
from publishers.common import (
    ArticleDraft, ExistingDraft, Publisher, WorkflowError, apply_choice, button, check_origin, confirms_time, field, guard,
    list_match, loaded_image, matches_image_file, named, one, only_click_exact, scheduled_article, set_clock_segments,
    set_schedule_fields, set_segment, set_text, text, upload, verify_body,
)

PUBLICATION_HOST = urlsplit(SUBSTACK_PUBLICATION_URL).hostname
DELIVERY_LABEL = "Send via email and the Substack app"
SCHEDULE_LABEL = re.compile(r"^Schedule time to (?:email and )?publish\b", re.I)
FUTURE_BUTTON = re.compile(r"^(?:Publish in .+|Schedule(?: post)?|Schedule for .+)$", re.I)
SCHEDULED_STATUS = re.compile(r"^Scheduled for\s+", re.I)
TAG_PICKER = re.compile(r"^(?:Select(?: or create)?|Search|Add) tags(?:…|\.\.\.)?$", re.I)
MEDIA_ORIGINS = {"substackcdn.com", "substack-post-media.s3.amazonaws.com"}
SUBSCRIBE_WIDGET = ':scope > .subscription-widget-wrap-editor[data-component-name="SubscribeWidgetToDOM"]'


class SubstackArticles(Publisher):
    def existing(self, placement, content, *, scheduled_only=False):
        self.step = "check Substack scheduled articles and drafts"
        page = self.page
        page.goto(SUBSTACK_DRAFTS_URL, wait_until="domcontentloaded")
        check_origin(page, PUBLICATION_HOST)
        for view in (("Scheduled",) if scheduled_only else ("Scheduled", "Drafts")):
            match = self._find_post(view, placement, content)
            if isinstance(match, ArticleDraft):
                return match
            if match:
                return match if match == "verified" else urljoin(page.url, match)
        return None

    def _find_post(self, view, placement, content):
        page = self.page
        tab = named(page, "tab", re.compile(rf"^{view}(?:\s+\d+)?$"))
        tab.click()
        expect(tab).to_have_attribute("aria-selected", "true")
        page.wait_for_url(re.compile(rf"/publish/posts/{view.lower()}(?:\?|$)"))
        panel = one(page.get_by_role("tabpanel"))
        if not panel.count():
            panel = page
        row_selector = 'a[href*="/publish/posts/detail/"]' if view == "Published" else 'a[href*="/publish/post/"]'
        return list_match(
            content.article.title, placement.when, scheduled=view == "Scheduled",
            empty=text(panel, re.compile(
                r"^(?:No (?:scheduled |published |matching )?(?:posts|articles|drafts)(?: yet)?|No results)\.?$", re.I
            )),
            rows=panel.locator(row_selector),
            next_page=button(panel, re.compile(r"^Next(?: page)?$")),
            verify_scheduled=self._scheduled_time,
        )

    def can_retry_draft(self, placement, content, draft):
        self.step = "check that Substack has neither scheduled nor published the existing draft"
        if self._find_post("Published", placement, content):
            return False
        if self._find_post("Scheduled", placement, content):
            return False
        return self._find_post("Drafts", placement, content) == draft

    def _scheduled_time(self, row, when):
        if scheduled_article(row, when):
            return True
        href = row.get_attribute("href")
        if not href or urlsplit(urljoin(self.page.url, href)).hostname != PUBLICATION_HOST:
            return False
        row.click()
        self.page.wait_for_url(re.compile(r"/publish/post/\d+"))
        check_origin(self.page, PUBLICATION_HOST)
        status = one(text(self.page, SCHEDULED_STATUS).or_(button(self.page, SCHEDULED_STATUS))).first
        expect(status).to_be_visible()
        return confirms_time(status.inner_text(), when)

    def prepare(self, placement, content, *, draft=None):
        self.step = "open the Substack article editor and verify the author"
        page = self.page
        if draft:
            url = urlsplit(draft.url)
            if url.scheme != "https" or url.netloc != PUBLICATION_HOST or not re.fullmatch(r"/publish/post/\d+/?", url.path):
                raise ExistingDraft("The matching Substack draft's editor link could not be verified.")
            page.goto(draft.url, wait_until="domcontentloaded")
            check_origin(page, PUBLICATION_HOST, path=url.path)
        else:
            page.goto(SUBSTACK_URL, wait_until="domcontentloaded")
            check_origin(page, "substack.com")
            expect(button(page, SUBSTACK_AUTHOR)).to_be_visible()
            button(page, "Create").click()
            named(page, "menuitem", "Article").click()
            page.wait_for_url(re.compile(r"/publish/post(?:/|\?|$)"))
        check_origin(page, PUBLICATION_HOST)
        title = one(page.locator("#post-title").or_(field(page, "Title")))
        subtitle = one(page.get_by_placeholder(re.compile(r"^Add a subtitle", re.I)).or_(page.locator(
            '#post-subtitle, [contenteditable="true"][data-placeholder^="Add a subtitle"]'
        )))
        author = button(page, SUBSTACK_AUTHOR).or_(text(page, SUBSTACK_AUTHOR))
        expect(author.first).to_be_visible()

        editor = one(page.locator('.ProseMirror[contenteditable="true"]'))
        expect(editor).to_be_visible()
        self.screenshot_region = editor
        uploaded = None
        if draft:
            self.step = "verify the existing Substack article draft"
            uploaded = self._verify_draft(title, subtitle, editor, content)
        else:
            self.step = "paste and verify formatted Substack article"
            set_text(page, title, content.article.title)
            set_text(page, subtitle, SUBSTACK_SUBTITLE)
            paste(page, editor, content.article.text, html=content.article.html)
            verify_body(editor, content.article)
        if uploaded is None:
            uploaded = self._append_infographic(editor, content.infographic)
        if not uploaded.evaluate("""image => !image.closest('figure')?.querySelector('figcaption')?.textContent.trim()
            && !image.getAttribute('alt') && !image.parentElement.nextElementSibling?.textContent.trim()"""):
            raise WorkflowError("The infographic must be last and have no caption or alt text.")
        verify_body(editor, content.article, ignored_blocks=SUBSCRIBE_WIDGET)
        self._settings(placement)

    def _verify_draft(self, title, subtitle, editor, content):
        for field, expected in ((title, content.article.title), (subtitle, SUBSTACK_SUBTITLE)):
            if field.count() != 1 or field.evaluate("el => ('value' in el ? el.value : el.textContent).trim()") != expected:
                raise ExistingDraft("The Substack draft title or subtitle differs from the source. Review it before rerunning.")
        try:
            verify_body(editor, content.article, ignored_blocks=SUBSCRIBE_WIDGET)
        except WorkflowError as error:
            raise ExistingDraft(f"The Substack draft body differs from the source. {error}") from error
        images = editor.locator("img")
        embeds = editor.locator("iframe, video, audio, hr, figure:not(:has(img))")
        other_widgets = editor.evaluate("""(editor, subscribe) => {
            const widgets = Array.from(editor.querySelectorAll(subscribe));
            return Array.from(editor.querySelectorAll('[contenteditable="false"]:not(img, :has(img), figure:has(img) *)'))
                .some(node => !widgets.some(widget => widget.contains(node)));
        }""", SUBSCRIBE_WIDGET)
        if images.count() > 1 or embeds.count() or other_widgets:
            raise ExistingDraft("The Substack draft contains extra media. Review it before rerunning.")
        if images.count():
            if not self._matches_infographic(images, content.infographic):
                raise ExistingDraft("The Substack draft image could not be matched to the source infographic.")
            return loaded_image(images, remote=True)
        return None

    def _matches_infographic(self, image, path):
        # Substack can display a resized CDN copy while retaining the original asset URL.
        sources = image.evaluate("img => [img.getAttribute('src'), img.currentSrc].filter(Boolean)")
        candidates = []
        for source in sources:
            url = urlsplit(source)
            if url.scheme != "https" or url.netloc not in MEDIA_ORIGINS:
                continue
            original = unquote(url.path.rsplit("/", 1)[-1])
            origin = urlsplit(original)
            if origin.scheme == "https" and origin.netloc == "substack-post-media.s3.amazonaws.com":
                candidates.append(original)
            candidates.append(source)
        return matches_image_file(self.page, path, candidates)

    def _append_infographic(self, editor, path):
        page = self.page
        self.step = "open Substack's image insertion menu"
        editor.press("Control+End")
        editor.press("Enter")
        toolbar = one(button(page, "Insert image"))
        if toolbar.count():
            toolbar.click()
            self.step = "select the Substack infographic file"
            action = one(named(page, "menuitem", "Image").or_(button(page, "Image")))
            label = one(text(page, "Image"))
            expect(action.or_(label).first).to_be_visible()
            upload(page, action if action.count() else label, path)
        else:
            paste_image(page, path)
        self.step = "verify the uploaded Substack infographic"
        return loaded_image(editor.locator("img"), remote=True)

    def _settings(self, placement):
        self.step = "open Substack article publishing settings"
        page = self.page
        button(page, "Continue").click()
        delivery = one(named(page, "checkbox", DELIVERY_LABEL).or_(named(page, "switch", DELIVERY_LABEL)))
        expect(delivery).to_be_visible()
        settings = one(named(page, "dialog", "Publish"))
        self.settings = settings if settings.count() else page
        self.screenshot_region = settings if settings.count() else None
        self.step = "set the Substack article and comment audiences"
        for audience in (
            re.compile(r"^Everyone\b.*Anyone who visits$", re.I),
            re.compile(r"^Everyone\b.*Anyone who can read this post$", re.I),
        ):
            apply_choice(self.settings, audience)
        self._set_tags()
        self.step = "turn off Substack article email and app delivery"
        delivery.set_checked(SUBSTACK_SEND_EMAIL)
        expect(delivery).not_to_be_checked()
        self.step = "enable Substack article scheduling"
        apply_choice(self.settings, SCHEDULE_LABEL)
        self.step = "set and verify the Substack article date and time"
        if named(self.settings, "spinbutton", "Year").count():
            for label, value, expected in (
                ("Year", f"{placement.when:%Y}", placement.when.year),
                ("Day", "01", 1),
                ("Month", f"{placement.when:%m}", placement.when.month),
                ("Day", f"{placement.when:%d}", placement.when.day),
            ):
                set_segment(self.settings, label, value, expected)
            set_clock_segments(self.settings, placement.when)
            for label, expected in (
                ("Year", placement.when.year), ("Month", placement.when.month), ("Day", placement.when.day),
            ):
                expect(named(self.settings, "spinbutton", label)).to_have_attribute("aria-valuenow", str(expected))
        else:
            set_schedule_fields(self.settings, placement.when)
        expect(text(self.settings, f"Time zone: {placement.when.tzname()}")).to_be_visible()
        self._verify_delivery()

    def _set_tags(self):
        page = self.page
        selected = {tag: self._selected_tag(tag) for tag in SUBSTACK_TAGS}
        if all(chip.count() for chip in selected.values()):
            return
        self.step = "find the Substack article tag picker"
        control = one(named(self.settings, "combobox", TAG_PICKER).or_(button(self.settings, TAG_PICKER)).or_(
            self.settings.get_by_placeholder(TAG_PICKER)
        ))
        label = one(text(self.settings, TAG_PICKER))
        expect(control.or_(label).first).to_be_visible()
        picker = control if control.count() else label
        listbox = one(page.get_by_role("listbox"))
        options = one(page.get_by_role("option").or_(page.get_by_role("menuitemcheckbox")))
        for tag, chip in selected.items():
            self.step = f"select the existing Substack tag {tag}"
            if chip.count():
                continue
            if not listbox.count() and not options.count() and picker.get_attribute("aria-expanded") != "true":
                picker.click()
            if chip.count():
                continue
            option = one(named(page, "option", tag).or_(named(page, "menuitemcheckbox", tag)))
            if not option.count():
                search = one(picker.and_(self.settings.locator('input, [contenteditable="true"]')))
                if search.count():
                    search.fill(tag)
            choice = option.or_(one(text(listbox, tag)))
            expect(choice.first).to_be_visible()
            checked = option.and_(page.locator(
                '[aria-selected="true"], [aria-checked="true"], [data-selected]:not([data-selected="false"]), '
                '[data-checked]:not([data-checked="false"])'
            ))
            if checked.count():
                continue
            if option.count():
                option.click()
            else:
                choice.click()
            self.step = f"verify the selected Substack tag {tag}"
            expect(chip.or_(checked).first).to_be_visible(timeout=8000)
        self.step = "close the Substack tag dropdown"
        audience_label = one(text(self.settings, "Who can see your full post"))
        audience_label.scroll_into_view_if_needed()
        bounds = audience_label.bounding_box()
        if bounds is None:
            raise WorkflowError("The Substack audience heading is unavailable for closing the tag dropdown.")
        # Send a real outside click even if the list is empty or intercepts locator clicks.
        page.mouse.click(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
        expect(listbox.or_(options)).to_have_count(0)
        for tag, chip in selected.items():
            self.step = f"verify the selected Substack tag {tag}"
            expect(chip.first).to_be_visible()

    def _selected_tag(self, tag):
        name = re.escape(tag)
        remove = button(self.settings, re.compile(rf"^(?:Remove (?:tag )?{name}|{name},? remove)$", re.I))
        chip = text(self.settings, re.compile(rf"^{name}(?:\s*[×✕])?$", re.I)).and_(self.settings.locator(
            ':not([role="listbox"] *, [role="menu"] *, [role="option"], [role="option"] *, '
            '[role="menuitemcheckbox"], [role="menuitemcheckbox"] *)'
        ))
        return one(remove.or_(chip))

    def _verify_delivery(self):
        expect(one(named(self.settings, "checkbox", DELIVERY_LABEL).or_(
            named(self.settings, "switch", DELIVERY_LABEL)
        ))).not_to_be_checked()
        expect(one(named(self.settings, "checkbox", SCHEDULE_LABEL).or_(
            named(self.settings, "radio", SCHEDULE_LABEL).or_(named(self.settings, "switch", SCHEDULE_LABEL))
        ))).to_be_checked()

    def submit(self, placement, before_click):
        page = self.page
        prompt = one(page.get_by_role("dialog").filter(
            has=text(page, "Add subscribe buttons to your post")
        ))
        status = (
            text(page, re.compile(r"^(?:Your post is scheduled|Post scheduled)\b", re.I))
            .or_(text(page, SCHEDULED_STATUS))
            .or_(button(page, SCHEDULED_STATUS))
        ).and_(page.locator(':not([contenteditable="true"], [contenteditable="true"] *)'))
        result = one(
            status.or_(named(page, "tab", re.compile(r"^Scheduled(?:\s+\d+)?$")))
        )
        self.step = "submit scheduled Substack article"
        self._click_schedule(placement, before_click)
        self.step = "wait for Substack to respond to article scheduling"
        prompt.or_(result).first.wait_for(timeout=30000)
        if prompt.is_visible():
            self.step = "add subscribe buttons and restore publishing settings"
            button(prompt, "Add subscribe buttons").click()
            expect(prompt).to_be_hidden()
            self._settings(placement)
            self.step = "confirm scheduled Substack article"
            self._click_schedule(placement, before_click)
        self.step = "wait for Substack to acknowledge the article schedule"
        # The Drafts navigation link is also visible while the editor is still saving.
        result.first.wait_for(timeout=30000)

    def _click_schedule(self, placement, before_click):
        guard(self.page, placement.when)
        self._verify_delivery()
        final = one(button(self.settings, FUTURE_BUTTON))
        expect(final).to_have_count(1)
        expect(final).to_be_enabled()
        before_click()
        only_click_exact(final)
