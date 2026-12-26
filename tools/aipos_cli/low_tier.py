"""AIPOS-F341: which changes are certainly harmless (single implementation; pure, no I/O).

A change is low risk only when it is recognised here: tests that are only added, wording, looks, documents. Nothing in this
module looks for bad patterns; whatever it does not recognise is not harmless. What counts as harmless is declared in
schema/verbs.schema.json verbs.lybra_risk_tier.change_tier.harmless. Caller: risk_tier.classify_change.
"""
from __future__ import annotations

import ast
import builtins
import html
import re
import sys
import unicodedata
import warnings
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any


class Unrecognised(ValueError):
    """The change holds something this module cannot confirm as harmless."""


def compile_rules(raw: dict[str, Any]) -> dict[str, Any]:
    """Declared allow-lists, ready to use (KeyError / TypeError / re.error = bad declaration)."""
    lists = ("test_imports", "test_builtins", "test_decorators", "display_tags", "graphic_tags", "wording_attributes", "style_functions",
             "style_at_rules")
    patterns = ("test_file", "display_attributes", "graphic_attributes", "script_text_position")
    return {**{k: frozenset(str(v).lower() if k.endswith(("tags", "attributes")) else str(v) for v in raw[k]) for k in lists},
            **{k: re.compile(raw[k]) for k in patterns},
            "test_namespaces": {str(k): frozenset(v) for k, v in raw["test_namespaces"].items()},
            "wording_lines": [re.compile(p) for p in raw["wording_lines"]], "max_file_chars": int(raw["max_file_chars"])}


def harmless(kind: str, path: str, before: str | None, after: str | None, hunks: list[tuple[list[str], list[str]]], rules: dict[str, Any],
             *, used_by_scripts: Callable[[Iterable[str]], bool]) -> bool:
    """True only when this file's change is recognised as harmless. `before` / `after` None = the file does not exist on that side."""
    if max(len(before or ""), len(after or "")) > rules["max_file_chars"]:
        return False
    if kind in ("wording", "page_script", "docs") and any(len(line) > _MAX_LINE for hunk in hunks for side in hunk for line in side):
        return False
    try:
        if kind == "tests":
            return after is not None and bool(rules["test_file"].search(path)) and _tests_only_added(before, after, rules)
        if kind == "docs":
            return _plain_document(hunks)
        if kind == "images":
            return True
        if kind == "styles":
            return _style_actions(before or "", rules) == _style_actions(after or "", rules)
        if kind == "graphics":
            return _markup(before or "", rules, graphic=True) == _markup(after or "", rules, graphic=True)
        if kind == "wording":
            return _wording_lines(hunks, rules)
        if kind == "page_markup":
            return _same_page(before or "", after or "", rules, used_by_scripts)
        if kind == "page_script":
            return _script_wording(hunks, rules)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # not readable = not recognised (the caller sends it to an audit)
        return False
    return False


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------

_MAX_LINE, _MAX_TEXT, _LOOK_BACK = 5000, 2000, 400  # longer than any sentence or statement: not read, so matching stays fast
_WORDING_SYMBOLS = frozenset(" \t\r\n,.!?:;'\"()-/%&+*#@")
_ADDRESS_RE = re.compile(r":\s*[A-Za-z/\\]\S*[(/]|\w:[A-Za-z/]|//|(^|\s)[./#?]\S|[\w-]\.[A-Za-z]{2,}|@\w")
_NOT_WORDS = frozenset(("true", "false", "yes", "no", "on", "off", "null", "none"))
_PLACEHOLDER_RE = re.compile(r"\{\{\s*\w+\s*\}\}|\$?\{\w*\}|%(?:\d+\$)?[-+0 #]*\d*(?:\.\d+)?[A-Za-z@]")
_ESCAPES = {r"\n": "\n", r"\t": "\t", r"\"": '"', r"\'": "'"}


def _is_wording(text: str) -> bool:
    """Only letters, digits and ordinary punctuation (no markup, no expression, no invisible control characters)."""
    return all(ch in _WORDING_SYMBOLS if ch.isascii() and not ch.isalnum() else unicodedata.category(ch)[0] in "LMNPSZ"
               for ch in html.unescape(text))


