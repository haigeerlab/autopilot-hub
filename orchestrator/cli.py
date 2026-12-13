"""`autopilot run`: drive one PR with the local orchestrator (slice 10). See orchestrator/flow.py.

    python3 -B orchestrator/cli.py run --repo haigeerlab/autopilot-sandbox --pr 1 [--dry-run] [--json]
        [--notify SESSION] [--author-host claude-code|codex]
    python3 -B orchestrator/cli.py authorize --repo owner/name --quote "..." --session "..." [--replace]
    python3 -B orchestrator/cli.py authorize --repo owner/name --revoke
    python3 -B orchestrator/cli.py followups --repo haigeerlab/autopilot-sandbox --pr 1 [--json]
    python3 -B orchestrator/cli.py batch --repo haigeerlab/autopilot-sandbox [--dry-run]
    python3 -B orchestrator/cli.py release --repo haigeerlab/autopilot-sandbox --target SHA [--version V] [--dry-run]
    python3 -B orchestrator/cli.py release --repo haigeerlab/autopilot-sandbox --tag v1.0.0
    python3 -B orchestrator/cli.py release --repo haigeerlab/autopilot-sandbox --resume 9 [--confirm "..."]

Run exit codes: 0 merged, auto-merge enabled, handed to the user, or successful dry run;
1 stopped or paused; 2 bad invocation or environment. Release uses 0 for completed and 1 for waiting.
"""
import argparse
import base64
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admission import decide as d
from checkup import workflow
from checkup import yamlsub
from core import lifecycle
from degrade.run import ApiError, NotFound, parse_pages
from orchestrator import batch, flow, report, token as tokens, watch
from orchestrator.state import StateCorruptError, StateLockedError, WatchState
from pipeline import engine, model as pipeline_model, release_gate, solo
from risk import tiers as risk_tiers
from risk.tiers import REPO_CONFIGS

HUB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.expanduser("~/.autopilot")
DELEGATE_CACHE = os.path.expanduser("~/.claude/plugins/cache/delegate-marketplace/delegate")
SPEC_GUARD_CACHE = os.path.expanduser("~/.claude/plugins/cache/spec-guard-marketplace/spec-guard")
DELEGATE_AGY = os.path.expanduser("~/.gemini/config/plugins/delegate")
SPEC_GUARD_AGY = os.path.expanduser("~/.gemini/config/plugins/spec-guard")
PLUGIN_MANIFESTS = (".antigravity-plugin/plugin.json", ".claude-plugin/plugin.json")
SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM")
DELEGATE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "CODEX_HOME",
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "no_proxy", "all_proxy")
CHECK_TIMEOUT = 15 * 60
REVIEW_TIMEOUT = 30 * 60
RELEASE_TIMEOUT = 30 * 60
WATCH_LOCK_WAIT = 30
AUTHORIZATION_MAX_BYTES = 64 * 1024
AUTHORIZATION_RECORD_MAX_BYTES = 16 * 1024
DELEGATE_AI_MINIMUM = (0, 13, 2)
WRITE = {"contents": "write", "pull_requests": "write", "issues": "write"}
RUN_WRITE = dict(WRITE, statuses="write")
WATCH = dict(WRITE, contents="read", statuses="read", actions="write")
WATCH_DISABLE = {"contents": "write", "pull_requests": "write"}
WATCH_NARROW = {"contents": "write", "pull_requests": "write"}
READ = {"contents": "read", "pull_requests": "read", "issues": "read"}
RELEASE_TAG = {"contents": "write"}
RELEASE_READ = {"actions": "read", "contents": "read"}


def _newest(cache, minimum, rel):
    try:
        versions = [v for v in os.listdir(cache) if re.fullmatch(r"\d+\.\d+\.\d+", v)]
    except OSError:
        return None
    versions = [v for v in versions if tuple(map(int, v.split("."))) >= minimum]
    if not versions:
        return None
    best = max(versions, key=lambda v: tuple(map(int, v.split("."))))
    return os.path.join(cache, best, rel)


def _plugin_version(root):
    """Read ((major, minor, patch), raw_version) from .antigravity-plugin or .claude-plugin manifest."""
    base = Path(root)
    for rel in PLUGIN_MANIFESTS:
        manifest = base / rel
        try:
            is_file = manifest.is_file()
        except OSError:
            return None, None
        if not is_file:
            continue
        try:
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        raw = metadata.get("version") if isinstance(metadata, dict) else None
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", raw):
            return None, None
        parts = tuple(int(part) for part in raw.split("."))
        return (parts + (0,))[:3], raw
    return None, None


def _agy_plugin(folder, minimum, rel=""):
    if not folder or not os.path.isdir(folder):
        return None
    version, _ = _plugin_version(folder)
    if version is None or version < minimum:
        return None
    if not rel:
        return folder
    target = os.path.join(folder, rel)
    return target if os.path.isfile(target) else None


def find_delegate():
    return (os.environ.get("AUTOPILOT_DELEGATE")
            or _newest(DELEGATE_CACHE, (0, 10, 0), "scripts/delegate-exec.sh")
            or _agy_plugin(DELEGATE_AGY, (0, 10, 0), "scripts/delegate-exec.sh"))


def authorization_path(repo):
    if (not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}", repo)
            or repo.split("/")[1] in (".", "..")):
        raise ValueError("授权仓库须使用 GitHub 的 owner/name")
    return Path(STATE) / "authorizations" / (repo.replace("/", "__") + ".md")


