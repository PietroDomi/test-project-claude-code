#!/usr/bin/env python3
"""
Scrape today.it for articles by specific authors and email them to recipients.

Usage:
    # Run once
    python scrape_today.py

    # Run once (no scheduling, ignore config schedule)
    python scrape_today.py --once

    # Use a different config file
    python scrape_today.py --config my_config.yaml

    # Override log level
    python scrape_today.py --log-level DEBUG
"""

import argparse
import email.mime.multipart as mime_multipart
import email.mime.text as mime_text
import html
import logging
import os
import signal
import smtplib
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
import schedule
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
BASE_URL = "https://www.today.it"
REQUEST_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"
)

logger = logging.getLogger("scrape_today")

# ---------------------------------------------------------------------------
# Database helpers — track articles that have already been emailed
# ---------------------------------------------------------------------------

def init_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_articles (
            url       TEXT PRIMARY KEY,
            author    TEXT,
            title     TEXT,
            sent_at   TEXT
        )
        """
    )
    conn.commit()
    return conn


def already_sent(conn: sqlite3.Connection, url: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sent_articles WHERE url = ?", (url,)
    ).fetchone()
    return row is not None


def mark_sent(conn: sqlite3.Connection, url: str, author: str, title: str):
    conn.execute(
        "INSERT OR IGNORE INTO sent_articles (url, author, title, sent_at) VALUES (?, ?, ?, ?)",
        (url, author, title, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Web scraping
# ---------------------------------------------------------------------------

def get_page(url: str) -> BeautifulSoup | None:
    """Fetch a page and return a BeautifulSoup object, or None on failure."""
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "lxml")
    except requests.RequestException as exc:
        logger.warning("Failed to fetch %s: %s", url, exc)
        return None


def extract_article_links(soup: BeautifulSoup, section_url: str) -> list[str]:
    """Return absolute article URLs found on a listing page."""
    links: list[str] = []
    for anchor in soup.select("a[href]"):
        href = anchor["href"]
        # today.it articles end with .html
        if not href.endswith(".html"):
            continue
        absolute = urljoin(section_url, href)
        if absolute.startswith(BASE_URL):
            links.append(absolute)
    # Deduplicate while preserving order
    return list(dict.fromkeys(links))


def extract_article_detail(soup: BeautifulSoup) -> dict | None:
    """Parse a single article page and return its metadata + body."""
    # --- title ---
    title_tag = (
        soup.select_one("h1.article-title")
        or soup.select_one("h1[class*='title']")
        or soup.find("h1")
    )
    title = title_tag.get_text(strip=True) if title_tag else None

    # --- author ---
    author = _extract_author(soup)

    # --- body ---
    body_tag = (
        soup.select_one("div.article-body")
        or soup.select_one("div[class*='body']")
        or soup.select_one("article")
    )
    body_html = str(body_tag) if body_tag else ""
    body_text = body_tag.get_text("\n", strip=True) if body_tag else ""

    if not title:
        return None

    return {
        "title": title,
        "author": author,
        "body_html": body_html,
        "body_text": body_text,
    }


def _extract_author(soup: BeautifulSoup) -> str | None:
    """Try several common patterns to find the author name."""
    # 1. <meta name="author" ...>
    meta = soup.find("meta", attrs={"name": "author"})
    if meta and meta.get("content"):
        return meta["content"].strip()

    # 2. Schema.org JSON-LD
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            import json

            data = json.loads(script.string or "")
            if isinstance(data, list):
                data = data[0]
            author_field = data.get("author")
            if isinstance(author_field, dict):
                return author_field.get("name", "").strip() or None
            if isinstance(author_field, list) and author_field:
                first = author_field[0]
                if isinstance(first, dict):
                    return first.get("name", "").strip() or None
                return str(first).strip() or None
        except (ValueError, TypeError, KeyError):
            continue

    # 3. Common CSS selectors for bylines
    for sel in (
        "span.author-name",
        "a[rel='author']",
        "span[class*='author']",
        "div[class*='author']",
        "p[class*='author']",
        ".byline",
        "[class*='byline']",
    ):
        tag = soup.select_one(sel)
        if tag:
            text = tag.get_text(strip=True)
            if text:
                return text

    return None


def author_matches(found_author: str | None, target_authors: list[str]) -> str | None:
    """Return the matching target author name, or None."""
    if not found_author:
        return None
    normalised = found_author.lower().strip()
    for target in target_authors:
        if target.lower().strip() in normalised or normalised in target.lower().strip():
            return target
    return None


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def send_email(
    smtp_host: str,
    smtp_port: int,
    use_tls: bool,
    username: str,
    password: str,
    from_addr: str,
    to_addrs: list[str],
    subject: str,
    body_html: str,
    body_text: str,
):
    msg = mime_multipart.MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)

    msg.attach(mime_text.MIMEText(body_text, "plain", "utf-8"))
    msg.attach(mime_text.MIMEText(body_html, "html", "utf-8"))

    try:
        if use_tls:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
            server.ehlo()
            server.starttls()
        else:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
            server.ehlo()

        server.login(username, password)
        server.sendmail(from_addr, to_addrs, msg.as_string())
        server.quit()
        logger.info("Email sent to %s", to_addrs)
    except smtplib.SMTPException as exc:
        logger.error("SMTP error: %s", exc)


def build_email_body(article: dict, url: str) -> tuple[str, str]:
    """Return (html_body, text_body) for an article notification."""
    title_escaped = html.escape(article["title"])
    author_escaped = html.escape(article.get("author") or "Unknown")

    html_body = f"""\
