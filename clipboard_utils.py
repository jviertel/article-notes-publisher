from base64 import b64encode
from io import BytesIO

from PIL import Image


def paste(page, target, text, *, html=None, click=True):
    page.bring_to_front()
    if click:
        target.click()
    entries = {"text/plain": text}
    if html is not None:
        entries["text/html"] = f"<!doctype html><html><body>{html}</body></html>"
    page.evaluate(
        """async entries => {
            const data = Object.fromEntries(Object.entries(entries).map(
                ([type, value]) => [type, new Blob([value], {type})]
            ));
            await navigator.clipboard.write([new ClipboardItem(data)]);
        }""",
        entries,
    )
    page.keyboard.press("Control+v")


def paste_image(page, path):
    with Image.open(path) as image, BytesIO() as buffer:
        image.save(buffer, format="PNG")
        png = b64encode(buffer.getvalue()).decode("ascii")
    page.bring_to_front()
    page.evaluate(
        """async image => {
            const png = Uint8Array.from(atob(image), character => character.charCodeAt(0));
            await navigator.clipboard.write([new ClipboardItem({
                "image/png": new Blob([png], {type: "image/png"})
            })]);
        }""",
        png,
    )
    page.keyboard.press("Control+v")
