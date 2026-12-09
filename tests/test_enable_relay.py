"""deploy/enable_relay.py, the rollout script, driven against a fake
`docker compose` and `git` over a real temporary directory. Nothing here
touches a real Docker daemon, a real stack or a real mailbox; every value is
synthetic."""

import importlib.util
import io
import json
import os
import re
import signal
import stat
from pathlib import Path

import pytest

import thread_relay

_SPEC = importlib.util.spec_from_file_location(
    "enable_relay", Path(__file__).parent.parent / "deploy" / "enable_relay.py"
)
enable_relay = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(enable_relay)

LABEL = "Label_900001"
NAME = "EMAIL_AGENT_RELAY_LABEL_ID"
COMMIT = "abc1234"
SECRETS = ["aproxy_SECRETCANARY0000000000000000000", "synthetic-secret-token-00000000000000001"]

LIST_COMPOSE = """\
services:
  api-proxy:
    build: ../api-proxy
    environment:
      - PROTECTED_LABEL_IDS=${PROTECTED_LABEL_IDS}
  email-agent:
    build: ../email-agent
    ports:
      - "127.0.0.1:8081:8081"
    environment:
      - PROXY_API_KEY=${PROXY_API_KEY}
      - EMAIL_AGENT_API_KEYS=${EMAIL_AGENT_API_KEYS}
      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}
    restart: unless-stopped
  calendar-agent:
    build: ../calendar-agent
    environment:
      - PROXY_API_KEY=${PROXY_API_KEY}
"""

MAP_COMPOSE = """\
services:
  api-proxy:
    build: ../api-proxy
    environment:
      PROTECTED_LABEL_IDS: ${PROTECTED_LABEL_IDS}
  email-agent:
    build: ../email-agent
    environment:
      PROXY_API_KEY: ${PROXY_API_KEY}
      EMAIL_AGENT_AUTH: ${EMAIL_AGENT_AUTH}
"""

ENV = f"""\
PROXY_API_KEY={SECRETS[0]}
EMAIL_AGENT_API_KEYS=assistant:{SECRETS[1]}
EMAIL_AGENT_AUTH=optional
PROTECTED_LABEL_IDS={LABEL}
"""

SERVING = "INFO:     Uvicorn running on http://0.0.0.0:8081\n"
ON_LINE = "email-agent: INFO " + thread_relay.startup_message(thread_relay.RelaySettings(LABEL))[1] + "\n"
OFF_LINE = "email-agent: INFO " + thread_relay.startup_message(thread_relay.RelaySettings(None))[1] + "\n"

CHANGING = ("up", "pull", "build", "restart", "down", "rm", "stop", "start", "kill", "exec")


class FakeHost:
    """A stand-in for `docker compose` and `git` on the deployment host.

    It resolves the compose file and .env in the stack directory the way
    Compose does for the shapes used here (`${NAME}` from .env, list or map
    `environment:`), remembers what each container was started with, and
    answers the dry run in Compose v5 wording."""

    def __init__(self, stack: Path, checkout: Path):
        self.stack, self.checkout = stack, checkout
        self.calls: list[list[str]] = []
        self.head_contains_commit = False
        self.pull_brings_commit = True
        self.pull_fails = False
        self.branch = "main"
        self.dirty = False
        self.extra_dry_run_lines: list[str] = []
        self.leak_to: str | None = None
        self.log_override: str | None = None
        self.no_build_context = False
        self.silent_dry_run: set[str] = set()
        self.explode: tuple[str, BaseException] | None = None
        self.config_prefix = ""
        self.envs: list[dict] = []
        # exit statuses, so that a command can fail with its usual output
        self.config_status = 0
        self.up_status = 0
        self.dry_run_statuses: dict[str, list[int]] = {}
        self.proxy_dry_run_lines: list[str] = []
        self.value_reaching_service: str | None = None
        self.extra_service_environment: dict[str, str] = {}
        self.started = self.resolved()

    # -- what Compose would resolve -------------------------------------
    def resolved(self) -> dict:
        env = dict(
            line.split("=", 1)
            for line in (self.stack / ".env").read_text().splitlines()
            if "=" in line and not line.startswith("#")
        )
        services: dict = {}
        current, in_env = None, False
        for line in (self.stack / "docker-compose.yml").read_text().splitlines():
            if re.fullmatch(r"  [\w-]+:", line):
                current = line.strip()[:-1]
                services[current] = {"environment": {}, "build": {"context": str(self.checkout if current == "email-agent" else self.stack.parent / current)}}
                in_env = False
            elif current and re.fullmatch(r"    \w+:.*", line):
                in_env = line.strip() == "environment:"
            elif current and in_env and line.startswith("      "):
                entry = line.strip().removeprefix("- ")
                key, _, value = entry.partition("=") if "=" in entry.split(":")[0] else entry.partition(":")
                value = re.sub(r"\$\{(\w+)\}", lambda m: env.get(m.group(1), ""), value.strip())
                services[current]["environment"][key.strip()] = value
        if self.leak_to and NAME in env:
            services[self.leak_to]["environment"][NAME] = env[NAME]
        agent_env = services.get("email-agent", {}).get("environment", {})
        if agent_env.get(NAME):
            if self.value_reaching_service is not None:
                agent_env[NAME] = self.value_reaching_service
            agent_env.update(self.extra_service_environment)
        if self.no_build_context:
            del services["email-agent"]["build"]
        return {"name": "stack", "services": services}

    def logs(self, service: str) -> str:
        if self.log_override is not None:
            return self.log_override
        env = self.started["services"][service]["environment"]
        settings = thread_relay.load_relay_settings(env)
        relay = thread_relay.startup_message(settings)[1]
        mode = env.get("EMAIL_AGENT_AUTH", "required")
        return (
            f"email-agent: WARNING auth: EMAIL_AGENT_AUTH={mode}: requests without a token are served\n"
            f"email-agent: INFO {relay}\n"
            "INFO:     Uvicorn running on http://0.0.0.0:8081\n"
        )

    # -- the runner the script is given ----------------------------------
    def __call__(self, argv, cwd=None, env=None):
        self.calls.append(list(argv))
        if self.explode and self.explode[0] in argv:
            raise self.explode[1]
        if argv[:2] == ["docker", "compose"]:
            assert Path(cwd) == self.stack
            assert (env or {}).get("COMPOSE_BAKE") == "false"
            self.envs.append(dict(env))
            rest = argv[2:]
            if rest == ["version"]:
                return 0, "Docker Compose version v5.5.1\n"
            if rest == ["config", "--format", "json"]:
                return self.config_status, self.config_prefix + json.dumps(self.resolved(), indent=2) + "\n"
            if rest[0] == "up" and "--dry-run" in rest:
                assert "--build" not in rest
                service = rest[-1]
                if service in self.silent_dry_run:
                    return 0, ""
                now = self.resolved()["services"][service]
                state = "Running" if now == self.started["services"][service] else "Recreate"
                lines = [f" Container stack-{service}-1 {state}"] + self.extra_dry_run_lines
                if service == "api-proxy":
                    lines += self.proxy_dry_run_lines
                statuses = self.dry_run_statuses.get(service) or [0]
                status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
                return status, "\n".join(lines) + "\n"
            if rest[0] == "up":
                service = rest[-1]
                if self.up_status != 0:
                    return self.up_status, "failed to solve: process did not complete successfully\n"
                self.started["services"][service] = self.resolved()["services"][service]
                return 0, f" Container stack-{service}-1 Started\n"
            if rest[0] == "logs":
                return 0, self.logs(rest[-1])
        if argv[:3] == ["git", "-C", str(self.checkout)]:
            rest = argv[3:]
            if rest == ["rev-parse", "--short", "HEAD"]:
                return 0, "def5678\n" if not self.head_contains_commit else f"{COMMIT}\n"
            if rest == ["branch", "--show-current"]:
                return 0, f"{self.branch}\n"
            if rest == ["status", "--porcelain"]:
                return 0, " M email_server.py\n" if self.dirty else ""
            if rest[:2] == ["merge-base", "--is-ancestor"]:
                return (0 if self.head_contains_commit else 1), ""
            if rest == ["pull", "--ff-only"]:
                if self.pull_fails:
                    return 1, "fatal: Not possible to fast-forward, aborting.\n"
                self.head_contains_commit = self.pull_brings_commit
                return 0, "Updating def5678..abc1234\n"
        raise AssertionError(f"the script ran a command the fake does not know: {argv}")

    def changing_calls(self) -> list[list[str]]:
        changing = []
        for argv in self.calls:
            words = argv[2:] if argv[0] == "docker" else argv[3:]
            if words[0] in CHANGING and "--dry-run" not in words:
                changing.append(argv)
        return changing


