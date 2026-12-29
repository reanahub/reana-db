# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Models for REANA Components."""

from __future__ import absolute_import

import enum
import logging
import math
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time
from functools import reduce
from typing import Dict, List, Tuple

from reana_commons.config import (
    MQ_MAX_PRIORITY,
    get_concurrent_workflows_cap,
    REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES,
    WORKFLOW_TIME_FORMAT,
)
from reana_commons.errors import REANAValidationError
from reana_commons.utils import get_disk_usage

from reana_db import secrets
from reana_db.config import (
    DEFAULT_QUOTA_LIMITS,
    DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS,
    DEFAULT_QUOTA_RESOURCES,
    WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY,
)
from reana_db.utils import (
    build_workspace_path,
    get_current_quota_period_start_at,
    store_workflow_disk_quota,
    split_run_number,
    update_users_cpu_quota,
    update_users_disk_quota,
    update_workflow_cpu_quota,
    update_workspace_retention_rules,
)
import sqlalchemy
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    or_,
    text,
)
from sqlalchemy.orm import declarative_base
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import relationship, backref
from sqlalchemy_utils import JSONType, UUIDType
from sqlalchemy_utils.models import Timestamp
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError

convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
"""Constraint naming convention."""

metadata_obj = MetaData(naming_convention=convention)

Base = declarative_base(metadata=metadata_obj)


def generate_uuid():
    """Generate new uuid."""
    return str(uuid.uuid4())


class QuotaBase:
    """Quota base functionality."""

    def _get_quota_by_type(self, resource_type):
        """Aggregate quota usage by resource type."""

        def _get_health_status(usage, limit):
            """Calculate quota health status."""
            health = QuotaHealth.healthy
            if limit:
                percentage = usage / limit * 100
                if percentage >= 80:
                    if percentage >= 100:
                        health = QuotaHealth.critical
                    else:
                        health = QuotaHealth.warning
            return health.name

        quota_usage = 0
        quota_limit = 0
        unit = None

        for resource in self.resources:
            if resource.resource.type_ == resource_type:
                # make sure that all resources of the same type use the same units
                if unit and unit != resource.resource.unit:
                    raise Exception(
                        "Error while calculating quota usage. Not all "
                        "resources of resource type {} use "
                        "the same units.".format(resource_type)
                    )
                unit = resource.resource.unit
                quota_usage += resource.quota_used
                if hasattr(resource, "quota_limit"):
                    quota_limit += resource.quota_limit

        usage_dict = {
            "usage": {
                "raw": quota_usage,
                "human_readable": ResourceUnit.human_readable_unit(unit, quota_usage),
            }
        }
        if quota_limit:
            usage_dict["limit"] = {
                "raw": quota_limit,
                "human_readable": ResourceUnit.human_readable_unit(unit, quota_limit),
            }
            usage_dict["health"] = _get_health_status(quota_usage, quota_limit)

        return usage_dict

    def get_quota_usage(self):
        """Get quota usage information."""
        used_resource_types = set(res.resource.type_ for res in self.resources)
        return {
            resource_type.name: self._get_quota_by_type(resource_type)
            for resource_type in used_resource_types
        }


