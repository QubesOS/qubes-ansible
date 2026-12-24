import inspect

import pytest
import shutil
import subprocess
import yaml

from configparser import ConfigParser
from pathlib import Path
from typing import List, Optional

from ansible.executor.task_queue_manager import TaskQueueManager
from ansible.module_utils.common.collections import ImmutableDict
from ansible.inventory.manager import InventoryManager
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.vault import VaultLib, VaultSecret
from ansible.playbook.play import Play
from ansible.plugins.callback import CallbackBase
from ansible.plugins.loader import strategy_loader
from ansible.vars.manager import VariableManager
from ansible import context
from ansible.plugins.strategy.linear import (
    StrategyModule as LinearStrategyModule,
)
from ansible_collections.qubesos.security.plugins.strategy import qubes_proxy
from ansible_collections.qubesos.security.plugins.strategy.qubes_proxy import (
    QubesPlayExecutor,
)

from unittest.mock import Mock

PLUGIN_PATH = Path(__file__).parent.parent / "plugins" / "modules"


class ResultsCollectorJSONCallback(CallbackBase):
    """A sample callback plugin used for performing an action as results come in.

    If you want to collect all results into a single object for processing at
    the end of the execution, look into utilizing the ``json`` callback plugin
    or writing your own custom callback plugin.
    """

    def __init__(self, *args, **kwargs):
        super(ResultsCollectorJSONCallback, self).__init__(*args, **kwargs)
        self.host_ok = {}
        self.host_unreachable = {}
        self.host_failed = {}

    def v2_runner_on_unreachable(self, result):
        host = result._host
        self.host_unreachable[host.get_name()] = result

    def v2_runner_on_ok(self, result, *args, **kwargs):
        host = result._host
        self.host_ok[host.get_name()] = result

    def v2_runner_on_failed(self, result, *args, **kwargs):
        host = result._host
        self.host_failed[host.get_name()] = result


def create_task_queue_manager(
    inventory, variable_manager, loader, results_callback
):
    """Create a TaskQueueManager compatible with supported Ansible versions."""
    common_args = {
        "inventory": inventory,
        "variable_manager": variable_manager,
        "loader": loader,
        "passwords": {},
    }
    if (
        "stdout_callback_name"
        not in inspect.signature(TaskQueueManager).parameters
    ):
        return TaskQueueManager(**common_args, stdout_callback=results_callback)

    # Ansible Core 2.20 accepts a callback name only. Preloading the test
    # callback also prevents the default callback from being loaded.
    results_callback._init_callback_methods()
    tqm = TaskQueueManager(**common_args, stdout_callback_name="default")
    tqm._callback_plugins.append(results_callback)
    return tqm


@pytest.fixture
def ansible_mock(monkeypatch):
    class AnsibleMock:
        def __init__(self, hosts, forks=10):
            self.hosts = []
            self.loader = DataLoader()
            context.CLIARGS = ImmutableDict(
                connection="smart",
                module_path=["/usr/share/ansible"],
                forks=forks,
                become=None,
                become_method=None,
                become_user=None,
                check=False,
                diff=False,
            )
            self.sources = ",".join(hosts)
            if len(hosts) == 1:
                self.sources += ","
            self.results_callback = ResultsCollectorJSONCallback()

            self.inventory = InventoryManager(
                loader=self.loader, sources=self.sources
            )
            self.variable_manager = VariableManager(
                loader=self.loader, inventory=self.inventory
            )
            self.tqm = create_task_queue_manager(
                self.inventory,
                self.variable_manager,
                self.loader,
                self.results_callback,
            )

            # Older Ansible releases require this for strategy_loader. Newer
            # releases initialize it as a mutable list for worker processes.
            if (
                "stdout_callback_name"
                not in inspect.signature(TaskQueueManager).parameters
            ):
                self.tqm._workers = None

            # Mock proxy_run of qubes_proxy strategy
            self.proxy_runs = {}

            def fake_proxy_run(iterator, *_):
                for host in iterator._play.hosts:
                    self.proxy_runs.setdefault(str(host), 0)
                    self.proxy_runs[str(host)] += 1
                return 0

            strategy = strategy_loader.get("qubes_proxy", tqm=self.tqm)
            assert strategy is not None
            strategy.proxy_run = fake_proxy_run
            monkeypatch.setattr(
                strategy_loader, "get", Mock(return_value=strategy)
            )

            # Mock run method of linear strategy (Ansible default strategy)
            self.linear_runs = {}

            def fake_linear_run(_, iterator, *__):
                for host in iterator._play.hosts:
                    self.linear_runs.setdefault(str(host), 0)
                    self.linear_runs[str(host)] += 1
                return 0

            LinearStrategyModule.run = fake_linear_run

        def run(self, play_source: dict):
            play = Play().load(
                play_source,
                variable_manager=self.variable_manager,
                loader=self.loader,
            )
            self.tqm.run(play)

    return AnsibleMock


