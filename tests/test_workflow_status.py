# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""REANA-DB workflow status change tests."""

import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from uuid import uuid4

import mock
import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker

import reana_db.models as models
import reana_db.utils as utils
from reana_db import database
from reana_db.models import (
    ResourceType,
    RunStatus,
    UserResource,
    Workflow,
    WorkflowResource,
    WorkflowStatusTransitionError,
    WorkspaceRetentionRule,
    WorkspaceRetentionRuleStatus,
)
from reana_db.testing import force_workflow_status
from reana_db.utils import (
    change_workflow_status,
    get_default_quota_resource,
    lock_workflow,
    lock_workflows,
    measure_termination_disk_usage,
)

RUN_SECONDS = 7
"""Running time of the workflows ended in these tests."""


@pytest.fixture
def termination_policy(monkeypatch):
    """Update CPU and disk quotas when workflows end."""
    policy = [ResourceType.cpu.name, ResourceType.disk.name]
    monkeypatch.setattr(utils, "WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", policy)
    return policy


@pytest.fixture
def reported_sites(monkeypatch):
    """Forget the code locations already reported by the status guard."""
    sites = set()
    monkeypatch.setattr(models, "_reported_status_assignment_sites", sites)
    return sites


def _running_workflow(session, user):
    """Store a running workflow with one retention rule waiting for its end."""
    workflow = Workflow(
        id_=uuid4(),
        name=f"analysis-{uuid4()}",
        owner_id=user.id_,
        reana_specification=[],
        type_="serial",
        logs="",
    )
    session.add(workflow)
    session.commit()
    force_workflow_status(workflow, RunStatus.running)
    workflow.run_started_at = datetime.now() - timedelta(minutes=1)
    workflow.set_workspace_retention_rules(
        [{"workspace_files": "**/*.root", "retention_days": 3}], commit=False
    )
    session.commit()
    return workflow


def _end_time(workflow):
    """Return an end time ``RUN_SECONDS`` after the start of ``workflow``."""
    return workflow.run_started_at + timedelta(seconds=RUN_SECONDS)


def _quota_used(session, model, resource_type, **keys):
    """Return the committed quota usage of a user or a workflow, if any."""
    resource = get_default_quota_resource(resource_type.name)
    session.expire_all()
    row = session.query(model).filter_by(resource_id=resource.id_, **keys).one_or_none()
    return row.quota_used if row else None


def _rule_statuses(session, workflow):
    """Return the committed statuses of the retention rules of ``workflow``."""
    session.expire_all()
    return [
        rule.status
        for rule in session.query(WorkspaceRetentionRule).filter_by(
            workflow_id=workflow.id_
        )
    ]


def _set_cpu_quota_period(session, user, months):
    """Count the user's CPU usage in periods of ``months``, or over the lifetime."""
    cpu = get_default_quota_resource(ResourceType.cpu.name)
    quota = (
        session.query(UserResource)
        .filter_by(user_id=user.id_, resource_id=cpu.id_)
        .one()
    )
    quota.quota_period_months = months
    quota.quota_period_start_at = datetime.utcnow() - timedelta(days=1)
    session.commit()


def _in_own_session(function):
    """Run ``function`` with the thread's own database session, then close it."""
    try:
        return function()
    finally:
        database.Session.remove()


def test_change_commits_status_times_retention_and_quotas_together(
    session, new_user, termination_policy, reported_sites, caplog
):
    """Store the status and everything it implies when the caller commits."""
    _set_cpu_quota_period(session, new_user, None)
    workflow = _running_workflow(session, new_user)
    end_time = _end_time(workflow)

    workflow = lock_workflow(workflow)
    assert change_workflow_status(
        workflow, RunStatus.finished, terminated_at=end_time, disk_bytes=4096
    )

    other_session = sessionmaker(bind=database.engine)()
    try:
        assert other_session.get(Workflow, workflow.id_).status == RunStatus.running
    finally:
        other_session.close()

    session.commit()
    session.expire_all()
    assert workflow.status == RunStatus.finished
    assert workflow.run_finished_at == end_time
    assert _rule_statuses(session, workflow) == [WorkspaceRetentionRuleStatus.active]
    keys = {"workflow_id": workflow.id_}
    assert _quota_used(session, WorkflowResource, ResourceType.cpu, **keys) == 7000
    assert _quota_used(session, WorkflowResource, ResourceType.disk, **keys) == 4096
    keys = {"user_id": new_user.id_}
    assert _quota_used(session, UserResource, ResourceType.cpu, **keys) == 7000
    assert _quota_used(session, UserResource, ResourceType.disk, **keys) == 4096
    assert "directly" not in caplog.text


