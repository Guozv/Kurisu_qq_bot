"""Explicit administrator recovery, bounded and persisted before side effects."""
import asyncio
import json
import math
import uuid

from fastapi import HTTPException

from services.qq_supervisor.probes import SCAN_IN_PROGRESS, can_manually_recover


class ManualRecovery:
    def __init__(self, db, probe, status_reader, clock):
        self.db, self.probe, self.status_reader, self.clock = db, probe, status_reader, clock
        self.task = None

    def status(self):
        row = self.db.get_state('qq_supervisor', 'manual_recovery', {})
        if not row:
            return {}
        result = {'status': row.get('status') if row.get('status') in {'running','completed','failed','uncertain'} else 'unknown'}
        for key in ('at', 'finished_at'):
            value = row.get(key)
            if type(value) in (int, float) and math.isfinite(value):
                result[key] = value
        if result['status'] == 'running' and self.clock()-result.get('at', 0)>120:
            result['status'] = 'uncertain'
        return result

    async def begin(self):
        current = await self.status_reader()
        if current['ready']:
            raise HTTPException(409, 'QQ 当前可用，无需恢复。')
        phase = current.get('login_phase')
        if phase in SCAN_IN_PROGRESS:
            raise HTTPException(409, '手机登录确认正在进行，请等待完成。')
        if not can_manually_recover(current.get('status'), phase):
            raise HTTPException(409, '当前不是已确认的连接端故障；需要登录时请获取二维码。')
        now, identifier = self.clock(), uuid.uuid4().hex
        with self.db.transaction() as conn:
            def state(key):
                row = conn.execute("SELECT value FROM state WHERE namespace='qq_supervisor' AND key=?", (key,)).fetchone()
                return json.loads(row[0]) if row else {}
            if state('maintenance').get('until', 0)>now:
                raise HTTPException(409, '服务正在维护或对照测试，请稍后恢复。')
            engine, previous = state('engine'), state('manual_recovery')
            if engine.get('pending_action'):
                raise HTTPException(409, '监管正在恢复连接，请等待完成。')
            if previous.get('status') == 'running' and now-previous.get('at', 0)<120:
                raise HTTPException(409, '人工恢复仍在进行，请等待当前操作结束。')
            last = previous.get('at')
            if type(last) in (int,float) and now-last<60:
                raise HTTPException(429, '距上次人工恢复不足60秒，请等待结果后再试。')
            value = {'at': now, 'id': identifier, 'status': 'running'}
            conn.execute("INSERT INTO state VALUES('qq_supervisor','manual_recovery',?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (json.dumps(value),))
        self.task = asyncio.create_task(self.execute(identifier))
        return {'ok': True, 'status': 'running'}

    async def execute(self, identifier):
        result = 'uncertain'
        try:
            result = 'completed' if await self.probe.restart('napcat', manual_id=identifier) else 'failed'
        except Exception:
            pass
        finally:
            with self.db.transaction() as conn:
                row = conn.execute("SELECT value FROM state WHERE namespace='qq_supervisor' AND key='manual_recovery'").fetchone()
                value = json.loads(row[0]) if row else {}
                if value.get('id') == identifier:
                    value.update(status=result, finished_at=self.clock())
                    conn.execute("UPDATE state SET value=? WHERE namespace='qq_supervisor' AND key='manual_recovery'", (json.dumps(value),))