<html>
<body style="font-family: Arial, sans-serif; max-width: 700px; margin: auto;">
  <h2>{title_escaped}</h2>
  <p><strong>Autore:</strong> {author_escaped}</p>
  <p><a href="{url}">Leggi l'articolo su today.it</a></p>
  <hr>
  {article["body_html"]}
  <hr>
  <p style="font-size: 0.85em; color: #777;">
    Questa email è stata inviata automaticamente dal scraper today.it.
  </p>
</body>
</html>"""

    text_body = (
        f"{article['title']}\n"
        f"Autore: {article.get('author', 'Unknown')}\n"
        f"Link: {url}\n\n"
        f"{article['body_text']}\n"
    )

    return html_body, text_body


# ---------------------------------------------------------------------------
# Main scraping loop
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def scrape_and_notify(config: dict, conn: sqlite3.Connection):
    """One full scraping + notification pass."""
    authors = [a.strip() for a in config.get("authors", [])]
    if not authors:
        logger.warning("No authors configured — nothing to do.")
        return

    email_cfg = config.get("email", {})
    smtp_user = os.getenv("SMTP_USERNAME", email_cfg.get("from_address", ""))
    smtp_pass = os.getenv("SMTP_PASSWORD", "")
    if not smtp_pass:
        logger.error("SMTP_PASSWORD not set. Cannot send emails.")
        return

    sections = config.get("sections", [""])
    articles_found = 0
    emails_sent = 0

    for section in sections:
        section_url = f"{BASE_URL}/{section}".rstrip("/")
        logger.info("Scraping section: %s", section_url)

        listing_soup = get_page(section_url)
        if listing_soup is None:
            continue

        article_links = extract_article_links(listing_soup, section_url)
        logger.info("  Found %d article links", len(article_links))

        for link in article_links:
            if already_sent(conn, link):
                continue

            article_soup = get_page(link)
            if article_soup is None:
                continue

            detail = extract_article_detail(article_soup)
            if detail is None:
                continue

            matched_author = author_matches(detail.get("author"), authors)
            if matched_author is None:
                continue

            articles_found += 1
            logger.info(
                "  Match! '%s' by %s (%s)",
                detail["title"],
                detail["author"],
                link,
            )

            html_body, text_body = build_email_body(detail, link)
            subject = f"[today.it] Nuovo articolo di {matched_author}: {detail['title']}"

            send_email(
                smtp_host=email_cfg.get("smtp_host", "smtp.gmail.com"),
                smtp_port=email_cfg.get("smtp_port", 587),
                use_tls=email_cfg.get("use_tls", True),
                username=smtp_user,
                password=smtp_pass,
                from_addr=email_cfg.get("from_address", smtp_user),
                to_addrs=email_cfg.get("recipients", []),
                subject=subject,
                body_html=html_body,
                body_text=text_body,
            )

            mark_sent(conn, link, detail["author"], detail["title"])
            emails_sent += 1

    logger.info(
        "Scraping pass complete: %d matching articles, %d emails sent.",
        articles_found,
        emails_sent,
    )


# ---------------------------------------------------------------------------
# Scheduling & entry-point
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape today.it for articles by specific authors and email them."
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to the YAML config file (default: config.yaml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scraping pass, then exit (ignore schedule config).",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Override the log level from config.",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # Load config
    config_path = Path(args.config)
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)
    config = load_config(str(config_path))

    # Load .env (if present)
    dotenv_path = config_path.parent / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path)

    # Logging
    log_level = args.log_level or config.get("log_level", "INFO")
    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Database
    db_path = config.get("db_path", "sent_articles.db")
    conn = init_db(db_path)

    # Graceful shutdown
    def _shutdown(signum, frame):
        logger.info("Received signal %s — shutting down.", signum)
        conn.close()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    if args.once:
        scrape_and_notify(config, conn)
        conn.close()
        return

    # Scheduled mode
    sched_cfg = config.get("schedule", {})
    interval = sched_cfg.get("interval", 30)
    unit = sched_cfg.get("unit", "minutes")

    job_func = lambda: scrape_and_notify(config, conn)

    if unit == "minutes":
        schedule.every(interval).minutes.do(job_func)
    elif unit == "hours":
        schedule.every(interval).hours.do(job_func)
    elif unit == "days":
        schedule.every(interval).days.do(job_func)
    else:
        logger.error("Unsupported schedule unit: %s", unit)
        sys.exit(1)

    logger.info("Scheduler started — running every %d %s.", interval, unit)

    # Run immediately on start, then follow schedule
    scrape_and_notify(config, conn)

    while True:
        schedule.run_pending()
        time.sleep(1)


if __name__ == "__main__":
    main()
