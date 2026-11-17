"""Read school records before submission; never replay a sports upload."""
import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
from hustrun.signer import PythonSigner
from .records import RecordsError, PATHS, timestamp


async def check_day(records, qq, day, *, exclude_id=None):
    date.fromisoformat(day)
    store = records.store
    user = store.require(qq)
    try:
        auth = records.auth_loader(user)
    except (OSError, ValueError):
        raise RecordsError('auth') from None
    if user['token_exp'] <= store.clock() or not auth.token or not auth.secret or auth.is_token_expired:
        raise RecordsError('auth')

    async def read(client):
        with PythonSigner() as signer:
            for kind in (1, 0):
                rows = await records.get(client, auth, signer, PATHS['records'], {'xh': auth.xh, 'type': kind})
                if not isinstance(rows, list) or len(rows) > 10000 or any(not isinstance(r, dict) for r in rows):
                    raise RecordsError('format')
                for row in rows:
                    if 'xh' in row and str(row['xh']).strip().casefold() != auth.xh.strip().casefold():
                        raise RecordsError('scope')
                    if exclude_id and row.get('sportId') == exclude_id:
                        continue
                    stamp = timestamp(row.get('endTime')) or timestamp(row.get('beginTime'))
                    if stamp is None:
                        raise RecordsError('format')
                    if datetime.fromtimestamp(stamp, ZoneInfo('Asia/Shanghai')).date().isoformat() == day:
                        return {'ok': True, 'available': False, 'record_day': day}
        return {'ok': True, 'available': True, 'record_day': day}
    try:
        async with asyncio.timeout(30), records.slots:
            if records.client is not None:
                result = await read(records.client)
            else:
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                    result = await read(client)
        current = store.require(qq)
        if current['revision'] != user['revision'] or current['account'] != user['account']:
            raise RecordsError('access')
        return result
    except TimeoutError:
        raise RecordsError('network') from None
