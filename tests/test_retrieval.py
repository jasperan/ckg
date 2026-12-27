"""Tests for ckg.retrieval: tokens, lexical ranking, PageRank, the pipeline."""

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from ckg.graph.builder import CodeGraph, build_graph
from ckg.retrieval.hybrid import hybrid_retrieve, neighborhood
from ckg.retrieval.lexical import LexicalIndex, Query
from ckg.retrieval.pagerank import EDGE_WEIGHTS, personalized_pagerank
from ckg.retrieval.semantic import build_semantic_index, semantic_seeds
from ckg.text import count_tokens, stem, tokenize, word_tokens
from tests.conftest import write_files

MINI_GRAPH = {
    "nodes": {
        "A": {"id": "A", "text": "core processing module handles order validation"},
        "B": {"id": "B", "text": "email validation utility for user input"},
        "C": {"id": "C", "text": "database connection pool and query execution"},
        "D": {"id": "D", "text": "logging configuration and setup"},
    },
    "edges": [
        {"src": "A", "dst": "B", "kind": "import"},
        {"src": "A", "dst": "C", "kind": "import"},
        {"src": "B", "dst": "C", "kind": "call"},
        {"src": "C", "dst": "D", "kind": "import"},
    ],
}

CODE_GRAPH = {
    "nodes": {
        k: {"id": k, "text": ""}
        for k in (
            "file:a.py",
            "file:b.py",
            "file:z.py",
            "sym:a.py::caller",
            "sym:b.py::callee",
        )
    },
    "edges": [
        {"src": "file:a.py", "dst": "sym:a.py::caller", "kind": "contains"},
        {"src": "file:b.py", "dst": "sym:b.py::callee", "kind": "contains"},
        {"src": "sym:a.py::caller", "dst": "sym:b.py::callee", "kind": "call"},
        {"src": "file:b.py", "dst": "file:z.py", "kind": "co_edit"},
    ],
}


def _reference_ppr(graph: dict, seeds: dict, alpha: float = 0.85, iters: int = 200) -> dict:
    """Dense textbook PPR over the same bidirectional, kind-weighted edges."""
    ids = list(graph["nodes"])
    ix = {n: i for i, n in enumerate(ids)}
    n = len(ids)
    w = np.zeros((n, n))
    for e in graph["edges"]:
        s, d = ix[e["src"]], ix[e["dst"]]
        fwd, back = EDGE_WEIGHTS.get(e["kind"], (1.0, 0.5))
        scale = min(float(e.get("weight", 1.0)), 3.0)
        w[s, d] += fwd * scale
        w[d, s] += back * scale
    p = np.zeros(n)
    for node, weight in seeds.items():
        p[ix[node]] = weight
    p /= p.sum()
    out = w.sum(axis=1)
    r = p.copy()
    for _ in range(iters):
        nxt = np.zeros(n)
        for i in range(n):
            if out[i] > 0:
                nxt += r[i] * w[i] / out[i]
            else:
                nxt += r[i] * p
        r = alpha * nxt + (1 - alpha) * p
    return dict(zip(ids, r, strict=True))