@pytest.fixture
def stack(tmp_path):
    directory = tmp_path / "stack"
    directory.mkdir()
    (directory / "docker-compose.yml").write_text(LIST_COMPOSE)
    (directory / ".env").write_text(ENV)
    (tmp_path / "email-agent").mkdir()
    return directory


@pytest.fixture
def host(stack, tmp_path):
    return FakeHost(stack, tmp_path / "email-agent")


def run_script(stack, host, tmp_path, *extra, answer="yes", label=LABEL):
    printed: list[str] = []
    asked: list[str] = []

    def ask(prompt):
        asked.append(prompt)
        return answer

    status = enable_relay.main(
        ["--stack-dir", str(stack), "--label-id", label, "--expect-commit", COMMIT,
         "--backup-dir", str(tmp_path / "backups"), *extra],
        run=host,
        ask=ask,
        out=printed.append,
        sleep=lambda seconds: None,
        environ={},
    )
    return status, "\n".join(printed), asked


def files(stack):
    return (stack / "docker-compose.yml").read_text(), (stack / ".env").read_text()


class TestDryRun:
    def test_it_changes_nothing_and_prints_the_plan_and_the_undo(self, stack, host, tmp_path):
        before = files(stack)

        status, output, asked = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0
        assert files(stack) == before
        assert host.changing_calls() == []
        assert asked == []
        assert not (tmp_path / "backups").exists()
        assert f"+ {NAME}={LABEL}" in output
        assert f"+       - {NAME}=${{{NAME}}}" in output
        assert "docker compose up -d --build --no-deps email-agent" in output
        assert "UNDO" in output
        assert "DRY RUN: nothing was changed" in output

    def test_it_shows_composes_own_dry_run_and_the_version(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert "Docker Compose version v5.5.1" in output
        assert "Container stack-email-agent-1 Running" in output

    def test_it_prints_no_value_from_the_env_file(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        for secret in SECRETS:
            assert secret not in output

    def test_it_says_which_auth_mode_the_service_runs_in(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert "EMAIL_AGENT_AUTH is 'optional'" in output

    def test_auth_off_is_a_warning_because_the_route_would_refuse_everyone(self, stack, host, tmp_path):
        (stack / ".env").write_text(ENV.replace("EMAIL_AGENT_AUTH=optional", "EMAIL_AGENT_AUTH=off"))
        host.started = host.resolved()

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0
        assert "WARNING" in output and "off" in output


class TestRefusals:
    """Each of these is found by the dry run, exits 2 and changes nothing."""

    def refused(self, stack, host, tmp_path, *extra, label=LABEL):
        before = files(stack) if (stack / "docker-compose.yml").exists() else None
        dry_status, dry_output, _ = run_script(stack, host, tmp_path, "--dry-run", *extra, label=label)
        host.calls.clear()
        status, output, asked = run_script(stack, host, tmp_path, *extra, label=label)

        assert dry_status == 2 and status == 2
        assert asked == [], "a refused plan must not ask for a yes"
        assert host.changing_calls() == []
        if before is not None:
            assert files(stack) == before
        assert "PROBLEM" in dry_output
        return output

    @pytest.mark.parametrize("label", ["INBOX", "assistant/relay-ok", "Label_", "label_900001", "Label_9 1"])
    def test_a_label_id_that_is_not_a_user_label_id(self, label, stack, host, tmp_path):
        assert "not a Gmail user label id" in self.refused(stack, host, tmp_path, label=label)

    def test_no_compose_file(self, stack, host, tmp_path):
        (stack / "docker-compose.yml").unlink()

        assert "compose file" in self.refused(stack, host, tmp_path)

    def test_two_compose_files(self, stack, host, tmp_path):
        (stack / "compose.yaml").write_text(LIST_COMPOSE)

        assert "compose file" in self.refused(stack, host, tmp_path)

    def test_an_override_file(self, stack, host, tmp_path):
        (stack / "docker-compose.override.yml").write_text("services: {}\n")

        assert "override" in self.refused(stack, host, tmp_path)

    def test_the_service_is_not_in_the_stack(self, stack, host, tmp_path):
        assert "no service" in self.refused(stack, host, tmp_path, "--service", "mail-agent")

    def test_the_service_has_no_environment_key(self, stack, host, tmp_path):
        text = LIST_COMPOSE.replace(
            "    environment:\n      - PROXY_API_KEY=${PROXY_API_KEY}\n      - EMAIL_AGENT_API_KEYS=${EMAIL_AGENT_API_KEYS}\n      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "    env_file: .env\n",
        )
        assert text != LIST_COMPOSE
        (stack / "docker-compose.yml").write_text(text)
        host.started = host.resolved()

        assert "environment:" in self.refused(stack, host, tmp_path)

    def test_a_flow_style_environment(self, stack, host, tmp_path):
        text = LIST_COMPOSE.replace(
            "    environment:\n      - PROXY_API_KEY=${PROXY_API_KEY}\n      - EMAIL_AGENT_API_KEYS",
            "    environment: [\"PROXY_API_KEY=${PROXY_API_KEY}\"]\n    labels:\n      - EMAIL_AGENT_API_KEYS",
        )
        assert text != LIST_COMPOSE
        (stack / "docker-compose.yml").write_text(text)

        assert "environment:" in self.refused(stack, host, tmp_path)

    def test_the_setting_is_already_there_with_another_value(self, stack, host, tmp_path):
        (stack / ".env").write_text(ENV + f"{NAME}=Label_900002\n")

        assert "already" in self.refused(stack, host, tmp_path)

    def test_the_proxy_does_not_protect_this_label(self, stack, host, tmp_path):
        (stack / ".env").write_text(ENV.replace(f"PROTECTED_LABEL_IDS={LABEL}", "PROTECTED_LABEL_IDS=Label_900002"))
        host.started = host.resolved()

        output = self.refused(stack, host, tmp_path)

        assert "api-proxy" in output and "PROTECTED_LABEL_IDS" in output

    def test_the_proxy_protection_is_configured_but_not_what_is_running(self, stack, host, tmp_path):
        host.started["services"]["api-proxy"]["environment"]["PROTECTED_LABEL_IDS"] = ""

        assert "not running" in self.refused(stack, host, tmp_path)

    def test_composes_dry_run_names_another_container(self, stack, host, tmp_path):
        host.extra_dry_run_lines = [" Container stack-claude-code-1 Recreate"]

        assert "claude-code" in self.refused(stack, host, tmp_path)

    def test_composes_dry_run_prints_a_line_the_script_does_not_recognise(self, stack, host, tmp_path):
        host.extra_dry_run_lines = ["#8 naming to docker.io/library/stack-email-agent"]

        assert "does not recognise" in self.refused(stack, host, tmp_path)

    def test_the_service_is_not_built_from_a_checkout(self, stack, host, tmp_path):
        host.no_build_context = True

        assert "build" in self.refused(stack, host, tmp_path)

    def test_the_checkout_lacks_the_commit_and_is_on_no_branch(self, stack, host, tmp_path):
        host.branch = ""

        assert "detached" in self.refused(stack, host, tmp_path)

    def test_compose_file_named_in_the_environment(self, stack, host, tmp_path):
        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT, "--dry-run"],
            run=host, ask=lambda prompt: "yes", out=printed.append, sleep=lambda s: None,
            environ={"COMPOSE_FILE": "other.yml"},
        )

        assert status == 2
        assert "COMPOSE_FILE" in "\n".join(printed)


class TestApply:
    def test_it_edits_both_files_pulls_rebuilds_only_the_service_and_verifies(self, stack, host, tmp_path):
        status, output, asked = run_script(stack, host, tmp_path)

        compose, env = files(stack)
        assert status == 0
        assert asked == ["Type yes to apply this plan: "]
        assert env == ENV + f"{NAME}={LABEL}\n"
        assert compose == LIST_COMPOSE.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n" f"      - {NAME}=${{{NAME}}}\n",
        )
        assert host.changing_calls() == [
            ["git", "-C", str(host.checkout), "pull", "--ff-only"],
            ["docker", "compose", "up", "-d", "--build", "--no-deps", "email-agent"],
        ]
        assert host.started["services"]["email-agent"]["environment"][NAME] == LABEL
        assert "relay: on" in output and "DONE" in output

    def test_a_map_style_environment_gets_a_map_entry(self, stack, host, tmp_path):
        (stack / "docker-compose.yml").write_text(MAP_COMPOSE)
        host.started = host.resolved()

        status, _, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert files(stack)[0] == MAP_COMPOSE + f"      {NAME}: ${{{NAME}}}\n"

    def test_only_the_named_service_changes_in_the_resolved_config(self, stack, host, tmp_path):
        before = host.resolved()

        run_script(stack, host, tmp_path)

        after = host.resolved()
        assert after["services"]["email-agent"]["environment"].pop(NAME) == LABEL
        assert after == before

    def test_anything_but_yes_changes_nothing(self, stack, host, tmp_path):
        before = files(stack)

        status, _, asked = run_script(stack, host, tmp_path, answer="y")

        assert status == 1
        assert len(asked) == 1
        assert files(stack) == before
        assert host.changing_calls() == []

    def test_no_pull_when_the_checkout_already_has_the_commit(self, stack, host, tmp_path):
        host.head_contains_commit = True

        status, _, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert host.changing_calls() == [
            ["docker", "compose", "up", "-d", "--build", "--no-deps", "email-agent"]
        ]

    def test_the_originals_are_backed_up_where_only_the_owner_can_read_them(self, stack, host, tmp_path):
        run_script(stack, host, tmp_path)

        (backup,) = (tmp_path / "backups").iterdir()
        assert stat.S_IMODE(backup.stat().st_mode) == 0o700
        assert (backup / "docker-compose.yml").read_text() == LIST_COMPOSE
        assert (backup / ".env").read_text() == ENV
        assert stat.S_IMODE((backup / ".env").stat().st_mode) == 0o600

    def test_it_prints_no_value_from_the_env_file(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path)

        for secret in SECRETS:
            assert secret not in output

    def test_a_second_run_edits_nothing_and_still_verifies(self, stack, host, tmp_path):
        run_script(stack, host, tmp_path)
        after_first = files(stack)
        host.calls.clear()

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert files(stack) == after_first
        assert "already in place" in output

    def test_every_up_names_the_service_and_carries_no_deps(self, stack, host, tmp_path):
        run_script(stack, host, tmp_path)

        ups = [argv for argv in host.calls if argv[:3] == ["docker", "compose", "up"]]
        assert ups
        for argv in ups:
            assert "--no-deps" in argv
            assert argv[-1] in ("email-agent", "api-proxy")
            if argv[-1] == "api-proxy":
                assert "--dry-run" in argv