@pytest.fixture
def run_playbook(tmp_path):

    def _run(
        playbook: dict,
        inventory_format: str = "ini",
        ansible_config: str = "ansible_proxy_strategy",
        inventory: Optional[dict] = None,
        host_vars: Optional[dict] = None,
        group_vars: Optional[dict] = None,
        extra_args: Optional[List[str]] = None,
    ):

        cmd = [
            "ansible-playbook",
            "-M",
            str(PLUGIN_PATH),
        ]

        shutil.copy(
            Path(__file__).parent.parent / f"{ansible_config}.cfg",
            tmp_path / "ansible.cfg",
        )

        if inventory:
            if inventory_format == "ini":
                inventory_path = tmp_path / "inventory"

                inventory_content = ConfigParser(allow_no_value=True)
                for section, section_content in inventory.items():
                    inventory_content.add_section(section)
                    for entry in section_content:
                        inventory_content.set(section, *entry)
                cmd += ["-i", inventory_path]

                with open(inventory_path, "w") as inventory_file:
                    inventory_content.write(
                        inventory_file, space_around_delimiters=False
                    )
            elif inventory_format == "yaml":
                inventory_path = tmp_path / "inventory.yaml"
                with open(inventory_path, "w") as inventory_file:
                    yaml.safe_dump(inventory, inventory_file)
                cmd += ["-i", inventory_path]
        else:
            cmd += ["-i", "localhost"]

        playbook_file = tmp_path / "playbook.yaml"
        playbook_file.write_text(yaml.safe_dump(playbook))

        def _write_inventory_vars(inventory_vars, dir_name):
            if inventory_vars:
                vars_dir = tmp_path / dir_name
                vars_dir.mkdir()

                for file_name, content in inventory_vars.items():
                    (vars_dir / f"{file_name}.yaml").write_text(
                        yaml.safe_dump(content)
                    )

        _write_inventory_vars(host_vars, "host_vars")
        _write_inventory_vars(group_vars, "group_vars")

        if extra_args:
            cmd += extra_args
        cmd += [playbook_file]

        result = subprocess.run(
            cmd,
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        return result

    return _run


def test_proxy_with_simple_local_playbook(run_playbook):
    playbook = [{"hosts": "localhost", "tasks": [{"debug": {"msg": "foo"}}]}]
    result = run_playbook(playbook)
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_with_simple_local_playbook_dom0(run_playbook):
    playbook = [{"hosts": "dom0", "tasks": [{"debug": {"msg": "foo"}}]}]
    result = run_playbook(
        playbook,
        inventory={
            "local": [
                [
                    "dom0",
                ]
            ],
            "local:vars": [["ansible_connection", "local"]],
        },
    )
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_with_target_appvm(run_playbook, vm):
    playbook = [{"hosts": vm.name, "tasks": [{"debug": {"msg": "foo"}}]}]

    inventory = {"appvms": [[vm.name]]}

    result = run_playbook(playbook, inventory=inventory)
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_with_variables(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "tasks": [
                {
                    "fail": {"msg": "undefined var {{ item }}"},
                    "when": "lookup('vars', item) is undefined",
                    "loop": [
                        "host_var_1",
                        "host_var_2",
                        "appvm_var",
                        "my_group_var",
                    ],
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
        "appvms:vars": [["appvm_var", "foo"]],
        "my_group": [[vm.name]],
        "my_group:vars": [["my_group_var", "foo"]],
        "all": [
            [f"{vm.name} host_var_1", "foo"],
            [f"{vm.name} host_var_2", "bar"],
        ],
    }

    result = run_playbook(playbook, inventory=inventory)
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_with_dynamic_inventory(run_playbook, vm):
    playbook = [
        {
            "hosts": "localhost",
            "tasks": [{"add_host": {"name": vm.name, "group": "my_group"}}],
        },
        {
            "hosts": vm.name,
            "tasks": [
                {
                    "fail": {"msg": "undefined var {{ item }}"},
                    "when": "lookup('vars', item) is undefined",
                    "loop": [
                        "my_group_var",
                    ],
                }
            ],
        },
    ]

    inventory = {
        "appvms": [[vm.name]],
        "appvms:vars": [["appvm_var", "foo"]],
        "my_group": [],
        "my_group:vars": [["my_group_var", "foo"]],
        "all": [
            [f"{vm.name} host_var_1", "foo"],
            [f"{vm.name} host_var_2", "bar"],
        ],
    }

    result = run_playbook(playbook, inventory=inventory)
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_routing(ansible_mock):
    hosts = ["work", "work2", "localhost", "work3"]
    play = {
        "name": "Simple Play",
        "hosts": hosts,
        "gather_facts": "no",
        "strategy": "qubes_proxy",
        "tasks": [
            {
                "action": {
                    "module": "command",
                    "args": {"cmd": "/usr/bin/uptime"},
                }
            }
        ],
    }

    ansible = ansible_mock(hosts)
    ansible.run(play)

    assert ansible.proxy_runs == {"work": 1, "work2": 1, "work3": 1}
    assert ansible.linear_runs == {"localhost": 1}


def test_proxy_with_mixed_variables_sources(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "tasks": [
                {
                    "fail": {"msg": "undefined var {{ item }}"},
                    "when": "lookup('vars', item) is undefined",
                    "loop": [
                        "var_1",
                        "var_2",
                        "var_3",
                        "var_4",
                        "var_5",
                        "extra_var",
                    ],
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
        "appvms:vars": [["var_1", "foo"]],
        "all": [
            [f"{vm.name} var_2", "foo"],
        ],
    }

    host_vars = {
        vm.name: {"var_3": "foo"},
    }

    group_vars = {
        "appvms": {"var_4": "foo"},
        "all": {"var_5": "foo"},
    }

    result = run_playbook(
        playbook,
        inventory=inventory,
        host_vars=host_vars,
        group_vars=group_vars,
        extra_args=["-e", "extra_var=foo"],
    )

    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_yaml_inventory(run_playbook, vm):
    playbook = [
        {
            "hosts": "appvms",
            "tasks": [
                {
                    "fail": {"msg": "undefined var {{ item }}"},
                    "when": "lookup('vars', item) is undefined",
                    "loop": [
                        "host_var",
                        "group_var",
                    ],
                }
            ],
        }
    ]

    inventory = {
        "appvms": {
            "hosts": {vm.name: {"host_var": "foo"}},
            "vars": {"group_var": "foo"},
        }
    }

    result = run_playbook(
        playbook, inventory=inventory, inventory_format="yaml"
    )

    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_proxy_with_dict_in_variable(run_playbook, vm):
    playbook = [
        {
            "hosts": "appvms",
            "tasks": [
                {
                    "assert": {
                        "that": "my_dict['my_item']['my_subitem'] == 'foo'"
                    },
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    group_vars = {"appvms": {"my_dict": {"my_item": {"my_subitem": "foo"}}}}

    result = run_playbook(playbook, inventory=inventory, group_vars=group_vars)

    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


def test_guard_callback_blocking_execution(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "strategy": "linear",
            "connection": "qubes",
            "tasks": [
                {
                    "command": {"args": "whoami"},
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    result = run_playbook(playbook, inventory=inventory)

    assert result.returncode == 1, result.stderr
    assert "ERROR" in result.stderr
    assert (
        "is considered insecure and may lead to dom0 compromise."
        in result.stderr
    )


def test_guard_callback_warning(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "strategy": "linear",
            "connection": "qubes",
            "tasks": [
                {
                    "command": "whoami",
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    result = run_playbook(
        playbook, inventory=inventory, ansible_config="ansible_guard_off"
    )

    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert (
        "is considered insecure and may lead to dom0 compromise."
        in result.stderr
    )


def test_guard_callback_quiet(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "strategy": "linear",
            "connection": "qubes",
            "tasks": [
                {
                    "command": "whoami",
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    result = run_playbook(
        playbook, inventory=inventory, ansible_config="ansible_guard_quiet"
    )

    assert result.returncode == 0, result.stderr
    assert (
        "is considered insecure and may lead to dom0 compromise."
        not in result.stderr
    )


def test_guard_callback_connection_setting_in_hostvars(run_playbook, vm):
    playbook = [
        {
            "hosts": vm.name,
            "strategy": "linear",
            "connection": "ssh",
            "tasks": [
                {
                    "command": "whoami",
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    host_vars = {vm.name: {"ansible_connection": "qubes"}}

    result = run_playbook(
        playbook,
        inventory=inventory,
        host_vars=host_vars,
    )

    assert result.returncode == 1, result.stderr
    assert (
        "is considered insecure and may lead to dom0 compromise."
        in result.stderr
    )


def test_proxy_routing_dom0_host(ansible_mock):
    hosts = ["localhost", "dom0", "work1", "work2"]
    play = {
        "name": "Simple Play",
        "hosts": hosts,
        "gather_facts": "no",
        "strategy": "qubes_proxy",
        "tasks": [
            {
                "action": {
                    "module": "command",
                    "args": {"cmd": "/usr/bin/uptime"},
                }
            }
        ],
    }
    ansible = ansible_mock(hosts)
    ansible.run(play)
    assert ansible.proxy_runs == {"work1": 1, "work2": 1}
    assert ansible.linear_runs == {"localhost": 1, "dom0": 1}


def test_executor_loader_comes_from_variable_manager(monkeypatch, vm):
    """QubesPlayExecutor.loader must be taken from variable_manager._loader.

    play_context never carries a loader; if __init__ falls back to a fresh
    DataLoader() it silently discards vault secrets.
    """
    hosts = [vm.name]

    loader = DataLoader()
    # fill loader will vault secrets to ensure it isn't dropped when
    # forking
    loader.set_vault_secrets(["abc"])
    context.CLIARGS = ImmutableDict(
        connection="smart",
        module_path=["/usr/share/ansible"],
        forks=1,
        become=None,
        become_method=None,
        become_user=None,
        check=False,
        diff=False,
    )
    sources = ",".join(hosts)
    if len(hosts) == 1:
        sources += ","
    results_callback = ResultsCollectorJSONCallback()

    inventory = InventoryManager(loader=loader, sources=sources)
    variable_manager = VariableManager(loader=loader, inventory=inventory)
    tqm = create_task_queue_manager(
        inventory, variable_manager, loader, results_callback
    )

    # Older Ansible releases require this for strategy_loader. Newer releases
    # initialize it as a mutable list for worker processes.
    if (
        "stdout_callback_name"
        not in inspect.signature(TaskQueueManager).parameters
    ):
        tqm._workers = None

    import sys

    strategy = strategy_loader.get("qubes_proxy", tqm=tqm)
    monkeypatch.setattr(strategy_loader, "get", Mock(return_value=strategy))

    strategy_module = sys.modules[strategy.__class__.__module__]

    class MockedQubesPlayExecutor(QubesPlayExecutor):
        def run(self):
            # Fail this host, then last test check will be KO
            assert self.variable_manager._loader is not None
            assert self.variable_manager._loader == loader
            assert self.variable_manager._loader._vault.secrets == ["abc"]

            return self.host, 0

    monkeypatch.setattr(
        strategy_module, "QubesPlayExecutor", MockedQubesPlayExecutor
    )

    play = Play().load(
        {
            "name": "Simple Play",
            "hosts": hosts,
            "gather_facts": "no",
            "strategy": "qubes_proxy",
            "tasks": [
                {
                    "action": {
                        "module": "command",
                        "args": {"cmd": "/usr/bin/uptime"},
                    }
                }
            ],
        },
        variable_manager=variable_manager,
        loader=loader,
    )

    res = tqm.run(play)

    # If an error is raised in 'run' method
    # return code will be something like 8
    # (TaskQueueManager.RUN_FAILED_BREAK_PLAY)
    assert res == 0


def test_proxy_with_vault_variable(run_playbook, vm, tmp_path):
    vault_password = "test-vault-pass"
    vault_secret = VaultSecret(vault_password.encode())
    vault = VaultLib(secrets=[("default", vault_secret)])

    vault_vars_dir = tmp_path / "host_vars"
    vault_vars_dir.mkdir()
    encrypted = vault.encrypt(
        yaml.safe_dump({"vault_var": "vault_secret_value"})
    )
    (vault_vars_dir / f"{vm.name}.yaml").write_bytes(encrypted)

    vault_pass_file = tmp_path / ".vault_pass"
    vault_pass_file.write_text(vault_password)

    playbook = [
        {
            "hosts": vm.name,
            "tasks": [
                {
                    "fail": {"msg": "undefined var {{ item }}"},
                    "when": "lookup('vars', item) is undefined",
                    "loop": [
                        "vault_var",
                    ],
                }
            ],
        }
    ]

    inventory = {
        "appvms": [[vm.name]],
    }

    result = run_playbook(
        playbook,
        inventory=inventory,
        extra_args=["--vault-password-file", str(vault_pass_file)],
    )
    assert result.returncode == 0, result.stderr
    assert (
        "Could not match supplied host pattern" not in result.stderr
    ), result.stderr


@pytest.fixture
def executor(monkeypatch):
    """An executor for the host "work" that runs shell scripts as services"""
    monkeypatch.setattr(qubes_proxy.qubesadmin, "Qubes", Mock())
    iterator = Mock()
    iterator._play.hosts = [Mock()]
    iterator._play.hosts[0].name = "work"
    iterator._play.name = "Simple Play"
    executor = QubesPlayExecutor(iterator, Mock(), {})
    for method in (
        "_add_play",
        "_add_roles",
        "_add_host_vars",
        "_add_inventory",
        "_add_rpc_policies",
        "_remove_rpc_policies",
    ):
        monkeypatch.setattr(executor, method, Mock())
    monkeypatch.setattr(executor, "_build_ansible_args", list)

    def run_service(name, localcmd=None, **kwargs):
        script = executor.script if name == "qubes.AnsibleVM" else "true"
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
        return subprocess.Popen(["sh", "-c", script], **{**pipes, **kwargs})

    dispvm = Mock(run_service=run_service)
    monkeypatch.setattr(executor, "_start_mgmt_disp_vm", lambda: dispvm)
    return executor


def test_output_is_shown_before_the_play_ends(executor, monkeypatch, tmp_path):
    """The service only succeeds if its first line is shown while it runs."""
    shown = tmp_path / "first"
    monkeypatch.setattr(
        qubes_proxy.display,
        "display",
        lambda line, *_, **__: line == "first" and shown.touch(),
    )
    executor.script = (
        f"echo first; for i in $(seq 100); do [ -e {shown} ] && exit 0; "
        "sleep 0.1; done; exit 1"
    )
    assert executor.run() == (executor.host, 0)


def test_output_is_filtered_and_prefixed(executor, monkeypatch):
    """Every line is filtered and prefixed, and errors come last, in red."""
    lines = []
    monkeypatch.setattr(
        qubes_proxy.display, "display", lambda *args, **_: lines.append(args)
    )
    executor.output_prefix = "[work] "
    executor.script = (
        r"echo oops >&2; printf '\033[0;31mred\033[0m\n\n\033[2Jend'; exit 3"
    )
    assert executor.run() == (executor.host, 3)
    assert lines[-5:] == [
        ("[work] \x1b[0;31mred\x1b[0m", "bright blue"),
        ("[work] ", "bright blue"),
        ("[work] _[2Jend", "bright blue"),
        ("[work] Exit code: 3", "red"),
        ("[work] oops", "red"),
    ]


def test_service_without_output_is_explained(executor, capsys):
    """A service that fails without reading its input gets an explanation."""
    executor.script = "exec 0<&-; exit 126"
    assert executor.run() == (executor.host, 126)
    assert (
        "exited with code 126 and produced no output" in capsys.readouterr().out
    )