class TestPersonalizedPageRank:
    def test_matches_a_dense_reference(self):
        rng = np.random.default_rng(7)
        ids = [f"n{i}" for i in range(40)]
        kinds = ["import", "call", "co_edit", "contains"]
        edges = []
        for _ in range(90):
            s, d = rng.choice(36, size=2, replace=False)  # n36..n39 stay isolated
            edges.append(
                {
                    "src": ids[s],
                    "dst": ids[d],
                    "kind": kinds[int(rng.integers(4))],
                    "weight": int(rng.integers(1, 6)),
                }
            )
        graph = {"nodes": {i: {} for i in ids}, "edges": edges}
        seeds = {"n0": 2.0, "n5": 1.0, "n38": 1.0}  # includes an isolated seed
        got = personalized_pagerank(graph, seeds, iters=200)
        want = _reference_ppr(graph, seeds)
        assert max(abs(got[k] - want[k]) for k in ids) < 1e-8

    @pytest.mark.parametrize("iters", [1, 3, 50])
    def test_scores_are_a_distribution_at_every_iteration(self, iters):
        scores = personalized_pagerank(MINI_GRAPH, {"A": 1.0}, iters=iters, tol=0.0)
        assert abs(sum(scores.values()) - 1.0) < 1e-12
        assert all(v >= 0 for v in scores.values())

    def test_relevance_flows_to_callers_and_containing_files(self):
        scores = personalized_pagerank(CODE_GRAPH, {"sym:b.py::callee": 1.0})
        assert scores["sym:a.py::caller"] > 0
        assert scores["file:b.py"] > 0
        assert scores["file:b.py"] > scores["file:a.py"] > 0

    def test_co_edit_is_symmetric(self):
        forward = personalized_pagerank(CODE_GRAPH, {"file:b.py": 1.0})["file:z.py"]
        backward = personalized_pagerank(CODE_GRAPH, {"file:z.py": 1.0})["file:b.py"]
        assert forward > 0 and backward > 0

    def test_heavier_edge_gets_more_mass(self):
        graph = {
            "nodes": {"s": {}, "often": {}, "once": {}},
            "edges": [
                {"src": "s", "dst": "often", "kind": "co_edit", "weight": 3},
                {"src": "s", "dst": "once", "kind": "co_edit", "weight": 1},
            ],
        }
        scores = personalized_pagerank(graph, {"s": 1.0})
        assert scores["often"] > scores["once"]

    def test_empty_graph(self):
        assert personalized_pagerank({"nodes": {}, "edges": []}, {"A": 1.0}) == {}

    def test_isolated_seed_keeps_its_mass(self):
        graph = {"nodes": {"X": {}, "Y": {}}, "edges": []}
        assert personalized_pagerank(graph, {"X": 1.0}) == {"X": 1.0, "Y": 0.0}

    def test_unknown_seeds_fall_back_to_uniform(self):
        scores = personalized_pagerank(MINI_GRAPH, {"nope": 1.0})
        assert abs(sum(scores.values()) - 1.0) < 1e-12 and all(v > 0 for v in scores.values())

    def test_large_sparse_graph_does_not_need_a_dense_matrix(self):
        n = 60_000  # a dense n×n float64 matrix would be ~29 GB
        graph = {
            "nodes": {f"n{i}": {} for i in range(n)},
            "edges": [{"src": f"n{i}", "dst": f"n{i + 1}", "kind": "call"} for i in range(n - 1)],
        }
        scores = personalized_pagerank(graph, {"n0": 1.0}, iters=5)
        assert abs(sum(scores.values()) - 1.0) < 1e-9
        assert sum(scores[f"n{i}"] for i in range(6)) > 0.999  # 5 steps reach n5
        assert scores["n6"] == 0.0


class TestTokenize:
    def test_camel_snake_and_path_parts_are_split(self):
        assert tokenize("DatabaseConnection") == {"databas", "connect"}
        assert tokenize("parse_tree") == tokenize("parseTree") == {"pars", "tre"}
        assert tokenize("HTTPServer.handle_request") == {"http", "serv", "handl", "request"}
        assert tokenize("utils/rate_limiter.py") == tokenize("util RateLimiter")

    @pytest.mark.parametrize(
        "a,b",
        [
            ("connections", "connect"),
            ("connecting", "connection"),
            ("queries", "query"),
            ("validated", "validates"),
            ("limiter", "limiting"),
            ("classes", "class"),
        ],
    )
    def test_inflections_share_a_stem(self, a, b):
        assert stem(a) == stem(b)

    def test_distinct_words_keep_distinct_stems(self):
        assert stem("debug") != stem("db") and stem("status") != stem("stat")

    def test_accents_are_folded(self):
        assert tokenize("café módulo") == tokenize("cafe modulo")

    def test_compound_identifier_is_also_one_token(self):
        assert word_tokens("get_user") == ("get", "user", "=get_user")
        assert "=getuser" in count_tokens("getUser()")

    def test_encoded_data_is_not_indexed(self):
        assert count_tokens("AKIA1234567890123456 f3a9b8c7d6e5f4a3b2c1") == {}

    def test_glue_words_and_single_letters_are_dropped(self):
        assert tokenize("in the module a x") == set()