class TestApplyStopsAndPutsTheFilesBack:
    def stopped(self, stack, host, tmp_path):
        before = files(stack)

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3
        assert files(stack) == before
        assert not [argv for argv in host.changing_calls() if argv[:3] == ["docker", "compose", "up"]]
        assert "put back" in output
        return output

    def test_when_another_service_would_receive_the_setting(self, stack, host, tmp_path):
        host.leak_to = "calendar-agent"

        assert "calendar-agent" in self.stopped(stack, host, tmp_path)

    def test_when_the_pull_fails(self, stack, host, tmp_path):
        host.pull_fails = True

        assert "pull" in self.stopped(stack, host, tmp_path)

    def test_when_the_pull_does_not_bring_the_commit(self, stack, host, tmp_path):
        host.pull_brings_commit = False

        assert COMMIT in self.stopped(stack, host, tmp_path)

    def test_when_a_file_changed_between_the_plan_and_the_yes(self, stack, host, tmp_path):
        printed = []

        def ask(prompt):
            (stack / ".env").write_text(ENV + "OTHER=1\n")
            return "yes"

        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=host, ask=ask, out=printed.append, sleep=lambda s: None, environ={},
        )

        assert status == 3
        assert (stack / ".env").read_text() == ENV + "OTHER=1\n"
        assert host.changing_calls() == []


class TestVerification:
    def test_a_service_that_does_not_report_the_relay_on_fails_the_run_and_prints_the_undo(
        self, stack, host, tmp_path
    ):
        host.log_override = "email-agent: INFO relay: off (EMAIL_AGENT_RELAY_LABEL_ID is not set)\n"

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3
        assert "UNDO" in output
        assert "did not report" in output

    def test_a_service_that_refuses_to_start_fails_at_once(self, stack, host, tmp_path):
        host.log_override = "email-agent: ERROR refusing to start: EMAIL_AGENT_API_KEYS: entry 1 has an empty token\n"

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3
        assert "refusing to start" in output

    def test_another_labels_line_does_not_pass(self, stack, host, tmp_path):
        host.log_override = "email-agent: INFO " + thread_relay.startup_message(
            thread_relay.RelaySettings("Label_9000010")
        )[1] + "\n"

        status, _, _ = run_script(stack, host, tmp_path)

        assert status == 3

    def test_the_line_it_waits_for_is_the_one_the_service_logs(self):
        line = "email-agent: INFO " + thread_relay.startup_message(thread_relay.RelaySettings(LABEL))[1]

        assert enable_relay.relay_is_on(line + "\n" + SERVING, LABEL)
        assert not enable_relay.relay_is_on(line.replace(LABEL, "Label_900002") + "\n" + SERVING, LABEL)

    def test_the_label_grammar_is_the_services(self):
        for value in ["Label_1", "Label_ab-C_9", "INBOX", "Label_", "label_1", "Label_" + "9" * 65]:
            accepted = thread_relay.load_relay_settings({NAME: value}).enabled
            assert bool(enable_relay.LABEL_ID.fullmatch(value)) == accepted


class TestComposeText:
    def test_comments_and_blank_lines_inside_the_block_are_kept(self):
        text = LIST_COMPOSE.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "      # rollout mode\n\n      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
        )

        edited = enable_relay.add_environment_entry(text, "email-agent", NAME)

        assert edited == text.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n" f"      - {NAME}=${{{NAME}}}\n",
        )

    def test_an_entry_already_there_in_the_expected_form_is_left_alone(self):
        once = enable_relay.add_environment_entry(LIST_COMPOSE, "email-agent", NAME)

        assert enable_relay.add_environment_entry(once, "email-agent", NAME) == once

    @pytest.mark.parametrize(
        "entry", [f"      - {NAME}=Label_900002\n", f"      - {NAME}\n", f'      - "{NAME}=${{OTHER}}"\n']
    )
    def test_an_entry_already_there_in_another_form_is_refused(self, entry):
        text = LIST_COMPOSE.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n" + entry,
        )

        with pytest.raises(enable_relay.Refused):
            enable_relay.add_environment_entry(text, "email-agent", NAME)

    @pytest.mark.parametrize(
        "damage",
        [
            lambda t: t.replace("    environment:\n      - PROXY_API_KEY=${PROXY_API_KEY}\n      - EMAIL_AGENT_API_KEYS", "    environment:\n\t  - PROXY_API_KEY=${PROXY_API_KEY}\n      - EMAIL_AGENT_API_KEYS"),
            lambda t: t.replace("  email-agent:\n", "  email-agent: &agent\n"),
            lambda t: t.replace("      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n", "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n      <<: *common\n"),
            lambda t: t.replace("    environment:\n      - PROXY_API_KEY=${PROXY_API_KEY}\n      - EMAIL_AGENT_API_KEYS=${EMAIL_AGENT_API_KEYS}\n      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n", "    environment:\n"),
            lambda t: t.replace("services:\n", "services: {}\n"),
            lambda t: t + "  email-agent:\n    image: x\n",
        ],
    )
    def test_a_shape_it_cannot_edit_safely_is_refused(self, damage):
        text = damage(LIST_COMPOSE)
        assert text != LIST_COMPOSE

        with pytest.raises(enable_relay.Refused):
            enable_relay.add_environment_entry(text, "email-agent", NAME)

    def test_the_last_service_in_the_file_with_no_trailing_newline(self):
        text = MAP_COMPOSE.rstrip("\n")

        edited = enable_relay.add_environment_entry(text, "email-agent", NAME)

        assert edited == MAP_COMPOSE + f"      {NAME}: ${{{NAME}}}\n"