class User(Base, Timestamp, QuotaBase):
    """User table."""

    __tablename__ = "user_"
    __table_args__ = (
        CheckConstraint(
            "(idp_issuer IS NULL) = (idp_subject IS NULL)",
            name="idp_identity_complete",
        ),
        UniqueConstraint("idp_issuer", "idp_subject", name="uq_user__idp_identity"),
        CheckConstraint(
            "(gitlab_webhook_secret IS NULL) = "
            "(gitlab_webhook_secret_digest IS NULL)",
            name="gitlab_webhook_secret_complete",
        ),
        UniqueConstraint(
            "gitlab_webhook_secret_digest",
            name="uq_user__gitlab_webhook_secret_digest",
        ),
        {"schema": "__reana"},
    )

    id_ = Column(UUIDType, primary_key=True, unique=True, default=generate_uuid)
    email = Column(String(length=255), unique=True, primary_key=True)
    full_name = Column(String(length=255))
    username = Column(String(length=255))
    idp_issuer = Column(String(length=255))
    idp_subject = Column(String(length=255))
    _gitlab_webhook_secret = secrets.bearer_secret_column(name="gitlab_webhook_secret")
    gitlab_webhook_secret_digest = secrets.lookup_digest_column()
    """Per-user secret used to authenticate incoming GitLab webhooks."""
    gitlab_webhook_secret_expires_at = Column(DateTime)
    """Time after which the delegated GitLab webhook secret is rejected."""
    last_active_on = Column(Date)
    """UTC date of the user's latest authenticated request, if known."""
    workflows = relationship("Workflow", backref="owner")
    workflows_shared_with_me = relationship(
        "Workflow",
        secondary="__reana.user_workflow",
        backref="users_it_is_shared_with",
        viewonly=True,
        sync_backref=False,
    )
    audit_logs = relationship("AuditLog", backref="user_")

    @hybrid_property
    def gitlab_webhook_secret(self):
        """Return the decrypted GitLab webhook secret."""
        return self._gitlab_webhook_secret

    @gitlab_webhook_secret.setter
    def gitlab_webhook_secret(self, value):
        """Store a webhook secret and maintain its independent lookup digest."""
        self._gitlab_webhook_secret = value
        self.gitlab_webhook_secret_digest = secrets.compute_lookup_digest(value)

    @gitlab_webhook_secret.expression
    def gitlab_webhook_secret(cls):
        """Expose the encrypted column for null checks and key rotation only."""
        return cls._gitlab_webhook_secret

    def __init__(self, **kwargs):
        """Initialize user model."""
        for k, v in kwargs.items():
            setattr(self, k, v)
        self.initialize_user_quota_limits()

    def get_user_workspace(self):
        """Build user's workspace directory path.

        :return: Path to the user's workspace directory.
        """
        return build_workspace_path(self.id_)

    def log_action(self, action, details=None):
        """Create audit log entry for the user.

        :param action: Type of action.
        :type action: AuditLogAction
        :param details: JSON field containing action details.
        """
        from .database import Session

        audit_log = AuditLog(user_id=self.id_, action=action, details=details)
        Session.add(audit_log)
        Session.commit()
        return audit_log

    def initialize_user_quota_limits(self):
        """Initialize user quota limits."""
        from .database import Session

        resources = Session.query(Resource).all()
        for resource in resources:
            quota_period_months = None
            quota_period_start_at = None

            if (
                resource.type_ == ResourceType.cpu
                and DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS
            ):
                quota_period_months = DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS
                account_created_at = self.created or datetime.utcnow()
                quota_period_start_at = get_current_quota_period_start_at(
                    reference_start_at=account_created_at,
                    quota_period_months=DEFAULT_QUOTA_CPU_PERIOD_RESET_MONTHS,
                )

            self.resources.append(
                UserResource(
                    user_id=self.id_,
                    resource_id=resource.id_,
                    quota_limit=DEFAULT_QUOTA_LIMITS[resource.type_.name],
                    quota_used=0,
                    quota_period_months=quota_period_months,
                    quota_period_start_at=quota_period_start_at,
                )
            )

    def has_exceeded_quota(self):
        """Get whether user has exceeded the quota of any resource."""
        return any(
            r.quota_limit != 0 and r.quota_used >= r.quota_limit for r in self.resources
        )

    def get_workflow_overload_priority(self):
        """Get priority factor based on the number of current workflows ``running``.

        The factor is computed against the same per-backend population the
        scheduler uses to admit workflows (see
        ``Workflow.count_active_per_backend`` and
        ``check_concurrent_workflows_limit``): the user's utilisation is taken as
        the worst per-resource ratio across all compute-backend caps and the Dask
        cap, so a user saturating any single capped resource is deprioritised.
        """
        running_counts = Workflow.count_active_per_backend(owner_id=self.id_)

        def ratio(resource, num_running):
            cap = get_concurrent_workflows_cap(resource)
            # A cap of zero means the resource is closed, so any workflow the
            # user holds on it is already over the limit. Skipping zero caps
            # here would instead leave such a user at full priority, which the
            # scheduler would then immediately contradict.
            if cap == 0:
                return 1 if num_running else 0
            return num_running / cap

        max_ratio = max(
            (
                ratio(resource, num_running)
                for resource, num_running in running_counts.items()
            ),
            default=0,
        )
        if max_ratio >= 1:
            return 0.1
        # we reduce the 10% (* 0.9) to avoid getting a 0 multiplier factor when
        # the user is exactly at a cap, thus taking into account workflow
        # complexity when workflows are requeued.
        priority = round(1 - max_ratio * 0.9, 2)
        return priority

    def __repr__(self):
        """User string representation."""
        return "<User %r>" % self.id_


class CleanUpDependingOnStatusMixin:
    """Mixin to determine whether to clean up jobs for REANA status enums."""

    @classmethod
    def should_cleanup_job(cls, job_status):
        """Determine if a job/workflow should be cleaned up depending on its status."""
        job_status_name = (
            job_status.name if isinstance(job_status, enum.Enum) else job_status
        )
        keep_on_status_set = set(REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES)
        all_statuses_list = [s.name for s in cls]
        if not keep_on_status_set.issubset(all_statuses_list):
            logging.warning(
                "The configuration variable REANA_RUNTIME_KUBERNETES_KEEP_ALIVE_JOBS_WITH_STATUSES contains "
                "unknown statuses {} which will be ignored, possibly causing jobs not to be cleaned up.".format(
                    keep_on_status_set.difference(all_statuses_list)
                )
            )
        return not (job_status_name in keep_on_status_set)


class RunStatus(CleanUpDependingOnStatusMixin, enum.Enum):
    """Enumeration of possible run statuses."""

    created = 0
    running = 1
    finished = 2
    failed = 3
    deleted = 4
    stopped = 5
    queued = 6
    pending = 7


ALLOWED_WORKFLOW_STATUS_TRANSITIONS = [
    # Created
    (RunStatus.created, RunStatus.deleted),
    (RunStatus.created, RunStatus.queued),
    # Queued
    (RunStatus.queued, RunStatus.deleted),
    (RunStatus.queued, RunStatus.pending),
    (RunStatus.queued, RunStatus.failed),
    # Pending
    (RunStatus.pending, RunStatus.running),
    (RunStatus.pending, RunStatus.deleted),
    # Running
    (RunStatus.running, RunStatus.failed),
    (RunStatus.running, RunStatus.finished),
    (RunStatus.running, RunStatus.stopped),
    (RunStatus.running, RunStatus.running),
    # Stopped
    (RunStatus.stopped, RunStatus.deleted),
    # Failed
    (RunStatus.failed, RunStatus.deleted),
    (RunStatus.failed, RunStatus.running),
    # Finished
    (RunStatus.finished, RunStatus.deleted),
    (RunStatus.finished, RunStatus.running),
]


class WorkflowStatusTransitionError(Exception):
    """A workflow cannot change from its current status to the requested one."""


class JobStatus(CleanUpDependingOnStatusMixin, enum.Enum):
    """Enumeration of possible job statuses."""

    created = 0
    running = 1
    finished = 2
    failed = 3
    stopped = 4
    queued = 5