def _project(tmp_path, files: dict[str, str]) -> CodeGraph:
    write_files(tmp_path, files)
    return CodeGraph.from_dict(build_graph(tmp_path, pkg_root="p"))


def _ranking(graph, query: str, **options) -> list[str]:
    return [r["node_id"].removeprefix("file:") for r in hybrid_retrieve(query, graph, **options)["results"]]


class TestLexicalRanking:
    def test_words_in_a_function_body_are_found(self, tmp_path):
        graph = _project(
            tmp_path,
            {
                "a.py": "def run(job):\n    raise TimeoutError('worker heartbeat lost')\n",
                "b.py": "def run(job):\n    return job\n",
                "c.py": "X = 1\n",
            },
        )
        assert _ranking(graph, "worker heartbeat lost")[0] == "a.py"

    def test_name_match_outranks_mention(self, tmp_path):
        graph = _project(
            tmp_path,
            {
                "a.py": "def helper():\n    # used by the scheduler\n    pass\n",
                "b.py": "class Scheduler:\n    pass\n",
                "c.py": "def other(): pass\n",
            },
        )
        assert _ranking(graph, "scheduler")[0] == "b.py"

    def test_quoted_identifier_points_at_its_definition(self, tmp_path):
        uses = "from m import load_plan\n" + "load_plan()\n" * 30
        graph = _project(
            tmp_path, {"m.py": "def load_plan(): pass\n", "u1.py": uses, "u2.py": uses, "z.py": "x = 1\n"}
        )
        assert _ranking(graph, "load_plan fails on empty input")[0] == "m.py"

    @pytest.mark.parametrize(
        "query",
        [
            'Traceback:\n  File "/usr/lib/python3/site-packages/pkg/deep/quiet.py", line 3, in f',
            "it breaks in pkg/deep/quiet.py",
            "it breaks in .\\\\pkg\\\\deep\\\\quiet.py",
            "calling pkg.deep.quiet.f() breaks",
        ],
    )
    def test_path_or_module_in_the_query_lifts_the_file(self, tmp_path, query):
        files = {f"pkg/noise{i}.py": "def breaks(): 'it breaks calling line file'\n" for i in range(12)}
        graph = _project(tmp_path, {**files, "pkg/deep/quiet.py": "def f(): pass\n"})
        assert _ranking(graph, query)[0] == "pkg/deep/quiet.py"

    def test_code_ranks_above_its_tests_unless_asked_for(self, tmp_path):
        graph = _project(
            tmp_path,
            {
                "cart.py": "def total(): pass\n",
                "tests/test_cart.py": "def test_cart_total(): 'cart total cart total'\n",
                "x.py": "",
                "y.py": "",
            },
        )
        assert _ranking(graph, "cart total is wrong")[0] == "cart.py"
        assert _ranking(graph, "test_cart_total is flaky")[0] == "tests/test_cart.py"

    def test_first_line_weighs_more_than_the_rest(self, tmp_path):
        files = {"billing.py": "def invoice(): pass\n", "mailer.py": "def deliver(): pass\n", "z.py": ""}
        graph = _project(tmp_path, files)
        assert _ranking(graph, "invoice\n\nseen while mail deliver ran")[0] == "billing.py"

    def test_task_words_do_not_match_on_their_own(self, tmp_path):
        graph = _project(tmp_path, {"a.py": "def add_item(): pass\n", "cart.py": "x = 1\n", "b.py": ""})
        assert _ranking(graph, "fix add to cart")[0] == "cart.py"

    def test_other_languages_are_found_by_content(self, tmp_path):
        graph = _project(
            tmp_path, {"main.go": "package main\nfunc ReapZombies() {}\n", "a.py": "", "b.py": ""}
        )
        assert _ranking(graph, "zombies are not reaped") == ["main.go"]

    def test_index_round_trips_through_json(self, sample_graph):
        nodes = sample_graph["nodes"]
        stored = LexicalIndex.from_dict(json.loads(json.dumps(sample_graph["lex"])), nodes)
        assert stored is not None
        query = Query("validate_email")
        best = np.argmax(stored.text_scores(query))
        assert stored.documents[best] == "file:utils/helpers.py"

    @pytest.mark.parametrize(
        "damage",
        [
            {"v": 1},
            {"n": 99},
            {"docs": "////"},
            {"weights": ""},
            {"starts": "not base64!"},
            {"vocabulary": "one two"},
            {"vocabulary": 5},
        ],
    )
    def test_damaged_index_is_ignored_not_trusted(self, sample_graph, damage):
        assert LexicalIndex.from_dict({**sample_graph["lex"], **damage}, sample_graph["nodes"]) is None
        graph = {**sample_graph, "lex": {**sample_graph["lex"], **damage}}
        assert _ranking(graph, "validate_email")[0] == "utils/helpers.py"


