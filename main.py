import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from playwright.sync_api import Error as BrowserError

from browser_manager import GODADDY_TAB_REQUIRED, BrowserConnectionError, browser, login_state, resume_login
from config import (
    ARTICLE_DOCUMENT, ARTICLE_PUBLISH_TIME, CAPTION_DOCUMENT, DOWNLOADS, EASTERN,
    EXAMPLE_GODADDY_URL, GENERATED_CONTENT_FOLDER_ID, GODADDY_URL,
    INFOGRAPHIC_DOCUMENT, LOGS, NOTE_DOCUMENTS, NOTE_TIMES,
)
from content_loader import load_week
from google_drive import Drive, DriveError
from publishers.common import ArticleDraft, ExistingDraft, Placement, WorkflowError
from publishers.godaddy import GoDaddy, title_error as godaddy_title_error
from publishers.medium import Medium
from publishers.substack_articles import SubstackArticles
from publishers.substack_notes import SubstackNotes


@dataclass(frozen=True)
class Workflow:
    label: str
    site: str
    publisher: type
    uses_caption: bool = False


WORKFLOWS = {
    "godaddy": Workflow("GoDaddy articles", "godaddy", GoDaddy, True),
    "medium": Workflow("Medium articles", "medium", Medium, True),
    "substack-articles": Workflow("Substack articles", "substack", SubstackArticles),
    "substack-notes": Workflow("Substack Notes", "substack", SubstackNotes),
}
RUN_LOG = LOGS / "placements.jsonl"
RESULTS = ("scheduled", "already scheduled", "failed", "uncertain", "skipped", "tested", "validated")
RESET_AFTER_DELETION = "reset after deletion"


def next_monday(today):
    return today + timedelta(days=7 - today.weekday())


def week_of(day):
    return day - timedelta(days=day.weekday())


def generate_plan(selected, days, note_numbers):
    for workflow in selected:
        for day in days:
            if workflow == "substack-notes":
                for number in note_numbers:
                    when = datetime.combine(day, time.fromisoformat(NOTE_TIMES[number]), EASTERN)
                    yield Placement(workflow, when, number)
            else:
                when = datetime.combine(day, time.fromisoformat(ARTICLE_PUBLISH_TIME), EASTERN)
                yield Placement(workflow, when)


def menu():
    print("\nBTG WEEKLY CONTENT PUBLISHER\n")
    for line in (
        "1. Run all publishing workflows",
        "2. Run GoDaddy articles only",
        "3. Run Medium articles only",
        "4. Run Substack articles only",
        "5. Run Substack Notes only",
        "6. Validate Google Drive content only",
        "7. Run test mode",
        "8. Exit",
    ):
        print(line)
    choice = input("\nChoose a workflow [1–8]: ").strip()
    if choice not in "12345678" or len(choice) != 1:
        raise ValueError("Choose a menu option from 1 through 8.")
    if choice == "8":
        return None, ()
    if choice == "7":
        options = tuple(WORKFLOWS)
        label = input("Test all workflows, or enter 2 (GoDaddy), 3 (Medium), 4 (Substack article), 5 (Notes): ").strip()
        if not label:
            return "test", options
        if label not in {"2", "3", "4", "5"}:
            raise ValueError("Choose a supported test workflow.")
        return "test", (options[int(label) - 2],)
    if choice == "1" or choice == "6":
        return ("validate" if choice == "6" else "live"), tuple(WORKFLOWS)
    key = tuple(WORKFLOWS)[int(choice) - 2]
    return "live", (key,)


def options(argv=None):
    parser = argparse.ArgumentParser(description="Prepare and schedule BTG content in Eastern time.")
    parser.add_argument("--mode", choices=("validate", "test", "live"))
    parser.add_argument(
        "--browser", choices=("existing", "dedicated"), default="dedicated",
        help="Use signed-in Chrome tabs or launch the dedicated publisher profile",
    )
    parser.add_argument("--workflow", choices=("all", *WORKFLOWS), default="all")
    parser.add_argument("--week", type=date.fromisoformat, help="Monday in YYYY-MM-DD format")
    parser.add_argument("--date", type=date.fromisoformat, help="Run a single date in YYYY-MM-DD format")
    parser.add_argument("--note", type=int, choices=NOTE_TIMES, help="Run a single Note number")
    args = parser.parse_args(argv)
    if args.mode is None and (args.week or args.date or args.note or args.workflow != "all"):
        parser.error("Specify --mode when using command-line filters.")
    return args


