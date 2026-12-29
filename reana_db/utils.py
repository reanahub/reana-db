# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.
"""REANA-DB utils."""

import calendar
import logging
import os
from datetime import datetime, timedelta
from typing import Optional
from uuid import UUID

from reana_commons.errors import REANAMissingWorkspaceError
from reana_commons.utils import get_disk_usage
from reana_db.config import (
    PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY,
    WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY,
)
from sqlalchemy import func, inspect
from sqlalchemy.orm import defer


def build_workspace_path(user_id, workflow_id=None, workspace_root_path=None):
    """Build user's workspace relative path.

    :param user_id: Owner of the workspace.
    :param workflow_id: Optional parameter, if provided gives the path to the
        workflow workspace instead of just the path to the user workspace.
    :param workspace_root_path: Optional parameter, if provided changes the
        root path under which the workflow workspaces are stored.
    :return: String that represents the workspace absolute path.
        i.e. /var/reana/users/0000/workflows/0034
    """
    from reana_commons.config import DEFAULT_WORKSPACE_PATH, SHARED_VOLUME_PATH

    users_dir = os.path.join("users", str(user_id), "workflows")
    if workspace_root_path:
        workspace_path = workspace_root_path
        # in case shared volume is used in workspace path use the default directory
        if SHARED_VOLUME_PATH in workspace_root_path:
            workspace_path = os.path.join(SHARED_VOLUME_PATH, users_dir)
    else:
        workspace_path = os.path.join(DEFAULT_WORKSPACE_PATH, users_dir)

    if workflow_id:
        workspace_path = os.path.join(workspace_path, str(workflow_id))

    return workspace_path


def split_run_number(run_number):
    """Split run number into major and minor run numbers."""
    run_number = str(run_number)
    if "." in run_number:
        return tuple(map(int, run_number.split(".", maxsplit=1)))
    return int(run_number), 0


def _get_workflow_with_uuid_or_name(
    uuid_or_name, user_uuid, include_shared_workflows=False
):
    """Get Workflow from database with uuid or name.

    :param uuid_or_name: String representing a valid UUIDv4 or valid
        Workflow name. Valid name contains only ASCII alphanumerics.

        Name might be in format 'reana.workflow.123' with arbitrary
        number of dot-delimited substrings, where last substring specifies
        the run number of the workflow this workflow name refers to.

        If name does not contain a valid run number, but it is a valid name,
        workflow with latest run number of all the workflows with this name
        is returned.
    :type uuid_or_name: String
    :param user_uuid: UUID of the workflow's owner.

    :rtype: reana-db.models.Workflow
    """
    from reana_db.database import Session
    from reana_db.models import Workflow

    # Check existence
    if not uuid_or_name:
        raise ValueError("No Workflow was specified.")

    # Check validity
    try:
        uuid_or_name.encode("ascii")
    except UnicodeEncodeError:
        # `workflow_name` contains something else than just ASCII.
        raise ValueError("Workflow name {} is not valid.".format(uuid_or_name))

    # Check if UUIDv4
    try:
        # is_uuid = UUID(uuid_or_name, version=4)
        is_uuid = UUID("{" + uuid_or_name + "}", version=4)
    except (TypeError, ValueError):
        is_uuid = None

    if is_uuid:
        # `uuid_or_name` is an UUIDv4.
        # Search with it since it is expected to be unique.
        return _get_workflow_by_uuid(uuid_or_name, user_uuid, include_shared_workflows)

    else:
        # `uuid_or_name` is not and UUIDv4. Expect it is a name.

        # Expect name might be in format 'reana.workflow.123' with arbitrary
        # number of dot-delimited substring, where last substring specifies
        # the run_number of the workflow this workflow name refers to.

        # Possible candidates for names are e.g. :
        # 'workflow_name' -> ValueError
        # 'workflow.name' -> True, True
        # 'workflow.name.123' -> True, True
        # '123.' -> True, False
        # '' -> ValueError
        # '.123' -> False, True
        # '..' -> False, False
        # '123.12' -> True, True
        # '123.12.' -> True, False

        # Try to split the dot-separated string.
        try:
            workflow_name, run_number = uuid_or_name.split(".", maxsplit=1)
        except ValueError:
            # Couldn't split. Probably not a dot-separated string.
            #  -> Search with `uuid_or_name`
            return _get_workflow_by_name(
                uuid_or_name, user_uuid, include_shared_workflows
            )

        # Check if `run_number` was specified
        if not run_number:
            # No `run_number` specified.
            # -> Search by `workflow_name`
            return _get_workflow_by_name(
                workflow_name, user_uuid, include_shared_workflows
            )

        # `run_number` was specified.
        try:
            run_number_major, run_number_minor = split_run_number(run_number)
        except ValueError:
            # The specified `run_number` is not valid.
            # Assume that this string is the name of
            # the workflow and search with it.
            return _get_workflow_by_name(
                uuid_or_name, user_uuid, include_shared_workflows
            )

        # `run_number` is valid.

        # Search by `run_number_major` and `run_number_minor`, which identify
        # a workflow of an owner. A name refers to the user's own workflows
        # whenever the user has any of that name.
        workflow = (
            Session.query(Workflow)
            .filter(
                Workflow.name == workflow_name,
                Workflow.run_number_major == run_number_major,
                Workflow.run_number_minor == run_number_minor,
                Workflow.owner_id == user_uuid,
            )
            .one_or_none()
        )
        if (
            workflow is None
            and include_shared_workflows
            and not _has_workflow_named(workflow_name, user_uuid)
        ):
            workflow = _get_shared_workflow_by_name(
                workflow_name, user_uuid, (run_number_major, run_number_minor)
            )

        if not workflow:
            raise ValueError(
                f"REANA_WORKON is set to {uuid_or_name}, but "
                "that workflow does not exist. "
                "Please set your REANA_WORKON environment "
                "variable appropriately."
            )

        return workflow