class TestEnvText:
    def test_appends_with_a_newline_when_the_file_has_none(self):
        assert enable_relay.set_env_value("A=1", NAME, LABEL) == f"A=1\n{NAME}={LABEL}\n"

    def test_fills_in_an_empty_assignment_in_place(self):
        assert enable_relay.set_env_value(f"A=1\n{NAME}=\nB=2\n", NAME, LABEL) == f"A=1\n{NAME}={LABEL}\nB=2\n"

    def test_the_same_value_is_left_alone(self):
        text = f"A=1\n{NAME}={LABEL}\n"

        assert enable_relay.set_env_value(text, NAME, LABEL) == text

    @pytest.mark.parametrize("existing", [f"{NAME}=Label_900002\n", f"{NAME}={LABEL}\n{NAME}={LABEL}\n", f"export {NAME}={LABEL}\n"])
    def test_another_value_or_a_repeated_or_exported_name_is_refused(self, existing):
        with pytest.raises(enable_relay.Refused):
            enable_relay.set_env_value("A=1\n" + existing, NAME, LABEL)


class TestTheContainerNameIsExact:
    """r3-5: the dry run's container must be this project's container for
    this service, not one whose name merely ends the same way."""

    @pytest.mark.parametrize(
        ("line", "service"),
        [
            (" Container stack-x-email-agent-1 Recreate", "email-agent"),
            (" Container otherproject-email-agent-1 Recreate", "email-agent"),
            (" Container stack-email-agent-1 Recreate", "agent"),
            (" Container stack-calendar-api-proxy-1 Running", "api-proxy"),
        ],
    )
    def test_a_container_of_another_service_or_project_is_a_problem(self, line, service):
        assert enable_relay.dry_run_problems(line + "\n", "stack", service)

    @pytest.mark.parametrize(
        "name", ["stack-email-agent-1", "stack_email-agent_1", "0a1b2c3d4e5f_stack-email-agent-1"]
    )
    def test_this_projects_container_for_the_service_is_not(self, name):
        assert enable_relay.dry_run_problems(f" Container {name} Recreate\n", "stack", "email-agent") == []

    def test_a_project_name_is_not_read_as_a_pattern(self):
        assert enable_relay.dry_run_problems(" Container stXck-email-agent-1 Running\n", "st.ck", "email-agent")

    def test_a_configuration_with_no_project_name_is_refused(self, stack, host, tmp_path):
        resolved = host.resolved
        host.resolved = lambda: {k: v for k, v in resolved().items() if k != "name"}

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 2 and "project name" in output


class TestADryRunThatSaysNothing:
    """r3-1: no line about the container is not the same as "Running"."""

    def test_a_silent_proxy_dry_run_is_refused(self, stack, host, tmp_path):
        host.started["services"]["api-proxy"]["environment"]["PROTECTED_LABEL_IDS"] = ""
        host.silent_dry_run = {"api-proxy"}

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 2 and "not running" in output
        assert host.changing_calls() == []

    def test_a_silent_dry_run_for_the_service_is_refused(self, stack, host, tmp_path):
        host.silent_dry_run = {"email-agent"}

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 2 and "said nothing about" in output
        assert host.changing_calls() == []

    def test_the_state_is_read_from_this_containers_line_only(self):
        state = enable_relay.dry_run_state

        assert state(" Container stack-api-proxy-1 Running\n", "stack", "api-proxy") == "Running"
        assert state(" Container stack-api-proxy-1 Recreate\n", "stack", "api-proxy") == "Recreate"
        assert state(" Container stack-other-1 Running\n", "stack", "api-proxy") is None
        assert state("", "stack", "api-proxy") is None

    def test_compose_is_asked_for_plain_progress_whatever_the_operator_set(self, stack, host, tmp_path):
        run_script(stack, host, tmp_path, "--dry-run")

        assert host.envs and all(env.get("COMPOSE_PROGRESS") == "plain" for env in host.envs)

    def test_compose_file_set_in_the_env_file_is_refused(self, stack, host, tmp_path):
        (stack / ".env").write_text(ENV + "COMPOSE_FILE=other.yml\n")
        host.started = host.resolved()

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 2 and "COMPOSE_FILE" in output


class TestTheFilesAreHandledByteForByte:
    """r3-3."""

    @pytest.mark.parametrize("name", ["docker-compose.yml", ".env"])
    def test_a_file_with_windows_line_endings_is_refused_and_left_alone(self, name, stack, host, tmp_path):
        original = (stack / name).read_bytes().replace(b"\n", b"\r\n")
        (stack / name).write_bytes(original)

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 2 and "line endings" in output
        assert (stack / name).read_bytes() == original

    def test_a_settings_file_that_did_not_exist_is_removed_again_when_put_back(self, stack, host, tmp_path):
        compose = LIST_COMPOSE.replace("${PROTECTED_LABEL_IDS}", LABEL)
        (stack / "docker-compose.yml").write_text(compose)
        (stack / ".env").write_text("")
        host.started = host.resolved()
        (stack / ".env").unlink()
        resolved = host.resolved

        def resolved_without_env():
            created = not (stack / ".env").exists()
            if created:
                (stack / ".env").write_text("")
            try:
                return resolved()
            finally:
                if created:
                    (stack / ".env").unlink()

        host.resolved = resolved_without_env
        host.pull_fails = True

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "put back" in output
        assert not (stack / ".env").exists()
        assert (stack / "docker-compose.yml").read_text() == compose

    def test_what_is_put_back_is_the_bytes_that_were_there(self, stack, host, tmp_path):
        odd = ENV.encode() + b"NOTE=caf\xc3\xa9  \n\n\n"
        (stack / ".env").write_bytes(odd)
        host.started = host.resolved()
        host.pull_fails = True

        status, _, _ = run_script(stack, host, tmp_path)

        assert status == 3
        assert (stack / ".env").read_bytes() == odd


class TestAnInterruptionAfterTheYes:
    """r3-2: nothing that happens after the files are edited may leave them
    edited without saying so."""

    def interrupted(self, stack, host, tmp_path):
        printed = []
        try:
            status = enable_relay.main(
                ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
                 "--backup-dir", str(tmp_path / "backups")],
                run=host, ask=lambda prompt: "yes", out=printed.append, sleep=lambda s: None, environ={},
            )
        except KeyboardInterrupt:
            status = "interrupt"
        return status, "\n".join(printed)

    def test_ctrl_c_during_the_pull_puts_the_files_back_and_stays_an_interrupt(self, stack, host, tmp_path):
        before = files(stack)
        host.explode = ("pull", KeyboardInterrupt())

        status, output = self.interrupted(stack, host, tmp_path)

        assert status == "interrupt"
        assert files(stack) == before
        assert "STOPPED" in output and "put back" in output and "KeyboardInterrupt" in output

    def test_a_command_that_cannot_be_run_puts_the_files_back(self, stack, host, tmp_path):
        before = files(stack)
        host.explode = ("pull", OSError("git: not found"))

        status, output = self.interrupted(stack, host, tmp_path)

        assert status == 3
        assert files(stack) == before
        assert "STOPPED" in output and "put back" in output

    def test_a_resolved_configuration_that_is_not_an_object_is_a_stop_that_puts_the_files_back(self, stack, host, tmp_path):
        before = files(stack)
        resolved = host.resolved
        host.resolved = lambda: resolved() if files(stack) == before else ["not", "an", "object"]

        status, output = self.interrupted(stack, host, tmp_path)

        assert status == 3
        assert files(stack) == before
        assert "put back" in output

    @pytest.mark.parametrize("during", ["--build", "logs"])
    def test_ctrl_c_once_the_rebuild_has_started_leaves_the_edits_and_prints_the_undo(
        self, during, stack, host, tmp_path
    ):
        before = files(stack)
        host.explode = (during, KeyboardInterrupt())

        status, output = self.interrupted(stack, host, tmp_path)

        assert status == "interrupt"
        assert files(stack) != before
        assert "STOPPED" in output and "still in the files" in output and "UNDO" in output.split("STOPPED")[-1]


