"""Single source of truth for Literature-Screen version and update policy."""
import json
from pathlib import Path


APP_VERSION = "1.1.0"
GITHUB_RELEASES_URL = "https://github.com/cHEn525s/Literature-Screen/releases"
_channel_path = Path(__file__).with_name("resources") / "release-channel.json"
_channel = json.loads(_channel_path.read_text(encoding="utf-8")) if _channel_path.is_file() else {}
DEFAULT_FEED_URL = _channel.get("feed_url", "")
DEFAULT_PUBLISHER = _channel.get("publisher", "")
