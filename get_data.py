#!/usr/bin/env python3
"""
Kickstarter Technology Projects Scraper
Usage: 
  python get_data.py <URL> <output.csv> [--limit N] [--refresh] [--cache-dir PATH]
  python get_data.py <output.csv> [--limit N] [--cache-dir PATH]  (uses cached data)
"""

import argparse
import hashlib
import sys
import os
import re
import shutil
import csv
import json
from datetime import datetime
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

CURRENCY_SYMBOLS = {
    'USD': '$', 'EUR': '€', 'GBP': '£', 'CAD': 'CA$', 'AUD': 'AU$',
    'NZD': 'NZ$', 'CHF': 'CHF ', 'SEK': 'kr ', 'NOK': 'kr ', 'DKK': 'kr ',
    'JPY': '¥', 'HKD': 'HK$', 'SGD': 'S$', 'MXN': 'MX$', 'PLN': 'zł ',
}


def _cache_key(url):
    return hashlib.md5(url.encode()).hexdigest()[:12]


def _project_folder_name(url, name=None):
    """Folder-safe name: project name with special chars -> _, or URL-based fallback."""
    if name:
        # Replace any non-alphanumeric with _, collapse multiple _, limit length
        safe = re.sub(r'[^\w\-]', '_', name)
        safe = re.sub(r'_+', '_', safe).strip('_')[:60] or 'project'
        if safe:
            return f"{safe}_{_cache_key(url)}"
    m = re.search(r'/projects/([^/]+)/([^/?]+)', url)
    if m:
        return f"{m.group(1)}_{m.group(2)}"[:80]
    return _cache_key(url)


def parse_stats_json(text):
    """Parse stats.json content -> backers, pledged_of_goal, days_to_go."""
    result = {'backers': '', 'pledged_of_goal': '', 'days_to_go': ''}
    try:
        data = json.loads(text)
        proj = data.get('project', data)
        if proj.get('backers_count') is not None:
            result['backers'] = str(proj['backers_count'])
        pledged = proj.get('pledged')
        goal = proj.get('goal')
        sym = proj.get('currency_symbol', proj.get('currency', '$')) or '$'
        if pledged is not None and goal is not None:
            result['pledged_of_goal'] = f"{sym}{pledged:,.0f} of {sym}{goal:,.0f} goal"
        deadline = proj.get('deadline')
        if deadline:
            delta = deadline - datetime.now().timestamp()
            result['days_to_go'] = str(max(0, int(delta / 86400)))
    except Exception:
        pass
    return result


