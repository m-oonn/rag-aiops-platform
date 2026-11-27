"""日志与变更客户端共用的 ES 搜索响应完整性边界。"""

from datetime import datetime, timezone
import math


def event_timestamp(raw):
    """只把可确认的时刻规范为 UTC；保留无法对齐的原值供核对。"""
    try:
        if type(raw) in (int, float):
            seconds = raw / 1000 if abs(raw) > 1e11 else raw
            if not math.isfinite(seconds):
                raise ValueError('non-finite timestamp')
            stamp = datetime.fromtimestamp(seconds, timezone.utc)
        else:
            stamp = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                raise ValueError('timezone is missing')
        return {'timestamp': stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}
    except (ValueError, OverflowError, OSError, TypeError):
        return {'timestamp': '', 'timestamp_raw': '' if raw is None else str(raw),
                'timestamp_note': '原始时间无效或缺少时区，无法用于时间对齐；请核对来源时间字段'}


def source_field(source, name):
    """ES _source可含字面点号键或嵌套对象，已存在的字面键优先。"""
    if name in source:
        return source[name]
    value = source
    for part in name.split('.'):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def require_complete_search(body):
    if not isinstance(body, dict):
        raise ValueError('ES search response must be an object')
    if body.get('timed_out') or body.get('terminated_early'):
        raise ValueError('ES search did not complete; retry the query')
    shards = body.get('_shards', {})
    if not isinstance(shards, dict) or type(shards.get('failed', 0)) is not int:
        raise ValueError('ES shard result is invalid')
    if shards.get('failed', 0) != 0:
        raise ValueError('ES search has failed shards; retry after recovery')
    hits = body.get('hits')
    if not isinstance(hits, dict) or not isinstance(hits.get('hits'), list):
        raise ValueError('ES search hits are missing or invalid')
    total = hits.get('total')
    relation = total.get('relation', 'eq') if isinstance(total, dict) else 'eq'
    count = total.get('value') if isinstance(total, dict) else total
    if type(count) is not int or count < 0 or relation not in {'eq', 'gte'}:
        raise ValueError('ES search total is missing or invalid')
    if count < len(hits['hits']):
        raise ValueError('ES search total disagrees with returned documents')
    if any(not isinstance(hit, dict) or not isinstance(hit.get('_source'), dict)
           for hit in hits['hits']):
        raise ValueError('ES search document is invalid')


def search_coverage(hits):
    total = hits['total']
    relation = total.get('relation', 'eq') if isinstance(total, dict) else 'eq'
    count = total['value'] if isinstance(total, dict) else total
    returned = len(hits['hits'])
    truncated = relation == 'gte' or count > returned
    return {'total_relation': relation, 'returned_count': returned, 'truncated': truncated,
            'coverage_note': ('仅返回部分命中；总数为下界，请缩小时间窗或增加查询上限后补查'
                              if relation == 'gte' else
                              '仅返回部分命中，请缩小时间窗或增加查询上限后补查' if truncated else '')}
