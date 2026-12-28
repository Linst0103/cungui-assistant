#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""脱敏投影: 只把已手工构造的字典按显式白名单硬投影, 不做自由文本识别。

只认 null、非布尔整数、布尔、字符串及字符串/整数序列, 加上 `checks`/
`block_candidates` 两个已知容器; 其余形态不输出。`exception_name` 只取类型名。"""
import re

_ALLOWED = {
    'plan': 'stage stamp plan_file plan_filename plan_sha256 plan_fingerprint blocks required layers block_candidates carried_keeps input_sha256 sc17_exceeded'.split(),
    'workbench': 'stage stamp plan_filename plan_fingerprint layers block_candidates html_path page_sha256 blocks required sanxian_hints sc17_exceeded sc17_tiny_kept_count plan_file'.split(),
    'apply': 'stage stage_complete needs_review remaining_required residual_count decided applied verified_keeps output_path output_sha256 input_sha256 plan_sha256 sc17_exceeded checks check_errors'.split(),
    'verify': 'stage verified_keeps exception_keep_count unmatched_keeps exception_form_bound grown_non_sliver_count exception_form_html exception_form_csv input_sha256 output_sha256 plan_sha256 sc17_exceeded checks check_errors'.split(),
}
_FAILURE_PATHS = frozenset(
    'candidate decisions document frozen input outDir output '
    'planSha256 scratch sourceRun staging style target working'.split())
_BLOCK = re.compile(r'B[0-9]+')
_CANDIDATE = re.compile(r'N[0-9]+')

def exception_name(exc):
    """异常类型名; 不读 args／repr／str。"""
    return type(exc).__name__

def _seq(value, test):
    return (list(value) if isinstance(value, (list, tuple))
            and all(test(item) for item in value) else None)

def _str_or_int(item):
    return isinstance(item, str) or (isinstance(item, int)
                                     and not isinstance(item, bool))

def _value(key, value):
    if key == 'checks':
        groups = value if isinstance(value, dict) else {}
        out = {name: _seq(groups.get(name), lambda item: isinstance(item, str))
               for name in ('passed', 'failed', 'not_run') if name in groups}
        return None if any(item is None for item in out.values()) else out
    if key == 'block_candidates':
        pairs = value if isinstance(value, dict) else {}
        out = {}
        for block, candidates in pairs.items():
            names = _seq(candidates, lambda item: isinstance(item, str)
                         and _CANDIDATE.fullmatch(item) is not None)
            if not isinstance(block, str) or _BLOCK.fullmatch(block) is None \
                    or names is None:
                return None
            out[block] = names
        return out
    if value is None or isinstance(value, (bool, str, int)):
        return value
    return _seq(value, _str_or_int)

def _failure(document):
    failure = document.get('failure') or {}
    return {'failure': {
                'exit_code': failure.get('exit_code'), 'code': failure.get('code'),
                'write_state': failure.get('write_state'),
                'problem_codes': _seq(failure.get('problem_codes'),
                                      lambda item: isinstance(item, str)) or []},
            'paths': {key: value
                      for key, value in (document.get('paths') or {}).items()
                      if key in _FAILURE_PATHS and isinstance(value, str)},
            'problems': [{'code': item.get('code')}
                         for item in (document.get('problems') or [])
                         if isinstance(item, dict) and item.get('code')]}

def project_clean_detail(subcommand, document):
    """按子命令白名单硬投影; 失败详情优先于同名成功动作。"""
    document = document if isinstance(document, dict) else {}
    if 'failure' in document:
        return _failure(document)
    allowed = _ALLOWED.get(subcommand)
    if allowed is None:
        return {}
    out = {}
    for key in allowed:
        if key not in document:
            continue
        value = _value(key, document[key])
        if value is not None or document[key] is None:
            out[key] = value
    return out