@pytest.mark.parametrize("flush", [False, True])
def test_rollback_undoes_status_times_retention_and_quotas(
    session, new_user, termination_policy, flush
):
    """Leave nothing behind when the caller rolls back a status change."""
    workflow = _running_workflow(session, new_user)
    keys = {"user_id": new_user.id_}
    user_cpu = _quota_used(session, UserResource, ResourceType.cpu, **keys)
    user_disk = _quota_used(session, UserResource, ResourceType.disk, **keys)

    workflow = lock_workflow(workflow)
    change_workflow_status(
        workflow, RunStatus.finished, terminated_at=_end_time(workflow), disk_bytes=1
    )
    if flush:
        session.flush()
    session.rollback()

    session.expire_all()
    assert workflow.status == RunStatus.running
    assert workflow.run_finished_at is None
    assert _rule_statuses(session, workflow) == [WorkspaceRetentionRuleStatus.created]
    keys = {"workflow_id": workflow.id_}
    assert _quota_used(session, WorkflowResource, ResourceType.cpu, **keys) is None
    assert _quota_used(session, WorkflowResource, ResourceType.disk, **keys) is None
    keys = {"user_id": new_user.id_}
    assert _quota_used(session, UserResource, ResourceType.cpu, **keys) == user_cpu
    assert _quota_used(session, UserResource, ResourceType.disk, **keys) == user_disk


@pytest.mark.parametrize("period_months", [None, 1])
@pytest.mark.parametrize("finished_before", [False, True])
def test_cpu_quota_counts_end_time_set_by_caller(
    session, new_user, termination_policy, period_months, finished_before
):
    """Count CPU time up to the caller's end time, over a lifetime or a period."""
    _set_cpu_quota_period(session, new_user, period_months)
    workflow = _running_workflow(session, new_user)
    if finished_before:
        workflow.run_finished_at = workflow.run_started_at - timedelta(hours=1)
        session.commit()
    workflow = lock_workflow(workflow)
    terminated_at = _end_time(workflow)

    change_workflow_status(workflow, RunStatus.stopped, terminated_at=terminated_at)
    session.commit()

    session.expire_all()
    assert workflow.run_stopped_at == terminated_at
    assert workflow.run_finished_at == terminated_at

    keys = {"workflow_id": workflow.id_}
    assert _quota_used(session, WorkflowResource, ResourceType.cpu, **keys) == 7000
    keys = {"user_id": new_user.id_}
    assert _quota_used(session, UserResource, ResourceType.cpu, **keys) == 7000


@pytest.mark.parametrize(
    "failing_update, failed_type, updated_type",
    [
        ("update_users_cpu_quota", ResourceType.cpu, ResourceType.disk),
        ("update_users_disk_quota", ResourceType.disk, ResourceType.cpu),
    ],
)
def test_failed_quota_update_keeps_status_change(
    session,
    new_user,
    termination_policy,
    monkeypatch,
    caplog,
    failing_update,
    failed_type,
    updated_type,
):
    """Undo a failed quota update entirely, and keep the status change."""
    monkeypatch.setattr(utils, failing_update, mock.Mock(side_effect=RuntimeError))
    workflow = lock_workflow(_running_workflow(session, new_user))

    with caplog.at_level(logging.ERROR):
        change_workflow_status(
            workflow,
            RunStatus.failed,
            terminated_at=_end_time(workflow),
            disk_bytes=4096,
        )
    session.commit()

    session.expire_all()
    assert workflow.status == RunStatus.failed
    assert "the status change is kept" in caplog.text
    keys = {"workflow_id": workflow.id_}
    assert _quota_used(session, WorkflowResource, failed_type, **keys) is None
    assert _quota_used(session, WorkflowResource, updated_type, **keys) is not None