OWN_SOURCES = Path(__file__).resolve().parent.parent / "src"

SMALL_TALK = """hello|hi there|thanks, looks good|ok do it|yes please|commit and push|push it|clean up the code
make it faster|fix the bug|fix this|it is still broken, try again|run the tests|what is the weather in Paris
write a poem about spring|undo the last change|why did you do that?|continue|great work|summarize what you did
merge to main|please review this|can you explain that again?|that is not what I meant|improve performance
book a table for two tonight|what time is it in Tokyo|refactor this to be more readable|next step""".replace(
    "\n", "|"
).split("|")

ABOUT_CKG = [
    ("pagerank restarts from the wrong files", "ckg/retrieval/pagerank.py"),
    ("validate_graph accepts negative lines", "ckg/graph/builder.py"),
    ("tsconfig", "ckg/graph/typescript.py"),
    ("bulk commits still produce co-edit pairs", "ckg/graph/history.py"),
    ("fix `power_iteration`", "ckg/retrieval/pagerank.py"),
]


class TestRelevanceGate:
    @pytest.fixture(scope="class")
    def own_graph(self) -> CodeGraph:
        return CodeGraph.from_dict(build_graph(OWN_SOURCES, pkg_root="src"))

    @pytest.mark.parametrize("prompt", SMALL_TALK)
    def test_small_talk_and_chores_get_nothing(self, own_graph, prompt):
        assert _ranking(own_graph, prompt) == []

    @pytest.mark.parametrize("prompt,expected", ABOUT_CKG)
    def test_short_prompts_about_the_code_get_the_file(self, own_graph, prompt, expected):
        assert expected in _ranking(own_graph, prompt)[:3]