def select_dates(args, selected, mode):
    today = datetime.now(EASTERN).date()
    default = next_monday(today)
    if args.mode is None:
        print(f"Upcoming publication week: {default} through {default + timedelta(days=6)}")
        proposed = input("Press Enter to confirm the week, or enter another Monday (YYYY-MM-DD): ").strip()
        monday = date.fromisoformat(proposed) if proposed else default
        single = input("Press Enter for the full week, or enter one date (YYYY-MM-DD): ").strip()
        single = date.fromisoformat(single) if single else None
        note = input("Press Enter for all Notes, or enter one Note number (1–5): ").strip() if (
            "substack-notes" in selected
        ) else ""
        number = int(note) if note else None
    else:
        single, number = args.date, args.note
        monday = args.week or (week_of(single) if single else default)
    if monday.weekday() != 0:
        raise ValueError("Select a Monday as the start of the publication week.")
    sunday = monday + timedelta(days=6)
    if single and not monday <= single <= sunday:
        raise ValueError("The selected date falls outside the publication week.")
    if number is not None and (number not in NOTE_TIMES or "substack-notes" not in selected):
        raise ValueError("Select a Note number from 1–5 in a run that includes Substack Notes.")
    days = [single] if single else [monday + timedelta(days=offset) for offset in range(7)]
    notes = [number] if number is not None else list(NOTE_TIMES)
    if mode == "test":
        print("Test mode stops before scheduling. Editors may save article drafts and uploaded images.")
    return monday, sunday, days, notes


@contextmanager
def run_lock():
    # The Windows launcher, the persistent Chrome profile, and the log all belong to one run.
    import msvcrt

    LOGS.mkdir(parents=True, exist_ok=True)
    with (LOGS / "publisher.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ValueError("Another publisher run is already open.") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def read_history():
    if not RUN_LOG.exists():
        return {}
    history = {}
    with RUN_LOG.open(encoding="utf-8") as records:
        for line in records:
            try:
                result = json.loads(line)
                if result["status"] in {"scheduled", "already scheduled", "submitted", "uncertain"}:
                    history[result["key"]] = result["status"]
                elif result["status"] == RESET_AFTER_DELETION:
                    history.pop(result["key"], None)
            except (KeyError, ValueError, TypeError):
                raise ValueError("The scheduling log contains a damaged record. Review it before running live.") from None
    return history


def source_error(placement, content):
    keys = (
        (NOTE_DOCUMENTS[placement.number],)
        if placement.number is not None else
        (ARTICLE_DOCUMENT, INFOGRAPHIC_DOCUMENT, CAPTION_DOCUMENT)
        if WORKFLOWS[placement.workflow].uses_caption else
        (ARTICLE_DOCUMENT, INFOGRAPHIC_DOCUMENT)
    )
    errors = [content.errors[key] for key in ("date", *keys) if key in content.errors]
    if placement.workflow == "godaddy" and content.article:
        if issue := godaddy_title_error(content.article.title):
            errors.append(issue)
    return " ".join(errors)


def item_name(placement, content):
    if placement.number is not None:
        return f"Note {placement.number}"
    return content.article.title if content and content.article else "Article"


def placement_key(placement, content):
    raw = (content.notes.get(placement.number, "") if placement.number is not None else
           item_name(placement, content))
    fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{placement.workflow}|{placement.when.isoformat()}|{placement.number or 0}|{fingerprint}"


def record(item, content, status, *, error="", step="", url=None):
    key = placement_key(item, content)
    data = {
        "key": key,
        "logged_at": datetime.now(EASTERN).isoformat(),
        "workflow": item.workflow,
        "platform": WORKFLOWS[item.workflow].site,
        "content_type": "note" if item.number is not None else "article",
        "date": item.date.isoformat(),
        "time": item.when.strftime("%H:%M"),
        "time_zone": EASTERN.key,
        "item": item_name(item, content),
        "status": status,
        "url": url if url != "verified" else None,
        "step": step,
        "error": error,
    }
    with RUN_LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False) + "\n")
        handle.flush()
        if status == "submitted":
            from os import fsync
            fsync(handle.fileno())
    return data


