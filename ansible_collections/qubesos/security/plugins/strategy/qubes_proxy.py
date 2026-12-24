# Copyright (C) 2025 Guillaume Chinal <guiiix@invisiblethingslab.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import contextlib
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import traceback
import types

from multiprocessing.reduction import ForkingPickler
from pathlib import Path

# Ansible stores Role._hash as MappingProxyType. multiprocessing.Pool
# pickles task args through ForkingPickler and mappingproxy isn't picklable.
ForkingPickler.register(types.MappingProxyType, lambda mp: (dict, (dict(mp),)))

import qubesadmin
import qubesadmin.events.utils
import qubesadmin.exc
import yaml

from ansible import context
from ansible.errors import AnsibleError
from ansible.executor.play_iterator import PlayIterator
from ansible.plugins.strategy import StrategyBase
from ansible.plugins.strategy.linear import (
    StrategyModule as LinearStrategyModule,
)
from ansible.utils.display import Display
from ansible.plugins.vars.host_group_vars import VarsModule
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.yaml.dumper import AnsibleDumper

DOCUMENTATION = r"""
---
name: qubes
short_description: Execute Ansible plays inside QubesOS management DispVMs
description:
  - This strategy plugin executes Ansible plays on QubesOS VMs by delegating execution
    to a management DispVM.
  - For each target host, a dedicated DispVM is created to run the play.
  - The play, roles, inventory, and variables are packaged and transferred to the DispVM.
  - Execution is performed using the Qubes RPC C(qubes.AnsibleVM).
  - Local hosts (C(localhost), C(dom0)) are executed using the default linear strategy.
  - Remote Qubes VMs are executed in isolation through their management DispVM.
  - RPC policies required for execution are automatically added and removed.

version_added: "1.0.0"

author:
  - Guillaume Chinal <guiiix@invisiblethingslab.com>

requirements:
  - qubesadmin
"""

display = Display()

RPC_SYS_POLICY_FILES = (
    Path("/etc/qubes/policy.d/include/admin-local-rwx"),
    Path("/etc/qubes/policy.d/include/admin-global-ro"),
)

QFILE_AGENT_PATH_DOM0 = "/usr/lib/qubes/qfile-dom0-agent"
QFILE_AGENT_PATH_VM = "/usr/lib/qubes/qfile-agent"

DISPVM_NAME_MAXLEN = 31

QUBES_PLAY_EXECUTORS = {}


def run_play_executor(host):
    return QUBES_PLAY_EXECUTORS[host].run()


def filter_control_chars(text: bytes):
    """Filter control chars from bytes, keep only foreground colors"""
    new_buff = b""
    while len(text) > 0:
        # Allow SGR Reset
        if text[:4] == b"\x1b[0m":
            new_buff += text[:4]
            text = text[4:]
            continue

        # Allow setting foreground colors
        if (
            # starts with ESC [ ends with m
            text[:2] == b"\x1b["
            and text[6:7] == b"m"
            and
            # normal (0), bold (1)
            text[2] in (0x30, 0x31)
            and
            # comma
            text[3] == 0x3B
            and
            # 30-37
            text[4] == 0x33
            and 0x30 <= text[5] <= 0x37
        ):
            new_buff += text[:7]
            text = text[7:]
            continue

        # Filter other control chars
        current_byte = text[:1]
        if b"\040" <= current_byte <= b"\176" or current_byte in (
            b"\a",
            b"\b",
            b"\n",
            b"\r",
            b"\t",
        ):
            new_buff += current_byte
        else:
            new_buff += b"_"
        text = text[1:]
    return new_buff


class QubesProxyError(AnsibleError):
    def __init__(self, msg):
        super().__init__(f"QubesProxy - {msg}")


