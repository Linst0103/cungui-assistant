# -*- coding: utf-8 -*-
"""Private, single-stamp review kernel. Python 2.7/3; no business writes.

Defines the minimal valid decision interface for sliver review workbenches.
Workspace files are private evidence, not a second source of decisions.
Only accept_decisions changes the append-only journal. Geometry and existing
rule evaluation are injected; ArcPy is imported lazily by the default adapter.
"""
from __future__ import unicode_literals

import contextlib
import collections
import csv
import ctypes
import datetime
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import functools
import traceback
import uuid

try:
    TEXT = unicode
    STRINGS = (str, unicode)
    INTEGERS = (int, long)
except NameError:
    TEXT = str
    STRINGS = (str,)
    INTEGERS = (int,)

PREFIX = 'fjrp.review.'
IDENTITY = 'geometry-context/1'
ACTIONS = ('keep', 'merge_into', 'repair_geometry')
LAYERS = ('GHDLTB', 'GKBJ')
ROLES = ('landuse', 'boundary', 'base', 'village', 'sanxian')
REASONS = tuple(('NONE NO_DECISION DEFERRED REVOKED SUPERSEDED OBJECT_CHANGED '
                 'TARGET_CHANGED BASIS_CHANGED NOT_UNIQUE NO_LINEAGE HARD_CONSTRAINT '
                 'EXECUTION_PENDING EXECUTION_FAILED EXECUTION_UNKNOWN RULE_REGISTERED '
                 'KEEP_VALID OPERATION_APPLIED RESOLVED_BY_RECEIPT NO_LONGER_REVIEWABLE '
                 'LEGACY_UNPROVEN INVALID_PAYLOAD REVISION_CONFLICT DEPENDENCY_MISSING '
                 'VERSION_UNSUPPORTED COVERAGE_INCOMPLETE SNAPSHOT_CHANGED '
                 'PROTECTION_BREACHED IDEMPOTENT_REPLAY').split())
STATES = tuple(('rule_registered valid_keep awaiting_execution applied resolved '
                'not_applicable pending stale unmatched revoked superseded '
                'rejected_hard execution_failed').split())
NEXT = ('continue', 'view_card', 'await_answer', 'rerun_plan',
        'resolve_dependency', 'inspect_failure', 'do_not_publish')


class ReviewError(Exception):
    """Public errors contain only a fixed reason code, never private values."""
    def __init__(self, reason='INVALID_PAYLOAD', evidence_ref=None):
        self.reason_code = reason
        self.evidence_ref = evidence_ref
        self.__suppress_context__ = True
        Exception.__init__(self, reason)

    def fault(self):
        return dict(schema=PREFIX + 'fault/1', reason_code=self.reason_code,
                    next=('do_not_publish' if self.reason_code == 'HARD_CONSTRAINT'
                          else next_for(self.reason_code)), evidence_ref=self.evidence_ref)


def next_for(reason):
    if reason in ('DEPENDENCY_MISSING', 'VERSION_UNSUPPORTED', 'COVERAGE_INCOMPLETE'):
        return 'resolve_dependency'
    if reason in ('EXECUTION_FAILED', 'EXECUTION_UNKNOWN', 'PROTECTION_BREACHED'):
        return 'inspect_failure'
    if reason in ('OBJECT_CHANGED', 'TARGET_CHANGED', 'BASIS_CHANGED',
                  'SNAPSHOT_CHANGED', 'REVISION_CONFLICT'):
        return 'rerun_plan'
    if reason in ('NONE', 'KEEP_VALID', 'RULE_REGISTERED', 'OPERATION_APPLIED',
                  'RESOLVED_BY_RECEIPT', 'NO_LONGER_REVIEWABLE', 'SUPERSEDED'):
        return 'continue'
    return 'await_answer'


def classification(reason, is_fault=True):
    if reason in ('EXECUTION_FAILED', 'EXECUTION_UNKNOWN', 'PROTECTION_BREACHED'):
        return 'exec', 3
    if reason in ('INVALID_PAYLOAD', 'VERSION_UNSUPPORTED', 'DEPENDENCY_MISSING',
                  'COVERAGE_INCOMPLETE', 'SNAPSHOT_CHANGED') or (
                      is_fault and reason == 'HARD_CONSTRAINT'):
        return 'blocked', 2
    return 'needs_confirmation', 4


def _require(ok, reason='INVALID_PAYLOAD'):
    if not ok:
        raise ReviewError(reason)


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        _require(key not in out)
        out[key] = value
    return out


def _bad_constant(value):
    raise ReviewError()