class WorkflowSession(Base):
    """Workflow Session table."""

    __tablename__ = "workflow_session"
    __table_args__ = {"schema": "__reana"}

    workflow_id = Column(UUIDType, ForeignKey("__reana.workflow.id_"), nullable=True)
    session_id = Column(
        UUIDType, ForeignKey("__reana.interactive_session.id_"), primary_key=True
    )

    def __repr__(self):
        """Workflow Session string representation."""
        return "<WorkflowSession {} {}>".format(self.session_id, self.workflow_id)


class InteractiveSessionType(enum.Enum):
    """Enumeration of interactive session types."""

    jupyter = 0


class InteractiveSession(Base, Timestamp, QuotaBase):
    """Interactive Session table."""

    __tablename__ = "interactive_session"
    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    name = Column(String(255))
    path = Column(Text)  # path to access the interactive session
    status = Column(Enum(RunStatus), nullable=False, default=RunStatus.created)
    owner_id = Column(UUIDType, ForeignKey("__reana.user_.id_"))
    type_ = Column(
        Enum(InteractiveSessionType),
        nullable=False,
        default=InteractiveSessionType.jupyter,
    )
    session_secret = secrets.bearer_secret_column()
    """Random per-session secret used as the notebook access token."""

    __table_args__ = (
        UniqueConstraint("name", "path"),
        {"schema": "__reana"},
    )

    def __repr__(self):
        """Interactive Session string representation."""
        return "<InteractiveSession %r>" % self.name


class WorkflowService(Base):
    """Workflow Service table."""

    __tablename__ = "workflow_service"
    __table_args__ = {"schema": "__reana"}

    workflow_id = Column(UUIDType, ForeignKey("__reana.workflow.id_"), nullable=True)
    service_id = Column(UUIDType, ForeignKey("__reana.service.id_"), primary_key=True)

    def __repr__(self):
        """Workflow Service string representation."""
        return f"<WorkflowService {self.service_id} {self.workflow_id}>"


class ServiceStatus(CleanUpDependingOnStatusMixin, enum.Enum):
    """Enumeration of possible run statuses."""

    created = 0
    running = 1
    finished = 2
    failed = 3
    deleted = 4
    stopped = 5
    queued = 6
    pending = 7


class ServiceType(enum.Enum):
    """Enumeration of service types."""

    dask = 0


class ServiceLog(Base):
    """ServiceLog table."""

    __tablename__ = "service_logs"
    __table_args__ = {"schema": "__reana"}

    id = Column(UUIDType, primary_key=True, default=generate_uuid)
    service_id = Column(
        UUIDType, ForeignKey("__reana.service.id_", ondelete="CASCADE"), nullable=False
    )
    event_time = Column(
        DateTime(timezone=True),
        server_default=text("TIMEZONE('utc', CURRENT_TIMESTAMP)"),
        nullable=False,
    )
    log = Column(JSONB, nullable=False)

    service = relationship("Service", back_populates="logs")


class Service(Base):
    """Service table."""

    __tablename__ = "service"
    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    name = Column(String(255))
    uri = Column(Text)  # uri to access the service
    status = Column(Enum(ServiceStatus), nullable=False, default=ServiceStatus.created)
    owner_id = Column(UUIDType, ForeignKey("__reana.user_.id_"))
    type_ = Column(
        Enum(ServiceType),
        nullable=False,
    )
    logs = relationship(
        "ServiceLog",
        back_populates="service",
    )

    __table_args__ = (
        UniqueConstraint("name", "uri"),
        {"schema": "__reana"},
    )

    def __repr__(self):
        """Service string representation."""
        return f"<Service(name={self.name}, type={self.type_}, uri={self.uri})>"