def _has_workflow_named(workflow_name, user_uuid):
    """Return whether the user owns a workflow of this name."""
    from reana_db.database import Session
    from reana_db.models import Workflow

    return (
        Session.query(Workflow.id_)
        .filter(Workflow.name == workflow_name, Workflow.owner_id == user_uuid)
        .first()
        is not None
    )


def _get_shared_workflow_by_name(workflow_name, user_uuid, run_number=None):
    """Return the latest run of a workflow of this name shared with the user.

    Workflows of this name shared by different owners are ambiguous, whatever
    the run number, as each owner numbers their runs separately, so they are
    reported rather than chosen between.

    :param run_number: Optional pair of major and minor run numbers.
    :rtype: reana-db.models.Workflow or None
    """
    from reana_db.database import Session
    from reana_db.models import UserWorkflow, Workflow

    shared_workflows = (
        Session.query(Workflow)
        .join(UserWorkflow, UserWorkflow.workflow_id == Workflow.id_)
        .filter(
            Workflow.name == workflow_name,
            UserWorkflow.user_id == user_uuid,
            UserWorkflow.is_active,
        )
    )
    owners = shared_workflows.with_entities(Workflow.owner_id).distinct().limit(2)
    if len(owners.all()) > 1:
        raise ValueError(
            f"Workflows named {workflow_name} were shared with you by several "
            "users. Please use the workflow ID instead."
        )
    if run_number is not None:
        run_number_major, run_number_minor = run_number
        shared_workflows = shared_workflows.filter(
            Workflow.run_number_major == run_number_major,
            Workflow.run_number_minor == run_number_minor,
        )
    return shared_workflows.order_by(
        Workflow.run_number_major.desc(), Workflow.run_number_minor.desc()
    ).first()


def _get_workflow_by_name(workflow_name, user_uuid, include_shared_workflows=False):
    """From Workflows named as `workflow_name` the latest run_number.

    A name refers to the user's own workflows whenever the user has any of
    that name, and otherwise to the workflows of that name shared with them.

    Only use when you are sure that workflow_name is not UUIDv4.

    :rtype: reana-db.models.Workflow
    """
    from reana_db.database import Session
    from reana_db.models import Workflow

    workflow = (
        Session.query(Workflow)
        .filter(Workflow.name == workflow_name, Workflow.owner_id == user_uuid)
        .order_by(Workflow.run_number_major.desc(), Workflow.run_number_minor.desc())
        .first()
    )
    if workflow is None and include_shared_workflows:
        workflow = _get_shared_workflow_by_name(workflow_name, user_uuid)

    if not workflow:
        raise ValueError(
            "REANA_WORKON is set to {0}, but "
            "that workflow does not exist. "
            "Please set your REANA_WORKON environment "
            "variable appropriately.".format(workflow_name)
        )
    return workflow


def _get_workflow_by_uuid(workflow_uuid, user_uuid, include_shared_workflows=False):
    """Get Workflow with UUIDv4.

    :param workflow_uuid: UUIDv4 of a Workflow.
    :type workflow_uuid: String representing a valid UUIDv4.
    :param user_uuid: UUID of the workflow's owner.

    :rtype: reana-db.models.Workflow
    """
    from reana_db.database import Session
    from reana_db.models import UserWorkflow, Workflow

    if include_shared_workflows:
        workflow = (
            Session.query(Workflow)
            .outerjoin(UserWorkflow, Workflow.id_ == UserWorkflow.workflow_id)
            .filter(
                (Workflow.id_ == workflow_uuid)
                & (
                    (Workflow.owner_id == user_uuid)
                    | ((UserWorkflow.user_id == user_uuid) & UserWorkflow.is_active)
                )
            )
            .first()
        )
    else:
        workflow = (
            Session.query(Workflow)
            .filter(Workflow.id_ == workflow_uuid, Workflow.owner_id == user_uuid)
            .first()
        )

    if not workflow:
        raise ValueError(
            "REANA_WORKON is set to {0}, but "
            "that workflow does not exist. "
            "Please set your REANA_WORKON environment "
            "variable appropriately.".format(workflow_uuid)
        )
    return workflow


