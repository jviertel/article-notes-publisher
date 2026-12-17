import re
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from math import ceil
from urllib.parse import urlsplit

from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import Error, expect

from clipboard_utils import paste
from config import EASTERN


@dataclass(frozen=True)
class Placement:
    workflow: str
    when: datetime
    number: int | None = None

    @property
    def date(self):
        return self.when.date()


@dataclass(frozen=True)
class ArticleDraft:
    url: str


class WorkflowError(RuntimeError):
    def __init__(self, message, *, stop_platform=False):
        super().__init__(message)
        self.stop_platform = stop_platform


class ExistingDraft(WorkflowError):
    pass


def named(scope, role, name):
    return scope.get_by_role(role, name=name, exact=isinstance(name, str))


def button(scope, name):
    return named(scope, "button", name)


def text(scope, value):
    return scope.get_by_text(value, exact=isinstance(value, str))


def field(scope, name):
    return scope.get_by_label(name, exact=True).or_(scope.get_by_placeholder(name, exact=True))


def one(locator):
    """A named control may temporarily have a hidden twin during a transition."""
    return locator.filter(visible=True)


def check_origin(page, host, *, path=None):
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname != host or (path is not None and url.path != path):
        raise WorkflowError(f"Expected the authenticated {host} starting page.", stop_platform=True)


def guard(page, when):
    if when <= datetime.now(EASTERN):
        raise WorkflowError("The requested publication time has already passed.")
    if page.get_by_text(re.compile(
        r"^(verify you are human|security check|unusual activity|account suspended|posting restricted)\b", re.I,
    )).filter(visible=True).count():
        raise WorkflowError("The platform is showing a security or account restriction.", stop_platform=True)


def set_text(page, target, value):
    paste(page, target, value)
    if target.evaluate("(el) => 'value' in el"):
        expect(target).to_have_value(value)
    else:
        expect(target).to_have_text(value)


def note_value(target):
    return target.evaluate(r"""element => {
        const copy = element.cloneNode(true);
        copy.querySelectorAll("br.ProseMirror-trailingBreak").forEach(node => node.remove());
        const block = node => node.nodeType === 1 && node.matches("p,div");
        const children = Array.from(copy.childNodes);
        return children.map((child, index) => {
            const separator = index && (block(child) || block(children[index - 1])) ? "\n" : "";
            if (child.nodeName === "BR") return separator + "\n";
            if (child.nodeType === 1) {
                const breaks = child.querySelectorAll("br");
                if (child.childNodes.length === 1 && breaks.length === 1) return separator;
                breaks.forEach(br => br.replaceWith("\n"));
            }
            return separator + child.textContent;
        }).join("");
    }""")


def verify_note(editor, expected):
    if note_value(editor).replace("\u00a0", " ") != expected.replace("\u00a0", " "):
        raise WorkflowError("The Note editor changed the supplied text or line breaks.")