def _is_label(text: str) -> bool:
    """Wording that a reader sees and that cannot be an address, a switch or a number."""
    plain = html.unescape(text)
    return (len(text) <= _MAX_TEXT and _is_wording(text) and any(ch.isalpha() for ch in plain) and plain.strip().lower() not in _NOT_WORDS
            and not _ADDRESS_RE.search(plain))


def _wording_lines(hunks: list[tuple[list[str], list[str]]], rules: dict[str, Any]) -> bool:
    """Message files: every changed line is `key = wording`, no key disappears and placeholders stay the same."""
    sides: list[dict[str, list[list[str]]]] = [{}, {}]
    for hunk in hunks:
        for side, lines in zip(sides, hunk):
            for line in lines:
                match = next((m for p in rules["wording_lines"] if (m := p.match(line))), None)
                if match is None:
                    if line.strip():
                        return False
                    continue
                if "text" not in match.re.groupindex:  # the braces around a group of messages
                    side.setdefault(match["key"], []).append([])
                    continue
                text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), match["text"])
                text = re.sub(r"\\.", lambda m: _ESCAPES.get(m[0], m[0]), text)
                if not _is_label(_PLACEHOLDER_RE.sub("", text)):
                    return False
                side.setdefault(match["key"], []).append(sorted(_PLACEHOLDER_RE.findall(text)))
    old, new = sides
    return all(new.get(key, [])[:len(found)] == found for key, found in old.items())


_DOC_HTML_RE = re.compile(r"<script\b|<[A-Za-z][^<>]*(=|$)|\(\s*<?\s*(javascript|data|vbscript):", re.I)


def _plain_document(hunks: list[tuple[list[str], list[str]]]) -> bool:
    """Text only: no examples that run as tests (doctest), and added HTML tags carry no attributes."""
    return not any(line.lstrip().startswith(">>>") for hunk in hunks for side in hunk for line in side) and not any(
        _DOC_HTML_RE.search(re.sub(r"`[^`]*`", "", line)) for _removed, added in hunks for line in added)


_LITERAL_RE = re.compile(r"""(["'`])((?:\\.|(?!\1)[^\\])*)\1""")
_LITERAL_END_RE = re.compile(r"\s*([,;})+:]|$)")  # the text is used as it stands, not compared or processed


def _script_wording(hunks: list[tuple[list[str], list[str]]], rules: dict[str, Any]) -> bool:
    """Page scripts: line by line, only texts put on the page differ."""
    def code(line: str) -> str:
        return _LITERAL_RE.sub(lambda m: "~" if _LITERAL_END_RE.match(line, m.end()) and _is_label(m[2]) and rules["script_text_position"].search(
            line, max(0, m.start() - _LOOK_BACK), m.start()) else m[0], line)

    return all(len(removed) == len(added) and all(code(r) == code(a) for r, a in zip(removed, added)) for removed, added in hunks)


# ---------------------------------------------------------------------------
# Styles, markup, vector graphics: compare what is left after wording and looks are taken out
# ---------------------------------------------------------------------------

_STYLE_OPAQUE_RE = re.compile(r"\\|`|\$\{|#\{|\{\{|\[\[|\[\(|<%|<#|%\{")
_STYLE_ACTIVE_RE = re.compile(r"@([\w-]+)|(?<![\w-])([\w-]*)\(")
_LOCAL_REFERENCE_RE = re.compile(r"\(\s*[\"']?#[\w-]+[\"']?\s*\)")


def _style_actions(text: str, rules: dict[str, Any]) -> list[str]:
    """Everything in a style sheet that is more than looks: addresses, imports, templating, unknown functions."""
    if _STYLE_OPAQUE_RE.search(text):
        return [text]
    found, pos = [], 0
    while match := _STYLE_ACTIVE_RE.search(text, pos):
        rule, function = match.groups()
        pos = match.end()
        if (rule or "").lower() in rules["style_at_rules"] or (function is not None and function.lower() in rules["style_functions"]):
            continue
        if (function or "").lower() == "url":
            if local := _LOCAL_REFERENCE_RE.match(text, match.end() - 1):
                pos = local.end()
                continue
            end = re.compile(r"""(?:"[^"]*"|'[^']*'|[^"')])*\)""").match(text, pos)
        else:
            end = re.compile(r"[^;{}]*[;{}]").match(text, pos)
        found.append(text[match.start():end.end() if end else len(text)])
        pos = end.end() if end else len(text)
    return found


