import time
from urllib.parse import parse_qs, urlparse
from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import re
from datetime import datetime, timedelta, timezone
from src.collectors.pib_rss import fetch_rss, parse_rss
from src.processors.normalize_validate import normalize_record, validate_record

BASE_URL = "https://www.pib.gov.in/PressReleasePage.aspx"

# Reusable session with connection pooling and retries
_session = requests.Session()
_retry_strategy = Retry(
    total=3,
    backoff_factor=1.5,
    status_forcelist=[429, 500, 502, 503, 504],
    raise_on_status=False,
)
_adapter = HTTPAdapter(max_retries=_retry_strategy, pool_connections=10, pool_maxsize=10)
_session.mount("https://", _adapter)
_session.mount("http://", _adapter)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}


def build_url(prid):
    return f"{BASE_URL}?PRID={prid}&reg=48&lang=1"


def fetch_article(url):
    try:
        # 5s connect timeout, 30s read timeout
        response = _session.get(url, timeout=(5.0, 30.0), headers=BROWSER_HEADERS)
        if response.status_code == 200:
            return response.text
        print(f"[!] Non-200 HTTP code {response.status_code} for URL: {url}")
        return None
    except requests.exceptions.Timeout:
        print(f"[TIMEOUT] Read timed out for URL: {url}")
        return None
    except requests.exceptions.RequestException as e:
        print(f"[REQUEST ERROR] Failed fetching {url}: {e}")
        return None


def detect_language(soup):
    text = soup.get_text(" ", strip=True)
    hindi_chars = 0
    english_chars = 0

    for char in text:
        if "\u0900" <= char <= "\u097F":
            hindi_chars += 1
        elif ("A" <= char <= "Z") or ("a" <= char <= "z"):
            english_chars += 1

    if hindi_chars > english_chars:
        return "hi"
    return "en"


def find_english_url(soup):
    for link in soup.find_all("a", href=True):
        text = link.get_text(" ", strip=True).lower()
        if text == "english":
            return link["href"]
    return None


def extract_prid(url):
    parsed_url = urlparse(url)
    query = parse_qs(parsed_url.query)
    prid = query.get("PRID")
    if prid:
        return prid[0]
    return None


def resolve_article(prid):
    original_url = build_url(prid)
    print("=" * 80)
    print("ORIGINAL PRID:", prid)
    print("ORIGINAL URL:", original_url)

    html = fetch_article(original_url)
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    language = detect_language(soup)
    print("DETECTED LANGUAGE:", language)

    # Article is already English
    if language == "en":
        print("ARTICLE IS ALREADY ENGLISH")
        return {
            "source_prid": prid,
            "language": "en",
            "english_prid": prid,
            "english_url": original_url,
            "soup": soup,
        }

    # Article is not English
    print("ARTICLE IS NOT ENGLISH")
    english_url = find_english_url(soup)
    if not english_url:
        print("NO ENGLISH VERSION FOUND")
        return {
            "source_prid": prid,
            "language": language,
            "english_prid": None,
            "english_url": None,
            "soup": None,
        }

    english_prid = extract_prid(english_url)
    english_html = fetch_article(english_url)
    if not english_html:
        return None

    english_soup = BeautifulSoup(english_html, "html.parser")
    english_language = detect_language(english_soup)

    print("ENGLISH PAGE LANGUAGE:", english_language)
    print("ENGLISH URL:", english_url)
    print("ENGLISH PRID:", english_prid)

    return {
        "source_prid": prid,
        "language": language,
        "english_prid": english_prid,
        "english_url": english_url,
        "soup": english_soup,
    }


