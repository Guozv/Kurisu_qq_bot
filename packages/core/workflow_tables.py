"""Validate generated tables independently of sandbox stdout. No user program runs in this process."""

from __future__ import annotations

import asyncio
import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import io
import json
import os
from pathlib import Path
import re
import signal
import sys
from zipfile import ZipFile


def _rows(ext, body, *, output):
    if ext != "xlsx":
        yield from csv.reader(
            io.StringIO(body.decode("utf-8-sig")), delimiter="," if ext == "csv" else "\t", strict=True
        )
        return
    # Reuse the bounded OOXML parser. Do not follow workbook links, run macros,
    # or allow formulas, active objects or external links in a generated file.
    from document_text import _office

    if output:
        with ZipFile(io.BytesIO(body)) as archive:
            if len(archive.infolist()) > 2000 or sum(x.file_size for x in archive.infolist()) > 64 * 1024**2:
                raise ValueError
            for entry in archive.infolist():
                if re.search(r"externalLinks|macrosheet|embeddings|\.bin$", entry.filename, re.I):
                    raise ValueError
                if entry.filename.endswith((".xml", ".rels")) and re.search(
                    rb'<(?:[\w-]+:)?f[ />]|TargetMode\s*=\s*["\x27]External', archive.read(entry), re.I
                ):
                    raise ValueError
    sheet, columns = None, []
    for label, text in _office("xlsx", body):
        current = label.rsplit(" 第 ", 1)[0]
        if sheet is None:
            sheet = current
        if current != sheet:
            raise ValueError
        row = {}
        for cell in text.split(" | "):
            column, value = cell.split("=", 1)
            if column in row or not re.fullmatch("[A-Z]{1,3}", column):
                raise ValueError
            row[column] = value
        if not columns:
            columns = list(row)
        if row.keys() - set(columns):
            raise ValueError
        yield [row.get(key, "") for key in columns]


def _table(ext, body, *, output):
    lines = iter(_rows(ext, body, output=output))
    names = [value.strip() for value in next(lines)]
    if (
        not 1 <= len(names) <= 150
        or len(set(names)) != len(names)
        or any(not n or len(n) > 120 for n in names)
    ):
        raise ValueError
    rows = []
    for raw in lines:
        if not any(raw):
            continue
        fields = [f.strip() for f in raw]
        if len(fields) != len(names) or len(rows) >= 100_000:
            raise ValueError
        if (
            output
            and ext == "csv"
            and any(
                f.startswith(("=", "@", "+", "-")) and not re.fullmatch(r"[+-]\d+(?:\.\d+)?", f)
                for f in fields + names
            )
        ):
            raise ValueError
        rows.append(fields)
    if not rows:
        raise ValueError
    return names, rows


def _month(value):
    if re.fullmatch(r"[1-8]\d{4}(?:\.0+)?", value):
        day = date(1899, 12, 30) + timedelta(days=int(float(value)))
        return day.strftime("%Y-%m")
    match = re.fullmatch(r"(?:(\d{4})[-/年.]?)?(\d{1,2})(?:月|[-/.]\d{1,2}|月\d{1,2}日)?(?:[ T].*)?", value)
    if not match or not 1 <= int(match[2]) <= 12:
        raise ValueError
    return (match[1] + "-" if match[1] else "") + f"{int(match[2]):02}"


def _number(value):
    if not re.fullmatch(r"[-+]?\d{1,18}(?:\.\d{1,12})?", value):
        raise ValueError
    return Decimal(value)


def _numeric(names, rows):
    out = {}
    for i, name in enumerate(names):
        if re.search(r"日期|年月|月份|学号|编号|时间|电话|序号|^(?:id|date|time|month|year|月)$", name, re.I):
            continue
        try:
            out[name] = [_number(row[i]) for row in rows]
        except (InvalidOperation, ValueError):
            continue
    return out


def _months(names, rows):
    indexes = [
        i for i, k in enumerate(names) if re.search(r"日期|年月|月份|时间|^(?:date|month|月)$", k, re.I)
    ]
    if len(indexes) != 1:
        raise ValueError
    return [_month(row[indexes[0]]) for row in rows]


def _verify(a, b, monthly, aggregate):
    source, rows = a
    names, output = b
    numbers = _numeric(source, rows)
    results = _numeric(names, output)
    if monthly:
        groups, keys = _months(source, rows), _months(names, output)
        if set(keys) != set(groups) or len(keys) != len(set(groups)):
            raise ValueError
    else:
        groups, keys = ["全部"] * len(rows), ["全部"] * len(output)
    if aggregate:
        if not results:
            raise ValueError
        verified = set()
        for name, actual in results.items():
            candidates = [key for key in numbers if key == name or key in name]
            if len(candidates) == 1:
                values = numbers[candidates[0]]
                verified.add(candidates[0])
            elif re.search("条数|记录数|行数|次数|数量|count", name, re.I):
                values = [Decimal(1)] * len(rows)
            elif len(numbers) == 1 and re.search("合计|总计|总额|求和|总数|sum|total", name, re.I):
                verified.update(numbers)
                values = next(iter(numbers.values()))
            else:
                raise ValueError
            if monthly:
                totals = {}
                for month, value in zip(groups, values, strict=True):
                    totals[month] = totals.get(month, Decimal(0)) + value
                if any(
                    abs(n - totals[key]) > Decimal("0.000001") for key, n in zip(keys, actual, strict=True)
                ):
                    raise ValueError
            elif abs(sum(actual) - sum(values)) > Decimal("0.000001"):
                raise ValueError
        if numbers and not verified:
            raise ValueError
    return dict(
        columns=names[:20],
        source_rows=len(rows),
        rows=len(output),
        sums={k: str(sum(v)) for k, v in list(results.items())[:20]},
    )


async def validate(source, output, objective):
    """Bound parsing time/resources, returning only aggregate facts for model review."""
    input_name, src = next(iter(source.items()))
    out_name, dest = next(iter(output.items()))
    monthly = bool(re.search(r"按(?:照)?(?:自然)?月|月度|月份汇总", objective))
    aggregate = monthly or bool(re.search(r"合计|总计|求和|汇总", objective))
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-s",
        str(Path(__file__).resolve()),
        Path(input_name).suffix[1:].lower(),
        Path(out_name).suffix[1:].lower(),
        str(len(src)),
        str(int(monthly)),
        str(int(aggregate)),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ},
        cwd="/",
        start_new_session=True,
    )
    try:
        data, _ = await asyncio.wait_for(proc.communicate(src + dest), 25)
        if not data or proc.returncode:
            raise ValueError("表格校验失败")
        return json.loads(data)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (640 * 1024**2, 640 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (18, 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    ext1, ext2, size, monthly, aggregate = sys.argv[1:]
    a = _table(ext1, sys.stdin.buffer.read(int(size)), output=False)
    b = _table(ext2, sys.stdin.buffer.read(10 * 1024**2), output=True)
    print(json.dumps(_verify(a, b, bool(int(monthly)), bool(int(aggregate)))))