class Timer:
    """Timer to time events and log periodic progress."""

    def __init__(self, name=None, total=None, periodic_delta=100) -> None:
        """Initialise new Timer."""
        self.name = name
        self.total = total
        self.periodic_delta = periodic_delta
        self.count = 0
        self.start = datetime.now()

    def elapsed(self) -> float:
        """Elapsed time since the creation of the Timer, in seconds."""
        diff = datetime.now() - self.start
        return diff.total_seconds()

    def estimated_total(self) -> float:
        """Estimated total time, in seconds."""
        if not self.total or not self.count:
            return 0
        return self.elapsed() * self.total / self.count

    def per_event(self) -> float:
        """Time per event, in seconds."""
        if self.count == 0:
            return 0
        return self.elapsed() / self.count

    def log_progress(self) -> None:
        """Log progress of events."""
        progress = ""
        if self.name:
            progress = f"{self.name} "
        progress += f"progress: {self.count}"
        if self.total:
            progress += f"/{self.total}"
        progress += (
            f"  elapsed: {self.elapsed():.3f}s"
            f"  est.total: {self.estimated_total():.3f}s"
            f"  per event: {self.per_event():.3f}s"
        )
        logging.info(progress)

    def log_periodic_progress(self) -> None:
        """Periodically log progress of events.

        Progress is logged periodically after a given amount of events
        and when all the events are completed.
        """
        if self.count != self.total and self.count % self.periodic_delta != 0:
            return
        self.log_progress()

    def count_event(self) -> None:
        """Count a new event."""
        self.count += 1
        self.log_periodic_progress()


def get_default_quota_resource(resource_type):
    """
    Get default quota resource by given resource type.

    :param resource_type: Resource type corresponding to default resource to get.
    :type resource_type: reana_db.models.ResourceType
    """
    from reana_db.config import DEFAULT_QUOTA_RESOURCES
    from reana_db.models import Resource

    if resource_type not in DEFAULT_QUOTA_RESOURCES.keys():
        raise Exception(
            "Default resource of type {} does not exist.".format(resource_type)
        )

    from reana_db.database import Session

    return (
        Session.query(Resource)
        .filter_by(name=DEFAULT_QUOTA_RESOURCES[resource_type])
        .one()
    )


def should_skip_quota_update(resource_type) -> bool:
    """Check if quota updates should be skipped based on the update policy.

    :param resource_type: Resource type of the quota that needs to be updated.
    """
    return (
        resource_type.name not in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY
        and not PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY
    )


def _finish_quota_update(commit: bool) -> None:
    """Commit a quota update, or flush it into the caller's transaction."""
    from reana_db.database import Session

    if commit:
        Session.commit()
    else:
        Session.flush()


def _lock_user_resource(user_id, resource_id):
    """Lock and reload the quota usage row of a user, if it exists.

    The row stays locked until the transaction ends, so that concurrent
    updates of the same user total are applied one after the other.
    """
    from reana_db.database import Session
    from reana_db.models import UserResource

    return (
        Session.query(UserResource)
        .filter_by(user_id=user_id, resource_id=resource_id)
        .with_for_update(key_share=True)
        .populate_existing()
        .one_or_none()
    )


def _lock_workflow_resource(workflow_id, resource_id):
    """Lock and reload the quota usage row of a workflow, if it exists.

    A missing row cannot be locked, so lock the workflow row first and look
    again; this serialises concurrent writers that would create the row.
    """
    from reana_db.database import Session
    from reana_db.models import Workflow, WorkflowResource

    def _query():
        return (
            Session.query(WorkflowResource)
            .filter_by(workflow_id=workflow_id, resource_id=resource_id)
            .with_for_update(key_share=True)
            .populate_existing()
            .one_or_none()
        )

    workflow_resource = _query()
    if workflow_resource is None:
        (
            Session.query(Workflow.id_)
            .filter(Workflow.id_ == workflow_id)
            .with_for_update(key_share=True)
            .one_or_none()
        )
        workflow_resource = _query()
    return workflow_resource


def update_users_disk_quota(
    user=None,
    bytes_to_sum: Optional[int] = None,
    override_policy_checks: bool = False,
    commit: bool = True,
) -> None:
    """Update users disk quota usage.

    User disk quota usage will be calculated from the individual workflow disk quota
    usage numbers, so this function should be typically called only after
    ``update_workflows_disk_quota()``.

    :param user: User whose disk quota will be updated. If None, applies to all users.
    :param bytes_to_sum: Amount of bytes to sum to user disk quota,
        if None, `du` will be used to recalculate it.

    :type user: reana_db.models.User
    :type bytes_to_sum: int

    :param override_policy_checks: Whether to update the disk quota without checking the
        update policy.
    :param commit: Whether to commit each user's update; if False, flush it into
        the caller's transaction, which keeps the user rows locked until it ends.
    """
    from reana_db.database import Session
    from reana_db.models import (
        ResourceType,
        User,
        Workflow,
        WorkflowResource,
    )

    if not override_policy_checks and should_skip_quota_update(ResourceType.disk):
        return

    disk_resource = get_default_quota_resource(ResourceType.disk.name)

    users = [user] if user else Session.query(User).all()
    timer = Timer("User disk quota usage update", total=len(users))
    for u in users:
        user_resource_quota = _lock_user_resource(u.id_, disk_resource.id_)
        if user_resource_quota is None:
            raise Exception(f"User {u.id_} has no disk quota.")
        if bytes_to_sum is not None:
            updated_quota_usage = user_resource_quota.quota_used + bytes_to_sum
            if updated_quota_usage < 0:
                logging.warning(
                    f"Disk quota consumption of user {u.id_} would become negative: "
                    f"{user_resource_quota.quota_used} [original usage] + {bytes_to_sum} [delta] "
                    f"-> {updated_quota_usage} [new usage]. Setting the new usage to zero."
                )
                user_resource_quota.quota_used = 0
            else:
                user_resource_quota.quota_used = updated_quota_usage
        else:
            # get the size of each workspace of each workflow of the given user
            size_per_workspace = (
                Session.query(
                    Workflow.workspace_path,
                    func.max(WorkflowResource.quota_used).label("quota_used"),
                )
                .filter(WorkflowResource.workflow_id == Workflow.id_)
                .filter(WorkflowResource.resource_id == disk_resource.id_)
                .filter(Workflow.owner_id == u.id_)
                # multiple workflows might have the same workspace path, so the query groups
                # by `workspace_path` in order to consider each workspace only once
                .group_by(Workflow.workspace_path)
                .subquery()
            )
            disk_usage_bytes = Session.query(
                func.sum(size_per_workspace.c.quota_used)
            ).scalar()
            if not disk_usage_bytes:
                disk_usage_bytes = 0
            user_resource_quota.quota_used = disk_usage_bytes
        _finish_quota_update(commit)
        timer.count_event()


