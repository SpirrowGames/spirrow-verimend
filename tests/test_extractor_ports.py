"""ports: port numbers where their context says they are ports."""

from verimend.collector.extractors import ports

PY = '''
"""Talks to http://localhost:7300 -- a docstring, not configuration."""
import os

port: int = 8004
MCP_PORT = int(os.environ.get("X_MCP_PORT", "8114"))
LEXORA_URL = "http://localhost:8001/v1"
timeout = 8000
report_interval = 3600
transport = 9999


def serve(host="0.0.0.0", listen_port=8118):
    uvicorn.run(app, port=8117)
    cfg.get("port", 8113)
    getattr(settings, "mcp_port", 8116)
    run(port=80)

BANNER = """
first line
see http://127.0.0.1:8120/health
"""
'''

TEXT = """
# PORT=1111 is a comment
MAGICKIT_PORT=8113
url: "http://localhost:8110"
exec uvicorn app --host 127.0.0.1 --port 8113
bind 0.0.0.0:8443
report: 5000
--transport 6000
"""


def _hits(tree):
    return sorted((f.path, f.line, f.content["port"], f.content["via"]) for f in ports.extract(tree))


def test_python_contexts(make_tree) -> None:
    hits = [(line, port, via) for _, line, port, via in _hits(make_tree({"app.py": PY}))]

    assert hits == [
        (4, 8004, "assign"),
        (5, 8114, "assign"),
        (6, 8001, "url"),
        (12, 8118, "default"),
        (13, 8117, "keyword"),
        (14, 8113, "lookup"),
        (15, 8116, "lookup"),
        (20, 8120, "url"),  # line of the match inside the multi-line string
    ]


def test_text_file_contexts(make_tree) -> None:
    hits = [(line, port, via) for _, line, port, via in _hits(make_tree({".env.example": TEXT}))]

    assert hits == [
        (2, 8113, "key_value"),
        (3, 8110, "url"),
        (4, 8113, "flag"),
        (5, 8443, "host_port"),
    ]


def test_context_is_the_source_line(make_tree) -> None:
    facts = list(ports.extract(make_tree({"start.sh": "exec uvicorn app --port 8113\n"})))

    assert [f.content for f in facts] == [
        {"extractor": "ports", "port": 8113, "via": "flag", "context": "exec uvicorn app --port 8113"}
    ]
    assert facts[0].source_kind == "file"


def test_markdown_and_unknown_files_are_not_read(make_tree) -> None:
    tree = make_tree({"README.md": "Runs on http://localhost:8004\n", "notes.txt": "port: 8004\n"})
    assert list(ports.extract(tree)) == []


# -- key_path: the YAML owner path (T-verimend-port-fact-owner) ---------------


def _key_paths(make_tree, files):
    return sorted(
        (f.path, f.line, f.content["port"], tuple(f.content["key_path"]) if "key_path" in f.content else None)
        for f in ports.extract(make_tree(files))
    )


SERVICES = """\
services:
  lexora:
    url: "http://localhost:8110"
  prismind:
    url: http://localhost:8112/v1
mcp:
  port: 8114
digest:
  gpu_metrics_url: "http://localhost:8119"
"""


def test_services_url_carries_its_owner_path(make_tree) -> None:
    assert _key_paths(make_tree, {"config.yaml": SERVICES}) == [
        ("config.yaml", 3, 8110, ("services", "lexora", "url")),
        ("config.yaml", 5, 8112, ("services", "prismind", "url")),
        ("config.yaml", 7, 8114, None),  # mcp.port: not the services.<name>.url form
        ("config.yaml", 9, 8119, None),  # the stale-01 c2 shape
    ]


def test_unsupported_facts_have_no_key_path_field(make_tree) -> None:
    facts = list(ports.extract(make_tree({"config.yaml": "mcp:\n  port: 8114\n", "a.env": "PORT=8113\n"})))
    assert facts and all("key_path" not in f.content for f in facts)


def test_wrong_depth_or_not_at_root_is_not_bound(make_tree) -> None:
    text = (
        "services:\n  lexora:\n    nested:\n      url: http://localhost:8110\n"
        "other:\n  services:\n    lexora:\n      url: http://localhost:8111\n"
        "services2:\n  lexora:\n    port: 8112\n"
    )
    assert [kp for *_, kp in _key_paths(make_tree, {"c.yml": text})] == [None, None, None]


def test_port_and_host_leaves_are_not_bound(make_tree) -> None:
    text = "services:\n  lexora:\n    port: 8110\n  prismind:\n    host: localhost:8112\n"
    assert [kp for *_, kp in _key_paths(make_tree, {"c.yaml": text})] == [None, None]


def test_redirect_url_in_query_is_not_the_endpoint(make_tree) -> None:
    text = 'services:\n  alpha:\n    url: "http://localhost:8110/?redirect=http://localhost:8112"\n'
    assert _key_paths(make_tree, {"c.yaml": text}) == [
        ("c.yaml", 3, 8110, ("services", "alpha", "url")),
        ("c.yaml", 3, 8112, None),
    ]


def test_url_without_explicit_authority_port_is_not_bound(make_tree) -> None:
    text = 'services:\n  alpha:\n    url: "http://localhost/x?port=8110"\n'
    text += "  beta:\n    url: http://localhost:8111 # was http://localhost:8112\n"
    assert [(line, p, kp) for _, line, p, kp in _key_paths(make_tree, {"c.yaml": text})] == [
        (3, 8110, None),  # a port= in the query, not the authority
        (5, 8111, ("services", "beta", "url")),
        (5, 8112, None),  # a URL in a trailing comment is not the value
    ]


def test_flow_style_with_two_values_on_one_line_is_not_bound(make_tree) -> None:
    distinct = 'services: {alpha: {url: "http://localhost:8110"}, beta: {url: "http://localhost:8112"}}\n'
    same = 'services: {alpha: {url: "http://localhost:8110"}, beta: {url: "http://localhost:8110"}}\n'
    assert [kp for *_, kp in _key_paths(make_tree, {"a.yaml": distinct, "b.yaml": same})] == [None, None, None]


def test_flow_style_with_one_value_on_the_line_is_bound(make_tree) -> None:
    # The single-value rule counts scalar values, not mapping keys.
    text = 'services: {alpha: {url: "http://localhost:8110"}}\n'
    assert _key_paths(make_tree, {"a.yaml": text}) == [("a.yaml", 1, 8110, ("services", "alpha", "url"))]


def test_duplicate_keys_or_unparsable_yaml_bind_nothing(make_tree) -> None:
    dup = "services:\n  alpha:\n    url: http://localhost:8110\n  alpha:\n    url: http://localhost:8111\n"
    broken = "services:\n  alpha:\n    url: http://localhost:8110\n  - [\n"
    assert [kp for *_, kp in _key_paths(make_tree, {"a.yaml": dup, "b.yaml": broken})] == [None, None, None]


def test_python_assignments_never_carry_a_key_path(make_tree) -> None:
    # msg-991's three examples: none of them names the owning service.
    py = (
        'uplink = Service("downlink", port=6234)\n'
        "client = connect(port=8113)\n"
        'base_url = "http://localhost:8113"\n'
    )
    facts = list(ports.extract(make_tree({"app.py": py})))
    assert len(facts) == 3 and all("key_path" not in f.content for f in facts)
