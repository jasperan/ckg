"""Tests for impact analysis: users, co-changes, tests to run, and diffs."""

import pytest

from ckg.change import Change, read_change
from ckg.graph.builder import CodeGraph, build_graph
from ckg.report import UnknownName, find_symbols, impact_report, render_symbol, resolve_change
from ckg.retrieval.related import Impact, related_tests
from ckg.retrieval.related import impact as _impact
from tests.conftest import commit_all, git, write_files

SHOP = {
    "pyproject.toml": "",
    "shop/__init__.py": "",
    "shop/tax.py": "def vat(amount):\n    return amount * 1.2\n\n\ndef duty(amount):\n    return amount\n",
    "shop/billing.py": (
        "from shop.tax import vat\n\n\ndef charge(amount):\n    return vat(amount)\n\n\n"
        "class Invoice:\n    def total(self):\n        return charge(1)\n\n    def number(self):\n        return 7\n"
    ),
    "shop/api.py": "from shop.billing import Invoice\n\n\ndef checkout():\n    inv = Invoice()\n    return inv.total()\n",
    "shop/customs.py": "from shop.tax import duty\n\n\ndef border():\n    return duty(3)\n",
    "shop/rates.py": "RATES = {}\n",
    "tests/test_tax.py": "from shop.tax import vat\n\n\ndef test_vat():\n    assert vat(0) == 0\n",
    "tests/test_api.py": "from shop.api import checkout\n\n\ndef test_checkout():\n    checkout()\n",
    "tests/test_rates_sync.py": "def test_sync():\n    pass\n",
}


@pytest.fixture
def shop(tmp_path):
    root = tmp_path / "shop-repo"
    write_files(root, SHOP)
    git(root, "init", "-q")
    commit_all(root, "initial")
    for i in range(3):  # tax and rates change together; nothing in the code says so
        write_files(
            root, {"shop/tax.py": SHOP["shop/tax.py"] + f"# {i}\n", "shop/rates.py": f"RATES = {{{i}: 0}}\n"}
        )
        commit_all(root, f"new rates {i}")
    return root


def impact(graph: CodeGraph, files: list[str], symbols: list[str] | None = None) -> Impact:
    return _impact(graph, Change(files=files, symbols=symbols or [], whole=[] if symbols else files))


def _graph(root) -> CodeGraph:
    return CodeGraph.from_dict(build_graph(root, pkg_root=root.name))


