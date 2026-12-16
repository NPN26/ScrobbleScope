import os
import sys
import time
import requests
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("TOKEN")
BASE_URL = "https://api.listenbrainz.org"
RATE_LIMIT_DELAY = 1.0

if not TOKEN:
    sys.exit("Set the TOKEN environment variable first.")

AUTH_HEADER = {"Authorization": f"Token {TOKEN}"}


def get_listens(user, count=100, min_ts=None, max_ts=None):
    """
    Fetch listens from ListenBrainz.

    min_ts: return listens with listened_at > min_ts
    max_ts: return listens with listened_at < max_ts
    """
    url = f"{BASE_URL}/1/user/{user}/listens"

    params = {"count": count}
    if min_ts is not None:
        params["min_ts"] = int(min_ts)
    if max_ts is not None:
        params["max_ts"] = int(max_ts)

    for attempt in range(5):
        try:
            resp = requests.get(
                url,
                headers=AUTH_HEADER,
                params=params,
                timeout=30
            )

            if resp.status_code == 200:
                return resp.json().get("payload", {})

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", 5))
                print(f"Rate limited. Sleeping {retry_after}s...")
                time.sleep(retry_after)
                continue

            if resp.status_code in (500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue

            print(f"Error fetching listens: {resp.status_code} - {resp.text}")
            return None

        except requests.RequestException as e:
            print(f"Request error: {e}")
            time.sleep(2 ** attempt)

    return None


def get_metadata(mbids):
    """Fetch recording metadata in bulk via POST."""
    if not mbids:
        return {}

    url = f"{BASE_URL}/1/metadata/recording/"
    payload = {"recording_mbids": mbids}

    for attempt in range(5):
        try:
            resp = requests.post(
                url,
                headers=AUTH_HEADER,
                json=payload,
                timeout=30
            )

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", 5))
                time.sleep(retry_after)
                continue

            if resp.status_code in (500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue

            print(f"Error fetching metadata: {resp.status_code} - {resp.text}")
            return {}

        except requests.RequestException as e:
            print(f"Request error: {e}")
            time.sleep(2 ** attempt)

    return {}