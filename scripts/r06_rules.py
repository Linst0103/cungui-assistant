#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Delivery directory structure specification loader, shared by the
delivery-skeleton assembler and drawing/text generators.

Reads the declarative tree asset ``workflow_rules/成果目录结构规范.json`` once,
fails closed on any structural drift, and exposes both the folder skeleton and
a reusable file-name matcher so no other tool re-transcribes the rules.

Name templates: ``[XZQDM]``/``[XZQMC]`` literal placeholders; ``*`` is a
wildcard (``*村域综合规划图*`` = stem must contain that text; a lone ``*`` =
any stem). ``THUMBS`` + ``.DB`` has no wildcard and matches literally.
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES06 = ROOT / "workflow_rules/成果目录结构规范.json"

PROFILES = ("NORMAL", "SIMPLE", "UPDATE")

_PLACEHOLDER = re.compile(r"(\[XZQDM\]|\[XZQMC\]|\*)")


class RuleError(Exception):
    """Directory spec drift or an unusable template - must stop the caller."""


def _fail(msg):
    raise RuleError(msg)


class FolderRule(object):
    __slots__ = ("code", "parent_code", "name", "necessity")

    def __init__(self, code, parent_code, name, necessity):
        self.code = code
        self.parent_code = parent_code
        self.name = name
        self.necessity = necessity


class FileRule(object):
    __slots__ = ("code", "parent_code", "name_template", "extensions",
                 "necessity")

    def __init__(self, code, parent_code, name_template, extensions,
                 necessity):
        self.code = code
        self.parent_code = parent_code
        self.name_template = name_template
        self.extensions = extensions
        self.necessity = necessity


class Profile(object):
    """Parsed view of one profile of the delivery directory specification."""

    def __init__(self, profile, root_code, root_template, folders, files):
        self.profile = profile
        self.root_code = root_code
        self.root_template = root_template
        self.folders = folders          # tuple of FolderRule, root excluded
        self.files = files              # tuple of FileRule
        self._folders_by_code = {f.code: f for f in folders}

    def folder(self, code):
        return self._folders_by_code[code]

    def subfolders(self, code):
        return tuple(f for f in self.folders if f.parent_code == code)

    def files_in(self, folder_code):
        return tuple(f for f in self.files if f.parent_code == folder_code)

    def folder_relpath(self, folder_code):
        """Path components of a folder relative to the delivery root."""
        parts = []
        current = self._folders_by_code[folder_code]
        while current.parent_code != self.root_code:
            parts.append(current.name)
            current = self._folders_by_code[current.parent_code]
        parts.append(current.name)
        return tuple(reversed(parts))


def load_profile(profile, json_path=RULES06):
    if profile not in PROFILES:
        _fail("未知档位 %r，应为 %s 之一" % (profile, "/".join(PROFILES)))
    try:
        doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail("目录规范资产不可读: %s" % type(exc).__name__)
    if doc.get("schemaVersion") != 1:
        _fail("目录规范 schemaVersion 不受支持")
    spec = (doc.get("profiles") or {}).get(profile)
    if not isinstance(spec, dict):
        _fail("目录规范缺少档位 %s" % profile)
    root_code = (spec.get("rootCode") or "").strip()
    root_template = (spec.get("rootTemplate") or "").strip()
    if not root_code or not root_template:
        _fail("%s 档缺少 rootCode 或 rootTemplate" % profile)
    folders, files, seen_codes = [], [], {root_code}
    for fnode in spec.get("folders") or []:
        fcode = (fnode.get("code") or "").strip()
        fname = (fnode.get("name") or "").strip()
        fnec = (fnode.get("necessity") or "").strip().upper()
        if not fcode or fcode in seen_codes or not fname or fnec not in ("M", "O"):
            _fail("%s 档目录条目非法或重复: %r" % (profile, fcode))
        seen_codes.add(fcode)
        folders.append(FolderRule(fcode, root_code, fname, fnec))
        for item in fnode.get("files") or []:
            code = (item.get("code") or "").strip()
            tpl = (item.get("nameTemplate") or "").strip()
            nec = (item.get("necessity") or "").strip().upper()
            exts = item.get("extensions") or []
            if (not code or code in seen_codes or not tpl or nec not in ("M", "O")
                    or not exts or any(not isinstance(e, str) or not e.startswith(".") or e != e.upper() for e in exts)):
                _fail("%s 档文件条目非法或重复: %r" % (profile, code))
            seen_codes.add(code)
            files.append(FileRule(code, fcode, tpl, frozenset(exts), nec))
    if not folders:
        _fail("%s 档未定义子目录" % profile)
    return Profile(profile, root_code, root_template, tuple(folders), tuple(files))


def name_pattern(name_template, xzqdm, xzqmc):
    """Compile a FileName template into a full-match regex over the stem."""
    parts = []
    for token in _PLACEHOLDER.split(name_template):
        if token == "[XZQDM]":
            parts.append(re.escape(xzqdm))
        elif token == "[XZQMC]":
            parts.append(re.escape(xzqmc))
        elif token == "*":
            parts.append(".*")
        elif token:
            parts.append(re.escape(token))
    return re.compile("".join(parts))


def file_matches(rule, filename, xzqdm, xzqmc):
    """Does ``filename`` satisfy this file row? (extension, then stem)"""
    dot = filename.rfind(".")
    if dot <= 0:  # no dot, or leading dot only (hidden file)
        stem, ext = filename, ""
    else:
        stem, ext = filename[:dot], filename[dot:]
    if ext.upper() not in rule.extensions:
        return False
    return name_pattern(rule.name_template, xzqdm, xzqmc).fullmatch(stem) is not None


def any_match(rules, filename, xzqdm, xzqmc):
    """True if the filename satisfies any of the file rows."""
    return any(file_matches(rule, filename, xzqdm, xzqmc) for rule in rules)


def single_extension_name(rule):
    """Resolved file name for a row with exactly one extension, else None."""
    if len(rule.extensions) != 1:
        return None
    return rule.name_template + tuple(rule.extensions)[0]


def root_display_name(profile, xzqdm, xzqmc, root_name=None,
                      maintenance_time=None):
    """Root directory name: directory spec template, or a full override.

    The template's first ``*`` takes XZQMC. The UPDATE template
    ``[XZQDM]*村庄规划成果（动态维护*）`` has a second ``*`` for the dynamic
    maintenance time (e.g. 2026年10月), per the online-submission manual.
    """
    if root_name:
        return root_name
    name = profile.root_template.replace("[XZQDM]", xzqdm) \
                               .replace("[XZQMC]", xzqmc)
    stars = name.count("*")
    if stars == 1:
        return name.replace("*", xzqmc, 1)
    if stars == 2:
        if not maintenance_time:
            _fail("UPDATE 档根目录模板 %r 含第二个 *（动态维护时间），"
                  "未提供 --root-name 时必须提供 --maintenance-time"
                  % profile.root_template)
        return name.replace("*", xzqmc, 1).replace("*", maintenance_time, 1)
    _fail("根目录模板 * 数量异常: %r" % profile.root_template)