class Workflow(Base, Timestamp, QuotaBase):
    """Workflow table."""

    __tablename__ = "workflow"

    id_ = Column(UUIDType, primary_key=True)
    name = Column(String(255))
    status = Column(Enum(RunStatus), default=RunStatus.created, index=True)
    owner_id = Column(UUIDType, ForeignKey("__reana.user_.id_"))
    reana_specification = Column(JSONType)
    input_parameters = Column(JSONType)
    operational_options = Column(JSONType)
    complexity = Column(ARRAY(BigInteger(), dimensions=2), default=[])
    type_ = Column(String(30))
    logs = Column(String)
    run_started_at = Column(DateTime)
    run_finished_at = Column(DateTime)
    run_stopped_at = Column(DateTime)
    run_number_major = Column(Integer)
    run_number_minor = Column(Integer, default=0)
    job_progress = Column(JSONType, default=dict)
    workspace_path = Column(String)
    restart = Column(Boolean, default=False)
    # Set of execution backends the DAG uses, keyed by the backend
    # identifier as written in a step's ``compute_backend`` field (e.g.
    # ``["kubernetes"]`` or for a hybrid workflow:
    # ``["kubernetes", "htcondorcern"]``).
    # Supporting resources defined outside the DAG (like a Dask cluster)
    # are recorded via the ``services`` relation, not here.
    compute_backends = Column(
        ARRAY(String),
        nullable=False,
        # Use a callable default so that manipulating the list in-place doesn't
        # affect the shared default
        default=lambda: ["kubernetes"],
    )
    # job_progress = {
    #  jobs_total = {total: job_number}
    #  jobs_running = {job_ids: [], total: c}
    #  jobs_finished = {job_ids: [], total: c}
    #  jobs_failed = {job_ids: [], total: c}}
    engine_specific = Column(JSONType)
    git_ref = Column(String(40))
    git_repo = Column(String(255))
    git_provider = Column(String(255))
    launcher_url = Column(String)
    sessions = relationship(
        "InteractiveSession",
        secondary="__reana.workflow_session",
        backref="workflow",
        cascade="all, delete",
    )
    services = relationship(
        "Service",
        secondary="__reana.workflow_service",
        backref="workflow",
        cascade="all, delete",
    )
    retention_rules = relationship("WorkspaceRetentionRule", backref="workflow")
    jobs = relationship("Job", backref="workflow")

    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "name",
            "run_number_major",
            "run_number_minor",
        ),
        {"schema": "__reana"},
    )

    def __init__(
        self,
        id_,
        name,
        owner_id,
        reana_specification,
        type_,
        logs="",
        input_parameters={},
        operational_options={},
        status=RunStatus.created,
        complexity=[],
        git_ref="",
        git_repo=None,
        git_provider=None,
        workspace_path=None,
        restart=False,
        compute_backends=None,
        run_number=None,
        launcher_url=None,
    ):
        """Initialize workflow model."""
        self.id_ = id_
        self.name = name
        self.status = status
        self.owner_id = owner_id
        self.reana_specification = reana_specification
        self.input_parameters = input_parameters
        self.operational_options = operational_options
        self.complexity = complexity
        self.type_ = type_
        self.logs = logs or ""
        self.git_ref = git_ref
        self.git_repo = git_repo
        self.git_provider = git_provider
        self.restart = restart
        self.compute_backends = compute_backends or ["kubernetes"]
        self.run_number_major, self.run_number_minor = self.get_new_run_number(
            run_number
        )
        self.workspace_path = workspace_path or build_workspace_path(
            self.owner_id, self.id_
        )
        self.launcher_url = launcher_url

    def __repr__(self):
        """Workflow string representation."""
        return "<Workflow %r>" % self.id_

    @classmethod
    def count_active_per_backend(cls, owner_id=None) -> Dict[str, int]:
        """Count pending/running workflows per concurrency-capped resource.

        Returns a mapping with one entry per compute backend that appears in any
        active workflow, keyed by the backend identifier exactly as stored in
        ``compute_backends`` (e.g. ``kubernetes``, ``htcondorcern``, ...),
        plus a ``"dask"`` entry counting active workflows that request a Dask
        cluster. Backends with no active workflows are absent from the result.
        The counts are not mutually exclusive and don't necessarily sum to the
        number of active workflows.

        :param owner_id: if given, restrict the counts to this user's workflows.
        """
        from .database import Session

        active = or_(
            cls.status == RunStatus.pending,
            cls.status == RunStatus.running,
        )
        filters = [active]
        if owner_id is not None:
            filters.append(cls.owner_id == owner_id)

        # Expand each active workflow's ``compute_backends`` array into one row
        # per backend, then count workflows per backend. As ``compute_backends``
        # is a set, each workflow contributes at most one row per backend.
        backend = func.unnest(cls.compute_backends).label("backend")
        per_backend = (
            Session.query(backend, func.count().label("n"))
            .filter(*filters)
            .group_by(backend)
            .all()
        )
        counts = {row.backend: row.n for row in per_backend}

        counts["dask"] = (
            Session.query(cls)
            .filter(*filters)
            .join(cls.services)
            .filter(Service.type_ == ServiceType.dask)
            .count()
        )
        return counts

    @property
    def run_number(self) -> str:
        """Get workflow run number."""
        if self.run_number_minor != 0:
            return f"{self.run_number_major}.{self.run_number_minor}"
        return str(self.run_number_major)

    def _get_last_workflow(self, run_number):
        """Fetch the last workflow restart given a certain run number."""
        from .database import Session

        if run_number:
            run_number_major, run_number_minor = split_run_number(run_number)
            last_workflow = (
                Session.query(Workflow)
                .filter(
                    Workflow.name == self.name,
                    Workflow.run_number_major == run_number_major,
                    Workflow.owner_id == self.owner_id,
                )
                .order_by(
                    Workflow.run_number_major.desc(), Workflow.run_number_minor.desc()
                )
                .first()
            )
        else:
            last_workflow = (
                Session.query(Workflow)
                .filter_by(name=self.name, restart=False, owner_id=self.owner_id)
                .order_by(
                    Workflow.run_number_major.desc(), Workflow.run_number_minor.desc()
                )
                .first()
            )
        return last_workflow

    def get_new_run_number(self, run_number) -> Tuple[int, int]:
        """Return the major and minor run numbers for a new workflow.

        Return a tuple where the first element is the major run number and the
        second element is the minor run number.
        """
        last_workflow = self._get_last_workflow(run_number)

        if not last_workflow:
            if self.restart:
                raise REANAValidationError(
                    "Cannot restart a workflow that has not been run before."
                )
            return 1, 0  # First workflow run

        else:
            if not self.restart:
                run_number_major = last_workflow.run_number_major + 1
                run_number_minor = 0
            else:
                run_number_major = last_workflow.run_number_major
                run_number_minor = last_workflow.run_number_minor + 1

            return run_number_major, run_number_minor

    def get_input_parameters(self):
        """Return workflow parameters."""
        return self.reana_specification.get("inputs", {}).get("parameters", {})

    def get_specification(self):
        """Return workflow specification."""
        return self.reana_specification["workflow"].get("specification", {})

    def get_full_workflow_name(self):
        """Return full workflow name including run number."""
        return "{}.{}".format(self.name, self.run_number)

    def get_workspace_disk_usage(self, summarize=False, search=None):
        """Retrieve disk usage information of a workspace."""
        from functools import partial

        return get_disk_usage(
            self.workspace_path,
            summarize,
            search,
            to_human_readable_units=partial(
                ResourceUnit.human_readable_unit, ResourceUnit.bytes_
            ),
        )

    def set_workspace_retention_rules(
        self, rules: List[Dict[str, str]], commit: bool = True
    ):
        """Set workspace retention rules for the workflow."""
        from .database import Session

        for rule in rules:
            wr = WorkspaceRetentionRule(
                workflow_id=self.id_,
                workspace_files=rule["workspace_files"],
                retention_days=rule["retention_days"],
            )
            Session.add(wr)
        if commit:
            Session.commit()

    def activate_workspace_retention_rules(self, commit: bool = True):
        """Activate workspace retention rules for the workflow."""
        from .database import Session

        rules = Session.query(WorkspaceRetentionRule).filter_by(
            workflow_id=self.id_, status=WorkspaceRetentionRuleStatus.created
        )
        update_workspace_retention_rules(
            rules, WorkspaceRetentionRuleStatus.active, commit=commit
        )

    def get_all_restarts(self):
        """Get all the restarts of this workflow, including the original workflow.

        Returns all the restarts of this workflow, that is all the workflows that have
        the same name and the same major run number. This includes the
        original workflow, as well as all the following restarts.
        """
        from .database import Session

        restarts = Session.query(Workflow).filter(
            Workflow.name == self.name,
            Workflow.owner_id == self.owner_id,
            Workflow.run_number_major == self.run_number_major,
        )
        return restarts

    def inactivate_workspace_retention_rules(self, commit: bool = True):
        """Inactivate workspace retention rules for all the parent workflows."""
        from .database import Session

        rules = (
            Session.query(WorkspaceRetentionRule)
            .join(self.get_all_restarts().subquery())
            .filter(
                or_(
                    WorkspaceRetentionRule.status
                    == WorkspaceRetentionRuleStatus.created,
                    WorkspaceRetentionRule.status
                    == WorkspaceRetentionRuleStatus.active,
                ),
            )
        )
        update_workspace_retention_rules(
            rules, WorkspaceRetentionRuleStatus.inactive, commit=commit
        )

    def workspace_has_pending_retention_rules(self):
        """Check whether the workspace has retention rules that are pending.

        All the restarts of the workflow are considered when checking the retention
        rules, as they all share the same workspace.
        """
        from .database import Session

        pending_rules = (
            Session.query(WorkspaceRetentionRule)
            .join(self.get_all_restarts().subquery())
            .filter(
                WorkspaceRetentionRule.status == WorkspaceRetentionRuleStatus.pending,
            )
        )
        return pending_rules.first() is not None

    def get_priority(self, cluster_memory):
        """Workflow priority when scheduling it.

        Takes into account both the workflow complexity and the number of workflows
        ``running`` at a certain time.
        """
        return round(
            self.owner.get_workflow_overload_priority()
            * self.get_complexity_priority(cluster_memory)
        )

    def get_complexity_priority(self, total_cluster_memory):
        """Calculate workflow priority based on its complexity."""
        if not self.complexity:
            return 0
        wf_memory = int(
            reduce(lambda sum, item: sum + item[0] * item[1], self.complexity, 0)
        )
        if not total_cluster_memory or wf_memory > total_cluster_memory:
            return 0
        return int(round(1 - wf_memory / total_cluster_memory, 2) * MQ_MAX_PRIORITY)

    @staticmethod
    def update_workflow_status(
        db_session, workflow_uuid, status, new_logs="", message=None
    ):
        """Update database workflow status.

        :param workflow_uuid: UUID which represents the workflow.
        :param status: String that represents the workflow status.
        :param new_logs: New logs from workflow execution.
        :param message: Unused.
        """
        try:
            workflow = db_session.query(Workflow).filter_by(id_=workflow_uuid).first()

            if not workflow:
                raise Exception(
                    "Workflow {0} doesn't exist in database.".format(workflow_uuid)
                )
            if status:
                workflow.status = status
            if new_logs:
                workflow.logs = (workflow.logs or "") + new_logs + "\n"
            db_session.commit()
        except Exception as e:
            raise e

    def can_transition_to(self, next_status):
        """Whether the provided workflow can transition to the next status."""
        current_transition = (self.status, next_status)
        return current_transition in ALLOWED_WORKFLOW_STATUS_TRANSITIONS

    def update_workflow_timestamp(self, new_status):
        """Update workflow timestamps according to new status."""
        from .database import Session

        if new_status in [
            RunStatus.finished,
            RunStatus.failed,
        ]:
            self.run_finished_at = datetime.now()
        elif new_status in [RunStatus.stopped]:
            self.run_stopped_at = datetime.now()
        elif new_status in [RunStatus.running]:
            self.run_started_at = datetime.now()
        Session.commit()