class TestHybridRetrieve:
    def test_works_on_a_graph_without_an_index(self):
        result = hybrid_retrieve("validate email", MINI_GRAPH, hops=2)
        assert result["method"] == "memory"
        assert result["anchors"][0] == "B"
        ranked = [r["node_id"] for r in result["results"]]
        assert ranked.index("B") < ranked.index("D")

    def test_scores_descend(self, sample_graph):
        scores = [r["score"] for r in hybrid_retrieve("database order", sample_graph)["results"]]
        assert len(scores) > 1 and scores == sorted(scores, reverse=True)

    @pytest.mark.parametrize("query", ["zzqx plugh", "", "in the module", "   \n"])
    def test_query_about_nothing_returns_nothing(self, sample_graph, query):
        result = hybrid_retrieve(query, sample_graph)
        assert result["results"] == [] and result["anchors"] == []
        assert result["method"] == "memory (no match)"

    def test_stray_shared_word_is_not_a_match(self, tmp_path):
        files = {f"m{i}.py": f"def step{i}(): 'paris'\n" for i in range(3)}
        graph = _project(tmp_path, {**files, "z.py": ""})
        assert _ranking(graph, "best museums restaurants hotels near paris france") == []

    def test_empty_graph(self):
        assert hybrid_retrieve("anything", {"nodes": {}, "edges": []})["results"] == []

    def test_neighbours_of_a_match_are_ranked_too(self, tmp_path):
        graph = _project(
            tmp_path,
            {
                "parser.py": "from lexer import scan\ndef parse_expression(): return scan()\n",
                "lexer.py": "def scan(): pass\n",
                "other.py": "def nothing(): pass\n",
            },
        )
        scores = hybrid_retrieve("parse expression", graph)["file_scores"]
        assert scores["file:parser.py"] > scores["file:lexer.py"] > scores.get("file:other.py", 0.0)

    def test_symbols_are_ranked_inside_each_file(self, sample_pkg_path, sample_graph):
        result = hybrid_retrieve("sanitize input", sample_graph, root=sample_pkg_path)
        best = result["results"][0]
        assert best["node_id"] == "file:utils/helpers.py"
        assert best["symbols"][0]["name"] == "sanitize_input" and best["symbols"][0]["line"] > 0

    def test_function_is_found_by_what_its_body_says(self, tmp_path):
        source = "def first():\n    return 1\n\ndef second():\n    raise ValueError('quota exceeded')\n"
        graph = _project(tmp_path, {"m.py": source, "n.py": "", "o.py": ""})
        symbols = hybrid_retrieve("quota exceeded", graph, root=tmp_path)["results"][0]["symbols"]
        assert [s["name"] for s in symbols] == ["second"]

    def test_graph_file_cannot_point_outside_the_project(self, tmp_path):
        (tmp_path / "secret.py").write_text("def x():\n    hunter = 2\n")
        nodes = {
            "file:../secret.py": {"text": "hunter"},
            "sym:../secret.py::x": {"text": "def x()", "line": 1, "end": 2},
        }
        (tmp_path / "proj").mkdir()
        result = hybrid_retrieve("hunter", {"nodes": nodes, "edges": []}, root=tmp_path / "proj")
        assert result["results"][0]["symbols"] == []

    def test_top_k_and_k_anchor_zero(self, sample_graph):
        assert hybrid_retrieve("validate email", sample_graph, top_k=0)["results"] == []
        assert hybrid_retrieve("validate email", sample_graph, k_anchor=0)["anchors"] == []

    def test_result_order_does_not_depend_on_hash_seed(self, tmp_path):
        script = (
            "import json\n"
            "from ckg.retrieval.hybrid import hybrid_retrieve\n"
            "nodes = {'file:hub.py': {'text': 'hub order'}}\n"
            "nodes.update({f'file:L{i}.py': {'text': ''} for i in range(12)})\n"
            "edges = [{'src': 'file:hub.py', 'dst': f'file:L{i}.py', 'kind': 'import'} for i in range(12)]\n"
            "r = hybrid_retrieve('order', {'nodes': nodes, 'edges': edges}, top_k=6)\n"
            "print(json.dumps([x['node_id'] for x in r['results']]))\n"
        )
        outputs = {
            subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PYTHONHASHSEED": seed},
            ).stdout
            for seed in ("0", "1", "42")
        }
        assert len(outputs) == 1 and json.loads(outputs.pop())[0] == "file:hub.py"


SEMANTIC_GRAPH = {
    "nodes": {
        "file:gate.py": {"id": "file:gate.py", "text": "Rate limiting middleware for HTTP requests"},
        "file:db.py": {"id": "file:db.py", "text": "Database connection pool"},
        "file:log.py": {"id": "file:log.py", "text": "Logging setup"},
    },
    "edges": [
        {"src": "file:gate.py", "dst": "file:db.py", "kind": "import"},
        {"src": "file:gate.py", "dst": "file:log.py", "kind": "import"},
    ],
}


def _fake_embed(texts: list[str]) -> np.ndarray:
    """Deterministic concept vectors: rate-limiting, database, logging."""
    concepts = (
        ("rate", "limit", "throttle", "traffic", "request"),
        ("database", "connection", "pool", "sql"),
        ("log", "logging"),
    )
    out = []
    for text in texts:
        lower = text.lower()
        out.append([1.0 if any(word in lower for word in words) else 0.0 for words in concepts])
    return np.asarray(out, dtype=np.float32)