class QubesPlayExecutor:
    """Run plays on a given host through its management disposable VM"""

    def __init__(self, iterator, play_context, vault_secrets):
        self.app = qubesadmin.Qubes()
        self.host = iterator._play.hosts[0]
        self.loader = iterator._variable_manager._loader
        if self.loader is None:
            self.loader = DataLoader()
        self.inventory = iterator._variable_manager._inventory
        self.iterator = iterator
        self.play = iterator._play
        self.play_context = play_context
        self.variable_manager = iterator._variable_manager
        self.vault_secrets = vault_secrets

        self._dispvm_initially_running = False
        self.output_prefix = ""

        if hasattr(self.host.name, "_strip_unsafe"):
            self.host_name = self.host.name._strip_unsafe()
        else:
            self.host_name = self.host.name
        self.temp_dir = Path(
            tempfile.TemporaryDirectory(prefix="qubes-ansible-").name
        )
        self.vars_plugin = VarsModule()
        self.vm = None

    @property
    def dispvm_mgmt_name(self):
        return f"disp-mgmt-{self.host_name}"[:DISPVM_NAME_MAXLEN]

    @property
    def tar_file_path(self):
        return self.temp_dir.parent / f"{self.temp_dir.name}.tar"

    def _add_host_vars(self):
        """Build host variables files

        We're building a file in host_vars/<host>.yaml containing current
        host variables merged from all sources (inventory, group_vars,
        host_vars, extra_vars...). This is done using the variable manager.
        """
        host_vars_dir = self.temp_dir / "host_vars"
        host_vars_dir.mkdir()
        host_vars_file_path = host_vars_dir / f"{self.host_name}.yaml"

        # We get all variable associated to the current host/play
        # merged from all sources
        all_vars = self.variable_manager.get_vars(
            play=self.play, host=self.host, include_hostvars=True
        )

        # In those vars, we got magic vars. This should not be problematic
        # as Ansible is supposed to ignore them, but we will try to remove
        # them
        # https://docs.ansible.com/ansible/latest/reference_appendices/special_variables.html
        filtered_vars = set(
            self.variable_manager._get_magic_variables(
                play=self.play, host=self.host, task=None, include_hostvars=True
            ).keys()
        ) | {
            "ansible_check_mode",
            "ansible_collection_name",
            "ansible_config_file",
            "ansible_dependent_role_names",
            "ansible_diff_mode",
            "ansible_facts",
            "ansible_forks",
            "ansible_index_var",
            "ansible_inventory_sources",
            "ansible_limit",
            "ansible_loop",
            "ansible_loop_var",
            "ansible_parent_role_names",
            "ansible_parent_role_paths",
            "ansible_play_batch",
            "ansible_play_hosts",
            "ansible_play_hosts_all",
            "ansible_play_name",
            "ansible_play_role_names",
            "ansible_playbook_python",
            "ansible_role_name",
            "ansible_role_names",
            "ansible_run_tags",
            "ansible_search_path",
            "ansible_skip_tags",
            "ansible_verbosity",
            "ansible_version",
            "group_names",
            "groups",
            "hostvars",
            "inventory_dir",
            "inventory_hostname",
            "inventory_hostname_short",
            "inventory_file",
            "omit",
            "play_hosts",
            "playbook_dir",
            "role_name",
            "role_names",
            "role_path",
            "vars",
        }

        target_vars_names = set(all_vars.keys()) - filtered_vars
        target_vars = {name: all_vars[name] for name in target_vars_names}

        if target_vars:
            with open(host_vars_file_path, "w") as host_vars_file:
                yaml.dump(
                    target_vars,
                    host_vars_file,
                    Dumper=AnsibleDumper,
                    default_flow_style=False,
                )

    def _add_play(self, play):
        """Builds the playbook that will be executed on DispVM

        :param play: current Play object

        We need to build a YAML file containing only the current play that
        will be passed to the disposable VM.

        `get_path` method from Ansible Play object is very useful for
        our needs as this returns the path to the file containing the play
        and the line at which it is declared.

        We just have to parse this YAML file starting from that line to get
        the list of remaining plays and keep only the next one (i.e. first
        of the list).
        """
        play_yaml = self._get_first_play_yaml(*play.get_path().split(":"))
        play_yaml["hosts"] = [str(self.host_name)]
        play_yaml["strategy"] = "linear"
        playbook_chunk_path = self.temp_dir / "playbook.yaml"
        with playbook_chunk_path.open("w") as playbook_chunk_file:
            yaml.dump(
                [play_yaml],
                playbook_chunk_file,
                Dumper=AnsibleDumper,
                default_flow_style=False,
            )

    def _add_inventory(self):
        """Build pseudo inventory for DispVM

        This allows to use the correct group assignments from group_vars in the DispVM
        """

        inventory_data = ""
        default_ansible_groups = ["all", "ungrouped"]

        for group in self.host.get_groups():
            if group.name in default_ansible_groups:
                continue

            # create Inventory entry per group (other vars from inventory are not supported yet)
            inventory_data += f"[{group.name}]\n{self.host}\n\n[{group.name}:vars]\nansible_connection=qubes\n\n"

        # if no group assignment, fallback to default appvms
        if not inventory_data:
            inventory_data = f"[appvms]\n{self.host}\n\n[appvms:vars]\nansible_connection=qubes\n\n"

        with open(self.temp_dir / "inventory", "w") as inventory_file:
            inventory_file.write(inventory_data)

    def _add_roles(self, play):
        """Adds play role

        :param play: current Play object

        We are using `get_roles` method from Ansible internal Play object
        to check if there are associated roles to the current play.
        If so, we can get the path to every roles directory using
        `get_role_path` method.

        Then, we just have to copy every role in a destination "roles"
        folder
        """
        dest_roles_path = self.temp_dir / "roles"
        dest_roles_path.mkdir()

        # A play may list the same role multiple times with different
        # `when:` conditions; only copy each role directory once.
        seen = set()
        for role in play.get_roles():
            role_path = Path(role.get_role_path())
            if role_path.name in seen:
                continue
            seen.add(role_path.name)
            shutil.copytree(role_path, dest_roles_path / role_path.name)

    def _add_vault_secrets(self):
        """Adds vault secrets files

        These files will be used by ansible-playbook in the DispVM to
        decrypt the copied vaults
        """
        if not self.vault_secrets:
            return

        vault_secrets_dir = self.temp_dir / "vault_secrets"
        vault_secrets_dir.mkdir(mode=0o700)

        for vault_id, vault_secret in self.vault_secrets.items():
            vault_secret_file = vault_secrets_dir / vault_id
            vault_secret_file.touch(mode=0o600)
            vault_secret_file.write_bytes(vault_secret)

    def _add_rpc_policies(self, dispvm_name):
        self._call_ansible_service_rpc(
            "ansible.CreateManagementPolicies", dispvm_name
        )

    def _call_ansible_service_rpc(self, service_name, arg=None):
        env = os.environ.copy()
        service_with_arg = service_name
        if arg:
            service_with_arg += f"+{arg}"
        # dom0
        if os.path.exists("/usr/bin/qrexec-client"):
            env["QREXEC_REQUESTED_TARGET"] = self.vm.name
            env["QREXEC_REMOTE_DOMAIN"] = "dom0"
            env["QREXEC_SERVICE_FULL_NAME"] = service_with_arg
            command = [f"/etc/qubes-rpc/{service_name}"]
            if arg:
                command.append(arg)
        else:
            command = [
                "/usr/bin/qrexec-client-vm",
                "--",
                self.vm.name,
                service_with_arg,
            ]

        p = subprocess.run(
            command, env=env, stdin=subprocess.DEVNULL, capture_output=True
        )
        stdout = p.stdout.decode("utf-8")
        stderr = p.stderr.decode("utf-8")
        if p.returncode != 0:
            raise RuntimeError(
                f"{service_with_arg} failed (exit {p.returncode})\n"
                f"stdout: {stdout}\nstderr: {stderr}"
            )
        return stdout

    def _build_ansible_args(self):
        args = []
        current_args = context.CLIARGS

        verbosity = current_args.get("verbosity")
        if verbosity:
            args.append(f"-{'v'*display.verbosity}")

        tags = current_args.get("tags")
        if tags:
            for tag in tags:
                args += ["-t", tag]

        skip_tags = current_args.get("skip_tags")
        if skip_tags:
            for tag in skip_tags:
                args += ["--skip-tags", tag]

        for vault_id in self.vault_secrets:
            vault_path_file = os.path.join("vault_secrets", vault_id)
            if vault_id == "default":
                args += ["--vault-password-file", vault_path_file]
            else:
                args += ["--vault-id", f"{vault_id}@{vault_path_file}"]

        for boolean_arg in ["check", "diff", "force_handlers", "flush_cache"]:
            if current_args.get(boolean_arg):
                args.append(f"--{boolean_arg.replace('_', '-')}")

        return args

    def _build_tar(self):
        tar_file_path = self.tar_file_path
        # the tar may contain vault secrets, keep it private
        tar_file_path.touch(mode=0o600)
        old_path = os.getcwd()
        os.chdir(self.temp_dir)
        with tarfile.open(tar_file_path, "w") as tar_file:
            tar_file.add(".", recursive=True)
        os.chdir(old_path)
        return tar_file_path

    @staticmethod
    def _get_first_play_yaml(path, start_line):
        with open(path, "r") as playbook_file:
            return yaml.safe_load(
                "".join(playbook_file.readlines()[int(start_line) - 1 :])
            )[0]

    def _remove_rpc_policies(self, dispvm_name):
        self._call_ansible_service_rpc(
            "ansible.RemoveManagementPolicies", dispvm_name
        )

    def _start_mgmt_disp_vm(self):
        self.vvv(f"Lookup for dispvm_mgmt {self.dispvm_mgmt_name}")
        dispvm = self.app.domains.get(self.dispvm_mgmt_name)
        self.vvv(f"Found dispvm: {dispvm}")
        if dispvm is None:
            self.vvv(f"Creating dispvm {self.dispvm_mgmt_name}")
            dispvm = self.app.add_new_vm(
                "DispVM",
                template=self.vm.management_dispvm,
                label=self.vm.management_dispvm.label,
                name=self.dispvm_mgmt_name,
            )
            dispvm.features["internal"] = True
            dispvm.features["gui"] = False
            dispvm.netvm = None
            dispvm.auto_cleanup = True
        self.vvv(f"Dispvm <{dispvm.name}> was running: {dispvm.is_running()}")
        self._dispvm_initially_running = dispvm.is_running()
        if not dispvm.is_running():
            dispvm.start()
        return dispvm

    def _show(self, text, color):
        for line in text.splitlines():
            display.display(self.output_prefix + line, color)
        sys.stdout.flush()

    def run(self):
        """Runs the given play on the mgmt dispvm of the host"""
        self.vvv(f"Running play {self.play}")
        self.vm = self.app.domains.get(self.host_name)
        if not self.vm:
            raise KeyError(f"Host {self.host.name} not found")
        self.vvv(f"Found VM {self.vm}")

        dispvm = self._start_mgmt_disp_vm()

        self._add_rpc_policies(dispvm.name)
        self.temp_dir.mkdir(mode=0o700)

        try:
            self._add_play(self.play)
            self._add_roles(self.play)
            self._add_host_vars()
            self._add_inventory()
            self._add_vault_secrets()
            tar_file_path = self._build_tar()
            ansible_args = self._build_ansible_args()

            self.vvv(f"Copying {tar_file_path} to {self.vm}")
            if os.path.exists(QFILE_AGENT_PATH_DOM0):
                localcmd = QFILE_AGENT_PATH_DOM0
            else:
                localcmd = QFILE_AGENT_PATH_VM

            localcmd += f" {tar_file_path}"
            filecopy_rc = dispvm.run_service(
                "qubes.Filecopy",
                localcmd=localcmd,
            ).wait()
            if filecopy_rc != 0:
                raise RuntimeError(
                    f"qubes.Filecopy failed (exit {filecopy_rc}) — "
                    f"could not transfer playbook archive to {dispvm.name}"
                )

            self.vvv(f"Running qubes.AnsibleVM on {self.vm}")
            rpc_args = (
                tar_file_path.name
                + "\n"
                + self.host_name
                + "\n"
                + "\n".join(ansible_args)
                + "\n"
            ).encode()
            self.vvvv(f"RPC args: {rpc_args}")
            display.banner(
                f"QUBESOS [{self.dispvm_mgmt_name}: PLAY {self.play.name}]"
            )
            got_output = False
            with tempfile.TemporaryFile() as untrusted_stderr:
                p = dispvm.run_service(
                    "qubes.AnsibleVM", stderr=untrusted_stderr
                )
                with contextlib.suppress(BrokenPipeError), p.stdin:
                    p.stdin.write(rpc_args)
                for untrusted_line in p.stdout:
                    got_output = True
                    self.vvvv(f"stdout: {untrusted_line}")
                    line = filter_control_chars(untrusted_line).decode("utf-8")
                    self._show(line, "bright blue")
                p.wait()
                untrusted_stderr.seek(0)
                stderr = filter_control_chars(untrusted_stderr.read())
                stderr = stderr.decode("utf-8")
            self.vvvv(f"return code: {p.returncode}")

            if p.returncode != 0 and not got_output and not stderr:
                stderr = (
                    f"qubes.AnsibleVM exited with code {p.returncode} and produced no output.\n"
                    f"The service may not be installed in the template of {dispvm.name}.\n"
                    f"Ensure qubes-ansible-vm is installed in that template and the VM was restarted."
                )

            if p.returncode != 0:
                self._show(f"Exit code: {p.returncode}", "red")
            self._show(stderr, "red")

            return self.host, p.returncode

        finally:
            self._remove_rpc_policies(dispvm.name)
            shutil.rmtree(self.temp_dir)
            # the tar may contain vault secrets, do not leave it behind
            self.tar_file_path.unlink(missing_ok=True)
            if not self._dispvm_initially_running:
                self.vvv(f"Stopping {dispvm.name}")
                dispvm.kill()

    def _verbose(self, msg: str, level: int):
        getattr(display, "v" * level)(f"<{self.host_name}> {msg}")

    def v(self, msg):
        self._verbose(msg, 1)

    def vv(self, msg):
        self._verbose(msg, 2)

    def vvv(self, msg):
        self._verbose(msg, 3)

    def vvvv(self, msg):
        self._verbose(msg, 4)

    def vvvvv(self, msg):
        self._verbose(msg, 5)

    def vvvvvv(self, msg):
        self._verbose(msg, 6)