def update_workflow_cpu_quota(
    workflow, override_policy_checks: bool = False, commit: bool = True
) -> int:
    """Update workflow CPU quota based on started and finished/stopped times.

    :param override_policy_checks: Whether to update the CPU quota without checking
        the update policy.
    :param commit: Whether to commit the update; if False, flush it into the
        caller's transaction, which keeps the workflow row locked until it ends.
    :return: Workflow running time in milliseconds if workflow has terminated, else 0.
    """
    from reana_db.database import Session
    from reana_db.models import ResourceType, WorkflowResource

    if not override_policy_checks and should_skip_quota_update(ResourceType.cpu):
        return 0

    cpu_resource = get_default_quota_resource(ResourceType.cpu.name)

    cpu_milliseconds = _get_accounted_workflow_cpu_milliseconds(workflow)

    if cpu_milliseconds:
        # WorkflowResource might exist already if the cluster
        # follows a combined termination + periodic policy (eg. created
        # by the status listener, revisited by the cronjob)
        workflow_resource = _lock_workflow_resource(workflow.id_, cpu_resource.id_)
        if workflow_resource:
            workflow_resource.quota_used = cpu_milliseconds
        else:
            workflow_resource = WorkflowResource(
                workflow_id=workflow.id_,
                resource_id=cpu_resource.id_,
                quota_used=cpu_milliseconds,
            )
            Session.add(workflow_resource)
        _finish_quota_update(commit)
        return cpu_milliseconds
    return 0


def _get_accounted_workflow_cpu_milliseconds(
    workflow, quota_period_start_at=None
) -> int:
    """Return workflow CPU usage in milliseconds.

    If quota_period_start_at is provided, the accounted CPU time is clipped
    so that only the portion inside the active quota window is counted.
    """
    terminated_at = workflow.run_finished_at or workflow.run_stopped_at

    if not workflow.run_started_at or not terminated_at:
        return 0

    effective_start_at = workflow.run_started_at
    if quota_period_start_at:
        effective_start_at = max(effective_start_at, quota_period_start_at)

    if terminated_at <= effective_start_at:
        return 0

    cpu_time = terminated_at - effective_start_at
    return int(cpu_time.total_seconds() * 1000)