_TAG_RE = re.compile(r"<(/?)([A-Za-z][\w:.-]*)", re.A)
_ATTRIBUTE_RE = re.compile(r"""\s+([^\s"'<>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""", re.A)
_TAG_END_RE = re.compile(r"\s*(/?)>", re.A)
_KEPT_RE = re.compile(r"<!--.*?-->|<%.*?%>|<\?[^<>]*\?>|<![A-Za-z][^<>\[]*>|</?[#@][^<>\"']*>", re.S)
_XML_PROLOG_RE = re.compile(r"""<\?xml version=["']1\.[01]["'](?: encoding=["']utf-8["'])?(?: standalone=["'](?:yes|no)["'])?\s*\?>""", re.I)
_EXPRESSION_RE = re.compile(r"(\{\{.*?\}\}|\[\[.*?\]\]|\[\(.*?\)\]|[$#*@~]\{[^{}]*\})", re.S)
_ASSET_VERSION_RE = re.compile(r"""(\.(?:js|css|png|jpe?g|gif|svg|webp|ico))(?:\?(?:v|ver|version|t)=[\w.-]*$|\((?:v|ver|version)='[\w.-]*'\)(?=\}$))""")
_ASSET_ATTRIBUTES = frozenset(("src", "href", "th:src", "th:href"))
_VALUE_RE = re.compile(r"[\w\s.,%#-]*")
_TEXT_IS_DATA = frozenset(("option", "textarea"))


def _markup(text: str, rules: dict[str, Any], *, graphic: bool = False, classes: list[str] | None = None) -> list[Any]:
    """The page without wording and looks: every other tag, attribute, script, comment and expression, in order.
    Raises Unrecognised when the text is not plain well-formed markup."""
    looks = rules["graphic_tags" if graphic else "display_tags"]
    left: list[Any] = []
    pos, data = 0, False  # data: the text that follows is a submitted value, not wording
    while pos < len(text):
        if text[pos] != "<":
            end = text.find("<", pos)
            end = len(text) if end < 0 else end
            words = text[pos:end]
            if data or not _is_wording(words):
                if len(words) > _MAX_TEXT:
                    raise Unrecognised("long text that is not wording")
                left += [words] if data else [piece for piece in _EXPRESSION_RE.split(words) if not _is_wording(piece)]
            pos = end
            continue
        if kept := _KEPT_RE.match(text, pos):
            if not _XML_PROLOG_RE.fullmatch(kept[0]):
                left.append(kept[0])
            pos = kept.end()
            continue
        tag = _TAG_RE.match(text, pos)
        if tag is None:
            raise Unrecognised("not a tag")
        name, pos, attributes = tag[2].lower(), tag.end(), []
        while part := _ATTRIBUTE_RE.match(text, pos):
            pos = part.end()
            attribute, value = part[1].lower(), next((v for v in part.groups()[1:] if v is not None), None)
            if attribute == "class" and classes is not None and name in looks and _VALUE_RE.fullmatch(value or ""):
                classes += [*(value or "").split(), "|"]
            elif not _is_look(attribute, value or "", rules, graphic=graphic):
                attributes.append((attribute, _ASSET_VERSION_RE.sub(r"\1", value) if value and attribute in _ASSET_ATTRIBUTES else value))
        close = _TAG_END_RE.match(text, pos)
        if close is None:
            raise Unrecognised("not a well-formed tag")
        pos = close.end()
        if attributes or name not in looks:
            left.append((tag[1], name, attributes, close[1]))
            data = name in _TEXT_IS_DATA and not tag[1] and "value" not in dict(attributes)
        if name in ("script", "style") and not tag[1]:
            end = re.compile(rf"</{name}\s*>", re.I).search(text, pos)
            body = text[pos:end.start()] if end else ""
            if end is None or close[1] or "<!--" in body:
                raise Unrecognised("script or style without a plain end")
            left += [body] if name == "script" else _style_actions(body, rules)
            pos = end.start()
    return left


