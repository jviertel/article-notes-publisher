import re

from playwright.sync_api import expect

from clipboard_utils import paste
from config import SUBSTACK_AUTHOR, SUBSTACK_URL
from publishers.common import (
    ExistingDraft, Publisher, WorkflowError, button, check_origin, confirms_time,
    guard, named, note_value, only_click_exact, one, select_calendar, set_clock_segments,
    text, verify_note,
)


def comparable(value):
    return " ".join(value.split())


class SubstackNotes(Publisher):
    def _new(self):
        self.page.goto(SUBSTACK_URL, wait_until="domcontentloaded")
        check_origin(self.page, "substack.com")
        expect(button(self.page, SUBSTACK_AUTHOR)).to_be_visible()
        button(self.page, "Create").click()
        named(self.page, "menuitem", "Note").click()
        composer = one(
            named(self.page, "dialog", "New note").or_(
                self.page.get_by_role("dialog").filter(
                    has=named(self.page, "textbox", "What's on your mind?")
                )
            )
        )
        expect(composer).to_be_visible()
        return composer

    def _editor(self, composer):
        return one(
            named(composer, "textbox", "What's on your mind?").or_(
                composer.locator('[contenteditable="true"].ProseMirror')
            )
        )

    def existing(self, placement, content, *, scheduled_only=False):
        self.step = "check Substack Note drafts and scheduled Notes"
        composer = self._new()
        self.step = "open the Substack Note drafts list"
        button(composer, re.compile(r"^Drafts(?:\s+\d+)?$", re.I)).click()
        heading = named(self.page, "heading", "Drafts")
        drafts = one(self.page.get_by_role("dialog").filter(has=heading))
        expect(drafts).to_be_visible()
        self.step = "read the Substack Note drafts and scheduled Notes"
        ready = button(drafts, re.compile(r"Create new", re.I)).or_(
            text(drafts, re.compile(r"^No (?:drafts|notes)(?: yet)?\.?$", re.I))
        )
        expect(one(ready).first).to_be_visible()
        wanted = comparable(content.notes[placement.number])
        prefix = wanted[:32]
        candidates = drafts.get_by_role("button").filter(has_text=re.compile(re.escape(prefix), re.I))
        candidates = candidates.or_(drafts.get_by_role(
            "button", name=re.compile(re.escape(prefix), re.I)
        ))
        count = candidates.count()
        if count > 1:
            raise ExistingDraft("Several Substack Note drafts share this opening. Review them before rerunning.")
        if not count:
            return None
        row = candidates
        details = row.inner_text()
        scheduled = bool(re.search(r"\bScheduled for\b", details, re.I))
        correct_time = scheduled and confirms_time(details, placement.when)
        row.click()
        editor = self._editor(composer)
        expect(editor).to_be_visible()
        if note_value(editor).replace("\u00a0", " ") != content.notes[placement.number].replace("\u00a0", " "):
            raise ExistingDraft("A Note draft shares this opening but the full text differs. Review it before rerunning.")
        if correct_time:
            return "verified"
        if scheduled:
            raise ExistingDraft("The same Note already has a schedule that differs or cannot be verified.")
        raise ExistingDraft("An identical Note draft already exists. Review it before rerunning.")

    def prepare(self, placement, content):
        self.step = "open Note and paste original text"
        self.composer = self._new()
        self.screenshot_region = self.composer
        self.editor = self._editor(self.composer)
        self.value = content.notes[placement.number]
        paste(self.page, self.editor, self.value)
        if comparable(note_value(self.editor)) == comparable(self.value) and note_value(self.editor) != self.value:
            # Paste each line separately when the editor collapses blank lines in a multiline paste.
            self.editor.press("Control+a")
            self.editor.press("Backspace")
            for index, line in enumerate(self.value.split("\n")):
                if index:
                    self.page.keyboard.press("Enter")
                if line:
                    paste(self.page, self.editor, line, click=False)
        verify_note(self.editor, self.value)
        self._set_schedule(placement.when)
        verify_note(self.editor, self.value)

    def _set_schedule(self, when):
        self.step = "open the Substack Note scheduling calendar"
        label = re.compile(
            r"^(?:Schedule(?: (?:this )?note| for later)?|Calendar|(?:Set|Choose) (?:a )?date and time)$", re.I,
        )
        calendar = one(button(self.composer, label)).filter(has_not_text=re.compile(r"^\s*Schedule\s*$"))
        calendar.click()
        heading = named(self.page, "heading", re.compile(r"^Schedule (?:this )?note$", re.I))
        dialog = one(named(self.page, "dialog", re.compile(r"^Schedule (?:this )?note$", re.I)).or_(
            self.page.get_by_role("dialog").filter(has=heading)
        ))
        expect(dialog).to_be_visible()
        self.screenshot_region = dialog
        self.step = "select the Substack Note calendar date"
        select_calendar(dialog, when)
        self.step = "set the Substack Note time"
        time = one(dialog.locator('input[type="time"]'))
        if time.count():
            time.fill(when.strftime("%H:%M"))
            expect(time).to_have_value(re.compile(rf"^{when:%H:%M}(?::00(?:\.0+)?)?$"))
        else:
            set_clock_segments(dialog, when)
        self.step = "verify and save the Substack Note date and time"
        summary = text(dialog, re.compile(r"^Schedule for ", re.I))
        if not confirms_time(summary.inner_text(), when):
            raise WorkflowError("Substack's calendar summary differs from the requested schedule.")
        button(dialog, "Save").click()
        expect(dialog).to_be_hidden()
        self.screenshot_region = self.composer
        expect(button(self.composer, "Schedule").filter(
            has_text=re.compile(r"^\s*Schedule\s*$")
        )).to_be_enabled()

    def submit(self, placement, before_click):
        self.step = "submit the scheduled Note"
        guard(self.page, placement.when)
        verify_note(self.editor, self.value)
        final = button(self.composer, "Schedule").filter(has_text=re.compile(r"^\s*Schedule\s*$"))
        expect(final).to_be_enabled()
        before_click()
        only_click_exact(final)
        expect(self.composer).to_be_hidden()

    def finish_test(self):
        button(self.composer, "Cancel").click()
        discard = button(self.page, "Discard").or_(button(self.page, "Discard note")).or_(
            button(self.page, "Discard draft")
        )
        ready = one(discard).or_(button(self.page, "Create")).first
        ready.wait_for()
        if one(discard).count():
            one(discard).click()
            expect(self.composer).to_be_hidden()
            return "Discarded the unscheduled test Note."
        return "The test Note may be in Substack Drafts."