def verify_body(target, article, *, separate_title=False, medium_links=False, ignored_blocks=None):
    result = target.evaluate(
        r"""(editor, [source, title, mediumLinks, ignoredBlocks]) => {
            const expected = document.createElement('div');
            expected.innerHTML = source;
            const clean = text => text.replace(/\u200b/g, '').replace(/\s+/g, ' ').trim();
            const actual = editor.cloneNode(true);
            if (ignoredBlocks) actual.querySelectorAll(ignoredBlocks).forEach(node => node.remove());
            if (title) {
                const headline = Array.from(actual.querySelectorAll('h1,h2,h3,h4,h5,h6'))
                    .find(node => clean(node.textContent) === title);
                if (!headline) return {ok: false, error: 'separate article title'};
                headline.remove();
            }
            if (mediumLinks) {
                const sourceLinks = Array.from(expected.querySelectorAll('a[href]'));
                for (const link of actual.querySelectorAll('a.markup--anchor')) {
                    // Medium's draft link can carry a placeholder href and a separate destination.
                    if (['', '#'].includes((link.getAttribute('href') || '').trim())) {
                        const destination = link.dataset.href;
                        if (/^(?:https?:|mailto:|tel:)/i.test(destination)) link.setAttribute('href', destination);
                    }
                    if (!URL.canParse(link.href) || sourceLinks.some(source => source.href === link.href &&
                        clean(source.textContent) === clean(link.textContent))) continue;
                    const url = new URL(link.href);
                    if (url.origin !== 'https://medium.com' || url.pathname !== '/r/' || url.username ||
                        url.password || url.hash || url.searchParams.size !== 1) continue;
                    const destination = url.searchParams.get('url');
                    if (/^(?:https?:|mailto:|tel:)/i.test(destination)) link.setAttribute('href', destination);
                }
            }
            actual.querySelectorAll('figure, figcaption, img, button, script, style, [contenteditable=false]')
                .forEach(node => node.remove());
            const readText = root => {
                const clone = root.cloneNode(true);
                clone.querySelectorAll('br').forEach(node => node.replaceWith(' '));
                clone.querySelectorAll('p, div, li, h1, h2, h3, h4, h5, h6')
                    .forEach(node => node.append(' '));
                return clean(clone.textContent);
            };
            const groups = [
                ['h1,h2,h3,h4,h5,h6', el => clean(el.textContent)],
                ['b,strong,[style*="font-weight: bold"],[style*="font-weight: 700"]', el => clean(el.textContent)],
                ['i,em,[style*="font-style: italic"]', el => clean(el.textContent)],
                ['a[href]', el => [clean(el.textContent), el.href].join('|')],
                ['ul,ol', el => el.tagName + '|' + Array.from(el.children)
                    .filter(child => child.matches('li')).map(child => clean(child.textContent)).join('|')],
            ];
            for (const [selector, describe] of groups) {
                const available = Array.from(actual.querySelectorAll(selector), describe);
                for (const element of expected.querySelectorAll(selector)) {
                    const index = available.indexOf(describe(element));
                    if (index < 0) {
                        const failure = {ok: false, error: selector};
                        if (mediumLinks && selector === 'a[href]') {
                            const label = clean(element.textContent);
                            const links = Array.from(actual.querySelectorAll('a'))
                                .filter(link => clean(link.textContent) === label);
                            if (!links.length) {
                                failure.detail = 'No anchor has the source link text.';
                            } else if (links.some(link => !['', '#'].includes((link.getAttribute('href') || '').trim()))) {
                                failure.detail = 'An anchor has the source link text and a different destination.';
                            } else {
                                failure.detail = 'An anchor has the source link text and no verified destination.';
                            }
                        }
                        return failure;
                    }
                    available.splice(index, 1);
                }
            }
            const wantedBlocks = Array.from(expected.querySelectorAll('p,h1,h2,h3,h4,h5,h6,li'))
                .map(node => clean(node.textContent)).filter(Boolean);
            const foundBlocks = Array.from(actual.querySelectorAll('p,div,h1,h2,h3,h4,h5,h6,li,blockquote'))
                .map(node => clean(node.textContent));
            if (!wantedBlocks.every(block => foundBlocks.includes(block))) return {ok: false, error: 'paragraphs'};
            return {ok: readText(expected) === readText(actual), error: 'article text'};
        }""",
        [article.html, article.title if separate_title else None, medium_links, ignored_blocks],
    )
    if not result["ok"]:
        detail = f" {result['detail']}" if result.get("detail") else ""
        raise WorkflowError(f"The editor did not preserve the {result['error']}.{detail}")


def upload(page, trigger, path):
    with page.expect_file_chooser() as chooser:
        trigger.click()
    chooser.value.set_files(str(path))


def matches_image_file(page, path, approved_urls, *, allow_jpeg_conversion=False):
    """Compare a platform's original uploaded pixels with the source file."""
    with Image.open(path) as local:
        expected = local.convert("RGBA")
    for url in dict.fromkeys(approved_urls):
        try:
            response = page.request.get(url, timeout=8000, max_redirects=0)
        except Error:
            continue
        try:
            if not response.ok:
                continue
            with Image.open(BytesIO(response.body())) as remote:
                if remote.size != expected.size:
                    continue
                actual = remote.convert("RGBA")
                if ImageChops.difference(actual, expected).getbbox(alpha_only=False) is None:
                    return True
                if allow_jpeg_conversion and remote.format == "JPEG":
                    matte = Image.new("RGBA", expected.size, "white")
                    matte.alpha_composite(expected)
                    difference = ImageChops.difference(actual.convert("RGB"), matte.convert("RGB"))
                    # Check local blocks as well as the whole image so a changed region cannot hide in the average.
                    blocks = difference.resize((ceil(actual.width / 16), ceil(actual.height / 16)), Image.Resampling.BOX)
                    if max(ImageStat.Stat(difference).mean) <= 4 and max(high for _, high in blocks.getextrema()) <= 26:
                        return True
        except OSError:
            continue
        finally:
            response.dispose()
    return False