_STATUS_CHANGE_MARKER = "reana_db.status_change"
"""Key marking, in a workflow's instance state, an assignment by REANA-DB."""

_SQLALCHEMY_DIRECTORY = os.path.dirname(sqlalchemy.__file__)

_reported_status_assignment_sites = set()
"""Code locations already reported for changing a status directly."""


@contextmanager
def _marked_status_assignment(workflow):
    """Mark the status assignments to ``workflow`` as made by REANA-DB itself."""
    info = inspect(workflow).info
    info[_STATUS_CHANGE_MARKER] = True
    try:
        yield
    finally:
        info.pop(_STATUS_CHANGE_MARKER, None)


def _status_assignment_site():
    """Return the file and line outside REANA-DB that assigns a status."""
    frame = sys._getframe(1)
    while frame is not None:
        filename = frame.f_code.co_filename
        if filename != __file__ and not filename.startswith(_SQLALCHEMY_DIRECTORY):
            return filename, frame.f_lineno
        frame = frame.f_back
    return None, None


def _report_direct_status_assignment(state, new_status):
    """Warn, once per code location, about a status set outside the helper."""
    site = _status_assignment_site()
    if site in _reported_status_assignment_sites:
        return
    _reported_status_assignment_sites.add(site)
    logging.warning(
        "Status of stored workflow %s set to %s directly at %s:%s; use "
        "reana_db.utils.change_workflow_status() to store it with its times, "
        "retention rules and quotas in the caller's transaction.",
        state.identity[0],
        getattr(new_status, "name", new_status),
        *site,
    )


