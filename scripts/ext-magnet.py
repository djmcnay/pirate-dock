#!/usr/bin/env python3
"""Extract links from ext.to through the container's headed browser.

Direct requests to bot-walled trackers can receive a Cloudflare interstitial,
so this script reuses the browser that has already passed that challenge. It
must run inside the container, for example:
``docker exec pirate-dock python3 /app/scripts/ext-magnet.py <url>``.
"""

import argparse
import json
import re
import sys
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[^\s\"'<>]+", re.IGNORECASE)
CLOUDFLARE_TITLE = "Just a moment..."


def unique(values):
    return list(dict.fromkeys(value for value in values if value))


def extract_links(page):
    attributes = page.locator("[href], [onclick]").evaluate_all(
        """
        anchors => anchors.map(anchor => ({
            href: anchor.getAttribute('href') || '',
            onclick: anchor.getAttribute('onclick') || ''
        }))
        """
    )

    magnets = []
    torrents = []
    for anchor in attributes:
        href = anchor["href"]
        onclick = anchor["onclick"]

        magnets.extend(MAGNET_RE.findall(href))
        magnets.extend(MAGNET_RE.findall(onclick))

        if href.lower().split("?", 1)[0].endswith(".torrent"):
            torrents.append(urljoin(page.url, href))

    return unique(magnets), unique(torrents)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("--close", action="store_true")
    args = parser.parse_args()

    page = None
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9223")
                if not browser.contexts:
                    raise RuntimeError("connected browser has no context")
                page = browser.contexts[0].new_page()

                page.goto(args.url, wait_until="networkidle")
                title = page.title()
                challenge = title == CLOUDFLARE_TITLE
                if challenge:
                    try:
                        page.wait_for_function(
                            "title => document.title !== title",
                            CLOUDFLARE_TITLE,
                            timeout=40000,
                        )
                    except PlaywrightTimeoutError:
                        pass
                    title = page.title()

                magnets, torrents = extract_links(page)
                result = {
                    "url": args.url,
                    "title": title,
                    "magnets": magnets,
                    "torrents": torrents,
                    "challenge": challenge and title == CLOUDFLARE_TITLE,
                }
                print(json.dumps(result))

                if not magnets and not torrents:
                    return 1
                return 0
            finally:
                if args.close and page is not None:
                    page.close()
    except (PlaywrightError, IndexError, RuntimeError, TimeoutError) as error:
        print(f"browser/CDP error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