def loaded_image(target, *, remote=False):
    expect(target).to_have_count(1, timeout=25000)
    target.evaluate("""(image, remote) => new Promise((resolve, reject) => {
        const check = () => {
            if (image.complete && image.naturalWidth && (!remote || image.currentSrc.startsWith('https:'))) {
                clearTimeout(deadline);
                observer.disconnect();
                image.removeEventListener('load', check);
                resolve(true);
            }
        };
        const deadline = setTimeout(() => {
            observer.disconnect();
            image.removeEventListener('load', check);
            reject(Error('Image upload did not finish'));
        }, 20000);
        const observer = new MutationObserver(check);
        observer.observe(image, {attributes: true, attributeFilter: ['src', 'srcset']});
        image.addEventListener('load', check);
        check();
    })""", remote)
    return target


def display_clock(when):
    return f"{when.hour % 12 or 12}:{when:%M %p}"


def date_pattern(when):
    return (
        rf"(?:\b{when:%Y-%m-%d}\b|\b0?{when.month}/0?{when.day}(?:/{when.year})?\b|"
        rf"\b(?:{when:%B}|{when:%b})\.?\s+0?{when.day}\b(?:,?\s+{when.year}\b)?)"
    )


def confirms_time(value, when):
    date_match = re.search(date_pattern(when), value, re.I)
    if not date_match:
        return False
    following = value[date_match.end():]
    if re.match(r"(?:[,/\s]+\d{4}\b|/\d{2}\b)", following):
        return False
    return bool(re.search(
        rf"\b(?:0?{when.hour % 12 or 12}:{when:%M}\s*{when:%p}|{when:%H:%M}(?!\s*[AP]M))\b",
        value, re.I,
    ))


def select_calendar(scope, when):
    target_month = when.year * 12 + when.month
    calendar = named(scope, "grid", re.compile(r"^Calendar, "))
    for _ in range(25):
        expect(calendar).to_be_visible()
        label = calendar.evaluate("""node => node.getAttribute('aria-label') ||
            (node.getAttribute('aria-labelledby') || '').split(' ')
                .map(id => document.getElementById(id)?.textContent).join(' ').trim()""")
        if not label or not label.startswith("Calendar, "):
            raise WorkflowError("The calendar month could not be verified.")
        current = datetime.strptime(label.removeprefix("Calendar, "), "%B %Y")
        current_month = current.year * 12 + current.month
        if current_month == target_month:
            break
        direction = "Next month" if target_month > current_month else "Previous month"
        button(scope, direction).click()
        expect(named(scope, "grid", label)).to_have_count(0)
    else:
        raise WorkflowError("The date was outside the available calendar range.")
    day = re.escape(f"{when:%A, %B} {when.day}")
    label = re.compile(rf"(?:^|, ){day}(?:, {when.year}(?=$|[, ])|$|,(?!\s*\d{{4}}\b))", re.I)
    day_button = one(named(calendar, "button", label))
    day_cell = one(named(calendar, "gridcell", label))
    dated_button = one(calendar.locator(f'button[data-date="{when:%Y-%m-%d}"]'))
    expect(day_button.or_(day_cell).or_(dated_button).first).to_be_visible()
    action = day_button.or_(dated_button)
    choice = action if action.count() else day_cell
    expect(choice).to_be_enabled()
    choice.click()