class TestTheStartUpLineIsWhatIsVerified:
    """r3-4: request lines also begin "relay:", and a start-up line is not
    proof the server came up."""

    def test_a_request_line_after_the_start_up_line_does_not_hide_it(self):
        logs = ON_LINE + SERVING + "email-agent: WARNING relay: refused thread 18f0000000900001 for 'tests' (thread_not_labelled)\n"

        assert enable_relay.relay_is_on(logs, LABEL)

    def test_a_returned_line_does_not_hide_it_either(self):
        logs = ON_LINE + SERVING + "email-agent: INFO relay: thread 18f0000000900001: 2 messages returned to 'tests'\n"

        assert enable_relay.relay_is_on(logs, LABEL)

    def test_on_without_the_server_coming_up_is_not_verified(self):
        logs = ON_LINE + "ERROR:    [Errno 98] error while attempting to bind on address ('0.0.0.0', 8081)\n"

        assert not enable_relay.relay_is_on(logs, LABEL)

    def test_the_newest_start_counts(self):
        assert not enable_relay.relay_is_on(ON_LINE + SERVING + OFF_LINE + SERVING, LABEL)
        assert enable_relay.relay_is_on(OFF_LINE + SERVING + ON_LINE + SERVING, LABEL)
        assert not enable_relay.relay_is_on(ON_LINE + SERVING + ON_LINE, LABEL)

    def test_the_line_printed_as_verified_is_the_start_up_line(self, stack, host, tmp_path):
        host.log_override = ON_LINE + SERVING + "email-agent: WARNING relay: refused thread 18f0000000900001 for 'tests' (thread_not_labelled)\n"

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert "Verified, from the service's log: " + ON_LINE.strip() in output


WARNING_LINE = 'time="2026-12-01T09:00:00-05:00" level=warning msg="the attribute `version` is obsolete, it will be ignored"'


class TestComposeWarningsAndWording:
    """r3-6: a warning Compose prints beside its answer, and the wording of
    its dry run on a terminal, are read rather than refused."""

    def test_a_warning_before_the_resolved_configuration(self, stack, host, tmp_path):
        host.config_prefix = WARNING_LINE + "\n"

        status, _, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0

    def test_a_warning_in_the_dry_run(self, stack, host, tmp_path):
        host.extra_dry_run_lines = [WARNING_LINE]

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0 and "obsolete" in output

    @pytest.mark.parametrize(
        "line",
        [
            " ✔ DRY-RUN MODE -  Container stack-email-agent-1  Running   0.0s",
            "DRY-RUN MODE -  Container stack-email-agent-1  Recreate",
            " Container stack-email-agent-1  Recreated  1.25s ",
        ],
    )
    def test_the_terminal_wording_of_a_dry_run_line(self, line):
        assert enable_relay.dry_run_problems(line + "\n", "stack", "email-agent") == []
        assert enable_relay.dry_run_state(line + "\n", "stack", "email-agent") is not None

    @pytest.mark.parametrize(
        "line",
        [
            'time="x" level=error msg="boom"',
            "level=warning something else",
            " Container stack-email-agent-1 Removed",
        ],
    )
    def test_anything_else_is_still_a_line_it_does_not_recognise(self, line):
        assert enable_relay.dry_run_problems(line + "\n", "stack", "email-agent")

    def test_text_that_holds_no_configuration_is_still_refused(self, stack, host, tmp_path):
        host.resolved = lambda: "not a configuration"
        host.started = {}

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 2 and "did not print JSON" in output


class TestWhichCodeIsBuilt:
    """r3-7: --expect-commit is a lower bound, so the run says what it built
    from, does not build local changes, and says when it moved the checkout."""

    def test_a_checkout_with_local_changes_is_refused(self, stack, host, tmp_path):
        host.dirty = True

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 2 and "local changes" in output
        assert host.changing_calls() == []

    def test_the_commit_built_from_is_printed_after_a_pull(self, stack, host, tmp_path):
        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert f"Pulled: the checkout is now at {COMMIT}" in output

    def test_a_stop_after_the_pull_says_the_checkout_moved(self, stack, host, tmp_path):
        before = files(stack)
        host.silent_dry_run = set()
        calls = {"n": 0}
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "--dry-run" in argv and argv[-1] == "email-agent":
                calls["n"] += 1
                if calls["n"] == 2:
                    host.calls.append(list(argv))
                    return 0, ""
            return real(argv, cwd=cwd, env=env)

        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=run, ask=lambda prompt: "yes", out=printed.append, sleep=lambda s: None, environ={},
        )
        output = "\n".join(printed)

        assert status == 3 and files(stack) == before
        assert "put back" in output and "'git pull' was started" in output and "not undone" in output

    def test_a_stop_before_any_pull_does_not_mention_one(self, stack, host, tmp_path):
        host.leak_to = "calendar-agent"

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "pull" not in output.split("STOPPED")[-1]


class TestWhichProxyTheServiceCalls:
    """r3-8: the precondition is checked on a Compose service; the plan says
    which host the email agent actually calls."""

    def test_the_default_proxy_host_is_printed_with_a_warning(self, stack, host, tmp_path):
        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0
        assert "host.docker.internal:8000" in output
        assert "WARNING" in output and "cannot tell" in output

    def test_a_url_on_the_proxy_service_is_printed_without_one(self, stack, host, tmp_path):
        compose = LIST_COMPOSE.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n      - PROXY_URL=http://user:SECRETCANARY-PW@api-proxy:8000\n",
        )
        (stack / "docker-compose.yml").write_text(compose)
        host.started = host.resolved()

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0
        assert "calls the proxy at api-proxy:8000" in output
        assert "cannot tell" not in output and "SECRETCANARY-PW" not in output


class TestTheYesIsTyped:
    """r3-9."""

    def main(self, stack, host, tmp_path, **kwargs):
        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=host, out=printed.append, sleep=lambda s: None, environ={}, **kwargs,
        )
        return status, "\n".join(printed)

    def test_input_that_is_not_a_terminal_is_not_asked_and_changes_nothing(self, stack, host, tmp_path):
        before = files(stack)

        status, output = self.main(
            stack, host, tmp_path, ask=lambda prompt: pytest.fail("asked"), stdin_is_terminal=False
        )

        assert status == 1 and "terminal" in output
        assert files(stack) == before and host.changing_calls() == []

    def test_end_of_input_at_the_question_is_not_a_yes(self, stack, host, tmp_path):
        before = files(stack)

        def ask(prompt):
            raise EOFError

        status, output = self.main(stack, host, tmp_path, ask=ask, stdin_is_terminal=True)

        assert status == 1 and "Not confirmed" in output
        assert files(stack) == before and host.changing_calls() == []

    def test_a_dry_run_needs_no_terminal(self, stack, host, tmp_path):
        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT, "--dry-run"],
            run=host, out=printed.append, sleep=lambda s: None, environ={}, stdin_is_terminal=False,
        )

        assert status == 0