def _finite(value):
    if isinstance(value, float):
        _require(not math.isnan(value) and not math.isinf(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            _require(isinstance(key, STRINGS))
            _finite(item)
    elif isinstance(value, list):
        for item in value:
            _finite(item)


def loads(raw):
    try:
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_bad_constant)
        _finite(value)
        return value
    except ReviewError:
        raise
    except (ValueError, UnicodeError, TypeError):
        raise ReviewError()


def canonical(value):
    """Metadata canonicalization. Float-bearing private facts use typed()."""
    def no_float(item):
        _require(not isinstance(item, float))
        if isinstance(item, dict):
            for key, val in item.items():
                _require(isinstance(key, STRINGS))
                no_float(val)
        elif isinstance(item, (list, tuple)):
            for val in item:
                no_float(val)
    no_float(value)
    def ordered(item):
        if isinstance(item, dict):
            # Python 2's narrow Unicode build otherwise sorts surrogate pairs
            # as UTF-16 units, not the Unicode codepoints required by v1.
            keys = sorted(item, key=lambda key: key.encode('utf-32-be'))
            return collections.OrderedDict((key, ordered(item[key])) for key in keys)
        if isinstance(item, (list, tuple)):
            return [ordered(val) for val in item]
        return item
    return json.dumps(ordered(_unicode_tree(value)), ensure_ascii=True, sort_keys=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _unicode_tree(value):
    if isinstance(value, bytes):
        return value.decode('utf-8')
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key = key.decode('utf-8') if isinstance(key, bytes) else key
            _require(key not in result)
            result[key] = _unicode_tree(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_unicode_tree(item) for item in value]
    return value


def sha(raw):
    return TEXT(hashlib.sha256(raw).hexdigest())


EMPTY_REVISION = sha(b'')


def typed(value):
    """Lossless private-value encoding; bool/int/text/null remain distinct."""
    if value is None:
        return ['null']
    if isinstance(value, bool):
        return ['bool', value]
    if isinstance(value, INTEGERS):
        return ['int', TEXT(value)]
    if isinstance(value, float):
        _finite(value)
        return ['binary64', struct.pack('<d', 0.0 if value == 0 else value).hex()
                if sys.version_info[0] >= 3 else
                struct.pack('<d', 0.0 if value == 0 else value).encode('hex')]
    if isinstance(value, STRINGS):
        return ['text', _unicode_tree(value)]
    if isinstance(value, (list, tuple)):
        return ['array', [typed(item) for item in value]]
    if isinstance(value, dict):
        _require(all(isinstance(key, STRINGS) for key in value))
        value = _unicode_tree(value)
        return ['object', [[key, typed(value[key])] for key in sorted(value)]]
    raise ReviewError()


def digest(value):
    return sha(canonical(value))


def value_digest(value):
    return digest(typed(value))


def opaque_id(label):
    name = label.encode('utf-8') if sys.version_info[0] == 2 else label
    return TEXT(uuid.uuid5(uuid.NAMESPACE_URL, name).hex)


def _text(value):
    _require(isinstance(value, STRINGS) and bool(value))


def _nullable_text(value):
    if value is not None:
        _text(value)


def _hash(value):
    _require(isinstance(value, STRINGS) and re.match(r'^[0-9a-f]{64}\Z', value) is not None)


def _bool(value):
    _require(type(value) is bool)


def _enum(values):
    def check(value):
        _require(value in values and isinstance(value, STRINGS))
    return check


def _list(check):
    def verify(value):
        _require(isinstance(value, list))
        for item in value:
            check(item)
    return verify


def _nullable(check):
    def verify(value):
        if value is not None:
            check(value)
    return verify


def _fields(value, fields, kind=None):
    _require(isinstance(value, dict))
    if kind:
        _require(value.get('schema') == PREFIX + kind + '/1', 'VERSION_UNSUPPORTED')
        fields = dict(fields, schema=_text)
    _require(set(value) == set(fields))
    for key, check in fields.items():
        check(value[key])
    return value


def ref_check(value):
    _fields(value, dict(path=_text, sha256=_hash))
    _require('://' not in value['path'])


OPTION = dict(option_ref=_text, action=_enum(ACTIONS), target_ref=_nullable_text,
              basis_digest=_hash, supported=_bool)


def option_check(value):
    _fields(value, OPTION)
    _require((value['action'] == 'merge_into') == (value['target_ref'] is not None))


OBJECT = dict(object_ref=_text, layer=_enum(LAYERS), object_version=_hash,
              geometry_digest=_hash, attributes_digest=_hash, basis_digest=_hash,
              geometry_ref=ref_check, context_ref=ref_check,
              aliases=_list(_text), rule_result=lambda v: _fields(
                  v, dict(action=_enum(('none', 'keep', 'merge', 'reclass')),
                          rule=_text_or_empty)),
              review_requirement=_enum(('required', 'not_required')),
              options=_list(option_check))


def _text_or_empty(value):
    _require(isinstance(value, STRINGS))


SNAPSHOT = dict(stamp=_text, candidate_id=_text, snapshot_id=_text,
                parent_snapshot_id=_nullable_text, baseline_ref=ref_check,
                candidate_ref=ref_check, implementation_ref=ref_check,
                rules_ref=ref_check, identity_version=_enum((IDENTITY,)),
                facts_ref=ref_check, coverage=lambda v: _fields(
                    v, dict(complete=_bool, roles=_list(_enum(ROLES)))))
EVENT = dict(event_id=_text, request_id=_text, stamp=_text,
             expected_revision=_hash, supersedes=_nullable_text, review_ref=ref_check,
             object_ref=_text, object_version=_hash, basis_digest=_hash,
             intent=_enum(('choose', 'defer', 'revoke')),
             action=_nullable(_enum(ACTIONS)), target_ref=_nullable_text,
             reason_ref=_nullable(ref_check), confirmation_ref=ref_check,
             source=_enum(('html', 'chat', 'legacy_import')), answered_at=_text)
EDGE = dict(object_ref=_text, object_version=_hash, layer=_enum(LAYERS))
RECEIPT = dict(receipt_id=_text, operation_id=_text, stamp=_text, attempt_id=_text,
               decision_event_id=_nullable_text, effective_digest=_hash,
               kind=_enum(ACTIONS + ('rebuild_boundary', 'dissolve', 'reindex')),
               cause=_enum(('human', 'rule', 'rebuild')),
               pre_snapshot_id=_text, post_snapshot_id=_nullable_text,
               inputs=_list(lambda v: _fields(v, EDGE)),
               outputs=_list(lambda v: _fields(v, EDGE)),
               state=_enum(('succeeded', 'failed', 'unknown', 'not_started')),
               evidence_ref=ref_check)
ITEM = dict(item_ref=_text, object_ref=_text, event_id=_nullable_text,
            origin=_enum(('human', 'rule', 'unresolved')), state=_enum(STATES),
            action=_nullable(_enum(ACTIONS)), target_ref=_nullable_text,
            reason_code=_enum(REASONS), evidence_ref=ref_check)
SCHEMAS = {
    'snapshot': SNAPSHOT, 'decision': EVENT, 'receipt': RECEIPT,
    'resolve': dict(snapshot_ref=ref_check, journal_ref=ref_check,
                    receipts_ref=ref_check, capabilities=_list(_enum(ACTIONS))),
    'bundle': dict(review_id=_text, stamp=_text, snapshot_ref=ref_check,
                   journal_revision=_hash, effective_ref=ref_check, cards_ref=ref_check),
    'answer': dict(request_id=_text, stamp=_text, review_ref=ref_check,
                   block_ref=_text, intent=_enum(('choose', 'defer', 'revoke')),
                   option_ref=_nullable_text, supersedes=_nullable_text,
                   reason_ref=_nullable(ref_check), confirmation_ref=ref_check,
                   source=_enum(('html', 'chat', 'legacy_import')), answered_at=_text),
    'intake': dict(request_id=_text, accepted=_bool, journal_revision=_hash,
                   event_ids=_list(_text), reason_code=_enum(REASONS),
                   evidence_ref=ref_check),
    'effective': dict(stamp=_text, snapshot_id=_text, candidate_id=_text,
                      journal_revision=_hash, receipts_digest=_hash,
                      identity_version=_enum((IDENTITY,)), implementation_ref=ref_check,
                      rules_ref=ref_check, effective_digest=_hash,
                      items=_list(lambda v: _fields(v, ITEM)),
                      can_execute=_bool, decisions_settled=_bool, summary_ref=ref_check),
    'summary': dict(stamp=_text, snapshot_id=_text, can_execute=_bool,
                    decisions_settled=_bool, counts=_list(lambda v: _fields(
                        v, dict(layer=_enum(LAYERS), state=_enum(STATES),
                                unit=_enum(('current_object', 'decision_event')),
                                count=_count))),
                    questions=_list(lambda v: _fields(
                        v, dict(block_ref=_text, operation_ref=_nullable_text,
                                reason_code=_enum(REASONS), next=_enum(NEXT)))),
                    paths=_list(_text)),
    'fault': dict(reason_code=_enum(REASONS), next=_enum(NEXT),
                  evidence_ref=_nullable(ref_check)),
}


def _count(value):
    _require(type(value) in INTEGERS and value >= 0)


def validate(value, kind):
    _fields(value, SCHEMAS[kind], kind)
    if kind in ('decision', 'answer'):
        _require(re.match(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?'
                          r'(?:Z|[+-]\d\d:\d\d)\Z', value['answered_at']) is not None)
        try:
            datetime.datetime.strptime(value['answered_at'][:19], '%Y-%m-%dT%H:%M:%S')
            if not value['answered_at'].endswith('Z'):
                _require(int(value['answered_at'][-5:-3]) < 24 and
                         int(value['answered_at'][-2:]) < 60)
        except ValueError:
            raise ReviewError()
        if kind == 'decision':
            _require((value['intent'] == 'choose') == (value['action'] is not None))
            _require((value['action'] == 'merge_into') == (value['target_ref'] is not None))
        else:
            _require((value['intent'] == 'choose') == (value['option_ref'] is not None))
        if value['intent'] == 'revoke':
            _require(value['supersedes'] is not None)
    if kind == 'effective':
        content = dict(value)
        expected = content.pop('effective_digest')
        _require(digest(content) == expected, 'SNAPSHOT_CHANGED')
    return value


def _replace(source, target):
    if os.name == 'nt':
        move = ctypes.windll.kernel32.MoveFileExW
        move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
        _require(move(TEXT(source), TEXT(target), 0x1 | 0x8) != 0,
                 'DEPENDENCY_MISSING')
    else:
        os.rename(source, target)


class Workspace(object):
    """Registered private files under one root; never opens an arbitrary ref."""
    def __init__(self, root):
        self.root = os.path.realpath(root)
        self.registry_path = os.path.join(self.root, 'review-workspace.json')
        self.depth = 0
        self.read_stack = []
        self.registry = self._registry()

    @classmethod
    def create(cls, root, stamp):
        _text(stamp)
        root = os.path.realpath(root)
        repo = os.path.realpath(os.path.dirname(os.path.dirname(__file__)))
        _require(not _within(root, repo))
        os.mkdir(root)  # Existing workspaces are never overwritten.
        os.mkdir(os.path.join(root, 'payloads'))
        registry = dict(schema=PREFIX + 'workspace/1', stamp=stamp,
                        files=['journal.jsonl'], bindings=[])
        with io.open(os.path.join(root, 'journal.jsonl'), 'wb') as stream:
            stream.write(b'')
        with io.open(os.path.join(root, 'review-workspace.json'), 'wb') as stream:
            stream.write(canonical(registry))
        return cls(root)

    def _registry(self):
        try:
            with io.open(self.registry_path, 'rb') as stream:
                value = loads(stream.read())
            _fields(value, dict(stamp=_text, files=_list(_text),
                                bindings=_list(_text)), 'workspace')
            _require(len(value['files']) == len(set(value['files'])))
            for path in value['files']:
                _require(not os.path.isabs(path) and _within(
                    os.path.realpath(os.path.join(self.root, path)), self.root))
            return value
        except (IOError, OSError):
            raise ReviewError('DEPENDENCY_MISSING')

    @property
    def stamp(self):
        return self.registry['stamp']

    @contextlib.contextmanager
    def lock(self):
        if self.depth:
            self.depth += 1
            try:
                yield
            finally:
                self.depth -= 1
            return
        path = os.path.join(self.root, 'review.lock')
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            raise ReviewError('REVISION_CONFLICT')
        os.close(fd)
        self.depth = 1
        try:
            self.registry = self._registry()
            yield
        finally:
            self.depth = 0
            os.unlink(path)

    def _atomic(self, path, raw):
        temp = os.path.join(self.root, 'commit-' + uuid.uuid4().hex)
        with io.open(temp, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _replace(temp, path)

    @contextlib.contextmanager
    def pin_reads(self):
        pinned = {}
        self.read_stack.append(pinned)
        try:
            yield
            for reference in list(pinned.values()):
                self.read_bytes(reference)
        finally:
            self.read_stack.pop()

    def ref(self, relative):
        _require(relative in self.registry['files'])
        path = os.path.realpath(os.path.join(self.root, relative))
        _require(_within(path, self.root))
        try:
            with io.open(path, 'rb') as stream:
                return dict(path=path, sha256=sha(stream.read()))
        except (IOError, OSError):
            raise ReviewError('DEPENDENCY_MISSING')

    def read_bytes(self, reference):
        ref_check(reference)
        path = os.path.realpath(reference['path'])
        relative = os.path.relpath(path, self.root)
        _require(_within(path, self.root) and relative in self.registry['files'])
        try:
            with io.open(path, 'rb') as stream:
                raw = stream.read()
        except (IOError, OSError):
            raise ReviewError('DEPENDENCY_MISSING')
        _require(sha(raw) == reference['sha256'], 'SNAPSHOT_CHANGED')
        for pinned in self.read_stack:
            old = pinned.get(path)
            _require(old is None or old == reference, 'SNAPSHOT_CHANGED')
            pinned[path] = reference
        return raw

    def read(self, reference, kind=None):
        value = loads(self.read_bytes(reference))
        return validate(value, kind) if kind else value

    def put_bytes(self, raw, suffix='.json'):
        _require(suffix in ('.json', '.csv', '.bin'))
        relative = os.path.join('payloads', sha(raw) + suffix)
        with self.lock():
            path = os.path.join(self.root, relative)
            if relative not in self.registry['files']:
                _require(not os.path.exists(path), 'REVISION_CONFLICT')
                with io.open(path, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                self.registry['files'].append(relative)
                self._atomic(self.registry_path, canonical(self.registry))
            reference = self.ref(relative)
            _require(reference['sha256'] == sha(raw), 'SNAPSHOT_CHANGED')
            return reference

    def put(self, value):
        _finite(value)
        raw = json.dumps(_unicode_tree(value), ensure_ascii=True, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
        reference = self.put_bytes(raw)
        if isinstance(value, dict) and value.get('schema') == PREFIX + 'binding/1':
            with self.lock():
                name = os.path.relpath(reference['path'], self.root)
                if name not in self.registry['bindings']:
                    self.registry['bindings'].append(name)
                    self._atomic(self.registry_path, canonical(self.registry))
        return reference

    def journal_ref(self):
        self.registry = self._registry()
        return self.ref('journal.jsonl')

    def journal(self, reference):
        _require(os.path.realpath(reference['path']) ==
                 os.path.join(self.root, 'journal.jsonl'))
        raw = self.read_bytes(reference)
        _require(not raw or raw.endswith(b'\n'))
        events, seen, leaves, requests = [], {}, {}, set()
        prefix = b''
        for line in raw.splitlines(True):
            event = validate(loads(line), 'decision')
            _require(event['stamp'] == self.stamp)
            _require(event['event_id'] not in seen and event['request_id'] not in requests)
            _require(event['expected_revision'] == sha(prefix), 'REVISION_CONFLICT')
            old = leaves.get(event['object_ref'])
            _require(event['supersedes'] == (old['event_id'] if old else None),
                     'REVISION_CONFLICT')
            seen[event['event_id']] = event
            requests.add(event['request_id'])
            leaves[event['object_ref']] = event
            events.append(event)
            prefix += line
        return raw, events


def _within(path, root):
    return os.path.normcase(path).startswith(os.path.normcase(root + os.sep))


def _workspace(reference):
    ref_check(reference)
    path = os.path.dirname(os.path.realpath(reference['path']))
    # Payloads have exactly one owning workspace, not an arbitrary ancestor.
    _require(os.path.basename(path) == 'payloads')
    return Workspace(os.path.dirname(path))


def _adapter(store, adapter=None):
    """Bind the caller-supplied geometry port; never import the engine here.

    The core must not import `review_geometry` (that would re-create the loop);
    a caller that has no trusted adapter fails closed with DEPENDENCY_MISSING,
    and a supplied adapter must belong to this same workspace."""
    _require(adapter is not None, 'DEPENDENCY_MISSING')
    _require(adapter.store.root == store.root)
    return adapter


def _owning_store(reference, adapter):
    store = _workspace(reference)
    if adapter is not None:
        _require(adapter.store.root == store.root)
        return adapter.store
    return store


def safe_api(function):
    """Never leak raw engine/IO exceptions through public interface calls."""
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ReviewError:
            raise
        except Exception as raw_error:
            detail = traceback.format_exc().encode('utf-8')
            store = None
            for value in list(args) + list(kwargs.values()):
                if hasattr(value, 'store'):
                    store = value.store
                    break
            if store is None:
                for value in args:
                    if isinstance(value, dict) and set(value) == set(('path', 'sha256')):
                        try:
                            store = _workspace(value)
                            break
                        except Exception:
                            pass
            evidence = None
            if store is not None:
                try:
                    evidence = store.put_bytes(detail, '.bin')
                except Exception:
                    pass
            reason = ('EXECUTION_UNKNOWN' if function.__name__ in (
                          'accept_decisions', 'accept_current_decisions')
                      and isinstance(raw_error, (IOError, OSError)) else
                      'INVALID_PAYLOAD' if isinstance(raw_error, (ValueError, TypeError,
                                                                UnicodeError)) else
                      'DEPENDENCY_MISSING')
            raise ReviewError(reason, evidence)
    return guarded


def _unique(values, key):
    out = {}
    for item in values:
        _require(item[key] not in out, 'NOT_UNIQUE')
        out[item[key]] = item
    return out


def load_snapshot(store, reference, adapter):
    snapshot = store.read(reference, 'snapshot')
    _require(snapshot['stamp'] == store.stamp)
    _require(snapshot['coverage']['complete'] and
             set(snapshot['coverage']['roles']) == set(ROLES) and
             len(snapshot['coverage']['roles']) == len(ROLES), 'COVERAGE_INCOMPLETE')
    for key in ('baseline_ref', 'candidate_ref', 'implementation_ref', 'rules_ref'):
        manifest = store.read(snapshot[key])
        _fields(manifest, dict(files=_list(ref_check)), 'manifest')
        for file_ref in manifest['files']:
            store.read_bytes(file_ref)
        _require(bool(manifest['files']), 'DEPENDENCY_MISSING')
    facts = store.read(snapshot['facts_ref'])
    _fields(facts, dict(objects=_list(lambda v: _fields(v, OBJECT)),
                        background=lambda v: _fields(
                            v, dict((role, _list(ref_check))
                                    for role in ('base', 'village', 'sanxian')))), 'facts')
    objects = _unique(facts['objects'], 'object_ref')
    adapter.verify_facts(snapshot, facts)
    return snapshot, objects


def _read_receipts(store, reference):
    index = store.read(reference)
    _fields(index, dict(receipts=_list(ref_check)), 'receipts')
    loaded = []
    for receipt_ref in index['receipts']:
        receipt = store.read(receipt_ref, 'receipt')
        _require(receipt['stamp'] == store.stamp)
        _require((receipt['cause'] == 'human') ==
                 (receipt['decision_event_id'] is not None))
        _unique(receipt['inputs'], 'object_ref')
        _unique(receipt['outputs'], 'object_ref')
        store.read_bytes(receipt['evidence_ref'])
        loaded.append((receipt, receipt_ref))
    _unique([r for r, _ in loaded], 'receipt_id')
    _unique([r for r, _ in loaded], 'operation_id')
    binding = [[r['receipt_id'], ref['sha256']]
               for r, ref in sorted(loaded, key=lambda pair: pair[0]['receipt_id'])]
    return loaded, digest(binding)


def _event_card(store, event, adapter):
    bundle = store.read(event['review_ref'], 'bundle')
    snapshot, objects = load_snapshot(store, bundle['snapshot_ref'], adapter)
    cards = store.read(bundle['cards_ref'])
    _fields(cards, dict(cards=_list(card_check)), 'cards')
    _unique(cards['cards'], 'block_ref')
    matches = [card for card in cards['cards']
               if card['object_ref'] == event['object_ref']]
    _require(len(matches) == 1, 'NOT_UNIQUE')
    card = matches[0]
    obj = objects.get(card['object_ref'])
    _require(obj is not None)
    for key in ('object_version', 'basis_digest', 'options'):
        _require(card[key] == obj[key], 'SNAPSHOT_CHANGED')
    store.read_bytes(card['artifact_ref'])
    return snapshot, obj, card


def card_check(value):
    _fields(value, dict(block_ref=_text, object_ref=_text, object_version=_hash,
                        basis_digest=_hash, options=_list(option_check),
                        artifact_ref=ref_check))


def _match(original, objects, adapter):
    candidates = [obj for obj in objects.values() if obj['layer'] == original['layer']
                  and obj['attributes_digest'] == original['attributes_digest']
                  and adapter.equivalent(original, obj)]
    exact = [obj for obj in candidates if obj['basis_digest'] == original['basis_digest']]
    if len(exact) > 1 or (not exact and len(candidates) > 1):
        return None, 'NOT_UNIQUE'
    if exact:
        return exact[0], None
    if candidates:
        return candidates[0], 'BASIS_CHANGED'
    current = objects.get(original['object_ref'])
    if current is not None:
        return current, 'OBJECT_CHANGED'
    return None, 'NO_LINEAGE'


def _selection(event, original):
    choices = [option for option in original['options']
               if option['action'] == event['action']
               and option['target_ref'] == event['target_ref']
               and option['basis_digest'] == event['basis_digest']]
    _require(len(choices) == 1, 'NOT_UNIQUE')
    return choices[0]


def _legal(event, current, objects, adapter, capabilities):
    if event['action'] not in capabilities:
        return 'DEPENDENCY_MISSING'
    options = [o for o in current['options'] if o['action'] == event['action']
               and o['target_ref'] == event['target_ref']]
    if len(options) != 1 or not options[0]['supported']:
        return 'DEPENDENCY_MISSING'
    if event['action'] == 'merge_into':
        target = objects.get(event['target_ref'])
        if target is None:
            return 'TARGET_CHANGED'
        if target['layer'] != current['layer'] or target['object_ref'] == current['object_ref']:
            return 'HARD_CONSTRAINT'
        if not adapter.legal_merge(current, target):
            return 'HARD_CONSTRAINT'
    return None


def _receipt_chain(store, event, original, current_snapshot, objects, receipts,
                   adapter):
    """Only verified, current-candidate ancestors may explain disappearance."""
    applicable = []
    for receipt, reference in receipts:
        evidence = store.read(receipt['evidence_ref'])
        _fields(evidence, dict(pre_snapshot_ref=ref_check,
                              post_snapshot_ref=_nullable(ref_check),
                              effective_ref=ref_check,
                              relations=_list(lambda v: _fields(
                                  v, dict(input_ref=_text, output_ref=_text))),
                              readback_ref=_nullable(ref_check)), 'operation-evidence')
        pre, before = load_snapshot(store, evidence['pre_snapshot_ref'], adapter)
        _require(receipt['pre_snapshot_id'] == pre['snapshot_id'])
        projection = store.read(evidence['effective_ref'], 'effective')
        _require(projection['effective_digest'] == receipt['effective_digest']
                 and projection['snapshot_id'] == pre['snapshot_id']
                 and projection['candidate_id'] == pre['candidate_id']
                 and projection['stamp'] == store.stamp)
        # A failed isolated attempt is history, not the current candidate.
        if pre['candidate_id'] != current_snapshot['candidate_id']:
            continue
        if event['event_id'] is not None and receipt['decision_event_id'] == event['event_id']:
            _require(receipt['kind'] == event['action'] and receipt['cause'] == 'human')
        post, after = None, {}
        if evidence['post_snapshot_ref'] is not None:
            post, after = load_snapshot(store, evidence['post_snapshot_ref'], adapter)
            _require(post['snapshot_id'] == receipt['post_snapshot_id']
                     and post['parent_snapshot_id'] == pre['snapshot_id']
                     and post['candidate_id'] == pre['candidate_id'])
        elif receipt['post_snapshot_id'] is not None:
            raise ReviewError()
        for edge in receipt['inputs']:
            _require(edge['object_ref'] in before and all(
                before[edge['object_ref']][key] == edge[key] for key in EDGE))
        for edge in receipt['outputs']:
            _require(edge['object_ref'] in after and all(
                after[edge['object_ref']][key] == edge[key] for key in EDGE))
        if receipt['cause'] == 'human':
            _, journal_events = store.journal(store.journal_ref())
            choices = [e for e in journal_events
                       if e['event_id'] == receipt['decision_event_id']]
            _require(len(choices) == 1, 'EXECUTION_UNKNOWN')
            choice = choices[0]
            applicable_items = [i for i in projection['items']
                                if i['event_id'] == choice['event_id']]
            _require(len(applicable_items) == 1 and projection['can_execute']
                     and applicable_items[0]['state'] in ('awaiting_execution', 'valid_keep')
                     and applicable_items[0]['action'] == choice['action'] == receipt['kind']
                     and applicable_items[0]['target_ref'] == choice['target_ref'],
                     'EXECUTION_UNKNOWN')
            _require(any(edge['object_ref'] == choice['object_ref']
                         and edge['object_version'] == choice['object_version']
                         for edge in receipt['inputs']), 'EXECUTION_UNKNOWN')
            if choice['target_ref']:
                _require(any(edge['object_ref'] == choice['target_ref']
                             for edge in receipt['inputs']), 'EXECUTION_UNKNOWN')
                _require(adapter.legal_merge(before[choice['object_ref']],
                                             before[choice['target_ref']]), 'HARD_CONSTRAINT')
        input_refs = set(edge['object_ref'] for edge in receipt['inputs'])
        output_refs = set(edge['object_ref'] for edge in receipt['outputs'])
        _require(all(r['input_ref'] in input_refs and r['output_ref'] in output_refs
                     for r in evidence['relations']))
        if receipt['state'] == 'succeeded':
            _require(post is not None and evidence['readback_ref'] is not None
                     and bool(receipt['outputs']) and projection['can_execute'],
                     'EXECUTION_UNKNOWN')
            readback = store.read(evidence['readback_ref'])
            _fields(readback, dict(snapshot_ref=ref_check), 'readback')
            _require(readback['snapshot_ref'] == evidence['post_snapshot_ref'])
            _require(set(r['input_ref'] for r in evidence['relations']) == input_refs
                     and set(r['output_ref'] for r in evidence['relations']) == output_refs,
                     'EXECUTION_UNKNOWN')
            adapter.verify_operation(receipt, evidence, before, after)
        applicable.append((receipt, reference, pre, post, evidence, before, after))
    parents = {}
    for row in applicable:
        if row[3] is None:
            continue
        post_id, pre_id = row[3]['snapshot_id'], row[2]['snapshot_id']
        _require(post_id != pre_id and (post_id not in parents or parents[post_id] == pre_id),
                 'NOT_UNIQUE')
        parents[post_id] = pre_id
    for start in parents:
        seen, node = set(), start
        while node in parents:
            _require(node not in seen, 'NOT_UNIQUE')
            seen.add(node)
            node = parents[node]
    # Unique direct snapshot chain, rooted in the actual final snapshot.
    ancestors = set([current_snapshot['snapshot_id']])
    changed = True
    while changed:
        changed = False
        for receipt, reference, pre, post, evidence, before, after in applicable:
            if post and post['snapshot_id'] in ancestors:
                if pre['snapshot_id'] not in ancestors:
                    ancestors.add(pre['snapshot_id'])
                    changed = True
    active = [r for r in applicable if r[2]['snapshot_id'] in ancestors and
              (r[3] is None or r[3]['snapshot_id'] in ancestors)]
    successful = [r for r in active if r[0]['state'] == 'succeeded']
    active = [r for r in active if r[0]['state'] == 'succeeded' or not any(
        other[0]['decision_event_id'] == r[0]['decision_event_id']
        and other[0]['inputs'] == r[0]['inputs']
        and other[0]['kind'] == r[0]['kind'] for other in successful)]
    # Trace object versions, not aliases or grouped attribute keys.
    frontier = [(original['object_ref'], original['object_version'])]
    used, last_kind, evidence_ref = set(), None, None
    touched = False
    while True:
        found = []
        for index, row in enumerate(active):
            if index in used:
                continue
            receipt, reference, pre, post, proof, before, after = row
            if any((edge['object_ref'], edge['object_version']) in frontier
                   for edge in receipt['inputs']):
                found.append((index, row))
        if not found:
            break
        # Causal order: an operation on the earliest available snapshot first.
        earliest = [(i, r) for i, r in found if not any(
            other[1][3] is not None and other[1][3]['snapshot_id'] == r[2]['snapshot_id']
            for other in found)]
        _require(len(earliest) == 1, 'NOT_UNIQUE')
        index, row = earliest[0]
        receipt, reference, pre, post, proof, before, after = row
        used.add(index)
        touched = True
        if receipt['state'] in ('failed', 'unknown'):
            return 'execution_failed', ('EXECUTION_FAILED' if receipt['state'] == 'failed'
                                        else 'EXECUTION_UNKNOWN'), reference
        if receipt['state'] == 'not_started':
            return 'awaiting_execution', 'EXECUTION_PENDING', reference
        if event['action'] == 'keep':
            # A human keep is never consumed, even by a successful rule operation.
            for source_ref, version in frontier:
                source = before.get(source_ref)
                destinations = [r['output_ref'] for r in proof['relations']
                                if r['input_ref'] == source_ref]
                if source is not None:
                    if len(destinations) != 1:
                        return 'execution_failed', 'PROTECTION_BREACHED', reference
                    result = after[destinations[0]]
                    others = [r for r in proof['relations']
                              if r['output_ref'] == destinations[0]
                              and r['input_ref'] != source_ref]
                    if (others or result['attributes_digest'] != source['attributes_digest']
                            or not adapter.equivalent(source, result)):
                        return 'execution_failed', 'PROTECTION_BREACHED', reference
        next_frontier = []
        for source_ref, version in frontier:
            edges = [edge for edge in receipt['inputs']
                     if edge['object_ref'] == source_ref and edge['object_version'] == version]
            if not edges:
                next_frontier.append((source_ref, version))
                continue
            destinations = [r['output_ref'] for r in proof['relations']
                            if r['input_ref'] == source_ref]
            _require(bool(destinations), 'EXECUTION_UNKNOWN')
            for destination in destinations:
                output = after[destination]
                next_frontier.append((output['object_ref'], output['object_version']))
        frontier = next_frontier
        last_kind, evidence_ref = receipt['kind'], reference
    if not touched:
        return None
    finals = [obj for obj in objects.values()
              if (obj['object_ref'], obj['object_version']) in frontier]
    if not finals or len(finals) != len(set(frontier)):
        return 'unmatched', 'NO_LINEAGE', evidence_ref
    if event['action'] == 'keep':
        return None
    if last_kind in ('rebuild_boundary', 'dissolve', 'reindex') and len(finals) == 1:
        if (finals[0]['object_version'] == original['object_version']
                and finals[0]['basis_digest'] == original['basis_digest']):
            # Reindexing alone did not execute an approved merge/repair.
            return None
    if last_kind in ('rebuild_boundary', 'dissolve', 'reindex'):
        if all(final['review_requirement'] == 'not_required' for final in finals):
            return 'not_applicable', 'NO_LONGER_REVIEWABLE', evidence_ref
    if all(final['object_ref'] != original['object_ref'] for final in finals):
        return 'resolved', 'RESOLVED_BY_RECEIPT', evidence_ref
    if len(finals) != 1:
        return 'stale', 'OBJECT_CHANGED', evidence_ref
    final = finals[0]
    if event['intent'] != 'choose' and final['object_ref'] == original['object_ref'] \
            and final['review_requirement'] == 'required':
        return None
    if last_kind in ('rebuild_boundary', 'dissolve', 'reindex'):
        return 'stale', 'OBJECT_CHANGED', evidence_ref
    return 'applied', 'OPERATION_APPLIED', evidence_ref


def _item(obj_ref, event, state, reason, evidence, origin=None, action=None,
          target=None):
    return dict(item_ref=opaque_id(TEXT(obj_ref + ':' + (event['event_id'] if event else '')
                                      + ':' + state)),
                object_ref=obj_ref, event_id=event['event_id'] if event else None,
                origin=origin or ('human' if event else 'unresolved'),
                state=state, action=event['action'] if event else action,
                target_ref=event['target_ref'] if event else target,
                reason_code=reason, evidence_ref=evidence)


@safe_api
def resolve_effective(request, geometry_adapter):
    validate(request, 'resolve')
    adapter, store = geometry_adapter, geometry_adapter.store
    with store.lock(), store.pin_reads():
        _require(request['journal_ref'] == store.journal_ref(), 'REVISION_CONFLICT')
        snapshot, objects = load_snapshot(store, request['snapshot_ref'], adapter)
        raw, events = store.journal(request['journal_ref'])
        receipts, receipts_digest = _read_receipts(store, request['receipts_ref'])
        leaves = dict((event['object_ref'], event) for event in events)
        items, covered, event_objects = [], set(), {}
        for event in events:
            historical_snapshot, original, card = _event_card(store, event, adapter)
            _require(historical_snapshot['stamp'] == snapshot['stamp'])
            _require(event['object_version'] == original['object_version']
                     and event['basis_digest'] == original['basis_digest'])
            store.read_bytes(event['confirmation_ref'])
            if event['reason_ref']:
                store.read_bytes(event['reason_ref'])
            event_objects[event['event_id']] = original
            if leaves[event['object_ref']]['event_id'] != event['event_id']:
                items.append(_item(event['object_ref'], event, 'superseded', 'SUPERSEDED',
                                   event['review_ref']))
                continue
            current, mismatch = _match(original, objects, adapter)
            lineage = _receipt_chain(store, event, original, snapshot, objects,
                                     receipts, adapter)
            if lineage is not None:
                state, reason, proof = lineage
                items.append(_item(event['object_ref'], event, state, reason, proof))
                # New residual issues are separate obligations, never hidden.
                if current and state in ('execution_failed', 'awaiting_execution'):
                    covered.add(current['object_ref'])
                continue
            if current:
                covered.add(current['object_ref'])
            if mismatch:
                if mismatch == 'BASIS_CHANGED' and event['target_ref']:
                    old_target = _event_target(store, event, adapter)
                    new_target, target_mismatch = _match(old_target, objects, adapter)
                    if new_target is None or (target_mismatch and
                                             new_target['object_version'] !=
                                             old_target['object_version']):
                        mismatch = 'TARGET_CHANGED'
                state = 'unmatched' if mismatch in ('NO_LINEAGE', 'NOT_UNIQUE') else 'stale'
                items.append(_item(event['object_ref'], event, state, mismatch,
                                   request['snapshot_ref']))
                continue
            if event['intent'] != 'choose':
                state, reason = ('revoked', 'REVOKED') if event['intent'] == 'revoke' else (
                    'pending', 'DEFERRED')
            else:
                _selection(event, original)
                # Target versions belong to the original local basis too.
                reason = None
                if event['target_ref']:
                    old_target = _event_target(store, event, adapter)
                    new_target, target_mismatch = _match(old_target, objects, adapter)
                    if (target_mismatch or new_target is None or
                            new_target['object_ref'] != event['target_ref']):
                        reason = 'TARGET_CHANGED'
                reason = reason or _legal(event, current, objects, adapter,
                                           request['capabilities'])
                if reason == 'DEPENDENCY_MISSING':
                    raise ReviewError(reason)
                if reason:
                    state = 'stale' if reason == 'TARGET_CHANGED' else 'rejected_hard'
                elif event['action'] == 'keep':
                    state, reason = 'valid_keep', 'KEEP_VALID'
                else:
                    state, reason = 'awaiting_execution', 'EXECUTION_PENDING'
            items.append(_item(current['object_ref'], event, state, reason,
                               request['snapshot_ref']))
        # Execution facts must not disappear merely because there is no human
        # decision. In particular, a failed automatic stage is not an empty,
        # settled review. The same validator checks its causal/readback facts.
        for receipt, reference in receipts:
            if receipt['cause'] == 'human' and events:
                continue
            evidence = store.read(receipt['evidence_ref'])
            pre, before = load_snapshot(store, evidence['pre_snapshot_ref'], adapter)
            _require(bool(receipt['inputs']), 'EXECUTION_UNKNOWN')
            original = before[receipt['inputs'][0]['object_ref']]
            sentinel = dict(event_id=None, action=None, intent='defer')
            outcome = _receipt_chain(store, sentinel, original, snapshot, objects,
                                     receipts, adapter)
            if outcome is not None and outcome[0] in ('execution_failed', 'awaiting_execution'):
                state, reason, proof = outcome
                if original['object_ref'] not in objects:
                    raise ReviewError(reason, proof)
                if not any(i['object_ref'] == original['object_ref'] and
                           i['state'] == state for i in items):
                    items.append(_item(original['object_ref'], None, state, reason, proof,
                                       origin='rule', action=receipt['kind']
                                       if receipt['kind'] in ACTIONS else None))
                    covered.add(original['object_ref'])
        # A frozen target or cyclic manual dependency is not executable.
        keeps = set(i['object_ref'] for i in items if i['state'] == 'valid_keep')
        merges = dict((i['object_ref'], i['target_ref']) for i in items
                      if i['state'] == 'awaiting_execution' and i['action'] == 'merge_into')
        for item in items:
            if item['object_ref'] not in merges:
                continue
            seen, node = set(), item['object_ref']
            while node in merges and node not in seen:
                seen.add(node)
                node = merges[node]
            if item['target_ref'] in keeps or node in seen:
                item['state'], item['reason_code'] = 'rejected_hard', 'HARD_CONSTRAINT'
        for obj_ref in sorted(objects):
            obj = objects[obj_ref]
            rule = obj['rule_result']['rule']
            if rule in ('R6', 'K1'):
                items.append(_item(obj_ref, None, 'rule_registered', 'RULE_REGISTERED',
                                   obj['context_ref'], origin='rule', action='keep'))
            elif obj_ref not in covered and obj['review_requirement'] == 'required':
                items.append(_item(obj_ref, None, 'pending', 'NO_DECISION',
                                   obj['context_ref']))
        blocking = set(('pending', 'stale', 'unmatched', 'revoked',
                        'rejected_hard', 'execution_failed'))
        can_execute = not any(i['state'] in blocking for i in items)
        settled = can_execute and not any(i['state'] == 'awaiting_execution' for i in items)
        summary = _summary(snapshot, objects, event_objects, items, can_execute, settled)
        summary_ref = store.put(validate(summary, 'summary'))
        effective = dict(schema=PREFIX + 'effective/1', stamp=store.stamp,
                         snapshot_id=snapshot['snapshot_id'], candidate_id=snapshot['candidate_id'],
                         journal_revision=sha(raw), receipts_digest=receipts_digest,
                         identity_version=IDENTITY, implementation_ref=snapshot['implementation_ref'],
                         rules_ref=snapshot['rules_ref'], items=items,
                         can_execute=can_execute, decisions_settled=settled,
                         summary_ref=summary_ref)
        effective['effective_digest'] = digest(effective)
        validate(effective, 'effective')
        effective_ref = store.put(effective)
        store.put(dict(schema=PREFIX + 'binding/1', request_ref=store.put(request),
                       snapshot_ref=request['snapshot_ref'], effective_ref=effective_ref,
                       summary_ref=summary_ref))
        # Recheck the immutable inputs before handing the projection to a caller.
        store.read_bytes(request['snapshot_ref'])
        store.read_bytes(request['receipts_ref'])
        _require(store.journal_ref() == request['journal_ref'], 'REVISION_CONFLICT')
        return effective, summary


def _event_target(store, event, adapter):
    bundle = store.read(event['review_ref'], 'bundle')
    _, objects = load_snapshot(store, bundle['snapshot_ref'], adapter)
    _require(event['target_ref'] in objects)
    return objects[event['target_ref']]


def _summary(snapshot, objects, historical, items, can_execute, settled):
    counts, questions, current_seen = {}, [], set()
    for item in items:
        obj = objects.get(item['object_ref']) or historical.get(item['event_id'])
        _require(obj is not None)
        if item['event_id']:
            key = (obj['layer'], item['state'], 'decision_event')
            counts[key] = counts.get(key, 0) + 1
        current_key = (item['object_ref'], item['state'])
        if item['object_ref'] in objects and item['state'] != 'superseded' and \
                current_key not in current_seen:
            key = (obj['layer'], item['state'], 'current_object')
            counts[key] = counts.get(key, 0) + 1
            current_seen.add(current_key)
        if item['state'] in ('pending', 'stale', 'unmatched', 'revoked', 'rejected_hard',
                             'execution_failed', 'awaiting_execution'):
            questions.append(dict(block_ref=item['item_ref'], operation_ref=None,
                                  reason_code=item['reason_code'],
                                  next=next_for(item['reason_code'])))
    return dict(schema=PREFIX + 'summary/1', stamp=snapshot['stamp'],
                snapshot_id=snapshot['snapshot_id'], can_execute=can_execute,
                decisions_settled=settled,
                counts=[dict(layer=k[0], state=k[1], unit=k[2], count=counts[k])
                        for k in sorted(counts)],
                questions=questions, paths=[snapshot['facts_ref']['path']])


def _load_binding(store, effective_ref):
    matches = []
    for name in store.registry['bindings']:
        _require(name in store.registry['files'])
        value = store.read(store.ref(name))
        if isinstance(value, dict) and value.get('schema') == PREFIX + 'binding/1':
            _fields(value, dict(request_ref=ref_check, snapshot_ref=ref_check,
                                effective_ref=ref_check, summary_ref=ref_check), 'binding')
            if value['effective_ref'] == effective_ref:
                matches.append(value)
    _require(len(matches) == 1, 'SNAPSHOT_CHANGED')
    return matches[0]


@safe_api
def verify_effective(effective_ref, snapshot_ref, geometry_adapter=None):
    store = _owning_store(effective_ref, geometry_adapter)
    adapter = _adapter(store, geometry_adapter)
    with store.lock():
        effective = store.read(effective_ref, 'effective')
        binding = _load_binding(store, effective_ref)
        _require(binding['snapshot_ref'] == snapshot_ref, 'SNAPSHOT_CHANGED')
        request = store.read(binding['request_ref'], 'resolve')
        current, _ = resolve_effective(request, adapter)
        _require(current == effective, 'SNAPSHOT_CHANGED')
        return effective


@safe_api
def accept_decisions(bundle_ref, answers_ref, expected_revision, geometry_adapter=None):
    """v1 snapshot-only intake, retained for existing callers."""
    return _accept_core(bundle_ref, answers_ref, expected_revision, geometry_adapter)


@safe_api
def accept_current_decisions(bundle_ref, answers_ref, expected_revision,
                             current_provider, geometry_adapter=None):
    """Intake against a trusted, freshly read candidate, under the same lock.

    current_provider(store, adapter) returns a v1 resolve request and must expose
    recheck(), which revalidates its external read credentials before append.
    It is application code, never obtained from a browser or a review bundle.
    No schema or execution authority is added by this optional wrapper.
    """
    _require(callable(current_provider) and
             callable(getattr(current_provider, 'recheck', None)), 'DEPENDENCY_MISSING')
    return _accept_core(bundle_ref, answers_ref, expected_revision, geometry_adapter,
                        current_provider)


def _accept_core(bundle_ref, answers_ref, expected_revision, geometry_adapter,
                 current_provider=None):
    store = _owning_store(bundle_ref, geometry_adapter)
    adapter = _adapter(store, geometry_adapter)
    _hash(expected_revision)
    with store.lock():
        revision = store.journal_ref()
        raw, events = store.journal(revision)
        request_id = 'unread'
        write_started = False
        # Unlike a post-return pin, this set is checked BEFORE journal mutation.
        pinned = {}
        store.read_stack.append(pinned)
        try:
            bundle = store.read(bundle_ref, 'bundle')
            answer = store.read(answers_ref, 'answer')
            request_id = answer['request_id']
            _require(answer['review_ref'] == bundle_ref and
                     answer['stamp'] == bundle['stamp'] == store.stamp)
            # Canonically identical content wins before the revision check.
            # Keep the original raw answer too; the receipt points to the
            # reproducible canonical evidence, not a formatting-dependent copy.
            canonical_answer_ref = store.put(answer)
            event_id = opaque_id(TEXT(answer['request_id'] + ':' + digest(answer)))
            replay = [event for event in events if event['request_id'] == request_id]
            if replay:
                _require(len(replay) == 1 and replay[0]['event_id'] == event_id,
                         'REVISION_CONFLICT')
                prefix = raw[:raw.index(canonical(replay[0]) + b'\n')
                             + len(canonical(replay[0]) + b'\n')]
                return _intake(request_id, True, sha(prefix), [event_id],
                               ('NONE' if current_provider else 'IDEMPOTENT_REPLAY'),
                               canonical_answer_ref)
            _require(revision['sha256'] == expected_revision == bundle['journal_revision'],
                     'REVISION_CONFLICT')
            effective = verify_effective(bundle['effective_ref'], bundle['snapshot_ref'], adapter)
            _require(effective['journal_revision'] == expected_revision, 'REVISION_CONFLICT')
            _, objects = load_snapshot(store, bundle['snapshot_ref'], adapter)
            cards = store.read(bundle['cards_ref'])
            _fields(cards, dict(cards=_list(card_check)), 'cards')
            cards_by_block = _unique(cards['cards'], 'block_ref')
            _unique(cards['cards'], 'object_ref')
            _require(answer['block_ref'] in cards_by_block)
            card = cards_by_block[answer['block_ref']]
            _require(card['object_ref'] in objects)
            obj = objects[card['object_ref']]
            _require(all(card[key] == obj[key] for key in
                         ('object_version', 'basis_digest', 'options')), 'SNAPSHOT_CHANGED')
            store.read_bytes(card['artifact_ref'])
            store.read_bytes(answer['confirmation_ref'])
            if answer['reason_ref']:
                store.read_bytes(answer['reason_ref'])
            previous = [event for event in events if event['object_ref'] == obj['object_ref']]
            _require(answer['supersedes'] ==
                     (previous[-1]['event_id'] if previous else None), 'REVISION_CONFLICT')
            option = None
            if answer['intent'] == 'choose':
                choices = [o for o in card['options'] if o['option_ref'] == answer['option_ref']]
                _require(len(choices) == 1, 'NOT_UNIQUE')
                option = choices[0]
                _require(option['supported'], 'DEPENDENCY_MISSING')
            event = dict(schema=PREFIX + 'decision/1', event_id=event_id,
                         request_id=request_id, stamp=store.stamp,
                         expected_revision=expected_revision, supersedes=answer['supersedes'],
                         review_ref=bundle_ref, object_ref=obj['object_ref'],
                         object_version=obj['object_version'], basis_digest=obj['basis_digest'],
                         intent=answer['intent'], action=option['action'] if option else None,
                         target_ref=option['target_ref'] if option else None,
                         reason_ref=answer['reason_ref'], confirmation_ref=answer['confirmation_ref'],
                         source=answer['source'], answered_at=answer['answered_at'])
            validate(event, 'decision')
            current_objects, current_obj = objects, obj
            if current_provider is not None:
                current_request = current_provider(store, adapter)
                validate(current_request, 'resolve')
                _require(current_request['journal_ref'] == revision, 'REVISION_CONFLICT')
                old_snapshot = store.read(bundle['snapshot_ref'], 'snapshot')
                current_snapshot, current_objects = load_snapshot(
                    store, current_request['snapshot_ref'], adapter)
                _require(current_snapshot['candidate_id'] == old_snapshot['candidate_id']
                         and current_snapshot['stamp'] == old_snapshot['stamp'],
                         'SNAPSHOT_CHANGED')
                current_obj, mismatch = _match(obj, current_objects, adapter)
                if event['target_ref']:
                    old_target = objects.get(event['target_ref'])
                    _require(old_target is not None, 'TARGET_CHANGED')
                    new_target, target_mismatch = _match(old_target, current_objects, adapter)
                    _require(new_target is not None and
                             new_target['object_ref'] == event['target_ref'] and
                             new_target['object_version'] == old_target['object_version']
                             and target_mismatch is None,
                             'TARGET_CHANGED')
                _require(mismatch is None, mismatch or 'OBJECT_CHANGED')
                _require(current_obj['object_ref'] == obj['object_ref'] and
                         current_obj['object_version'] == obj['object_version'],
                         'OBJECT_CHANGED')
                effective, _ = resolve_effective(current_request, adapter)
            if option:
                if current_provider is None:
                    binding = _load_binding(store, bundle['effective_ref'])
                    capabilities = store.read(binding['request_ref'], 'resolve')['capabilities']
                else:
                    capabilities = current_request['capabilities']
                reason = _legal(event, current_obj, current_objects, adapter, capabilities)
                _require(reason is None, reason or 'INVALID_PAYLOAD')
                frozen = set(item['object_ref'] for item in effective['items']
                             if item['state'] == 'valid_keep')
                _require(event['target_ref'] not in frozen, 'HARD_CONSTRAINT')
            new_raw = raw + canonical(event) + b'\n'
            # Atomic prefix-preserving append, under the workspace exclusive lock.
            if current_provider is not None:
                current_provider.recheck()
            for reference in list(pinned.values()):
                store.read_bytes(reference)
            _require(store.journal_ref() == revision, 'REVISION_CONFLICT')
            write_started = True
            store._atomic(os.path.join(store.root, 'journal.jsonl'), new_raw)
            _require(store.journal_ref()['sha256'] == sha(new_raw), 'REVISION_CONFLICT')
            return _intake(request_id, True, sha(new_raw), [event_id], 'NONE',
                           canonical_answer_ref)
        except ReviewError as error:
            if write_started:
                # A failed replace/readback may already have committed. Never
                # manufacture an accepted=false receipt for an unknown outcome.
                raise ReviewError('EXECUTION_UNKNOWN', error.evidence_ref)
            return _intake(request_id, False, revision['sha256'], [],
                           error.reason_code, answers_ref)
        finally:
            store.read_stack.pop()


def _intake(request_id, accepted, revision, event_ids, reason, evidence):
    return validate(dict(schema=PREFIX + 'intake/1', request_id=request_id,
                         accepted=accepted, journal_revision=revision,
                         event_ids=event_ids, reason_code=reason, evidence_ref=evidence), 'intake')


CSV_COLUMNS = ('运行戳', '层', '主键', '决定', '并入对象', '理由')


@safe_api
def export_legacy(effective_ref, snapshot_ref, geometry_adapter=None):
    store = _owning_store(effective_ref, geometry_adapter)
    adapter = _adapter(store, geometry_adapter)
    with store.lock():
        effective = verify_effective(effective_ref, snapshot_ref, adapter)
        _require(effective['can_execute'], 'LEGACY_UNPROVEN')
        _, objects = load_snapshot(store, snapshot_ref, adapter)
        rows, aliases = [], []
        def unique_alias(obj):
            _require(len(obj['aliases']) == 1, 'NOT_UNIQUE')
            alias = obj['aliases'][0]
            _require(sum(alias in other['aliases'] for other in objects.values()
                         if other['layer'] == obj['layer']) == 1, 'NOT_UNIQUE')
            return alias
        for item in effective['items']:
            if item['state'] not in ('valid_keep', 'awaiting_execution'):
                continue
            _require(item['action'] in ('keep', 'merge_into'), 'DEPENDENCY_MISSING')
            obj = objects[item['object_ref']]
            alias = unique_alias(obj)
            target_alias = ''
            if item['target_ref']:
                target = objects[item['target_ref']]
                target_alias = unique_alias(target)
            rows.append([store.stamp, obj['layer'], alias,
                         '保留' if item['action'] == 'keep' else '并入', target_alias, ''])
            aliases.append(dict(object_ref=obj['object_ref'], alias=alias,
                                target_alias=target_alias))
        output = io.StringIO(newline='')
        if sys.version_info[0] >= 3:
            writer = csv.writer(output, lineterminator='\r\n')
            writer.writerow(CSV_COLUMNS)
            writer.writerows(rows)
            raw = b'\xef\xbb\xbf' + output.getvalue().encode('utf-8')
        else:
            import cStringIO
            output2 = cStringIO.StringIO()
            writer = csv.writer(output2, lineterminator=b'\r\n')
            writer.writerow([v.encode('utf-8') for v in CSV_COLUMNS])
            writer.writerows([[v.encode('utf-8') for v in row] for row in rows])
            raw = b'\xef\xbb\xbf' + output2.getvalue()
        csv_ref = store.put_bytes(raw, '.csv')
        binding = store.put(dict(schema=PREFIX + 'legacy-view/1', effective_ref=effective_ref,
                                 snapshot_ref=snapshot_ref, csv_ref=csv_ref, aliases=aliases))
        return csv_ref, binding


@safe_api
def legacy_overrides(effective_ref, snapshot_ref, geometry_adapter=None,
                     consumer_capabilities=None):
    _require(set(consumer_capabilities or ()) >= set(
        ('effective_binding', 'keep_freeze', 'operation_receipts')), 'DEPENDENCY_MISSING')
    csv_ref, binding_ref = export_legacy(effective_ref, snapshot_ref, geometry_adapter)
    store = _workspace(binding_ref)
    binding = store.read(binding_ref)
    effective = store.read(effective_ref, 'effective')
    items = [i for i in effective['items']
             if i['state'] in ('valid_keep', 'awaiting_execution')]
    facts = store.read(store.read(snapshot_ref)['facts_ref'])
    objects = dict((obj['object_ref'], obj) for obj in facts['objects'])
    return [dict(layer=objects[item['object_ref']]['layer'], key=alias['alias'],
                 decision='保留' if item['action'] == 'keep' else '并入',
                 target=alias['target_alias'], reason='',
                 protected=item['action'] == 'keep')
            for item, alias in zip(items, binding['aliases'])]


@safe_api
def import_legacy(csv_ref, proof_ref, geometry_adapter=None):
    """No proof, no event. Migration reports are evidence, never permission.

    proof rows point to an original same-stamp bundle and explicit Answer;
    acceptance revalidates them through the sole intake path.
    """
    store = _owning_store(csv_ref, geometry_adapter)
    with store.lock():
        raw = store.read_bytes(csv_ref)
        text = raw.decode('utf-8-sig')
        if sys.version_info[0] >= 3:
            reader = csv.DictReader(io.StringIO(text, newline=''))
            rows = list(reader)
            columns = reader.fieldnames
        else:
            import cStringIO
            reader = csv.DictReader(cStringIO.StringIO(text.encode('utf-8')))
            columns = [v.decode('utf-8') for v in (reader.fieldnames or [])]
            rows = [dict((k.decode('utf-8'), v.decode('utf-8') if v is not None else None)
                         for k, v in row.items()) for row in reader]
        _require(tuple(columns or ()) == CSV_COLUMNS)
        if proof_ref is None:
            report = dict(schema=PREFIX + 'migration/1', csv_ref=csv_ref,
                          accepted=False, count=len(rows), reason_code='LEGACY_UNPROVEN',
                          intake_ref=None)
            return report, store.put(report)
        # Only a proven import reaches geometry: the unproven path above needs
        # no adapter at all and must stay runnable without one.
        adapter = _adapter(store, geometry_adapter)
        proof = store.read(proof_ref)
        _fields(proof, dict(csv_ref=ref_check, bundle_ref=ref_check, answer_ref=ref_check,
                            expected_revision=_hash), 'legacy-proof')
        _require(proof['csv_ref'] == csv_ref and len(rows) == 1, 'LEGACY_UNPROVEN')
        answer = store.read(proof['answer_ref'], 'answer')
        _require(answer['source'] == 'legacy_import' and answer['intent'] == 'choose',
                 'LEGACY_UNPROVEN')
        bundle = store.read(proof['bundle_ref'], 'bundle')
        _, objects = load_snapshot(store, bundle['snapshot_ref'], adapter)
        cards = store.read(bundle['cards_ref'])['cards']
        matches = [c for c in cards if c['block_ref'] == answer['block_ref']]
        _require(len(matches) == 1, 'LEGACY_UNPROVEN')
        card = matches[0]
        obj = objects[card['object_ref']]
        choices = [o for o in card['options'] if o['option_ref'] == answer['option_ref']]
        _require(len(choices) == 1, 'LEGACY_UNPROVEN')
        choice, row = choices[0], rows[0]
        _require(len(obj['aliases']) == 1, 'LEGACY_UNPROVEN')
        expected = [store.stamp, obj['layer'], obj['aliases'][0],
                    '保留' if choice['action'] == 'keep' else '并入', '', row['理由']]
        _require(choice['action'] in ('keep', 'merge_into'), 'DEPENDENCY_MISSING')
        if choice['target_ref']:
            target = objects[choice['target_ref']]
            _require(len(target['aliases']) == 1, 'LEGACY_UNPROVEN')
            expected[4] = target['aliases'][0]
        _require([row.get(k) for k in CSV_COLUMNS] == expected, 'LEGACY_UNPROVEN')
        if row['理由']:
            _require(answer['reason_ref'] is not None, 'LEGACY_UNPROVEN')
            _require(store.read_bytes(answer['reason_ref']).decode('utf-8') ==
                     row['理由'], 'LEGACY_UNPROVEN')
        intake = accept_decisions(proof['bundle_ref'], proof['answer_ref'],
                                  proof['expected_revision'], adapter)
        report = dict(schema=PREFIX + 'migration/1', csv_ref=csv_ref,
                      accepted=intake['accepted'], count=len(rows),
                      reason_code=intake['reason_code'], intake_ref=store.put(intake))
        return report, store.put(report)
