import contextlib
import hashlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch


DEFAULT_SCRIPT = Path(__file__).resolve().parents[1] / "brew-age-gate"
if not DEFAULT_SCRIPT.exists():
    DEFAULT_SCRIPT = Path(__file__).with_name("brew-age-gate")
if not DEFAULT_SCRIPT.exists():
    DEFAULT_SCRIPT = Path("~/Documents/personal_configs/brew_config/brew-age-gate").expanduser()
if not DEFAULT_SCRIPT.exists():
    DEFAULT_SCRIPT = Path("~/.local/bin/brew-age-gate").expanduser()
SCRIPT = Path(os.environ.get("BREW_AGE_GATE_TEST_SCRIPT", str(DEFAULT_SCRIPT)))
loader = importlib.machinery.SourceFileLoader("brew_age_gate_under_test", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
gate_module = importlib.util.module_from_spec(spec)
loader.exec_module(gate_module)


def formula(name, **changes):
    item = {"_brew_age_gate_kind": "formula", "name": name, "full_name": name,
            "tap": "homebrew/core", "ruby_source_path": "Formula/" + name + ".rb",
            "tap_git_head": "a" * 40, "ruby_source_checksum": {"sha256": hashlib.sha256(name.encode()).hexdigest()},
            "versions": {"stable": "1.0"}, "build_dependencies": [], "dependencies": [], "installed": [], "outdated": False}
    item.update(changes)
    for rec in item.get("installed") or []:
        if isinstance(rec, dict):
            rec.setdefault("runtime_dependencies", [])
            rec.setdefault("used_options", [])
    return item


def concurrent_save(path, barrier, index):
    cache = gate_module.JsonCache(path)
    cache.set(str(index), {"index": index})
    barrier.wait(timeout=10)
    cache.save()


class GateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("BREW_AGE_GATE_")}
        environment.update({"HOME": str(self.root), "BREW_AGE_GATE_JOURNAL_DIR": str(self.root / "journals"),
                            "BREW_AGE_GATE_LOCK_FILE": str(self.root / "session.lock"),
                            "BREW_AGE_GATE_ROLLBACK_DIR": str(self.root / "quarantine"),
                            "GH_TOKEN": "", "GITHUB_TOKEN": "", "PATH": "/usr/bin:/bin",
                            "https_proxy": "http://127.0.0.1:9", "no_proxy": "",
                            "BREW_AGE_GATE_VERSIONED_CACHE": str(self.root / "versioned.json"),
                            "BREW_AGE_GATE_SEEN_CACHE": str(self.root / "seen.json"),
                            "BREW_AGE_GATE_INFO_CACHE": str(self.root / "info.json"),
                            "HOMEBREW_CACHE": str(self.root / "homebrew-cache")})
        self.environment = patch.dict(os.environ, environment, clear=True)
        self.environment.start()
        self.real_brew = patch.object(gate_module, "REAL_BREW", str(self.root / "bin/brew"))
        self.real_brew.start()
        self.addCleanup(self.real_brew.stop)
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.temporary.cleanup)

    def test_declared_conflict_and_no_invented_version_rules(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        gate = gate_module.AgeGate(72 * 3600)
        node = formula("node", versions={"stable": "26"})
        simdjson = formula("simdjson", versions={"stable": "5.1.1"})
        gate.check_compatibility([node, simdjson])
        self.assertFalse(gate.has_blockers())
        node["conflicts_with"] = ["simdjson"]
        with patch.object(gate_module, "run_json", return_value={"formulae": [], "casks": []}):
            gate.check_compatibility([node, simdjson])
        self.assertTrue(gate.has_blockers())
        self.assertIn(node, gate.blocked_items)

    def test_installed_conflict(self):
        gate = gate_module.AgeGate(72 * 3600)
        target = formula("target", conflicts_with=["other"])
        installed = formula("other", installed=[{"version": "1"}])
        with patch.object(gate_module, "run_json", return_value={"formulae": [installed]}):
            gate.check_compatibility([target])
        self.assertTrue(gate.has_blockers())

    def test_environment_passthrough(self):
        os.environ["AUDIT_MARKER"] = "preserved"
        gate_module.prepare_environment(named=True)
        self.assertEqual(os.environ["AUDIT_MARKER"], "preserved")
        self.assertEqual(os.environ["HOMEBREW_NO_AUTO_UPDATE"], "1")
        self.assertEqual(os.environ["HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK"], "1")

    def test_invalid_numeric_configuration(self):
        for value in ["nan", "inf", "-1", "nonsense", "1e308"]:
            with self.subTest(value=value), patch.dict(os.environ, {"BREW_AGE_GATE_HOURS": value}):
                with self.assertRaises(gate_module.GateError):
                    gate_module.min_age_seconds()

    def test_metadata_reuse_and_generation_invalidation(self):
        with patch.object(gate_module, "brew_generation", return_value="generation1"), \
                patch.object(gate_module, "run_json", return_value={"formulae": [formula("one")]}) as lookup:
            first = gate_module.BrewInfo()
            first.load(["one"], "formula")
            first.persistent.save()
            gate_module.BrewInfo().load(["one"], "formula")
            self.assertEqual(lookup.call_count, 1)
        with patch.object(gate_module, "brew_generation", return_value="generation2"), \
                patch.object(gate_module, "run_json", return_value={"formulae": [formula("one")]}) as lookup:
            gate_module.BrewInfo().load(["one"], "formula")
            self.assertEqual(lookup.call_count, 1)

    def test_metadata_cache_disabled(self):
        with patch.dict(os.environ, {"BREW_AGE_GATE_INFO_TTL_SECONDS": "0"}), \
                patch.object(gate_module, "run_json", return_value={"formulae": [formula("one")]}) as lookup:
            first = gate_module.BrewInfo()
            first.load(["one"], "formula")
            first.persistent.save()
            gate_module.BrewInfo().load(["one"], "formula")
            self.assertEqual(lookup.call_count, 2)

    def test_cache_corruption_and_unwritable_path(self):
        path = self.root / "bad.json"
        for raw in ["{", "[]", '{"bad": null}']:
            path.write_text(raw)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gate_module.JsonCache(path).data, {})
        blocked = self.root / "not-directory"
        blocked.write_text("x")
        with contextlib.redirect_stderr(io.StringIO()):
            cache = gate_module.JsonCache(blocked / "cache.json")
            cache.set("one", {})
            cache.save()

    def test_concurrent_cache_saves_merge(self):
        path = self.root / "concurrent.json"
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(6)
        workers = [context.Process(target=concurrent_save, args=(path, barrier, i)) for i in range(6)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(len(json.loads(path.read_text())), 6)

    def test_first_seen_merge_keeps_earliest_observation(self):
        older = gate_module.FirstSeenCache()
        newer = gate_module.FirstSeenCache()
        older.first_seen("same", 1600000100)
        newer.first_seen("same", 1600000200)
        older.save()
        newer.save()
        self.assertEqual(gate_module.FirstSeenCache().first_seen("same", 1600000300)[0], 1600000100)

    def test_versioned_ttl_and_bad_record(self):
        cache = gate_module.VersionedCommitCache()
        now = int(time.time())
        cache.set("fresh", now - 400000, "a"*40, "local tap", now, tap_head="b"*40)
        cache.set("old", now - 32 * 86400, "a"*40, "local tap", now - 31 * 86400, tap_head="b"*40)
        self.assertIsNotNone(cache.get("fresh", now))
        self.assertIsNone(cache.get("old", now))
        cache.save()
        self.assertNotIn("old", json.loads(cache.path.read_text()))
        cache.path.write_text('{"bad": {"timestamp": "invalid"}}')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(gate_module.VersionedCommitCache().get("bad", now))

    def seed_age(self, gate, item, seconds):
        gate.versioned_cache.set(gate_module.versioned_cache_key(item), gate.now - seconds,
                                 "b" * 40, "fixture", gate.now, tap_head=item.get("tap_git_head"))

    def test_dependency_block_propagates_through_installed_parent(self):
        top = formula("top", dependencies=["middle"])
        middle = formula("middle", dependencies=["young"], installed=[{"version": "1.0"}])
        young = formula("young")
        gate = gate_module.AgeGate(72 * 3600)
        for item in [top, middle, young]:
            gate.info._store_item(item)
        self.seed_age(gate, top, 100 * 3600)
        self.seed_age(gate, young, 3600)
        gate.check_initial_items([top])
        self.assertIn(("formula", "top"), gate.blocked_keys)
        self.assertIn(("formula", "middle"), gate.blocked_keys)
        self.assertNotIn(("formula", "middle"), gate.checked)

    def test_current_installed_dependency_is_not_age_checked(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        top = formula("top", dependencies=["current"])
        current = formula("current", installed=[{"version": "1.0"}])
        gate = gate_module.AgeGate(72 * 3600)
        gate.info._store_item(current)
        self.seed_age(gate, top, 100 * 3600)
        gate.check_initial_items([top])
        self.assertFalse(gate.has_blockers())

    def test_build_dependencies_and_cycle(self):
        top = formula("top", build_dependencies=["builder"])
        builder = formula("builder", dependencies=["top"])
        gate = gate_module.AgeGate(72 * 3600, include_build_deps=True)
        for item in [top, builder]:
            gate.info._store_item(item)
        self.seed_age(gate, top, 100 * 3600)
        self.seed_age(gate, builder, 3600)
        self.assertEqual(len(gate.check_initial_items([top])), 2)
        self.assertIn(("formula", "top"), gate.blocked_keys)

    def test_alias_names_resolve(self):
        item = formula("python@3.14", aliases=["python"], oldnames=["python3"])
        info = gate_module.BrewInfo()
        info._store_item(item)
        self.assertEqual(info.load(["python", "python3", "homebrew/core/python"], "formula"), [item] * 3)

    def test_indirect_install_commands_are_blocked(self):
        for args in [["bundle"], ["bundle", "install"], ["bundle", "upgrade"],
                     ["bundle", "list", "--install"], ["exec", "curl"], ["x", "jq"],
                     ["version-install", "jq", "1.0"]]:
            with self.subTest(args=args), self.assertRaises(gate_module.GateError):
                gate_module.main(args)

    def test_read_commands_and_help_pass_through(self):
        for args in [["info", "jq"], ["bundle", "list"], ["install", "--help"],
                     ["--help"], ["reinstall", "-h"]]:
            with self.subTest(args=args), patch.object(gate_module, "exec_brew", return_value=7) as execute:
                self.assertEqual(gate_module.main(args), 7)
                execute.assert_called_once_with(args)

    def test_exec_formulae_are_explicit_and_command_args_untouched(self):
        tokens = ["--formulae=jq,yq", "--", "./script.sh", "--formulae=ignored"]
        self.assertEqual(gate_module.exec_formulae(tokens), ["jq", "yq"])

    def test_head_and_direct_source_blocked(self):
        with self.assertRaises(gate_module.GateError):
            gate_module.main(["install", "--HEAD", "jq"])
        with self.assertRaises(gate_module.GateError):
            gate_module.load_explicit_items(gate_module.BrewInfo(), ["./formula.rb"], set())

    def test_override_hint_shell_quotes_arguments(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            gate_module.review_hint(["install", "some;command"])
        self.assertIn("'some;command'", output.getvalue())

    def test_update_prewarms_after_success_and_preserves_environment(self):
        events = []
        def update(*args, **kwargs):
            events.append("update")
            return subprocess.CompletedProcess(args, 0)
        def outdated(info, options, timeout):
            events.append("metadata")
            return []
        with patch.object(gate_module.subprocess, "run", side_effect=update), \
                patch.object(gate_module, "load_outdated_items", side_effect=outdated), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate_module.main(["update"]), 0)
        self.assertEqual(events, ["update", "metadata"])
        self.assertNotIn("HOMEBREW_NO_AUTO_UPDATE", os.environ)
        self.assertNotIn("BREW_AGE_GATE_MAX_SECONDS", os.environ)

    def test_update_failure_or_disabled_prewarm_skips_metadata(self):
        with patch.object(gate_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 9)), \
                patch.object(gate_module, "AgeGate") as construct:
            self.assertEqual(gate_module.main(["update"]), 9)
            construct.assert_not_called()
        with patch.dict(os.environ, {"BREW_AGE_GATE_PREWARM": "0"}), \
                patch.object(gate_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                patch.object(gate_module, "AgeGate") as construct:
            self.assertEqual(gate_module.main(["update"]), 0)
            construct.assert_not_called()

    def test_prewarm_error_does_not_change_successful_update_exit(self):
        with patch.object(gate_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                patch.object(gate_module, "load_outdated_items", side_effect=gate_module.GateError("fixture timeout")), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(gate_module.main(["update"]), 0)
        self.assertIn("prewarm incomplete", errors.getvalue())

    def test_github_failure_circuits_repo_and_keeps_other_repo_available(self):
        gate = gate_module.AgeGate(72 * 3600)
        with patch.object(gate, "get_github_token", return_value=None), \
                patch.object(gate_module, "urlopen", side_effect=URLError("offline")) as lookup:
            self.assertIsNone(gate.github_commit("one", "repo", "a.rb", None))
            self.assertIsNone(gate.github_commit("one", "repo", "b.rb", None))
            self.assertIsNone(gate.github_commit("two", "repo", "a.rb", None))
            self.assertEqual(lookup.call_count, 2)

    def test_expired_github_token_retries_without_exporting(self):
        gate = gate_module.AgeGate(72 * 3600)
        payload = [{"sha": "c" * 40, "commit": {"committer": {"date": "2020-01-01T00:00:00Z"}}}]
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def read(self): return json.dumps(payload).encode()
        requests = []
        def lookup(request, **kwargs):
            requests.append(request)
            if len(requests) == 1:
                raise HTTPError(request.full_url, 401, "invalid token", {}, None)
            return Response()
        with patch.object(gate, "get_github_token", return_value="fixture-secret"), \
                patch.object(gate_module, "urlopen", side_effect=lookup):
            self.assertIsNotNone(gate.github_commit("one", "repo", "a.rb", None))
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer fixture-secret")
        self.assertIsNone(requests[1].get_header("Authorization"))
        self.assertNotIn("fixture-secret", list(os.environ.values()))

    def test_warm_age_cache_needs_no_api_or_auth(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        gate = gate_module.AgeGate(72 * 3600)
        item = formula("old")
        self.seed_age(gate, item, 100 * 3600)
        with patch.object(gate_module, "urlopen", side_effect=AssertionError("unexpected network")), \
                patch.object(gate, "get_github_token", side_effect=AssertionError("unexpected auth")):
            gate.check_initial_items([item])
        self.assertFalse(gate.has_blockers())

    def test_timeout_saves_completed_queries_and_blocks_only_affected_packages(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        with patch.dict(os.environ, {"BREW_AGE_GATE_GITHUB_WORKERS": "1"}):
            gate = gate_module.AgeGate(72 * 3600)
        old, unknown = formula("old"), formula("unknown")
        def lookup(tap, source, head):
            if source.endswith("old.rb"):
                return gate.now - 100 * 3600, "d" * 40, "fixture"
            raise gate_module.GateError("fixture timeout")
        with patch.object(gate, "last_source_commit", side_effect=lookup):
            gate.check_initial_items([old, unknown])
        stored = json.loads(gate.versioned_cache.path.read_text())
        self.assertIn(gate_module.versioned_cache_key(old), stored)
        self.assertNotIn(("formula", "old"), gate.blocked_keys)
        self.assertIn(("formula", "unknown"), gate.blocked_keys)

    def test_zero_per_call_timeout_still_obeys_total_budget(self):
        gate = gate_module.AgeGate(72 * 3600)
        gate.deadline = time.monotonic() + 0.05
        with patch.dict(os.environ, {"BREW_AGE_GATE_GITHUB_TIMEOUT": "0"}):
            timeout = gate.timeout_for("BREW_AGE_GATE_GITHUB_TIMEOUT", 5)
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 0.05)

    def test_local_arrival_time_overrides_backdated_commit_even_on_cache_hit(self):
        item = formula("local", tap="owner/custom", full_name="owner/custom/local")
        tap = self.root / "Library/Taps/owner/homebrew-custom"
        source = tap / item["ruby_source_path"]
        source.parent.mkdir(parents=True)
        source.write_text("local formula fixture")
        import hashlib
        item["ruby_source_checksum"] = {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, item, 100 * 3600)
        gate.check_initial_items([item])
        self.assertIn(("formula", "owner/custom/local"), gate.blocked_keys)
        self.assertTrue(any("local file arrival" in message for message in gate.age_violations))

    def make_cli(self, formulae=None, casks=None, **changes):
        executable = self.root / "bin/brew"
        executable.parent.mkdir(exist_ok=True)
        executable.write_text(Path(__file__).with_name("fake_brew.py").read_text())
        executable.chmod(0o755)
        fixture = {"formulae": formulae or [], "casks": casks or []}
        fixture.update(changes)
        path = self.root / "fixture.json"
        path.write_text(json.dumps(fixture))
        os.environ.update({"BREW_AGE_GATE_REAL_BREW": str(executable), "BREW_GATE_FIXTURE": str(path),
                           "BREW_GATE_LOG": str(self.root / "commands.jsonl"), "BREW_GATE_MARKER": "preserved",
                           "PATH": str(executable.parent) + ":/usr/bin:/bin", "GH_TOKEN": "", "GITHUB_TOKEN": "",
                           "https_proxy": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "no_proxy": ""})
        return fixture

    def cli(self, *args):
        return subprocess.run(["/usr/bin/python3", str(SCRIPT)] + list(args), text=True,
                              capture_output=True, env=os.environ.copy(), timeout=15)

    def commands(self):
        path = self.root / "commands.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_cli_all_pass_and_real_metadata_cache_reused(self):
        target = formula("old")
        self.make_cli([target])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, target, 100 * 3600)
        gate.versioned_cache.save()
        first = self.cli("install", "old")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.cli("install", "old")
        self.assertEqual(second.returncode, 0, second.stderr)
        info = [item for item in self.commands() if item["args"][0] == "info" and "--installed" not in item["args"]]
        # The first write changed Cellar. Re-read after generation invalidation.
        self.assertEqual(len(info), 2)
        installs = [item for item in self.commands() if item["args"][0] == "install"]
        self.assertEqual(len(installs), 2)
        self.assertTrue(all(item["auto_update"] == "1" and item["dependents"] == "1"
                            and item["marker"] == "preserved" for item in installs))

    def test_cli_partial_upgrade_disambiguates_same_name_cask(self):
        old = {"_brew_age_gate_kind": "cask", "token": "docker", "full_token": "docker", "tap": "homebrew/cask", "tap_git_head": "a"*40,
               "ruby_source_path": "Casks/d/docker.rb", "sha256": "c"*64, "ruby_source_checksum": {"sha256": "d"*64},
               "version": "1.0", "installed": "0.9", "outdated": True}
        young = formula("docker", installed=[{"version": "0.9"}], outdated=True)
        self.make_cli([young], [old])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, old, 100 * 3600)
        self.seed_age(gate, young, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade")
        self.assertEqual(result.returncode, 42, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--cask", "docker"]])
        self.assertIn("BREW_AGE_GATE_BYPASS=1 brew upgrade", result.stderr)

    def test_cli_blocked_dependency_prevents_parent_install(self):
        top, young = formula("top", dependencies=["young"]), formula("young")
        self.make_cli([top, young])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, top, 100 * 3600)
        self.seed_age(gate, young, 3600)
        gate.versioned_cache.save()
        result = self.cli("install", "top")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse(any(item["args"][0] == "install" for item in self.commands()))
        self.assertIn("depends on blocked", result.stderr)

    def test_cli_update_prewarms_new_index_and_keeps_failed_update_status(self):
        target = formula("old", installed=[{"version": "0.9"}], outdated=True)
        fixture = self.make_cli([target])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, target, 100 * 3600)
        gate.versioned_cache.save()
        result = self.cli("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [item["args"][0] for item in self.commands()]
        self.assertEqual(commands[0], "update")
        self.assertIn("info", commands)
        fixture["update_status"] = 9
        Path(os.environ["BREW_GATE_FIXTURE"]).write_text(json.dumps(fixture))
        result = self.cli("update")
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertEqual([item["args"][0] for item in self.commands()][len(commands):], ["update"])

    def test_cli_forwarded_help_cannot_bypass_exec_or_bundle_install_check(self):
        young = formula("young")
        self.make_cli([young])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, young, 3600)
        gate.versioned_cache.save()
        for args in [("exec", "--formulae=young", "program", "--help"),
                     ("x", "--formulae=young", "--", "program", "--help"),
                     ("bundle", "exec", "--install", "program", "--help")]:
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse(any(item["args"][0] in {"exec", "x", "bundle"} for item in self.commands()))

    def test_cli_install_alias_and_leading_separator_are_guarded(self):
        young = formula("young")
        self.make_cli([young])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, young, 3600)
        gate.versioned_cache.save()
        for args in [("instal", "young"), ("--", "install", "young")]:
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 42, result.stderr)

    def test_cli_first_seen_mode_waits_for_local_observation(self):
        target = formula("unseen")
        self.make_cli([target])
        os.environ["BREW_AGE_GATE_SOURCE"] = "first-seen"
        result = self.cli("install", "unseen")
        self.assertEqual(result.returncode, 42, result.stderr)
        data = json.loads(Path(os.environ["BREW_AGE_GATE_SEEN_CACHE"]).read_text())
        for record in data.values():
            record["first_seen"] -= 100 * 3600
        Path(os.environ["BREW_AGE_GATE_SEEN_CACHE"]).write_text(json.dumps(data))
        result = self.cli("install", "unseen")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_mixed_compliant_subset_is_grouped_by_kind(self):
        old, young = formula("old", installed=[{"version": "0.9"}], outdated=True), \
                     formula("young", installed=[{"version": "0.9"}], outdated=True)
        cask = {"_brew_age_gate_kind": "cask", "token": "app", "tap": "homebrew/cask", "tap_git_head": "a"*40,
                "ruby_source_path": "Casks/a/app.rb", "version": "1.0", "installed": "0.9",
                "outdated": True, "sha256": "c"*64, "ruby_source_checksum": {"sha256": "d"*64}}
        self.make_cli([old, young], [cask])
        gate = gate_module.AgeGate(72 * 3600)
        for item in [old, cask]:
            self.seed_age(gate, item, 100 * 3600)
        self.seed_age(gate, young, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "--")
        self.assertEqual(result.returncode, 42, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--formula", "old"], ["upgrade", "--cask", "app"]])

    def test_malformed_homebrew_metadata_reports_gate_error(self):
        info = gate_module.BrewInfo()
        for payload in [[], {"formulae": [None]}, {"formulae": [{"name": "bad", "versions": []}]},
                        {"formulae": [{"name": "bad", "dependencies": {"bad": "type"}}]}]:
            with self.subTest(payload=payload), self.assertRaises(gate_module.GateError):
                info._items_from_info(payload)

    def test_metadata_cache_invalidates_when_api_or_installed_state_changes(self):
        initial = gate_module.brew_generation()
        api = self.root / "homebrew-cache/api"
        api.mkdir(parents=True)
        (api / "formula.jws.json").write_text("first-index")
        indexed = gate_module.brew_generation()
        self.assertNotEqual(initial, indexed)
        (api / "formula.jws.json").write_text("second-index")
        self.assertNotEqual(indexed, gate_module.brew_generation())
        before_install = gate_module.brew_generation()
        (self.root / "Cellar/package/1.0").mkdir(parents=True)
        self.assertNotEqual(before_install, gate_module.brew_generation())

    def test_cli_explicit_override_remains_available(self):
        self.make_cli([formula("young")])
        os.environ["BREW_AGE_GATE_BYPASS"] = "1"
        result = self.cli("install", "young")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["args"][0] for item in self.commands()], ["install"])

    def test_cold_cache_looks_up_github_and_persists_proof(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        gate = gate_module.AgeGate(72 * 3600)
        target = formula("cold")
        payload = [{"sha": "e" * 40, "commit": {"committer": {"date": "2020-01-01T00:00:00Z"}}}]
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def read(self): return json.dumps(payload).encode()
        with patch.object(gate, "get_github_token", return_value=None), \
                patch.object(gate_module, "urlopen", return_value=Response()) as lookup:
            gate.check_initial_items([target])
        self.assertFalse(gate.has_blockers())
        self.assertEqual(lookup.call_count, 1)
        record = json.loads(gate.versioned_cache.path.read_text())[gate_module.versioned_cache_key(target)]
        self.assertEqual(record["commit"], "e" * 40)

    def test_stale_official_clone_is_ignored_but_custom_mismatch_blocks(self):
        gate = gate_module.AgeGate(72 * 3600)
        official = formula("one")
        custom = formula("one", tap="owner/custom", full_name="owner/custom/one")
        for item in [official, custom]:
            owner, repo = item["tap"].split("/")
            source = self.root / "Library/Taps" / owner / ("homebrew-" + repo) / item["ruby_source_path"]
            source.parent.mkdir(parents=True)
            source.write_text("mismatching local definition")
        self.assertIsNone(gate.local_source_mtime(official))
        with self.assertRaises(gate_module.GateError):
            gate.local_source_mtime(custom)

    def test_typed_cask_cache_cannot_change_default_formula_resolution(self):
        target = formula("docker")
        cask = {"_brew_age_gate_kind": "cask", "token": "docker", "tap": "homebrew/cask", "tap_git_head": "a"*40,
                "ruby_source_path": "Casks/d/docker.rb", "version": "1.0", "installed": None,
                "sha256": "c"*64, "ruby_source_checksum": {"sha256": "d"*64}}
        self.make_cli([target], [cask])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, target, 3600)
        self.seed_age(gate, cask, 100 * 3600)
        gate.versioned_cache.save()
        first = self.cli("install", "--cask", "docker")
        self.assertEqual(first.returncode, 0, first.stderr)
        for _ in range(2):
            result = self.cli("install", "docker")
            self.assertEqual(result.returncode, 42, result.stderr)
        executed = [item["args"] for item in self.commands() if item["args"][0] == "install"]
        self.assertEqual(executed, [["install", "--cask", "docker"]])
        self.assertEqual(len([item for item in self.commands() if item["args"][0] == "info" and "--installed" not in item["args"]]), 2)

    def test_boolean_flags_do_not_swallow_package_names(self):
        names, options = gate_module.parse_command_tokens(["--cask", "--require-sha", "docker", "-fs"])
        self.assertEqual(names, ["docker"])
        self.assertTrue({"--cask", "--require-sha", "-f", "-s"}.issubset(options))
        names2, _ = gate_module.parse_command_tokens(["--build-bottle", "jq"])
        self.assertEqual(names2, ["jq"])

    def test_bundle_file_value_cannot_masquerade_as_read_subcommand(self):
        for args in [["bundle", "--file", "list"], ["bundle", "--file", "check"]]:
            with self.subTest(args=args), self.assertRaises(gate_module.GateError):
                gate_module.main(args)

    def test_github_404_does_not_circuit_break_other_packages_in_same_repo(self):
        gate = gate_module.AgeGate(72 * 3600)
        payload = [{"sha": "c" * 40, "commit": {"committer": None, "author": {"date": "2020-01-01T00:00:00Z"}}}]
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def read(self): return json.dumps(payload).encode()
        calls = []
        def lookup(request, **kwargs):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise HTTPError(request.full_url, 404, "not found", {}, None)
            return Response()
        with patch.object(gate, "get_github_token", return_value=None), \
                patch.object(gate_module, "urlopen", side_effect=lookup):
            self.assertIsNone(gate.github_commit("Homebrew", "homebrew-core", "missing.rb", None))
            self.assertIsNotNone(gate.github_commit("Homebrew", "homebrew-core", "present.rb", None))
        self.assertEqual(len(calls), 2)

    def test_shallow_local_tap_falls_back_to_remote(self):
        gate = gate_module.AgeGate(72 * 3600)
        tap = self.root / "Library/Taps/homebrew/homebrew-core"
        (tap / ".git").mkdir(parents=True)
        graft_sha = "f" * 40
        (tap / ".git/shallow").write_text(graft_sha + "\n")
        proc = subprocess.CompletedProcess([], 0, stdout=f"{gate.now}\t{graft_sha}\n", stderr="")
        with patch.object(gate_module.subprocess, "run", return_value=proc):
            self.assertIsNone(gate.local_git_commit(tap, "Formula/j/jq.rb", None))
        self.assertIn("shallow", gate.last_lookup_reason)

    def test_first_seen_key_normalizes_checksum_dict_and_patches(self):
        item = formula("bun", local_patch_checksums={"Patches/bun/a.diff": "1"*64})
        key = gate_module.first_seen_key(item)
        self.assertNotIn("{", key)
        self.assertIn(hashlib.sha256(b"bun").hexdigest(), key)
        self.assertIn(":patches=", key)
        vkey = gate_module.versioned_cache_key(item)
        item2 = formula("bun", local_patch_checksums={"Patches/bun/a.diff": "2"*64})
        self.assertNotEqual(vkey, gate_module.versioned_cache_key(item2))

    def test_pinned_outdated_dependency_is_skipped(self):
        mock_installed = patch.object(gate_module.AgeGate, "get_installed_items", return_value=[])
        mock_installed.start()
        self.addCleanup(mock_installed.stop)
        top = formula("top", dependencies=["dep"])
        dep = formula("dep", installed=[{"version": "1.0"}], outdated=True, pinned=True)
        gate = gate_module.AgeGate(72 * 3600)
        for item in [top, dep]:
            gate.info._store_item(item)
        self.seed_age(gate, top, 100 * 3600)
        self.seed_age(gate, dep, 3600)
        gate.check_initial_items([top])
        self.assertFalse(gate.has_blockers())

    def test_explicit_upgrade_prefers_installed_cask_over_uninstalled_formula(self):
        old_formula = formula("docker", installed=[], outdated=False)
        young_cask = {"_brew_age_gate_kind": "cask", "token": "docker", "full_token": "docker",
                      "tap": "homebrew/cask", "tap_git_head": "a"*40, "ruby_source_path": "Casks/d/docker.rb",
                      "sha256": "c"*64, "ruby_source_checksum": {"sha256": "d"*64}, "version": "2.0",
                      "installed": "1.0", "outdated": True}
        self.make_cli([old_formula], [young_cask])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, old_formula, 100 * 3600)
        self.seed_age(gate, young_cask, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "docker")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse(any(item["args"][0] == "upgrade" for item in self.commands()))

    def test_partial_upgrade_strips_cask_only_options_from_formula_command(self):
        old = formula("old", installed=[{"version": "0.9"}], outdated=True)
        young_cask = {"_brew_age_gate_kind": "cask", "token": "app", "tap": "homebrew/cask", "tap_git_head": "a"*40,
                      "ruby_source_path": "Casks/a/app.rb", "version": "2.0", "installed": "1.0",
                      "outdated": True, "sha256": "c"*64, "ruby_source_checksum": {"sha256": "d"*64}}
        self.make_cli([old], [young_cask])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, old, 100 * 3600)
        self.seed_age(gate, young_cask, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "--greedy", "-g")
        self.assertEqual(result.returncode, 42, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--formula", "old"]])

    def test_info_cache_deduplicates_and_prunes_stale_generations(self):
        big = formula("freetype", aliases=["freetype2"], desc="x" * 5000, caveats="y" * 5000)
        with patch.object(gate_module, "brew_generation", return_value="gen1"), \
                patch.object(gate_module, "run_json", return_value={"formulae": [big]}):
            first = gate_module.BrewInfo()
            first.load(["freetype"], "formula")
            first.persistent.save()
        raw = json.loads(Path(os.environ["BREW_AGE_GATE_INFO_CACHE"]).read_text())
        self.assertIn("item:formula:freetype", raw)
        self.assertNotIn("desc", raw["item:formula:freetype"]["item"])
        self.assertEqual(raw["formula:freetype2"]["ref"], "item:formula:freetype")
        with patch.object(gate_module, "brew_generation", return_value="gen2"), \
                patch.object(gate_module, "run_json", return_value={"formulae": [formula("jq")]}):
            second = gate_module.BrewInfo()
            second.load(["jq"], "formula")
            second.persistent.save()
        raw2 = json.loads(Path(os.environ["BREW_AGE_GATE_INFO_CACHE"]).read_text())
        self.assertNotIn("item:formula:freetype", raw2)
        self.assertNotIn("formula:freetype2", raw2)



    def test_abi_break_holds_library_when_dependent_is_too_young(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        jq = formula("jq", versions={"stable": "1.8.3"}, installed=[{"version": "1.8.2"}],
                     linked_keg="1.8.2", outdated=True)
        self.make_cli([simdjson, node, jq])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, simdjson, 100 * 3600)
        self.seed_age(gate, jq, 100 * 3600)
        self.seed_age(gate, node, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn("would break blocked dependent", result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--formula", "jq"]])

    def test_abi_break_auto_co_upgrades_dependent_when_both_pass(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        self.make_cli([simdjson, node])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, simdjson, 100 * 3600)
        self.seed_age(gate, node, 100 * 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "simdjson")
        self.assertEqual(result.returncode, 0, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--formula", "simdjson"], ["upgrade", "--formula", "node"]])

    def test_abi_break_transitive_chain_blocks_root_library(self):
        ggml = formula("ggml", versions={"stable": "1.0.0"}, compatibility_version=2,
                       installed=[{"version": "0.29.0"}], outdated=True)
        llama = formula("llama.cpp", versions={"stable": "1.0.0"}, compatibility_version=2,
                        dependencies=["ggml"],
                        installed=[{"version": "0.9.0", "runtime_dependencies": [
                            {"full_name": "ggml", "version": "0.29.0", "compatibility_version": 1}
                        ]}], outdated=True)
        whisper = formula("whisper.cpp", versions={"stable": "1.9.6"}, dependencies=["llama.cpp", "ggml"],
                          installed=[{"version": "1.9.5", "runtime_dependencies": [
                              {"full_name": "ggml", "version": "0.29.0", "compatibility_version": 1},
                              {"full_name": "llama.cpp", "version": "0.9.0", "compatibility_version": 1}
                          ]}], outdated=True)
        self.make_cli([ggml, llama, whisper])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, ggml, 100 * 3600)
        self.seed_age(gate, llama, 100 * 3600)
        self.seed_age(gate, whisper, 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "ggml")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse(any(item["args"][0] == "upgrade" for item in self.commands()))

    def test_abi_break_blocks_library_when_dependent_is_pinned_or_not_outdated(self):
        z3 = formula("z3", versions={"stable": "5.4.1"}, compatibility_version=6,
                     installed=[{"version": "5.3.1"}], outdated=True)
        llvm = formula("llvm", versions={"stable": "23.1.4"}, dependencies=["z3"], pinned=True,
                       installed=[{"version": "23.1.4", "runtime_dependencies": [
                           {"full_name": "z3", "version": "5.3.1", "compatibility_version": 5}
                       ]}], outdated=True)
        self.make_cli([z3, llvm])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, z3, 100 * 3600)
        gate.versioned_cache.save()
        result = self.cli("upgrade", "z3")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn("is pinned", result.stderr)
        self.assertFalse(any(item["args"][0] == "upgrade" for item in self.commands()))

        llvm["pinned"] = False
        llvm["outdated"] = False
        self.make_cli([z3, llvm])
        result2 = self.cli("upgrade", "z3")
        self.assertEqual(result2.returncode, 42, result2.stderr)
        self.assertIn("has no available upgrade", result2.stderr)
        self.assertFalse(any(item["args"][0] == "upgrade" for item in self.commands()))

    def test_abi_guard_and_rollback_env_toggles(self):
        self.assertTrue(gate_module.env_enabled("BREW_AGE_GATE_ABI_GUARD", default=True))
        with patch.dict(os.environ, {"BREW_AGE_GATE_ABI_GUARD": "0"}):
            self.assertFalse(gate_module.env_enabled("BREW_AGE_GATE_ABI_GUARD", default=True))
        with patch.dict(os.environ, {"BREW_AGE_GATE_LINKAGE_ROLLBACK": "false"}):
            self.assertFalse(gate_module.env_enabled("BREW_AGE_GATE_LINKAGE_ROLLBACK", default=True))


    def create_keg(self, path, linked=True):
        path.mkdir(parents=True, exist_ok=True)
        (path / "INSTALL_RECEIPT.json").write_text(json.dumps({
            "source": {"tap": "homebrew/core", "spec": "stable"}}))
        if linked:
            pointer = self.root / "var/homebrew/linked" / path.parent.name
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.unlink(missing_ok=True)
            pointer.symlink_to(os.path.relpath(path, pointer.parent))

    def test_post_upgrade_linkage_break_triggers_automatic_rollback(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        self.make_cli([simdjson, node])
        prefix = self.root
        cellar_simd = prefix / "Cellar/simdjson"
        self.create_keg(cellar_simd / "5.1.1", linked=True)
        (prefix / "opt").mkdir(parents=True, exist_ok=True)
        (prefix / "opt/simdjson").symlink_to("../Cellar/simdjson/5.1.1")

        gate = gate_module.AgeGate(72 * 3600)
        expanded = gate.check_initial_items([simdjson])
        snapshots = gate_module.capture_keg_snapshots(gate, expanded, set())
        self.assertIn("simdjson", snapshots)
        self.assertEqual(snapshots["simdjson"]["old_version"], "5.1.1")
        self.assertTrue(snapshots["simdjson"]["was_linked"])

        # Simulate brew upgrade: new keg 5.2.0 installed, opt symlink updated
        self.create_keg(cellar_simd / "5.2.0", linked=True)
        (prefix / "opt/simdjson").unlink()
        (prefix / "opt/simdjson").symlink_to("../Cellar/simdjson/5.2.0")

        changed = gate_module.changed_keg_snapshots(snapshots)
        self.assertIn("simdjson", changed)

        # Mock linkage failure indicating broken libsimdjson
        broken_proc = subprocess.CompletedProcess([], 1, stdout=f"Missing libraries:\n  {prefix}/opt/simdjson/lib/libsimdjson.1.dylib\n", stderr="")
        with patch.object(gate_module, "run_process", return_value=broken_proc):
            implicated = gate_module.verify_dependents_linkage(changed)
            self.assertIn("simdjson", implicated)
            self.assertEqual(implicated["simdjson"][0][0], "node")

        # Execute rollback into temporary quarantine directory
        with tempfile.TemporaryDirectory() as q_dir:
            with patch.dict(os.environ, {"BREW_AGE_GATE_ROLLBACK_DIR": q_dir}):
                success = gate_module.rollback_formula(changed["simdjson"])
                self.assertTrue(success)
                # Verify opt symlink restored to 5.1.1
                self.assertEqual(os.readlink(prefix / "opt/simdjson"), "../Cellar/simdjson/5.1.1")
                # Verify 5.2.0 was moved out of Cellar
                self.assertFalse((cellar_simd / "5.2.0").exists())
                # Verify quarantined keg exists in q_dir
                quarantined = list(Path(q_dir).glob("simdjson-5.2.0-*"))
                self.assertEqual(len(quarantined), 1)
                # Relinking must never overwrite unrelated files.
                link_cmds = [cmd["args"] for cmd in self.commands() if cmd["args"][:1] == ["link"]]
                self.assertEqual(link_cmds, [["link", "simdjson"]])

    def test_post_upgrade_unrelated_linkage_break_does_not_rollback(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        self.make_cli([simdjson, node])
        prefix = self.root
        cellar_simd = prefix / "Cellar/simdjson"
        self.create_keg(cellar_simd / "5.1.1", linked=True)
        (prefix / "opt").mkdir(parents=True, exist_ok=True)
        (prefix / "opt/simdjson").symlink_to("../Cellar/simdjson/5.1.1")

        gate = gate_module.AgeGate(72 * 3600)
        expanded = gate.check_initial_items([simdjson])
        snapshots = gate_module.capture_keg_snapshots(gate, expanded, set())

        self.create_keg(cellar_simd / "5.2.0", linked=True)
        (prefix / "opt/simdjson").unlink()
        (prefix / "opt/simdjson").symlink_to("../Cellar/simdjson/5.2.0")

        changed = gate_module.changed_keg_snapshots(snapshots)
        # Linkage failure mentions an unrelated library, e.g. libssl
        unrelated_proc = subprocess.CompletedProcess([], 1, stdout=f"Missing libraries:\n  {prefix}/opt/openssl/lib/libssl.dylib\n", stderr="")
        with patch.object(gate_module, "run_process", return_value=unrelated_proc):
            implicated = gate_module.verify_dependents_linkage(changed)
            self.assertEqual(implicated, {})

    def test_post_upgrade_rollback_keg_only_does_not_call_brew_link(self):
        z3 = formula("z3", versions={"stable": "5.4.1"}, compatibility_version=6,
                     keg_only=True, linked_keg=None,
                     installed=[{"version": "5.3.1"}], outdated=True)
        llvm = formula("llvm", versions={"stable": "23.1.4"}, dependencies=["z3"],
                       installed=[{"version": "23.1.4", "runtime_dependencies": [
                           {"full_name": "z3", "version": "5.3.1", "compatibility_version": 5}
                       ]}], outdated=True)
        self.make_cli([z3, llvm])
        prefix = self.root
        cellar_z3 = prefix / "Cellar/z3"
        self.create_keg(cellar_z3 / "5.3.1", linked=False)
        (prefix / "opt").mkdir(parents=True, exist_ok=True)
        (prefix / "opt/z3").symlink_to("../Cellar/z3/5.3.1")

        gate = gate_module.AgeGate(72 * 3600)
        expanded = gate.check_initial_items([z3])
        snapshots = gate_module.capture_keg_snapshots(gate, expanded, set())
        self.assertIn("z3", snapshots)
        self.assertFalse(snapshots["z3"]["was_linked"])
        self.assertTrue(snapshots["z3"]["keg_only"])

        self.create_keg(cellar_z3 / "5.4.1", linked=False)
        (prefix / "opt/z3").unlink()
        (prefix / "opt/z3").symlink_to("../Cellar/z3/5.4.1")

        changed = gate_module.changed_keg_snapshots(snapshots)
        with tempfile.TemporaryDirectory() as q_dir:
            with patch.dict(os.environ, {"BREW_AGE_GATE_ROLLBACK_DIR": q_dir}):
                success = gate_module.rollback_formula(changed["z3"])
                self.assertTrue(success)
                self.assertEqual(os.readlink(prefix / "opt/z3"), "../Cellar/z3/5.3.1")
                # keg-only must NOT call brew link
                link_cmds = [cmd["args"] for cmd in self.commands() if cmd["args"][:1] == ["link"]]
                self.assertEqual(link_cmds, [])

    def test_auto_co_upgrades_included_in_partial_upgrade_plan(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        blocked_item = formula("blocked", versions={"stable": "1.0.0"}, outdated=True)
        self.make_cli([simdjson, node, blocked_item])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, simdjson, 100 * 3600)
        self.seed_age(gate, node, 100 * 3600)
        self.seed_age(gate, blocked_item, 3600)
        gate.versioned_cache.save()

        result = self.cli("upgrade", "simdjson", "blocked")
        self.assertEqual(result.returncode, 42, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--formula", "simdjson"], ["upgrade", "--formula", "node"]])

    def test_dry_run_forwards_flag_to_co_upgrades(self):
        simdjson = formula("simdjson", versions={"stable": "5.2.0"}, compatibility_version=2,
                           installed=[{"version": "5.1.1"}], linked_keg="5.1.1", outdated=True)
        node = formula("node", versions={"stable": "26.13.0"}, revision=3, dependencies=["simdjson"],
                       installed=[{"version": "26.13.0_2", "runtime_dependencies": [
                           {"full_name": "simdjson", "version": "5.1.1", "compatibility_version": 1}
                       ]}], linked_keg="26.13.0_2", outdated=True)
        self.make_cli([simdjson, node])
        gate = gate_module.AgeGate(72 * 3600)
        self.seed_age(gate, simdjson, 100 * 3600)
        self.seed_age(gate, node, 100 * 3600)
        gate.versioned_cache.save()

        # All-pass dry-run: --dry-run is forwarded to co-upgrades and snapshots are skipped
        result = self.cli("upgrade", "simdjson", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertEqual(upgrades, [["upgrade", "--dry-run", "--formula", "simdjson"], ["upgrade", "--formula", "--dry-run", "node"]])
        for cmd in self.commands():
            self.assertNotIn("HOMEBREW_NO_INSTALL_CLEANUP", cmd.get("env", {}))

        # Partial dry-run with -n: -n forwards --dry-run to co-upgrades
        blocked_item = formula("blocked", versions={"stable": "1.0.0"}, outdated=True)
        self.make_cli([simdjson, node, blocked_item])
        self.seed_age(gate, blocked_item, 3600)
        gate.versioned_cache.save()
        result_partial = self.cli("upgrade", "simdjson", "blocked", "-n")
        self.assertEqual(result_partial.returncode, 42, result_partial.stderr)
        partial_upgrades = [item["args"] for item in self.commands() if item["args"][0] == "upgrade"]
        self.assertIn(["upgrade", "--formula", "--dry-run", "node"], partial_upgrades)


    def journal_state(self):
        return json.loads((self.root / "journals/latest.json").read_text())

    def test_named_cask_is_checked_even_when_outdated_is_false(self):
        app = {"token": "app", "version": "2.0", "installed": "1", "auto_updates": True,
               "outdated": False, "tap": "homebrew/cask", "tap_git_head": "a"*40,
               "ruby_source_path": "Casks/app.rb", "ruby_source_checksum": {"sha256": "b"*64},
               "sha256": "no_check"}
        old = formula("good")
        self.make_cli([old], [app])
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
        result = self.cli("install", "--cask", "app")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse(self.journal_state()["write_started"])
        result = self.cli("install", "app", "good")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual([c["args"] for c in self.commands() if c["args"][0] == "install"],
                         [["install", "--formula", "good"]])
        self.assertTrue(self.journal_state()["policy_reasons"])

    def test_no_outdated_packages_do_not_launch_upgrade(self):
        self.make_cli([])
        self.assertEqual(self.cli("upgrade").returncode, 0)
        self.assertEqual([c["args"][0] for c in self.commands()], ["outdated"])
        self.assertEqual(self.journal_state()["status"], "no_actionable_items")

    def test_bad_outdated_records_never_launch(self):
        for data in ({}, {"formulae": []}, {"formulae": [{}], "casks": []},
                     {"formulae": [], "casks": [{"name": "-x"}]}):
            with self.subTest(data=data), patch.object(gate_module, "run_json", return_value=data), \
                    patch.object(gate_module, "exec_brew") as direct, patch.object(gate_module, "run_plan") as plan:
                with self.assertRaises(gate_module.GateError):
                    gate_module.main(["upgrade"])
                direct.assert_not_called()
                plan.assert_not_called()

    def test_all_pass_upgrade_is_typed_and_excludes_pinned(self):
        self.make_cli([formula("ok", installed=[{"version": "0"}], outdated=True),
                       formula("hold", installed=[{"version": "0"}], outdated=True, pinned=True)])
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
        result = self.cli("upgrade")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c["args"] for c in self.commands() if c["args"][0] == "upgrade"],
                         [["upgrade", "--formula", "ok"]])

    def test_exec_redaction_and_exit_status(self):
        self.make_cli([formula("tool", installed=[{"version": "1.0"}])], execute_status=7)
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0",
                          GH_TOKEN="fake", GITHUB_TOKEN="fake")
        result = self.cli("exec", "--formulae=tool", "--", "tool", "sensitive-payload")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertNotIn("sensitive-payload", result.stderr)
        self.assertNotIn("sensitive-payload", json.dumps(self.journal_state()))
        self.assertEqual(self.journal_state()["brew_exit_status"], 7)
        self.assertFalse(self.commands()[-1]["tokens"])
        self.assertEqual(self.commands()[-1]["args"][-1], "sensitive-payload")

    def test_lock_failure_and_indirect_dispatch_block(self):
        with self.assertRaises(gate_module.GateError):
            with gate_module.WrapperSessionLock(path=self.root):
                self.fail("executed without lock")
        for name in ("as-brew-user", "as-console-user"):
            with patch.object(gate_module, "exec_brew") as direct, self.assertRaises(gate_module.GateError):
                gate_module.main([name, "install", "sample"])
            direct.assert_not_called()

    def test_generation_tracks_nested_api_and_uncommitted_changes(self):
        for path in (self.root / "homebrew-cache/api/internal/packages.arm64_golden_gate.jws.json.payload",
                     self.root / "Library/Taps/owner/homebrew-demo/Formula/sample.rb",
                     self.root / "Library/Taps/owner/homebrew-demo/Patches/sample.diff"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("old")
            before = gate_module.brew_generation(), gate_module.brew_api_and_tap_generation()
            path.write_text("new")
            self.assertNotEqual(before[0], gate_module.brew_generation())
            self.assertNotEqual(before[1], gate_module.brew_api_and_tap_generation())

    def test_drift_on_first_info_query_discards_result(self):
        with patch.object(gate_module, "brew_generation", side_effect=["before", "after"]), \
                patch.object(gate_module, "run_json", return_value={"formulae": [formula("f")]}):
            info = gate_module.BrewInfo()
            with self.assertRaises(gate_module.FatalGateError):
                info.load(["f"])
            self.assertFalse(info.persistent.pending)
            self.assertFalse(info.cache)

    def test_malformed_fields_and_partial_batch_fail_cleanly(self):
        for kw in ({"installed": "bad"}, {"dependencies": None}, {"uses_from_macos": ["foo"]},
                   {"name": "../bad"}, {"dependencies": [""]}):
            entry = formula("f")
            entry.update(kw)
            self.assertFalse(gate_module.valid_package(entry))
        gate = gate_module.AgeGate(0)
        with patch.object(gate_module, "run_json", return_value={"formulae": [formula("ok")]}):
            with self.assertRaises(gate_module.GateError):
                gate.info.load(["ok", "missing"], "formula")
        self.assertNotIn(None, gate.info.cache.values())
        self.assertIn(("formula", "ok"), gate.step_write_scope([formula("ok")])[0])

    def test_optional_dependencies_survive_projection(self):
        item = formula("f", installed=[{"version": "1", "used_options": ["--with-extra"]}],
                       optional_dependencies=["extra", "unused"], uses_from_macos=[{"lib":"build"}],
                       uses_from_macos_bounds=[{"since":"ventura"}])
        gate = gate_module.AgeGate(0)
        for record in [item, gate_module.compact_package(item)]:
            self.assertEqual(set(gate.dependencies_for(record)[0]), {"extra", "lib"})

    def test_installed_head_is_rejected(self):
        gate = gate_module.AgeGate(0)
        item = formula("tool", installed=[{"version": "HEAD-123"}])
        gate.expand_dependencies([item])
        self.assertTrue(gate.has_blockers())
        self.assertIn("HEAD", gate.blocker_messages()[0])

    def test_invalid_cache_proof_and_patch_downgrade(self):
        self.assertFalse(gate_module.FirstSeenCache().valid({"schema_version":2,"first_seen":0}))
        self.assertIsNotNone(gate_module.normalize_package_identity(formula("x", tap_git_head="main"))[1])
        self.assertIsNotNone(gate_module.normalize_package_identity(formula("x", ruby_source_checksum="bad"))[1])
        gate = gate_module.AgeGate(0)
        item = formula("tool", local_patch_checksums={"Patches/one": "f"*64})
        def evidence(tap, path, head):
            if path.endswith(".rb"):
                return gate.now - 400000, "a"*40, "fixture", "github_author_downgraded"
            return gate.now - 300000, "b"*40, "fixture", "github_committer"
        with patch.object(gate, "last_source_commit_verified", side_effect=evidence):
            gate.check_item(item)
        self.assertTrue(gate.has_blockers())
        self.assertFalse(gate.versioned_cache.pending)

    def test_required_local_tap(self):
        gate = gate_module.AgeGate(0)
        with self.assertRaises(gate_module.GateError):
            gate.local_source_mtime(formula("x", tap="owner/demo"))
        with patch.dict(os.environ, {"HOMEBREW_NO_INSTALL_FROM_API":"1"}):
            with self.assertRaises(gate_module.GateError):
                gate.local_source_mtime(formula("x"))

    def test_date_version_and_host_tags(self):
        self.assertFalse(gate_module.versions_break_major_or_zero_minor("2024-12-31", "2026-12-03"))
        self.assertTrue(gate_module.versions_break_major_or_zero_minor("1.2", "2.0"))
        with patch.object(gate_module.sys, "platform", "darwin"), patch("platform.mac_ver", return_value=("27.3",)), \
                patch("platform.machine", return_value="arm64"):
            self.assertEqual(gate_module.current_macos_tags()[0], ["arm64_golden_gate", "all"])
            app = {"_brew_age_gate_kind":"cask", "token":"app", "name":["label"], "sha256":"no_check",
                   "variations":{"golden_gate":{"sha256":"d"*64}}}
            self.assertNotIn("label", gate_module.package_names(app))
            posture = gate_module.AgeGate(0).assess_package_posture(app, {"tap":"homebrew/cask", "version":"2"})
            self.assertEqual(posture["artifact_identity"]["status"], "unpinned_manual_review")

    def test_alias_requires_matching_receipt(self):
        keg = self.root / "Cellar/jpeg-turbo/1"
        self.create_keg(keg)
        receipt = keg / "INSTALL_RECEIPT.json"
        receipt.write_text(json.dumps({"aliases":["libjpeg-turbo"]}))
        before = gate_module.capture_installed_fs_state()
        link = self.root / "opt/libjpeg-turbo"
        link.parent.mkdir()
        link.symlink_to("../Cellar/jpeg-turbo/1")
        after = gate_module.capture_installed_fs_state()
        allowed = {("formula", "jpeg-turbo")}
        self.assertEqual(gate_module._detect_fs_drift(after, before, allowed), (None, []))
        self.assertEqual(gate_module._detect_fs_drift(before, after, allowed), (None, []))
        after["aliases"].clear()
        self.assertTrue(gate_module._detect_fs_drift(after, before, allowed)[0])

    def test_wrong_version_tap_or_absent_write_never_verified(self):
        for i, change in enumerate([{"write_version":"99"}, {"write_tap":"wrong/tap"}, {"no_write":True}]):
            name = f"sample{i}"
            self.make_cli([formula(name)], **change)
            os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
            result = self.cli("install", name)
            self.assertEqual(result.returncode, 43, result.stderr)
            self.assertTrue(self.journal_state()["write_started"])
            self.assertEqual(self.journal_state()["status"], "executed_unverified")

    def test_checker_failures_and_unlimited_budget(self):
        snap = {"short_name":"foo","dependents":["user"],"baseline_linkage":{
            "user":{"status":"ok","returncode":0,"lines":[]}}}
        for text in ("", "Error: foo unavailable", "Missing libraries:\n  /unrelated/libbar.dylib"):
            with patch.object(gate_module,"run_process",return_value=subprocess.CompletedProcess([],1,text,"")):
                result = gate_module.verify_dependents_linkage_detailed(
                    {"foo":snap},timeout_func=lambda: self.fail("old budget used"),require_baseline=True)
                self.assertFalse(result["verified_deps"])
                self.assertFalse(result["implicated"])
                self.assertTrue(result["inconclusive_deps"])

    def test_reinstall_same_version_still_checks_linkage(self):
        self.make_cli([formula("tool", installed=[{"version":"1.0"}])], linkage_status=1)
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
        result = self.cli("reinstall", "tool")
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn(["linkage","--test","tool"], [c["args"] for c in self.commands()])

    def test_rollback_missing_link_and_multiple_new_kegs(self):
        self.make_cli([], skip_link=True)
        rack = self.root / "Cellar/sample"
        self.create_keg(rack / "1")
        self.create_keg(rack / "2")
        (rack / "3").mkdir()
        opt = self.root / "opt/sample"
        opt.parent.mkdir()
        opt.symlink_to("../Cellar/sample/2")
        snap = {"identifier":"sample","short_name":"sample","old_version":"1","expected_version":"2",
                "was_linked":True,"existing_kegs":{"1"},"opt_target":"../Cellar/sample/1",
                "linked_target":"../../../Cellar/sample/1","dependents":[],"tap":"homebrew/core",
                "old_receipt":gate_module.stat_signature(rack / "1/INSTALL_RECEIPT.json")}
        self.assertFalse(gate_module.rollback_and_verify_formula(snap)["attempted"])
        self.assertFalse(self.commands())
        (rack / "3").rmdir()
        journal = gate_module.ExecutionJournal("upgrade")
        rb = gate_module.rollback_and_verify_formula(snap, journal=journal,
                                                     timeout_func=lambda: self.fail("preflight used"))
        self.assertFalse(rb["verified"])
        self.assertTrue(Path(self.journal_state()["recovery"]["destination"]).is_dir())

    def test_unreported_installed_rack_and_renamed_rack(self):
        self.create_keg(self.root / "Cellar/renamed/1")
        (self.root / "Cellar/legacy").symlink_to("renamed")
        self.create_keg(self.root / "Cellar/external/2")
        receipt = self.root / "Cellar/external/2/INSTALL_RECEIPT.json"
        receipt.write_text(json.dumps({"source": {"tap": "owner/demo", "spec": "stable"},
                                       "runtime_dependencies": [{"full_name":"lib", "version":"1"}]}))
        gate = gate_module.AgeGate(0)
        gate._installed_items = [formula("renamed", oldnames=["legacy"], installed=[{"version":"1"}])]
        records = list(gate.reverse_dependent_records(formula("lib")))
        self.assertEqual([i["full_name"] for i, _ in records], ["owner/demo/external"])
        self.assertTrue(records[0][0]["_receipt_only"])

    def test_implicit_build_abi_break_cannot_skip_consumer(self):
        lib = formula("lib", installed=[{"version":"1"}], versions={"stable":"2"}, outdated=True)
        user = formula("user", installed=[{"version":"1", "runtime_dependencies":[
            {"full_name":"lib", "version":"1"}]}], outdated=True)
        gate = gate_module.AgeGate(0, mode="first-seen")
        gate._installed_items = [lib, user]
        gate.info._store_item(lib)
        gate.check_initial_items([formula("app", build_dependencies=["lib"])])
        self.assertIn(("formula","app"), gate.blocked_keys)
        self.assertTrue(any("cannot guarantee" in msg for msg in gate.blocker_messages()))

    def test_post_launch_exception_does_not_reset_journal(self):
        self.make_cli([formula("sample")])
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
        with patch.object(gate_module, "verify_dependents_linkage_detailed",
                          side_effect=gate_module.PreflightBudgetError("expired")):
            result = gate_module.main(["install", "sample"])
        self.assertEqual(result, 43)
        self.assertTrue(self.journal_state()["write_started"])
        self.assertTrue(self.journal_state()["completed_steps"])

    def test_unlimited_verification_ignores_preflight_clock(self):
        self.make_cli([formula("sample")])
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0",
                          BREW_AGE_GATE_VERIFY_MAX_SECONDS="0")
        result = self.cli("install", "sample")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.journal_state()["verify_result"], "verified")
        self.assertIn("sample", self.journal_state()["linkage_result"]["checked_dependents"])

    def test_partial_run_stops_if_first_step_no_write(self):
        f = formula("f", installed=[{"version":"0"}], outdated=True)
        app = {"token":"app", "tap":"homebrew/cask", "version":"2", "installed":"1",
               "outdated":True, "ruby_source_path":"Casks/app.rb", "tap_git_head":"a"*40,
               "ruby_source_checksum":{"sha256":"d"*64}, "sha256":"c"*64}
        self.make_cli([f], [app], no_write=True)
        os.environ.update(BREW_AGE_GATE_SOURCE="first-seen", BREW_AGE_GATE_HOURS="0")
        result = self.cli("upgrade")
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertEqual([c["args"] for c in self.commands() if c["args"][0]=="upgrade"],
                         [["upgrade","--formula","f"]])
        self.assertEqual(self.journal_state()["unexecuted_steps"], ["upgrade --cask app"])

    def test_corrupt_journal_requires_attention(self):
        root = Path(os.environ["BREW_AGE_GATE_JOURNAL_DIR"])
        root.mkdir()
        (root / "bad.json").write_text("{")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            gate_module.show_journals_readonly(as_json=True)
        self.assertEqual(json.loads(output.getvalue())["incomplete_or_attention"][0]["status"], "corrupt_journal")


if __name__ == "__main__":
    unittest.main()