def test_failed_disk_measurement_keeps_status_change(
    session, new_user, termination_policy, monkeypatch
):
    """End a workflow without a disk update when its workspace cannot be measured."""
    monkeypatch.setattr(
        utils, "get_disk_usage_or_zero", mock.Mock(side_effect=OSError("EIO"))
    )
    workflow = _running_workflow(session, new_user)

    disk_bytes = measure_termination_disk_usage(workflow)
    assert disk_bytes is None
    workflow = lock_workflow(workflow)
    change_workflow_status(workflow, RunStatus.finished, disk_bytes=disk_bytes)
    session.commit()

    session.expire_all()
    assert workflow.status == RunStatus.finished
    keys = {"workflow_id": workflow.id_}
    assert _quota_used(session, WorkflowResource, ResourceType.disk, **keys) is None
    assert _quota_used(session, WorkflowResource, ResourceType.cpu, **keys) is not None


def test_measure_termination_disk_usage_follows_policy(session, new_user, monkeypatch):
    """Measure the workspace only when the termination policy includes disk."""
    workflow = _running_workflow(session, new_user)
    monkeypatch.setattr(utils, "get_disk_usage_or_zero", mock.Mock(return_value=512))

    monkeypatch.setattr(utils, "WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", ["cpu"])
    assert measure_termination_disk_usage(workflow) is None
    monkeypatch.setattr(utils, "WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY", ["disk"])
    assert measure_termination_disk_usage(workflow) == 512


def test_two_status_changes_in_one_transaction(session, new_user, termination_policy):
    """Keep the retention and quota work of every change in a transaction."""
    _set_cpu_quota_period(session, new_user, None)
    first = _running_workflow(session, new_user)
    second = _running_workflow(session, new_user)

    workflows = lock_workflows([second.id_, first.id_])
    assert [workflow.id_ for workflow in workflows] == sorted([first.id_, second.id_])
    for disk_bytes, workflow in enumerate(workflows, start=1):
        change_workflow_status(
            workflow,
            RunStatus.finished,
            terminated_at=_end_time(workflow),
            disk_bytes=disk_bytes * 100,
        )
    session.commit()

    for workflow in workflows:
        assert _rule_statuses(session, workflow) == [
            WorkspaceRetentionRuleStatus.active
        ]
    keys = {"user_id": new_user.id_}
    assert _quota_used(session, UserResource, ResourceType.cpu, **keys) == 14000
    assert _quota_used(session, UserResource, ResourceType.disk, **keys) == 300


def test_status_change_checks_transitions(session, new_user):
    """Refuse forbidden changes, and accept operation-specific ones."""
    workflow = lock_workflow(_running_workflow(session, new_user))
    started_at = workflow.run_started_at

    with pytest.raises(WorkflowStatusTransitionError):
        change_workflow_status(workflow, RunStatus.queued)
    assert workflow.status == RunStatus.running
    assert not change_workflow_status(workflow, RunStatus.running)
    assert workflow.run_started_at == started_at
    with pytest.raises(WorkflowStatusTransitionError):
        change_workflow_status(
            workflow, RunStatus.pending, allowed_from=[RunStatus.created]
        )

    force_workflow_status(workflow, RunStatus.created)
    assert not workflow.can_transition_to(RunStatus.pending)
    assert change_workflow_status(
        workflow,
        RunStatus.pending,
        allowed_from=[RunStatus.created, RunStatus.queued],
    )
    session.commit()
    session.expire_all()
    assert workflow.status == RunStatus.pending