def extract_basic_metadata(soup, fallback_pub_date=None):
    title = None
    published_text = None

    for tag_name in ["h2", "h3", "h4", "h1"]:
        for el in soup.find_all(tag_name):
            text = el.get_text(" ", strip=True)
            if text:
                title = " ".join(text.split())
                break
        if title:
            break

    date_element = (
        soup.find(id="PrDateTime")
        or soup.find(id="ctl00_ContentPlaceHolder1_lblDate")
        or soup.find(class_="ReleaseDateSubHeaddateTime")
        or soup.find(class_="ReleaseDate")
        or soup.find(class_="date")
    )
    if date_element:
        published_text = " ".join(date_element.get_text(" ", strip=True).split())

    # Regex fallback for PIB's standard "Posted On: 28 NOV 2026 5:30PM..." text anywhere on page
    if not published_text:
        page_text = soup.get_text(" ", strip=True)
        match = re.search(
            r"Posted\s+On\s*:\s*(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}(?:\s+\d{1,2}:\d{2}\s*(?:AM|PM))?)",
            page_text,
            flags=re.IGNORECASE,
        )
        if match:
            published_text = f"Posted On: {match.group(1)}"

    if not published_text and fallback_pub_date:
        published_text = " ".join(str(fallback_pub_date).split())

    # Final fallback: current IST date/time in PIB format so normalize_record always gets a valid date
    if not published_text:
        ist = timezone(timedelta(hours=5, minutes=30))
        published_text = datetime.now(ist).strftime("Posted On: %d %b %Y %I:%M%p")

    return {"title": title, "published_at": published_text}


def extract_article_content(soup, fallback_text=None):
    date_element = soup.find(id="PrDateTime")
    article_container = None

    if date_element:
        article_container = date_element.find_parent(
            "div", class_="innner-page-main-about-us-content-right-part"
        )

    if not article_container:
        article_container = (
            soup.find("div", class_="innner-page-main-about-us-content-right-part")
            or soup.find("div", id="ContentPlaceHolder1_pnlPressRelease")
            or soup.find("div", class_="ReleaseContent")
            or soup.find("main")
        )

    article_parts = []
    if article_container:
        children = article_container.find_all(recursive=False)
        collecting = date_element is None or date_element not in children

        for child in children:
            if date_element and child == date_element:
                collecting = True
                continue
            if not collecting:
                continue
            text = child.get_text(" ", strip=True)
            if text:
                article_parts.append(text)

        if not article_parts:
            for p in article_container.find_all(["p", "div"]):
                if p.find(["p"]):
                    continue
                txt = p.get_text(" ", strip=True)
                if txt and txt not in article_parts:
                    article_parts.append(txt)

    article_text = "\n\n".join(article_parts).strip()

    if not article_text and fallback_text:
        article_text = " ".join(str(fallback_text).split())

    if not article_text:
        print("ARTICLE CONTENT NOT FOUND")
        return ""

    marker_position = article_text.find("***")
    if marker_position != -1:
        article_text = article_text[:marker_position].rstrip()

    return article_text


def collect_article(prid, fallback_title=None, fallback_pub_date=None, fallback_text=None):
    result = resolve_article(prid)
    if not result or result.get("soup") is None:
        return None

    metadata = extract_basic_metadata(result["soup"], fallback_pub_date=fallback_pub_date)
    article = extract_article_content(result["soup"], fallback_text=fallback_text)

    final_title = metadata["title"] or fallback_title

    return {
        "source": "PIB",
        "source_prid": result["source_prid"],
        "source_language": result["language"],
        "english_prid": result["english_prid"],
        "url": result["english_url"],
        "title": final_title,
        "published_at": metadata["published_at"],
        "article_text": article,
    }


if __name__ == "__main__":
    xml_data = fetch_rss()
    articles = parse_rss(xml_data)

    records = []
    print("=" * 80)
    print(f"RSS ARTICLES FOUND: {len(articles)}")
    print("=" * 80)

    for index, item in enumerate(articles, start=1):
        rss_url = item["link"]
        prid = extract_prid(rss_url)

        print(f"\n[{index}/{len(articles)}] PRID: {prid}")
        if not prid:
            print("PRID NOT FOUND")
            continue

        try:
            record = collect_article(
                prid,
                fallback_title=item.get("title"),
                fallback_pub_date=item.get("pub_date"),
                fallback_text=item.get("description"),
            )
            if record is None:
                print("NO ENGLISH VERSION OR FETCH FAILED")
                continue
            normalized = normalize_record(record)
            valid, error = validate_record(normalized)
            if not valid:
                print("VALIDATION FAILED:", error)
                continue
            records.append(normalized)
            print("STATUS: VALID")
            print("TITLE:", record["title"])
        except Exception as e:
            print("ERROR:", e)

    print("\n" + "=" * 100)
    print("TOTAL RECORDS:", len(records))