class TestSemanticFallback:
    @pytest.fixture
    def fake_backend(self, monkeypatch):
        import ckg.retrieval.semantic as semantic_module

        monkeypatch.setattr(semantic_module, "_backend", lambda: ("fake", _fake_embed))

    def _graph(self) -> dict:
        graph = {
            "nodes": {nid: dict(node) for nid, node in SEMANTIC_GRAPH["nodes"].items()},
            "edges": list(SEMANTIC_GRAPH["edges"]),
        }
        graph["sem"] = build_semantic_index(graph["nodes"], embed_fn=_fake_embed, model="fake")
        return graph

    def test_index_round_trips_through_the_graph_file(self):
        graph = self._graph()
        index = json.loads(json.dumps(graph["sem"]))
        seeds = semantic_seeds(
            "throttle traffic",
            graph["nodes"],
            index,
            embed_fn=_fake_embed,
            model="fake",
        )
        assert list(seeds) == ["file:gate.py"]

    def test_fallback_runs_when_lexical_finds_nothing(self, fake_backend):
        result = hybrid_retrieve("throttle traffic", self._graph())
        assert result["semantic"] is True
        assert result["anchors"] == ["file:gate.py"]
        assert result["method"] == "memory, semantic"
        assert result["results"][0]["node_id"] == "file:gate.py"

    def test_fallback_can_be_disabled(self):
        result = hybrid_retrieve("throttle traffic", self._graph(), semantic=False)
        assert result["results"] == [] and result["semantic"] is False
        assert result["method"] == "memory (no match)"

    def test_lexical_anchor_wins_over_semantic(self):
        result = hybrid_retrieve("database connection", self._graph())
        assert result["semantic"] is False
        assert result["anchors"][0] == "file:db.py"

    def test_index_for_another_graph_is_ignored(self):
        graph = {"nodes": MINI_GRAPH["nodes"], "edges": MINI_GRAPH["edges"], "sem": self._graph()["sem"]}
        result = hybrid_retrieve("throttle traffic", graph)
        assert result["results"] == [] and result["semantic"] is False

    def test_no_backend_means_no_index(self):
        assert build_semantic_index(SEMANTIC_GRAPH["nodes"]) is None


class TestNeighborhood:
    def _chain(self) -> CodeGraph:
        nodes = {f"file:{n}.py": {"text": ""} for n in "abcd"}
        edges = [
            {"src": "file:a.py", "dst": "file:b.py", "kind": "import"},
            {"src": "file:c.py", "dst": "file:b.py", "kind": "import"},
            {"src": "file:c.py", "dst": "file:d.py", "kind": "import"},
        ]
        return CodeGraph.from_dict({"nodes": nodes, "edges": edges})

    def test_hops_follow_edges_in_both_directions(self):
        graph = self._chain()
        assert neighborhood(graph, ["file:a.py"], hops=1) == {"file:a.py", "file:b.py"}
        assert neighborhood(graph, ["file:a.py"], hops=2) == {"file:a.py", "file:b.py", "file:c.py"}


class TestPgqPath:
    def test_matched_neighbourhood_limits_the_graph_score(self, sample_graph, monkeypatch):
        calls = []

        def fake(mem, *, anchors, domain, hops, graph_name):
            calls.append((tuple(anchors), domain, hops, graph_name))
            return [{"neighbor": "sym:core.py::process_order", "hops": 1}, {"neighbor": "gone", "hops": 1}]

        monkeypatch.setattr("ckg.storage.oracle_pgq.match_neighborhood_bulk", fake)
        result = hybrid_retrieve(
            "sanitize input", sample_graph, mem=object(), domain="d", graph_name="g", k_anchor=1
        )
        assert calls == [(("file:utils/helpers.py",), "d", 2, "g")]  # one database call for all anchors
        assert result["method"] == "pgq"
        assert result["file_scores"]["file:core.py"] > 0

    @pytest.mark.parametrize(
        "error,reason",
        [
            ("", "RuntimeError"),
            (
                "ORA-00942: table or view does not exist\nHelp: https://x",
                "table or view does not exist; run 'ckg load' to store the graph",
            ),
        ],
    )
    def test_database_error_falls_back_to_memory_and_says_why(self, sample_graph, monkeypatch, error, reason):
        def boom(*a, **k):
            raise RuntimeError(error) if error else RuntimeError()

        monkeypatch.setattr("ckg.storage.oracle_pgq.match_neighborhood_bulk", boom)
        result = hybrid_retrieve("sanitize input", sample_graph, mem=object(), domain="d")
        assert result["method"] == f"memory (pgq unavailable: {reason})"
        assert result["results"]