def _add_months(dt: datetime, months: int) -> datetime:
    """Add whole months to a datetime while preserving time of day."""
    year = dt.year + (dt.month - 1 + months) // 12
    month = (dt.month - 1 + months) % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def get_current_quota_period_start_at(
    reference_start_at: Optional[datetime],
    quota_period_months: Optional[int],
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Calculate current quota period start from a reference datetime."""
    if not reference_start_at or not quota_period_months:
        return None

    now = now or datetime.utcnow()
    period_start_at = reference_start_at
    while now >= _add_months(period_start_at, quota_period_months):
        period_start_at = _add_months(period_start_at, quota_period_months)
    return period_start_at


def _get_current_user_cpu_quota_period_start_at(
    user_resource_quota, now: Optional[datetime] = None
) -> Optional[datetime]:
    """Return the current CPU quota period start for a user resource."""
    if not user_resource_quota.quota_period_months:
        return None

    now = now or datetime.utcnow()
    period_months = user_resource_quota.quota_period_months

    # Treat the stored value as the last known active window start and advance it
    # until it reaches the current window. If the value is not set yet, derive the
    # first window from the account creation time.
    reference_start_at = user_resource_quota.quota_period_start_at
    if not reference_start_at:
        reference_start_at = user_resource_quota.user.created
    if not reference_start_at:
        return None

    return get_current_quota_period_start_at(reference_start_at, period_months, now)


def _advance_user_cpu_quota_period_if_needed(
    user_resource_quota, now: Optional[datetime] = None
) -> bool:
    """Advance the user's CPU quota period until it reaches the current window.

    Returns True if the active period start changed, otherwise False.
    """
    if not user_resource_quota.quota_period_months:
        return False

    now = now or datetime.utcnow()
    current_period_start_at = _get_current_user_cpu_quota_period_start_at(
        user_resource_quota, now=now
    )

    if not current_period_start_at:
        return False

    original_period_start_at = user_resource_quota.quota_period_start_at
    if original_period_start_at == current_period_start_at:
        return False

    user_resource_quota.quota_period_start_at = current_period_start_at
    logging.info(
        "Set current CPU quota period for user %s from %s to %s",
        user_resource_quota.user_id,
        original_period_start_at,
        current_period_start_at,
    )
    return True


def update_workflows_cpu_quota(override_policy_checks: bool = False) -> None:
    """Update the CPU quotas of all workflows in a more efficient way."""
    from reana_db.database import Session
    from reana_db.models import Workflow

    # logs and reana_specification are not loaded to avoid consuming
    # huge amounts of memory
    workflows = (
        Session.query(Workflow)
        .options(defer(Workflow.logs), defer(Workflow.reana_specification))
        .all()
    )
    # We expunge all the workflows, as they will not be modified when updating the quotas.
    # This makes `Session.commit()` much faster
    for workflow in workflows:
        Session.expunge(workflow)
    timer = Timer("Workflow CPU quota usage update", total=len(workflows))
    for workflow in workflows:
        update_workflow_cpu_quota(
            workflow, override_policy_checks=override_policy_checks
        )
        timer.count_event()


def update_users_cpu_quota(
    user=None, override_policy_checks: bool = False, commit: bool = True
) -> None:
    """Update users CPU quota usage.

    For users with periodic CPU enabled, advance the active quota
    window if needed and then calculate the CPU usage inside the current window.
    For legacy users, calculate CPU usage from lifetime workflow CPU quotas.

    :param user: User whose CPU quota will be updated. If None, applies to all users.
    :type user: reana_db.models.User
    :param override_policy_checks: Whether to update the CPU quota without checking
        the update policy.
    :param commit: Whether to commit each user's update; if False, flush it into
        the caller's transaction, which keeps the user rows locked until it ends.
    """
    from reana_db.database import Session
    from reana_db.models import (
        ResourceType,
        UserResource,
        Workflow,
        WorkflowResource,
    )

    if not override_policy_checks and should_skip_quota_update(ResourceType.cpu):
        return

    cpu_resource = get_default_quota_resource(ResourceType.cpu.name)

    # Drive maintenance from the CPU quota rows themselves. Only accounts that
    # actually hold a CPU quota need updating, and every account (linked or
    # not yet linked to an identity) has a ``UserResource`` row -- so this
    # avoids a full ``user_`` table scan and one quota lookup per account.
    # ``UserResource.user_id`` is all the per-user identity the loop needs,
    # so no ``User`` row is materialised. Each row is locked and reloaded only
    # when its turn comes, since every commit releases the locks.
    quota_query = Session.query(UserResource.user_id).filter_by(
        resource_id=cpu_resource.id_
    )
    if user:
        quota_query = quota_query.filter_by(user_id=user.id_)
    owner_ids = [row.user_id for row in quota_query.all()]

    timer_user = Timer("User CPU quota usage update", total=len(owner_ids))
    for owner_id in owner_ids:
        user_resource_quota = _lock_user_resource(owner_id, cpu_resource.id_)
        if user_resource_quota is None:
            timer_user.count_event()
            continue

        _advance_user_cpu_quota_period_if_needed(user_resource_quota)

        quota_period_start_at = _get_current_user_cpu_quota_period_start_at(
            user_resource_quota
        )

        if quota_period_start_at:
            # Read the times as columns rather than as workflow instances,
            # which the session may have loaded before another transaction
            # ended the workflow.
            workflows = (
                Session.query(
                    Workflow.run_started_at,
                    Workflow.run_finished_at,
                    Workflow.run_stopped_at,
                )
                .filter_by(owner_id=owner_id)
                .all()
            )
            cpu_milliseconds = sum(
                _get_accounted_workflow_cpu_milliseconds(
                    workflow,
                    quota_period_start_at=quota_period_start_at,
                )
                for workflow in workflows
            )
        else:
            cpu_milliseconds = (
                Session.query(func.sum(WorkflowResource.quota_used))
                .filter(WorkflowResource.resource_id == cpu_resource.id_)
                .join(Workflow, WorkflowResource.workflow_id == Workflow.id_)
                .filter(Workflow.owner_id == owner_id)
                .scalar()
            )

            if not cpu_milliseconds:
                cpu_milliseconds = 0
        user_resource_quota.quota_used = cpu_milliseconds
        _finish_quota_update(commit)
        timer_user.count_event()


def update_workspace_retention_rules(rules, status, commit: bool = True) -> None:
    """Update workspace retention rules status.

    :param rules: Workspace retention rules that need to be updated
    :param status: Status accoring which retention rules need to be updated
    :param commit: Whether to commit the database transaction

    :type rules: reana_db.models.WorkspaceRetentionRule
    :type status: reana_db.models.WorkspaceRetentionRuleStatus
    """
    from reana_db.database import Session
    from reana_db.models import WorkspaceRetentionRuleStatus

    if not commit:
        # The scoped session intentionally disables autoflush. Deferred status
        # changes are caller-owned transactions, so make any rules/workflows
        # staged by earlier helper calls visible to the query without committing
        # them. A later rollback still removes every flushed change atomically.
        Session.flush()
    for rule in rules:
        if rule.status == status:
            continue
        if not rule.can_transition_to(status):
            raise Exception(
                f"Cannot transition workspace retention rule {rule.id_} "
                f"from status {rule.status} to {status}."
            )
        if status == WorkspaceRetentionRuleStatus.inactive:
            rule.apply_on = None
        if status == WorkspaceRetentionRuleStatus.active:
            rule.apply_on = datetime.today().replace(
                hour=23, minute=59, second=59
            ) + timedelta(days=rule.retention_days)
        rule.status = status
        Session.add(rule)
    if commit:
        Session.commit()


def lock_workflows(workflow_ids):
    """Lock and reload workflows for a status change, in a consistent order.

    The rows stay locked until the transaction ends. Lock the workflows before
    staging any other change on them, since reloading discards changes that
    have not been flushed yet.

    :param workflow_ids: UUIDs of the workflows to lock.
    :return: The locked workflows found, ordered by UUID.
    """
    from reana_db.database import Session
    from reana_db.models import Workflow

    workflow_ids = list(workflow_ids)
    if not workflow_ids:
        return []
    return (
        Session.query(Workflow)
        .filter(Workflow.id_.in_(workflow_ids))
        .order_by(Workflow.id_)
        .with_for_update(key_share=True)
        .populate_existing()
        .all()
    )


def lock_workflow(workflow):
    """Lock and reload a workflow for a status change.

    See :func:`lock_workflows`.

    :param workflow: Workflow to lock.
    :return: The locked workflow.
    """
    from reana_db.database import Session
    from reana_db.models import Workflow

    return (
        Session.query(Workflow)
        .filter(Workflow.id_ == workflow.id_)
        .with_for_update(key_share=True)
        .populate_existing()
        .one()
    )


def measure_termination_disk_usage(workflow) -> Optional[int]:
    """Measure a workspace for the disk quota update when a workflow ends.

    Measure before locking the workflow, and pass the result to
    :func:`change_workflow_status` as ``disk_bytes``.

    :param workflow: Workflow whose workspace to measure.
    :return: Disk usage in bytes, or None if the termination quota update policy
        does not include disk or if the measurement fails.
    """
    from reana_db.models import ResourceType

    if ResourceType.disk.name not in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY:
        return None
    try:
        return get_disk_usage_or_zero(
            workflow.workspace_path, override_policy_checks=True
        )
    except Exception:
        logging.exception(
            f"Could not measure the workspace of workflow {workflow.id_}; "
            "its disk quota is not updated."
        )
        return None


def _update_quotas_in_savepoint(resource_name, workflow, update) -> None:
    """Run a quota update in a savepoint, logging and undoing it if it fails."""
    from reana_db.database import Session

    try:
        with Session.begin_nested():
            update()
    except Exception:
        logging.exception(
            f"Could not update the {resource_name} quota of workflow "
            f"{workflow.id_}; the status change is kept."
        )


def change_workflow_status(
    workflow,
    status,
    *,
    allowed_from=None,
    terminated_at: Optional[datetime] = None,
    disk_bytes: Optional[int] = None,
) -> bool:
    """Change the status of a locked workflow in the caller's transaction.

    Lock the workflow first with :func:`lock_workflow` or
    :func:`lock_workflows`. The new status, its start or end time and the
    activated workspace retention rules are flushed but not committed, so that
    the caller commits or rolls them back together with its own changes.

    When the workflow ends, the CPU and disk quotas named in the termination
    quota update policy are updated in the same transaction, each in a
    savepoint: a failed quota update is logged and undone, and the status
    change stays. The disk quota is updated only when ``disk_bytes`` is given;
    see :func:`measure_termination_disk_usage`.

    :param workflow: Workflow to change, locked in the current transaction.
    :param status: New status.
    :param allowed_from: Statuses from which the change is allowed, for
        operations with their own rules such as starting a workflow; by
        default, the allowed workflow status transitions apply.
    :param terminated_at: End time of a finished, failed or stopped workflow,
        stored as its finish time, and also as its stop time when stopped; by
        default, the current time.
    :param disk_bytes: Disk usage of the workspace in bytes, measured before
        locking the workflow.
    :return: Whether the status changed. Setting the current status again, such
        as ``running`` for a progress update, changes nothing.
    :raises reana_db.models.WorkflowStatusTransitionError: If the change is not
        allowed.
    :raises ValueError: If the workflow does not belong to the current session.
    """
    from reana_db.database import Session
    from reana_db.models import (
        ResourceType,
        RunStatus,
        WorkflowStatusTransitionError,
        _marked_status_assignment,
    )

    state = inspect(workflow)
    if not state.persistent or state.session is not Session():
        raise ValueError(
            "Use the locked workflow returned by lock_workflow() or "
            "lock_workflows()."
        )

    current_status = workflow.status
    if allowed_from is not None:
        allowed = current_status in allowed_from
    else:
        allowed = workflow.can_transition_to(status)
    if not allowed:
        raise WorkflowStatusTransitionError(
            f"Workflow {workflow.id_} cannot change from status "
            f"{current_status.name} to {status.name}."
        )
    if status == current_status:
        return False

    with _marked_status_assignment(workflow):
        workflow.status = status
    now = datetime.now()
    if status in [RunStatus.finished, RunStatus.failed, RunStatus.stopped]:
        workflow.run_finished_at = terminated_at or now
        if status == RunStatus.stopped:
            workflow.run_stopped_at = workflow.run_finished_at
    elif status == RunStatus.running:
        workflow.run_started_at = now
    if status in [RunStatus.finished, RunStatus.failed]:
        workflow.activate_workspace_retention_rules(commit=False)
    Session.flush()

    if status in [RunStatus.finished, RunStatus.failed, RunStatus.stopped]:
        if ResourceType.cpu.name in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY:
            _update_quotas_in_savepoint(
                "CPU",
                workflow,
                lambda: (
                    update_workflow_cpu_quota(workflow, commit=False),
                    update_users_cpu_quota(user=workflow.owner, commit=False),
                ),
            )
        if (
            ResourceType.disk.name in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY
            and disk_bytes is not None
        ):
            _update_quotas_in_savepoint(
                "disk",
                workflow,
                lambda: (
                    store_workflow_disk_quota(
                        workflow, disk_bytes=disk_bytes, commit=False
                    ),
                    update_users_disk_quota(user=workflow.owner, commit=False),
                ),
            )
    return True


def get_disk_usage_or_zero(workspace_path, override_policy_checks: bool = False) -> int:
    """Get disk usage for the workspace if exists, zero if not."""
    from reana_db.models import ResourceType

    if (
        not override_policy_checks
        and ResourceType.disk.name not in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY
        and not PERIODIC_RESOURCE_QUOTA_UPDATE_POLICY
    ):
        return 0

    try:
        disk_bytes = get_disk_usage(workspace_path, summarize=True)
        return int(disk_bytes[0]["size"]["raw"])
    except REANAMissingWorkspaceError:
        return 0


def store_workflow_disk_quota(
    workflow,
    bytes_to_sum: Optional[int] = None,
    override_policy_checks: bool = False,
    commit: bool = True,
    disk_bytes: Optional[int] = None,
):
    """
    Update or create disk workflow resource.

    The workspace is measured, when needed, before the workflow's quota row is
    locked, so that a long measurement does not block other updates.

    :param workflow: Workflow whose disk resource usage must be calculated.
    :param bytes_to_sum: Amount of bytes to sum to workflow disk quota,
        if None, `du` will be used to recalculate it.
    :param disk_bytes: Disk usage of the workspace in bytes, measured by the
        caller, to store as it is instead of measuring the workspace.

    :type workflow: reana_db.models.Workflow
    :type bytes_to_sum: int
    :type disk_bytes: int

    :param override_policy_checks: Whether to update the disk quota without checking the
        update policy.
    :param commit: Whether to commit the update; if False, flush it into the
        caller's transaction, which keeps the workflow row locked until it ends.
    """
    from reana_db.database import Session
    from reana_db.models import ResourceType, WorkflowResource

    if bytes_to_sum is not None and disk_bytes is not None:
        raise ValueError("Pass either bytes_to_sum or disk_bytes, not both.")

    if not override_policy_checks and should_skip_quota_update(ResourceType.disk):
        return

    disk_resource = get_default_quota_resource(ResourceType.disk.name)

    def _measure():
        return get_disk_usage_or_zero(
            workflow.workspace_path,
            override_policy_checks=override_policy_checks,
        )

    # A new quota row starts from the measured usage, also for a delta.
    if disk_bytes is None and (
        bytes_to_sum is None
        or Session.query(WorkflowResource)
        .filter_by(workflow_id=workflow.id_, resource_id=disk_resource.id_)
        .one_or_none()
        is None
    ):
        disk_bytes = _measure()

    workflow_resource = _lock_workflow_resource(workflow.id_, disk_resource.id_)

    if workflow_resource:
        if bytes_to_sum is not None:
            updated_quota_usage = workflow_resource.quota_used + bytes_to_sum
            if updated_quota_usage < 0:
                logging.warning(
                    f"Disk quota consumption of workflow {workflow.id_} would become negative: "
                    f"{workflow_resource.quota_used} [original usage] + {bytes_to_sum} [delta] "
                    f"-> {updated_quota_usage} [new usage]. Setting the new usage to zero."
                )
                workflow_resource.quota_used = 0
            else:
                workflow_resource.quota_used = updated_quota_usage
        else:
            workflow_resource.quota_used = disk_bytes
    else:
        workflow_resource = WorkflowResource(
            workflow_id=workflow.id_,
            resource_id=disk_resource.id_,
            quota_used=disk_bytes if disk_bytes is not None else _measure(),
        )
        Session.add(workflow_resource)
    _finish_quota_update(commit)

    return workflow_resource


def update_workflows_disk_quota(override_policy_checks: bool = False) -> None:
    """Update the disk quotas of all workflows in a more efficient way."""
    from reana_db.database import Session
    from reana_db.models import Workflow

    # logs and reana_specification are not loaded to avoid consuming
    # huge amounts of memory
    workflows = (
        Session.query(Workflow)
        .options(defer(Workflow.logs), defer(Workflow.reana_specification))
        .all()
    )
    # We expunge all the workflows, as they will not be modified when updating the quotas.
    # This makes `Session.commit()` much faster
    for workflow in workflows:
        Session.expunge(workflow)
    timer = Timer("Workflow disk quota usage update", total=len(workflows))
    for workflow in workflows:
        store_workflow_disk_quota(
            workflow, override_policy_checks=override_policy_checks
        )
        timer.count_event()


def change_key_encrypted_columns(old_key, _after_ids_fetched=None):
    """Re-encrypt database columns with new secret key.

    REANA should be already deployed with the new secret key in `REANA_SECRET_KEY`.
    The old key is needed to decrypt the database and is passed as parameter.

    Retry-safe under mixed-key state: a live server process (already running
    with the new key) may write a secret *after* the new key was deployed but
    *before* this rotation reaches that row -- that row is then already
    encrypted under ``new_key``. Each value is read by trying ``old_key``
    first; a value that fails to decrypt under ``old_key`` but succeeds under
    ``new_key`` was already correctly rotated by that concurrent writer and is
    skipped silently (not re-encrypted, not an error). Only a value that
    fails to decrypt under *both* keys is a genuine problem, and raises.
    Re-running this function against the same database is therefore always
    safe, including while reana-server keeps writing new secrets under
    ``new_key`` throughout the rotation window. Each value is selected with
    ``FOR UPDATE`` before it is decrypted and rewritten. This prevents a
    concurrent new-key write from landing between the old-key read and the
    rotation update and then being overwritten by stale plaintext. Locks are
    held until the single rotation transaction commits.

    Reads one row at a time (rather than one bulk query per table) so each
    row's decrypt failure can be handled individually -- an accepted O(n)
    round-trip cost for this rare, operator-invoked admin operation, traded
    for retry-safety.

    :param _after_ids_fetched: private test hook, invoked with no arguments
        once the row ids to rotate have been fetched, before any row's
        value is read. Used by tests to deterministically interleave a
        concurrent write with this function's per-row reads; production
        callers must not pass it.
    :raises RuntimeError: when a row cannot be decrypted with either
        ``old_key`` or ``new_key``. This is not the expected mid-rotation
        race (that case is handled transparently, see above) -- it means the
        stored value doesn't match either key at all, e.g. genuine data
        corruption or a third, unrelated key. Investigate before retrying.
    """
    from sqlalchemy_utils.types.encrypted.padding import InvalidPaddingError
    from sqlalchemy_utils.types.encrypted.encrypted_type import InvalidCiphertextError

    from reana_db.database import Session
    from reana_db.models import InteractiveSession, User
    from reana_db import config

    new_key = config.DB_SECRET_KEY
    decrypt_errors = (
        InvalidCiphertextError,
        InvalidPaddingError,
    )

    def _read_value_under_key(key, value_column, id_column, id_value):
        """Read one row's ``value_column`` with ``config.DB_SECRET_KEY=key``."""
        config.DB_SECRET_KEY = key
        try:
            value = (
                Session.query(value_column)
                .filter(id_column == id_value)
                .with_for_update()
                .scalar()
            )
            Session.expunge_all()
            return value
        finally:
            config.DB_SECRET_KEY = new_key

    def _rotate_rows(model, id_column, value_column, id_values):
        """Re-encrypt ``value_column`` under ``new_key`` for each id.

        Rows that fail to decrypt under ``old_key`` but succeed under
        ``new_key`` were already rotated by a concurrent writer and are left
        untouched. Rows that fail under both keys raise ``RuntimeError``.
        """
        for id_value in id_values:
            try:
                value = _read_value_under_key(
                    old_key, value_column, id_column, id_value
                )
            except decrypt_errors:
                try:
                    _read_value_under_key(new_key, value_column, id_column, id_value)
                except decrypt_errors as error:
                    raise RuntimeError(
                        f"Could not decrypt {model.__name__} row {id_value} "
                        "with either the old or the new key. This is not "
                        "the expected mid-rotation race (a row fully "
                        "written under the new key decrypts fine under the "
                        "new key) -- it indicates genuine data corruption "
                        "or an unrelated key. Investigate before retrying."
                    ) from error
                # Already re-encrypted under new_key by a concurrent writer.
                continue
            Session.query(model).filter(id_column == id_value).update(
                {value_column.key: value}
            )

    webhook_secret_ids = [
        row.id_
        for row in Session.query(User.id_)
        .filter(User.gitlab_webhook_secret.isnot(None))
        .all()
    ]
    interactive_session_ids = [
        row.id_
        for row in Session.query(InteractiveSession.id_)
        .filter(InteractiveSession.session_secret.isnot(None))
        .all()
    ]
    Session.expunge_all()

    if _after_ids_fetched is not None:
        _after_ids_fetched()

    try:
        _rotate_rows(User, User.id_, User.gitlab_webhook_secret, webhook_secret_ids)
        _rotate_rows(
            InteractiveSession,
            InteractiveSession.id_,
            InteractiveSession.session_secret,
            interactive_session_ids,
        )
    except BaseException:
        # Undo any bulk .update() already queued by an earlier, successful
        # _rotate_rows() call in this same pass -- otherwise a genuine
        # decrypt failure on e.g. session_secret would leave the
        # already-rotated gitlab_webhook_secret rows uncommitted-but-pending
        # in the Session, ready to be silently persisted by an unrelated
        # later commit() on the same Session.
        Session.rollback()
        raise
    finally:
        config.DB_SECRET_KEY = new_key
    Session.commit()