def _is_look(name: str, value: str, rules: dict[str, Any], *, graphic: bool) -> bool:
    if name in rules["wording_attributes"]:
        return not value or _is_label(value)
    if name == "style" or (graphic and rules["graphic_attributes"].fullmatch(name)):
        return "&" not in value and ":" not in (value if graphic and name != "style" else "") and not _style_actions(value, rules)
    if graphic and name.split(":")[0] == "xmlns":
        return value.startswith("http://www.w3.org/")
    return bool(rules["display_attributes"].fullmatch(name) and _VALUE_RE.fullmatch(value))


def _same_page(before: str, after: str, rules: dict[str, Any], used_by_scripts: Callable[[Iterable[str]], bool]) -> bool:
    sides: list[list[str]] = [[], []]
    left = [_markup(text, rules, classes=classes) for text, classes in zip((before, after), sides)]
    if left[0] != left[1]:
        return False
    old, new = sides
    if old == new:
        return True
    start = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
    while len(old) > start and len(new) > start and old[-1] == new[-1]:
        old.pop(), new.pop()
    changed = {name for name in (*old[start:], *new[start:]) if name != "|"}  # a class that a script looks up is behaviour
    inline = " ".join(piece for piece in left[1] if isinstance(piece, str))
    return not any(name in inline for name in changed) and not (changed and used_by_scripts(sorted(changed)))


# ---------------------------------------------------------------------------
# Tests that are only added (Python, read as a syntax tree; tests in other languages are not recognised)
# ---------------------------------------------------------------------------

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_READING = frozenset(("get", "items", "keys", "values", "copy", "count", "index", "union", "intersection", "difference", "symmetric_difference",
                      "issubset", "issuperset", "isdisjoint"))
_CHANGING = frozenset(name for kind in (list, dict, set) for name in dir(kind) if not name.startswith("_")) - _READING
_FRESH_CALLS = frozenset(("list", "dict", "set", "sorted"))
_BUILTINS = frozenset(dir(builtins))
_PRIVATE_OK = frozenset(("__init__", "__name__", "__file__"))