def screenshot(workflow, publisher, now):
    region = publisher.screenshot_region
    if region is None:
        return
    marker = now.strftime("%Y%m%d-%H%M%S-%f")
    try:
        if region.is_visible() and not region.locator('input[type="password"]').count():
            region.screenshot(
                path=str(LOGS / f"{marker}-{workflow}.png"), timeout=2500,
                mask=[region.locator("input[type='email'], input[type='password'], [autocomplete='username']")],
            )
    except BrowserError:
        pass


def run_workflow(publisher, items, prepared, mode, history):
    stopped = False
    site = WORKFLOWS[items[0].workflow].site
    for item in items:
        content = prepared[item.date]
        if stopped:
            yield record(item, content, "skipped", error="The earlier platform check stopped this workflow.")
            continue
        if item.when <= datetime.now(EASTERN):
            yield record(item, content, "skipped", error="The assigned publication time has passed.")
            continue
        if issue := resume_login(publisher.page, site):
            yield record(item, content, "skipped", step="sign in", error=issue)
            stopped = True
            continue
        submitted = False
        key = placement_key(item, content)
        publisher.screenshot_region = None

        def before_click():
            nonlocal submitted
            record(item, content, "submitted", step=publisher.step)
            history[key] = "submitted"
            submitted = True

        try:
            existing = publisher.existing(item, content)
            if existing and not isinstance(existing, ArticleDraft):
                yield record(item, content, "already scheduled", url=existing)
                history[key] = "already scheduled"
                continue
            previous = history.get(key)
            pending_draft = isinstance(existing, ArticleDraft) and previous in {"submitted", "uncertain"}
            can_resume = pending_draft and (
                mode == "test" or (
                    item.workflow == "substack-articles" and publisher.can_retry_draft(item, content, existing)
                )
            )
            if not can_resume and previous in {"scheduled", "already scheduled", "submitted", "uncertain"}:
                yield record(
                    item, content, "uncertain", step=publisher.step,
                    error="Prior scheduling is in the local log. No exact match was verified. Review the platform.",
                )
                history[key] = "uncertain"
                continue
            if isinstance(existing, ArticleDraft):
                publisher.prepare(item, content, draft=existing)
            else:
                publisher.prepare(item, content)
            if mode == "test":
                yield record(item, content, "tested", error=publisher.finish_test())
                continue
            publisher.submit(item, before_click)
            verified = publisher.existing(item, content, scheduled_only=True)
            if not verified:
                raise WorkflowError("The finished placement could not be verified in the platform's scheduled list.")
            yield record(item, content, "scheduled", url=verified)
            history[key] = "scheduled"
        except (WorkflowError, BrowserError, AssertionError) as error:
            failed_step = publisher.step
            block, expired = login_state(publisher.page)
            lines = str(error).splitlines()
            detail = lines[0] if lines else type(error).__name__
            if isinstance(error, BrowserError):
                waiting = next((line.strip() for line in lines[1:] if line.strip().startswith("- waiting for ")), "")
                if waiting:
                    detail += f" {waiting.removeprefix('- ')}"
            detail = re.sub(r"https?://[^\s\"'<>]+", "[page URL]", detail)
            description = block or detail[:320]
            if not block and not expired and not isinstance(error, ExistingDraft):
                screenshot(item.workflow, publisher, datetime.now(EASTERN))
            if submitted:
                verified = None
                if not block:
                    try:
                        verified = publisher.existing(item, content, scheduled_only=True)
                    except (WorkflowError, BrowserError, AssertionError):
                        pass
                if verified:
                    yield record(item, content, "scheduled", url=verified)
                    history[key] = "scheduled"
                    continue
                yield record(item, content, "uncertain", step=failed_step, error=description)
                history[key] = "uncertain"
                stopped = bool(block)
            else:
                if expired:
                    block = resume_login(publisher.page, site)
                    description = block or "The login expired during this item. Review any draft before rerunning it."
                status = "skipped" if block or isinstance(error, ExistingDraft) else "failed"
                yield record(item, content, status, step=failed_step, error=description)
                stopped = bool(block) or (isinstance(error, WorkflowError) and error.stop_platform and not expired)