def test_lock_workflow_waits_for_other_transaction(session, new_user):
    """Serialise status changes of one workflow across transactions."""
    workflow = lock_workflow(_running_workflow(session, new_user))
    workflow_id = workflow.id_

    def finish_in_other_transaction():
        locked = lock_workflows([workflow_id])[0]
        change_workflow_status(locked, RunStatus.finished)
        database.Session.commit()
        return locked.status

    with ThreadPoolExecutor(max_workers=1) as executor:
        other = executor.submit(_in_own_session, finish_in_other_transaction)
        try:
            with pytest.raises(FuturesTimeoutError):
                other.result(timeout=0.5)
            change_workflow_status(workflow, RunStatus.stopped)
            session.commit()
        finally:
            # Release the lock if the test failed, so that the thread ends.
            session.rollback()
        with pytest.raises(WorkflowStatusTransitionError):
            other.result(timeout=10)

    session.expire_all()
    assert workflow.status == RunStatus.stopped


def test_direct_status_assignment_warns_once_and_keeps_old_behaviour(
    session, new_user, reported_sites, caplog
):
    """Report direct assignments once per location, and store their times."""
    workflow = _running_workflow(session, new_user)
    force_workflow_status(workflow, RunStatus.created)
    session.commit()

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            workflow.status = RunStatus.running
    session.commit()

    assert caplog.text.count("directly at") == 1
    assert __file__ in caplog.text
    session.expire_all()
    assert workflow.status == RunStatus.running
    assert workflow.run_started_at > datetime.now() - timedelta(minutes=1)


def test_constructing_workflow_is_not_reported(
    session, new_user, reported_sites, caplog
):
    """Let tests and services construct workflows in any status."""
    with caplog.at_level(logging.WARNING):
        Workflow(
            id_=uuid4(),
            name="analysis",
            owner_id=new_user.id_,
            reana_specification=[],
            type_="serial",
            status=RunStatus.finished,
        )
    assert "directly at" not in caplog.text


def test_status_marker_is_cleared_after_an_error(
    session, new_user, reported_sites, caplog
):
    """Report a direct assignment that follows a failed marked assignment."""
    workflow = _running_workflow(session, new_user)

    with pytest.raises(RuntimeError):
        with models._marked_status_assignment(workflow):
            raise RuntimeError
    assert models._STATUS_CHANGE_MARKER not in inspect(workflow).info

    with caplog.at_level(logging.WARNING):
        workflow.status = RunStatus.stopped
    assert "directly at" in caplog.text
    session.rollback()


@pytest.mark.parametrize("owner", ["detached", "other session"])
def test_status_change_refuses_workflow_of_another_session(session, new_user, owner):
    """Change nothing when given a workflow that the caller did not lock."""
    workflow = _running_workflow(session, new_user)
    workflow_id = workflow.id_
    other_session = sessionmaker(bind=database.engine)()
    try:
        if owner == "detached":
            session.expunge(workflow)
            stray = workflow
        else:
            stray = other_session.query(Workflow).filter_by(id_=workflow_id).one()
        lock_workflows([workflow_id])

        with pytest.raises(ValueError, match="lock_workflow"):
            change_workflow_status(stray, RunStatus.finished)
        session.commit()
    finally:
        other_session.close()

    stored = session.query(Workflow).filter_by(id_=workflow_id).one()
    assert stored.status == RunStatus.running
    assert _rule_statuses(session, stored) == [WorkspaceRetentionRuleStatus.created]


def test_direct_status_assignment_to_expired_detached_workflow(
    session, new_user, reported_sites, caplog
):
    """Report a direct assignment to a workflow detached after a rollback."""
    workflow = _running_workflow(session, new_user)
    workflow_id = workflow.id_
    session.rollback()
    session.expunge(workflow)

    with caplog.at_level(logging.WARNING):
        workflow.status = RunStatus.queued

    assert f"Status of stored workflow {workflow_id} set to queued" in caplog.text


def test_force_workflow_status_sets_any_status_without_side_effects(
    session, new_user, reported_sites, caplog
):
    """Set any status for a test, without checks, times, warnings or commits."""
    workflow = _running_workflow(session, new_user)

    with caplog.at_level(logging.WARNING):
        force_workflow_status(workflow, RunStatus.queued)
    assert workflow.status == RunStatus.queued
    assert workflow.run_finished_at is None
    assert "directly at" not in caplog.text

    session.rollback()
    session.expire_all()
    assert workflow.status == RunStatus.running
