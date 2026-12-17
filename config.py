import json
from os import environ
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = ROOT / "publisher.local.json"
settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
TIME_ZONE = "America/New_York"
EASTERN = ZoneInfo(TIME_ZONE)
GENERATED_CONTENT_FOLDER_ID = settings.get("generated_content_folder_id", "")
ARTICLE_DOCUMENT = "08_Article"
INFOGRAPHIC_DOCUMENT = "09_Infographic"
CAPTION_DOCUMENT = "10_Infographic_Caption"
NOTE_DOCUMENTS = {number: f"0{number}_Text_Post_{number}" for number in range(1, 6)}
ARTICLE_PUBLISH_TIME = "12:00"
NOTE_TIMES = {1: "09:00", 2: "11:00", 3: "13:00", 4: "15:00", 5: "17:00"}
INFOGRAPHIC_SIZE = (1080, 1350)
GODADDY_CATEGORY = "Articles"
EXAMPLE_GODADDY_URL = "https://blog.marketing.godaddy.com/blog/example/posts"
GODADDY_URL = settings.get("godaddy_url", EXAMPLE_GODADDY_URL)
MEDIUM_URL = "https://medium.com/new-story"
MEDIUM_STORIES_URL = "https://medium.com/me/stories"
MEDIUM_ACCOUNT_NAME = "Jackson Viertel"
MEDIUM_TOPICS = (
    "Employee Benefits", "Benefits Communication", "Human Resources",
    "Employee Engagement", "Employee Experience",
)
SUBSTACK_URL = "https://substack.com/"
SUBSTACK_PUBLICATION_URL = "https://jacksonviertel.substack.com"
SUBSTACK_DRAFTS_URL = f"{SUBSTACK_PUBLICATION_URL}/publish/posts/drafts"
SUBSTACK_AUTHOR = "Jackson Viertel"
SUBSTACK_SUBTITLE = "Benefits Transformation"
SUBSTACK_SEND_EMAIL = False
SUBSTACK_TAGS = (
    "Benefits Communication", "Employee Benefits Broker", "Human Resources",
    "Employee Benefits", "Benefits Technology", "Employee Engagement",
)

DOWNLOADS = ROOT / "downloads"
BROWSER_PROFILE = ROOT / "browser_profiles" / "chrome"
LOGS = ROOT / "logs"
DATA_HOME = Path(environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "BTGWeeklyPublisher"
OAUTH_CLIENT = Path(environ.get("BTG_GOOGLE_OAUTH_CLIENT", DATA_HOME / "client_secret.json"))
OAUTH_TOKEN = DATA_HOME / "token.json"
