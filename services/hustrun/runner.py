"""One subprocess, one explicit user and job. Never replays an uncertain POST."""

import json
import os
import sys
from pathlib import Path

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, WEST_ROUTE_VERSION
from .runtime import UPSTREAM, home, prepare_job


def main():
    os.umask(0o077)
    settings = Settings()
    db = Database(settings.database_path)
    store = HustStore(settings, db)
    with db.transaction() as c:
        job = dict(c.execute("SELECT * FROM hust_jobs WHERE id=?", (int(sys.argv[1]),)).fetchone())
    user = store.require(job["qq"])
    if user["revision"] != job["revision"] or user["account"] != job["account"]:
        store.finish(job, "cancelled", "校园账号绑定发生变化，旧任务已取消。")
        return
    if user["token_exp"] <= store.clock():
        store.invalidate_login(user)
        store.finish(job, "failed", "校园登录已失效，请重新登录。")
        return
    from hustrun.generator import (
        DEFAULT_PERTURBATION_M,
        PERTURBATION_MODE,
        validate_generation_options,
    )
    from hustrun.pipeline import UploadOptions, prepare_route, submit_session
    import hustrun.pipeline as pipeline

    options = json.loads(job["payload"])
    opts = UploadOptions(
        route_path=str(UPSTREAM / "config/routes" / f"route_{options['route']}.json"),
        target_distance_m=options["distance"],
        end_ms=options.get("end_ms"),
        perturbation_m=DEFAULT_PERTURBATION_M,
    )
    try:
        validate_generation_options(
            target_distance_m=opts.target_distance_m,
            perturbation_m=opts.perturbation_m,
        )
    except ValueError as exc:
        store.finish(job, "failed", f"上传参数无效：{exc}")
        return
    from .availability import check_day
    from .records import RecordsService, RecordsError
    import asyncio
    day = job.get('record_day') or job['day']
    def available(exclude_id=None):
        try:
            result = asyncio.run(check_day(RecordsService(store), job['qq'], day, exclude_id=exclude_id))
        except RecordsError as exc:
            store.finish(job, 'failed', '上传前检查失败：' + str(exc))
            return False
        if not result['available']:
            store.finish(job, 'failed', '运动日期 ' + day + ' 在学校已有记录，已停止上传。')
            return False
        return True
    if not available():
        return

    directory = prepare_job(settings, job)
    auth_home = home(settings, job["qq"], job["revision"])
    # This process has exactly one job; no shared latest-session lookup is used.
    pipeline.SESSION_DIR = directory

    def checkpoint(stage):
        if stage in {"main_accepted", "main_invalid"}:
            with db.transaction() as c:
                c.execute("UPDATE hust_jobs SET stage=? WHERE id=?", (stage, job["id"]))
            return
        with db.transaction() as c:
            current = store.require(job["qq"], c)
            active = c.execute("SELECT state FROM hust_jobs WHERE id=?", (job["id"],)).fetchone()
            if active["state"] != "running":
                raise RuntimeError("Job cancelled")
            if current["token_exp"] <= store.clock():
                raise RuntimeError("Campus authentication unavailable")
            if current["revision"] != job["revision"] or current["account"] != job["account"]:
                raise RuntimeError("Authorization or campus account changed")
            c.execute("UPDATE hust_jobs SET stage=? WHERE id=?", (stage, job["id"]))

    import xml.etree.ElementTree as ET

    info = ET.parse(auth_home / "USERINFO.xml")
    info.getroot().find("string[@name='USERNAME']").text = options["name"]
    info.write(auth_home / "USERINFO.xml", encoding="utf-8")
    checkpoint("preparing")
    report = prepare_route(str(auth_home / "config.yaml"), opts)
    if not report.session_path:
        if str(report.result.api_code) == "2001" or report.result.http_status == 401:
            store.invalidate_login(user)
        store.finish(job, "failed", "请查看登录状态或运动时段后重试。")
        return
    # Only annotate the container envelope, never rewrite the sport record.
    session_file = Path(report.session_path)
    session_data = json.loads(session_file.read_text())
    session_data["coordinate_system"] = "GCJ-02"
    session_data["route_version"] = WEST_ROUTE_VERSION if options["route"] == "hand" else "legacy-" + options["route"]
    session_data["generator_version"] = PERTURBATION_MODE if opts.perturbation_m > 0 else "none"
    session_data.setdefault("perturbation_mode", PERTURBATION_MODE if opts.perturbation_m > 0 else "none")
    session_data.setdefault("perturbation_m", opts.perturbation_m)
    session_file.write_text(json.dumps(session_data, ensure_ascii=False))
    Path(report.session_path).chmod(0o600)
    # Called by the vendored pipeline immediately before the mutating main POST.
    def before_submit():
        if not available(report.server_sport_id):
            raise RuntimeError('Submission stopped by school record check')
        checkpoint('submitting')
    pipeline.SUBMIT_CHECKPOINT = before_submit
    pipeline.ACCEPTED_CHECKPOINT = lambda result: checkpoint(
        "main_accepted" if result.is_valid == "1" else "main_invalid"
    )
    report = submit_session(str(auth_home / "config.yaml"), session_path=report.session_path)
    result = report.result
    state = submission_state(result)
    if str(result.api_code) == "2001" or result.http_status == 401:
        store.invalidate_login(user)
    (directory / "result.json").write_text(
        json.dumps({"state": state, "http_status": result.http_status, "api_code": result.api_code})
    )
    store.finish(job, state, "学校审核结果请在校园跑应用查看。" if state == "accepted" else "")


def submission_state(result):
    if result.success:
        return (
            "invalid" if result.is_valid != "1" else "accepted" if result.sensor_zip_ok else "sensor_failed"
        )
    return (
        "failed"
        if result.api_code not in ("", "0", "200") or result.http_status in (400, 401, 403, 404, 422)
        else "uncertain"
    )


if __name__ == "__main__":
    main()