def _legacy_status_change(workflow, new_status):
    """Store the times, retention rules and quotas of a status, each committed."""

    def _update_disk_quota(workflow):
        if ResourceType.disk.name not in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY:
            return

        try:
            store_workflow_disk_quota(workflow)
            update_users_disk_quota(user=workflow.owner)
        except Exception as e:
            logging.error(f"Failed to update disk quota: \n{e}\nContinuing...")

    def _update_cpu_quota(workflow):
        if ResourceType.cpu.name not in WORKFLOW_TERMINATION_QUOTA_UPDATE_POLICY:
            return

        try:
            update_workflow_cpu_quota(workflow=workflow)
            update_users_cpu_quota(user=workflow.owner)
        except Exception as e:
            logging.error(f"Failed to update cpu quota: \n{e}\nContinuing...")

    workflow.update_workflow_timestamp(new_status)
    if new_status in [RunStatus.finished, RunStatus.failed]:
        workflow.activate_workspace_retention_rules()
    if new_status in [
        RunStatus.finished,
        RunStatus.failed,
        RunStatus.stopped,
    ]:
        _update_cpu_quota(workflow)
        _update_disk_quota(workflow)
    elif new_status in [RunStatus.deleted]:
        _update_disk_quota(workflow)


@event.listens_for(Workflow.status, "set")
def workflow_status_change_listener(workflow, new_status, old_status, initiator):
    """Guard the status changes of stored workflows.

    Production code changes the status of a stored workflow through
    :func:`reana_db.utils.change_workflow_status`, which marks its own
    assignment and stores the times, retention rules and quotas together with
    the status in the caller's transaction. Any other assignment to a stored
    workflow is reported once per code location and keeps the previous
    behaviour, which commits each of these changes separately. Constructing a
    workflow keeps the previous behaviour without a warning.
    """
    state = inspect(workflow)
    if state.info.get(_STATUS_CHANGE_MARKER):
        return new_status
    if state.has_identity:
        _report_direct_status_assignment(state, new_status)
    _legacy_status_change(workflow, new_status)
    return new_status


class Job(Base, Timestamp):
    """Job table."""

    __tablename__ = "job"

    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    backend_job_id = Column(String(256))
    workflow_uuid = Column(
        UUIDType,
        ForeignKey("__reana.workflow.id_"),
        nullable=False,
    )
    status = Column(Enum(JobStatus), default=JobStatus.created)
    compute_backend = Column(String(30))
    cvmfs_mounts = Column(Text)
    shared_file_system = Column(Boolean)
    docker_img = Column(String(256))
    cmd = Column(JSONType)
    env_vars = Column(JSONType)
    deleted = Column(Boolean)
    logs = Column(String, nullable=True)
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    prettified_cmd = Column(JSONType)
    job_name = Column(Text)

    __table_args__ = (
        Index(None, "workflow_uuid", "created"),
        {"schema": "__reana"},
    )


@event.listens_for(Job.status, "set")
def job_status_change_listener(job, new_status, old_status, initiator):
    """Set the start or end time of a job when its status changes.

    The times are stored together with the status when the caller commits.
    """
    if new_status != old_status:
        if new_status in [
            JobStatus.finished,
            JobStatus.failed,
        ]:
            job.finished_at = datetime.now()
        elif new_status in [JobStatus.running]:
            job.started_at = datetime.now()


class JobCache(Base, Timestamp):
    """Job Cache table."""

    __tablename__ = "job_cache"
    __table_args__ = {"schema": "__reana"}

    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    job_id = Column(UUIDType, ForeignKey("__reana.job.id_"), primary_key=True)
    parameters = Column(String(1024))
    result_path = Column(String(1024))
    workspace_hash = Column(String(1024))
    access_times = Column(JSONType)


class AuditLogAction(enum.Enum):
    """Enumeration of audit log actions."""

    request_token = 0
    grant_token = 1
    revoke_token = 2


class AuditLog(Base, Timestamp):
    """Audit log table."""

    __tablename__ = "audit_log"
    __table_args__ = {"schema": "__reana"}

    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    user_id = Column(UUIDType, ForeignKey("__reana.user_.id_"), nullable=False)
    action = Column(Enum(AuditLogAction), nullable=False)
    details = Column(JSONType)

    def __repr__(self):
        """Audit log string representation."""
        return "<AuditLog {} {}>".format(self.id_, self.action)


class WorkspaceRetentionRuleStatus(enum.Enum):
    """Enumeration of workspace retention rule status.

    - ``created`` : initial status of each rule.
    - ``active``  : the workflow has finished running and the rule can now be considered.
    - ``inactive``: the rule will not be considered, even though it wasn't applied.
    - ``pending`` : the rule is currently being handled by the cronjob.
    - ``applied`` : the rule was handled by the cronjob and the files were deleted.
    """

    created = 0
    active = 1
    inactive = 2
    applied = 3
    pending = 4