class TestImpact:
    def test_symbol_users_are_exact_and_followed_through_calls(self, shop):
        graph = _graph(shop)
        found = impact(graph, ["file:shop/tax.py"], ["sym:shop/tax.py::vat"])
        assert set(found.users) == {"sym:shop/billing.py::charge", "sym:tests/test_tax.py::test_vat"}
        # duty's user is not affected; checkout is, through Invoice.total
        assert found.indirect == {"file:shop/api.py": "sym:shop/billing.py::Invoice.total"}

    def test_whole_file_reports_importing_files(self, shop):
        found = impact(_graph(shop), ["file:shop/tax.py"])
        assert set(found.users) == {"file:shop/billing.py", "file:shop/customs.py", "file:tests/test_tax.py"}
        assert found.indirect == {"file:shop/api.py": "file:shop/billing.py"}

    def test_history_reveals_files_the_code_does_not_connect(self, shop):
        found = impact(_graph(shop), ["file:shop/tax.py"])
        assert [(c.file, c.shared, c.commits) for c in found.co_changed] == [("file:shop/rates.py", 3, 3)]

    def test_tests_that_use_the_change_come_first(self, shop):
        found = impact(_graph(shop), ["file:shop/tax.py"], ["sym:shop/tax.py::vat"])
        assert found.tests[0][0] == "file:tests/test_tax.py"

    def test_test_without_any_link_is_found_by_name(self, shop):
        assert (
            related_tests(_graph(shop), {"file:shop/rates.py": 1.0})[0][0] == "file:tests/test_rates_sync.py"
        )

    def test_test_of_a_direct_user_is_found_and_explained(self, tmp_path):
        files = {
            "p/low.py": "def f(): pass\n",
            "p/mid.py": "from p.low import f\ndef g(): f()\n",
            "tests/test_api.py": "from p.mid import g\ndef test_g(): g()\n",
            "tests/test_far.py": "def test_x(): pass\n",
        }
        write_files(tmp_path, files)
        found = related_tests(_graph(tmp_path), {"file:p/low.py": 1.0})
        assert [(t.test, t.reason("x")) for t in found] == [("file:tests/test_api.py", "through p/mid.py")]

    def test_shared_package_directory_or_other_language_is_not_a_match(self, tmp_path):
        files = {f"web/shop/m{i}.py": "" for i in range(8)}
        files |= {"web/shop/text.py": "", "web/shop/test_colors.py": "", "web/shop/text.test.ts": ""}
        write_files(tmp_path, files)
        assert related_tests(_graph(tmp_path), {"file:web/shop/text.py": 1.0}) == []

    def test_callers_reach_an_override_through_the_base_class(self, tmp_path):
        files = {
            "adapters.py": (
                "class Base:\n    def send(self): ...\n\nclass Http(Base):\n"
                "    def __init__(self): ...\n    def send(self): ...\n"
            ),
            "session.py": (
                "from adapters import Base, Http\n\nclass Session:\n"
                "    def adapter(self) -> Base:\n        return Http()\n\n"
                "    def go(self):\n        adapter = self.adapter()\n        adapter.send()\n"
            ),
        }
        write_files(tmp_path, files)
        graph = _graph(tmp_path)
        send = "sym:adapters.py::Base.send"
        assert impact(graph, ["file:adapters.py"], ["sym:adapters.py::Http.send"]).users == {
            "sym:session.py::Session.go": [send]
        }
        assert set(impact(graph, ["file:adapters.py"], [send]).users) == {
            "sym:session.py::Session.go",
            "sym:adapters.py::Http.send",
        }
        created = impact(graph, ["file:adapters.py"], ["sym:adapters.py::Http.__init__"])
        assert set(created.users) == {"sym:session.py::Session.adapter"}
        assert "Session.go, as Base.send" in render_symbol(graph, ["sym:adapters.py::Http.send"])

    def test_recursive_and_mutual_calls_terminate(self, tmp_path):
        write_files(
            tmp_path,
            {"a.py": "from b import g\ndef f(): g()\n", "b.py": "from a import f\ndef g(): f(); g()\n"},
        )
        found = impact(_graph(tmp_path), ["file:a.py"], ["sym:a.py::f"])
        assert set(found.users) == {"sym:b.py::g"}


