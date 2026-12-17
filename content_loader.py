from dataclasses import dataclass, field
from datetime import date
from html import escape
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

from config import ARTICLE_DOCUMENT, CAPTION_DOCUMENT, GENERATED_CONTENT_FOLDER_ID
from config import INFOGRAPHIC_DOCUMENT, INFOGRAPHIC_SIZE, NOTE_DOCUMENTS
from google_drive import DOC_MIME, FOLDER_MIME, IMAGE_FORMATS, DriveError, fetch_image


class ContentError(ValueError):
    pass


@dataclass(frozen=True)
class Article:
    title: str
    html: str
    text: str


@dataclass
class DailyContent:
    date: date
    article: Article | None = None
    infographic: Path | None = None
    caption: str | None = None
    notes: dict[int, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def document_tab(document):
    if "tabs" not in document:
        return document
    tabs = document["tabs"]
    if len(tabs) != 1 or tabs[0].get("childTabs"):
        raise ContentError("Expected one Google Docs tab.")
    return tabs[0]["documentTab"]


def checked_text(element):
    if "textRun" not in element:
        raise ContentError("The source contains an unsupported non-text element.")
    return element["textRun"]["content"]


def paragraph_text(paragraph):
    return "".join(map(checked_text, paragraph.get("elements", []))).removesuffix("\n")


def paragraphs(tab):
    for block in tab.get("body", {}).get("content", []):
        if "paragraph" in block:
            yield block["paragraph"]
        elif "sectionBreak" not in block:
            raise ContentError("The source contains an unsupported block, such as a table.")


def plain_document(document, *, preserve_links=False):
    lines = []
    for paragraph in paragraphs(document_tab(document)):
        parts = []
        active_url = None
        link_text = ""
        for element in paragraph.get("elements", []):
            text = checked_text(element)
            url = element["textRun"].get("textStyle", {}).get("link", {}).get("url")
            if preserve_links and active_url and url != active_url and not visible_url(link_text, active_url):
                raise ContentError("A Note hides a link behind other words. Plain-text paste would lose the link.")
            link_text = (link_text if url == active_url else "") + text.rstrip("\n")
            active_url = url
            parts.append(text)
        if preserve_links and active_url and not visible_url(link_text, active_url):
            raise ContentError("A Note hides a link behind other words. Plain-text paste would lose the link.")
        lines.append("".join(parts).removesuffix("\n"))
    if not preserve_links:
        start = next((index for index, line in enumerate(lines) if line.strip()), len(lines))
        end = len(lines) - next((index for index, line in enumerate(reversed(lines)) if line.strip()), len(lines))
        lines = lines[start:end]
    value = "\n".join(lines)
    if not value.strip():
        raise ContentError("The document is empty.")
    return value


def visible_url(text, url):
    visible = text.strip()
    return visible == url or f"https://{visible}" == url or f"http://{visible}" == url


HEADINGS = {f"HEADING_{number}": f"h{number}" for number in range(1, 7)}


def paragraph_html(paragraph, styles):
    style = paragraph.get("paragraphStyle", {})
    named = style.get("namedStyleType", "NORMAL_TEXT")
    text_style = styles.get(named, {}).get("textStyle", {})
    chunks = []
    elements = paragraph.get("elements", [])
    for index, element in enumerate(elements):
        text = checked_text(element)
        if index == len(elements) - 1:
            text = text.removesuffix("\n")
        if not text:
            continue
        run = element["textRun"].get("textStyle", {})
        rendered = escape(text).replace("\n", "<br>").replace("\v", "<br>")
        for key, tag in (("bold", "strong"), ("italic", "em"), ("underline", "u"), ("strikethrough", "s")):
            if run.get(key, text_style.get(key, False) if named not in HEADINGS else False):
                rendered = f"<{tag}>{rendered}</{tag}>"
        if link := run.get("link"):
            url = link.get("url", "")
            if urlsplit(url).scheme not in {"https", "http", "mailto", "tel"}:
                raise ContentError("The article contains a link that cannot be transferred safely.")
            rendered = f'<a href="{escape(url, quote=True)}">{rendered}</a>'
        chunks.append(rendered)
    return "".join(chunks) or "<br>"


def list_markup(entries, index, lists):
    bullet = entries[index][0]["paragraphStyle"]["bullet"]
    list_id, depth = bullet["listId"], bullet.get("nestingLevel", 0)
    levels = lists.get(list_id, {}).get("listProperties", {}).get("nestingLevels", [])
    if depth >= len(levels):
        raise ContentError("A Google Docs list is missing its numbering style.")
    level = levels[depth]
    glyph = level.get("glyphType", "GLYPH_TYPE_UNSPECIFIED")
    ordered = {"DECIMAL": "1", "ZERO_DECIMAL": "1", "UPPER_ALPHA": "A", "ALPHA": "a",
               "UPPER_ROMAN": "I", "ROMAN": "i"}
    tag = "ol" if glyph in ordered else "ul"
    attributes = f' type="{ordered[glyph]}" start="{int(level.get("startNumber", 1))}"' if tag == "ol" else ""
    items = []
    while index < len(entries):
        paragraph, body = entries[index]
        current = paragraph.get("paragraphStyle", {}).get("bullet", {})
        if current.get("listId") != list_id or current.get("nestingLevel", 0) != depth:
            break
        index += 1
        if index < len(entries):
            nested = entries[index][0].get("paragraphStyle", {}).get("bullet", {})
            if nested.get("listId") == list_id and nested.get("nestingLevel", 0) > depth:
                rendered, index = list_markup(entries, index, lists)
                body += rendered
        items.append(f"<li>{body}</li>")
    return f"<{tag}{attributes}>{''.join(items)}</{tag}>", index


def parse_article(document):
    tab = document_tab(document)
    source = list(paragraphs(tab))
    title_indexes = [
        index for index, paragraph in enumerate(source)
        if paragraph.get("paragraphStyle", {}).get("namedStyleType") == "TITLE"
    ]
    if len(title_indexes) != 1:
        raise ContentError("Expected exactly one Google Docs TITLE paragraph.")
    index = title_indexes[0]
    title = paragraph_text(source[index]).strip()
    body = source[index + 1:]
    lines = [paragraph_text(paragraph) for paragraph in body]
    if not title or not any(line.strip() for line in lines):
        raise ContentError("The article title or body is empty.")
    if any(line.strip().casefold() == title.casefold() for line in lines):
        raise ContentError("The article body repeats the title.")
    styles = {style["namedStyleType"]: style for style in tab.get("namedStyles", {}).get("styles", [])}
    entries = [(paragraph, paragraph_html(paragraph, styles)) for paragraph in body]
    html = []
    index = 0
    while index < len(entries):
        paragraph, text = entries[index]
        style = paragraph.get("paragraphStyle", {})
        if style.get("bullet"):
            markup, index = list_markup(entries, index, tab.get("lists", {}))
            html.append(markup)
            continue
        tag = HEADINGS.get(style.get("namedStyleType"), "p")
        margins = []
        for key, css in (("spaceAbove", "margin-top"), ("spaceBelow", "margin-bottom")):
            value = style.get(key, {})
            if value.get("unit") == "PT":
                margins.append(f"{css}:{float(value.get('magnitude', 0)):g}pt")
        attributes = f' style="{";".join(margins)}"' if margins else ""
        html.append(f"<{tag}{attributes}>{text}</{tag}>")
        index += 1
    return Article(title, "\n".join(html), "\n".join(lines))


def image_info(data):
    try:
        with Image.open(BytesIO(data), formats=list(IMAGE_FORMATS)) as image:
            suffix, size = IMAGE_FORMATS[image.format], image.size
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
        return suffix, size
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise ContentError("The infographic could not be decoded as a supported image.") from None


def load_infographic(drive, document_id, document):
    tab = document_tab(document)
    refs = [
        element["inlineObjectElement"]["inlineObjectId"]
        for paragraph in paragraphs(tab) for element in paragraph.get("elements", [])
        if "inlineObjectElement" in element
    ]
    if len(refs) > 1:
        raise ContentError("The infographic document contains more than one inline object.")
    try:
        if not refs:
            raise DriveError("No inline image.")
        image = tab["inlineObjects"][refs[0]]["inlineObjectProperties"]["embeddedObject"]["imageProperties"]
        data = fetch_image(image.get("contentUri"))
        suffix, size = image_info(data)
    except (KeyError, DriveError, ContentError):
        data = drive.export_infographic(document_id)
        suffix, size = image_info(data)
    return data, suffix, size


def unique(items, name, mime):
    matches = [item for item in items if item["name"] == name]
    if len(matches) != 1:
        raise ContentError(f"{'Duplicate' if matches else 'Missing'} source named {name}.")
    if matches[0]["mimeType"] != mime:
        raise ContentError(f"{name} has the wrong Google Drive file type.")
    return matches[0]["id"]


def load_week(drive, days, directory, *, articles, captions, note_numbers):
    folders = drive.children(GENERATED_CONTENT_FOLDER_ID)
    prepared = {}
    for day in days:
        content = prepared[day] = DailyContent(day)
        try:
            children = drive.children(unique(folders, day.isoformat(), FOLDER_MIME))
        except (ContentError, DriveError) as error:
            content.errors["date"] = str(error)
            continue
        target = directory / day.isoformat()
        target.mkdir(parents=True, exist_ok=True)
        names = []
        if articles:
            names.extend((ARTICLE_DOCUMENT, INFOGRAPHIC_DOCUMENT))
        if captions:
            names.append(CAPTION_DOCUMENT)
        names.extend(NOTE_DOCUMENTS[number] for number in note_numbers)
        note_by_name = {name: number for number, name in NOTE_DOCUMENTS.items()}
        for name in names:
            try:
                document_id = unique(children, name, DOC_MIME)
                document = drive.document(document_id)
                if name == ARTICLE_DOCUMENT:
                    article = parse_article(document)
                    (target / "article_title.txt").write_text(article.title, encoding="utf-8")
                    (target / "article_body.html").write_text(article.html, encoding="utf-8")
                    (target / "article_body.txt").write_text(article.text, encoding="utf-8")
                    content.article = article
                elif name == INFOGRAPHIC_DOCUMENT:
                    data, suffix, size = load_infographic(drive, document_id, document)
                    path = target / f"infographic-{day.isoformat()}{suffix}"
                    path.write_bytes(data)
                    content.infographic = path
                    if size != INFOGRAPHIC_SIZE:
                        content.warnings.append(f"Infographic is {size[0]} × {size[1]} px. Expected 1080 × 1350 px.")
                elif name == CAPTION_DOCUMENT:
                    caption = plain_document(document)
                    (target / "infographic_caption.txt").write_text(caption, encoding="utf-8")
                    content.caption = caption
                else:
                    number = note_by_name[name]
                    post = plain_document(document, preserve_links=True)
                    (target / f"text_post_{number}.txt").write_text(post, encoding="utf-8")
                    content.notes[number] = post
            except (ContentError, DriveError, OSError) as error:
                content.errors[name] = str(error)
    return prepared
