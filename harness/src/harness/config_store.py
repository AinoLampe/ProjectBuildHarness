"""Read and change `harness.config.yaml` without losing comments or manual
edits (PBH-21).

Only the text of the edited keys is rewritten: PyYAML, the parser `load_config`
uses, says where each value stands, and everything else stays byte for byte.
Before anything is written, the new text is parsed again and must hold exactly
the old data plus the changes, and it must be a config the harness accepts.
"""

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from harness.config import ConfigIssue, parse_config_yaml, validate_config
from harness.core.errors import ConfigError
from harness.file_store import (
    EditConflict,
    diff_text,
    fingerprint,
    read_bytes,
    write_unchanged_since,
)

_BOM = "\ufeff"


@dataclass(frozen=True)
class Change:
    """Set the field at `path` to `value`, or remove it (`unset`)."""

    path: tuple[str, ...]
    value: object = None
    unset: bool = False


class InvalidChanges(ConfigError):  # noqa: N818 -- reads as what happened
    """The changes would make a config the harness does not accept."""

    def __init__(self, issues: list[ConfigIssue]) -> None:
        super().__init__("; ".join(f"{i.field}: {i.message}" for i in issues))
        self.issues = issues


@dataclass(frozen=True)
class ConfigDocument:
    """The config file as loaded. `values` holds what the file sets,
    `effective` adds the defaults and is `None` while there are `issues`.
    `yaml_error` says why a file cannot be read at all; it is never written."""

    exists: bool
    fingerprint: str | None
    values: dict[str, object]
    effective: dict[str, object] | None
    issues: list[ConfigIssue]
    yaml_error: str | None = None


@dataclass(frozen=True)
class Preview:
    diff: str
    issues: list[ConfigIssue]
    text: str


def load(path: Path) -> ConfigDocument:
    content = read_bytes(path)
    if content is None:
        return ConfigDocument(False, None, {}, None, [])
    print_ = fingerprint(content)
    try:
        data = parse_config_yaml(_decode(content, path), path)
    except ConfigError as exc:
        return ConfigDocument(True, print_, {}, None, [], str(exc))
    config, issues = validate_config(data, path.parent)
    values = _mapping(data) or {}
    effective = None
    if config is not None:
        effective = config.model_dump(mode="json")
        # shown as the file has it, not resolved against the config's folder
        written = values.get("prompts")
        if isinstance(written, dict):
            effective["prompts"] |= cast("dict[str, object]", written)
        effective["sandbox"]["agent_env_passthrough"] = config.agent_env_passthrough
    return ConfigDocument(True, print_, values, effective, issues)


def preview(path: Path, changes: Sequence[Change]) -> Preview:
    """The difference the changes would make, and whether the result is valid.
    Writes nothing."""
    content = read_bytes(path)
    old = "" if content is None else _decode(content, path)
    new = _apply(old, changes, path) if content is not None else _new_file(changes)
    _, issues = validate_config(parse_config_yaml(new, path), path.parent)
    return Preview(diff_text(path.name, old, new), issues, new)


def values_after(path: Path, changes: Sequence[Change]) -> dict[str, object]:
    """What the file would set after the changes; `ConfigError` for broken YAML."""
    if not changes and not path.exists():
        return {}
    return _mapping(parse_config_yaml(preview(path, changes).text, path)) or {}


def save(path: Path, changes: Sequence[Change], expected: str | None) -> str:
    """Apply the changes to the file that was loaded with the fingerprint
    `expected` and return the new one. Raises `EditConflict`, `InvalidChanges`
    or `ConfigError` (broken YAML), and then writes nothing."""
    # first: an outside change may have made the file invalid, and is still a conflict
    before = read_bytes(path)
    if fingerprint(before) != expected:
        raise EditConflict(f"{path} was changed on disk since it was loaded; nothing was written")
    result = preview(path, changes)
    if result.issues:
        raise InvalidChanges(result.issues)
    content = result.text.encode("utf-8")
    old = read_bytes(path)
    if old is not None and old.startswith(_BOM.encode()):
        content = _BOM.encode() + content
    if old != content:
        write_unchanged_since(path, content, expected)
    elif fingerprint(old) != expected:
        write_unchanged_since(path, content, expected)  # raises the conflict
    return cast("str", fingerprint(content))


