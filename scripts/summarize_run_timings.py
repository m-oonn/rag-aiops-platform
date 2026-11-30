"""Summarize end-to-end, model and tool timings for one real diagnosis run.

Reads only already-persisted artifacts; starts no service and calls no model.

Usage:
    python scripts/summarize_run_timings.py runtime/aiops-acceptance-...
    python scripts/summarize_run_timings.py runtime/a runtime/b --output summary.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path


def parse_time(value):
    if not value:
        return None
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None


def delta_ms(start, end):
    if start is None or end is None:
        return None
    return round((end - start).total_seconds() * 1000, 3)


def load_run(directory: Path):
    db = directory / 'product' / 'runs.sqlite'
    if not db.exists():
        raise SystemExit(f'no run database: {db}')
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    run = connection.execute(
        'select thread_id, status, created_at, updated_at from aiops_runs order by id desc limit 1'
    ).fetchone()
    calls = connection.execute(
        'select tool_name, status, elapsed_ms, started_at, completed_at, step_index'
        ' from aiops_tool_calls order by id'
    ).fetchall()
    connection.close()
    return run, calls


def load_ledger(directory: Path, inherited_requests: int | None):
    path = directory / 'product-model' / 'cost.json'
    if not path.exists():
        return []
    rows = json.loads(path.read_text(encoding='utf-8')).get('requests') or []
    if inherited_requests:
        rows = rows[inherited_requests:]
    return rows


def summarize(directory: Path):
    run, calls = load_run(directory)
    run_start = parse_time(run['created_at'])
    run_end = parse_time(run['updated_at'])
    wall_ms = delta_ms(run_start, run_end)

    manifest_path = directory / 'product-model' / 'run-budget.json'
    inherited_requests = None
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        inherited_requests = manifest.get('inherited_requests')

    ledger = load_ledger(directory, inherited_requests)
    model_ms = [row.get('elapsed_ms') for row in ledger if row.get('elapsed_ms') is not None]
    tokens_in = sum(int(row.get('usage', {}).get('prompt_tokens') or 0) for row in ledger)
    tokens_out = sum(int(row.get('usage', {}).get('completion_tokens') or 0) for row in ledger)
    reserved = sum(float(row.get('reserved_cny') or 0) for row in ledger)

    tool_ms = [float(row['elapsed_ms']) for row in calls if row['elapsed_ms'] is not None]
    # Tool time inside the run window only: calls can overlap the model's thinking.
    tool_ms_in_window = [
        float(row['elapsed_ms']) for row in calls
        if row['elapsed_ms'] is not None
        and run_start and run_end
        and parse_time(row['started_at']) and parse_time(row['completed_at'])
        and run_start <= parse_time(row['started_at']) and parse_time(row['completed_at']) <= run_end
    ]

    by_tool: dict[str, dict] = {}
    for row in calls:
        name = row['tool_name']
        bucket = by_tool.setdefault(name, {'count': 0, 'total_ms': 0.0, 'max_ms': 0.0, 'statuses': {}})
        bucket['count'] += 1
        elapsed = float(row['elapsed_ms'] or 0.0)
        bucket['total_ms'] = round(bucket['total_ms'] + elapsed, 3)
        bucket['max_ms'] = round(max(bucket['max_ms'], elapsed), 3)
        bucket['statuses'][row['status']] = bucket['statuses'].get(row['status'], 0) + 1

    steps: dict[int, float] = {}
    for row in calls:
        if row['step_index'] is None:
            continue
        steps[row['step_index']] = round(
            steps.get(row['step_index'], 0.0) + float(row['elapsed_ms'] or 0.0), 3
        )

    return {
        'directory': str(directory),
        'thread_id': run['thread_id'],
        'status': run['status'],
        'run_started_at': run['created_at'],
        'run_ended_at': run['updated_at'],
        'wall_ms': wall_ms,
        'wall_seconds': round(wall_ms / 1000, 3) if wall_ms is not None else None,
        'model_calls': len(ledger),
        'model_elapsed_ms_total': round(sum(model_ms), 3) if model_ms else 0,
        'model_elapsed_ms_mean': round(sum(model_ms) / len(model_ms), 3) if model_ms else 0,
        'model_elapsed_ms_max': round(max(model_ms), 3) if model_ms else 0,
        'model_share_of_wall': (
            round(sum(model_ms) / wall_ms, 4) if model_ms and wall_ms else None
        ),
        'tokens_in': tokens_in,
        'tokens_out': tokens_out,
        'reserved_cny_this_run': round(reserved, 6),
        'tool_calls': len(calls),
        'tool_elapsed_ms_total': round(sum(tool_ms), 3),
        'tool_elapsed_ms_mean': round(sum(tool_ms) / len(tool_ms), 3) if tool_ms else 0,
        'tool_elapsed_ms_max': round(max(tool_ms), 3) if tool_ms else 0,
        'tool_elapsed_ms_total_in_window': round(sum(tool_ms_in_window), 3),
        'tool_share_of_wall': (
            round(sum(tool_ms_in_window) / wall_ms, 4) if wall_ms else None
        ),
        'tool_calls_by_name': by_tool,
        'tool_ms_by_step': {str(key): value for key, value in sorted(steps.items())},
        'unaccounted_ms': (
            round(wall_ms - sum(model_ms) - sum(tool_ms_in_window), 3)
            if wall_ms is not None else None
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', nargs='+', type=Path)
    parser.add_argument('--output', type=Path, default=None)
    args = parser.parse_args(argv)
    results = [summarize(path) for path in args.directories]
    text = json.dumps(results, ensure_ascii=False, indent=1)
    if args.output:
        args.output.write_text(text, encoding='utf-8')
    print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
