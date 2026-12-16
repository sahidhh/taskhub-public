"""Runner argv templates. Stdlib only.

`argv` is an array, never a shell string. Placeholders: {prompt_file} {plan_file} {model} {agent} {repo}.
A null value drops its element and the element before it when that one starts with `-`.
Values are wrapper-made paths or allowlisted names. Task text is never a value, so it never reaches argv.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import allow as allow_mod  # noqa: E402

PLACEHOLDERS = allow_mod.PLACEHOLDERS
_BRACE = re.compile(r"\{([^{}]*)\}")
NAME_RE = allow_mod.LISTED_RE  # agent and model names
PATH_KEYS = ("prompt_file", "plan_file", "repo")
NAME_KEYS = ("model", "agent")


class TemplateError(Exception):
    pass


def validate(argv):
    """Reject an unknown placeholder, an unmatched brace, or a non-list. Return the set of names used."""
    if not isinstance(argv, list) or not argv:
        raise TemplateError("argv must be a non-empty list")
    used = set()
    for i, element in enumerate(argv):
        if not isinstance(element, str) or element == "":
            raise TemplateError(f"argv[{i}] must be a non-empty string")
        if "{" in _BRACE.sub("", element) or "}" in _BRACE.sub("", element):
            raise TemplateError(f"argv[{i}] has an unmatched brace")
        for name in _BRACE.findall(element):
            if name not in PLACEHOLDERS:
                raise TemplateError(f"argv[{i}] has unknown placeholder {{{name}}}")
            used.add(name)
    if _BRACE.search(argv[0]):
        raise TemplateError("argv[0] (the program) must not hold a placeholder")
    return used


def _check_values(values):
    for key in values:
        if key not in PLACEHOLDERS:
            raise TemplateError(f"unknown value {key}")
    for key in NAME_KEYS:
        value = values.get(key)
        if value is not None and not (isinstance(value, str) and NAME_RE.match(value)):
            raise TemplateError(f"{key} is not an allowlisted name")
    for key in PATH_KEYS:
        value = values.get(key)
        if value is not None and (not isinstance(value, str) or not value or "\0" in value
                                  or "\n" in value or value.startswith("-")):
            raise TemplateError(f"{key} is not a clean path")


def build(argv, values):
    """Return the final argv list. A missing key counts as null."""
    validate(argv)
    _check_values(values)
    drop = set()
    for i, element in enumerate(argv):
        if any(values.get(name) is None for name in _BRACE.findall(element)):
            drop.add(i)
            if i > 0 and argv[i - 1].startswith("-"):
                drop.add(i - 1)
    out = []
    for i, element in enumerate(argv):
        if i in drop:
            continue
        out.append(_BRACE.sub(lambda m: values[m.group(1)], element))
    if not out:
        raise TemplateError("argv is empty after dropping null placeholders")
    return out
