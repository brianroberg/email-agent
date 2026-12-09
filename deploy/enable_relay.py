#!/usr/bin/env python3
"""Switch on the label-gated thread relay for a deployed email agent.

Run it in the Docker Compose project that runs the service:

    enable_relay.py --stack-dir DIR --label-id Label_... --expect-commit SHA --dry-run
    enable_relay.py --stack-dir DIR --label-id Label_... --expect-commit SHA

The dry run reads the layout, prints the plan, Compose's own dry run and the
undo, and changes nothing. The real run prints the same plan, asks for one
typed "yes", then: backs up the two files it edits, adds
EMAIL_AGENT_RELAY_LABEL_ID to `.env` and to the service's `environment:` in
the compose file, checks that the resolved configuration changed for that
service only, pulls the service's checkout if it lacks the expected commit,
rebuilds that one service (`docker compose up -d --build --no-deps`), and
waits for the service to log that the relay is on for that label.

It refuses unless the proxy service's configuration lists the label id in
its protected-label setting and Compose's dry run says the proxy container
is Running as configured. That shows the protection is configured, not that it works:
verify the proxy's refusal itself before running this.

Standard library only, Python 3.10 or later. Exit status: 0 done (or a
clean dry run), 1 not confirmed, 2 refused with nothing changed, 3 stopped
after the yes (the output says what was changed or put back). An interrupt
(Ctrl-C) after the yes prints the same and is then re-raised. An error the
script does not handle while it makes the plan (no `docker` on the PATH, a
file it may not read) ends in a traceback, also with status 1 and nothing
changed.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

NAME = "EMAIL_AGENT_RELAY_LABEL_ID"
# The same grammar the service applies to the setting (thread_relay.py).
LABEL_ID = re.compile(r"Label_[A-Za-z0-9_-]{1,64}")
COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
OVERRIDE_NAMES = tuple(
    name.replace(".y", ".override.y") for name in COMPOSE_NAMES
)
# proxy_client.py's default when PROXY_URL is unset.
DEFAULT_PROXY_URL = "http://host.docker.internal:8000"
VERIFY_SECONDS = 120
VERIFY_INTERVAL = 2

_DRY_RUN_LINE = re.compile(
    r"\s*(?:[✔✓]\s*)?(?:DRY-RUN MODE -\s*)?(?:[✔✓]\s*)?Container (\S+)\s+"
    r"(Running|Recreate|Recreated|Created|Creating|Starting|Started)"
    r"(?:\s+\d+(?:\.\d+)?s)?\s*"
)
# A warning Compose prints beside its answer (stderr is read with stdout).
_COMPOSE_WARNING = re.compile(r'time="[^"]*" level=warning msg=".*"\s*')
_DRY_RUN_HEADER = re.compile(r"\s*\[\+\] .*")


class Signalled(Exception):
    """SIGHUP or SIGTERM arrived after the yes."""


_STOP_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
_stopping = False


def _raise_signalled(signum, frame):
    """The first of these signals is the interruption; while the script is
    stopping, a further one (a hangup is often delivered twice, and a
    session being torn down sends SIGTERM and SIGHUP together) returns
    quietly, so it cannot cut the put-back short."""
    global _stopping
    if _stopping:
        return
    _stopping = True
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise Signalled(signal.Signals(signum).name)


def _stop_listening() -> None:
    global _stopping
    _stopping = True


def tolerant(out):
    """`out`, except that a terminal or pipe that has gone away is not an
    error: after the yes, nothing may depend on a message being printed."""

    def say(text):
        try:
            out(text)
        except OSError:
            pass

    return say


class Refused(Exception):
    """A file is not in a shape this script will edit."""


def system_run(argv, cwd=None, env=None):
    """Run a command; (exit status, stdout and stderr together)."""
    result = subprocess.run(
        argv,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout


def read_exact(path: Path) -> str:
    """The file's text with its line endings as they are on disk."""
    return path.read_bytes().decode("utf-8")