ALLOWED_WORKSPACE_RETENTION_RULE_STATUS_TRANSITIONS = [
    # Created
    (WorkspaceRetentionRuleStatus.created, WorkspaceRetentionRuleStatus.active),
    (WorkspaceRetentionRuleStatus.created, WorkspaceRetentionRuleStatus.inactive),
    # Active
    (WorkspaceRetentionRuleStatus.active, WorkspaceRetentionRuleStatus.inactive),
    (WorkspaceRetentionRuleStatus.active, WorkspaceRetentionRuleStatus.pending),
    # Inactive
    (WorkspaceRetentionRuleStatus.inactive, WorkspaceRetentionRuleStatus.active),
    # Pending
    (WorkspaceRetentionRuleStatus.pending, WorkspaceRetentionRuleStatus.applied),
    (WorkspaceRetentionRuleStatus.pending, WorkspaceRetentionRuleStatus.active),
    # Applied
    (WorkspaceRetentionRuleStatus.applied, WorkspaceRetentionRuleStatus.applied),
]


class WorkspaceRetentionAuditLog(Base):
    """Workspace retention audit log table."""

    __tablename__ = "workspace_retention_audit_log"
    __table_args__ = {"schema": "__reana"}

    workspace_retention_rule_id = Column(
        UUIDType,
        ForeignKey("__reana.workspace_retention_rule.id_"),
        primary_key=True,
        nullable=False,
    )
    timestamp = Column(DateTime, server_default=func.now(), primary_key=True)
    action = Column(
        Enum(WorkspaceRetentionRuleStatus), primary_key=True, nullable=False
    )

    def __repr__(self):
        """Workspace Retention audit log string representation."""
        return f"<WorkspaceRetentionAuditLog {self.workspace_retention_rule_id} {self.action}>"


class WorkspaceRetentionRule(Base):
    """Workspace retention rule table."""

    __tablename__ = "workspace_retention_rule"
    __table_args__ = {"schema": "__reana"}

    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    workflow_id = Column(UUIDType, ForeignKey("__reana.workflow.id_"), nullable=False)
    workspace_files = Column(String(length=255), nullable=False)
    retention_days = Column(Integer, nullable=False)
    apply_on = Column(DateTime, nullable=True)
    status = Column(
        Enum(WorkspaceRetentionRuleStatus),
        default=WorkspaceRetentionRuleStatus.created,
        nullable=False,
    )
    audit_logs = relationship(
        "WorkspaceRetentionAuditLog", backref="workspace_retention_rule"
    )

    __table_args__ = (
        UniqueConstraint("workflow_id", "workspace_files"),
        {"schema": "__reana"},
    )

    def can_transition_to(self, next_status):
        """Whether the provided retention rule can transition to the next status."""
        current_transition = (self.status, next_status)
        return current_transition in ALLOWED_WORKSPACE_RETENTION_RULE_STATUS_TRANSITIONS

    def serialize(self):
        """Serialize workspace retention rule object data."""
        return {
            "id": str(self.id_),
            "workspace_files": self.workspace_files,
            "retention_days": self.retention_days,
            "apply_on": (
                self.apply_on.strftime(WORKFLOW_TIME_FORMAT) if self.apply_on else None
            ),
            "status": self.status.name,
        }

    def __repr__(self):
        """Workspace Retention string representation."""
        return f"<WorkspaceRetentionRule {self.workflow_id} {self.workspace_files} {self.retention_days} {self.status}>"


@event.listens_for(WorkspaceRetentionRule, "after_insert")
@event.listens_for(WorkspaceRetentionRule, "after_update")
def workspace_retention_change_listener(mapper, connection, workspace_retention_rule):
    """Workspace retention change listener."""
    connection.execute(
        WorkspaceRetentionAuditLog.__table__.insert().values(
            workspace_retention_rule_id=workspace_retention_rule.id_,
            action=workspace_retention_rule.status,
        )
    )


class ResourceType(enum.Enum):
    """Enumeration of resource types."""

    cpu = 0
    disk = 1