class TestSeveralLinesForOneService:
    """r2n-1: any line that is not Running means the service is not running
    as configured, whatever the order."""

    @pytest.mark.parametrize(
        "lines",
        [
            [" Container stack-api-proxy-1 Recreate", " Container stack-api-proxy-1 Running"],
            [" Container stack-api-proxy-2 Recreate", " Container stack-api-proxy-1 Running"],
            [" Container stack-api-proxy-1 Running", " Container stack-api-proxy-2 Recreate"],
        ],
    )
    def test_one_line_that_is_not_running_decides(self, lines):
        assert enable_relay.dry_run_state("\n".join(lines) + "\n", "stack", "api-proxy") == "Recreate"

    def test_all_running_is_running(self):
        lines = " Container stack-api-proxy-1 Running\n Container stack-api-proxy-2 Running\n"

        assert enable_relay.dry_run_state(lines, "stack", "api-proxy") == "Running"

    def test_a_running_line_after_a_recreate_does_not_pass_the_proxy_check(self, stack, host, tmp_path):
        host.started["services"]["api-proxy"]["environment"]["PROTECTED_LABEL_IDS"] = ""
        real = host.__call__

        def run(argv, cwd=None, env=None):
            status, output = real(argv, cwd=cwd, env=env)
            if "--dry-run" in argv and argv[-1] == "api-proxy":
                output += " Container stack-api-proxy-1 Running\n"
            return status, output

        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups"), "--dry-run"],
            run=run, out=printed.append, sleep=lambda s: None, environ={},
        )

        assert status == 2 and "not running" in "\n".join(printed)


class TestLogLinesARequestCanWrite:
    """r2n-2: the auth log line repeats the request path, so a request with
    no token can write "relay: on", "Uvicorn running on" or "refusing to
    start" into the middle of a line. Only the service's own lines count."""

    FORGED_ON = (
        "email-agent: WARNING auth: refused GET /x relay: on: the text of a thread that carries "
        f"label id {LABEL} is returned to a caller with a valid token from 127.0.0.1 (no token)\n"
    )
    FORGED_SERVING = "email-agent: WARNING auth: refused GET /INFO: Uvicorn running on x from 127.0.0.1 (no token)\n"
    FORGED_REFUSING = "email-agent: WARNING auth: refused GET /email-agent: ERROR refusing to start from 127.0.0.1 (no token)\n"

    def test_a_forged_on_line_does_not_verify(self):
        logs = OFF_LINE + SERVING + self.FORGED_ON + self.FORGED_SERVING

        assert not enable_relay.relay_is_on(logs, LABEL)

    def test_a_forged_server_line_does_not_stand_in_for_the_real_one(self):
        assert not enable_relay.relay_is_on(ON_LINE + self.FORGED_SERVING, LABEL)

    def test_a_forged_refusal_does_not_stop_a_good_run(self, stack, host, tmp_path):
        host.log_override = ON_LINE + SERVING + self.FORGED_REFUSING

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0 and "refusing to start" not in output

    def test_the_real_lines_are_what_the_service_writes(self):
        import email_server

        source = Path(email_server.__file__).read_text()
        assert 'print(f"email-agent: ERROR refusing to start: ' in source
        assert enable_relay.refusing_to_start("email-agent: ERROR refusing to start: EMAIL_AGENT_API_KEYS: x\n")
        assert enable_relay.relay_is_on(ON_LINE + SERVING, LABEL)


class TestWhenPuttingBackFails:
    """r2n-3: the stop is announced before the files are written back, and a
    failure to write them back says where the originals are."""

    @pytest.mark.parametrize("failure", [KeyboardInterrupt(), OSError(28, "No space left on device")])
    def test_it_says_the_files_may_still_be_edited_and_names_the_backup(
        self, failure, stack, host, tmp_path, monkeypatch
    ):
        host.pull_fails = True
        real, writes = enable_relay.write_exact, []

        def write(path, text):
            writes.append(path)
            if len(writes) == 3:  # the first write of the put-back
                raise failure
            real(path, text)

        monkeypatch.setattr(enable_relay, "write_exact", write)
        printed = []
        try:
            status = enable_relay.main(
                ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
                 "--backup-dir", str(tmp_path / "backups")],
                run=host, ask=lambda prompt: "yes", out=printed.append, sleep=lambda s: None, environ={},
            )
        except KeyboardInterrupt:
            status = "interrupt"
        output = "\n".join(printed)

        assert status == ("interrupt" if isinstance(failure, KeyboardInterrupt) else 3)
        assert "STOPPED" in output
        after_stop = output.split("STOPPED", 1)[1]
        assert "could not be put back" in after_stop and str(tmp_path / "backups") in after_stop
        assert "UNDO" in after_stop


class TestATerminatingSignalAfterTheYes:
    """r2n-4: a dropped session (SIGHUP) or a kill (SIGTERM) is handled like
    any other interruption, and the handlers are put back afterwards."""

    @pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
    def test_during_the_pull_the_files_are_put_back(self, signum, stack, host, tmp_path):
        before = files(stack)
        handler_before = signal.getsignal(signum)
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                os.kill(os.getpid(), signum)
            return real(argv, cwd=cwd, env=env)

        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=run, ask=lambda prompt: "yes", out=printed.append, sleep=lambda s: None, environ={},
        )
        output = "\n".join(printed)

        assert status == 3
        assert files(stack) == before
        assert "STOPPED" in output and "put back" in output and signal.Signals(signum).name in output
        assert signal.getsignal(signum) is handler_before
        assert not [argv for argv in host.changing_calls() if argv[:3] == ["docker", "compose", "up"]]


class TestAnInterruptedPull:
    """r2n-9."""

    def test_the_stop_says_a_pull_was_started(self, stack, host, tmp_path):
        host.explode = ("pull", OSError("interrupted"))

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3
        assert "'git pull' was started" in output.split("STOPPED")[-1]