def report(records, monday, sunday):
    print(f"\nBTG WEEKLY PUBLISHING REPORT\n{monday} through {sunday} (Eastern)\n")
    counts = Counter(row["status"] for row in records)
    for key, workflow in WORKFLOWS.items():
        rows = [row for row in records if row["workflow"] == key]
        if rows:
            complete = sum(row["status"] in {"scheduled", "already scheduled", "tested", "validated"} for row in rows)
            print(f"{workflow.label:<22} {complete}/{len(rows)}")
    print(f"\n{'Total expected':<22} {len(records)}")
    for status in RESULTS:
        print(f"{status.capitalize():<22} {counts[status]}")
    for row in records:
        if row["error"]:
            print(f"{row['date']} {row['time']} | {row['workflow']} | {row['item']} | "
                  f"{row['status']} | {row['step']} {row['error']}".strip())
    print(f"\nReport log: {RUN_LOG}")
    return int(bool(counts["failed"] or counts["uncertain"] or counts["skipped"]))


def main(argv=None):
    args = options(argv)
    try:
        if args.mode is None:
            mode, selected = menu()
            if mode is None:
                return 0
        else:
            mode = args.mode
            selected = tuple(WORKFLOWS) if args.workflow == "all" else (args.workflow,)
        if not GENERATED_CONTENT_FOLDER_ID:
            raise ValueError("Set generated_content_folder_id in publisher.local.json before running the publisher.")
        if mode != "validate" and "godaddy" in selected and GODADDY_URL == EXAMPLE_GODADDY_URL:
            raise ValueError("Set godaddy_url in publisher.local.json before running GoDaddy.")
        monday, sunday, days, notes = select_dates(args, selected, mode)
        plan = list(generate_plan(selected, days, notes))
        print(f"\nPublication week: {monday} through {sunday} (Eastern). Mode: {mode}.")
        with run_lock():
            history = read_history() if mode == "live" else {}
            print("Retrieving the selected Google Drive content.")
            with Drive() as drive:
                prepared = load_week(
                    drive, days, DOWNLOADS, articles=any(key != "substack-notes" for key in selected),
                    captions=any(WORKFLOWS[key].uses_caption for key in selected),
                    note_numbers=notes if "substack-notes" in selected else (),
                )
            records, ready = [], []
            for day, content in prepared.items():
                for warning in content.warnings:
                    print(f"{day}: {warning}")
            print("\nPlanned placements (Eastern)")
            for item in plan:
                content = prepared[item.date]
                error = source_error(item, content)
                print(f"{item.date} {item.when:%H:%M} | {WORKFLOWS[item.workflow].label} | "
                      f"{item_name(item, content)}{' | ' + error if error else ''}")
                if error:
                    records.append(record(item, content, "skipped", error=error, step="validate source content"))
                elif mode == "validate":
                    records.append(record(item, content, "validated"))
                else:
                    ready.append(item)
            if ready:
                try:
                    with browser((WORKFLOWS[item.workflow].site for item in ready), mode=args.browser) as pages:
                        for key in selected:
                            items = [item for item in ready if item.workflow == key]
                            if items:
                                workflow = WORKFLOWS[key]
                                if workflow.site not in pages:
                                    records.extend(
                                        record(item, prepared[item.date], "skipped",
                                               step="find GoDaddy Blog tab", error=GODADDY_TAB_REQUIRED)
                                        for item in items
                                    )
                                    continue
                                publisher = workflow.publisher(pages[workflow.site])
                                records.extend(run_workflow(publisher, items, prepared, mode, history))
                except (BrowserError, BrowserConnectionError) as error:
                    reason = str(error) if isinstance(error, BrowserConnectionError) else (
                        "Chrome could not open the publishing tabs or the browser connection ended."
                    )
                    completed = {(row["workflow"], row["date"], row["time"]) for row in records}
                    for item in ready:
                        if (item.workflow, item.date.isoformat(), item.when.strftime("%H:%M")) not in completed:
                            records.append(record(item, prepared[item.date], "failed", step="Chrome connection",
                                                  error=reason))
            return report(records, monday, sunday)
    except (ValueError, DriveError, OSError) as error:
        print(f"Publisher stopped: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nPublisher stopped. Check the local log for any submission that needs verification.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