class TestReadChange:
    def _change(self, root, rev: str = "HEAD") -> Change:
        return read_change(_graph(root), root, rev)

    def test_edit_inside_a_method_names_the_method_only(self, shop):
        write_files(
            shop, {"shop/billing.py": SHOP["shop/billing.py"].replace("return charge(1)", "return charge(2)")}
        )
        change = self._change(shop)
        assert (change.files, change.symbols, change.whole) == (
            ["file:shop/billing.py"],
            ["sym:shop/billing.py::Invoice.total"],
            [],
        )

    def test_lines_removed_from_a_function_count_as_its_change(self, shop):
        write_files(shop, {"shop/tax.py": "def vat(amount):\n    x = 1\n    return amount\n"})
        commit_all(shop, "x")
        write_files(shop, {"shop/tax.py": "def vat(amount):\n    return amount\n"})
        assert self._change(shop).symbols == ["sym:shop/tax.py::vat"]

    def test_decorator_belongs_to_the_function_below(self, shop):
        write_files(shop, {"shop/rates.py": "def a(): pass\n\n@cache\ndef b(): pass\n"})
        commit_all(shop, "x")
        write_files(shop, {"shop/rates.py": "def a(): pass\n\n@lru\ndef b(): pass\n"})
        assert self._change(shop).symbols == ["sym:shop/rates.py::b"]

    def test_constant_changes_the_file_as_a_whole_and_an_import_does_not(self, shop):
        write_files(shop, {"shop/rates.py": "RATES = {'x': 1}\n"})
        assert self._change(shop).whole == ["file:shop/rates.py"]
        write_files(
            shop,
            {"shop/rates.py": "import os\nfrom shop.tax import (\n    vat,\n)\n\n# note\nRATES = {2: 0}\n"},
        )
        change = self._change(shop)
        assert change.files == ["file:shop/rates.py"] and change.whole == []

    def test_constant_next_to_a_function_keeps_the_users_of_both(self, shop):
        write_files(shop, {"shop/quote.py": "from shop.rates import RATES\n"})
        commit_all(shop, "quote")
        write_files(
            shop, {"shop/rates.py": "RATES = 7\n", "shop/tax.py": SHOP["shop/tax.py"].replace("1.2", "1.3")}
        )
        users = _impact(_graph(shop), self._change(shop)).users
        assert users["file:shop/quote.py"] == ["file:shop/rates.py"]
        assert users["sym:shop/billing.py::charge"] == ["sym:shop/tax.py::vat"]

    @pytest.mark.parametrize("name,line", [("vat2", 5), (None, 5)])
    def test_renamed_or_deleted_function_reports_who_still_calls_it(self, shop, name, line):
        source = SHOP["shop/tax.py"]
        source = source.replace("def vat", f"def {name}") if name else source[source.index("def duty") :]
        write_files(shop, {"shop/tax.py": source})
        change = self._change(shop)
        gone = "sym:shop/tax.py::vat"
        assert list(change.gone) == [gone]
        assert change.broken["sym:shop/billing.py::charge"] == {gone: line}
        report = impact_report(_graph(shop), shop, files=[], symbols=[], since=None)
        assert "removed: vat" in report and "shop/billing.py:5" in report
        assert "tests/test_tax.py  uses something that is gone" in report

    def test_function_moved_and_imported_back_is_not_gone(self, shop):
        moved = "from shop.vat import vat\n" + SHOP["shop/tax.py"].partition("\n\n\n")[2]
        write_files(
            shop, {"shop/tax.py": moved, "shop/vat.py": "def vat(amount):\n    return amount * 1.2\n"}
        )
        change = self._change(shop)
        assert not change.gone and not change.broken

    def test_deleted_file_reports_its_importers(self, shop):
        (shop / "shop/tax.py").unlink()
        report = impact_report(_graph(shop), shop, files=[], symbols=[], since=None)
        assert report.startswith("Change: shop/tax.py (deleted)\n")
        for user in (
            "shop/billing.py:5 charge uses vat",
            "shop/customs.py:5 border uses duty",
            "tests/test_tax.py",
        ):
            assert user in " ".join(report.split())

    def test_renamed_file_reports_importers_of_the_old_name(self, shop):
        git(shop, "mv", "shop/tax.py", "shop/taxes.py")
        report = impact_report(_graph(shop), shop, files=[], symbols=[], since=None)
        assert "shop/tax.py → shop/taxes.py" in report and "charge uses vat" in report
        for name in ("shop/billing.py", "shop/customs.py", "tests/test_tax.py"):
            write_files(shop, {name: SHOP[name].replace("shop.tax", "shop.taxes")})
        assert self._change(shop).broken == {}

    def _edit(self, root, before: dict[str, str], after: dict[str, str]) -> str:
        write_files(root, before)
        git(root, "init", "-q")
        commit_all(root, "initial")
        write_files(root, after)
        return impact_report(_graph(root), root, files=[], symbols=[], since=None)

    def test_broken_syntax_is_not_a_mass_deletion(self, shop):
        write_files(shop, {"shop/tax.py": SHOP["shop/tax.py"] + "\ndef oops((:\n"})
        change = self._change(shop)
        assert (change.unparsed, change.gone, change.broken) == (["file:shop/tax.py"], {}, {})
        assert "does not parse" in impact_report(_graph(shop), shop, files=[], symbols=[], since=None)

    @pytest.mark.parametrize(
        "after",
        [
            "class Base:\n    def ping(self): pass\nclass Sub(Base): pass\ndef now(): pass\n",
            "class Base: pass\nclass Sub(Base):\n    ping = print\ndef now(): pass\n",
            "from lib import Base\nclass Sub(Base): pass\ndef now(): pass\n",
            "class Base: pass\nclass Sub(Base):\n    def ping(self): pass\nfrom time import time as now\n",
            "class Base: pass\nclass Sub(Base):\n    def ping(self): pass\nnow = partial(int)\n",
        ],
    )
    def test_refactoring_that_keeps_a_name_breaks_nothing(self, tmp_path, after):
        before = "class Base: pass\nclass Sub(Base):\n    def ping(self): pass\ndef now(): pass\n"
        user = (
            "from m import Sub, now\ndef run():\n    Sub().ping()\n    now()\n    s = Sub()\n    s.ping()\n"
        )
        report = self._edit(tmp_path, {"m.py": before, "u.py": user}, {"m.py": after})
        assert "Broken" not in report and "removed" not in report

    def test_removed_reexport(self, tmp_path):
        files = {
            "p/__init__.py": "from .app import run, walk\nfrom .rest import *\n",
            "p/app.py": "def run(): pass\ndef walk(): pass\n",
            "p/rest.py": "def nap(): pass\n",
            "u.py": "from p import run, nap\n\ndef go():\n    run()\n",
        }
        report = self._edit(tmp_path, files, {"p/__init__.py": ""})
        assert "removed: nap, run\n" in report  # nobody takes ``walk`` from here
        assert "go uses run, gone from p/__init__.py" in report

    def test_removed_reexport_in_typescript(self, tmp_path):
        files = {
            "p/index.ts": 'export { run as start } from "./app";\n',
            "p/app.ts": "export function run() {}\n",
            "u.ts": 'import { start } from "./p";\nexport const go = () => start();\n',
        }
        report = self._edit(tmp_path, files, {"p/index.ts": 'export { run as begin } from "./app";\n'})
        assert "go uses start, gone from p/index.ts" in report

    def test_user_two_levels_of_inheritance_away(self, tmp_path):
        files = {
            "base.py": "class Base:\n    def ping(self): pass\n",
            "mid.py": "from base import Base\nclass Mid(Base): pass\n",
            "leaf.py": "from mid import Mid\nclass Leaf(Mid): pass\n",
            "far.py": "from leaf import Leaf\ndef far():\n    x = Leaf()\n    x.ping()\n",
        }
        assert "far.py:4  far uses Base.ping" in self._edit(
            tmp_path, files, {"base.py": "class Base: pass\n"}
        )

    def test_property_read_after_its_removal(self, tmp_path):
        source = (
            "class A:\n    @property\n    def size(self): pass\n    def f(self):\n        return self.size\n"
        )
        report = self._edit(tmp_path, {"a.py": source}, {"a.py": source.replace("def size", "def width")})
        assert "A.f uses A.size, gone from a.py" in report

    def test_lines_above_a_definition_belong_to_it(self, tmp_path):
        source = (
            "@overload\ndef f(a: int): ...\n@overload\ndef f(a: str): ...\n@deco(\n    help='a',\n)\ndef f(a):\n"
            '    """Use it so:\n\n    @f\n    def g(): pass\n    """\n\ndef later(): pass\n'
        )
        write_files(tmp_path, {"a.py": source})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        for old, new in (("a: int", "a: float"), ("help='a'", "help='b'"), ("    @f", "    @f()")):
            write_files(tmp_path, {"a.py": source.replace(old, new)})
            change = self._change(tmp_path)
            assert (change.symbols, change.whole) == (["sym:a.py::f"], []), old

    def test_file_replaced_by_a_symlink(self, tmp_path):
        source = "def a1(): pass\ndef a2(): pass\ndef a3(): pass\n"
        write_files(tmp_path, {"a.py": source, "b.py": source, "real.txt": "x\n"})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        (tmp_path / "a.py").unlink()
        (tmp_path / "a.py").symlink_to("real.txt")
        write_files(tmp_path, {"b.py": source.replace("a2(): pass", "a2(): return")})
        assert "sym:b.py::a2" in self._change(tmp_path).symbols
        assert not any(
            s.startswith("sym:b.py") and s != "sym:b.py::a2" for s in self._change(tmp_path).symbols
        )

    def test_new_files_are_part_of_the_change(self, shop):
        write_files(shop, {"tests/test_new.py": "def test_a(): pass\n"})
        report = impact_report(_graph(shop), shop, files=[], symbols=[], since=None)
        assert "tests/test_new.py  changed" in report

    def test_changed_tests_are_run_first(self, shop):
        write_files(
            shop, {"tests/test_api.py": SHOP["tests/test_api.py"] + "\n\ndef test_more(): checkout()\n"}
        )
        found = _impact(_graph(shop), self._change(shop))
        assert (found.tests[0].test, found.tests[0].note) == ("file:tests/test_api.py", "changed")

    def test_project_below_the_repository_root(self, tmp_path):
        write_files(tmp_path, {"svc/a.py": "def f():\n    return 1\n", "other.py": "x = 1\n"})
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        write_files(tmp_path, {"svc/a.py": "def f():\n    return 2\n", "other.py": "x = 2\n"})
        change = self._change(tmp_path / "svc")
        assert (change.files, change.symbols) == (["file:a.py"], ["sym:a.py::f"])

    @pytest.mark.parametrize(
        "key,value", [("diff.mnemonicPrefix", "true"), ("diff.noprefix", "true"), ("color.ui", "always")]
    )
    def test_git_configuration_does_not_matter(self, shop, key, value):
        git(shop, "config", key, value)
        write_files(shop, {"shop/tax.py": SHOP["shop/tax.py"].replace("1.2", "1.3")})
        assert self._change(shop).symbols == ["sym:shop/tax.py::vat"]

    def test_odd_file_names(self, tmp_path):
        names = ['q"uote.py', "sp ace.py", "ünï.py", "new\nline.py"]
        write_files(tmp_path, dict.fromkeys(names, "def f():\n    return 1\n"))
        git(tmp_path, "init", "-q")
        commit_all(tmp_path, "initial")
        write_files(tmp_path, dict.fromkeys(names, "def f():\n    return 2\n"))
        assert set(self._change(tmp_path).symbols) == {f"sym:{n}::f" for n in names}

    @pytest.mark.parametrize("rev", ["no-such-branch", "--output=/tmp/pwned", "HEAD~1..HEAD"])
    def test_bad_revision_is_reported(self, shop, rev):
        with pytest.raises(UnknownName, match="Cannot read the changes"):
            resolve_change(_graph(shop), shop, files=[], symbols=[], since=rev)


