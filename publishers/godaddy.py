import re
from urllib.parse import unquote, urlsplit

from playwright.sync_api import TimeoutError, expect

from browser_manager import GODADDY_BLOG, GODADDY_TAB_REQUIRED, godaddy_blog_path
from clipboard_utils import paste
from config import GODADDY_CATEGORY, TIME_ZONE
from publishers.common import (
    ArticleDraft, ExistingDraft, Publisher, WorkflowError, apply_choice, button, check_origin, field,
    guard, loaded_image, matches_image_file, named, one, only_click_exact, scheduled_article,
    set_schedule_fields, set_text, text, verify_body,
)

TITLE_FIELD = "Type Your Title Here"
TITLE_LIMIT = 65


def title_error(title):
    length = len(title.encode("utf-16-le")) // 2
    if length > TITLE_LIMIT:
        return f"The article title is {length} characters. GoDaddy allows up to {TITLE_LIMIT}."
    return None


class GoDaddy(Publisher):
    def _schedule_confirmation(self):
        heading = named(self.page, "heading", "Your blog post has been scheduled!")
        return one(heading.and_(self.page.locator(':not([contenteditable="true"] *)')))

    def _dashboard(self, suffix=""):
        current = godaddy_blog_path(self.page.url)
        if current is None:
            raise WorkflowError(GODADDY_TAB_REQUIRED, stop_platform=True)
        # GoDaddy leaves the editor open behind its popup after saving the schedule.
        confirmed = suffix == "/scheduled" and self._schedule_confirmation().is_visible()
        if not confirmed and self.page.get_by_role("dialog").filter(visible=True).count():
            raise WorkflowError("Close the open GoDaddy Blog dialog before starting the publisher.", stop_platform=True)
        if suffix:
            path = GODADDY_BLOG.path + suffix
            if confirmed or current != path:
                self.page.goto(GODADDY_BLOG._replace(path=path).geturl(), wait_until="domcontentloaded")
                check_origin(self.page, GODADDY_BLOG.hostname, path=path)
        return self.page.get_by_role("main")

    def existing(self, placement, content, *, scheduled_only=False):
        title = content.article.title
        for view in (("scheduled",) if scheduled_only else ("scheduled", "draft")):
            self.step = f"open the GoDaddy {view} posts list"
            main = self._dashboard(f"/{view}")
            self.step = f"read the GoDaddy {view} posts list"
            heading = text(main, "Post by Date")
            empty = text(main, "No items to display")
            next_page = button(main, "Go to next page")
            for _ in range(50):
                one(heading.or_(empty)).first.wait_for()
                matches = one(text(main, title))
                thumbnails = one(button(main, title))
                count = max(matches.count(), thumbnails.count())
                if count > 1:
                    raise ExistingDraft("Several GoDaddy posts share this title. Review them before rerunning.")
                if count:
                    title_control = matches if matches.count() else thumbnails
                    row = title_control.locator(
                        "xpath=ancestor::*[.//button[normalize-space(.)='Edit']][1]"
                    )
                    expect(row).to_have_count(1)
                    if view == "draft":
                        self.draft_edit = button(row, "Edit")
                        return ArticleDraft(self.page.url)
                    status = text(row, re.compile(r"^Scheduled$", re.I))
                    if (
                        button(row, "Edit").count() != 1 or status.count() != 1
                        or not scheduled_article(row, placement.when)
                    ):
                        raise ExistingDraft("GoDaddy did not confirm the scheduled time for this title.")
                    return "verified"
                if not next_page.count() or not next_page.is_enabled():
                    break
                pagination = main.locator("#PostsTablePagination")
                current = pagination.input_value()
                next_page.click()
                expect(pagination).not_to_have_value(current)
                self.page.wait_for_load_state("networkidle")
            else:
                raise WorkflowError("The GoDaddy list exceeded the duplicate scan limit.")
        return None

    def prepare(self, placement, content, *, draft=None):
        if issue := title_error(content.article.title):
            raise WorkflowError(issue)
        self.step = "open the GoDaddy Blog editor"
        page = self.page
        main = self._dashboard()
        if draft:
            if page.url != draft.url:
                raise ExistingDraft("The matching GoDaddy draft is no longer open in the posts list.")
            self.draft_edit.click()
        else:
            button(main, "Start from Scratch").first.click()
        title_field = field(page, TITLE_FIELD)
        self.editor = one(page.get_by_role("dialog").filter(has=title_field))
        expect(self.editor).to_be_visible()
        self.screenshot_region = self.editor
        title = one(field(self.editor, TITLE_FIELD))
        body = one(self.editor.locator('[contenteditable="true"]').and_(
            self.editor.locator(f':not([placeholder="{TITLE_FIELD}"], [aria-label="{TITLE_FIELD}"])')
        ))
        image = None
        if draft:
            self.step = "verify the existing GoDaddy draft"
            image = self._verify_draft(title, body, content)
        else:
            set_text(page, title, content.article.title)
            self.step = "paste and verify the formatted GoDaddy article"
            paste(page, body, content.article.text, html=content.article.html)
            verify_body(body, content.article)

        if image is None:
            self.step = "upload the GoDaddy infographic"
            body.press("Control+Home")
            feature_picker = button(self.editor, "Add").and_(self.editor.locator(":enabled"))
            self._attach(feature_picker, content.infographic)
            self.step = "right-align the infographic and set its caption and description"
            self._image_settings(content.caption)
            image = loaded_image(body.locator("img"), remote=True)
        self.step = "verify the GoDaddy infographic alignment, caption and featured image"
        expect(image).to_have_attribute("alt", content.caption)
        expect(text(image.locator("xpath=ancestor::figure[1]"), content.caption)).to_be_visible()
        self._verify_placement(body, image)
        verify_body(body, content.article)

        self.step = "verify GoDaddy categories and schedule"
        apply_choice(self.editor, GODADDY_CATEGORY)
        apply_choice(self.editor, "Newsletter", checked=False)
        self.schedule = self.editor.locator("#radio-schedule")
        self.schedule.check()
        set_schedule_fields(self.editor, placement.when)
        self._verify_schedule(placement)

    def _verify_draft(self, title, body, content):
        if title.evaluate("node => ('value' in node ? node.value : node.textContent).trim()") != content.article.title:
            raise ExistingDraft("The GoDaddy draft title differs from the source. Review it before rerunning.")
        try:
            verify_body(body, content.article)
        except WorkflowError as error:
            raise ExistingDraft("The GoDaddy draft body differs from the source. Review it before rerunning.") from error
        images = body.locator("img")
        if images.count() > 1 or body.locator("iframe, video, audio, figure:not(:has(img))").count():
            raise ExistingDraft("The GoDaddy draft contains extra media. Review it before rerunning.")
        if not images.count():
            return None
        candidates, uploaded = [], []
        for source in images.evaluate("img => [img.src, img.currentSrc].filter(Boolean)"):
            if original := self._original_asset(source):
                candidates.extend([original, source])
                if self._matches_filename(original, content.infographic):
                    uploaded.append(original)
        if not (
            candidates and matches_image_file(self.page, content.infographic, candidates)
            or uploaded and matches_image_file(self.page, content.infographic, uploaded, allow_jpeg_conversion=True)
        ):
            raise ExistingDraft("The GoDaddy draft image could not be matched to the source infographic.")
        return loaded_image(images, remote=True)

    def _attach(self, trigger, path):
        trigger.click()
        heading = named(self.page, "heading", "Select an image")
        expect(heading).to_be_visible()
        library = heading.locator("xpath=ancestor::*[.//input[@type='file'] and .//*[@id='im-search-input']][1]")
        self.screenshot_region = library
        selection = text(self.page, "1 image selected")
        insert = one(button(self.page, "Insert"))
        expect(selection).to_be_hidden()
        tile_title = named(self.page, "heading", "Add images")
        tile = one(library.get_by_role("listitem").filter(has=tile_title))
        expect(tile).to_be_visible()
        file_input = tile.locator('input[type="file"]')
        expect(file_input).to_have_count(1)
        self.page.bring_to_front()
        if not self._select_library_asset(library, path):
            self.step = "upload the GoDaddy infographic file"
            file_input.set_input_files(str(path))
        self.step = "verify and insert the GoDaddy infographic"
        expect(selection).to_be_visible(timeout=30000)
        expect(insert).to_have_count(1)
        notice = one(self.page.locator(".notification-shelf").filter(has_text="This upload is taking a while"))
        try:
            insert.click(trial=True, timeout=4000)
        except TimeoutError:
            if notice.is_visible():
                only_click_exact(one(button(notice, "Got it")))
                expect(notice).to_be_hidden()
            self._verify_library_selection(library, path)
            if insert.evaluate("""button => {
                const bounds = button.getBoundingClientRect();
                const above = document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
                return !!above?.closest('.ux-disrupt-backdrop .blog-sidebar-footer');
            }"""):
                # The editor footer can cover the picker button even though the picker owns keyboard focus.
                expect(insert).to_be_enabled()
                insert.focus()
                expect(insert).to_be_focused()
                insert.press("Enter")
            else:
                only_click_exact(insert)
        else:
            only_click_exact(insert)
        expect(heading).to_be_hidden()
        self.screenshot_region = self.editor

    @staticmethod
    def _original_asset(source):
        url = urlsplit(source)
        if url.scheme == "https" and re.fullmatch(r"(?:img\d+|images)\.wsimg\.com", url.netloc):
            return url._replace(path=url.path.split("/:/", 1)[0], query="", fragment="").geturl()
        return None

    @staticmethod
    def _matches_filename(original, path):
        filename = re.compile(rf"^{re.escape(path.stem)}(?:-[a-f0-9]+)?{re.escape(path.suffix)}$", re.I)
        return bool(filename.fullmatch(unquote(urlsplit(original).path.rsplit("/", 1)[-1])))

    def _select_library_asset(self, library, path):
        # An earlier upload may have reached the media library before its picker closed.
        thumbnails = one(library.locator("img.img-container"))
        for thumbnail in thumbnails.all():
            original = self._original_asset(thumbnail.evaluate("img => img.src"))
            if original and self._matches_filename(original, path):
                if matches_image_file(self.page, path, [original], allow_jpeg_conversion=True):
                    try:
                        thumbnail.click(trial=True, timeout=2000)
                    except TimeoutError:
                        control = thumbnail.locator(
                            "xpath=ancestor-or-self::*[self::button or @tabindex='0'][1]"
                        )
                        if not control.count():
                            return False
                        control.focus()
                        expect(control).to_be_focused()
                        control.press("Enter")
                        return self.page.get_by_text("1 image selected", exact=True).is_visible()
                    else:
                        thumbnail.click()
                        return True
        return False

    def _verify_library_selection(self, library, path):
        selected = one(library.locator("img.active-selector-item"))
        expect(selected).to_have_count(1)
        original = self._original_asset(selected.evaluate("img => img.src"))
        if not (
            original and self._matches_filename(original, path)
            and matches_image_file(self.page, path, [original], allow_jpeg_conversion=True)
        ):
            raise WorkflowError("GoDaddy's selected media could not be verified against the source infographic.")

    def _image_settings(self, caption):
        heading = named(self.editor, "heading", "Edit image")
        expect(heading).to_be_visible()
        button(self.editor, "right").click()
        caption_box = one(named(self.editor, "textbox", re.compile(r"^Caption\b", re.I)))
        set_text(self.page, caption_box, caption)
        description = one(field(self.editor, "For SEO and accessibility"))
        if description.input_value() != caption:
            set_text(self.page, description, caption)
        expect(description).to_have_value(caption)
        button(self.editor, "Done").click()
        expect(heading).to_be_hidden()

    def _verify_placement(self, body, image):
        alignment = body.evaluate("""body => {
            const image = body.querySelector('img');
            const media = image.getBoundingClientRect();
            // The paragraph box spans the editor even when its text wraps beside the image.
            const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
            const range = document.createRange();
            let intro = null;
            while (walker.nextNode() && !intro) {
                const node = walker.currentNode;
                if (!node.textContent.trim() || node.parentElement.closest(
                    'figure, figcaption, button, [contenteditable=false]'
                )) continue;
                range.selectNodeContents(node);
                intro = Array.from(range.getClientRects()).find(rect => rect.width > 0 && rect.height > 0);
            }
            if (!intro || media.top > intro.bottom + 16 || media.bottom <= intro.top) return false;
            for (let element = image; element && element !== body; element = element.parentElement) {
                if (getComputedStyle(element).float === 'right' || element.getAttribute('align') === 'right' ||
                    element.getAttribute('data-align') === 'right') return true;
            }
            return media.left >= intro.right - 4 && media.left >= intro.left + 16;
        }""")
        if not alignment:
            raise WorkflowError("GoDaddy did not display the infographic on the right near the article introduction.")
        change = button(self.editor, "Change")
        expect(change).to_be_visible()
        origin = image.evaluate("(image) => image.currentSrc")
        same_image = change.evaluate(
            r"""(change, source) => {
                const asset = value => {
                    const url = new URL(value, document.baseURI);
                    return url.pathname.split('/:/')[0];
                };
                for (let parent = change.parentElement; parent; parent = parent.parentElement) {
                    if (parent.querySelector('[contenteditable="true"]')) return false;
                    for (const node of [parent, ...parent.querySelectorAll('*')]) {
                        if (node.matches('img') && node.currentSrc && asset(node.currentSrc) === asset(source)) {
                            return true;
                        }
                        const background = getComputedStyle(node).backgroundImage;
                        const urls = background.matchAll(/url\(["']?([^"')]+)["']?\)/g);
                        for (const [, url] of urls) {
                            if (asset(url) === asset(source)) return true;
                        }
                    }
                }
                return false;
            }""",
            origin,
        )
        if not same_image:
            raise WorkflowError("GoDaddy did not show the body infographic as the featured image.")

    def _verify_schedule(self, placement):
        expect(self.schedule).to_be_checked()
        expect(text(self.editor, f"Timezone: {TIME_ZONE}")).to_be_visible()
        expect(self.editor.locator('input[type="date"]')).to_have_value(placement.date.isoformat())
        expect(self.editor.locator('input[type="time"]')).to_have_value(placement.when.strftime("%H:%M"))
        expect(button(self.editor, "Schedule")).to_be_enabled()

    def submit(self, placement, before_click):
        self.step = "submit the scheduled GoDaddy article"
        guard(self.page, placement.when)
        self._verify_schedule(placement)
        before_click()
        only_click_exact(button(self.editor, "Schedule"))
        self.step = "wait for the GoDaddy scheduling confirmation"
        expect(self._schedule_confirmation()).to_be_visible(timeout=25000)

    def finish_test(self):
        button(self.editor, "Close").click()
        expect(text(self.page, "Are you sure you want to leave?")).to_be_visible()
        button(self.page, "Exit").click()
        expect(self.editor).to_be_hidden()
        return "GoDaddy saved the rehearsal as a draft and retained its media-library image."