def write_exact(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def write_back(path: Path, text: str) -> None:
    """Write `text` unless the file already holds exactly that."""
    try:
        if read_exact(path) == text:
            return
    except (OSError, UnicodeDecodeError):
        pass
    write_exact(path, text)


# -- pure: the two text edits ---------------------------------------------


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


def add_environment_entry(text: str, service: str, name: str) -> str:
    """The compose text with `name` passed through to `service`'s container:
    a `- NAME=${NAME}` entry in a list-style `environment:`, a
    `NAME: ${NAME}` entry in a map-style one, placed after the last entry.
    Unchanged when that entry is already there. Raises Refused for a shape it
    will not edit: no block-style `environment:` with entries, tabs, an
    anchor, alias or merge key in the service block, the service defined
    twice, or the name already there in another form."""
    lines = text.split("\n")
    tops = [i for i, line in enumerate(lines) if re.fullmatch(r"services:\s*(#.*)?", line)]
    if len(tops) != 1:
        raise Refused("the compose file has no single block-style top-level 'services:' key")
    children = [i for i in range(tops[0] + 1, len(lines)) if _is_content(lines[i])]
    if not children or _indent(lines[children[0]]) == 0:
        raise Refused("the compose file's 'services:' has no entries")
    service_indent = _indent(lines[children[0]])
    end_of_services = next((i for i in children if _indent(lines[i]) == 0), len(lines))
    heads = [
        i
        for i in children
        if i < end_of_services
        and _indent(lines[i]) == service_indent
        and re.fullmatch(rf"{re.escape(service)}:.*", lines[i].strip())
    ]
    if len(heads) != 1:
        raise Refused(f"the compose file does not define service '{service}' exactly once")
    head = heads[0]
    if not re.fullmatch(rf"{re.escape(service)}:\s*(#.*)?", lines[head].strip()):
        raise Refused(f"service '{service}' is not a plain block (an anchor or inline value follows its name)")
    end = next(
        (i for i in children if i > head and _indent(lines[i]) <= service_indent), len(lines)
    )
    block = range(head + 1, end)
    for i in block:
        if "\t" in lines[i]:
            raise Refused(f"service '{service}' has a tab in its block")
        if _is_content(lines[i]) and re.search(r"(^|\s)(<<\s*:|[&*][\w-])", lines[i].split("#")[0]):
            raise Refused(f"service '{service}' uses an anchor, an alias or a merge key")
    keys = [i for i in block if _is_content(lines[i])]
    if not keys:
        raise Refused(f"service '{service}' has an empty block")
    key_indent = _indent(lines[keys[0]])
    env_heads = [
        i for i in keys if _indent(lines[i]) == key_indent and lines[i].strip().startswith("environment:")
    ]
    if len(env_heads) != 1 or not re.fullmatch(r"environment:\s*(#.*)?", lines[env_heads[0]].strip()):
        raise Refused(
            f"service '{service}' has no block-style 'environment:' key to add the entry to"
        )
    env_head = env_heads[0]
    env_end = next((i for i in keys if i > env_head and _indent(lines[i]) <= key_indent), end)
    entries = [i for i in range(env_head + 1, env_end) if _is_content(lines[i])]
    if not entries:
        raise Refused(f"service '{service}' has an 'environment:' key with no entries")
    entry_indent = _indent(lines[entries[0]])
    if any(_indent(lines[i]) != entry_indent for i in entries):
        raise Refused(f"service '{service}' has 'environment:' entries this script cannot read")
    is_list = lines[entries[0]].strip().startswith("- ")
    if any(lines[i].strip().startswith("- ") != is_list for i in entries):
        raise Refused(f"service '{service}' mixes list and map entries under 'environment:'")
    wanted = f"- {name}=${{{name}}}" if is_list else f"{name}: ${{{name}}}"
    mention = re.compile(rf"(-\s*)?[\"']?{re.escape(name)}(?![A-Za-z0-9_])")
    mentions = [i for i in entries if mention.match(lines[i].strip())]
    if mentions:
        if len(mentions) == 1 and lines[mentions[0]].strip() == wanted:
            return text
        raise Refused(f"service '{service}' already has a {name} entry in another form")
    lines.insert(entries[-1] + 1, " " * entry_indent + wanted)
    edited = "\n".join(lines)
    return edited if edited.endswith("\n") else edited + "\n"


def set_env_value(text: str, name: str, value: str) -> str:
    """The .env text with NAME=value: appended, or filled into an empty
    `NAME=` line. Unchanged when it is already there. Raises Refused when
    the name is assigned another value, more than once, or with `export`."""
    lines = text.split("\n")
    hits = [i for i, line in enumerate(lines) if re.match(rf"\s*(export\s+)?{re.escape(name)}\s*=", line)]
    if not hits:
        body = text if text.endswith("\n") or not text else text + "\n"
        return f"{body}{name}={value}\n"
    if len(hits) > 1:
        raise Refused(f".env already assigns {name} more than once")
    line = lines[hits[0]]
    if line == f"{name}={value}":
        return text
    if line != f"{name}=":
        raise Refused(f".env already assigns {name}, to another value or in another form")
    lines[hits[0]] = f"{name}={value}"
    return "\n".join(lines)


# -- pure: reading what the tools said --------------------------------------


def container_pattern(project: str, service: str) -> re.Pattern:
    """Compose's name for a container of `service` in `project`
    (project-service-N), with the hash prefix it gives one being replaced."""
    return re.compile(rf"(?:[0-9a-f]+_)?{re.escape(project)}[-_]{re.escape(service)}[-_]\d+")


def dry_run_problems(output: str, project: str, service: str) -> list[str]:
    """Problems with Compose's dry run for `up -d --no-deps SERVICE`: a line
    about a container that is not this project's container for the service,
    or a line this script does not recognise."""
    problems = []
    container = container_pattern(project, service)
    for line in output.splitlines():
        if not line.strip() or _DRY_RUN_HEADER.fullmatch(line) or _COMPOSE_WARNING.fullmatch(line):
            continue
        match = _DRY_RUN_LINE.fullmatch(line)
        if not match:
            problems.append(f"Compose's dry run printed a line this script does not recognise: {line.strip()!r}")
        elif not container.fullmatch(match.group(1)):
            problems.append(f"Compose's dry run would touch another container: {match.group(1)}")
    return problems


def dry_run_state(output: str, project: str, service: str) -> str | None:
    """What Compose's dry run says it would do with this project's container
    for `service` ("Running" when it would leave it alone), or None when no
    line is about that container. Silence is not "Running", and one line
    that is not "Running" decides, wherever it comes among the lines."""
    container = container_pattern(project, service)
    states = [
        match.group(2)
        for line in output.splitlines()
        if (match := _DRY_RUN_LINE.fullmatch(line)) and container.fullmatch(match.group(1))
    ]
    if not states:
        return None
    return next((state for state in states if state != "Running"), "Running")


# The service's own lines, from the start of the line. The auth log line
# repeats the request path, so text anywhere else in a line can be a
# caller's.
_STARTUP_LINE = re.compile(r"email-agent: (?:INFO|ERROR) relay: (?:on|off)\b")
_SERVING_LINE = re.compile(r"INFO:\s+Uvicorn running on ")
_REFUSING_LINE = re.compile(r"email-agent: ERROR refusing to start\b")


_COLOUR = re.compile(r"\x1b\[[0-9;]*m")


def log_lines(logs: str) -> list[str]:
    """The log's lines without colour codes (uvicorn colours its lines when
    the container has a terminal)."""
    return _COLOUR.sub("", logs).splitlines()


def refusing_to_start(logs: str) -> bool:
    return any(_REFUSING_LINE.match(line) for line in log_lines(logs))


def startup_line(logs: str) -> str | None:
    """The newest line in which the service says, at start-up, whether the
    relay is on, when the server came up after it ("Uvicorn running on");
    None otherwise. Request lines also begin "relay:" and are not it."""
    lines = log_lines(logs)
    starts = [i for i, line in enumerate(lines) if _STARTUP_LINE.match(line)]
    if not starts:
        return None
    if not any(_SERVING_LINE.match(line) for line in lines[starts[-1] + 1 :]):
        return None
    return lines[starts[-1]]


def relay_is_on(logs: str, label_id: str) -> bool:
    """True when the service's newest start-up line says the relay is on for
    exactly this label id and the server came up after it."""
    line = startup_line(logs)
    return line is not None and re.match(
        rf"email-agent: INFO relay: on: .*label id {re.escape(label_id)}(?![A-Za-z0-9_-])", line
    ) is not None


def resolved_config(output: str) -> dict | None:
    """The object `docker compose config --format json` printed, with any
    warning lines before it left out; None when there is no such object."""
    lines = output.splitlines(keepends=True)
    while lines and _COMPOSE_WARNING.fullmatch(lines[0].rstrip("\n")):
        lines.pop(0)
    try:
        config = json.loads("".join(lines))
    except ValueError:
        return None
    return config if isinstance(config, dict) else None


def proxy_host(url: str) -> str | None:
    """host or host:port of a proxy URL, or None when it does not parse
    cleanly. Nothing else of the URL is returned: it can hold a password,
    and a password with '/', '?' or '#' in it makes the parser take part of
    it for the host."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or ("@" in url and parts.username is None) or "@" in parts.path + parts.query + parts.fragment:
        return None
    return f"{host}:{port}" if port else host


def config_differences(before: dict, after: dict, path: tuple = ()) -> list[tuple]:
    """Paths at which two resolved configurations differ."""
    if isinstance(before, dict) and isinstance(after, dict):
        found = []
        for key in sorted(set(before) | set(after)):
            if key not in before or key not in after:
                found.append((*path, key))
            else:
                found.extend(config_differences(before[key], after[key], (*path, key)))
        return found
    return [] if before == after else [path]


def service_environment(config: dict, service: str) -> dict:
    environment = (config.get("services") or {}).get(service, {}).get("environment") or {}
    if isinstance(environment, list):
        environment = dict(entry.partition("=")[::2] for entry in environment)
    return environment


def text_diff(old: str, new: str) -> list[str]:
    """The lines `new` adds or changes, as '+ line'. It returns no line that
    is in the old text: the .env holds secrets."""
    old_lines = old.split("\n")
    return [f"+ {line}" for line in new.split("\n") if line not in old_lines]


# -- the run ------------------------------------------------------------------


class Rollout:
    def __init__(self, args, run, ask, out, sleep, environ):
        self.args, self.run, self.ask, self.out, self.sleep = args, run, ask, out, sleep
        self.environ = environ
        self.stack = Path(args.stack_dir)
        self.problems: list[str] = []
        self.warnings: list[str] = []
        self.pulled = False
        self.backup: Path | None = None

    def compose(self, *rest):
        return self.run(["docker", "compose", *rest], cwd=self.stack, env={"COMPOSE_BAKE": "false", "COMPOSE_PROGRESS": "plain"})

    def git(self, *rest):
        return self.run(["git", "-C", str(self.checkout), *rest], env={"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})

    def config(self) -> dict | None:
        status, output = self.compose("config", "--format", "json")
        if status != 0:
            return None
        return resolved_config(output)

    def undo_lines(self) -> list[str]:
        service = self.args.service
        return [
            "UNDO (about a minute; the route then refuses every request again):",
            f"  1. In {self.env_file}, change the line to: {NAME}=",
            f"  2. cd {self.stack} && docker compose up -d --no-deps {service}",
            f"  3. docker compose logs {service} | grep 'relay:'   (expect: relay: off)",
            "  The compose entry can stay: with an empty value the relay is off.",
        ]

    # -- read-only: find the layout and build the plan ----------------------
    def plan(self) -> None:
        args, out = self.args, self.out
        service, label = args.service, args.label_id
        if not LABEL_ID.fullmatch(label):
            self.problems.append(
                "--label-id is not a Gmail user label id ('Label_' followed by 1 to 64 "
                "letters, digits, '_' or '-'). Use the id GET /labels shows, not the name."
            )
        if self.environ.get("COMPOSE_FILE"):
            self.problems.append("COMPOSE_FILE is set in the environment; unset it so Compose reads the stack directory's own file")
        present = [name for name in COMPOSE_NAMES if (self.stack / name).is_file()]
        if len(present) != 1:
            self.problems.append(f"expected exactly one compose file in {self.stack}, found {len(present)}")
            return
        overrides = [name for name in OVERRIDE_NAMES if (self.stack / name).exists()]
        if overrides:
            self.problems.append(f"there is an override file ({overrides[0]}); this script edits one compose file only")
        self.compose_file = self.stack / present[0]
        self.env_file = self.stack / ".env"
        self.env_existed = self.env_file.exists()
        try:
            self.compose_text = read_exact(self.compose_file)
            self.env_text = read_exact(self.env_file) if self.env_existed else ""
        except UnicodeDecodeError:
            self.problems.append("the compose file or .env is not UTF-8 text")
            return
        if "\r" in self.compose_text or "\r" in self.env_text:
            self.problems.append("the compose file or .env has Windows line endings; this script does not edit such a file")
            return
        if re.search(r"(?m)^\s*(export\s+)?COMPOSE_FILE\s*=", self.env_text):
            self.problems.append("COMPOSE_FILE is set in .env; this script edits the stack directory's one compose file only")
        out(f"Compose file: {self.compose_file}")
        out(f"Settings file: {self.env_file}")
        out(self.compose("version")[1].strip())

        self.before = self.config()
        if self.before is None:
            self.problems.append("'docker compose config --format json' failed or did not print JSON")
            return
        self.project = self.before.get("name")
        if not isinstance(self.project, str) or not self.project:
            self.problems.append("the resolved configuration has no project name, so the containers cannot be told apart")
            return
        services = self.before.get("services") or {}
        if service not in services:
            self.problems.append(f"the stack has no service '{service}'")
            return

        # The proxy must already protect this label.
        proxy, setting = args.proxy_service, args.proxy_setting
        protected = [
            part.strip()
            for part in str(service_environment(self.before, proxy).get(setting, "")).split(",")
        ]
        if proxy not in services or label not in protected:
            self.problems.append(
                f"the proxy does not protect this label: service '{proxy}' has no {setting} "
                f"that lists {label}. Deploy and verify the proxy's label protection first."
            )
        else:
            out(f"Proxy: '{proxy}' lists {label} in {setting}.")
            status, proxy_dry = self.compose("up", "-d", "--no-deps", "--dry-run", proxy)
            if (
                status != 0
                or dry_run_problems(proxy_dry, self.project, proxy)
                or dry_run_state(proxy_dry, self.project, proxy) != "Running"
            ):
                self.problems.append(
                    f"the proxy's protection is configured but is not running: Compose would "
                    f"recreate '{proxy}' (or its dry run did not say the container is running as configured). Deploy the proxy first."
                )

        # Which proxy the service calls. Only the host and port are printed.
        where = proxy_host(str(service_environment(self.before, service).get("PROXY_URL") or DEFAULT_PROXY_URL))
        if where is None:
            self.warnings.append(
                f"the PROXY_URL could not be read as a URL, so this script cannot say which proxy "
                f"'{service}' calls; check by hand that it is the service '{proxy}' checked above"
            )
        else:
            out(f"Proxy URL: '{service}' calls the proxy at {where}.")
        if where is not None and where.rsplit(":", 1)[0] != proxy and where != proxy:
            self.warnings.append(
                f"'{service}' calls its proxy at {where}, and this script cannot tell whether that is "
                f"the service '{proxy}' checked above; check by hand that it is"
            )

        # Where the service is built from.
        context = (services[service].get("build") or {}).get("context")
        if not context:
            self.problems.append(f"service '{service}' has no build context; this script rebuilds from a git checkout")
            return
        self.checkout = Path(context)
        head = self.git("rev-parse", "--short", "HEAD")[1].strip()
        branch = self.git("branch", "--show-current")[1].strip()
        dirty = self.git("status", "--porcelain")[1].strip()
        self.has_commit = self.git("merge-base", "--is-ancestor", args.expect_commit, "HEAD")[0] == 0
        out(f"Checkout: {self.checkout} at {head} on {branch or '(detached HEAD)'}")
        if dirty:
            self.problems.append(f"the checkout {self.checkout} has local changes, which the rebuild would include; commit or remove them first")
        if self.has_commit:
            out(f"  It already contains {args.expect_commit}; no pull is needed.")
        elif not branch:
            self.problems.append(f"the checkout lacks {args.expect_commit} and is on a detached HEAD, so it cannot be pulled")
        else:
            out(f"  It does not contain {args.expect_commit} yet; the run will 'git pull --ff-only'.")

        mode = service_environment(self.before, service).get("EMAIL_AGENT_AUTH") or "required"
        out(f"Auth: EMAIL_AGENT_AUTH is '{mode}' for '{service}'. The relay route needs a valid token in every mode.")
        if str(mode).strip().lower() == "off":
            self.warnings.append("EMAIL_AGENT_AUTH is 'off', so no token can be valid and the relay route will answer 401 to everyone")

        # The two edits.
        try:
            self.new_env_text = set_env_value(self.env_text, NAME, label)
            self.new_compose_text = add_environment_entry(self.compose_text, service, NAME)
        except Refused as refusal:
            self.problems.append(str(refusal))
            return
        out("")
        out("PLAN")
        if (self.new_env_text, self.new_compose_text) == (self.env_text, self.compose_text):
            out("  The setting is already in place in both files; no file is edited.")
        else:
            out(f"  0. Copy both files to a new directory under {args.backup_dir} (a copy of .env, with")
            out("     its keys; readable by this user only; the script does not remove it).")
            out(f"  1. Edit {self.env_file}:")
            for line in text_diff(self.env_text, self.new_env_text) or ["(no change)"]:
                out(f"       {line}")
            out(f"  2. Edit {self.compose_file} (service '{service}', environment):")
            for line in text_diff(self.compose_text, self.new_compose_text) or ["(no change)"]:
                out(f"       {line}")
        out(f"  3. Check that the resolved configuration changed for '{service}' only.")
        if not self.has_commit:
            out(f"  4. git -C {self.checkout} pull --ff-only, then check for {args.expect_commit}")
            out("     (the pull brings the branch's newest commit, which may be later than that one;")
            out("      the run prints the commit it builds from)")
        out(f"  5. docker compose up -d --build --no-deps {service}")
        out(f"  6. Wait up to {VERIFY_SECONDS} s for the service to log: relay: on ... label id {label}")
        out("")
        out(f"Compose's own dry run for '{service}' (as the files stand now):")
        status, service_dry = self.compose("up", "-d", "--no-deps", "--dry-run", service)
        for line in service_dry.splitlines():
            out(f"    {line}")
        if status != 0:
            self.problems.append("Compose's dry run failed")
        self.problems.extend(dry_run_problems(service_dry, self.project, service))
        if dry_run_state(service_dry, self.project, service) is None:
            self.problems.append(f"Compose's dry run said nothing about the container of '{service}'")
        out("")
        for line in self.undo_lines():
            out(line)

    def report(self) -> None:
        self.out("")
        for warning in self.warnings:
            self.out(f"WARNING: {warning}")
        for problem in self.problems:
            self.out(f"PROBLEM: {problem}")

    # -- after the yes --------------------------------------------------------
    def restore(self) -> None:
        """Both files as they were when the plan was made, byte for byte; a
        .env that did not exist is removed again."""
        if self.env_existed:
            write_back(self.env_file, self.env_text)
        else:
            self.env_file.unlink(missing_ok=True)
        write_back(self.compose_file, self.compose_text)

    def put_back(self, why: str) -> int:
        _stop_listening()
        self.out(f"STOPPED: {why}")
        if not self.wrote:
            already = (self.new_env_text, self.new_compose_text) == (self.env_text, self.compose_text)
            self.out(
                "No file was edited by this run"
                + (": the setting was already in place and is still in both files." if already else ".")
                + " No container was rebuilt."
            )
            if self.pulled:
                self.out(f"A 'git pull' was started in {self.checkout} before this; whatever it did is not undone.")
            return 3
        try:
            self.restore()
        except BaseException as error:
            self.out(
                f"The two files could not be put back ({type(error).__name__}) and may still be "
                f"edited, or cut short. The originals are in {self.backup or '(no backup: no file was edited)'}."
            )
            for line in self.undo_lines():
                self.out(line)
            if isinstance(error, Exception):
                return 3
            raise
        self.out("Both files were put back as they were. No container was rebuilt.")
        if self.pulled:
            self.out(f"A 'git pull' was started in {self.checkout} before this; whatever it did is not undone.")
        return 3

    def apply(self) -> int:
        self.out = tolerant(self.out)
        out, service = self.out, self.args.service
        try:
            current = (
                read_exact(self.env_file) if self.env_file.exists() else "",
                read_exact(self.compose_file),
            )
        except UnicodeDecodeError:
            current = None
        if current != (self.env_text, self.compose_text) or self.env_file.exists() != self.env_existed:
            out("STOPPED: a file changed since the plan was made. Nothing was changed; run it again.")
            return 3
        self.rebuild_started = False
        self.wrote = False
        # A dropped session or a kill ends Python without an exception, so
        # for the length of the apply they are turned into one, once.
        global _stopping
        _stopping = False
        previous = {}
        for signum in _STOP_SIGNALS:
            try:
                if signal.getsignal(signum) is signal.SIG_IGN:
                    continue  # ignored on purpose (nohup): it stays ignored
                previous[signum] = signal.signal(signum, _raise_signalled)
            except ValueError:  # not the main thread: the default stays
                pass
        try:
            return self.apply_edits()
        except BaseException as error:
            _stop_listening()
            # Nothing after the yes may leave the files edited without
            # saying so: an interrupt, a signal, a command that cannot be
            # run, an answer in a shape this script did not expect.
            what = f"{type(error).__name__} {error}".strip() if isinstance(error, Signalled) else type(error).__name__
            if self.rebuild_started:
                out(f"STOPPED: interrupted ({what}) after the rebuild of '{service}' started. The edits are still in the files.")
                out(
                    "If the rebuild command was still running it was stopped with this script, so the "
                    f"container may be stopped or half recreated: check 'docker compose ps {service}'."
                )
                for line in self.undo_lines():
                    out(line)
            else:
                self.put_back(f"interrupted ({what}) before the rebuild")
            if isinstance(error, Exception):
                return 3
            raise
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def apply_edits(self) -> int:
        args, out = self.args, self.out
        service, label = args.service, args.label_id
        edited = (self.new_env_text, self.new_compose_text) != (self.env_text, self.compose_text)
        if edited:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            backup = Path(args.backup_dir) / stamp
            backup.mkdir(parents=True, mode=0o700)
            backup.chmod(0o700)
            for original in (self.compose_file, self.env_file):
                if original.exists():
                    copy = backup / original.name
                    shutil.copy2(original, copy)
                    copy.chmod(0o600)
            self.backup = backup
            out(f"Backed up both files to {backup}")
            self.wrote = True
            write_exact(self.env_file, self.new_env_text)
            write_exact(self.compose_file, self.new_compose_text)
        else:
            out("The setting is already in place in both files; no file was edited.")

        after = self.config()
        if after is None:
            return self.put_back("'docker compose config' failed on the edited files")
        expected = ("services", service, "environment", NAME)
        unexpected = [path for path in config_differences(self.before, after) if path != expected]
        if unexpected:
            where = "; ".join("/".join(str(part) for part in path) for path in unexpected)
            return self.put_back(f"the resolved configuration changed somewhere else too: {where}")
        if service_environment(after, service).get(NAME) != label:
            return self.put_back(f"the setting does not reach '{service}' with the value written")

        if not self.has_commit:
            self.pulled = True
            status, output = self.git("pull", "--ff-only")
            if status != 0:
                out(output.strip())
                return self.put_back(f"'git pull --ff-only' failed in {self.checkout}")
            if self.git("merge-base", "--is-ancestor", args.expect_commit, "HEAD")[0] != 0:
                return self.put_back(f"after the pull the checkout still lacks {args.expect_commit}")
            head = self.git("rev-parse", "--short", "HEAD")[1].strip()
            out(f"Pulled: the checkout is now at {head}, which is what will be built.")

        status, service_dry = self.compose("up", "-d", "--no-deps", "--dry-run", service)
        problems = dry_run_problems(service_dry, self.project, service)
        if dry_run_state(service_dry, self.project, service) is None:
            problems.append(f"Compose's dry run said nothing about the container of '{service}'")
        if status != 0 or problems:
            return self.put_back("; ".join(problems) or "Compose's dry run failed")

        self.rebuild_started = True
        status, output = self.compose("up", "-d", "--build", "--no-deps", service)
        out(output.strip())
        if status != 0:
            out(f"STOPPED: the rebuild of '{service}' failed. The edits are still in the files.")
            for line in self.undo_lines():
                out(line)
            return 3

        waited = 0
        while True:
            logs = self.compose("logs", "--no-log-prefix", service)[1]
            if refusing_to_start(logs):
                out(f"STOPPED: '{service}' is refusing to start (see its log). The edits are still in the files.")
                break
            if relay_is_on(logs, label):
                out(f"Verified, from the service's log: {startup_line(logs).strip()}")
                out("")
                out("DONE. Left to do by hand:")
                out(f"  - commit the compose file edit in {self.stack} (.env stays uncommitted)")
                out("  - have a caller read one labelled thread (200) and one unlabelled thread (403)")
                if self.backup:
                    out(f"  - remove {self.backup} when it is no longer wanted (it holds a copy of .env)")
                out("")
                for text in self.undo_lines():
                    out(text)
                return 0
            if waited >= VERIFY_SECONDS:
                out(
                    f"STOPPED: after {VERIFY_SECONDS} s '{service}' did not report the relay on for "
                    f"{label}. The edits are still in the files and the service was rebuilt."
                )
                break
            self.sleep(VERIFY_INTERVAL)
            waited += VERIFY_INTERVAL
        for line in self.undo_lines():
            out(line)
        return 3


def main(
    argv=None,
    *,
    run=system_run,
    ask=input,
    out=print,
    sleep=time.sleep,
    environ=None,
    stdin_is_terminal=None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stack-dir", required=True, help="the Docker Compose project directory")
    parser.add_argument("--label-id", required=True, help="the relay label's Gmail id (Label_...)")
    parser.add_argument("--expect-commit", required=True, help="a commit the service's checkout must contain before the rebuild")
    parser.add_argument("--service", default="email-agent")
    parser.add_argument("--proxy-service", default="api-proxy")
    parser.add_argument("--proxy-setting", default="PROTECTED_LABEL_IDS", help="the proxy's protected-label setting")
    parser.add_argument("--backup-dir", default=str(Path.home() / "relay-rollout-backups"))
    parser.add_argument("--dry-run", action="store_true", help="print the plan and change nothing")
    args = parser.parse_args(argv)

    rollout = Rollout(args, run, ask, out, sleep, os.environ if environ is None else environ)
    rollout.plan()
    rollout.report()
    if rollout.problems:
        out("REFUSED: nothing was changed.")
        return 2
    if args.dry_run:
        out("DRY RUN: nothing was changed.")
        return 0
    if stdin_is_terminal is None:
        stdin_is_terminal = ask is not input or sys.stdin.isatty()
    if not stdin_is_terminal:
        out("Not confirmed: the yes is typed at a terminal, and input is not one. Nothing was changed.")
        return 1
    try:
        answer = ask("Type yes to apply this plan: ")
    except EOFError:
        answer = ""
    if answer.strip() != "yes":
        out("Not confirmed: nothing was changed.")
        return 1
    return rollout.apply()


if __name__ == "__main__":
    sys.exit(main())