def parse_project_html(html):
    """Parse project page HTML for backers, pledged, goal, days to go."""
    result = {'backers': '', 'pledged_of_goal': '', 'days_to_go': ''}
    try:
        # Backers: JSON or analytics
        m = re.search(r'"backers_count"\s*:\s*(\d+)', html)
        if m:
            result['backers'] = m.group(1)
        if not result['backers']:
            m = re.search(r'"project_backers_count"\s*:\s*(\d+)', html)
            if m:
                result['backers'] = m.group(1)

        # Pledged of goal: analytics JSON (project_current_amount_pledged_usd, project_goal_usd)
        m = re.search(r'"project_current_amount_pledged_usd"\s*:\s*([\d.]+)', html)
        pledged_usd = float(m.group(1)) if m else None
        m = re.search(r'"project_goal_usd"\s*:\s*([\d.]+)', html)
        goal_usd = float(m.group(1)) if m else None
        if pledged_usd is not None and goal_usd is not None:
            result['pledged_of_goal'] = f"${pledged_usd:,.0f} of ${goal_usd:,.0f} goal"
        # Fallback: JSON pledged/goal
        if not result['pledged_of_goal']:
            m = re.search(r'"pledged"\s*:\s*([\d.]+)', html)
            pledged = float(m.group(1)) if m else None
            m = re.search(r'"goal"\s*:\s*([\d.]+)', html)
            goal = float(m.group(1)) if m else None
            m = re.search(r'"currency_symbol"\s*:\s*"([^"]*)"', html)
            sym = (m.group(1) if m else '$') or '$'
            if pledged is not None and goal is not None:
                result['pledged_of_goal'] = f"{sym}{pledged:,.0f} of {sym}{goal:,.0f} goal"
        # Fallback: HTML <span class="money">$X</span> patterns
        if not result['pledged_of_goal']:
            money_spans = re.findall(r'pledged of <span class="money">([^<]+)</span>', html)
            if len(money_spans) >= 2:
                result['pledged_of_goal'] = f"{money_spans[0]} of {money_spans[1]} goal"
            elif len(money_spans) == 1:
                goal_spans = re.findall(r'<span class="money">([^<]+)</span>\s*goal', html)
                if goal_spans:
                    result['pledged_of_goal'] = f"{money_spans[0]} of {goal_spans[0]} goal"
                else:
                    result['pledged_of_goal'] = f"{money_spans[0]} pledged"

        # Days to go: analytics project_hours_remaining
        m = re.search(r'"project_hours_remaining"\s*:\s*(\d+)', html)
        if m:
            hours = int(m.group(1))
            result['days_to_go'] = str(max(0, hours // 24))
        # Days to go: HTML <span>N</span>...days to go
        if not result['days_to_go']:
            m = re.search(r'>(\d+)</span>\s*<span[^>]*>days to go</span>', html)
            if m:
                result['days_to_go'] = m.group(1)
        # Days to go: JSON deadline
        if not result['days_to_go']:
            m = re.search(r'"deadline"\s*:\s*(\d+)', html)
            if m:
                delta = int(m.group(1)) - datetime.now().timestamp()
                result['days_to_go'] = str(max(0, int(delta / 86400)))
    except Exception:
        pass
    return result


def get_projects_from_listing_html(html):
    """Parse listing page HTML to extract project list with all data from data-project JSON."""
    projects = []
    seen = set()
    for m in re.finditer(r'data-project="([^"]+)"', html):
        try:
            escaped = m.group(1).replace('&quot;', '"').replace('&amp;', '&')
            data = json.loads(escaped)
            url = ''
            if data.get('urls') and data['urls'].get('web') and data['urls']['web'].get('project'):
                url = data['urls']['web']['project']
            elif data.get('slug'):
                creator_slug = data.get('creator') or {}
                creator_slug = creator_slug.get('slug', '') if isinstance(creator_slug, dict) else ''
                if creator_slug:
                    url = f"https://www.kickstarter.com/projects/{creator_slug}/{data['slug']}"
            if url and url not in seen:
                seen.add(url)
                # Extract backers, pledged, goal, deadline from listing data-project JSON
                backers = str(data.get('backers_count', '')) if data.get('backers_count') is not None else ''
                pledged = data.get('pledged')
                goal = data.get('goal')
                sym = data.get('currency_symbol', data.get('currency', '$')) or '$'
                pledged_str = ''
                if pledged is not None and goal is not None:
                    pledged_str = f"{sym}{pledged:,.0f} of {sym}{goal:,.0f} goal"
                deadline = data.get('deadline')
                days = ''
                if deadline:
                    delta = deadline - datetime.now().timestamp()
                    days = str(max(0, int(delta / 86400)))
                projects.append({
                    'url': url, 'name': data.get('name', ''), 'short_description': data.get('blurb', ''),
                    'backers': backers, 'pledged_of_goal': pledged_str, 'days_to_go': days,
                })
        except Exception:
            continue
    return projects


def get_projects_from_listing(driver):
    """Collect unique projects from listing page via Selenium with all data from data-project JSON."""
    seen = set()
    projects = []
    cards = driver.find_elements(By.CSS_SELECTOR, "div[data-project]")
    for card in cards:
        try:
            data = json.loads(card.get_attribute("data-project"))
            url = ''
            if data.get('urls') and data['urls'].get('web') and data['urls']['web'].get('project'):
                url = data['urls']['web']['project']
            elif data.get('slug'):
                creator_slug = data.get('creator') or {}
                creator_slug = creator_slug.get('slug', '') if isinstance(creator_slug, dict) else ''
                if creator_slug:
                    url = f"https://www.kickstarter.com/projects/{creator_slug}/{data['slug']}"
            if url and url not in seen:
                seen.add(url)
                # Extract backers, pledged, goal, deadline from listing data-project JSON
                backers = str(data.get('backers_count', '')) if data.get('backers_count') is not None else ''
                pledged = data.get('pledged')
                goal = data.get('goal')
                sym = data.get('currency_symbol', data.get('currency', '$')) or '$'
                pledged_str = ''
                if pledged is not None and goal is not None:
                    pledged_str = f"{sym}{pledged:,.0f} of {sym}{goal:,.0f} goal"
                deadline = data.get('deadline')
                days = ''
                if deadline:
                    delta = deadline - datetime.now().timestamp()
                    days = str(max(0, int(delta / 86400)))
                projects.append({
                    'url': url, 'name': data.get('name', ''), 'short_description': data.get('blurb', ''),
                    'backers': backers, 'pledged_of_goal': pledged_str, 'days_to_go': days,
                })
        except Exception:
            continue
    return projects


def create_browser():
    options = Options()
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option('useAutomationExtension', False)
    driver = webdriver.Chrome(options=options)
    driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {
        'source': '''
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
            window.chrome = { runtime: {} };
        '''
    })
    return driver


def save_to_csv(projects, csv_file):
    if not projects:
        return
    columns = ['url', 'name', 'short_description', 'backers', 'pledged_of_goal', 'days_to_go']
    with open(csv_file, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(projects)


def main():
    parser = argparse.ArgumentParser(description="Kickstarter project scraper")
    parser.add_argument("url", nargs='?', help="Kickstarter discover/listing URL (optional if cache exists)")
    parser.add_argument("output", help="Output CSV file path")
    parser.add_argument("--limit", type=int, metavar="N", help="Limit extraction to N projects (for testing)")
    parser.add_argument("--refresh", action="store_true", help="Delete cache and fetch fresh data from web")
    parser.add_argument("--cache-dir", default="kickstarter_cache", help="Cache directory (default: kickstarter_cache)")
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir)
    csv_file = args.output
    limit = args.limit
    refresh = args.refresh
    
    # Find cache or require URL
    base_url = args.url
    listing_cache = None
    
    if not base_url:
        # No URL provided - look for existing cache
        if not cache_dir.exists():
            print("ERROR: No URL provided and no cache directory found.")
            print("Usage: python get_data.py <URL> <output.csv> [options]")
            print("   or: python get_data.py <output.csv> [options]  (if cache exists)")
            sys.exit(1)
        cache_folders = [d for d in cache_dir.iterdir() if d.is_dir()]
        if not cache_folders:
            print("ERROR: No URL provided and no cached data found.")
            print("Usage: python get_data.py <URL> <output.csv> [options]")
            sys.exit(1)
        # Use most recent cache folder
        listing_cache = max(cache_folders, key=lambda d: d.stat().st_mtime)
        print(f"No URL provided - using cached data from: {listing_cache.name}")
        base_url = "(from cache)"
    else:
        listing_key = _cache_key(base_url)
        listing_cache = cache_dir / listing_key

    print("=" * 60)
    print("Kickstarter Scraper")
    print("=" * 60)
    print(f"URL: {base_url}")
    print(f"Output: {csv_file}")
    print(f"Cache: {cache_dir}")
    if refresh:
        print("Mode: REFRESH (fetching fresh data)")
        if listing_cache.exists():
            shutil.rmtree(listing_cache)
            print(f"  Cleared cache: {listing_cache}")
    if limit:
        print(f"Limit: {limit} projects (testing mode)")

    project_list = []
    driver = None

    # --- Listing: from cache or fetch ---
    listing_cache.mkdir(parents=True, exist_ok=True)
    listing_file = listing_cache / "listing_1.html"

    if listing_file.exists() and not refresh:
        print("\nLoading project list from cache...")
        with open(listing_file, 'r', encoding='utf-8') as f:
            html = f.read()
        project_list = get_projects_from_listing_html(html)
        # Pagination: load more listing pages if exist
        for p in range(2, 20):
            pfile = listing_cache / f"listing_{p}.html"
            if pfile.exists():
                with open(pfile, 'r', encoding='utf-8') as f:
                    for proj in get_projects_from_listing_html(f.read()):
                        if proj['url'] not in {p['url'] for p in project_list}:
                            project_list.append(proj)
        print(f"Found {len(project_list)} projects from cache")
    else:
        print("\nFetching listing page from web...")
        driver = create_browser()
        try:
            driver.get(base_url)
            WebDriverWait(driver, 10).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "div[data-project]"))
            )
            project_list = get_projects_from_listing(driver)
            with open(listing_file, 'w', encoding='utf-8') as f:
                f.write(driver.page_source)
            # Pagination
            try:
                count_elem = driver.find_element(By.CSS_SELECTOR, "b.count")
                match = re.search(r'(\d+)', count_elem.text)
                total_projects = int(match.group(1)) if match else 0
                total_pages = (total_projects + 11) // 12 if total_projects else 1
                seed_match = re.search(r'seed=(\d+)', driver.current_url)
                seed = seed_match.group(1) if seed_match else None
                sep = '&' if '?' in base_url else '?'
                for page in range(2, total_pages + 1):
                    page_url = f"{base_url}{sep}page={page}"
                    if seed:
                        page_url += f"&seed={seed}"
                    driver.get(page_url)
                    WebDriverWait(driver, 10).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "div[data-project]"))
                    )
                    pfile = listing_cache / f"listing_{page}.html"
                    with open(pfile, 'w', encoding='utf-8') as f:
                        f.write(driver.page_source)
                    seen = {p['url'] for p in project_list}
                    for p in get_projects_from_listing(driver):
                        if p['url'] not in seen:
                            seen.add(p['url'])
                            project_list.append(p)
            except Exception:
                pass
            print(f"Found {len(project_list)} projects")
        except Exception as e:
            print(f"Error: {e}")
            if driver:
                driver.quit()
            sys.exit(1)

    if not project_list:
        print("No projects found.")
        if driver:
            driver.quit()
        sys.exit(1)

    if limit:
        project_list = project_list[:limit]
        print(f"\nLimiting to {len(project_list)} projects (--limit {limit})")

    # All data already extracted from listing (backers, pledged, goal, days from data-project JSON)
    print(f"\nExtracted {len(project_list)} projects from listing (backers, pledged, days)")
    projects = project_list

    if driver:
        driver.quit()

    save_to_csv(projects, csv_file)
    print("\n" + "=" * 60)
    print("COMPLETE!")
    print(f"  Total projects: {len(projects)}")
    print(f"  Saved to: {csv_file}")
    print(f"  Cache: {listing_cache}")
    print("=" * 60)


if __name__ == "__main__":
    main()