@contextlib.contextmanager
def authorization_lock(path, mode):
    # Lock the directory so replacement and revocation share the same lock as readers.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def _authorization_sha256(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= AUTHORIZATION_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            contents = handle.read(AUTHORIZATION_MAX_BYTES + 1)
        if len(contents) <= AUTHORIZATION_MAX_BYTES and contents.decode("utf-8").strip():
            return hashlib.sha256(contents).hexdigest()
        return None
    finally:
        os.close(fd)


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _read_delegate_result(output, clone):
    # On success delegate emits the result path immediately before its final run line on stdout.
    announcement = re.search(r"^delegate: result=([^\n]+)\ndelegate: run_id=(\S+) status=\S+ "
                             r"resumable=(?:true|false)\s*\Z", output, re.M)
    if announcement is None:
        return None, "delegate 没有在 stdout 报告本次运行的结果文件路径"
    path, run_id = announcement.groups()
    try:
        fd = os.open(Path(clone, path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, "无法读取 delegate 结果文件（不是普通文件）"
            result = json.load(handle, parse_constant=_reject_json_constant)
    except OSError:
        return None, "无法读取 delegate 结果文件"
    except (ValueError, RecursionError):
        return None, "delegate 结果文件 JSON 无法解析"
    if not isinstance(result, dict):
        return None, "delegate 结果文件 JSON 缺少结果对象"
    if result.get("runId") != run_id:
        return None, "delegate 结果文件运行编号与本次运行不一致"
    if result.get("status") != "done":
        return None, "delegate 结果文件状态不是 done"
    return result, None


def find_project_config():
    """spec-guard 0.91+ `hooks/project_config.py` (slice 11 runs its `narrow`)."""
    return (os.environ.get("AUTOPILOT_SPEC_GUARD_CONFIG")
            or _newest(SPEC_GUARD_CACHE, (0, 91, 0), "hooks/project_config.py")
            or _agy_plugin(SPEC_GUARD_AGY, (0, 91, 0), "hooks/project_config.py"))


def find_map_view():
    """spec-guard 0.91+ `hooks/map_view.py` (slice 12 reads each module's review state on the head commit)."""
    root = os.environ.get("AUTOPILOT_SPEC_GUARD_ROOT")
    if root:
        return os.path.join(root, "hooks", "map_view.py")
    return (os.environ.get("AUTOPILOT_SPEC_GUARD_MAP")
            or _newest(SPEC_GUARD_CACHE, (0, 91, 0), "hooks/map_view.py")
            or _agy_plugin(SPEC_GUARD_AGY, (0, 91, 0), "hooks/map_view.py"))


def find_spec_guard_root(minimum=(0, 92, 0)):
    """Find the installed plugin satisfying the requested minimum version."""
    root = os.environ.get("AUTOPILOT_SPEC_GUARD_ROOT")
    if root:
        if minimum >= (0, 96, 0):
            version, _ = _plugin_version(root)
            if version is None or version < minimum:
                return None
        return root
    return _newest(SPEC_GUARD_CACHE, minimum, "") or _agy_plugin(SPEC_GUARD_AGY, minimum)


def verification_plugin():
    root = find_spec_guard_root((0, 96, 0))
    if not root or any(not os.path.isfile(os.path.join(root, "hooks", name))
                       for name in ("regression_view.py", "verification.py", "map_view.py")):
        raise flow.Stop("verification", "找不到 spec-guard 0.96.0 以上版本，可设 AUTOPILOT_SPEC_GUARD_ROOT")
    return root


def _git_env(token, environment=None):
    auth = base64.b64encode(("x-access-token:%s" % token).encode()).decode()
    return dict(_clean_env() if environment is None else environment, GIT_CONFIG_COUNT="1", GIT_TERMINAL_PROMPT="0",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0="AUTHORIZATION: basic %s" % auth)


def _clean_env():
    return {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")}


def _isolated_release_env(source, home):
    """Build the release clone's environment without inheriting credentials or Git configuration."""
    return dict({key: source[key] for key in SAFE_ENV if key in source},
                HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false", SSH_ASKPASS="/bin/false")


def _release_command_env(environment, version, repo, issue, target):
    env = dict(environment, AUTOPILOT_VERSION=version, AUTOPILOT_REPO=repo,
               AUTOPILOT_RELEASE_ISSUE=str(issue), AUTOPILOT_HUB=HUB)
    if target is not None:
        env.update(AUTOPILOT_RELEASE_VERSION=version, AUTOPILOT_RELEASE_TARGET=target)
    return env


def _release_command(root, command, environment, version, repo, issue, target):
    env = _release_command_env(environment, version, repo, issue, target)
    args = ["/bin/sh", "-c", command]
    timeout_message = "\n命令超过 30 分钟，已停止"
    try:
        if target is not None:
            # A background child inheriting stdout must not delay cleanup after the shell exits.
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as capture:
                process = subprocess.Popen(args, cwd=root, env=env, stdout=capture, stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    exit_code = process.wait(timeout=RELEASE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    exit_code = None
                finally:
                    if not _stop_delegate_group(process):
                        raise flow.Stop("release", "无法确认发布命令的进程组已退出")
                capture.seek(0)
                output = capture.read()
                if exit_code is None:
                    return {"exit": 124, "output": output + timeout_message}
                return {"exit": exit_code, "output": output}
        result = subprocess.run(args, cwd=root, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                errors="replace", stdin=subprocess.DEVNULL, timeout=RELEASE_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        output = error.output or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return {"exit": 124, "output": output + timeout_message}
    except OSError as error:
        raise flow.Stop("release", "发布命令无法启动：%s" % error) from error
    return {"exit": result.returncode, "output": result.stdout}


def _release_file_evidence(root, path):
    """Hash an existing file only when its resolved path stays inside the clone."""
    root = Path(root).resolve()
    try:
        artifact = (root / path).resolve()
        relative = artifact.relative_to(root)
        if not artifact.is_file():
            return None
        digest = hashlib.sha256()
        with artifact.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except (OSError, ValueError, RuntimeError):
        return None
    return {"path": relative.as_posix(), "sha256": digest.hexdigest()}


def _stop_delegate_group(process):
    for sig, wait_seconds in ((signal.SIGTERM, 2), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            process.poll()
            return True
        except PermissionError:
            return False
        deadline = time.monotonic() + wait_seconds
        while True:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                # The group has not been confirmed gone. Keep waiting within the signal deadline.
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    return False


class Work:
    """A throwaway clone with the base branch tip and the PR head fetched."""

    def __init__(self, root, repo, pr, token, delegate, *, find_merge_base=True):
        self.root, self.pr, self.delegate = root, pr, delegate
        self.repo = repo
        self.head, self.base_ref = pr["head"]["sha"], pr["base"]["ref"]
        self.git_env = _git_env(token)
        self.git("init", "-q")
        self.git("fetch", "-q", "--no-tags", "https://github.com/%s" % repo,
                 "+refs/heads/%s:refs/remotes/base" % self.base_ref, self.head)
        # Let spec-guard's scope_base find the fetched base when trimming a rework.
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/base")
        self.base_tip = self.git("rev-parse", "refs/remotes/base").strip()
        if find_merge_base:
            self.merge_base = self.git("merge-base", self.base_tip, self.head).strip()

    def _git_process(self, *args):
        try:
            return subprocess.run(["git", "-C", self.root] + list(args), env=self.git_env, capture_output=True,
                                  text=True, stdin=subprocess.DEVNULL, timeout=300)
        except subprocess.TimeoutExpired as error:
            raise flow.Stop("clone", f"git {args[0]} 超时") from error

    def git(self, *args):
        r = self._git_process(*args)
        if r.returncode != 0:
            raise flow.Stop("clone", "git %s 失败：%s" % (args[0], r.stderr.strip()[:300]))
        return r.stdout

    def find_check(self):
        """The check command as registered on the BASE branch, so a PR cannot swap it for `true`."""
        self.git("checkout", "-q", "--detach", self.base_tip)
        return workflow.find_check(self.root)["command"]

    def read_pipeline(self):
        """Read the fetched base commit without changing the PR checkout or its artifacts."""
        path = ".github/autopr/pipeline.yml"
        if not self.git("ls-tree", "--name-only", self.base_tip, "--", path).strip():
            return None
        return self.git("show", self.base_tip + ":" + path)

    def run_check(self, command):
        self.git("checkout", "-q", "--detach", self.head)
        env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
        try:
            r = subprocess.run(["/bin/sh", "-c", command], cwd=self.root, env=env, capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            reason = "检查 `%s` 超过 %d 分钟没结束" % (command, CHECK_TIMEOUT // 60)
            raise flow.Stop("check", reason, failures={f"check:{command}": reason})
        return flow.check_result(r.returncode, r.stdout + "\n" + r.stderr)

    def regression(self, module, ref):
        plugin = verification_plugin()
        try:
            result = subprocess.run(["python3", "-B", os.path.join(plugin, "hooks", "regression_view.py"),
                                     "--json", "--project", self.root, "--module", module, "--ref", ref],
                                    cwd=self.root, env=_clean_env(), capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=120)
            try:
                data = json.loads(result.stdout)
            except ValueError:
                data = None
            return result.returncode, data
        except (OSError, subprocess.TimeoutExpired):
            return 4, {"error": "unreadable"}

    def patch_id(self):
        try:
            diff = self.git("diff", self.merge_base, self.head)
            result = subprocess.run(["git", "patch-id", "--stable"], input=diff, cwd=self.root,
                                    env=_clean_env(), capture_output=True, text=True, timeout=120)
            value = result.stdout.split()[0] if result.stdout.split() else ""
            if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise flow.Stop("verification", "算不出补丁指纹")
            return value
        except (OSError, subprocess.TimeoutExpired, flow.Stop) as error:
            raise flow.Stop("verification", "算不出补丁指纹") from error

    def run_case(self, command, sha):
        env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
        try:
            # Checkout and cleanup also receive no inherited Git authentication.
            for args in (("checkout", "-q", "-f", "--detach", sha), ("clean", "-q", "-ffdx")):
                result = subprocess.run(["git", "-C", self.root] + list(args), env=env,
                                        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
                if result.returncode:
                    return {"exit": None, "timeout": False, "output": "准备验证检出失败"}
            result = subprocess.run(["/bin/sh", "-c", command], cwd=self.root, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", stdin=subprocess.DEVNULL, timeout=CHECK_TIMEOUT)
            return {"exit": result.returncode, "timeout": False, "output": result.stdout}
        except subprocess.TimeoutExpired as error:
            output = error.output or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            return {"exit": None, "timeout": True, "output": output + "\n执行超时"}
        except OSError:
            return {"exit": None, "timeout": False, "output": "验证命令无法启动"}

    def run_delegate(self, backend, sha, task):
        """Run delegate against a fresh local copy of the pinned PR commit."""
        script = self.delegate or find_delegate()
        if not script or not os.path.isfile(script):
            return None, "找不到 delegate-exec.sh"
        try:
            script = Path(script).resolve()
            version_tuple, version = _plugin_version(script.parent.parent)
        except (OSError, RuntimeError):
            return None, "无法确认 delegate 版本"
        if version_tuple is None:
            return None, "无法确认 delegate 版本"
        if version_tuple < DELEGATE_AI_MINIMUM:
            return None, f"delegate 版本低于 0.13.2（{version}）"

        missing = "没有记录打开自动路的授权，或授权文件不可用"
        try:
            path = authorization_path(self.repo)
            with authorization_lock(path, fcntl.LOCK_SH):
                digest = _authorization_sha256(path)
                if digest is None:
                    return None, missing
                expected_path = os.path.realpath(path)
                run, reason = self._run_delegate_in_clone(script, backend, sha, task, path)
                if reason is not None:
                    return run, reason
                reason = flow.delegate_authorization_problem(
                    run["authorization"], digest, expected_path=expected_path)
                if reason is None:
                    run["hubAuthorizationSha256"] = digest
                return run, reason
        except (OSError, ValueError):
            return None, missing

    def _run_delegate_in_clone(self, script, backend, sha, task, authorization):
        git_env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
        delegate_env = {k: v for k, v in os.environ.items() if k in DELEGATE_ENV or k.startswith("LC_")}
        group_stopped = True
        try:
            tmp = tempfile.mkdtemp(prefix="autopilot-ai-case-")
            try:
                clone = os.path.realpath(os.path.join(tmp, "repo"))
                for args in (("clone", "-q", "--no-hardlinks", "--no-checkout", "--", self.root, clone),
                             ("-C", clone, "checkout", "-q", "--detach", sha),
                             ("-C", clone, "remote", "remove", "origin")):
                    subprocess.run(["git", *args], env=git_env, check=True, capture_output=True,
                                   stdin=subprocess.DEVNULL, timeout=120)
                command = ["bash", str(script), "run", "--backend", backend, "--write",
                           "--authorized-by", str(authorization), "--", task]
                process = subprocess.Popen(command, cwd=clone, env=delegate_env,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                                           errors="replace", stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    with process.stdout:
                        output, _ = process.communicate(timeout=CHECK_TIMEOUT)
                finally:
                    group_stopped = _stop_delegate_group(process)
                if not group_stopped:
                    return None, "无法确认 delegate 进程组已退出，已保留临时克隆"
                run = dict(stdout=output)
                if process.returncode:
                    return run, f"delegate 后端 {backend} 执行失败（退出码 {process.returncode}）"
                result, reason = _read_delegate_result(output, clone)
                if reason is None:
                    run["authorization"] = result.get("authorization")
                return run, reason
            finally:
                if group_stopped:
                    shutil.rmtree(tmp)
        except subprocess.CalledProcessError:
            return None, "准备用例的独立克隆失败"
        except subprocess.TimeoutExpired:
            if not group_stopped:
                return None, "执行 delegate 超时，无法确认进程组已退出，已保留临时克隆"
            return None, "准备克隆或执行 delegate 超时"
        except (OSError, ValueError):
            return None, "无法准备克隆或启动 delegate"

    def run_release(self, command, version, repo, issue, *, target=None):
        """Run at the pinned release commit with combined output and no GitHub tokens."""
        # Steps intentionally have no hub credentials for git push: release preparation
        # only creates local commits. Authentication stays in git_env for hub Git calls.
        return _release_command(self.root, command, _clean_env(), version, repo, issue, target)

    def file_evidence(self, path):
        return _release_file_evidence(self.root, path)

    def base_view(self):
        """Run spec-guard's map view on the fetched base commit; None if unavailable."""
        self.git("checkout", "-q", "--detach", self.base_tip)
        script = find_map_view()
        if not script or not os.path.exists(script):
            return None
        try:
            result = subprocess.run(["python3", "-B", script, "--json", "--project", self.root], cwd=self.root,
                                    env=_clean_env(), capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=120)
            return json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    def module_view(self):
        """spec-guard's map view of the head commit (the clone is on head after run_check); None if unavailable."""
        script = find_map_view()
        if not script or not os.path.exists(script):
            return None
        self.git("checkout", "-q", "--detach", self.head)
        try:
            r = subprocess.run(["python3", "-B", script, "--json", "--project", self.root], cwd=self.root,
                               env=_clean_env(), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        except subprocess.TimeoutExpired:
            return None
        try:
            return json.loads(r.stdout) if r.returncode == 0 else None
        except ValueError:
            return None

    def in_scope(self, module):
        """True when spec-guard's scopeCheck puts every file changed since the merge base inside the module's scope.

        Only used to explain a stop; any failure (no plugin, refused, unreadable) is simply False.
        """
        root = find_spec_guard_root((0, 96, 0))
        script = os.path.join(root, "hooks", "module_scope.py") if root else None
        if not script or not os.path.isfile(script):
            return False
        try:
            # scopeCheck also counts uncommitted and untracked files, so drop what the checks left behind.
            self.git("checkout", "-q", "-f", "--detach", self.head)
            self.git("clean", "-q", "-ffdx")
            r = subprocess.run(["python3", "-B", script, "check", "--project", self.root, "--module", module,
                                "--base", self.merge_base, "--format", "json"], cwd=self.root, env=_clean_env(),
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
            data = json.loads(r.stdout) if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError, flow.Stop):
            return False
        return isinstance(data, dict) and data.get("outside") == 0 and bool(data.get("files"))

    def _scope_base(self, module, *, checkout=None):
        """Read spec-guard's scope_base in the selected checkout."""
        root = find_spec_guard_root((0, 96, 0)) if module else None
        hooks = os.path.join(root, "hooks") if root else None
        if hooks and os.path.isfile(os.path.join(hooks, "module_scope.py")):
            # scope_base also works for modules without an explicit scope boundary.
            code = ("import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
                    "from module_scope import scope_base\nprint(scope_base(Path(sys.argv[2]), sys.argv[3]) or '')")
            try:
                if checkout is not None:
                    self.git("checkout", "-q", "--detach", checkout)
                result = subprocess.run([sys.executable, "-I", "-B", "-c", code, hooks, self.root, module],
                                        cwd=self.root, env=_clean_env(), capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, timeout=120)
                candidate = result.stdout.strip()
                if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", candidate):
                    return candidate
            except (OSError, subprocess.TimeoutExpired, UnicodeError, flow.Stop):
                pass
        return None

    def changed_existing_files(self, module):
        """Return baseline evidence and changed paths already present at that baseline."""
        baseline = {"sha": self.merge_base, "source": "merge-base"}
        candidate = self._scope_base(module, checkout=self.base_tip)
        if candidate:
            try:
                candidate = self.git("rev-parse", "--verify", candidate + "^{commit}").strip()
                self.git("merge-base", "--is-ancestor", candidate, self.merge_base)
            except flow.Stop:
                baseline["fallbackReason"] = "scope-base-not-ancestor"
            except (OSError, subprocess.TimeoutExpired, UnicodeError):
                pass
            else:
                baseline = {"sha": candidate, "source": "scope_base"}
        # Only the PR's own changes count (merge base -> head): changes that reached main after the
        # baseline are not the PR's doing. Of those, keep paths that already existed at the baseline.
        # Disabling rename detection treats a moved test as a deletion of the existing path.
        paths = self.git("diff", "--name-only", "--no-renames", "--diff-filter=a", "-z", self.merge_base, self.head, "--")
        existing = set(self.git("ls-tree", "-r", "--name-only", "-z", baseline["sha"]).split("\0"))
        return baseline, [path for path in paths.split("\0") if path and path in existing]

    def release_scope_bases(self, modules):
        if not modules:
            return {}
        # A detached HEAD already on main lets scope_base trim a rework's baseline to
        # the release target itself. Present the target as a local default-branch snapshot.
        default = "refs/remotes/origin/HEAD"
        saved = self.git("symbolic-ref", default).strip()
        self.git("checkout", "-q", "-b", self.base_ref, self.head)
        try:
            self.git("symbolic-ref", default, f"refs/remotes/origin/{self.base_ref}")
            return {module: self._scope_base(module) for module in modules}
        finally:
            self.git("checkout", "-q", "--detach", self.head)
            self.git("branch", "-D", "--", self.base_ref)
            self.git("symbolic-ref", default, saved)

    def release_is_ancestor(self, older, newer):
        if older == newer:
            return True
        if not all(isinstance(sha, str) and engine.SHA.fullmatch(sha) for sha in (older, newer)):
            raise flow.Stop("history", "无法核对发布历史：缺少完整提交 SHA")
        result = self._git_process("merge-base", "--is-ancestor", older, newer)
        if result.returncode in (0, 1):
            return result.returncode == 0
        # A PR merged elsewhere can point to a commit absent from this full branch/tag fetch.
        if any(self._git_process("cat-file", "-t", sha).returncode != 0 for sha in (older, newer)):
            return False
        raise flow.Stop("history", "无法核对发布提交的祖先关系：" + result.stderr.strip()[:300])

    def release_tags(self):
        tags = self.git("for-each-ref", "--format=%(refname:strip=2)", "refs/tags").splitlines()
        return [(tag, self.git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").strip())
                for tag in tags if release_gate.VERSION_TAG.fullmatch(tag)]

    def release_commits(self, previous, target):
        return self.git("rev-list", "--topo-order", f"{previous}..{target}" if previous else target).splitlines()

    def release_main_workflows(self):
        """Read the main CI names declared by the pinned tree's degrade callers."""
        prefix = f"{engine.HUB_REPO}/.github/workflows/degrade.yml@"
        paths = self.git("ls-tree", "-r", "--name-only", "-z", self.head, "--", ".github/workflows/").split("\0")
        names = set()
        for path in paths:
            if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path):
                continue
            text = self.git("show", f"{self.head}:{path}")
            if prefix not in text.casefold():
                continue
            config = yamlsub.loads(text)
            if not isinstance(config, dict):
                raise flow.Stop("eligibility", f"无法读取降级 caller {path}")
            if not any(isinstance(job, dict) and isinstance(job.get("uses"), str)
                       and job["uses"].casefold().startswith(prefix) for job in workflow.jobs(config)):
                continue
            events = config.get("on")
            run = events.get("workflow_run") if isinstance(events, dict) else None
            declared = run.get("workflows") if isinstance(run, dict) else None
            if (not isinstance(declared, list) or not declared
                    or any(not isinstance(item, str) or not item.strip() for item in declared)):
                raise flow.Stop("eligibility", f"降级 caller {path} 未正确声明 workflow_run.workflows")
            names.update(declared)
        return names

    def release_risk(self, base, target):
        # Include touched paths even if a later commit reverted the change before target.
        paths = self.git("log", "--format=", "--name-only", "--no-renames", "-m", "-z",
                         f"{base}..{target}", "--").split("\0")
        files = {path: {"filename": path} for path in paths if path}
        for entry in self.git("diff", "--numstat", "--no-renames", "-z", base, target, "--").split("\0"):
            if entry:
                added, deleted, path = entry.split("\t", 2)
                files[path] = {"filename": path, "additions": int(added) if added != "-" else 0,
                               "deletions": int(deleted) if deleted != "-" else 0}
        for path, item in files.items():
            if not risk_tiers.is_version_manifest(path):
                continue
            if (self._git_process("cat-file", "-e", f"{base}:{path}").returncode != 0
                    or self._git_process("cat-file", "-e", f"{target}:{path}").returncode != 0):
                continue
            commit_shas = self.git("log", "--format=%H", "--no-merges", f"{base}..{target}", "--", path).splitlines()
            if not commit_shas:
                continue
            if all(risk_tiers.version_bump_tier(
                    path, self.git("diff-tree", "-p", "--no-renames", sha, "--", path))
                   for sha in commit_shas):
                net_patch = self.git("diff", "--no-renames", base, target, "--", path)
                if risk_tiers.version_bump_tier(path, net_patch):
                    item["patch"] = net_patch
        config = None
        for path in REPO_CONFIGS:
            if self.git("ls-tree", "--name-only", target, "--", path).strip():
                text = self.git("show", f"{target}:{path}")
                config = yamlsub.loads(text) if path.endswith(".yml") else json.loads(text)
                if not isinstance(config, dict):
                    raise flow.Stop("risk", f"目标提交的风险配置 {path} 必须是映射")
                break
        return risk_tiers.classify(list(files.values()), risk_tiers.load_templates(), config)

    @staticmethod
    def _parse(r):
        try:
            report = json.loads(r.stdout)
        except ValueError:
            return {"execution_status": "failed", "review_outcome": None}
        return report if isinstance(report, dict) else {"execution_status": "failed"}


class ReleaseClone:
    """An independent Git directory with a scrubbed environment."""

    def __init__(self, root, environment, step, timeout):
        self.root, self.environment, self.step = str(root), environment, step
        self.deadline = None if timeout is None else time.monotonic() + timeout

    def git(self, *args, environment=None):
        command = ["git", "-C", self.root, "--no-replace-objects", *args]
        operation = args[2] if args[0] == "-c" else args[0]
        timeout = 300 if self.deadline is None else min(300, self.deadline - time.monotonic())
        try:
            if timeout <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            result = subprocess.run(command, env=self.environment if environment is None else environment,
                                    capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                                    timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise flow.Stop(self.step, f"git {operation} 超时") from error
        if result.returncode:
            raise flow.Stop(self.step, f"git {operation} 失败：{result.stderr.strip()[:300]}")
        return result.stdout

    def run_release(self, command, version, repo, issue, *, target):
        return _release_command(self.root, command, self.environment, version, repo, issue, target)

    def file_evidence(self, path):
        return _release_file_evidence(self.root, path)


class LocalIO:
    def __init__(self, token, delegate, *, automerge_target=None, release_template=None):
        self.token, self.delegate = token, delegate
        self.automerge_target = automerge_target
        self.release_template = release_template

    def api(self, path, method="GET", body=None, *, graphql_rejection=False, paginate=True, timeout=60):
        args = ["gh", "api", path, "--method", method]
        if method == "GET" and paginate:
            args.append("--paginate")
        if body is not None:
            args += ["--input", "-"]
        try:
            r = subprocess.run(args, input=json.dumps(body) if body is not None else None, capture_output=True,
                               text=True, timeout=timeout, env=dict(os.environ, GH_TOKEN=self.token))
        except subprocess.TimeoutExpired as error:
            raise ApiError(f"{method} {path} 超时") from error
        if r.returncode != 0:
            # gh reports a GraphQL rejection both as a nonzero exit and in the response body.
            if graphql_rejection and r.stdout.strip():
                try:
                    response = json.loads(r.stdout)
                except ValueError:
                    response = None
                if isinstance(response, dict) and response.get("errors"):
                    return response
            err = NotFound if "HTTP 404" in r.stderr else ApiError
            raise err("%s %s 失败：%s" % (method, path, r.stderr.strip()[:300]))
        try:
            return parse_pages(r.stdout) if r.stdout.strip() else None
        except ValueError as error:
            raise ApiError(f"{method} {path} 返回了无法读取的 JSON") from error

    def enable_automerge(self, pr_id, head, method):
        """Return the GraphQL rejection message, or None after confirmed success."""
        if self.automerge_target is None:
            return self._enable_automerge(pr_id, head, method)
        state, repo, number = self.automerge_target
        # Check the hold and send the mutation before watch can start draining the queue.
        with state.lock(wait_seconds=flow.RUN_LOCK_WAIT):
            flow.require_automerge_available(state, repo)
            record = state.get_pr(repo, number) or {}
            if record.get("state") != "automerge-requested" or record.get("validatedHeadOid") != head:
                raise flow.Stop("merge", "自动合并意图已变化，请重新验证 PR")
            return self._enable_automerge(pr_id, head, method)

    def _enable_automerge(self, pr_id, head, method):
        query = ("mutation($pullRequestId:ID!,$expectedHeadOid:GitObjectID!,$mergeMethod:PullRequestMergeMethod!)"
                 "{enablePullRequestAutoMerge(input:{pullRequestId:$pullRequestId,"
                 "expectedHeadOid:$expectedHeadOid,mergeMethod:$mergeMethod}){pullRequest{id}}}")
        result = self.api("graphql", "POST", {"query": query, "variables": {
            "pullRequestId": pr_id, "expectedHeadOid": head, "mergeMethod": method.upper(),
        }}, graphql_rejection=True)
        try:
            if result.get("errors"):
                message = "; ".join(error["message"] for error in result["errors"]).strip()
                if message:
                    return message
            if result["data"]["enablePullRequestAutoMerge"]["pullRequest"]["id"] == pr_id:
                return None
        except (AttributeError, KeyError, TypeError):
            pass
        raise ApiError("GitHub 未确认已打开 PR 的自动合并")

    def api_optional(self, path):
        try:
            return self.api(path)
        except NotFound:
            return None

    def legacy_status_checks(self, repo, branch, *, need_source, need_sync, need_all=False):
        path = f"repos/{repo}/branches/{branch}"
        # The ordinary branch response can tell us whether a classic check is relevant.
        protection = (self.api_optional(path) or {}).get("protection") or {}
        checks = protection.get("required_status_checks") or {}
        contexts = set(checks.get("contexts") or []) | {c.get("context") for c in checks.get("checks") or []}
        if protection.get("enabled") is False:
            return None
        if not ((need_source and flow.VERIFIED in contexts) or ((need_sync or need_all) and contexts)):
            return checks
        # GitHub requires Administration: read for the classic details, including the pinned App ID.
        try:
            token = tokens.mint(repo, {"administration": "read"})
        except tokens.TokenError as error:
            raise flow.ChecksUnconfirmed(
                "无法确认旧版分支保护的必需检查及来源，需要 hub App 的 Administration: read 权限") from error
        try:
            details = LocalIO(token, None).api_optional(path + "/protection/required_status_checks")
        finally:
            tokens.revoke(token)
        if need_all and details is None:
            raise ApiError("读不到旧版分支保护的必需检查与来源")
        return details

    def commit_check_results(self, repo, head):
        """Read check runs and latest commit statuses across all result pages."""
        try:
            token = tokens.mint(repo, {"checks": "read"})
        except tokens.TokenError as error:
            raise flow.ChecksUnconfirmed("无法确认必需检查的结论，需要 hub App 的 Checks: read 权限") from error
        path = f"repos/{repo}/commits/{head}"
        try:
            run_pages = LocalIO(token, None).api(f"{path}/check-runs")
        finally:
            tokens.revoke(token)

        def entries(result, field):
            pages = result if isinstance(result, list) else [result]
            if not pages or any(not isinstance(page, dict) or not isinstance(page.get(field), list) for page in pages):
                raise ApiError(f"GitHub 返回的 {field} 数据不完整")
            return [entry for page in pages for entry in page[field]]

        runs = entries(run_pages, "check_runs")
        statuses = entries(self.api(f"{path}/status"), "statuses")
        # The combined response omits creators. Match its status IDs so an older
        # result from a trusted creator cannot vouch for a newer status.
        missing = {status["id"] for status in statuses if "id" in status and not status.get("creator")}
        if missing:
            history = self.api(f"{path}/statuses")
            if not isinstance(history, list):
                raise ApiError("GitHub 返回的提交状态明细数据不完整")
            creators = {status["id"]: status.get("creator") for status in history if status.get("id") in missing}
            statuses = [dict(status, creator=creators[status["id"]]) if status.get("id") in creators else status
                        for status in statuses]
        return runs, statuses

    def base_is_ancestor(self, repo, base_ref, head):
        """Compare the live base branch to the validated head regardless of mergeability caching."""
        ref = quote(base_ref, safe="")
        comparison = self.api(f"repos/{repo}/compare/{ref}...{head}?per_page=1", paginate=False)
        status = comparison.get("status") if isinstance(comparison, dict) else None
        if status not in ("ahead", "identical", "behind", "diverged"):
            raise ApiError("GitHub 返回的主干提交比较数据不完整")
        return status in ("ahead", "identical")

    @staticmethod
    def bot_identity():
        return d.load_bot_identity(os.path.join(HUB, "bot-identity.json"))

    @contextlib.contextmanager
    def checkout(self, repo, pr):
        with tempfile.TemporaryDirectory(prefix="autopilot-run-") as tmp:
            yield Work(tmp, repo, pr, self.token, self.delegate)

    @contextlib.contextmanager
    def release_checkout(self, repo, base_ref, commit):
        pr = {"head": {"sha": commit}, "base": {"ref": base_ref}}
        with tempfile.TemporaryDirectory(prefix="autopilot-release-") as tmp:
            work = Work(tmp, repo, pr, self.token, None, find_merge_base=False)
            work.git("remote", "add", "-t", base_ref, "origin", "https://github.com/%s" % repo)
            work.git("fetch", "-q", "origin",
                     "+refs/heads/%s:refs/remotes/origin/%s" % (base_ref, base_ref),
                     "+refs/tags/*:refs/tags/*")
            work.git("checkout", "-q", "--detach", commit)
            yield work

    def release_is_ancestor(self, repo, older, newer):
        if not all(isinstance(sha, str) and engine.SHA.fullmatch(sha) for sha in (older, newer)):
            raise flow.Stop("history", "无法核对发版历史：缺少完整提交 SHA")
        result = self.api(f"repos/{repo}/compare/{older}...{newer}?per_page=1", paginate=False)
        status = result.get("status") if isinstance(result, dict) else None
        if status not in ("ahead", "identical", "behind", "diverged"):
            raise ApiError("GitHub 未返回可核对的提交祖先关系")
        return status in ("ahead", "identical")

    def release_main_workflows(self, repo, target):
        info = self.api(f"repos/{repo}")
        base = info.get("default_branch") if isinstance(info, dict) else None
        if not base:
            raise ApiError("GitHub 未返回默认分支")
        with self.release_checkout(repo, base, target) as work:
            return work.release_main_workflows()

    def release_workflow_name(self, repo, run_id):
        # The release command's issue token has no Actions permission.
        with self.release_read_io(repo) as reader:
            run = reader.api_optional(f"repos/{repo}/actions/runs/{run_id}")
        return (run or {}).get("name")

    @staticmethod
    def _release_origin(repo):
        return f"https://github.com/{repo}"

    @contextlib.contextmanager
    def _release_git(self, step, *, target=None, bare=False, timeout=None):
        with tempfile.TemporaryDirectory(prefix=f"autopilot-{step}-") as tmp:
            home, root = Path(tmp) / "home", Path(tmp) / "repo"
            home.mkdir(mode=0o700)
            root.mkdir()
            clone = ReleaseClone(root, _isolated_release_env(os.environ, home), step, timeout)
            options = ["--bare"] if bare else []
            if target is not None and len(target) == 64:
                options.append("--object-format=sha256")
            clone.git("init", "-q", "--template=", *options)
            yield clone

    @contextlib.contextmanager
    def release_tag_checkout(self, repo, target):
        """Prepare clone A, fetching with read credentials before running any repository code."""
        with self._release_git("tag-and-release", target=target) as clone:
            clone.git("fetch", "-q", "--no-tags", "--no-recurse-submodules", self._release_origin(repo),
                      target, "+refs/tags/*:refs/tags/*", environment=_git_env(self.token, clone.environment))
            clone.git("checkout", "-q", "--detach", target)
            yield clone

    @staticmethod
    def _release_ls_remote(clone, version, environment):
        ref = f"refs/tags/v{version}"
        peeled = ref + "^{}"
        output = clone.git("ls-remote", "origin", ref, peeled, environment=environment)
        objects = {}
        for line in output.splitlines():
            oid, _, name = line.partition("\t")
            if name not in (ref, peeled) or not engine.SHA.fullmatch(oid) or name in objects:
                raise flow.Stop(clone.step, f"远端 tag v{version} 返回了无法核对的引用")
            objects[name] = oid.lower()
        if not objects:
            return None
        if ref not in objects:
            raise flow.Stop(clone.step, f"远端 tag v{version} 只有解引用提交，缺少 tag 对象")
        return objects[ref], objects.get(peeled, objects[ref])

    def release_remote_tag(self, repo, version, *, timeout=None):
        with self._release_git("remote-tag", bare=True, timeout=timeout) as clone:
            clone.git("remote", "add", "origin", self._release_origin(repo))
            return self._release_ls_remote(clone, version, _git_env(self.token, clone.environment))

    def release_push_tag(self, repo, version, target, source, tag_object, before_push):
        """Import only the validated object into clone B, then push one ref with a short-lived token."""
        with self._release_git("push-tag", target=target, bare=True) as clone:
            clone.git("remote", "add", "origin", self._release_origin(repo))
            clone.git("fetch", "--no-tags", "--no-recurse-submodules", source.root, tag_object)
            if (clone.git("rev-parse", "--verify", "FETCH_HEAD").strip() != tag_object
                    or clone.git("cat-file", "-t", tag_object).strip() != "tag"
                    or clone.git("rev-parse", "--verify", f"{tag_object}^{{commit}}").strip() != target):
                raise flow.Stop("push-tag", "推送克隆中的 tag 对象或目标提交与隔离克隆不一致")
            try:
                token = tokens.mint(repo, RELEASE_TAG)
            except (tokens.TokenError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
                raise flow.Stop("push-tag", "无法取得版本 tag 推送令牌") from error
            try:
                environment = _git_env(token, clone.environment)
                before_push()
                clone.git("-c", "core.hooksPath=/dev/null", "push", "--no-verify", "origin",
                          f"{tag_object}:refs/tags/v{version}", environment=environment)
                return self._release_ls_remote(clone, version, environment)
            finally:
                tokens.revoke(token)

    @contextlib.contextmanager
    def release_read_io(self, repo):
        """Use a read-only token for the new entry's Actions, PR and check facts."""
        try:
            token = tokens.mint(repo, dict(READ, actions="read", statuses="read"))
        except tokens.TokenError as error:
            raise flow.Stop("eligibility", f"无法取得发布资格读取令牌：{error}") from error
        try:
            yield LocalIO(token, None)
        finally:
            tokens.revoke(token)

    @contextlib.contextmanager
    def release_await_io(self, repo):
        """Read release-tag workflow runs, the Release and its remote tag."""
        try:
            token = tokens.mint(repo, RELEASE_READ)
        except (tokens.TokenError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
            raise flow.Stop("await-release", "无法取得 Release 读取令牌") from error
        try:
            yield LocalIO(token, None)
        finally:
            tokens.revoke(token)

    def release_workflow_runs(self, repo, *, timeout):
        path = f"repos/{repo}/actions/workflows/release-tag.yml/runs"
        result = self.api(f"{path}?event=push&per_page=100", timeout=min(timeout, 60))
        return watch.pages(result, "workflow_runs")

    def release_by_tag(self, repo, version, *, timeout):
        try:
            return self.api(f"repos/{repo}/releases/tags/v{version}", paginate=False, timeout=min(timeout, 60))
        except NotFound:
            return None

    def release_push_runs(self, repo, base_ref, target):
        branch = quote(base_ref, safe="")
        result = self.api(f"repos/{repo}/actions/runs?event=push&branch={branch}&head_sha={target}&per_page=100")
        runs = watch.pages(result, "workflow_runs")
        if len(runs) >= 1000:
            raise ApiError("目标提交的 push 运行达到 GitHub 查询上限，无法确认已读取全部运行")
        return runs

    def release_app_id(self, slug):
        try:
            app = self.api_optional(f"apps/{quote(slug, safe='')}")
        except ApiError:
            return None
        if (isinstance(app, dict) and type(app.get("id")) is int and app["id"] > 0
                and str(app.get("slug")).casefold() == slug.casefold()):
            return app["id"]
        return None

    @staticmethod
    def release_state():
        return WatchState(STATE)

    @staticmethod
    def release_history(repo):
        return WatchState(STATE).release_history(repo)

    @staticmethod
    def release_intent_get(repo, version, target, tag_object):
        return WatchState(STATE).release_intent_get(repo, version, target, tag_object)

    @staticmethod
    def release_intent_put(repo, version, record):
        with WatchState(STATE).lock(wait_seconds=WATCH_LOCK_WAIT) as state:
            state.release_intent_put(repo, version, record)

    @staticmethod
    def released_get(repo, version):
        return WatchState(STATE).released_get(repo, version)

    @staticmethod
    def released_put(repo, version, record):
        with WatchState(STATE).lock(wait_seconds=WATCH_LOCK_WAIT) as state:
            return state.released_put(repo, version, record)

    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    def release_tag_target(self, repo, tag):
        path = f"repos/{repo}/git"
        ref = self.api_optional(f"{path}/ref/tags/{quote(tag, safe='')}")
        if ref is None:
            return None
        if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}":
            raise ApiError(f"GitHub 未返回可核对的远端 tag {tag}")
        obj, seen = ref.get("object"), set()
        while isinstance(obj, dict):
            kind, sha = obj.get("type"), obj.get("sha")
            if not isinstance(sha, str) or not engine.SHA.fullmatch(sha) or sha in seen:
                break
            if kind == "commit":
                return sha
            if kind != "tag":
                break
            seen.add(sha)
            annotated = self.api(f"{path}/tags/{sha}")
            if not isinstance(annotated, dict) or annotated.get("sha") != sha:
                break
            obj = annotated.get("object")
        raise ApiError(f"无法把远端 tag {tag} 解引用为提交")

    def release_tag_rulesets(self, repo):
        path = f"repos/{repo}/rulesets"
        try:
            rulesets = self.api(path + "?targets=tag&per_page=100")
        except ApiError:
            return []
        if not isinstance(rulesets, list):
            return []
        details = []
        for ruleset in rulesets:
            identifier = ruleset.get("id") if isinstance(ruleset, dict) else None
            try:
                details.append(self.api(f"{path}/{identifier}") if type(identifier) is int and identifier > 0 else None)
            except ApiError:
                details.append(None)
        return details

    @staticmethod
    def release_creator(repo, limits):
        match = [creator for name, creator in (limits or {}).get("release_creator", {}).items()
                 if release_gate.canonical_repo(name) == repo]
        # With case variants, a local creator must still force the human route.
        return "local" if "local" in match else next(iter(match), None)

    def release_comment_edited_at(self, comment):
        identifier = comment.get("node_id")
        if not isinstance(identifier, str) or not identifier:
            raise ApiError("发布评论缺少 GraphQL 节点 ID")
        query = "query($id:ID!){node(id:$id){... on IssueComment{id lastEditedAt}}}"
        result = self.api("graphql", "POST", {"query": query, "variables": {"id": identifier}})
        try:
            node = result["data"]["node"]
            edited = node["lastEditedAt"]
            if result.get("errors") or node["id"] != identifier or (edited is not None and not isinstance(edited, str)):
                raise ValueError("invalid comment data")
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("读不到同一条发布评论的 GraphQL lastEditedAt") from error
        return edited

    @staticmethod
    def _batch_process(args, *, cwd=None, timeout=120, env=None):
        # Plugin subprocesses receive no hub token or inherited Git authentication.
        if env is None:
            env = {k: v for k, v in _clean_env().items() if not k.startswith("GIT_CONFIG_")}
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)

    def first_stage(self, repo):
        root = self.checkout_of(repo)
        if not root:
            raise ValueError("~/.autopilot/config.json 的 checkouts 没有配置 " + repo)
        executable = os.environ.get("AUTOPILOT_MODULE_CREW") or "module-crew"
        result = self._batch_process([executable, "merge", "first-stage", "--json"], cwd=root)
        if result.returncode != 0:
            raise ValueError("module-crew first-stage 失败（退出码 %d）：%s" % (
                result.returncode, (result.stdout + result.stderr).strip()[:300]))
        return result.stdout

    def batch_pr(self, repo, number, pr=None):
        """REST PR timestamps change on comments; lastEditedAt identifies actual body edits."""
        pr = self.api(f"repos/{repo}/pulls/{number}") if pr is None else pr
        owner, name = repo.split("/", 1)
        query = ("query($owner:String!,$name:String!,$number:Int!){"
                 "repository(owner:$owner,name:$name){pullRequest(number:$number){lastEditedAt}}}")
        result = self.api("graphql", "POST", {"query": query, "variables": {
            "owner": owner, "name": name, "number": number}})
        try:
            edited = result["data"]["repository"]["pullRequest"]["lastEditedAt"]
        except (KeyError, TypeError) as error:
            raise ApiError("读不到 batch PR 的正文编辑时间，无法验证来源") from error
        # A non-null edit is disqualifying even when GitHub timestamps share one second.
        return dict(pr, updated_at=pr.get("created_at") if edited is None else None)

    def is_ancestor(self, repo, ancestor, descendant):
        """Whether `ancestor` is reachable from `descendant` in the user's checkout (module-crew merges there)."""
        result = self._batch_process(["git", "-C", self.checkout_of(repo), "merge-base", "--is-ancestor",
                                      ancestor, descendant])
        if result.returncode not in (0, 1):
            raise ValueError("本机检出里核对不了提交的祖先关系：" + (result.stdout + result.stderr).strip()[:300])
        return result.returncode == 0

    def push_batch(self, repo, head, branch):
        result = self._batch_process(["git", "-C", self.checkout_of(repo), "push", "--force",
                                      "https://github.com/" + repo, head + ":refs/heads/" + branch],
                                     timeout=300, env=_git_env(self.token))
        if result.returncode != 0:
            raise ValueError("推送 batch 分支失败：" + (result.stdout + result.stderr).strip()[:300])

    @contextlib.contextmanager
    def acceptance_worktree(self, repo, head):
        root = self.checkout_of(repo)
        with tempfile.TemporaryDirectory(prefix="autopilot-acceptance-") as tmp:
            target = os.path.join(tmp, "checkout")
            added = False
            try:
                result = self._batch_process(["git", "-C", root, "worktree", "add", "--detach", target, head],
                                             timeout=300)
                if result.returncode != 0:
                    raise flow.Stop("acceptance", "建立验收 worktree 失败：" + (result.stdout + result.stderr).strip()[:300])
                added = True
                yield target
            finally:
                result = self._batch_process(["git", "-C", root, "worktree", "remove", "--force", target], timeout=300)
                if result.returncode != 0 and added:
                    raise flow.Stop("acceptance", "清理验收 worktree 失败：" + (result.stdout + result.stderr).strip()[:300])

    @contextlib.contextmanager
    def verification_worktree(self, repo, head, base_ref):
        root = self.checkout_of(repo)
        if not root or not os.path.isdir(root):
            raise flow.Stop("verification", "用户检出不存在，请配置 checkouts")
        def git(*args, authenticated=False):
            try:
                return self._batch_process(["git", "-C", root] + list(args), timeout=300,
                                           env=_git_env(self.token) if authenticated else None)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise flow.Stop("verification", "准备验证 worktree 失败") from error
        result = git("fetch", "-q", "--no-tags", "https://github.com/" + repo,
                     "+refs/heads/%s:refs/remotes/origin/%s" % (base_ref, base_ref), authenticated=True)
        if result.returncode:
            raise flow.Stop("verification", "获取 PR 基础分支失败")
        if git("cat-file", "-e", head + "^{commit}").returncode:
            if git("fetch", "-q", "--no-tags", "https://github.com/" + repo, head, authenticated=True).returncode:
                raise flow.Stop("verification", "获取 PR head 失败")
        default = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if not ((default.returncode == 0 and default.stdout.strip() == "refs/remotes/origin/" + base_ref)
                or (default.returncode == 1 and base_ref == "main")):
            raise flow.Stop("verification", "用户检出的默认分支不是 PR 的基础分支，spec-guard 算的补丁会对不上")
        with tempfile.TemporaryDirectory(prefix="autopilot-verification-") as tmp:
            target = os.path.join(tmp, "checkout")
            if git("worktree", "add", "--detach", target, head).returncode:
                raise flow.Stop("verification", "建立验证 worktree 失败")
            failed = True
            try:
                yield target
                failed = False
            finally:
                removed = git("worktree", "remove", "--force", target).returncode == 0
                if not removed:
                    git("worktree", "prune")
                    if not failed:  # never mask the stop raised inside the block
                        raise flow.Stop("verification", "清理验证 worktree 失败")

    def _verification_command(self, root, module, report, action):
        plugin = verification_plugin()
        args = ["python3", "-B", os.path.join(plugin, "hooks", "verification.py"), action,
                "--project", root, "--module", module, "--report", str(report)]
        args += ["--json"] if action == "check" else ["--confirm"]
        try:
            result = self._batch_process(args, cwd=root)
            try:
                data = json.loads(result.stdout)
            except ValueError:
                data = None
            return result.returncode, data, result.stdout + result.stderr
        except (OSError, subprocess.TimeoutExpired):
            return 4, None, "验证脚本无法执行或超时"

    def verification_check(self, root, module, report):
        return self._verification_command(root, module, report, "check")

    def verification_record(self, root, module, report):
        return self._verification_command(root, module, report, "record")

    def verification_view(self, root):
        plugin = verification_plugin()
        try:
            result = self._batch_process(["python3", "-B", os.path.join(plugin, "hooks", "map_view.py"),
                                          "--json", "--project", root], cwd=root)
            data = json.loads(result.stdout) if result.returncode == 0 else None
            return data if isinstance(data, dict) else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    @staticmethod
    def verification_paths(repo, patch_id):
        directory = os.path.join(STATE, "evidence", repo.replace("/", "__"))
        prefix = os.path.join(directory, patch_id)
        return prefix + ".verification.json", prefix + ".logs", prefix + ".cases.json"

    @staticmethod
    @contextlib.contextmanager
    def verification_case_lock(path):
        lock_path = Path(path).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def write_verification_file(path, content):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode("utf-8") if isinstance(content, str) else content
        temporary = str(path) + ".tmp"
        Path(temporary).write_bytes(raw)
        os.replace(temporary, path)

    def acceptance_map(self, root):
        plugin = find_spec_guard_root()
        if not plugin:
            raise flow.Stop("acceptance", "找不到 spec-guard 0.92.0 以上版本，可设 AUTOPILOT_SPEC_GUARD_ROOT")
        result = self._batch_process(["python3", "-B", os.path.join(plugin, "hooks", "map_view.py"),
                                      "--json", "--project", root], cwd=root)
        try:
            data = json.loads(result.stdout) if result.returncode == 0 else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
            raise flow.Stop("acceptance", "spec-guard map_view 读不了：" + (result.stdout + result.stderr).strip()[:300])
        return data

    def module_start(self, root, module):
        result = self._batch_process(["git", "-C", root, "log", "--diff-filter=A", "--format=%H", "--", f"spec/{module}.md"])
        commits = result.stdout.strip().splitlines()
        if result.returncode != 0 or not commits:
            raise flow.Stop("acceptance", "找不到模块 Spec 最初加入的提交，交你核对审查范围")
        result = self._batch_process(["git", "-C", root, "rev-parse", commits[-1] + "^"])
        if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", result.stdout.strip()):
            raise flow.Stop("acceptance", "找不到模块开工前的父提交，交你核对审查范围")
        return result.stdout.strip()

    @staticmethod
    def read_bytes(path):
        return Path(os.path.expanduser(path)).read_bytes()

    def local_evidence(self, repo, head):
        path = os.path.join(STATE, "evidence", repo.replace("/", "__"), head + ".json")
        try:
            return json.loads(self.read_bytes(path))
        except (OSError, ValueError):
            return None

    def review_acceptance(self, root, base, head, module, task):
        if not self.delegate:
            return {"execution_status": "failed", "review_outcome": None}
        args = ["bash", self.delegate, "review", "--repo", root, "--base", base, "--head", head,
                "--spec", f"spec/{module}.md", "--", task]
        try:
            return Work._parse(self._batch_process(args, cwd=root, timeout=REVIEW_TIMEOUT))
        except (OSError, subprocess.TimeoutExpired):
            return {"execution_status": "failed", "review_outcome": None}

    @staticmethod
    def save_acceptance_review(repo, module, head, report):
        path = os.path.join(STATE, "reviews", repo.replace("/", "__"), f"acceptance-{module}-{head[:12]}.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=1)
        return path

    def mark_acceptance(self, root, module, report):
        plugin = find_spec_guard_root()
        if not plugin:
            raise flow.Stop("acceptance", "找不到 spec-guard 0.92.0 以上版本")
        result = self._batch_process(["python3", "-B", os.path.join(plugin, "hooks", "review_mark.py"),
                                      "--project", root, "--module", module, "--target", "acceptance",
                                      "--state", "codex-approved", "--review", os.path.expanduser(report), "--confirm"], cwd=root)
        return {"exit": result.returncode, "output": result.stdout + result.stderr}

    def shared_acceptance(self, root, module):
        result = self._batch_process(["git", "-C", root, "rev-parse", "--git-common-dir"])
        if result.returncode != 0 or not result.stdout.strip():
            return None
        common = result.stdout.strip()
        common = common if os.path.isabs(common) else os.path.join(root, common)
        try:
            return json.loads(self.read_bytes(os.path.join(common, "spec-guard", "acceptance", module + ".json")))
        except (OSError, ValueError):
            return None

    def resolve_pipeline(self, repo, ref, notes, *, release_target=False):
        """Resolve configuration at ref, applying the pilot template before overrides."""
        text = flow.base_file(self, repo, ".github/autopr/pipeline.yml", ref)
        if text is not None:
            try:
                config = yamlsub.loads(text)
            except yamlsub.YamlSubsetError as error:
                raise pipeline_model.PipelineError([
                    ".github/autopr/pipeline.yml 第 %d 行 YAML 格式错误，请检查语法" % error.line]) from error
        else:
            config = None
            for path in REPO_CONFIGS:
                text = flow.base_file(self, repo, path, ref)
                if text is not None:
                    config = yamlsub.loads(text) if path.endswith(".yml") else json.loads(text)
                    if not isinstance(config, dict):
                        raise ValueError("风险配置必须是映射")
                    break
            category = config.get("extends") if isinstance(config, dict) else None
            template = "plugin" if category == "plugin" else "site" if category == "frontend" else None
            if template is None:
                raise pipeline_model.PipelineError(["没有 pipeline.yml，无法从风险配置识别流程类别，请声明 extends"])
            if release_target and template == "plugin":
                template = getattr(self, "release_template", None) or "plugin-auto"
            notes.append("没有 pipeline.yml，按类别 %s 套模板 %s" % (category, template))
            config = {"extends": template}
        if release_target and isinstance(config, dict) and config.get("extends") == "plugin":
            config = dict(config, extends=getattr(self, "release_template", None) or "plugin-auto")
        pipeline = pipeline_model.resolve(config)
        if release_target:
            pipeline.update(replaced=[step["id"] for step in config.get("replace", [])],
                            removed=config.get("remove", []))
        return pipeline

    def release_issue(self, repo, number):
        issue = self.api("repos/%s/issues/%d" % (repo, number))
        # REST updated_at also changes on comments and labels. GraphQL distinguishes body edits.
        if issue.get("updated_at") != issue.get("created_at"):
            owner, name = repo.split("/", 1)
            query = ("query($owner:String!,$name:String!,$number:Int!){"
                     "repository(owner:$owner,name:$name){issue(number:$number){lastEditedAt}}}")
            result = self.api("graphql", "POST", {"query": query, "variables": {
                "owner": owner, "name": name, "number": number}})
            try:
                edited_at = result["data"]["repository"]["issue"]["lastEditedAt"]
            except (KeyError, TypeError) as error:
                raise ApiError("读不到发布 issue 的正文编辑时间，无法验证开始块") from error
            issue = dict(issue, updated_at=edited_at or issue.get("created_at"))
        return issue

    def open_narrow_pr(self, repo, base_ref, module, issue_number, reason, *, watch_state=None):
        """Slice 11: in a throwaway clone of the base branch run spec-guard's `narrow`, commit as the bot, push
        `autopilot/narrow-<issue>` and open a PR. Returns its URL, or None when already the strictest.
        Raises flow.Stop when spec-guard 0.91+ is not installed or a step fails."""
        bot = self.bot_identity()
        branch = "autopilot/narrow-%d" % issue_number
        target = "模块 %s" % module if module else "整个项目"
        head = None
        if watch_state is not None:
            existing, head = self.watch_narrow_progress(repo, base_ref, issue_number, branch, bot, watch_state)
            if existing:
                return existing
        if head is None:
            head = self.push_narrow_branch(repo, base_ref, module, issue_number, reason, bot, branch, watch_state)
            if head is None:
                return None
        key = f"{repo}:{issue_number}:{head}:watch-narrow-pr"
        if watch_state is not None:
            self.narrow_intent(watch_state, key, repo, issue_number, "watch-narrow-pr")
        created = self.api("repos/%s/pulls" % repo, "POST", {
            "title": "autopilot 收窄接管档位：%s（降级 #%d）" % (target, issue_number), "head": branch, "base": base_ref,
            "body": ("%s。\n\n按 spec-guard 的收窄规则降一格（合并 → 技术方案 → 不接管），由 `project_config.py narrow --source "
                     "autopilot` 生成。改的是 `.agent/config.json`，属于 T4，请你审后合并；在那之前降级 issue #%d 已阻止自动合并。"
                     % (reason, issue_number))})
        url = (created or {}).get("html_url")
        if watch_state is not None:
            if not url:
                raise ApiError("GitHub 未确认收窄 PR 已创建")
            watch_state.mark_done(key)
        return url

    def watch_narrow_progress(self, repo, base_ref, issue_number, branch, bot, state):
        qualified = quote(repo.split("/")[0] + ":" + branch, safe="")
        rows = self.api(f"repos/{repo}/pulls?state=all&head={qualified}&per_page=100")
        if not isinstance(rows, list):
            raise ApiError("GitHub 返回的收窄 PR 列表不完整")
        for pr in rows:
            head = pr.get("head") or {}
            if (head.get("ref") == branch and (head.get("repo") or {}).get("full_name") == repo
                    and (pr.get("base") or {}).get("ref") == base_ref and flow.bot_issue(pr, bot)):
                if not pr.get("html_url"):
                    raise ApiError("GitHub 未返回收窄 PR 地址")
                for key, intent in state.pending_intents().items():
                    if (intent.get("repo"), intent.get("issue"), intent.get("action")) == (
                            repo, issue_number, "watch-narrow-pr"):
                        state.mark_done(key)
                return pr["html_url"], None
        ref = self.api_optional(f"repos/{repo}/git/ref/heads/{branch}")
        if ref is None:
            return None, None
        head = (ref.get("object") or {}).get("sha")
        key = f"{repo}:{issue_number}:{head}:watch-narrow-push"
        if not head or (key not in state.pending_intents() and not state.is_done(key)):
            raise flow.Stop("narrow", "远端收窄分支与本机推送意图不匹配")
        state.mark_done(key)
        return None, head

    @staticmethod
    def narrow_intent(state, key, repo, issue, action):
        if state.intend(key, dict(action=action, repo=repo, issue=issue)):
            LocalIO.ledger(dict(event="watch-intent", key=key, action=action, repo=repo, issue=issue,
                                at=state.now().isoformat()))

    def push_narrow_branch(self, repo, base_ref, module, issue_number, reason, bot, branch, state):
        script = find_project_config()
        if not script or not os.path.exists(script):
            raise flow.Stop("narrow", "找不到 spec-guard 0.91 以上的 project_config.py，没法收窄")
        with tempfile.TemporaryDirectory(prefix="autopilot-narrow-") as tmp:
            work = Work.__new__(Work)
            work.root = tmp
            auth = base64.b64encode(("x-access-token:%s" % self.token).encode()).decode()
            work.git_env = dict(_clean_env(), GIT_CONFIG_COUNT="1", GIT_TERMINAL_PROMPT="0",
                                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                                GIT_CONFIG_VALUE_0="AUTHORIZATION: basic %s" % auth,
                                GIT_AUTHOR_NAME=bot["login"], GIT_COMMITTER_NAME=bot["login"],
                                GIT_AUTHOR_EMAIL="%d+%s@users.noreply.github.com" % (bot["id"], bot["login"]),
                                GIT_COMMITTER_EMAIL="%d+%s@users.noreply.github.com" % (bot["id"], bot["login"]))
            url = "https://github.com/%s" % repo
            work.git("init", "-q")
            work.git("fetch", "-q", "--no-tags", url, "+refs/heads/%s:refs/remotes/base" % base_ref)
            work.git("checkout", "-q", "-b", branch, "refs/remotes/base")
            args = ["python3", "-B", script, "narrow", "--project", tmp, "--source", "autopilot", "--reason", reason,
                    "--confirm"] + (["--module", module] if module else [])
            r = subprocess.run(args, cwd=tmp, env=_clean_env(), capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=120)
            if r.returncode != 0:
                raise flow.Stop("narrow", "spec-guard 收窄失败：%s" % (r.stdout + r.stderr).strip()[:300])
            if not work.git("status", "--porcelain").strip():
                return None
            target = "模块 %s" % module if module else "整个项目"
            work.git("add", "-A")
            work.git("commit", "-q", "-m", "chore: 收窄%s的接管档位（降级 #%d）\n\n%s" % (target, issue_number, reason))
            refspec = "HEAD:refs/heads/%s" % branch
            if state is None:
                work.git("push", "-q", "--force", url, refspec)
                return branch
            head = work.git("rev-parse", "HEAD").strip()
            if not re.fullmatch(r"[0-9a-f]{40}", head):
                raise flow.Stop("narrow", "无法确认收窄提交的 SHA")
            key = f"{repo}:{issue_number}:{head}:watch-narrow-push"
            self.narrow_intent(state, key, repo, issue_number, "watch-narrow-push")
            work.git("push", "-q", url, refspec)
            state.mark_done(key)
            return head

    @staticmethod
    def write_check_evidence(repo, data):
        """~/.autopilot/evidence/<owner>__<repo>/<head sha>.json, read by spec-guard's final acceptance."""
        path = os.path.join(STATE, "evidence", repo.replace("/", "__"), "%s.json" % data["head_sha"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    @staticmethod
    def acceptance_paths(root):
        """Shared Git directory first, then the legacy per-worktree location."""
        paths = []
        for args in (("--git-common-dir",), ("--git-path", "spec-guard/acceptance")):
            r = subprocess.run(["git", "-C", root, "rev-parse"] + list(args),
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
            if r.returncode != 0 or not r.stdout.strip():
                continue
            path = r.stdout.strip()
            path = path if os.path.isabs(path) else os.path.join(root, path)
            if args == ("--git-common-dir",):
                path = os.path.join(path, "spec-guard", "acceptance")
            path = os.path.normpath(path)
            if path not in paths:
                paths.append(path)
        return paths

    def find_modules(self, repo, head):
        """Read acceptance records in priority order; newer records shadow legacy ones."""
        root = self.checkout_of(repo)
        if not root:
            return []
        found, seen = set(), set()
        for folder in self.acceptance_paths(root):
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".json") or name in seen:
                    continue
                seen.add(name)
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as fh:
                        rec = json.load(fh)
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("sha") == head and isinstance(rec.get("module"), str):
                    found.add(rec["module"])
        return sorted(found)

    @staticmethod
    def local_config():
        try:
            with open(os.path.join(STATE, "config.json"), encoding="utf-8") as fh:
                config = json.load(fh)
        except (OSError, ValueError):
            return {}
        return config if isinstance(config, dict) else {}

    @staticmethod
    def release_template_for(repo):
        """Return the configured plugin release template for `repo`, defaulting to `plugin-auto`."""
        config = LocalIO.local_config()
        repos = config.get("repos")
        settings = None
        if isinstance(repos, dict):
            key = release_gate.canonical_repo(repo)
            settings = next(
                (v for k, v in repos.items() if isinstance(v, dict) and release_gate.canonical_repo(k) == key),
                None,
            )
        choice = settings.get("releaseTemplate") if isinstance(settings, dict) else None
        if choice is None:
            choice = config.get("releaseTemplate")
        return choice if choice in release_gate.AUTO_PLUGIN_TEMPLATES else "plugin-auto"

    @staticmethod
    def checkout_of(repo):
        """The user's own checkout of `repo`, from ~/.autopilot/config.json {"checkouts": {"owner/name": path}}."""
        checkouts = LocalIO.local_config().get("checkouts")
        path = checkouts.get(repo) if isinstance(checkouts, dict) else None
        return os.path.expanduser(path) if isinstance(path, str) and path else None

    def acceptance(self, repo, module):
        """Read the preferred record and its report from the user's configured checkout."""
        root = self.checkout_of(repo)
        if not root or not re.fullmatch(r"[\w.-]+", module or "") or module in (".", ".."):
            return None
        for folder in self.acceptance_paths(root):
            rec_path = os.path.join(folder, module + ".json")
            if not os.path.lexists(rec_path):
                continue
            try:
                with open(rec_path, encoding="utf-8") as fh:
                    record = json.load(fh)
            except (OSError, ValueError):
                return None
            text = None
            if isinstance(record, dict) and isinstance(record.get("report"), str):
                try:
                    with open(os.path.expanduser(record["report"]), encoding="utf-8") as fh:
                        text = fh.read()
                except OSError:
                    pass
            return {"record": record if isinstance(record, dict) else {}, "report_text": text}
        return None

    @staticmethod
    def ledger(event):
        os.makedirs(STATE, exist_ok=True)
        with open(os.path.join(STATE, "ledger.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            if event.get("key") and event.get("event") in ("release_plan", "release_record", "release_done",
                                                            "release_failure_reported"):
                fh.flush()
                os.fsync(fh.fileno())

    @staticmethod
    def ledger_events(*, strict=False):
        try:
            with open(os.path.join(STATE, "ledger.jsonl"), encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            if strict:
                raise
            return []

    @staticmethod
    def now():
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def batch_command(args):
    try:
        token = tokens.mint(args.repo, READ if args.dry_run else WRITE)
    except tokens.TokenError as error:
        print("autopilot: 换不出机器人令牌：%s" % error, file=sys.stderr)
        return 2
    try:
        result = batch.run(LocalIO(token, find_delegate()), args.repo, dry_run=args.dry_run)
    except (ApiError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("autopilot: batch 环境或接口校验失败：%s" % error, file=sys.stderr)
        return 2
    finally:
        tokens.revoke(token)
    stream = sys.stderr if result["code"] == 2 else sys.stdout
    print("autopilot batch %s：%s" % (args.repo, result["reason"]), file=stream)
    if result.get("pr") is not None:
        print("PR：https://github.com/%s/pull/%s" % (args.repo, result["pr"]), file=stream)
    for step in result.get("plan", []):
        print("  会执行：" + step, file=stream)
    for note in result.get("notes", []):
        print("  说明：" + note, file=stream)
    return result["code"]


def release(args):
    try:
        engine.check_arguments(args.version, args.target, args.tag, args.resume, args.confirm, args.dry_run,
                               batch=args.batch)
    except flow.Stop as error:
        print("autopilot: " + error.reason, file=sys.stderr)
        return 2
    permissions = {"contents": "read", "issues": "read" if args.dry_run else "write"}
    try:
        token = tokens.mint(args.repo, permissions)
    except tokens.TokenError as error:
        print("autopilot: 换不出机器人令牌：%s" % error, file=sys.stderr)
        return 2
    try:
        io = LocalIO(token, None)
        io.release_template = LocalIO.release_template_for(args.repo)

        def refresh_release_token():
            nonlocal token
            previous = token
            try:
                token = tokens.mint(args.repo, permissions)
            except (tokens.TokenError, OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
                raise flow.Stop("release", "无法续签发布机器人令牌") from error
            io.token = token
            try:
                tokens.revoke(previous)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise flow.Stop("release", "无法撤销旧的发布机器人令牌") from error

        result = engine.run(io, args.repo, args.version, target=args.target, tag=args.tag,
                            resume=args.resume, confirm=args.confirm, dry_run=args.dry_run, batch=args.batch,
                            refresh_release_token=refresh_release_token)
    except (ApiError, OSError, ValueError) as error:
        print("autopilot: 发布环境或流程校验失败：%s" % error, file=sys.stderr)
        return 2
    finally:
        tokens.revoke(token)
    stream = sys.stderr if result["code"] == 2 else sys.stdout
    print("autopilot release %s：%s" % (args.repo, result["reason"]), file=stream)
    for note in result["notes"]:
        print("  说明：" + note, file=stream)
    if result["result"] == "dry-run":
        print("原始发布档位：" + result["level_raw"])
        print("实际发布档位：" + result["level"])
        if result["level_cap_reason"] is None:
            print("档位说明：未降档")
        for step in result["plan"]:
            if step["status"] == "execute":
                action = "会执行"
            elif step["status"] == "notify":
                action = "会提醒（不阻塞：%s）" % step["reason"]
            else:
                action = "会停下等人（%s）" % step["reason"]
            print("  %s：%s" % (step["id"], action))
    if result["url"]:
        print("跟踪 issue：" + result["url"], file=stream)
    if result["code"] == 1 and result["issue"] is not None:
        suffix = ' --confirm "用户原话"' if result["result"] == "waiting" and result.get("allow_confirm", True) else ""
        print("续跑示例：" + result["resume_command"] + suffix, file=stream)
    return result["code"]


def recover_followups(io, repo, number, pr, *, head, issue_api=None):
    """Read the trusted evidence and its exact local report, then recover the follow-up issues."""
    from admission.gate import current_evidence

    bot = io.bot_identity()
    if not bot:
        raise flow.Stop('followups', 'hub 没配机器人身份，不能补开后续 issue')
    if not pr.get('merged'):
        raise flow.Stop('followups', 'PR 还没有合并，不能开后续 issue')
    comments = io.api(f'repos/{repo}/issues/{number}/comments?per_page=100') or []
    evidence = [p for p in current_evidence(
        [flow.rest_comment(c) for c in sorted(comments, key=lambda c: c.get('id', 0))], bot, head)
                if p.get('_v') == 2]
    if not evidence:
        raise flow.Stop('followups', '没有绑定合并前 head 的机器人 v2 证据')
    latest = evidence[-1]
    module, patch_id = latest.get('module'), latest.get('patch_id')
    verification = latest.get('verification')
    if not isinstance(module, str) or not module.strip() or not isinstance(patch_id, str) \
            or not re.fullmatch(r'[0-9a-fA-F]{40}', patch_id) or not isinstance(verification, dict):
        raise flow.Stop('followups', 'v2 证据缺少有效的模块、补丁指纹或报告摘要')
    try:
        raw = io.read_bytes(io.verification_paths(repo, patch_id)[0])
    except FileNotFoundError:
        raise flow.Stop('followups', '本机验证报告不存在，不能补开后续 issue') from None
    if hashlib.sha256(raw).hexdigest() != verification.get('report_sha256'):
        raise flow.Stop('followups', '本机验证报告 sha256 与 v2 证据不符，不能补开后续 issue')
    try:
        report = json.loads(raw)
    except ValueError:
        raise flow.Stop('followups', '本机验证报告不是有效 JSON') from None
    if not isinstance(report, dict) or not isinstance(report.get('notes'), list) or any(
            not isinstance(note, dict) or not isinstance(note.get('title'), str) for note in report['notes']):
        raise flow.Stop('followups', '本机验证报告的意见格式不对')
    issues = io if issue_api is None else SimpleNamespace(api=issue_api)
    return flow.open_followups(issues, repo, number, module, patch_id, report['notes'], bot)


def followups(args):
    try:
        token = tokens.mint(args.repo, WRITE)
    except tokens.TokenError as error:
        print('autopilot: 换不出机器人令牌：%s' % error, file=sys.stderr)
        return 2
    try:
        io = LocalIO(token, None)
        pr = io.api(f'repos/{args.repo}/pulls/{args.pr}')
        result = recover_followups(io, args.repo, args.pr, pr, head=(pr.get('head') or {}).get('sha'))
    except flow.Stop as error:
        print('autopilot: ' + error.reason, file=sys.stderr)
        return 1
    except (ApiError, OSError, ValueError, KeyError, TypeError) as error:
        print('autopilot: 补开后续 issue 的环境或调用失败：%s' % error, file=sys.stderr)
        return 2
    finally:
        tokens.revoke(token)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print('autopilot：新开 %s；追加 %s；跳过 %d 条；失败 %s' % (
            '、'.join('#%s' % n for n in result['opened']) or '无',
            '、'.join('#%s' % n for n in result['commented']) or '无', result['skipped'],
            '、'.join(result['failed']) or '无'))
    return 1 if result['failed'] else 0


class WatchNarrowIO:
    """Narrow issues with the watch token; request contents write only for the patch branch."""

    def __init__(self, io, write_io_for, state):
        self.api = io.api
        self.write_io_for = write_io_for
        self.state = state

    def open_narrow_pr(self, repo, base, module, issue, reason):
        return self.write_io_for(repo, narrow=True).open_narrow_pr(
            repo, base, module, issue, reason, watch_state=self.state)


def spawn_watch_release(repo, option, value):
    # A detached supervisor logs the result even when watch --once has already exited.
    supervise = "import sys; from orchestrator.cli import watch_release_process; watch_release_process(*sys.argv[1:])"
    env = {key: value for key, value in _clean_env().items()
           if not key.startswith("GIT_") and key != "GITHUB_ENTERPRISE_TOKEN"}
    return subprocess.Popen([sys.executable, "-B", "-c", supervise, repo, option, str(value)], cwd=HUB,
                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True).pid


def watch_release_process(repo, option, value):
    state = WatchState(STATE)
    pid = os.getpid()
    # Watch holds this lock until it has persisted the dispatch and its comment ID.
    with state.release_lock(repo):
        dispatch = state.get_release(repo)
        if dispatch.get("watchPid") != pid:
            return
    target = value if option == "--target" else dispatch.get("target")
    event = dict(event="watch-release-exit", repo=repo, pid=pid, at=LocalIO.now())
    event["target" if option == "--target" else "issue"] = value if option == "--target" else int(value)
    try:
        try:
            result = subprocess.run([sys.executable, "-B", "orchestrator/cli.py", "release",
                                     "--repo", repo, option, value], cwd=HUB, stdin=subprocess.DEVNULL,
                                    close_fds=True, capture_output=True, encoding="utf-8", errors="replace")
            event.update(returncode=result.returncode, stdout=watch.clean_detail(result.stdout),
                         stderr=watch.clean_detail(result.stderr))
        except OSError as error:
            event.update(returncode=None, stdout="", stderr=watch.clean_detail(error.strerror or str(error)))
        event["at"] = LocalIO.now()
        LocalIO.ledger(event)
    finally:
        with state.release_lock(repo):
            record = state.get_release(repo)
            if record.get("watchPid") == pid:
                fields = dict(watchPid=None, watchClaimed=None)
                claimed = record.get("watchClaimed") == pid or any(
                    record.get(key) != dispatch.get(key) for key in ("state", "target", "issue", "pause", "pid"))
                if target and "returncode" in event and event["returncode"] != 0 and not claimed:
                    detail = event["stderr"] or event["stdout"] or f"发版进程退出（{event['returncode']}）"
                    if option == "--resume":
                        # The saved dispatch comment is still needed when no engine claimed the release.
                        fields["consumedCommentIds"] = dispatch.get("consumedCommentIds", [])[:-1]
                    watch.record_dispatch_failure(state, repo, target, option, event["returncode"], detail, **fields)
                else:
                    if event.get("returncode") == 0 and (record.get("dispatchFailure") or {}).get("target") == target:
                        fields["dispatchFailure"] = None
                    state.set_release(repo, **fields)


@contextlib.contextmanager
def watch_round(state, main_workflows_cache):
    connections = {}

    def mint_io(repo, permissions):
        try:
            credential = tokens.mint(repo, permissions)
        except (ValueError, TypeError, KeyError) as error:
            raise tokens.TokenError("换取机器人令牌时返回了无效数据") from error
        return LocalIO(credential, None)

    def io_for(repo, *, narrow=False):
        key = repo, narrow
        if key not in connections:
            connections[key] = mint_io(repo, WATCH_NARROW if narrow else WATCH)
        return connections[key]

    def revoke(repo, io):
        try:
            tokens.revoke(io.token)
        except watch.WATCH_ERRORS as error:
            reason, recovery = watcher.error(repo, "撤销机器人令牌", error, io=io)
            state.set_repo(repo, pause=watcher.paused(reason, recovery))

    def disable_automerge(io, repo, number):
        def mutate(path, method, body):
            write_io = mint_io(repo, WATCH_DISABLE)
            try:
                return write_io.api(path, method, body)
            except ApiError as error:
                raise ApiError(str(error).replace(write_io.token, "[redacted]")) from None
            finally:
                revoke(repo, write_io)

        flow.disable_queued_automerge(io, repo, number, mutation_api=mutate)

    def narrow(io, repo, base, number, state):
        bot = io.bot_identity()
        if not bot:
            raise flow.Stop("narrow", "缺少机器人身份，无法核对收窄证据")
        issue = io.api(f"repos/{repo}/issues/{number}")
        project = flow.base_file(io, repo, flow.SG_CAPABILITY_MAP, quote(base, safe="")) is not None
        flow.narrow_pending(WatchNarrowIO(io, io_for, state), repo, base, [issue], project, bot, [], False)

    watcher = watch.Watch(state, LocalIO.local_config(), io_for, followups=recover_followups,
                          disable_automerge=disable_automerge, narrow=narrow,
                          ledger=LocalIO.ledger, ledger_events=LocalIO.ledger_events,
                          spawn_release=spawn_watch_release, main_workflows_cache=main_workflows_cache)
    try:
        yield watcher
    finally:
        for (repo, _), io in connections.items():
            revoke(repo, io)


def watch_command(args):
    state = WatchState(STATE)
    main_workflows_cache = {}
    controls = [flag for flag, enabled in (("--freeze", args.freeze), ("--unfreeze", args.unfreeze),
                                           ("--resume", args.resume)) if enabled]
    try:
        while True:
            watch.reap_watch_workers()
            try:
                with contextlib.ExitStack() as stack:
                    with state.lock(wait_seconds=WATCH_LOCK_WAIT if controls else 0):
                        if args.freeze or args.unfreeze:
                            state.set_frozen(args.freeze)
                        if args.resume:
                            repo, number = args.resume.groups()
                            watch.resume(state, repo, int(number) if number is not None else None)
                        if (args.unfreeze or args.resume) and not (args.once or args.freeze):
                            return 0
                        watcher = stack.enter_context(watch_round(state, main_workflows_cache))
                        watcher.round()
                    watcher.release_round()
                status = 1 if watcher.failed else 0
            except StateLockedError:
                if controls:
                    print(f"autopilot: watch 等待状态锁超时，{'、'.join(controls)} 未生效，请重试", file=sys.stderr)
                    return 1
                if args.once:
                    return 0
            else:
                if args.once or args.freeze:
                    return status
            time.sleep(300)
    except KeyboardInterrupt:
        if controls:
            print(f"autopilot: watch {'、'.join(controls)} 已中断，请核对状态后重试", file=sys.stderr)
            return 130
        return 0
    except (OSError, StateCorruptError) as error:
        print(f"autopilot: watch 无法更新本机状态：{error}", file=sys.stderr)
        return 2


def report_failure_command(args):
    if ((args.pr is not None and args.pr < 0) or (args.pr is None and args.stage != "release")
            or not re.fullmatch(r"[\w.-]+", args.stage) or not args.detail.strip()):
        print("autopilot: --pr 需为非负整数，--stage 需为步骤名，--detail 不能为空", file=sys.stderr)
        return 2
    if args.stage == "release":
        if not args.version or not release_gate.VERSION_TAG.fullmatch(args.version):
            print("autopilot: --stage release 需要 --version vX.Y.Z", file=sys.stderr)
            return 2
    elif args.version is not None:
        print("autopilot: --version 只用于 --stage release", file=sys.stderr)
        return 2
    state = WatchState(STATE)
    try:
        with state.lock(wait_seconds=WATCH_LOCK_WAIT):
            watch.report_failure(state, args.repo, args.pr, args.stage, args.detail, LocalIO.ledger,
                                 version=args.version[1:] if args.version else None, ledger_events=LocalIO.ledger_events)
    except StateLockedError:
        print("autopilot: report-failure 等待状态锁超时，失败未记录，请重试", file=sys.stderr)
        return 1
    except (OSError, StateCorruptError) as error:
        print(f"autopilot: 无法记录暂停：{error}", file=sys.stderr)
        return 2
    return 0


def clear_direct_merge_pause(state, repo, number):
    try:
        with state.lock(wait_seconds=flow.RUN_LOCK_WAIT):
            record = state.get_pr(repo, number)
            if record and record.get("state") == "paused":
                state.set_pr(repo, number, state="post-merge-done", pause=None, resumeState=None)
    except (OSError, StateCorruptError, StateLockedError) as error:
        print(f"autopilot: PR 已合并，更新本机暂停记录失败：{error}", file=sys.stderr)


def solo_release_command(args):
    checkout = args.checkout or LocalIO.checkout_of(args.repo)
    if not checkout:
        print(f"autopilot: 找不到 {args.repo} 的本地检出（请传 --checkout 或写入 ~/.autopilot/config.json checkouts）",
              file=sys.stderr)
        return 2
    extra = {}
    if getattr(args, "confirm_file", None):
        extra["confirm_file"] = args.confirm_file
    if getattr(args, "resume", False):
        extra["resume"] = True
    if getattr(args, "codex_marketplace", None):
        extra["codex_marketplace"] = args.codex_marketplace
    try:
        result = solo.run_solo(
            checkout,
            args.version,
            repo_slug=args.repo,
            execute=args.execute,
            skip_check=args.skip_check,
            wait_release_sec=args.wait_sec,
            **extra,
        )
    except solo.SoloReleaseError as error:
        print(f"autopilot: solo-release 参数或契约无效：{error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("mode") == "dry-run":
        print(f"autopilot solo-release {args.repo} ({result['tag']}) dry-run：")
        for step in result["steps"]:
            print(f"  会执行 {step['id']}: {step.get('command', '[' + step['id'] + ']')}")
        print(f"  完成后提醒：{result['notice']}")
    elif result.get("mode") == "prepare-only":
        print(f"autopilot solo-release {args.repo} ({result['tag']}) prepare-only：{result.get('detail', '')}")
    elif result.get("ok"):
        print(f"autopilot solo-release {args.repo} ({result['tag']}) 完成：{', '.join(result['completed_steps'])}")
        print(f"  {result['notice']}")
    else:
        print(f"autopilot solo-release {args.repo} ({result['tag']}) 在 {result.get('failed_step', 'unknown')} 失败"
              f"（退出码 {result.get('returncode', 1)}）：{result.get('detail', '')}", file=sys.stderr)
    return 0 if result.get("ok") else 1


def report_command(args):
    try:
        slug = report.safe_slug(args.name)
    except ValueError as error:
        print(f"autopilot: {error}", file=sys.stderr)
        return 2
    checkout = args.checkout
    if not checkout:
        checkout = LocalIO.checkout_of(args.repo)
        if not checkout:
            checkouts = LocalIO.local_config().get("checkouts")
            if isinstance(checkouts, dict):
                target_repo = args.repo.casefold()
                checkout = next((os.path.expanduser(v) for k, v in checkouts.items()
                                 if isinstance(k, str) and k.casefold() == target_repo and isinstance(v, str) and v),
                                None)
    state = WatchState(STATE)
    ledger_path = Path(STATE) / "ledger.jsonl"
    try:
        map_view, map_note = report.load_map_view(checkout, find_map_view())
        data = report.collect(args.repo, slug, state=state, ledger_path=ledger_path,
                              map_view=map_view, map_note=map_note, modules=args.module)
        out_path = (Path(args.out).expanduser() if args.out
                    else report.default_report_path(args.repo, slug, reports_dir=Path(STATE) / "reports"))
        report.write_report(out_path, report.render_markdown(data))
    except (OSError, ValueError, StateCorruptError) as error:
        print(f"autopilot: 无法生成行车记录：{error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"path": str(out_path), "repo": data["repo"], "name": data["name"], "summary": data},
                         ensure_ascii=False, indent=2))
    else:
        print(f"autopilot report {data['repo']}：{out_path}")
    return 0


def authorize_command(args):
    try:
        path = authorization_path(args.repo)
        if args.revoke:
            if args.quote is not None or args.session is not None:
                raise ValueError("--revoke 不能与 --quote 或 --session 同用")
            if path.parent.exists():
                with authorization_lock(path, fcntl.LOCK_EX | fcntl.LOCK_NB):
                    path.unlink(missing_ok=True)
        else:
            if not (args.quote and args.quote.strip() and args.session and args.session.strip()):
                raise ValueError("记录授权须提供非空的 --quote 和 --session")
            timestamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            content = (f"# 打开自动路的授权\n\n仓库：{args.repo}\n时间：{timestamp}\n记录会话：{args.session}\n"
                       "范围：只用于该仓库合并前验证里执行方式为 ai-operate 的用例，"
                       "每条用例一个一次性克隆、只跑一轮。\n\n"
                       f"用户原话：\n{args.quote}\n").encode("utf-8")
            if len(content) > AUTHORIZATION_RECORD_MAX_BYTES:
                raise ValueError("授权记录超过 16 KiB")
            Path(STATE).mkdir(mode=0o700, exist_ok=True)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            with authorization_lock(path, fcntl.LOCK_EX | fcntl.LOCK_NB):
                fd, temporary = tempfile.mkstemp(prefix=".authorize-", dir=path.parent)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        os.fchmod(handle.fileno(), 0o600)
                        handle.write(content)
                    if args.replace:
                        os.replace(temporary, path)
                    else:
                        os.link(temporary, path)
                finally:
                    Path(temporary).unlink(missing_ok=True)
    except FileExistsError:
        print("autopilot: 授权文件已存在，使用 --replace 才能覆盖", file=sys.stderr)
        return 2
    except BlockingIOError:
        print("autopilot: 正在使用授权，请等 delegate 执行结束后重试", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"autopilot: 无法更新授权：{error}", file=sys.stderr)
        return 2
    action = "已收回授权" if args.revoke else "已记录授权"
    print(f"autopilot: {args.repo} {action}")
    return 0


def lifecycle_command(args):
    if args.checkout:
        target = args.checkout
    elif getattr(args, "repo", None):
        target = LocalIO.checkout_of(args.repo)
        if not target:
            print(f"autopilot: 找不到 {args.repo} 的本地检出（请传 --checkout 或写入 ~/.autopilot/config.json checkouts）",
                  file=sys.stderr)
            return 2
    else:
        target = "."
    try:
        if args.cmd == "init":
            res = lifecycle.lifecycle_init(
                target,
                forge=args.forge,
                template=args.template,
                profile=args.profile,
                hub_sha=args.hub_sha,
                force=args.force,
            )
        elif args.cmd == "doctor":
            res = lifecycle.lifecycle_doctor(target, expected_hub_sha=args.expected_hub_sha)
        elif args.cmd == "upgrade":
            res = lifecycle.lifecycle_upgrade(target, hub_sha=args.hub_sha, dry_run=not args.apply)
        elif args.cmd == "sync-pin":
            res = lifecycle.lifecycle_sync_pin(target, hub_sha=args.hub_sha)
        elif args.cmd == "teardown":
            res = lifecycle.lifecycle_teardown(
                target,
                remove_workflows=not args.keep_workflows,
                purge_agent_config=args.purge_agent_config,
            )
        else:
            raise ValueError(f"unknown lifecycle cmd: {args.cmd}")
    except lifecycle.LifecycleError as error:
        print(f"autopilot: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("summary") or f"autopilot {args.cmd}: {'ok' if res.get('ok') else 'failed'}")
    return 0 if res.get("ok") else 1


def main(argv=None):
    p = argparse.ArgumentParser(description="autopilot local orchestrator (slice 10)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="drive one PR: checks, review, evidence, admission, merge")
    r.add_argument("--repo", required=True, help="owner/name")
    r.add_argument("--pr", required=True, type=int)
    r.add_argument("--dry-run", action="store_true", help="read-only token; check and review, post nothing, never merge")
    r.add_argument("--json", action="store_true")
    r.add_argument("--notify", metavar="SESSION", help="queue handoff notices for this session")
    r.add_argument("--author-host", choices=("claude-code", "codex"),
                   help="record the author's host and select the other host for AI regression cases")
    r.add_argument("--fast-t0", action="store_true", help="对未归属模块的纯 T0 文档改动跳过重型仓库检查")
    auth = sub.add_parser("authorize", help="记录或收回仓库的 AI 回归用例执行授权")
    auth.add_argument("--repo", required=True, help="owner/name")
    auth.add_argument("--quote", help="用户打开自动路时的原话")
    auth.add_argument("--session", help="记录授权的会话名称")
    auth_action = auth.add_mutually_exclusive_group()
    auth_action.add_argument("--replace", action="store_true", help="替换已有授权")
    auth_action.add_argument("--revoke", action="store_true", help="收回授权")
    follow = sub.add_parser('followups', help='在 PR 合并后补开验证意见的后续 issue')
    follow.add_argument('--repo', required=True, help='owner/name')
    follow.add_argument('--pr', required=True, type=int)
    follow.add_argument('--json', action='store_true')
    w = sub.add_parser("watch", help="巡检自动合并与 CI，送出待发通知")
    w.add_argument("--once", action="store_true", help="只执行一轮")
    controls = w.add_mutually_exclusive_group()
    controls.add_argument("--freeze", action="store_true", help="冻结并关闭已排队的自动合并")
    controls.add_argument("--unfreeze", action="store_true", help="解除全局冻结")
    w.add_argument("--resume", metavar="REPO[#PR]", help="解除仓库收紧或 PR 暂停")
    failure = sub.add_parser("report-failure", help="登记 watch 无法观察到的失败并排队通知用户")
    failure.add_argument("--repo", required=True, help="owner/name")
    failure.add_argument("--pr", type=int, help="PR 编号，尚无编号时填 0，--stage release 时可省略")
    failure.add_argument("--stage", required=True)
    failure.add_argument("--version", metavar="vX.Y.Z", help="--stage release 时必填的发版版本")
    failure.add_argument("--detail", required=True)
    bat = sub.add_parser("batch", help="推进一个 module-crew 合并第一段模块")
    bat.add_argument("--repo", required=True, help="owner/name")
    bat.add_argument("--dry-run", action="store_true", help="只读 first-stage 与 GitHub，不推分支、不开 PR、不验收、不合并")
    st = sub.add_parser("stats", help="the three counts: auto-merged, reverted or reworked, Codex-unavailable stops")
    st.add_argument("--repo", required=True, help="owner/name")
    st.add_argument("--json", action="store_true")
    rel = sub.add_parser("release", help="按流程发布，用跟踪 issue 留证据并支持续跑")
    rel.add_argument("--repo", required=True, help="owner/name")
    target = rel.add_mutually_exclusive_group()
    rel.add_argument("--version", help="旧入口的发布版本，或与 --target 自动计算出的版本比对")
    target.add_argument("--target", metavar="SHA", help="从固定的完整提交 SHA 发起试点发版")
    target.add_argument("--tag", metavar="vX.Y.Z", help="交接人批发版已推送的远端版本 tag")
    target.add_argument("--resume", type=int, help="续跑的跟踪 issue 号")
    target.add_argument("--batch", action="store_true", help="攒批发版：自动取默认分支最新提交汇总发版清单，确认一次后执行")
    rel.add_argument("--confirm", help="人工确认原话，原样记录")
    rel.add_argument("--dry-run", action="store_true", help="只读预演，不开 issue、不执行命令")
    rep = sub.add_parser("report", help="生成本机需求／发版行车记录报告")
    rep.add_argument("--repo", required=True, help="owner/name")
    rep.add_argument("--name", required=True, help="报告名称（如需求或版本名）")
    rep.add_argument("--module", action="append", help="只输出指定模块（可重复）")
    rep.add_argument("--checkout", help="本地仓库检出路径（默认读取 config.json checkouts）")
    rep.add_argument("--out", help="自定义输出 Markdown 路径")
    rep.add_argument("--json", action="store_true", help="标准输出打印 JSON 摘要")
    solo_p = sub.add_parser("solo-release", help="单人一键确定性发版（跳过追踪 issue 与轮询）")
    solo_p.add_argument("--repo", required=True, help="owner/name")
    solo_p.add_argument("--version", required=True, help="语义版本号 X.Y.Z 或 vX.Y.Z")
    solo_p.add_argument("--checkout", help="本地仓库检出路径（默认读取 config.json checkouts）")
    solo_p.add_argument("--execute", action="store_true", help="实际执行发版链（默认只做 dry-run 预演）")
    solo_p.add_argument("--skip-check", action="store_true", help="跳过 interface.yml 的 check 阶段（仅当主干已校验）")
    solo_p.add_argument("--wait-sec", type=int, default=600, help="发布 tag 后等待 GitHub Release 的最长秒数")
    solo_p.add_argument("--confirm-file", help="auto-confirm 模式所需授权凭证 JSON 文件")
    solo_p.add_argument("--resume", action="store_true", help="从 ~/.autopilot/releases 状态文件断点续跑")
    solo_p.add_argument("--codex-marketplace", help="Codex 本地或 git marketplace 目录路径")
    solo_p.add_argument("--json", action="store_true", help="标准输出打印 JSON 结果")

    lc_init = sub.add_parser("init", help="在仓库初始化 autopilot v2 治理配置与 caller workflows")
    lc_init.add_argument("--repo", help="owner/name（可选）")
    lc_init.add_argument("--checkout", help="本地仓库目录路径")
    lc_init.add_argument("--forge", choices=("github", "gitlab"))
    lc_init.add_argument("--template", choices=("plugin", "frontend", "service"))
    lc_init.add_argument("--profile", choices=("lite", "managed"), default="lite")
    lc_init.add_argument("--hub-sha")
    lc_init.add_argument("--force", action="store_true")
    lc_init.add_argument("--json", action="store_true")

    lc_doc = sub.add_parser("doctor", help="检查仓库 autopilot v2 配置与 workflow 钉刺")
    lc_doc.add_argument("--repo")
    lc_doc.add_argument("--checkout")
    lc_doc.add_argument("--expected-hub-sha")
    lc_doc.add_argument("--json", action="store_true")

    lc_up = sub.add_parser("upgrade", help="检查或升级 caller workflows 的 hub SHA 钉刺")
    lc_up.add_argument("--repo")
    lc_up.add_argument("--checkout")
    lc_up.add_argument("--hub-sha")
    lc_up.add_argument("--apply", action="store_true")
    lc_up.add_argument("--json", action="store_true")

    lc_pin = sub.add_parser("sync-pin", help="将仓内 caller workflows 统一钉到指定 40 位 SHA")
    lc_pin.add_argument("--repo")
    lc_pin.add_argument("--checkout")
    lc_pin.add_argument("--hub-sha", required=True)
    lc_pin.add_argument("--json", action="store_true")

    lc_td = sub.add_parser("teardown", help="移除 autopilot v2 治理配置（默认保留 .agent/config.json）")
    lc_td.add_argument("--repo")
    lc_td.add_argument("--checkout")
    lc_td.add_argument("--keep-workflows", action="store_true")
    lc_td.add_argument("--purge-agent-config", action="store_true")
    lc_td.add_argument("--json", action="store_true")

    a = p.parse_args(argv)
    if a.cmd in ("init", "doctor", "upgrade", "sync-pin", "teardown"):
        return lifecycle_command(a)
    if a.cmd == "watch":
        if a.resume is not None:
            a.resume = watch.PR_TARGET.fullmatch(a.resume)
            if a.resume is None:
                print("autopilot: --resume 要写成 owner/name 或 owner/name#PR", file=sys.stderr)
                return 2
        return watch_command(a)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo):
        print("autopilot: --repo 要写成 owner/name", file=sys.stderr)
        return 2
    if a.cmd == "batch":
        return batch_command(a)
    if a.cmd == "authorize":
        return authorize_command(a)
    if a.cmd == "release":
        return release(a)
    if a.cmd == "solo-release":
        return solo_release_command(a)
    if a.cmd == "report":
        return report_command(a)
    if a.cmd == "report-failure":
        return report_failure_command(a)
    if a.cmd == 'followups':
        return followups(a)
    if a.cmd == "stats":
        try:
            token = tokens.mint(a.repo, READ)
        except tokens.TokenError as e:
            print("autopilot: 换不出机器人令牌：%s" % e, file=sys.stderr)
            return 2
        try:
            out = flow.stats(LocalIO(token, None), a.repo)
        except ApiError as e:
            print("autopilot: GitHub 接口失败：%s" % e, file=sys.stderr)
            return 2
        finally:
            tokens.revoke(token)
        if a.json:
            print(json.dumps(out, ensure_ascii=False, indent=1))
        else:
            print("autopilot stats %s：自动合并 %d 次，其中被撤回或返修 %d 次（撤回 %d、返修 %d）；"
                  "因 Codex 不可用停下 %d 次，共 %.1f 分钟" % (
                      a.repo, out["auto_merged"], out["reverted_or_reworked"], out["reverted"], out["reworked"],
                      out["codex_unavailable_stops"], out["codex_unavailable_minutes"]))
        return 0
    try:
        token = tokens.mint(a.repo, READ if a.dry_run else RUN_WRITE)
    except tokens.TokenError as e:
        print("autopilot: 换不出机器人令牌：%s" % e, file=sys.stderr)
        return 2
    state = WatchState(STATE)
    try:
        io = LocalIO(token, None, automerge_target=(state, a.repo, a.pr))
        result = flow.run(io, a.repo, a.pr, dry_run=a.dry_run,
                          state=state, notify=a.notify, author_host=a.author_host, fast_t0=a.fast_t0)
    except (ApiError, OSError, StateCorruptError, StateLockedError, subprocess.TimeoutExpired) as error:
        summary = ("本机命令超时" if isinstance(error, subprocess.TimeoutExpired)
                   else watch.clean_detail(str(error).replace(token, "[redacted]"))[:350])
        source, recovery_check = (("GitHub 接口", "GitHub 接口和 App 权限") if isinstance(error, ApiError)
                                  else ("本机运行", "本机运行环境和 watch 状态"))
        print(f"autopilot: {source}失败：{summary}", file=sys.stderr)
        if not a.dry_run:
            recovery = f"{summary}。核对{recovery_check}后，重新运行 autopilot run。"
            key = hashlib.sha256(summary.encode("utf-8")).hexdigest()
            try:
                with state.lock(wait_seconds=flow.RUN_LOCK_WAIT):
                    state.pause_pr(a.repo, a.pr, "run-failed", recovery)
                    state.enqueue_notification("user", f"{a.repo}#{a.pr} 已暂停。{recovery}",
                                               f"{a.repo}:{a.pr}:run-failed:{key}")
            except (OSError, StateCorruptError, StateLockedError) as error:
                print("autopilot: 暂停记录或通知未写入：%s" % error, file=sys.stderr)
        return 2
    finally:
        tokens.revoke(token)
    if not a.dry_run and result["result"] == "merged" and result.get("route") == "direct":
        clear_direct_merge_pause(state, a.repo, a.pr)
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("autopilot run %s#%d：%s（%s）%s" % (a.repo, a.pr, result["result"], result["step"], result["reason"]))
        if result.get("route"):
            print("  route=" + result["route"])
            for reason in result["routeReasons"]:
                print("  " + reason)
        for n in result["notes"]:
            print("  说明：" + n)
    return 0 if result["result"] in ("merged", "automerge-on", "handed-to-user", "dry-run") else 1


if __name__ == "__main__":
    sys.exit(main())
