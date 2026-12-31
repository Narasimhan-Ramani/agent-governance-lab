from docs_drift.check_docs import find_drift, main


def make_repo(tmp_path, md, py):
    (tmp_path / "mod.py").write_text(py, encoding="utf-8")
    (tmp_path / "README.md").write_text(md, encoding="utf-8")
    return tmp_path


def test_removed_function_is_reported(tmp_path):
    repo = make_repo(tmp_path, "Calls `_call_domain_agent()` per domain.\n",
                     "def collect():\n    pass\n")
    drift = find_drift(repo)
    assert [(p.name, n, name) for p, n, name in drift] == [("README.md", 1, "_call_domain_agent")]


def test_existing_function_and_method_paths_pass(tmp_path):
    repo = make_repo(tmp_path, "Use `collect()` or `store.Store.sweep(older_than=30)`.\n",
                     "def collect():\n    pass\nclass Store:\n    def sweep(self):\n        pass\n")
    assert find_drift(repo) == []


def test_plain_backticks_without_call_are_ignored(tmp_path):
    repo = make_repo(tmp_path, "Set `HOST` and edit `durable.py`.\n", "x = 1\n")
    assert find_drift(repo) == []


def test_allowlist_skips_external_calls(tmp_path):
    repo = make_repo(tmp_path, "We call `json.dumps()` here.\n", "x = 1\n")
    assert find_drift(repo) != []
    assert find_drift(repo, {"dumps"}) == []


def test_cli_exit_codes(tmp_path, capsys):
    repo = make_repo(tmp_path, "`gone()`\n", "def here():\n    pass\n")
    assert main([str(repo)]) == 1
    assert "gone" in capsys.readouterr().out
    assert main([str(repo), "--allow", "gone"]) == 0