def _tests_only_added(before: str | None, after: str, rules: dict[str, Any]) -> bool:
    """Existing statements are all still there, unchanged and in order; what was added is self-contained tests."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        new = ast.parse(after.encode("utf-8"))  # bytes: an encoding comment is honoured, as it is when the test runs
        old = ast.parse(before.encode("utf-8")) if before is not None else None
    if old is None:
        added = [n for n in new.body if not _is_docstring(n)]
        return all(_is_declaration(n, rules, top=True) for n in added) and _self_contained(added, rules)
    known = _names(old)
    if "*" in known:  # names from a star import are not visible here, so an added test could replace one
        return False
    added = _added_statements(old.body, new.body, known)
    return added is not None and _self_contained(added, rules, known)


def _is_docstring(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)


def _top_module(module: str) -> str:
    return re.match(r"\w*", module)[0]


def _bound_name(alias: ast.alias) -> str:
    """The name an import makes available ("*" = unknown names)."""
    return alias.asname or _top_module(alias.name) or alias.name


def _names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        out |= {str(getattr(node, key)) for key in ("id", "name", "attr", "arg") if isinstance(getattr(node, key, None), str)}
        if isinstance(node, ast.alias):
            out |= {_bound_name(node)}
    return out


def _header(node: ast.ClassDef) -> str:
    return ast.dump(ast.ClassDef(name=node.name, bases=node.bases, keywords=node.keywords, body=[], decorator_list=node.decorator_list))


def _added_statements(old: list[ast.stmt], new: list[ast.stmt], known: set[str], *, in_class: ast.ClassDef | None = None) -> list[ast.stmt] | None:
    """Statements of `new` that `old` does not have; None = something existing changed, moved, or could be replaced by an added name."""
    added: list[ast.stmt] = []
    index = 0
    for node in new:
        current = old[index] if index < len(old) else None
        if current is not None and ast.dump(node) == ast.dump(current):
            index += 1
            continue
        if isinstance(node, ast.ClassDef) and isinstance(current, ast.ClassDef) and _header(node) == _header(current):
            inner = _added_statements(current.body, node.body, known, in_class=node)
            if inner is None:
                return None
            added += inner
            index += 1
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)) and in_class is None:
            names = {_bound_name(a) for a in node.names}
            if getattr(node, "module", "") == "__future__":  # changes how the existing code is read
                return None
        elif isinstance(node, _FUNCTIONS) and (node.name.startswith("test") or (in_class is None and re.match(r"_[a-z]", node.name))) and all(
                _decorator(d) == "pytest.mark.parametrize" for d in node.decorator_list):
            names = {node.name}
            if in_class is not None and not all(_plain_base(base) for base in in_class.bases):
                return None  # the added name may replace an inherited test
        elif isinstance(node, ast.ClassDef) and in_class is None and "Test" in node.name:
            names = {node.name}
        else:
            return None
        if names & known or names & _BUILTINS:
            return None
        known |= names
        added.append(node)
    return added if index == len(old) else None


def _plain_base(node: ast.expr) -> bool:
    return ast.unparse(node) in ("object", "TestCase", "unittest.TestCase", "unittest.IsolatedAsyncioTestCase")


def _reserved(name: str) -> bool:
    """Names the test runner gives a meaning beyond this test (hooks, plugins, markers)."""
    return name.startswith("pytest") or (name.startswith("__") and name not in _PRIVATE_OK)


def _is_declaration(node: ast.stmt, rules: dict[str, Any], *, top: bool = False) -> bool:
    """Statements that run on import (a new file, a class body): only imports, definitions and values made without calling project code."""
    if top and isinstance(node, ast.If):  # only when the file itself is started as a program
        return ast.unparse(node.test) == "__name__ == '__main__'" and not node.orelse
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        calls = [n.func for n in ast.walk(node) if isinstance(n, ast.Call)]
        return all(isinstance(t, ast.Name) for t in targets) and all(isinstance(f, ast.Name) and f.id in rules["test_builtins"] for f in calls)
    return _is_docstring(node) or isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass, *_FUNCTIONS, ast.ClassDef))


def _self_contained(added: list[ast.stmt], rules: dict[str, Any], known: Iterable[str] = ()) -> bool:
    """No statement in the added tests can reach outside them: only recognised imports, builtins and runner features,
    and only values created here are changed."""
    nodes = [n for stmt in added for n in ast.walk(stmt)]
    classes = {n.name for n in nodes if isinstance(n, ast.ClassDef)}
    loaded = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    methods = [m for body in (*(n.body for n in nodes if isinstance(n, ast.ClassDef)), added) for m in body
               if isinstance(m, _FUNCTIONS) and m.name not in loaded and _takes_self(m)]
    own = {id(n) for m in methods for n in (m.args.args[0], *(x for stmt in m.body for x in ast.walk(stmt) if not isinstance(x, ast.arg)))}
    fresh = _fresh_names(nodes) - set(known)  # a name the file already had may be the shared one
    qualified = {id(n.value) for n in nodes if isinstance(n, ast.Attribute)}
    return all(_reviewed(n, rules, own=own, fresh=fresh, classes=classes, qualified=qualified) for n in nodes)


def _takes_self(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A method that only its own object can call as `self`."""
    args = node.args.args
    return bool(args) and args[0].arg == "self" and not node.args.posonlyargs and len(node.args.defaults) < len(args) and all(
        _decorator(d) in ("pytest.fixture", "pytest.mark.parametrize") for d in node.decorator_list)