class ResourceUnit(enum.Enum):
    """Enumeration of resource usage units."""

    bytes_ = 0
    milliseconds = 1

    @staticmethod
    def _human_readable_milliseconds(milliseconds):
        """Convert milliseconds usage to human readable string."""
        abs_seconds = abs(milliseconds) // 1000
        hours, minutes, seconds = (
            abs_seconds // (60 * 60),
            (abs_seconds // 60) % 60,
            abs_seconds % 60,
        )

        human_readable_milliseconds = "-" if milliseconds < 0 else ""
        for value, unit in [(hours, "h"), (minutes, "m"), (seconds, "s")]:
            if value >= 1:
                human_readable_milliseconds += "{value}{unit} ".format(
                    value=value, unit=unit
                )

        return human_readable_milliseconds.strip() or "0s"

    @staticmethod
    def _human_readable_bytes(bytes_):
        """Convert bytes usage to human readable string."""
        if bytes_ == 0:
            return "0 Bytes"
        units = ["Bytes", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB", "ZiB", "YiB"]
        digits = 2
        k = 1024
        unit_index = math.floor(math.log(abs(bytes_), k))

        converted_value = round(bytes_ / math.pow(k, unit_index), digits)
        return "{converted_value} {converted_unit}".format(
            converted_value=(
                int(converted_value)
                if converted_value.is_integer()
                else converted_value
            ),
            converted_unit=units[unit_index],
        )

    @staticmethod
    def human_readable_unit(unit, value):
        """Convert passed value in units to human readable string."""
        convert_to_human_readable = {
            ResourceUnit.bytes_: ResourceUnit._human_readable_bytes,
            ResourceUnit.milliseconds: ResourceUnit._human_readable_milliseconds,
        }
        return convert_to_human_readable[unit](value)


class Resource(Base, Timestamp):
    """Resource table."""

    __tablename__ = "resource"
    __table_args__ = {"schema": "__reana"}

    id_ = Column(UUIDType, primary_key=True, default=generate_uuid)
    name = Column(String(1024), unique=True, nullable=False)
    type_ = Column(Enum(ResourceType), nullable=False)
    unit = Column(Enum(ResourceUnit), nullable=False)
    title = Column(String(1024))

    def __repr__(self):
        """Resource string representation."""
        return "<Resource {}>".format(self.id_)

    @staticmethod
    def initialise_default_resources(session=None):
        """Initialise default resources using the provided database session."""
        from reana_db.database import Session

        if session is None:
            session = Session
        existing_resources = [r.name for r in session.query(Resource).all()]
        default_resources = []
        resource_type_to_unit = {
            ResourceType.cpu: ResourceUnit.milliseconds,
            ResourceType.disk: ResourceUnit.bytes_,
        }
        for type_, name in DEFAULT_QUOTA_RESOURCES.items():
            if name not in existing_resources:
                default_resources.append(
                    Resource(
                        name=name,
                        type_=ResourceType[type_],
                        unit=resource_type_to_unit[ResourceType[type_]],
                        title="Default {} resource.".format(type_),
                    )
                )

        if default_resources:
            session.add_all(default_resources)
            try:
                session.commit()
            except IntegrityError as error:
                session.rollback()
                constraint_name = getattr(
                    getattr(getattr(error, "orig", None), "diag", None),
                    "constraint_name",
                    None,
                )
                if constraint_name != "uq_resource_name":
                    raise

                expected_resources = set(DEFAULT_QUOTA_RESOURCES.values())
                persisted_resources = {
                    resource.name
                    for resource in session.query(Resource)
                    .filter(Resource.name.in_(expected_resources))
                    .all()
                }
                if persisted_resources != expected_resources:
                    raise
                return []

        return default_resources


class UserResource(Base, Timestamp):
    """User Resource table."""

    __tablename__ = "user_resource"
    __table_args__ = (
        CheckConstraint(
            "quota_period_months IS NULL OR quota_period_months > 0",
            name="quota_period_months_positive",
        ),
        # The primary key (user_id, resource_id) cannot be seeked on
        # resource_id alone; periodic quota maintenance filters by
        # resource_id (optionally also user_id), so without this index it
        # is a full table scan.
        Index(None, "resource_id", "user_id"),
        {"schema": "__reana"},
    )

    user_id = Column(UUIDType, ForeignKey("__reana.user_.id_"), primary_key=True)
    resource_id = Column(UUIDType, ForeignKey("__reana.resource.id_"), primary_key=True)
    quota_limit = Column(BigInteger())
    quota_used = Column(BigInteger())
    quota_period_months = Column(Integer, nullable=True)
    quota_period_start_at = Column(DateTime, nullable=True)

    user = relationship("User", backref="resources")
    resource = relationship("Resource", backref="user_resource")

    def __repr__(self):
        """User Resource string representation."""
        return "<UserResource {} {}>".format(self.user_id, self.resource_id)


class WorkflowResource(Base, Timestamp):
    """Workflow Resource table."""

    __tablename__ = "workflow_resource"
    __table_args__ = {"schema": "__reana"}

    workflow_id = Column(UUIDType, ForeignKey("__reana.workflow.id_"), primary_key=True)
    resource_id = Column(UUIDType, ForeignKey("__reana.resource.id_"), primary_key=True)
    quota_used = Column(BigInteger())
    workflow = relationship("Workflow", backref="resources")
    resource = relationship("Resource", backref="workflow_resources")

    def __repr__(self):
        """Workflow Resource string representation."""
        return "<WorkflowResource {} {}>".format(self.workflow_id, self.resource_id)


class InteractiveSessionResource(Base, Timestamp):
    """Interactive Session Resource table."""

    __tablename__ = "interactive_session_resource"
    __table_args__ = {"schema": "__reana"}

    session_id = Column(
        UUIDType, ForeignKey("__reana.interactive_session.id_"), primary_key=True
    )
    resource_id = Column(UUIDType, ForeignKey("__reana.resource.id_"), primary_key=True)
    quota_used = Column(BigInteger())
    interactive_session = relationship("InteractiveSession", backref="resources")
    resource = relationship("Resource", backref="interactive_session_resources")

    def __repr__(self):
        """Interactive Session Resource string representation."""
        return "<InteractiveSessionResource {} {}>".format(
            self.session_id, self.resource_id
        )


class QuotaHealth(enum.Enum):
    """Enumeration of quota health statuses."""

    healthy = 0
    warning = 1
    critical = 2


class AccessType(enum.Enum):
    """Enumeration of access types."""

    read = 0


def _start_of_today():
    """Return the start of the current day."""
    return datetime.combine(date.today(), time.min)


class UserWorkflow(Base):
    """UserWorkflow table."""

    __tablename__ = "user_workflow"
    __table_args__ = {"schema": "__reana"}

    workflow_id = Column(UUIDType, ForeignKey("__reana.workflow.id_"), primary_key=True)
    user_id = Column(UUIDType, ForeignKey("__reana.user_.id_"), primary_key=True)
    access_type = Column(Enum(AccessType), default=AccessType.read, nullable=False)
    message = Column(String(5000))
    valid_until = Column(DateTime)

    @hybrid_property
    def is_active(self):
        """Return whether the share has not expired.

        A share stays valid until the end of the day of ``valid_until``.
        """
        valid_until = self.valid_until
        if isinstance(valid_until, datetime):
            valid_until = valid_until.date()
        return valid_until is None or valid_until >= date.today()

    @is_active.expression
    def is_active(cls):
        """Return the SQL condition that selects the shares that have not expired."""
        return or_(cls.valid_until.is_(None), cls.valid_until >= _start_of_today())

    def __repr__(self):
        """User Workflow string representation."""
        return "<UserWorkflow {} {}>".format(self.workflow_id, self.user_id)