class StrategyModule(LinearStrategyModule):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def _new_play_iterator_with_hosts(self, iterator, play_context, hosts):
        new_play = iterator._play.copy()
        new_play.hosts = hosts
        return PlayIterator(
            inventory=self._inventory,
            play=new_play,
            play_context=play_context,
            variable_manager=self._variable_manager,
            all_vars=self._variable_manager.get_vars(play=new_play),
            start_at_done=self._tqm._start_at_done,
        )

    @staticmethod
    def collect_error(error):
        display.display(f"[ERROR]: {str(error)}", "red")
        display.display(
            "".join(
                traceback.format_exception(None, error, error.__traceback__)
            ),
            "red",
        )

    def collect_result(self, result_tuple):
        host, retcode = result_tuple
        self.qubes_results[host] = retcode

    def proxy_run(self, iterator, play_context):
        play = iterator._play
        variable_manager = iterator._variable_manager

        # check if users requested to pass Vault secrets to the DispVM
        vault_secrets_to_pass = {}
        qubes_proxy_pass_vault_secret = variable_manager.get_vars(
            play=play
        ).get("qubes_proxy_pass_vault_secret")
        if qubes_proxy_pass_vault_secret:
            if not isinstance(qubes_proxy_pass_vault_secret, list):
                raise QubesProxyError(
                    "Malformed variable 'qubes_proxy_pass_vault_secret': "
                    f"list expected, got {type(qubes_proxy_pass_vault_secret)}"
                )

            # vault.secrets => list of [<vault id>, <ansible.parsing.vault.VaultSecret>]
            vault_secrets = {
                vault_entry[0]: vault_entry[1].bytes
                for vault_entry in variable_manager._loader._vault.secrets
            }

            for vault_id in qubes_proxy_pass_vault_secret:
                # the vault id is used as a file name in the DispVM and in
                # the --vault-id <id>@<file> argument
                if not re.fullmatch(r"[\w.-]+", str(vault_id)):
                    raise QubesProxyError(
                        f"Invalid vault id '{vault_id}': only letters, "
                        "digits, '_', '.' and '-' are allowed"
                    )
                try:
                    vault_secrets_to_pass[vault_id] = vault_secrets[vault_id]
                except KeyError:
                    raise QubesProxyError(
                        "Trying to pass vault secret of an unknown vault: "
                        f"{vault_id}"
                    )

            display.vvv(
                "<QubesOS> Secrets of the following vault(s) will be "
                f"copied: {', '.join(vault_secrets_to_pass.keys())}"
            )

        display.vvv(
            f"<QubesOS> Running play {play} " f"with {self._tqm._forks} forks"
        )
        self.qubes_results = {}

        # Passing new_iterator and play_context directly to QubesPlayExecutor.__init__ with
        # apply_async looses data when they get pickled
        # use a global variable to avoid this
        global QUBES_PLAY_EXECUTORS
        QUBES_PLAY_EXECUTORS = {}

        # create an executor for each host
        for host in self._inventory.get_hosts(play.hosts):
            self.qubes_results[host] = 255
            new_iterator = self._new_play_iterator_with_hosts(
                iterator, play_context, [host]
            )
            QUBES_PLAY_EXECUTORS[host.name] = QubesPlayExecutor(
                new_iterator, play_context, vault_secrets_to_pass
            )

        # With several hosts, tell which one each line comes from
        if len(QUBES_PLAY_EXECUTORS) > 1:
            for name, executor in QUBES_PLAY_EXECUTORS.items():
                executor.output_prefix = f"[{name}] "

        # Now that everything is ready, run the executor for each host using multiprocessing
        pool = multiprocessing.get_context("fork").Pool(self._tqm._forks)
        for host in self.qubes_results:
            pool.apply_async(
                run_play_executor,
                (host.name,),
                callback=self.collect_result,
                error_callback=self.collect_error,
            )
        pool.close()
        pool.join()

        stats = self._tqm._stats
        for host, result in self.qubes_results.items():
            if result == 0:
                stats.increment("ok", host.name)
            else:
                stats.increment("failures", host.name)
                # Mark host as failed
                self._tqm._failed_hosts[host.name] = True

        # When all hosts failed, we should stop playbook execution
        if all(rc != 0 for rc in self.qubes_results.values()):
            return self._tqm.RUN_FAILED_BREAK_PLAY

        # When at least one failure occurred but not for all hosts, mark this
        # play as failed but continue playbook execution
        if any(rc != 0 for rc in self.qubes_results.values()):
            return self._tqm.RUN_FAILED_HOSTS

        # When no error, it's OK!
        return self._tqm.RUN_OK

    def run(self, iterator, play_context):
        play = iterator._play

        # Get previously failed hosts and ignore them.
        previously_failed = set(iterator.get_failed_hosts().keys())
        target_hosts = self._inventory.get_hosts(play.hosts)
        local_hosts = [
            host
            for host in target_hosts
            if host.name in ["localhost", "dom0"]
            and host.name not in previously_failed
        ]
        retval_local_exec = self._tqm.RUN_OK

        remote_hosts = [
            host
            for host in target_hosts
            if host.name not in ["localhost", "dom0"]
            and host.name not in previously_failed
        ]
        retval_remote_exec = self._tqm.RUN_OK

        if local_hosts:
            retval_local_exec = super().run(
                self._new_play_iterator_with_hosts(
                    iterator, play_context, local_hosts
                ),
                play_context,
            )

        # For other host, we need to start a disp mgmt and run the play inside
        if remote_hosts:
            retval_remote_exec = self.proxy_run(
                self._new_play_iterator_with_hosts(
                    iterator, play_context, remote_hosts
                ),
                play_context,
            )

        retval = max(retval_local_exec, retval_remote_exec)
        # StrategyBase run method will handle cleanup and return correct exit code
        return StrategyBase.run(self, iterator, play_context, retval)
