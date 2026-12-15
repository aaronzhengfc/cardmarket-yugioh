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

from archive_cardmarket_guide import GuideNotReadyError, GuideRevisionError, archive
from cardmarket_history import GUIDE_URL

BERLIN = ZoneInfo('Europe/Berlin')


def berlin_now():
    return dt.datetime.now(BERLIN)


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


def write_summary(message):
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as report:
            print(message, file=report)


def poll(directory, start, wait_seconds, *, window='standalone'):
    deadline = time.monotonic() + wait_seconds
    etag = None
    now = berlin_now()
    current = now.date()
    last_error = None
    attempts = 0
    failures = 0
    unchanged = 0
    source_days = set()
    missing = missing_days(directory, start, current)
    while current in missing:
        # Re-read createdAt hourly and at the deadline, even after repeated HTTP 304s.
        if attempts % 6 == 0 or time.monotonic() >= deadline:
            etag = None
        attempts += 1
        print(f'Checking for {current} (attempt {attempts}).', flush=True)
        try:
            data, etag = download(etag)
        except (OSError, http.client.HTTPException) as exc:
            failures += 1
            last_error = str(exc) or type(exc).__name__
            print(f'Download failed: {last_error}', flush=True)
        else:
            last_error = None
            if data is not None:
                try:
                    day, count, saved = archive(data, directory, not_before=start)
                except GuideRevisionError as exc:
                    if exc.day >= now.date():
                        raise
                    source_days.add(exc.day.isoformat())
                    print(f'Official guide for {exc.day} was revised. Keeping the verified archive '
                          f'and waiting for {current}.', flush=True)
                except GuideNotReadyError as exc:
                    print(exc, flush=True)
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    write_summary(f'Guide or archive validation failed while checking {current}: {exc}')
                    raise
                else:
                    source_days.add(day)
                    if saved:
                        try:
                            publish(directory, day)
                        except (OSError, subprocess.CalledProcessError):
                            write_summary(f'Validated {day}, but Git publication failed. Check the recovery artifact.')
                            raise
                    print(f'{day}: {count} products, {"published" if saved else "already archived"}', flush=True)
            else:
                unchanged += 1
                print('Official file has the same ETag as the previous poll.', flush=True)

        now = berlin_now()
        current = now.date()
        missing = missing_days(directory, start, current)
        remaining = deadline - time.monotonic()
        if current not in missing or remaining <= 0:
            break
        print(f'Waiting for the official guide for {current}.', flush=True)
        time.sleep(min(600, remaining))

    history = [str(day) for day in missing if day < current]
    if history:
        gap = 'Missing previous official snapshots: ' + ', '.join(history)
        print(f'::warning::{gap}', flush=True)
    pending = current in missing
    if not pending:
        status = f'Official snapshot for {current} (Berlin) is archived.'
        success = True
    elif window == 'intermediate':
        status = f'Pending official snapshot for {current} (Berlin). Continuing in the next job.'
        if last_error:
            status += f' Last download error: {last_error}'
        success = True
    elif last_error:
        status = f'Could not download the official guide for {current}: {last_error}'
        success = False
    elif window == 'final':
        status = f'Polling windows exhausted. Official snapshot for {current} (Berlin) is still missing.'
        success = False
    elif now.hour >= 22:
        status = f'Official snapshot for {current} is still missing after 22:00 Berlin time.'
        success = False
    else:
        status = f'Pending official snapshot for {current} (Berlin). The next run will retry.'
        success = True
    if source_days:
        status += ' Official dates seen in this job: ' + ', '.join(sorted(source_days)) + '.'
    print(status if success else f'::error::{status}', flush=True)
    if window != 'standalone':
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print(f'pending={str(pending).lower()}', file=output)
    summary = (f'{status}\n\nRequests: {attempts}. Full responses: {attempts - unchanged - failures}. '
               f'HTTP 304: {unchanged}. Download errors: {failures}.')
    if history:
        summary += f'\n\n{gap}'
    write_summary(summary)
    return success


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-dir', required=True, type=pathlib.Path)
    parser.add_argument('--start-date', required=True, type=dt.date.fromisoformat)
    parser.add_argument('--window', choices=('standalone', 'intermediate', 'final'), default='standalone',
                        help='Use intermediate or final for a sequence of GitHub Actions jobs')
    args = parser.parse_args()
    raise SystemExit(0 if poll(args.archive_dir, args.start_date, wait_seconds=340 * 60,
                               window=args.window) else 1)
