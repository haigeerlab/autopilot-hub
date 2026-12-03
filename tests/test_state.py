"""Tests for the local state shared by run and watch (R13)."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest import mock

from orchestrator.state import StateCorruptError, StateLockedError, WatchState


REPO = "owner/repo"
PR = 7
HEAD = "a" * 40
BASE = "b" * 40
NOW = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)
STAMP = NOW.isoformat()


class WatchStateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "watch-state.json"
        self.now = NOW
        self.state = self.open_state()

    def open_state(self):
        return WatchState(self.directory, clock=lambda: self.now)

    def test_missing_state_and_default_paths(self):
        with mock.patch("orchestrator.state.Path.home", return_value=self.directory):
            default = WatchState()
        self.assertEqual(default.path, self.directory / ".autopilot" / "watch-state.json")
        self.assertEqual(default.lock_path, self.directory / ".autopilot" / "watch.lock")
        self.assertEqual(self.state.read(), {
            "heartbeat": None, "frozen": False, "prs": {}, "runs": {}, "repos": {},
            "repairs": {}, "done": [], "outbox": [],
        })
        self.assertFalse(self.path.exists())

    def test_release_intent_and_released_record_persist_across_processes(self):
        from orchestrator import cli

        self.state.set_repo(REPO, cursor=11)
        self.state.intend("existing-intent", {"action": "existing"})
        script = """