def set_schedule_fields(scope, when):
    combo = one(scope.locator('input[type="datetime-local"]'))
    date_input = one(scope.locator('input[type="date"]'))
    time_input = one(scope.locator('input[type="time"]'))
    allowed = combo.or_(date_input).or_(scope.get_by_role("grid")).or_(one(field(scope, "Date")))
    allowed.first.wait_for()
    if combo.count():
        value = when.strftime("%Y-%m-%dT%H:%M")
        combo.fill(value)
        expect(combo).to_have_value(re.compile(rf"^{value}(?::00(?:\.0+)?)?$"))
        return
    if date_input.count():
        date_input.fill(when.date().isoformat())
        expect(date_input).to_have_value(when.date().isoformat())
    elif scope.get_by_role("grid").count():
        select_calendar(scope, when)
        expect(text(scope, re.compile(date_pattern(when), re.I)).filter(visible=True).first).to_be_visible()
    else:
        date_input = one(field(scope, "Date"))
        value = f"{when.month}/{when.day}/{when.year}"
        date_input.fill(value)
        date_input.blur()
        expect(date_input).to_have_value(re.compile(rf"^0?{when.month}/0?{when.day}/{when.year}$"))
    if time_input.count():
        time_input.fill(when.strftime("%H:%M"))
        expect(time_input).to_have_value(re.compile(rf"^{when:%H:%M}(?::00(?:\.0+)?)?$"))
    elif named(scope, "spinbutton", "Hours").count():
        set_clock_segments(scope, when)
    else:
        time_input = one(field(scope, "Time"))
        value = display_clock(when)
        time_input.fill(value)
        time_input.blur()
        expect(time_input).to_have_value(re.compile(rf"^0?{re.escape(value)}$", re.I))


def set_clock_segments(scope, when):
    for label, value, expected in (
        ("Hours", f"{when.hour % 12 or 12:02}", str(when.hour % 12 or 12)),
        ("Minutes", f"{when:%M}", str(when.minute)),
        ("AM/PM", when.strftime("%p")[0], "1" if when.hour < 12 else "2"),
    ):
        set_segment(scope, label, value, expected)


def set_segment(scope, label, value, expected):
    segment = named(scope, "spinbutton", label)
    segment.click()
    segment.press_sequentially(value)
    expect(segment).to_have_attribute("aria-valuenow", str(expected))


def apply_choice(scope, label, checked=True):
    choice = one(named(scope, "checkbox", label).or_(named(scope, "radio", label)).or_(
        named(scope, "switch", label)
    ))
    choice.set_checked(checked)
    if checked:
        expect(choice).to_be_checked()
    else:
        expect(choice).not_to_be_checked()


def scheduled_article(row, when):
    stamp = row.locator("time[datetime]")
    if stamp.count() == 1:
        value = stamp.get_attribute("datetime") or ""
        try:
            parsed = datetime.fromisoformat(value)
            if "T" in value:
                return parsed.replace(tzinfo=parsed.tzinfo or EASTERN).astimezone(EASTERN) == when
        except ValueError:
            pass
    return confirms_time(row.inner_text(), when)


def only_click_exact(control):
    expect(control).to_have_count(1)
    expect(control).to_be_enabled()
    control.click()


class Publisher:
    step = "verify starting page"
    screenshot_region = None

    def __init__(self, page):
        self.page = page

    def prepare(self, placement, content):
        raise NotImplementedError

    def submit(self, placement, before_click):
        raise NotImplementedError

    def existing(self, placement, content, *, scheduled_only=False):
        raise NotImplementedError

    def finish_test(self):
        return "The editor may have saved a draft or uploaded an image."


def list_match(title, when, *, scheduled, empty, rows, next_page=None,
               verify_scheduled=scheduled_article):
    """Scan the visible list and its explicit Next controls, with a proved empty/end state."""
    rows, empty = one(rows), one(empty)
    draft = None
    for _ in range(50):
        rows.first.or_(empty.first).first.wait_for()
        if empty.count() and rows.count():
            raise WorkflowError("The platform list returned conflicting results.")
        matches = rows.filter(has=text(rows.page, title)).all()
        if len(matches) > 1 or (draft and matches):
            state = "scheduled article" if scheduled else "draft"
            raise ExistingDraft(f"More than one {state} matches this title.")
        if matches:
            row = matches[0]
            href = row.evaluate("(row, title) => row.href || [...row.querySelectorAll('a')].find("
                                "link => link.textContent.trim() === title)?.href", title)
            if not scheduled:
                if not href:
                    raise ExistingDraft("A matching draft exists, but its editor link could not be verified.")
                draft = ArticleDraft(href)
            else:
                if not verify_scheduled(row, when):
                    raise ExistingDraft("The title is already scheduled, but its assigned time could not be confirmed.")
                return href or "verified"
        if next_page is None or not next_page.count() or not next_page.is_enabled():
            return draft
        before = rows.first.inner_text() if rows.count() else None
        next_page.click()
        if before:
            expect(rows.first).not_to_have_text(before)
    raise WorkflowError("The platform list exceeded the duplicate scan limit.")
