# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-DB CLI tests."""

from datetime import datetime
from types import SimpleNamespace

import click
import mock
import pytest
from click.testing import CliRunner

import reana_db.cli as cli_module
from reana_db import database


def test_create_default_resources_succeeds_when_resources_exist(monkeypatch):
    """Test repeated default resource initialisation is a successful no-op."""
    monkeypatch.setattr(
        cli_module.Resource, "initialise_default_resources", mock.Mock(return_value=[])
    )

    result = CliRunner().invoke(cli_module.cli, ["quota", "create-default-resources"])

    assert result.exit_code == 0
    assert "default resources already exist" in result.output


@pytest.mark.parametrize(
    "names, expected",
    [
        (["processing time"], "processing time"),
        (["processing time", "shared storage"], "processing time and shared storage"),
    ],
)
def test_create_default_resources_lists_resources_in_prose(
    monkeypatch, names, expected
):
    """Test created resources are listed as English prose."""
    resources = [SimpleNamespace(name=name) for name in names]
    monkeypatch.setattr(
        cli_module.Resource,
        "initialise_default_resources",
        mock.Mock(return_value=resources),
    )

    result = CliRunner().invoke(cli_module.cli, ["quota", "create-default-resources"])

    assert result.exit_code == 0
    assert result.output == f"Created resources: {expected}.\n"


def test_resource_usage_update_passes_override_policy_checks(monkeypatch):
    """Test the manual quota refresh command overrides policy gates."""
    update_workflows_disk_quota = mock.Mock()
    update_users_disk_quota = mock.Mock()
    update_workflows_cpu_quota = mock.Mock()
    update_users_cpu_quota = mock.Mock()

    monkeypatch.setattr(
        cli_module, "update_workflows_disk_quota", update_workflows_disk_quota
    )
    monkeypatch.setattr(cli_module, "update_users_disk_quota", update_users_disk_quota)
    monkeypatch.setattr(
        cli_module, "update_workflows_cpu_quota", update_workflows_cpu_quota
    )
    monkeypatch.setattr(cli_module, "update_users_cpu_quota", update_users_cpu_quota)

    result = CliRunner().invoke(cli_module.cli, ["quota", "resource-usage-update"])

    assert result.exit_code == 0
    assert "Disk quota usage updated successfully" in result.output
    assert "CPU quota usage updated successfully" in result.output
    update_workflows_disk_quota.assert_called_once_with(override_policy_checks=True)
    update_users_disk_quota.assert_called_once_with(override_policy_checks=True)
    update_workflows_cpu_quota.assert_called_once_with(override_policy_checks=True)
    update_users_cpu_quota.assert_called_once_with(override_policy_checks=True)


def test_resource_usage_update_exits_on_error(monkeypatch):
    """Test the manual quota refresh command aborts on updater failures."""
    update_workflows_cpu_quota = mock.Mock()

    monkeypatch.setattr(
        cli_module,
        "update_workflows_disk_quota",
        mock.Mock(side_effect=RuntimeError("boom")),
    )
    monkeypatch.setattr(cli_module, "update_users_disk_quota", mock.Mock())
    monkeypatch.setattr(
        cli_module, "update_workflows_cpu_quota", update_workflows_cpu_quota
    )
    monkeypatch.setattr(cli_module, "update_users_cpu_quota", mock.Mock())

    result = CliRunner().invoke(cli_module.cli, ["quota", "resource-usage-update"])

    assert result.exit_code == 1
    assert "An error occurred when updating users disk quota usage" in result.output
    update_workflows_cpu_quota.assert_not_called()


def test_init_default_period_warns_if_not_configured(monkeypatch):
    """Test the backfill command exits early if defaults are not configured."""
    monkeypatch.setattr(cli_module, "DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS", None)

    result = CliRunner().invoke(cli_module.cli, ["quota", "init-default-period"])

    assert result.exit_code == 0
    assert "Default CPU quota period is not configured." in result.output


