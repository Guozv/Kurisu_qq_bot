"""Refresh only unsettled upload reviews; never submit or alter the daily ledger."""
import asyncio
import json
import re
import time

import httpx

from .records import PATHS, RecordsError, record_status, text
from hustrun.signer import PythonSigner


class ReviewService:
    def __init__(self, store, records):
        self.store, self.records = store, records
        self.locks, self.last = {}, {}

    def pending(self, user):
        with self.store.db.transaction() as c:
            return [dict(r) for r in c.execute(
                "SELECT j.* FROM hust_jobs j LEFT JOIN hust_job_reviews r ON r.job_id=j.id "
                "AND r.bot=j.bot AND r.qq=j.qq AND r.revision=j.revision AND r.account=j.account "
                "WHERE j.bot=? AND j.qq=? AND j.revision=? AND j.account=? "
                "AND j.state IN ('accepted','sensor_failed') AND (r.status IS NULL OR r.status NOT IN ('valid','invalid')) "
                "ORDER BY j.id DESC LIMIT 1000", (self.store.bot, user['qq'], user['revision'], user['account']))]

    def sport_id(self, job, auth):
        root = self.store.s.data_dir / 'hustrun' / str(self.store.bot) / str(job['qq']) / str(job['id'])
        try:
            if root.is_symlink() or any(p.is_symlink() for p in root.parents):
                return None
            files = [p for p in root.glob('*.json') if p.name != 'result.json']
            if len(files) != 1 or files[0].is_symlink() or files[0].stat().st_size > 16 * 1024 * 1024:
                return None
            data = json.loads(files[0].read_text())
            record = data.get('record', {})
            identifier = data.get('sport_id')
            if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identifier)
                    or record.get('sport_id') != identifier
                    or str(record.get('xh', '')).strip().casefold() != auth.xh.strip().casefold()):
                return None
            return identifier
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    async def refresh(self, qq):
        user = self.store.require(qq)
        scope = (self.store.bot, qq, user['revision'], user['account'])
        started = time.monotonic()
        lock = self.locks.setdefault(scope, asyncio.Lock())
        try:
            async with asyncio.timeout(35), lock:
                # Only simultaneous refreshes share a request; no five-second cache.
                previous = self.last.get(scope)
                if previous and previous[0] >= started:
                    return previous[1]
                jobs = self.pending(user)
                result = {'ok': True, 'pending': len(jobs), 'updated': 0, 'unmatched': 0,
                          'checked_at': None, 'source': '学校校园跑接口'}
                if not jobs:
                    return result
                try:
                    auth = self.records.auth_loader(user)
                except (OSError, ValueError):
                    raise RecordsError('auth') from None
                if user['token_exp'] <= self.store.clock() or not auth.token or not auth.secret or auth.is_token_expired:
                    raise RecordsError('auth')
                identities = {job['id']: self.sport_id(job, auth) for job in jobs}
                if not any(identities.values()):
                    result['unmatched'] = len(jobs)
                    return result
                async def read(client):
                    with PythonSigner() as signer:
                        return await self.records.get(client, auth, signer, PATHS['records'], {'xh': auth.xh, 'type': 1})
                async with self.records.slots:
                    if self.records.client is not None:
                        raw = await read(self.records.client)
                    else:
                        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                            raw = await read(client)
                if not isinstance(raw, list) or len(raw) > 10000 or any(not isinstance(r, dict) for r in raw):
                    raise RecordsError('format')
                if any('xh' in r and str(r['xh']).strip().casefold() != auth.xh.strip().casefold() for r in raw):
                    raise RecordsError('scope')
                by_id = {}
                for row in raw:
                    identifier = row.get('sportId')
                    if isinstance(identifier, str):
                        by_id.setdefault(identifier, []).append(row)
                checked = self.store.clock()
                with self.store.db.transaction() as c:
                    current = self.store.require(qq, c)
                    if current['revision'] != user['revision'] or current['account'] != user['account']:
                        raise RecordsError('access')
                    for job in jobs:
                        matches = by_id.get(identities[job['id']], [])
                        if len(matches) != 1:
                            result['unmatched'] += 1
                            continue
                        row = matches[0]
                        status, label = record_status(row)
                        reason = text(row.get('isValidReason') or row.get('checkResult') or row.get('tip'), 300)
                        c.execute("INSERT INTO hust_job_reviews VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
                                  "status=excluded.status,label=excluded.label,reason=excluded.reason,checked_at=excluded.checked_at "
                                  "WHERE hust_job_reviews.bot=excluded.bot AND hust_job_reviews.qq=excluded.qq "
                                  "AND hust_job_reviews.revision=excluded.revision AND hust_job_reviews.account=excluded.account",
                                  (job['id'], self.store.bot, qq, user['revision'], user['account'], status, label, reason, checked))
                        result['updated'] += 1
                result['checked_at'] = checked
                self.last[scope] = (time.monotonic(), result)
                return result
        except TimeoutError:
            raise RecordsError('network') from None