import sys
from orchestrator.state import WatchState
state = WatchState(sys.argv[1])
state.release_intent_put("Owner/Repo", "1.2.3", {
    "target": "a" * 40, "tagObject": "b" * 40,
    "pushedAt": "2026-11-27T08:00:00+00:00", "done": False,
})
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.directory)], check=True, capture_output=True)
        intent = {"target": HEAD, "tagObject": BASE, "pushedAt": STAMP, "done": False}
        with mock.patch.object(cli, "STATE", str(self.directory)):
            io = cli.LocalIO("outer", None)
            self.assertEqual(io.release_intent_get("OWNER/REPO", "1.2.3", HEAD, BASE), intent)
            record = {"target": HEAD, "tagObject": BASE, "pushedBy": "hub", "pushedAt": STAMP}
            self.assertEqual(io.released_put(REPO, "1.2.3", record), record)
            ready = dict(record, ready=True, releaseUrl="https://example.com/release", runId=7, attempt=2)
            self.assertEqual(io.released_put(REPO, "1.2.3", ready), ready)
            self.assertEqual(cli.LocalIO("outer", None).released_get("Owner/Repo", "1.2.3"), ready)
            self.assertEqual(io.release_history(REPO), (None, {"1.2.3": ready}))
            self.assertEqual(io.release_intent_get(REPO, "1.2.3", HEAD, BASE), dict(intent, done=True))
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(disk["repos"], {REPO: {"cursor": 11}})
        self.assertEqual(disk["intents"], {"existing-intent": {"action": "existing"}})
        self.assertEqual(disk["released"], {REPO: {"1.2.3": ready}})
        key = f"{REPO}:release:{HEAD}:1.2.3:push-tag:push:{BASE}"
        self.assertEqual(disk["releasePushIntents"], {key: dict(intent, done=True)})

    def test_release_keys_read_old_case_and_migrate_on_write(self):
        from orchestrator import cli

        old = "Owner/REPO"
        key_suffix = f":release:{HEAD}:1.2.3:push-tag:push:{BASE}"
        intent = {"target": HEAD, "tagObject": BASE, "pushedAt": STAMP, "done": False}
        release = {"state": "waiting-human", "target": HEAD, "candidates": [BASE]}
        other_version = {"target": BASE, "tagObject": HEAD, "ready": True}
        self.path.write_text(json.dumps({
            "repos": {old: {"lastReleasedSha": BASE, "cursor": 11}, REPO: {"watchMainRed": True}},
            "releases": {old: release},
            "released": {old: {"1.2.2": other_version}},
            "releasePushIntents": {old + key_suffix: intent},
        }), encoding="utf-8")

        self.assertEqual(self.state.get_release(old.lower()), release)
        self.assertEqual(self.state.get_cursor(REPO), 11)
        self.assertEqual(self.state.release_intent_get(REPO, "1.2.3", HEAD, BASE), intent)
        with mock.patch.object(cli, "STATE", str(self.directory)):
            self.assertEqual(cli.LocalIO("outer", None).release_history(old), (BASE, {"1.2.2": other_version}))
        self.assertIn(old, json.loads(self.path.read_text(encoding="utf-8"))["repos"])

        self.state.set_release(old, step="install-local")
        self.state.released_put(old, "1.2.3", {
            **intent, "pushedBy": "hub", "ready": True,
        })
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["repos"], {REPO: {"lastReleasedSha": BASE, "cursor": 11, "watchMainRed": True}})
        self.assertEqual(data["releases"], {REPO: dict(release, step="install-local")})
        self.assertEqual(set(data["released"]), {REPO})
        self.assertEqual(set(data["released"][REPO]), {"1.2.2", "1.2.3"})
        self.assertEqual(data["releasePushIntents"], {REPO + key_suffix: dict(intent, done=True)})

    def test_concurrent_release_and_watch_writes_preserve_fields_and_intents(self):
        start = Barrier(2)
        key = f"{REPO}:release:{HEAD}:1.2.3:install-local:execute"

        def release_writer():
            state = self.open_state()
            start.wait(timeout=5)
            state.set_release(REPO.upper(), state="running", target=HEAD)
            state.set_release_intent(key, done=False, startedAt=STAMP)
            state.set_release_intent(key, done=True)

        def watch_writer():
            state = self.open_state()
            start.wait(timeout=5)
            with state.lock(wait_seconds=5):
                state.set_release(REPO, candidates=[BASE])
                state.set_repo(REPO, cursor=13)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(writer) for writer in (release_writer, watch_writer)]
            for result in results:
                result.result(timeout=15)
        reopened = self.open_state()
        self.assertEqual(reopened.get_release(REPO), {"state": "running", "target": HEAD, "candidates": [BASE]})
        self.assertEqual(reopened.get_cursor(REPO), 13)
        self.assertEqual(reopened.get_release_intent(key), {"done": True, "startedAt": STAMP})

    def test_lock_is_exclusive_and_released_on_exception(self):
        other = self.open_state()
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with self.state.lock():
                self.state.set_frozen(True)
                with self.assertRaises(StateLockedError):
                    with other.lock():
                        self.fail("The second holder acquired the lock")
                with self.assertRaises(StateLockedError):
                    other.set_frozen(False)
                self.assertTrue(other.is_frozen())
                raise RuntimeError("stop")
        with other.lock():
            other.set_frozen(False)
        self.assertFalse(self.state.is_frozen())

    def test_waiting_lock_times_out_with_the_original_holder_still_active(self):
        other = self.open_state()
        with self.state.lock():
            with mock.patch('orchestrator.state.time.monotonic', side_effect=[0, 0, 0.5]), \
                    mock.patch('orchestrator.state.time.sleep') as wait:
                with self.assertRaises(StateLockedError):
                    with other.lock(wait_seconds=0.5):
                        self.fail('The second holder acquired the lock')
                wait.assert_called_once_with(0.5)

    def test_waiting_lock_recovers_if_the_holder_releases_before_the_deadline(self):
        other = self.open_state()
        with ExitStack() as holder:
            holder.enter_context(self.state.lock())
            with mock.patch('orchestrator.state.time.monotonic', side_effect=[0, 0, 0.5]), \
                    mock.patch('orchestrator.state.time.sleep', side_effect=lambda _: holder.close()) as wait:
                with other.lock(wait_seconds=1):
                    other.set_frozen(True)
                wait.assert_called_once_with(0.5)
        self.assertTrue(self.state.is_frozen())

    def test_atomic_replace_writes_a_complete_file_in_the_same_directory(self):
        self.state.set_frozen(True)
        real_replace = os.replace
        temporary_paths = []

        def replace(source, destination):
            source = Path(source)
            self.assertEqual(source.parent, self.path.parent)
            self.assertNotEqual(source, self.path)
            self.assertEqual(Path(destination), self.path)
            self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["frozen"])
            self.assertFalse(json.loads(source.read_text(encoding="utf-8"))["frozen"])
            temporary_paths.append(source)
            real_replace(source, destination)

        with mock.patch("orchestrator.state.os.replace", side_effect=replace) as replace_mock:
            self.state.set_frozen(False)
        replace_mock.assert_called_once()
        self.assertFalse(self.state.is_frozen())
        self.assertFalse(temporary_paths[0].exists())

    def test_failed_replace_keeps_previous_state_and_cleans_up_temp_file(self):
        self.state.set_frozen(True)
        before = self.path.read_bytes()
        with mock.patch("orchestrator.state.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.state.set_frozen(False)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertCountEqual(self.directory.iterdir(), [self.path, self.state.lock_path])

    def test_corrupt_state_is_reported_and_preserved(self):
        for bad in (b"{broken", b"\xff", b"[]", b'{"outbox": {}}'):
            with self.subTest(bad=bad):
                self.path.write_bytes(bad)
                with self.assertRaisesRegex(StateCorruptError, "watch-state.json"):
                    self.state.read()
                with self.assertRaises(StateCorruptError):
                    self.state.set_frozen(True)
                self.assertEqual(self.path.read_bytes(), bad)

    def test_heartbeat_is_fresh_through_the_requested_limit(self):
        self.assertFalse(self.state.heartbeat_is_fresh(5))
        self.now = NOW.astimezone(timezone(timedelta(hours=8)))
        self.state.write_heartbeat()
        self.assertEqual(self.state.read()["heartbeat"], STAMP)
        self.now = NOW + timedelta(minutes=5)
        self.assertTrue(self.open_state().heartbeat_is_fresh(5))
        self.now += timedelta(microseconds=1)
        self.assertFalse(self.state.heartbeat_is_fresh(5))
        self.now = NOW - timedelta(seconds=1)
        self.assertFalse(self.state.heartbeat_is_fresh(5))

    def test_freeze_and_clear(self):
        self.assertFalse(self.state.is_frozen())
        self.state.set_frozen(True)
        self.assertTrue(self.open_state().is_frozen())
        self.state.set_frozen(False)
        self.assertFalse(self.open_state().is_frozen())

    def test_pr_record_updates_preserve_validation_fields(self):
        self.assertIsNone(self.state.get_pr(REPO, PR))
        self.state.set_pr(REPO, PR, state="automerge-requested", validatedHeadOid=HEAD,
                          validatedBaseOid=BASE, since=STAMP, notify="author")
        self.state.pause_pr(REPO, PR, "Head changed", "Run verification again")
        expected = {
            "state": "paused", "validatedHeadOid": HEAD, "validatedBaseOid": BASE,
            "since": STAMP, "notify": "author",
            "pause": {"reason": "Head changed", "at": STAMP, "recovery": "Run verification again"},
        }
        self.assertEqual(self.open_state().get_pr(REPO, PR), expected)
        self.assertEqual(self.state.read()["prs"], {f"{REPO}#{PR}": expected})
        self.state.set_pr(REPO, PR, state="automerge-requested", pause=None)
        self.assertIsNone(self.state.get_pr(REPO, PR)["pause"])

    def test_runs_use_run_id_and_attempt_even_when_sha_is_the_same(self):
        self.assertIsNone(self.state.get_run(REPO, 10, 1))
        self.state.set_run(REPO, 10, 1, event="push", headSha=HEAD, state="red-classified")
        self.state.set_run(REPO, 10, 2, event="push", headSha=HEAD, state="pending")
        self.state.set_run(REPO, 11, 1, event="push", headSha=HEAD, state="green")
        self.state.set_run(REPO, 10, 2, state="green")
        self.assertEqual(set(self.state.read()["runs"]), {f"{REPO}:10:1", f"{REPO}:10:2", f"{REPO}:11:1"})
        self.assertEqual(self.open_state().get_run(REPO, 10, 1)["state"], "red-classified")
        self.assertEqual(self.state.get_run(REPO, 10, 2), {"event": "push", "headSha": HEAD, "state": "green"})

    def test_narrowing_and_resume_preserve_repository_cursor(self):
        self.assertIsNone(self.state.get_cursor(REPO))
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.state.set_cursor(REPO, 10)
        source = f"{REPO}:11:2"
        self.state.narrow_repo(REPO, "Main tests failed", source)
        self.state.set_cursor(REPO, 11)
        self.assertEqual(self.open_state().get_narrowed(REPO), {
            "reason": "Main tests failed", "at": STAMP, "sourceRun": source,
        })
        self.state.resume(REPO)
        self.state.resume(REPO)
        self.assertIsNone(self.open_state().get_narrowed(REPO))
        self.assertEqual(self.open_state().get_cursor(REPO), 11)
        self.assertEqual(self.state.read()["repos"], {REPO: {"cursor": 11}})

    def test_repairs_count_unique_commits_per_pr_and_reason(self):
        self.assertEqual(self.state.repair_count(REPO, PR, "tests"), 0)
        self.assertEqual(self.state.record_repair(REPO, PR, "tests", HEAD), 1)
        self.assertEqual(self.open_state().record_repair(REPO, PR, "tests", HEAD), 1)
        self.assertEqual(self.state.record_repair(REPO, PR, "tests", BASE), 2)
        self.state.record_repair(REPO, PR, "lint", HEAD)
        self.assertEqual(self.open_state().repair_count(REPO, PR, "tests"), 2)
        self.assertEqual(self.state.repair_count(REPO, PR, "lint"), 1)
        self.assertEqual(self.state.repair_count(REPO, PR + 1, "tests"), 0)
        self.assertEqual(self.state.read()["repairs"], {f"{REPO}#{PR}": {"tests": [HEAD, BASE], "lint": [HEAD]}})

    def test_failure_on_other_head_uses_the_prs_persisted_failure_records(self):
        state = self.open_state()
        self.assertFalse(state.has_failure_on_other_head(REPO, PR, HEAD))
        self.assertFalse(self.path.exists())
        self.state.record_failure(REPO, PR, 'case:R9', HEAD)
        self.assertFalse(state.has_failure_on_other_head(REPO, PR, HEAD))
        self.assertTrue(state.has_failure_on_other_head(REPO, PR, BASE))
        self.assertFalse(state.has_failure_on_other_head(REPO, PR + 1, BASE))
        self.assertFalse(state.has_failure_on_other_head('owner/other', PR, BASE))

    def test_failure_on_other_head_includes_state_with_only_a_counted_repair(self):
        self.state.record_repair(REPO, PR, 'check:make test', HEAD)
        state = self.open_state()
        self.assertFalse(state.has_failure_on_other_head(REPO, PR, HEAD))
        self.assertTrue(state.has_failure_on_other_head(REPO, PR, BASE))

    def test_pending_intent_survives_a_process_exit_and_is_completed_once(self):
        key = f"{REPO}:{PR}:{HEAD}:enable-automerge"
        detail = {"pr": PR, "head": HEAD}
        child = subprocess.run(
            [sys.executable, "-B", "-c", """\
import json
import os
import sys
from orchestrator.state import WatchState

state = WatchState(sys.argv[1])
with state.lock():
    assert state.intend(sys.argv[2], json.loads(sys.argv[3]))
    os._exit(17)
""", str(self.directory), key, json.dumps(detail)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(child.returncode, 17, child.stderr)

        reopened = self.open_state()
        self.assertEqual(reopened.pending_intents(), {key: detail})
        self.assertFalse(reopened.is_done(key))
        self.assertFalse(reopened.intend(key, {"pr": PR, "head": BASE}))
        self.assertEqual(reopened.pending_intents(), {key: detail})
        reopened.mark_done(key)
        reopened.mark_done(key)
        self.assertTrue(self.open_state().is_done(key))
        self.assertFalse(reopened.intend(key, detail))
        self.assertEqual(reopened.pending_intents(), {})
        self.assertEqual(reopened.read()["done"], [key])

    def test_notification_deduplicates_and_only_acknowledged_entry_is_removed(self):
        self.assertTrue(self.state.enqueue_notification("author", "Paused", "notice-1"))
        self.assertFalse(self.open_state().enqueue_notification("other", "Changed body", "notice-1"))
        self.assertTrue(self.state.enqueue_notification("user", "Resumed", "notice-2"))
        first = {"target": "author", "body": "Paused", "key": "notice-1"}
        second = {"target": "user", "body": "Resumed", "key": "notice-2"}
        self.assertEqual(self.open_state().pending_notifications(), [first, second])
        self.state.dequeue_notification("unknown")
        self.state.dequeue_notification("notice-1")
        self.state.dequeue_notification("notice-1")
        self.assertEqual(self.open_state().pending_notifications(), [second])
        self.assertTrue(self.open_state().is_done("notice-1"))
        self.assertFalse(self.state.enqueue_notification("author", "Paused", "notice-1"))
        self.state.dequeue_notification("notice-2")
        self.assertEqual(self.open_state().pending_notifications(), [])