class TestReports:
    def test_impact_report_reads_top_down(self, shop):
        report = impact_report(_graph(shop), shop, files=[], symbols=["vat"], since=None)
        lines = report.splitlines()
        assert lines[0] == "Change: shop/tax.py"
        assert "Used by (2 places)" in lines
        assert any(x.split() == ["shop/billing.py:5", "charge", "uses", "vat"] for x in lines)
        assert any("shop/rates.py" in x and "in 3 of 3 commits to shop/tax.py" in x for x in lines)
        assert lines.index("Tests to run") > lines.index("Often changed together")

    def test_unchanged_tree(self, shop):
        assert "No source file differs from HEAD" in impact_report(
            _graph(shop), shop, files=[], symbols=[], since=None
        )

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("Invoice.total", ["sym:shop/billing.py::Invoice.total"]),
            ("total", ["sym:shop/billing.py::Invoice.total"]),
            ("billing.py::charge", ["sym:shop/billing.py::charge"]),
            ("INVOICE", ["sym:shop/billing.py::Invoice"]),
            ("nope", []),
        ],
    )
    def test_symbols_are_found_by_any_name(self, shop, name, expected):
        assert find_symbols(_graph(shop), name) == expected

    def test_inherited_member_leads_to_its_definition(self, tmp_path):
        write_files(
            tmp_path,
            {
                "base.py": "class A:\n    def go(self): pass\n\nclass B(A): pass\n",
                "app.py": "from base import B\n\nclass C(B): pass\n",
            },
        )
        assert find_symbols(_graph(tmp_path), "C.go") == ["sym:base.py::A.go"]
        assert find_symbols(_graph(tmp_path), "C.stop") == []

    def test_reasons_name_what_a_test_touches(self, tmp_path):
        files = {
            "core.py": "def one(): pass\ndef two(): pass\n",
            "tests/test_a.py": "from core import one\ndef test_a(): one()\n",
            "tests/test_b.py": "from core import two\ndef test_b(): two()\n",
            "tests/test_core_docs.py": "def test_c(): pass\n",
        }
        write_files(tmp_path, files)
        report = " ".join(
            impact_report(_graph(tmp_path), tmp_path, files=[], symbols=["one"], since=None).split()
        )
        assert "tests/test_a.py uses one" in report and "tests/test_b.py calls core.py" in report
        assert "test_core_docs" not in report  # its name alone is no reason next to these

    def test_symbol_report_lists_callers_and_callees(self, shop):
        graph = _graph(shop)
        report = render_symbol(graph, find_symbols(graph, "charge"))
        assert report.startswith("shop/billing.py:4  def charge(amount)")
        assert "shop/billing.py:10  Invoice.total" in report and "shop/tax.py:1  vat" in report
