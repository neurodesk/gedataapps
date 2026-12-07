#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight stdlib-only TOML parser for Python 3.6+ (GE SignaWorksSDK VM).

Supports tables `[a.b]`, array-of-tables `[[a.b]]`, single-line and multi-line
arrays, quoted strings with standard escapes, integers, floats, booleans, and
comments — everything used in `apps/*/app.toml`.
"""

import ast
import re


def _strip_comment(line):
    in_str = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\" and in_str == '"':
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "#":
            return line[:idx]
    return line


def _parse_value(raw):
    s = raw.strip()
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith('"') and s.endswith('"'):
        return ast.literal_eval(s)
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items = []
        buf = []
        in_str = None
        escaped = False
        depth = 0
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if in_str:
                buf.append(ch)
                if ch == "\\" and in_str == '"':
                    escaped = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
                buf.append(ch)
            elif ch == "[":
                depth += 1
                buf.append(ch)
            elif ch == "]":
                depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                part = "".join(buf).strip()
                if part:
                    items.append(_parse_value(part))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_value(tail))
        return items
    if re.match(r"^[+-]?\d+$", s):
        return int(s)
    if re.match(r"^[+-]?\d+\.\d+(?:[eE][+-]?\d+)?$", s):
        return float(s)
    raise ValueError("Unsupported TOML value: {0!r}".format(raw))


def _bracket_balance(text):
    in_str = None
    escaped = False
    bal = 0
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\" and in_str == '"':
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "[":
            bal += 1
        elif ch == "]":
            bal -= 1
    return bal


def loads(text):
    """Parse a TOML string into nested dicts/lists."""
    root = {}
    current = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_comment(lines[i]).strip()
        i += 1
        if not line:
            continue

        if line.startswith("[[") and line.endswith("]]"):
            path = [p.strip() for p in line[2:-2].split(".")]
            target = root
            for part in path[:-1]:
                node = target.setdefault(part, {})
                if isinstance(node, list):
                    node = node[-1]
                target = node
            arr = target.setdefault(path[-1], [])
            if not isinstance(arr, list):
                raise ValueError("TOML key {0!r} is not an array-of-tables".format(path))
            item = {}
            arr.append(item)
            current = item
            continue

        if line.startswith("[") and line.endswith("]"):
            path = [p.strip() for p in line[1:-1].split(".")]
            target = root
            for part in path:
                node = target.setdefault(part, {})
                if isinstance(node, list):
                    node = node[-1]
                target = node
            current = target
            continue

        if "=" not in line:
            raise ValueError("Invalid TOML line: {0!r}".format(line))

        key, val_part = line.split("=", 1)
        key = key.strip()
        val_buf = val_part.strip()
        while _bracket_balance(val_buf) > 0 and i < len(lines):
            nxt = _strip_comment(lines[i]).strip()
            i += 1
            if nxt:
                val_buf += " " + nxt
        current[key] = _parse_value(val_buf)

    return root


def load_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        return loads(fh.read())