def test_init_default_period_backfills_from_user_created(monkeypatch):
    """Test periodic default backfill derives the active window from user creation."""
    created_at = datetime(2026, 4, 1, 13, 6, 32, 992595)
    user_resource = SimpleNamespace(
        user=SimpleNamespace(created=created_at),
        quota_period_months=None,
        quota_period_start_at=None,
    )
    query = mock.MagicMock()
    query.filter.return_value = query
    query.all.return_value = [user_resource]
    session = mock.MagicMock()
    session.query.return_value = query

    monkeypatch.setattr(cli_module, "DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS", 3)
    monkeypatch.setattr(
        cli_module,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(
        cli_module,
        "get_current_quota_period_start_at",
        mock.Mock(return_value=datetime(2026, 4, 1, 13, 6, 32, 992595)),
    )
    monkeypatch.setattr(database, "Session", session)

    result = CliRunner().invoke(
        cli_module.cli, ["quota", "init-default-period", "--yes"]
    )

    assert result.exit_code == 0
    assert (
        "Will set the default CPU quota period for 1 users (3 months)." in result.output
    )
    assert (
        "Initialised the default CPU quota period for 1 existing users."
        in result.output
    )
    assert user_resource.quota_period_months == 3
    assert user_resource.quota_period_start_at == datetime(
        2026, 4, 1, 13, 6, 32, 992595
    )
    session.commit.assert_called_once()


def test_init_default_period_dry_run_reports_without_writing(monkeypatch):
    """Test dry-run mode reports the affected users without mutating them."""
    created_at = datetime(2026, 4, 1, 13, 6, 32, 992595)
    user_resource = SimpleNamespace(
        user=SimpleNamespace(created=created_at),
        quota_period_months=None,
        quota_period_start_at=None,
    )
    query = mock.MagicMock()
    query.filter.return_value = query
    query.all.return_value = [user_resource]
    session = mock.MagicMock()
    session.query.return_value = query

    monkeypatch.setattr(cli_module, "DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS", 3)
    monkeypatch.setattr(
        cli_module,
        "get_default_quota_resource",
        mock.Mock(return_value=SimpleNamespace(id_="cpu")),
    )
    monkeypatch.setattr(database, "Session", session)

    result = CliRunner().invoke(
        cli_module.cli, ["quota", "init-default-period", "--dry-run"]
    )

    assert result.exit_code == 0
    assert (
        "Will set the default CPU quota period for 1 users (3 months)." in result.output
    )
    assert (
        "Initialised the default CPU quota period for 1 existing users."
        not in result.output
    )
    assert user_resource.quota_period_months is None
    assert user_resource.quota_period_start_at is None
    session.commit.assert_not_called()


def test_print_heading(capsys):
    """Test progress headings are printed to stdout."""
    cli_module._print_heading("Migrating secret key...")

    captured = capsys.readouterr()

    assert captured.out == "==> Migrating secret key...\n"
    assert captured.err == ""


def test_print_warning(capsys):
    """Test warnings are printed to stderr."""
    cli_module._print_warning("Resource already exists.")

    captured = capsys.readouterr()

    assert captured.err == "Warning: Resource already exists.\n"
    assert captured.out == ""


def test_print_error(capsys):
    """Test errors are printed to stderr."""
    cli_module._print_error("Operation failed.")

    captured = capsys.readouterr()

    assert captured.err == "Error: Operation failed.\n"
    assert captured.out == ""


def test_no_color(monkeypatch, capsys):
    """Test NO_COLOR disables styling even on a terminal."""
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)

    cli_module._print_heading("Updating quotas")
    cli_module._print_warning("Resource already exists.")
    cli_module._print_error("Operation failed.")

    captured = capsys.readouterr()

    assert captured.out == "==> Updating quotas\n"
    assert captured.err == (
        "Warning: Resource already exists.\n" "Error: Operation failed.\n"
    )


def test_terminal_color(monkeypatch, capsys):
    """Test terminal output uses colour when enabled."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)

    cli_module._print_heading("Updating quotas")
    cli_module._print_warning("Resource already exists.")
    cli_module._print_error("Operation failed.")

    captured = capsys.readouterr()

    assert click.style("==>", fg="blue", bold=True) in captured.out
    assert click.style("Warning:", fg="yellow", bold=True) in captured.err
    assert click.style("Error:", fg="red", bold=True) in captured.err
