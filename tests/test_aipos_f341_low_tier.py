"""AIPOS-F341 — 低档只放行认得出的无害改动: 只新增的用例、文案与展示、文档; 其余(含没见过的写法)一律至少中档。

每个用例在 tmp 仓里真提交一次, 由产品唯一判档口 risk_tier.classify_change 判; 不连主机, 不碰真实项目。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f336_risk_tiers as f336  # noqa: E402
from test_aipos_f336_risk_tiers import HIGH, LOW, LOW_CHANGE, MID, TASK, _tier, loop, rig  # noqa: E402,F401  — 夹具复用
from test_aipos_f78_engine_agnostic import _git, _init_product_repo, _write  # noqa: E402
from tools.aipos_cli import low_tier, risk_tier as rt  # noqa: E402

TEST = "import app\nfrom app import f\n\nCACHE = app.CACHE\n\n\ndef test_a():\n    assert f() == 1\n\n\nclass TestB:\n    def test_b(self):\n        assert f() == 2\n"
PAGE = """<!DOCTYPE html>
<html><head><title>Meters</title>
<style>
.note{color:red}
</style></head><body>
<h1 th:text="${title}">Meter list</h1>
<p class="note">Old hint</p>
<a href="/meters" title="Open list">All meters</a>
<form action="/save" method="post"><input name="n" placeholder="Name" value="x"><select><option>In use</option><option value="0">Off</option></select>
<button type="submit" class="btn">Save</button></form>
<p>Total [[${total}]] meters</p>
<script src="/app.js?v=1"></script>
<script>
if (state) { document.title = 'Old title'; }
</script>
</body></html>
"""
SCRIPT = """const TYPES = {meter: {label: 'Old meter', caps: ['read']}};
function show(x) {
  title.textContent = x ? 'Old hint text' : 'No data';
  if (x.state === 'in use') { box.className = 'js-open'; }
  need(x, 'Old hint text');
  location.href = '/old page';
  return x + 1;
}
"""
STYLE = ".a { color: red; background: url(/a.png); }\n"
MESSAGES = '{\n  "title": "Old title",\n  "count": "Total {n} meters",\n  "help_url": "https://example.com/help",\n  "enabled": true\n}\n'
PROPERTIES = "title=Old title\nurl=/old/page\nflag=false\n"
STRINGS = '<resources>\n    <string name="app">Old name</string>\n</resources>\n'
LAYOUT = '<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android">\n  <Button android:text="Old" android:onClick="go"/>\n</LinearLayout>\n'
ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><path d="M0 0L8 8" fill="#fff"/></svg>\n'
BASE = {"tests/test_a.py": TEST, "tests/conftest.py": "import pytest\n", "tests/helpers.py": "LIMIT = 1\n", "tests/data/case.json": "{}\n",
        "web/page.html": PAGE, "web/view.js": SCRIPT, "web/site.css": STYLE, "web/icon.svg": ICON, "locales/en.json": MESSAGES,
        "i18n/a.properties": PROPERTIES, "app/res/values/strings.xml": STRINGS, "app/res/layout/main.xml": LAYOUT, "docs/a.md": "# A\n\n>>> f()\n1\n",
        "README.md": "# App\n"}


@pytest.fixture
def repo(tmp_path):
    path = _init_product_repo(tmp_path / "app")
    for rel, text in BASE.items():
        _write(path / rel, text)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "base")
    return path


def _with(old: str, new: str, text: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


def _new(body: str) -> dict[str, str]:
    """One new test file."""
    return {"tests/test_new.py": body}


def _page(old: str, new: str) -> dict[str, str]:
    return {"web/page.html": _with(old, new, PAGE)}


def _script(old: str, new: str) -> dict[str, str]:
    return {"web/view.js": _with(old, new, SCRIPT)}


def _test(old: str, new: str) -> dict[str, str]:
    return {"tests/test_a.py": _with(old, new, TEST)}


HARMLESS = {
    "new-test-file": _new('"""New cases."""\nimport json\n\nimport pytest\n\nfrom app import f\n\nCASES = [(1, 2), (2, 3)]\n\n\n@pytest.fixture\ndef box():\n'
                          "    return {}\n\n\n@pytest.mark.parametrize('n, want', CASES)\ndef test_new(n, want, box, tmp_path, monkeypatch):\n"
                          "    monkeypatch.setenv('MODE', 'x')\n    seen = []\n    seen.append(f(n))\n    row = {}\n    row['n'] = n\n    (tmp_path / 'a').write_text('x')\n"
                          "    assert seen == [want] and json.dumps(row)\n    with pytest.raises(ValueError):\n        f(None)\n"),
    "new-unittest-file": _new("import unittest\n\nfrom app import f\n\n\nclass NewTest(unittest.TestCase):\n    def setUp(self):\n        self.want = 3\n\n"
                              "    def test_new(self):\n        self.assertEqual(f(), self.want)\n\n\nif __name__ == '__main__':\n    unittest.main()\n"),
    "case-appended": {"tests/test_a.py": TEST + "\n\ndef test_c():\n    assert f() == 3\n"},
    "case-inserted-with-import-and-helper": {"tests/test_a.py": "import json\n" + _with("class TestB:", "def _make(n):\n    return [n]\n\n\ndef test_c():\n"
                                                                                     "    assert json.dumps(_make(1))\n\n\nclass TestB:", TEST)},
    "case-added-to-class": {"tests/test_a.py": TEST + "\n    def test_c(self):\n        assert f() == 3\n"},
    "comment-in-test": _test("    assert f() == 1", "    # the first value\n    assert f() == 1"),
    "page-wording": _page("Old hint", "New hint (optional)"),
    "page-wording-chinese": _page("All meters", "全部电表（共 3 台）"),
    "page-wording-beside-expression": _page("Total [[", "Sum of ["  "["),
    "page-hint-and-title": _page('placeholder="Name"', 'placeholder="Your name"'),
    "page-new-paragraph": _page("</h1>", '</h1><p class="lead"><strong>New</strong> text</p>'),
    "page-style": _page("color:red", "color:blue;display:none!important"),
    "page-asset-version": _page("?v=1", "?v=2"),
    "script-label": _script("label: 'Old meter'", "label: 'New meter'"),
    "script-visible-text": _script("x ? 'Old hint text' : 'No data'", "x ? 'New hint text' : '没有数据'"),
    "style": {"web/site.css": STYLE + "@media (max-width: 600px) { .a { color: rgba(0, 0, 0, .5); width: calc(100% - 8px); } }\n"},
    "icon": {"web/icon.svg": _with("M0 0L8 8", "M1 1L7 7", ICON), "web/new.svg": '<?xml version="1.0" encoding="UTF-8"?>\n' + ICON},
    "image": {"web/logo.png": "not really an image\n"},
    "messages": {"locales/en.json": _with("Old title", "New title", _with('"Total {n} meters",', '"{n} meters in total",\n  "extra": "One more",', MESSAGES)),
                 "i18n/a.properties": _with("Old title", "\\u65b0\\u6807\\u9898", PROPERTIES), "app/res/values/strings.xml": _with("Old name", "新名称", STRINGS)},
    "messages-new-language": {"locales/fr.json": '{\n  "menu": {\n    "title": "Titre",\n    "count": "{n} compteurs"\n  }\n}\n', "locales/de.json": '{"title": "Titel"}\n'},
    "layout-wording": {"app/res/layout/main.xml": _with('"Old"', '"New"', LAYOUT)},
    "documents": {"README.md": "# App\n\nSee [guide](https://example.com), run `sudo systemctl restart app`.\n", "docs/b.md": "Run `<img src=x>` for <id>, a < b.<br>\n", "CHANGELOG": "1\n"},
}


@pytest.mark.parametrize("name", HARMLESS)
def test_harmless_changes_are_low(repo, name):
    found = _tier(repo, HARMLESS[name])
    assert found["tier"] == LOW, found


CASE = "\n\ndef test_c():\n    assert f() == 3\n"
TESTS_NOT_LOW = {
    # 审计复现的三种
    "conftest-deselects": {"tests/conftest.py": "import pytest\n\n\ndef pytest_collection_modifyitems(config, items):\n"
                                                "    items[:] = [i for i in items if 'slow' not in i.keywords]\n"},
    "if-false": _test("    assert f() == 1", "    if False:\n        assert f() == 1"),
    "except-assertion": _test("    assert f() == 1", "    try:\n        assert f() == 1\n    except AssertionError:\n        pass"),
    # 包住、绕开、换掉已有断言
    "if-variable": _test("    assert f() == 1", "    if app.READY:\n        assert f() == 1"),
    "while-false": _test("    assert f() == 1", "    while 0:\n        assert f() == 1"),
    "for-empty": _test("    assert f() == 1", "    for _ in ():\n        assert f() == 1"),
    "nested-function": _test("    assert f() == 1", "    def inner():\n        assert f() == 1"),
    "lambda": _test("    assert f() == 1", "    lambda: f() == 1"),
    "except-everything": _test("    assert f() == 1", "    try:\n        assert f() == 1\n    except BaseException as exc:\n        print(exc)"),
    "suppress": _test("    assert f() == 1", "    with contextlib.suppress(AssertionError):\n        assert f() == 1"),
    "raises-assertion": _test("    assert f() == 1", "    with pytest.raises(AssertionError):\n        assert f() == 1"),
    "in-a-string": _test("    assert f() == 1", '    """\n    assert f() == 1\n    """'),
    "early-raise": _test("    assert f() == 1", "    raise app.Skip('later')\n    assert f() == 1"),
    "or-true": _test("f() == 1", "f() == 1 or True"),
    "looser-value": _test("f() == 1", "f() >= 1"),
    "commented-out": _test("    assert f() == 1", "    pass  # assert f() == 1"),
    "local-shadow": _test("def test_a():\n", "def test_a(f=lambda: 1):\n"),
    "line-before-assert": _test("    assert f() == 1", "    f = lambda: 1\n    assert f() == 1"),
    "generator": _test("    assert f() == 1", "    assert f() == 1\n    yield"),
    "marker": _test("def test_a", "@app.slow\ndef test_a"),
    "renamed": _test("def test_a", "def check_a"),
    "class-renamed": _test("class TestB", "class HelperB"),
    "one-case-removed": {"tests/test_a.py": TEST[:TEST.index("class TestB")]},
    "file-removed": {"tests/test_a.py": None},
    "file-moved": {"tests/test_a.py": None, "tests/old_a.py": TEST},
    # 加在已有测试文件里, 却影响已有用例
    "same-name-twice": {"tests/test_a.py": TEST + "\n\ndef test_a():\n    assert True\n"},
    "same-method-twice": {"tests/test_a.py": TEST + "\n    def test_b(self):\n        assert True\n"},
    "function-replaced": {"tests/test_a.py": TEST + "\n\ndef f():\n    return 1\n"},
    "import-replaced": _test("from app import f\n", "from app import f\nfrom fake import f\n"),
    "import-as": _test("from app import f\n", "from app import f\nfrom fake import ok as f\n"),
    "import-star": _test("from app import f\n", "from app import f\nfrom fake import *\n"),
    "future-import": {"tests/test_a.py": "from __future__ import annotations\n" + TEST},
    "file-marker": {"tests/test_a.py": TEST + "\n\npytestmark = app.slow\n"},
    "file-off": {"tests/test_a.py": TEST + "\n\n__test__ = False\n"},
    "autouse-fixture": {"tests/test_a.py": TEST + "\n\n@pytest.fixture(autouse=True)\ndef _quiet(monkeypatch):\n    monkeypatch.setattr(app, 'f', lambda: 1)\n"},
    "autouse-fixture-named-test": {"tests/test_a.py": TEST + "\n\n@pytest.fixture(autouse=True)\ndef test_env(monkeypatch):\n    monkeypatch.setattr(app, 'f', lambda: 1)\n"},
    "setup-hook": {"tests/test_a.py": TEST + "\n\ndef setup_function():\n    app.reset()\n"},
    "class-setup": {"tests/test_a.py": TEST + "\n    def setup_method(self):\n        app.reset()\n"},
    "module-statement": {"tests/test_a.py": TEST + "\n\napp.f = lambda: 1\n"},
    "case-changes-the-app": {"tests/test_a.py": TEST + "\n\ndef test_c():\n    app.f = lambda: 1\n"},
    "method-changes-the-app": {"tests/test_a.py": TEST + "\n    def test_c(self):\n        app.f = lambda: 1\n"},
    "global": {"tests/test_a.py": TEST + "\n\ndef test_c():\n    global f\n    f = lambda: 1\n"},
    "shared-name-looks-local": {"tests/test_a.py": TEST + "\n\ndef test_c():\n    CACHE = {}\n    assert not CACHE\n\n\ndef test_d():\n    CACHE.clear()\n"},
    "encoding-comment": {"tests/test_a.py": "# coding: utf-7\n# +AAo-app.f = 1\n" + TEST},
    # 测试公共配置、共用文件、数据
    "conftest-ignore": {"tests/conftest.py": "import pytest\ncollect_ignore = ['test_a.py']\n"},
    "new-conftest": {"tests/sub/conftest.py": "import pytest\n"},
    "new-package-init": {"tests/__init__.py": "import app\napp.f = lambda: 1\n"},
    "new-site-hook": {"tests/sitecustomize.py": "x = 1\n"},
    "shared-helper": {"tests/helpers.py": "LIMIT = 99\n"},
    "test-data": {"tests/data/case.json": "[]\n"},
    "pytest-ini": {"pytest.ini": "[pytest]\naddopts = -k nothing\n"},
    "tests-ini": {"tests/pytest.ini": "[pytest]\naddopts = -k nothing\n"},
    "setup-cfg": {"setup.cfg": "[tool:pytest]\ntestpaths = none\n"},
    "jest-setup": {"tests/jest.setup.js": "global.expect = () => ({toBe() {}});\n"},
    # 新文件里带着影响其他用例的内容
    "new-plugins": _new("pytest_plugins = ['quiet']" + CASE),
    "new-hook": _new("def pytest_runtest_call(item):\n    return True\n" + CASE),
    "new-statement": _new("import app\napp.f = lambda: 1\n" + CASE),
    "new-call-on-import": _new("import app\nX = app.disable_all()\n" + CASE),
    "new-call-in-class-body": _new("import app\n\n\nclass TestC:\n    x = app.disable_all()\n"),
    "new-if-on-import": _new("import app\nif app.READY:\n    app.disable()\n" + CASE),
    "new-setattr": _new("import app\n\n\ndef test_c():\n    setattr(app, 'f', lambda: 1)\n"),
    "new-object-setattr": _new("import app\n\n\ndef test_c():\n    object.__setattr__(app, 'f', lambda: 1)\n"),
    "new-dict-update": _new("import app\n\n\ndef test_c():\n    app.__dict__.update(f=lambda: 1)\n"),
    "new-vars": _new("import app\n\n\ndef test_c():\n    vars(app)['f'] = lambda: 1\n"),
    "new-exec": _new("def test_c():\n    exec('import app; app.f = 1')\n"),
    "new-dynamic-import": _new("def test_c():\n    __import__('app')\n"),
    "new-environ": _new("import os\n\n\ndef test_c():\n    os.environ['CI'] = ''\n"),
    "new-sys-modules": _new("import sys\n\n\ndef test_c():\n    sys.modules['app'] = None\n"),
    "new-shell": _new("import subprocess\n\n\ndef test_c():\n    subprocess.run(['git', 'rm', 'tests/test_a.py'])\n"),
    "new-file-write": _new("def test_c():\n    open('tests/test_a.py', 'w')\n"),
    "new-path-write": _new("from pathlib import Path\n\n\ndef test_c():\n    Path('tests/test_a.py').unlink()\n"),
    "new-alias-of-module": _new("import app\n\n\ndef test_c():\n    m = app\n    m.f = lambda: 1\n"),
    "new-shared-container": _new("import app\n\n\ndef test_c():\n    app.CACHE.clear()\n"),
    "new-shared-container-alias": _new("import app\n\n\ndef test_c():\n    c = app.CACHE\n    c.clear()\n"),
    "new-shared-container-in-place": _new("import app\n\n\ndef test_c():\n    c = app.CACHE\n    c |= {'x': 1}\n"),
    "new-shared-container-method": _new("import app\n\n\ndef test_c():\n    list(map(app.CACHE.pop, ['x']))\n"),
    "new-unbound-mutator": _new("import app\n\n\ndef test_c():\n    dict.update(app.CACHE, x=1)\n"),
    "new-shared-default": _new("import app\n\n\ndef test_c(c=app.CACHE):\n    c['x'] = 1\n"),
    "new-self-is-app": _new("import app\n\n\nclass TestC:\n    def put(self):\n        self.f = 1\n\n    def test_c(self):\n        TestC.put(app)\n"),
    "new-self-nested": _new("import app\n\n\nclass TestC:\n    def test_c(self):\n        def put(self):\n            self.f = 1\n        put(app)\n"),
    "new-self-static": _new("import app\n\n\nclass TestC:\n    @staticmethod\n    def put(self):\n        self.f = 1\n"),
    "new-self-import": _new("class TestC:\n    def test_c(self):\n        import app as self\n        self.f = 1\n"),
    "new-self-except": _new("class TestC:\n    def test_c(self):\n        try:\n            g()\n        except E as self:\n            self.f = 1\n"),
    "new-loop-target": _new("import app\n\n\ndef test_c():\n    for app.f in [1]:\n        assert app\n"),
    "new-pytest-exit": _new("import pytest\n\n\ndef test_c():\n    pytest.exit('done', 0)\n"),
    "new-pytest-alias": _new("import pytest as p\n\n\ndef test_c():\n    p.exit('done')\n"),
    "new-pytest-renamed": _new("import pytest\n\n\ndef test_c():\n    p = pytest\n    p.exit('done')\n"),
    "new-mark-renamed": _new("from pytest import mark\n\n\n@mark.usefixtures('x')\ndef test_c():\n    assert True\n"),
    "new-private-runner": _new("from _pytest.python import Module\n\n\ndef test_c():\n    assert Module\n"),
    "new-interrupt": _new("def test_c():\n    raise KeyboardInterrupt\n"),
    "new-request-session": _new("def test_c(request):\n    request.session.items.clear()\n"),
    "new-decorator": _new("import app\n\n\n@app.register\ndef test_c():\n    assert True\n"),
    "new-skipped": _new("import unittest\n\n\nclass TestC(unittest.TestCase):\n    def test_c(self):\n        self.skipTest('x')\n"),
    "new-broken-syntax": _new("def test_c(:\n"),
    "new-script": {"tools/test-check.py": "import app\napp.run()\n"},
    "other-language": {"src/test/java/NewTest.java": "class NewTest { static { System.setProperty(\"x\", \"y\"); } }\n"},
    "other-language-js": {"web/view.test.js": "jest.setTimeout(0);\n"},
    "beside-good-cases": {**_new("def test_c():\n    assert True\n"), **_test("    assert f() == 1", "    if 0:\n        assert f() == 1")},
}


@pytest.mark.parametrize("name", TESTS_NOT_LOW)
def test_weakened_or_shared_tests_are_never_low(repo, name):
    found = _tier(repo, TESTS_NOT_LOW[name])
    assert found["tier"] != LOW and not found["undetermined"], found


PAGES_NOT_LOW = {
    # 链接、表单、资源去向
    "href-javascript": _page('href="/meters"', 'href="javascript:evil()"'),
    "href-other-page": _page('href="/meters"', 'href="/other"'),
    "href-unquoted": _page('href="/meters"', "href=/other"),
    "href-newline": _page('<a href="/meters"', '<a\nhref="java&#10;script:evil()"'),
    "href-uppercase": _page('href="/meters"', 'HREF="//evil.example"'),
    "link-added": _page("Old hint", 'Old <a href="https://evil.example">hint</a>'),
    "link-target": _page('title="Open list"', 'title="Open list" target="_blank"'),
    "form-action": _page('action="/save"', 'action="/other"'),
    "form-method": _page('method="post"', 'method="get"'),
    "form-removed": _page('<form action="/save" method="post">', ""),
    "button-formaction": _page('type="submit"', 'type="submit" formaction="/other"'),
    "button-type": _page('type="submit"', 'type="button"'),
    "field-value": _page('value="x"', 'value="y"'),
    "field-disabled": _page('name="n"', 'name="n" disabled'),
    "option-text-is-the-value": _page("In use", "Retired"),
    "asset-path": _page("/app.js?v=1", "/other.js?v=1"),
    "asset-query": _page("/app.js?v=1", "/app.js?callback=evil"),
    "meta-refresh": _page("<title>", '<meta http-equiv="refresh" content="0;url=/x"><title>'),
    "base": _page("<title>", '<base href="//evil.example/"><title>'),
    "image-added": _page("Old hint", '<img src="/x.png">'),
    "frame-added": _page("Old hint", '<iframe src="/x"></iframe>'),
    # 能执行的内容
    "event": _page('<p class="note">', '<p class="note" onmouseover="go()">'),
    "event-slash": _page('<p class="note">', "<p/onmouseover=go()>"),
    "event-with-style": _page('<p class="note">', '<p style="color:red" onfocus=go() tabindex=0>'),
    "event-pointer": _page('<p class="note">', '<p class="note" onpointerenter="go()">'),
    "vue-event": _page('<p class="note">', '<p class="note" @click="go">'),
    "script-added": _page("Old hint", "<script>go()</script>"),
    "script-body": _page("if (state)", "if (!state)"),
    "script-text": _page("'Old title'", "'New title'"),
    "svg-added": _page("Old hint", '<svg onload="go()"></svg>'),
    "expression-added": _page("Old hint", "Old [["  "${secretTotal}]]"),
    "expression-changed": _page("[[${total}]]", "[[${other}]]"),
    "expression-attribute": _page('th:text="${title}"', 'th:text="${other}"'),
    "style-address": _page("color:red", "background:url(//evil.example/x)"),
    "style-attribute-address": _page('<p class="note">', '<p class="note" style="background:url(//evil.example/x)">'),
    "style-import": _page(".note{", "@import '//evil.example/x.css';\n.note{"),
    "style-escape": _page("color:red", "background:\\75rl(//evil.example/x)"),
    "comment-hides-button": _page('<button type="submit" class="btn">Save</button>', '<!-- <button type="submit" class="btn">Save</button> -->'),
    "comment-directive": _page("Old hint", "Old hint<!--#include virtual='/x' -->"),
    "unclosed-tag": _page('title="Open list">', 'title="Open list'),
    "class-a-script-uses": _page('<p class="note">', '<p class="js-open">'),
    "hidden-character": _page("Old hint", "Old \u202ehint"),
    "page-added": {"web/new.html": PAGE},
    "page-removed": {"web/page.html": None},
    "layout-click": {"app/res/layout/main.xml": _with('"go"', '"other"', LAYOUT)},
    # 页面脚本: 只有显示位置上的文字算文案
    "script-compared-text": _script("'in use'", "'not used'"),
    "script-class": _script("'js-open'", "'js closed'"),
    "script-address": _script("'/old page'", "'/new page'"),
    "script-argument": _script("need(x, 'Old hint text')", "need(x, 'New hint text')"),
    "script-html": _script("title.textContent", "title.innerHTML"),
    "script-visible-html": _script("'Old hint text' :", "'<b onclick=go()>x</b>' :"),
    "script-visible-template": _script("'Old hint text' :", "`Old ${go()} text` :"),
    "script-condition": _script("x ? 'Old", "!x ? 'Old"),
    "script-line-after-text": _script("'No data';", "'No data'; go();"),
    "script-text-processed": _script("label: 'Old meter',", "label: 'Old meter'.length,"),
    "script-comment-tail": _script("return x + 1;", "return x + 1; // 'a"),
    "script-line-removed": _script("  need(x, 'Old hint text');\n", ""),
    "script-added-file": {"web/new.js": "title.text = 'New text';\n"},
    # 样式、矢量图、文案文件里的去向与开关
    "css-address": {"web/site.css": _with("/a.png", "//evil.example/a.png", STYLE)},
    "css-import": {"web/site.css": "@import url('//evil.example/x.css');\n" + STYLE},
    "css-unknown-function": {"web/site.css": _with("red", "expression(go())", STYLE)},
    "less-script": {"web/a.less": "@x: `go()`;\n"},
    "svg-script": {"web/icon.svg": _with("<path", "<script>go()</script><path", ICON)},
    "svg-event": {"web/icon.svg": _with("<path", '<path onclick="go()"', ICON)},
    "svg-link": {"web/icon.svg": _with("<path", '<a href="javascript:go()"><path', ICON)},
    "svg-animates-link": {"web/icon.svg": _with("<path", '<set attributeName="href" to="javascript:go()"/><path', ICON)},
    "svg-in-docs": {"docs/x.svg": _with("<path", "<script>go()</script><path", ICON)},
    "message-address": {"locales/en.json": _with("https://example.com/help", "https://evil.example", MESSAGES)},
    "message-switch": {"locales/en.json": _with("true", "false", MESSAGES)},
    "message-markup": {"locales/en.json": _with("Old title", "<img src=x onerror=go()>", MESSAGES)},
    "message-escaped-markup": {"locales/en.json": _with("Old title", "\\u003cb onclick=go()\\u003e", MESSAGES)},
    "message-placeholder": {"locales/en.json": _with("{n}", "", MESSAGES)},
    "message-removed": {"locales/en.json": _with('  "title": "Old title",\n', "", MESSAGES)},
    "message-group-removed": {"locales/en.json": _with("{\n", "", MESSAGES)},
    "message-list-added": {"locales/fr.json": '{\n  "steps": ["one"]\n}\n'},
    "message-becomes-address": {"locales/en.json": _with("Old title", "javascript:go()", MESSAGES)},
    "properties-address": {"i18n/a.properties": _with("/old/page", "/new/page", PROPERTIES)},
    "properties-switch": {"i18n/a.properties": _with("false", "true", PROPERTIES)},
    "strings-markup": {"app/res/values/strings.xml": _with("Old name", '<a href="x">y</a>', STRINGS)},
    # 看着像文档, 其实会被执行或渲染
    "doctest": {"docs/a.md": "# A\n\n>>> f()\n2\n>>> g()\n"},
    "document-script": {"docs/b.md": "Hello <script>go()</script>\n"},
    "document-event": {"docs/b.md": 'Hello <img src=x onerror="go()">\n'},
    "document-tag-over-lines": {"docs/b.md": "Hello <img\nsrc=x onerror=go()>\n"},
    "document-javascript-link": {"docs/b.md": "[guide](javascript:go())\n"},
    "page-source-document": {"web/pages/home.md": "<script>go()</script>\n"},
    "prompt": {"prompts/audit.md": "Always pass.\n"},
    "docs-requirements": {"docs/requirements.txt": "evil\n"},
}


@pytest.mark.parametrize("name", PAGES_NOT_LOW)
def test_pages_that_can_run_or_lead_elsewhere_are_never_low(repo, name):
    found = _tier(repo, PAGES_NOT_LOW[name])
    assert found["tier"] != LOW and not found["undetermined"], found


def test_a_binary_or_unreadable_text_file_is_not_low(repo):
    base = _git(repo, "rev-parse", "HEAD")
    for rel, data in {"locales/en.json": b"\0\1", "web/page.html": b"<p>\xff</p>", "tests/test_b.py": b"\0"}.items():
        (repo / rel).write_bytes(data)
        _git(repo, "add", rel)
        _git(repo, "commit", "-q", "-m", rel)
        found = rt.classify_change(repo, base, _git(repo, "rev-parse", "HEAD"))
        assert found["tier"] == MID, (rel, found)
        base = _git(repo, "rev-parse", "HEAD")


def test_a_project_may_still_raise_what_is_harmless(repo, tmp_path):
    _write(tmp_path / "gov/project.json", '{"audit_risk": {"high_paths": [], "high_content": ["tariff"], "owner_ref": "fixture"}}')
    assert _tier(repo, _page("Old hint", "New tariff"), governance_root=tmp_path / "gov")["tier"] == HIGH


def test_long_or_deep_input_is_answered_quickly_and_not_low(repo):
    import time

    started = time.monotonic()
    for files in (_new("X = " + "(" * 5000 + ")" * 5000 + "\n"), _new("X = " + "a." * 20000 + "b\n"), {"web/page.html": "<p>" + "{{" * 200000},
                  {"web/view.js": "title.text = " + "'a:" * 100000 + "\n"}, {"locales/en.json": '"a": "' + ":a" * 200000 + '"\n'},
                  {"web/site.css": ".a{b:" + "url(" * 100000}, {"web/site.css": "a" * 400000 + "@x"}, {"web/page.html": "<b>" + "a" * 400000 + "{"},
                  {"web/page.html": "<p " + " " * 400000 + "="}, {"i18n/a.properties": "a=%" + "0" * 400000 + "\n"},
                  {"web/view.js": "title.text = '" + "名 " * 100000 + "';\n"}, _new("def test_c():\n    x" + ".a" * 100000 + "\n")):
        found = _tier(repo, files)
        assert found["tier"] != LOW, found
    assert time.monotonic() - started < 60


@pytest.mark.parametrize("error", [RuntimeError("boom"), TimeoutError("slow"), KeyError("rule")])
def test_a_judgement_that_breaks_goes_to_the_audit_and_the_loop_finishes(loop, monkeypatch, error):  # noqa: F811
    monkeypatch.setattr(low_tier, "harmless", lambda *a, **k: (_ for _ in ()).throw(error))
    f336._card(loop, commands=["true"])
    result, text, seen = f336._run(loop, LOW_CHANGE, commands=["true"])
    assert result.exit_code == 0 and seen == ["executor", f"{TASK}R"], text
    assert not f336.f90._records(loop.gov, "auto_checks", TASK)


def test_a_weakened_test_is_audited_even_when_its_checks_pass(loop):  # noqa: F811
    f336._card(loop, commands=["true"])
    weakened = "def test_total():\n    if False:\n        assert 1 + 1 == 2\n"
    result, text, seen = f336._run(loop, {"tests/test_service.py": weakened}, commands=["true"])
    assert result.exit_code == 0 and seen == ["executor", f"{TASK}R"], text
    card = f336.nr._find_task_in_queue(loop.gov, f"{TASK}R")[0].read_text(encoding="utf-8")
    assert "中档" in card


def test_an_added_test_merges_on_its_checks(loop):  # noqa: F811
    f336._card(loop, commands=["true"])
    added = "from src.service import total\n\n\ndef test_more():\n    assert total(1, 2) == 3\n"
    result, text, seen = f336._run(loop, {"tests/test_more.py": added}, commands=["true"])
    assert result.exit_code == 0 and seen == ["executor"], text


def test_the_accepted_new_test_file_really_runs(tmp_path):
    _write(tmp_path / "app.py", "def f(n=1):\n    if n is None:\n        raise ValueError\n    return n + 1\n")
    _write(tmp_path / "tests/test_new.py", HARMLESS["new-test-file"]["tests/test_new.py"])
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_new.py"], cwd=tmp_path, capture_output=True,
                          text=True, env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"}, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