def _decode(content: bytes, path: Path) -> str:
    try:
        return content.decode("utf-8").removeprefix(_BOM)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc


def _jsonable(value: object) -> object:
    """A copy without shared (aliased) objects, holding only JSON types."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in cast("dict[object, object]", value).items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in cast("list[object]", value)]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)  # JSON has no infinity, and NaN equals nothing
    return value if value is None or isinstance(value, str | int | float | bool) else str(value)


def _mapping(data: object) -> dict[str, object] | None:
    """`_jsonable` of a mapping; `None` for anything else."""
    if not isinstance(data, dict):
        return None
    items = cast("dict[object, object]", data).items()
    return {str(key): _jsonable(value) for key, value in items}


def _with_replaced_alias(data: object, changes: Sequence[Change]) -> list[Change]:
    """Changing the review rounds replaces the deprecated `retry_budget`."""
    result = list(changes)
    implementation = (
        cast("dict[str, object]", data).get("implementation") if isinstance(data, dict) else None
    )
    changes_rounds = any(c.path == ("implementation", "max_review_rounds") for c in changes)
    if changes_rounds and isinstance(implementation, dict) and "retry_budget" in implementation:
        result.append(Change(("implementation", "retry_budget"), unset=True))
    return result


# --- what the changes mean for the data ------------------------------------


def _apply_to_data(data: dict[str, object], change: Change) -> None:
    node = data
    trail: list[tuple[dict[str, object], str]] = []
    for key in change.path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            if change.unset:
                return
            child = node[key] = {}
        trail.append((node, key))
        node = cast("dict[str, object]", child)
    last = change.path[-1]
    if not change.unset:
        node[last] = _jsonable(change.value)
    elif node.pop(last, _MISSING) is not _MISSING:
        # a section emptied by removing keys goes with them
        while trail and not node:
            node, key = trail.pop()
            del node[key]


_MISSING = object()


def _new_file(changes: Sequence[Change]) -> str:
    data: dict[str, object] = {}
    for change in changes:
        _apply_to_data(data, change)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000)


# --- what the changes mean for the text ------------------------------------


def _apply(text: str, changes: Sequence[Change], path: Path) -> str:
    data = parse_config_yaml(text, path)
    expected = {} if data is None else _mapping(data)
    if expected is None:
        raise ConfigError(f"{path} must contain settings such as `project:` and `models:`")
    by_hand = (
        f"{path} cannot be changed here without affecting other settings (for example "
        "because of YAML anchors) — edit it by hand"
    )
    result = text
    for given in _with_replaced_alias(data, changes):
        if not given.path:
            raise ConfigError("a change needs the path of a field")
        by_key = _by_key(expected, given)
        _apply_to_data(expected, given)
        edited = result
        for change in by_key:
            edited = _edit(edited, change)
        if by_key != [given] and not _reads_as(edited, expected, path):
            # e.g. a part shared through an anchor: replace the value as a whole
            edited = _edit(result, given)
        result = edited
    if not _reads_as(result, expected, path):
        raise ConfigError(by_hand)
    return result


def _reads_as(text: str, expected: dict[str, object], path: Path) -> bool:
    try:
        written = _jsonable(parse_config_yaml(text, path))
    except ConfigError:  # e.g. an anchor that was replaced is still used
        return False
    return written == (expected or None) or (expected == {} and written == {})


def _by_key(data: dict[str, object], change: Change) -> list[Change]:
    """A mapping that replaces a mapping is written key by key, so that the
    comments inside it stay."""
    old: object = data
    for key in change.path:
        old = (_mapping(old) or {}).get(key)
    before, new = _mapping(old), change.value
    if change.unset or before is None or not (isinstance(new, dict) and new):
        return [change]
    after = _mapping(cast("object", new)) or {}
    result: list[Change] = []
    for key, value in after.items():
        if key not in before or before[key] != value:
            result += _by_key(data, Change((*change.path, key), value))
    result += [Change((*change.path, key), unset=True) for key in before if key not in after]
    return result


_Pair = tuple[yaml.Node, yaml.Node]


def _pairs(node: yaml.MappingNode) -> list[_Pair]:
    return cast("list[_Pair]", node.value)


def _find(node: yaml.MappingNode, key: str) -> _Pair | None:
    found = None
    for pair in _pairs(node):
        if isinstance(pair[0], yaml.ScalarNode) and str(pair[0].value) == key:
            found = pair  # as when loading, the last one counts
    return found


def _is_empty(node: yaml.Node) -> bool:
    """A value written as nothing at all, as in `budget:`."""
    return isinstance(node, yaml.ScalarNode) and node.start_mark.index == node.end_mark.index


def _end(text: str, pair: _Pair) -> int:
    """Where the text of a `key: value` entry stops: a block collection's own
    end mark lies beyond the comments that follow it."""
    key, value = pair
    if _is_empty(value):
        return text.index(":", key.end_mark.index) + 1
    return _node_end(text, value)


def _node_end(text: str, node: yaml.Node) -> int:
    if isinstance(node, yaml.ScalarNode):
        if _is_empty(node):
            return node.start_mark.index
        return len(text[: node.end_mark.index].rstrip())
    collection = cast("yaml.CollectionNode", node)
    items = cast("list[object]", collection.value)
    if collection.flow_style or not items:
        return node.end_mark.index
    if isinstance(node, yaml.MappingNode):
        return _end(text, _pairs(node)[-1])
    return _node_end(text, cast("yaml.Node", items[-1]))


def _line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def _after_line(text: str, index: int) -> int:
    newline = text.find("\n", index)
    return len(text) if newline < 0 else newline + 1


def _render(value: object) -> str:
    """`value` as one-line YAML that the harness reads back unchanged."""
    dumped = yaml.safe_dump(value, default_flow_style=True, allow_unicode=True, width=10**9)
    return dumped.removesuffix("\n").removesuffix("\n...")


def _block(path: tuple[str, ...], value: object, indent: int, newline: str) -> str:
    """`path: value` as block lines, the value itself on one line."""
    lines = [f"{' ' * (indent + 2 * i)}{_render(key)}:" for i, key in enumerate(path)]
    lines[-1] += f" {_render(value)}"
    return "".join(line + newline for line in lines)


def _nested(path: tuple[str, ...], value: object) -> object:
    result: object = value
    for key in reversed(path):
        result = {key: result}
    return result


def _edit(text: str, change: Change) -> str:
    root = cast("object", yaml.compose(text, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(root, yaml.MappingNode):
        if change.unset:
            return text
        return text + _new_file([change])
    node: yaml.MappingNode = root
    chain: list[tuple[yaml.MappingNode, _Pair]] = []
    for depth, key in enumerate(change.path):
        pair = _find(node, key)
        last = depth == len(change.path) - 1
        if pair is None:
            if change.unset:
                return text
            return _insert(text, node, change.path[depth:], change.value, root=node is root)
        chain.append((node, pair))
        if last:
            break
        value = pair[1]
        if not isinstance(value, yaml.MappingNode):
            if change.unset:
                return text
            rest = _nested(change.path[depth + 1 :], change.value)
            return _replace(text, node, pair, rest)
        node = value
    if not change.unset:
        return _replace(text, chain[-1][0], chain[-1][1], change.value)
    # remove the outermost section this would leave empty
    while len(chain) > 1 and len(_pairs(chain[-1][0])) == 1:
        chain.pop()
    return _delete(text, *chain[-1])


def _replace(text: str, parent: yaml.MappingNode, pair: _Pair, value: object) -> str:
    key, old = pair
    newline = "\r\n" if "\r\n" in text else "\n"
    colon = text.index(":", key.end_mark.index) + 1
    if _is_empty(old):
        if isinstance(value, dict) and not parent.flow_style:
            indent = key.start_mark.column + 2
            entries = cast("dict[str, object]", value).items()
            lines = "".join(_block((k,), v, indent, newline) for k, v in entries)
            at = _after_line(text, colon)
            head = text[:at] if text[:at].endswith("\n") else text[:at] + newline
            return head + lines + text[at:]
        return f"{text[:colon]} {_render(cast('object', value))}{text[colon:]}"
    start, end = old.start_mark.index, _node_end(text, old)
    if (
        isinstance(old, yaml.CollectionNode)
        and old.flow_style
        and re.search(r"(^|\s)#", text[start:end])
    ):
        raise ConfigError(
            "a setting written over several lines with comments cannot be changed here "
            "without losing them — edit it by hand"
        )
    if (items := _by_item(text, old, value, colon, newline)) is not None:
        return items
    if old.start_mark.line != key.start_mark.line:
        # the value stands below its key: keep the key's line with its comment
        line_end = _after_line(text, colon)
        rest = text[colon:line_end].rstrip("\r\n")
        after = _after_line(text, end - 1)
        tail = _comment_lines(text[line_end:after]) + text[after:]
        return f"{text[:colon]} {_render(value)}{rest}{newline}{tail}"
    return text[:start] + _render(value) + text[end:]


def _comment_lines(text: str) -> str:
    return "".join(line for line in text.splitlines(True) if line.lstrip().startswith("#"))


def _by_item(text: str, old: yaml.Node, value: object, colon: int, newline: str) -> str | None:
    """A block list rewritten item by item: kept items keep their lines and
    comments. `None` if this is not a block list of plain items."""
    if not isinstance(old, yaml.SequenceNode) or old.flow_style or not isinstance(value, list):
        return None
    nodes = cast("list[yaml.Node]", old.value)
    values = cast("list[object]", value)
    if not values or not all(
        isinstance(node, yaml.ScalarNode)
        and text[_line_start(text, node.start_mark.index) : node.start_mark.index].strip() == "-"
        for node in nodes
    ):
        return None
    first = _line_start(text, nodes[0].start_mark.index)
    start, segments = first, list[tuple[str, str]]()
    for node in nodes:
        end = _after_line(text, _node_end(text, node) - 1)
        segment = text[start:end]
        segments.append((str(node.value), segment if segment.endswith("\n") else segment + newline))
        start = end
    dash = text[first : text.index("-", first)]
    lines = ""
    for item in values:
        found = next((i for i, (name, _) in enumerate(segments) if name == item), None)
        lines += f"{dash}- {_render(item)}{newline}" if found is None else segments.pop(found)[1]
    removed = "".join(_comment_lines(segment) for _, segment in segments)
    return text[:first] + lines + removed + text[start:]


def _insert(
    text: str,
    node: yaml.MappingNode,
    path: tuple[str, ...],
    value: object,
    *,
    root: bool,
) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    pairs = _pairs(node)
    if node.flow_style:
        entry = f"{_render(path[0])}: {_render(_nested(path[1:], value))}"
        if not pairs:
            closing = node.end_mark.index - 1
            return text[:closing] + entry + text[closing:]
        at = _end(text, pairs[-1])
        return f"{text[:at]}, {entry}{text[at:]}"
    if root:
        head = text if text.endswith("\n") else text + newline
        gap = "" if head.endswith(newline * 2) else newline
        return head + gap + _block(path, value, 0, newline)
    at = _after_line(text, _end(text, pairs[-1]) - 1)
    head = text[:at] if text[:at].endswith("\n") else text[:at] + newline
    return head + _block(path, value, pairs[0][0].start_mark.column, newline) + text[at:]


def _delete(text: str, parent: yaml.MappingNode, pair: _Pair) -> str:
    start, end = pair[0].start_mark.index, _end(text, pair)
    if parent.flow_style:
        after = end
        while after < len(text) and text[after] in " \t":
            after += 1
        if after < len(text) and text[after] == ",":
            after += 1
            while after < len(text) and text[after] in " \t":
                after += 1
            return text[:start] + text[after:]
        before = len(text[:start].rstrip())
        if text[:before].endswith(","):
            before -= 1
        return text[:before] + text[end:]
    first, after = _line_start(text, start), _after_line(text, end - 1)
    return text[:first] + _comment_lines(text[first:after]) + text[after:]