def _fresh_names(nodes: list[ast.AST]) -> set[str]:
    """Names that only ever hold a list / dict / set created in the added code."""
    def is_fresh(value: ast.expr | None) -> bool:
        return isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)) or (
            isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in _FRESH_CALLS)

    made = Counter(t.id for n in nodes if isinstance(n, (ast.Assign, ast.AnnAssign)) and is_fresh(n.value)
                   for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name))
    bound = Counter(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    bound.update(n.arg for n in nodes if isinstance(n, ast.arg))
    bound.update(n.name for n in nodes if isinstance(n, (*_FUNCTIONS, ast.ClassDef)))
    bound.update(n.name for n in nodes if isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name)
    bound.update(_bound_name(n) for n in nodes if isinstance(n, ast.alias))
    return {name for name, count in made.items() if bound[name] == count}


def _reviewed(node: ast.AST, rules: dict[str, Any], *, own: set[int], fresh: set[str], classes: set[str], qualified: set[int]) -> bool:
    spaces = rules["test_namespaces"]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return False
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return _import_ok(node, rules)
    if isinstance(node, _FUNCTIONS):
        return not _reserved(node.name) and all(_decorator(d) in rules["test_decorators"] for d in node.decorator_list)
    if isinstance(node, ast.ClassDef):
        return not node.keywords and not node.decorator_list and not _reserved(node.name) and all(_is_declaration(n, rules) for n in node.body)
    if isinstance(node, ast.arg):
        return id(node) in own if node.arg == "self" else node.arg == "request" or not (_reserved(node.arg) or node.arg in spaces)
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return not node.name or (node.name != "self" and node.name not in spaces and not _reserved(node.name))
    if isinstance(node, ast.MatchMapping):
        return node.rest is None
    if isinstance(node, ast.AugAssign):  # `x += [...]` changes the object x stands for, wherever it came from
        return not isinstance(node.target, ast.Name) or node.target.id in fresh or isinstance(node.value, ast.Constant)
    if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
        return isinstance(node.value, ast.Name) and node.value.id in fresh
    if isinstance(node, ast.Attribute):
        root = ast.unparse(node.value) if isinstance(node.value, (ast.Name, ast.Attribute)) else ""
        if not isinstance(node.ctx, ast.Load):
            return root == "self" and id(node) in own and not _reserved(node.attr)
        if (root in spaces and node.attr not in spaces[root]) or (f"{root}.{node.attr}" in spaces and id(node) not in qualified):
            return False
        return not _reserved(node.attr) and root not in classes and (node.attr not in _CHANGING or root in fresh)
    if isinstance(node, ast.Name):
        if isinstance(node.ctx, ast.Store):
            return node.id != "self" and node.id not in spaces and not _reserved(node.id)
        if node.id in spaces:
            return id(node) in qualified
        return node.id not in _BUILTINS or node.id in rules["test_builtins"] or node.id in _PRIVATE_OK or _is_error_type(node.id)
    return True


def _is_error_type(name: str) -> bool:
    value = getattr(builtins, name)
    return isinstance(value, type) and issubclass(value, Exception)


def _decorator(node: ast.expr) -> str:
    return ast.unparse(node.func if isinstance(node, ast.Call) else node)


def _import_ok(node: ast.Import | ast.ImportFrom, rules: dict[str, Any]) -> bool:
    """The project's own and third-party modules, the runner under its own name, and the standard modules declared as harmless."""
    allowed, spaces = rules["test_imports"], rules["test_namespaces"]
    for alias in node.names:
        module = alias.name if isinstance(node, ast.Import) else str(node.module or "")
        top, bound = _top_module(module), _bound_name(alias)
        if alias.name == "*" or bound == "self" or (_reserved(bound) and bound not in spaces) or (top.startswith("_") and top != "__future__"):
            return False
        if isinstance(node, ast.ImportFrom) and node.level:
            if bound in spaces:
                return False
            continue
        if top in spaces:
            if module != top or alias.asname or (isinstance(node, ast.ImportFrom) and (alias.name not in spaces[top] or f"{top}.{alias.name}" in spaces)):
                return False
        elif top in sys.stdlib_module_names and module not in allowed and f"{module}.{alias.name}" not in allowed:
            return False
        elif bound in spaces:
            return False
    return True
