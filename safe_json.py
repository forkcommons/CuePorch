"""Non-recursive JSON decoding, nesting checks and secret scrubbing."""

import json


MAX_DEPTH = 64


def within_depth(value, max_depth=MAX_DEPTH):
    if not isinstance(value, (dict, list)):
        return True
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            return False
        children = current.values() if isinstance(current, dict) else current
        for child in children:
            if isinstance(child, (dict, list)):
                if depth >= max_depth:
                    return False
                stack.append((child, depth + 1))
    return True


def loads(raw, default=None, max_depth=MAX_DEPTH):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return default
    return value if within_depth(value, max_depth) else default


def scrub(value, secret_keys=()):
    if isinstance(value, dict):
        root = {}
        stack = [(value, root)]
    elif isinstance(value, list):
        root = []
        stack = [(value, root)]
    else:
        return value
    while stack:
        source, target = stack.pop()
        if isinstance(source, dict):
            for key, item in source.items():
                if key in secret_keys:
                    continue
                if isinstance(item, dict):
                    child = {}
                    target[key] = child
                    stack.append((item, child))
                elif isinstance(item, list):
                    child = []
                    target[key] = child
                    stack.append((item, child))
                else:
                    target[key] = item
        else:
            for item in source:
                if isinstance(item, dict):
                    child = {}
                    target.append(child)
                    stack.append((item, child))
                elif isinstance(item, list):
                    child = []
                    target.append(child)
                    stack.append((item, child))
                else:
                    target.append(item)
    return root
