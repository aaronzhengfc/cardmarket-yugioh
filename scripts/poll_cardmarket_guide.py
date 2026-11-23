#!/usr/bin/env python3
"""Poll the official price guide, publish each new snapshot, and check daily coverage."""
import argparse
import datetime as dt
import http.client
import os
import pathlib
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from archive_cardmarket_guide import GuideNotReadyError, archive
from cardmarket_history import GUIDE_URL

BERLIN = ZoneInfo('Europe/Berlin')


def today():
    return dt.datetime.now(BERLIN).date()


def missing_days(directory, start, end):
    folder = directory / 'price-guide-3'
    missing = []
    for offset in range((end - start).days + 1):
        day = start + dt.timedelta(days=offset)
        if not all((folder / f'{day}.json{suffix}').is_file() for suffix in ('.gz', '.meta.json')):
            missing.append(day)
    return missing


def download(etag):
    headers = {'User-Agent': 'yugioh-cardmarket-history/1.0', 'Cache-Control': 'no-cache'}
    if etag:
        headers['If-None-Match'] = etag
    request = urllib.request.Request(GUIDE_URL, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.read(), response.headers.get('ETag')
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and etag:
            return None, etag
        raise


def publish(directory, day):
    # Commit and push each capture before waiting for another publication.
    files = [f'price-guide-3/{day}.json{suffix}' for suffix in ('.gz', '.meta.json')]
    git = ['git', '-C', str(directory)]
    try:
        subprocess.run([*git, 'add', '--', *files], check=True)
        subprocess.run([*git, 'commit', '-m', f'Archive Cardmarket Yu-Gi-Oh price guide for {day}'], check=True)
        for attempt in range(3):
            push = subprocess.run([*git, 'push', 'origin', 'HEAD:refs/heads/cardmarket-price-archive'])
            if push.returncode == 0:
                return
            if attempt < 2:
                time.sleep(10)
        push.check_returncode()
    except (OSError, subprocess.CalledProcessError):
        recovery = os.environ.get('CARDMARKET_RECOVERY_DIR')
        if recovery:
            pathlib.Path(recovery).mkdir(parents=True, exist_ok=True)
            for name in files:
                shutil.copy2(directory / name, recovery)
        raise


def poll(directory, start, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    etag = None
    current = today()
    missing = missing_days(directory, start, current)
    while missing:
        try:
            data, etag = download(etag)
        except (OSError, http.client.HTTPException) as exc:
            print(f'Download failed: {exc}', flush=True)
        else:
            if data is not None:
                try:
                    day, count, saved = archive(data, directory, not_before=start)
                except GuideNotReadyError as exc:
                    print(exc, flush=True)
                else:
                    if saved:
                        publish(directory, day)
                    print(f'{day}: {count} products, {"published" if saved else "already archived"}', flush=True)
            else:
                print('Official file has the same ETag as the previous poll.', flush=True)

        current = today()
        missing = missing_days(directory, start, current)
        remaining = deadline - time.monotonic()
        if current not in missing or remaining <= 0:
            break
        print(f'Waiting for the official guide for {current}.', flush=True)
        time.sleep(min(600, remaining))

    if missing:
        dates = ', '.join(map(str, missing))
        summary = f'Missing official Cardmarket snapshots: {dates}. Coverage checked through {current} (Berlin).'
        print(f'::error::{summary}', flush=True)
    else:
        summary = f'All official Cardmarket snapshots from {start} through {current} (Berlin) are archived.'
        print(summary, flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as report:
            print(summary, file=report)
    return not missing


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-dir', required=True, type=pathlib.Path)
    parser.add_argument('--start-date', required=True, type=dt.date.fromisoformat)
    args = parser.parse_args()
    raise SystemExit(0 if poll(args.archive_dir, args.start_date, wait_seconds=4 * 3600) else 1)