class TestAProxyUrlThatDoesNotParse:
    """r2n-7: it is a warning without the value, not a traceback, and no part
    of a password is printed."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://api-proxy:port",
            "http://user:SECRETCANARY?x@api-proxy:8000",
            "http://user:900123/x@api-proxy:8000",
            "http://user:9001/SECRETCANARY@api-proxy:8000",  # F1-6(b): parses, with the host taken from the credentials
            "http://[api-proxy:8000",
        ],
    )
    def test_the_plan_still_prints_and_repeats_nothing_from_the_url(self, url, stack, host, tmp_path):
        compose = LIST_COMPOSE.replace(
            "      - EMAIL_AGENT_AUTH=${EMAIL_AGENT_AUTH}\n",
            f"      - EMAIL_AGENT_AUTH=${{EMAIL_AGENT_AUTH}}\n      - PROXY_URL={url}\n",
        )
        (stack / "docker-compose.yml").write_text(compose)
        host.started = host.resolved()

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert status == 0
        assert "PROXY_URL could not be read" in output
        assert "SECRETCANARY" not in output and "900123" not in output and "user:9001" not in output


class TestTheTerminalCheckAsItRunsInProduction:
    """r2n-10: the other tests pass stdin_is_terminal or their own ask, so
    none of them runs the check main() makes by default."""

    def test_piped_input_with_the_default_question_is_not_accepted(self, stack, host, tmp_path, monkeypatch):
        before = files(stack)
        monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
        printed = []

        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=host, out=printed.append, sleep=lambda s: None, environ={},
        )

        assert status == 1 and "terminal" in "\n".join(printed)
        assert files(stack) == before and host.changing_calls() == []


def apply(stack, tmp_path, run, out):
    """main() after a typed yes, with the given runner and output."""
    return enable_relay.main(
        ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
         "--backup-dir", str(tmp_path / "backups")],
        run=run, ask=lambda prompt: "yes", out=out, sleep=lambda s: None, environ={},
    )


class TestWhenTheOutputIsGone:
    """F1-1/F3-1: a dropped session takes the terminal with it, so every
    message after the yes can fail. The put-back does not depend on them."""

    @staticmethod
    def dead_after_the_backup(printed):
        def out(text):
            if any(line.startswith("Backed up") for line in printed):
                raise OSError(5, "Input/output error")
            printed.append(text)

        return out

    def test_a_failed_check_still_puts_the_files_back(self, stack, host, tmp_path):
        before = files(stack)
        host.pull_fails = True

        status = apply(stack, tmp_path, host, self.dead_after_the_backup([]))

        assert status == 3
        assert files(stack) == before

    def test_a_hangup_still_puts_the_files_back(self, stack, host, tmp_path):
        before = files(stack)
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                os.kill(os.getpid(), signal.SIGHUP)
            return real(argv, cwd=cwd, env=env)

        status = apply(stack, tmp_path, run, self.dead_after_the_backup([]))

        assert status == 3
        assert files(stack) == before

    def test_a_broken_pipe_is_tolerated_the_same_way(self, stack, host, tmp_path):
        before = files(stack)
        host.pull_fails = True
        printed = []

        def out(text):
            if any(line.startswith("Backed up") for line in printed):
                raise BrokenPipeError(32, "Broken pipe")
            printed.append(text)

        assert apply(stack, tmp_path, host, out) == 3
        assert files(stack) == before


class TestASecondSignalWhileStopping:
    """F1-2/F3-2: once the script is stopping, a further SIGINT, SIGHUP or
    SIGTERM does not interrupt the put-back."""

    BOTH = (signal.SIGHUP, signal.SIGTERM)

    def test_two_signals_arriving_together_still_put_the_files_back(self, stack, host, tmp_path):
        before = files(stack)
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                signal.pthread_sigmask(signal.SIG_BLOCK, self.BOTH)
                for signum in self.BOTH:
                    os.kill(os.getpid(), signum)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, self.BOTH)
            return real(argv, cwd=cwd, env=env)

        printed = []
        status = apply(stack, tmp_path, run, printed.append)

        assert status == 3
        assert files(stack) == before
        assert "put back as they were" in "\n".join(printed)

    @pytest.mark.parametrize("second", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
    def test_a_signal_during_the_put_back_does_not_cut_it_short(self, second, stack, host, tmp_path, monkeypatch):
        before = files(stack)
        host.pull_fails = True
        real, writes = enable_relay.write_exact, []

        def write(path, text):
            writes.append(path)
            if len(writes) == 3:  # the first write of the put-back
                os.kill(os.getpid(), second)
            real(path, text)

        monkeypatch.setattr(enable_relay, "write_exact", write)
        printed = []
        status = apply(stack, tmp_path, host, printed.append)

        assert status == 3
        assert files(stack) == before
        assert "put back as they were" in "\n".join(printed)

    def test_a_signal_after_a_hangup_does_not_cut_the_put_back_short(self, stack, host, tmp_path, monkeypatch):
        before = files(stack)
        real_run, real_write, writes = host.__call__, enable_relay.write_exact, []

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                os.kill(os.getpid(), signal.SIGHUP)
            return real_run(argv, cwd=cwd, env=env)

        def write(path, text):
            writes.append(path)
            if len(writes) == 3:
                os.kill(os.getpid(), signal.SIGHUP)
            real_write(path, text)

        monkeypatch.setattr(enable_relay, "write_exact", write)

        assert apply(stack, tmp_path, run, [].append) == 3
        assert files(stack) == before

    def test_ctrl_c_is_still_a_keyboard_interrupt_and_the_handlers_are_put_back(self, stack, host, tmp_path):
        before = files(stack)
        handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, *self.BOTH)}
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                os.kill(os.getpid(), signal.SIGINT)
            return real(argv, cwd=cwd, env=env)

        with pytest.raises(KeyboardInterrupt):
            apply(stack, tmp_path, run, [].append)

        assert files(stack) == before
        assert {signum: signal.getsignal(signum) for signum in handlers} == handlers


class TestAStopBeforeAnyFileWasEdited:
    """F1-5/F3-4: the put-back writes only what this run changed, and does
    not say files were put back when none was edited."""

    @staticmethod
    def recorded_writes(monkeypatch):
        real, writes = enable_relay.write_exact, []

        def write(path, text):
            writes.append(Path(path).name)
            real(path, text)

        monkeypatch.setattr(enable_relay, "write_exact", write)
        return writes

    def test_a_second_run_that_stops_writes_nothing_and_says_the_setting_is_still_there(
        self, stack, host, tmp_path, monkeypatch
    ):
        assert run_script(stack, host, tmp_path)[0] == 0
        in_place = files(stack)
        host.head_contains_commit, host.pull_fails = False, True
        writes = self.recorded_writes(monkeypatch)

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and writes == []
        assert files(stack) == in_place
        after_stop = output.split("STOPPED", 1)[1]
        assert "put back" not in after_stop
        assert "No file was edited by this run" in after_stop and "still in both files" in after_stop

    def test_a_backup_that_fails_leaves_both_files_untouched(self, stack, host, tmp_path, monkeypatch):
        before = files(stack)
        writes = self.recorded_writes(monkeypatch)

        def no_space(*args, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(enable_relay.shutil, "copy2", no_space)

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and writes == []
        assert files(stack) == before
        after_stop = output.split("STOPPED", 1)[1]
        assert "No file was edited by this run" in after_stop
        assert "put back" not in after_stop and str(tmp_path / "backups") not in after_stop

    def test_only_a_file_that_differs_is_written_back(self, stack, host, tmp_path, monkeypatch):
        (stack / ".env").write_text(ENV + f"{NAME}={LABEL}\n")
        host.started = host.resolved()
        host.pull_fails = True
        writes = self.recorded_writes(monkeypatch)

        status, _, _ = run_script(stack, host, tmp_path)

        assert status == 3
        # the two edits (.env unchanged in content), then only the compose file is put back
        assert writes == [".env", "docker-compose.yml", "docker-compose.yml"]


class TestItRunsOnPython310:
    """F3-3: the script runs on the host's python3; `datetime.UTC` is 3.11."""

    def test_the_apply_does_not_need_datetime_utc(self, stack, host, tmp_path, monkeypatch):
        monkeypatch.delattr("datetime.UTC", raising=False)

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0, output


class TestAColouredLog:
    """F3-5: with a terminal attached (tty: true) uvicorn colours its lines;
    the verification reads them all the same."""

    @staticmethod
    def uvicorn_line(use_colors):
        import logging

        from uvicorn.logging import DefaultFormatter

        record = logging.LogRecord(
            "uvicorn.error", logging.INFO, "", 0,
            "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", ("http", "0.0.0.0", 8081), None,
        )
        record.color_message = "Uvicorn running on \x1b[1m%s://%s:%d\x1b[0m (Press CTRL+C to quit)"
        return DefaultFormatter("%(levelprefix)s %(message)s", use_colors=use_colors).format(record) + "\n"

    @pytest.mark.parametrize("use_colors", [False, True])
    def test_uvicorns_own_serving_line_is_recognised(self, use_colors):
        line = self.uvicorn_line(use_colors)
        assert ("\x1b[" in line) is use_colors

        assert enable_relay.relay_is_on(ON_LINE + line, LABEL)

    def test_a_coloured_line_of_the_services_own_is_read_too(self):
        coloured = "\x1b[32m" + ON_LINE.rstrip("\n") + "\x1b[0m\n"

        assert enable_relay.relay_is_on(coloured + SERVING, LABEL)
        assert enable_relay.refusing_to_start("\x1b[31memail-agent: ERROR refusing to start\x1b[0m: no tokens\n")

    def test_the_services_line_is_what_its_log_handler_writes(self):
        import auth

        assert ON_LINE.startswith(auth.StderrLogging.FORMAT.split("%(")[0])


class TestThePlanNamesTheBackup:
    """F3-6: the copy of .env the apply keeps is part of what is approved."""

    def test_the_dry_run_says_where_the_copies_go_and_that_they_hold_the_env_file(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        plan = output.split("PLAN", 1)[1]
        assert str(tmp_path / "backups") in plan and ".env" in plan.split(str(tmp_path / "backups"), 1)[1].splitlines()[0]
        assert not (tmp_path / "backups").exists()

    def test_a_finished_run_lists_the_copies_as_left_to_do(self, stack, host, tmp_path):
        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 0
        assert str(tmp_path / "backups") in output.split("Left to do by hand", 1)[1]


class TestWhatTheSignalHandlingLeavesAlone:
    """F1-7: a hangup the operator chose to ignore (nohup) stays ignored, and
    a stop during the rebuild says the container's state is not known."""

    def test_an_ignored_hangup_does_not_stop_the_run(self, stack, host, tmp_path):
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        real = host.__call__

        def run(argv, cwd=None, env=None):
            if "pull" in argv:
                os.kill(os.getpid(), signal.SIGHUP)
            return real(argv, cwd=cwd, env=env)

        try:
            status = apply(stack, tmp_path, run, [].append)
            after = signal.getsignal(signal.SIGHUP)
        finally:
            signal.signal(signal.SIGHUP, previous)

        assert status == 0
        assert after is signal.SIG_IGN

    def test_a_stop_during_the_rebuild_says_the_container_may_be_half_done(self, stack, host, tmp_path):
        host.explode = ("--build", OSError("interrupted"))

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3
        after_stop = output.split("STOPPED", 1)[1]
        assert "may be stopped or half recreated" in after_stop and "docker compose ps" in after_stop

    @pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
    def test_the_handlers_are_the_ones_from_before_the_run(self, signum, stack, host, tmp_path):
        # F1-6(a): from a known handler, so an earlier test cannot hide a leak.
        previous = signal.signal(signum, signal.SIG_DFL)
        try:
            assert apply(stack, tmp_path, host, [].append) == 0
            after = signal.getsignal(signum)
        finally:
            signal.signal(signum, previous)

        assert after is signal.SIG_DFL


class TestDecisionsTheFakeCouldNotReachBefore:
    """F3-8, F3-7, F1-6(c): each of these checks could be removed with the
    suite green. The script was right; nothing held it there."""

    def test_a_value_that_does_not_reach_the_service_as_written_stops_and_puts_back(self, stack, host, tmp_path):
        before = files(stack)
        host.value_reaching_service = "Label_900009"  # as a shell variable overriding .env would

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "does not reach 'email-agent' with the value written" in output
        assert files(stack) == before
        assert not [argv for argv in host.changing_calls() if "up" in argv]

    def test_another_change_under_the_same_service_stops_and_puts_back(self, stack, host, tmp_path):
        before = files(stack)
        host.extra_service_environment = {"SOMETHING_ELSE": "x"}

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "changed somewhere else too: services/email-agent/environment/SOMETHING_ELSE" in output
        assert files(stack) == before

    def test_a_failing_dry_run_after_the_edit_stops_and_puts_back(self, stack, host, tmp_path):
        before = files(stack)
        host.dry_run_statuses["email-agent"] = [0, 1]  # the plan's, then the one after the edit

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "Compose's dry run failed" in output
        assert files(stack) == before
        assert not [argv for argv in host.changing_calls() if "up" in argv]

    @pytest.mark.parametrize("service", ["api-proxy", "email-agent"])
    def test_a_failing_dry_run_in_the_plan_is_a_problem(self, service, stack, host, tmp_path):
        host.dry_run_statuses[service] = [1]

        status, output, asked = run_script(stack, host, tmp_path)

        assert status == 2 and "PROBLEM" in output and asked == []

    def test_a_proxy_dry_run_that_would_touch_another_container_is_a_problem(self, stack, host, tmp_path):
        host.proxy_dry_run_lines = [" Container stack-calendar-agent-1 Recreate"]

        status, output, asked = run_script(stack, host, tmp_path)

        assert status == 2 and "did not say the container is running as configured" in output and asked == []

    def test_a_config_command_that_fails_is_a_problem_even_when_it_prints_json(self, stack, host, tmp_path):
        host.config_status = 1

        status, output, asked = run_script(stack, host, tmp_path)

        assert status == 2 and "PROBLEM" in output and asked == []

    def test_a_failed_rebuild_is_never_done(self, stack, host, tmp_path):
        assert run_script(stack, host, tmp_path)[0] == 0  # the log now says the relay is on
        host.up_status = 1

        status, output, _ = run_script(stack, host, tmp_path)

        assert status == 3 and "the rebuild of 'email-agent' failed" in output
        assert "DONE" not in output and "UNDO" in output.split("STOPPED", 1)[1]

    def test_a_failed_pull_shows_what_git_said(self, stack, host, tmp_path):
        host.pull_fails = True

        _, output, _ = run_script(stack, host, tmp_path)

        assert "fatal: Not possible to fast-forward" in output

    def test_the_undo_is_printed_exactly(self, stack, host, tmp_path):
        _, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        undo = output[output.index("UNDO"):].splitlines()[:5]
        assert undo == [
            "UNDO (about a minute; the route then refuses every request again):",
            f"  1. In {stack / '.env'}, change the line to: {NAME}=",
            f"  2. cd {stack} && docker compose up -d --no-deps email-agent",
            "  3. docker compose logs email-agent | grep 'relay:'   (expect: relay: off)",
            "  The compose entry can stay: with an empty value the relay is off.",
        ]

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            (f"Label_900002, {LABEL}", True),  # trimmed, as the proxy's own parser trims (api-proxy #27)
            (f"Label_900002 ,\t{LABEL} ", True),
            (f'"{LABEL}"', False),
            (f"Label_900002;{LABEL}", False),
            (f"[{LABEL}]", False),
            (f"{LABEL}0", False),
        ],
    )
    def test_how_the_protected_list_is_read(self, value, accepted, stack, host, tmp_path):
        (stack / ".env").write_text(ENV.replace(f"PROTECTED_LABEL_IDS={LABEL}", f"PROTECTED_LABEL_IDS={value}"))
        host.started = host.resolved()

        status, output, _ = run_script(stack, host, tmp_path, "--dry-run")

        assert (status == 0) is accepted
        assert ("does not protect this label" in output) is not accepted

    def test_a_request_line_that_mentions_relay_off_is_not_a_start_up_line(self):
        forged = "email-agent: WARNING auth: refused GET /x email-agent: INFO relay: off from 127.0.0.1 (no token)\n"

        assert enable_relay.relay_is_on(ON_LINE + SERVING + forged, LABEL)
        assert enable_relay.startup_line(ON_LINE + SERVING + forged) == ON_LINE.rstrip("\n")

    def test_a_longer_label_id_is_not_this_label_even_when_the_server_came_up(self):
        longer = ON_LINE.replace(LABEL, LABEL + "0")

        assert not enable_relay.relay_is_on(longer + SERVING, LABEL)
        assert enable_relay.relay_is_on(longer + SERVING, LABEL + "0")

    def test_a_missing_env_file_that_appears_before_the_yes_is_a_changed_file(self, stack, host, tmp_path):
        compose = LIST_COMPOSE.replace("PROTECTED_LABEL_IDS=${PROTECTED_LABEL_IDS}", f"PROTECTED_LABEL_IDS={LABEL}")
        (stack / "docker-compose.yml").write_text(compose)
        (stack / ".env").write_text("")
        host.started = host.resolved()
        (stack / ".env").unlink()
        host.resolved = lambda resolved=host.started: json.loads(json.dumps(resolved))

        def ask(prompt):
            (stack / ".env").write_text("")
            return "yes"

        printed = []
        status = enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups")],
            run=host, ask=ask, out=printed.append, sleep=lambda s: None, environ={},
        )

        assert status == 3 and "a file changed since the plan was made" in "\n".join(printed)
        assert (stack / ".env").read_text() == ""


class TestTheDryRunLeavesTheCheckoutAlone:
    """Fable verifier: `git status` refreshes .git/index unless told not to."""

    def test_every_git_command_is_run_without_optional_locks(self, stack, host, tmp_path):
        seen = []

        def run(argv, cwd=None, env=None):
            if argv[0] == "git":
                seen.append((env or {}).get("GIT_OPTIONAL_LOCKS"))
            return host(argv, cwd=cwd, env=env)

        enable_relay.main(
            ["--stack-dir", str(stack), "--label-id", LABEL, "--expect-commit", COMMIT,
             "--backup-dir", str(tmp_path / "backups"), "--dry-run"],
            run=run, out=[].append, sleep=lambda s: None, environ={},
        )

        assert seen and set(seen) == {"0"}
