<!-- markdownlint-disable MD013 -->
<!-- markdownlint-disable MD024 -->

# Changelog

## [0.9.6](https://github.com/reanahub/reana-db/compare/0.9.5...0.9.6) (2026-12-29)


### ⚠ BREAKING CHANGES

* **models:** Remove UserToken and the legacy access-token helpers. Database upgrades permanently delete legacy REANA access tokens. Deploy the OIDC-compatible REANA components together and configure REANA_SECRET_KEY explicitly. Returning to the legacy token schema requires restoring a database backup.

### Build

* **python:** declare licence without deprecated classifier ([#290](https://github.com/reanahub/reana-db/issues/290)) ([fdb3647](https://github.com/reanahub/reana-db/commit/fdb36478ee732bc49327ead8c4cfb70786975435))
* **python:** fix "package would be ignored" warnings ([#292](https://github.com/reanahub/reana-db/issues/292)) ([6414a9e](https://github.com/reanahub/reana-db/commit/6414a9e1c3f64d1315cfc2e7342a8fb10e2f542b))
* **python:** pin SQLAlchemy below 2.1 ([#278](https://github.com/reanahub/reana-db/issues/278)) ([bea065c](https://github.com/reanahub/reana-db/commit/bea065cdea331f18aa90571e28ffd8ccac45bc53))
* **python:** require Python 3.12 or later ([#299](https://github.com/reanahub/reana-db/issues/299)) ([d6331a1](https://github.com/reanahub/reana-db/commit/d6331a12da7186613aeb299dd63336ca7dcd2f55))
* **python:** upgrade to SQLAlchemy 2.x ([#257](https://github.com/reanahub/reana-db/issues/257)) ([20c6a1c](https://github.com/reanahub/reana-db/commit/20c6a1c11c01bcc2bb8086bb8cfe4c2991167b02))


### Features

* **models:** add compute_backends column to Workflow table ([#267](https://github.com/reanahub/reana-db/issues/267)) ([13250f6](https://github.com/reanahub/reana-db/commit/13250f6ad6a29940b62cad166b2de19ac899c700))
* **models:** add last_active_on column to User table ([#285](https://github.com/reanahub/reana-db/issues/285)) ([dc75fd6](https://github.com/reanahub/reana-db/commit/dc75fd6103a9ef6de0a1b6b2fe1c42f6fc903de6))
* **models:** add quota period database support ([#255](https://github.com/reanahub/reana-db/issues/255)) ([cfd52eb](https://github.com/reanahub/reana-db/commit/cfd52eb5f10379fac374c83a16b412d12825f5c6))
* **models:** add service tables ([#241](https://github.com/reanahub/reana-db/issues/241)) ([f573cbd](https://github.com/reanahub/reana-db/commit/f573cbdf17fae20e8225a30726333931565fe670))
* **models:** add ServiceLogs table ([#248](https://github.com/reanahub/reana-db/issues/248)) ([8bfc203](https://github.com/reanahub/reana-db/commit/8bfc203028d3b3d9af191f5a064312aaa65ba0b7))
* **models:** link OIDC identities and protect scoped secrets ([#269](https://github.com/reanahub/reana-db/issues/269)) ([60010b7](https://github.com/reanahub/reana-db/commit/60010b7182bf3ecb401c44479e5019595808722d))
* **models:** support caller-owned retention transactions ([#270](https://github.com/reanahub/reana-db/issues/270)) ([d98c0a9](https://github.com/reanahub/reana-db/commit/d98c0a9178a3fa74c04f8e9d662680ccf0bbaa60))
* **pytest:** add reana_db.testing pytest plugin ([#262](https://github.com/reanahub/reana-db/issues/262)) ([e246912](https://github.com/reanahub/reana-db/commit/e246912d45827949eb4c0a0d3dfdb5959c251786))
* **utils:** change workflow status within caller's transaction ([#298](https://github.com/reanahub/reana-db/issues/298)) ([e6f767a](https://github.com/reanahub/reana-db/commit/e6f767a4fe3ce87bf5f5f3ad3c4267c3d83bd837))


### Bug fixes

* **cli:** list created quota resources in prose ([#295](https://github.com/reanahub/reana-db/issues/295)) ([2031518](https://github.com/reanahub/reana-db/commit/20315183fefdaa59e86f1156c8fe304e8fe3a9c4))
* **config:** recover from lost database connections by default ([#294](https://github.com/reanahub/reana-db/issues/294)) ([350d658](https://github.com/reanahub/reana-db/commit/350d65851eb53695146a2de8a0223da8c2c6759b)), refs [#293](https://github.com/reanahub/reana-db/issues/293)
* **config:** use glob for egg-info in flake8 exclude ([#247](https://github.com/reanahub/reana-db/issues/247)) ([9acd290](https://github.com/reanahub/reana-db/commit/9acd29023e8c4e845be669b8647b37a76a0036d9))
* **models:** store job times in the caller's transaction ([#298](https://github.com/reanahub/reana-db/issues/298)) ([d56f066](https://github.com/reanahub/reana-db/commit/d56f066dd86c9b3a8a84a9eade8990bf4bd12610))
* **utils:** count concurrent quota usage updates in full ([#298](https://github.com/reanahub/reana-db/issues/298)) ([a93b950](https://github.com/reanahub/reana-db/commit/a93b95013cab18f46f089121999b7f078d861137))
* **utils:** ignore expired shares in workflow lookups ([#282](https://github.com/reanahub/reana-db/issues/282)) ([4ff9ce2](https://github.com/reanahub/reana-db/commit/4ff9ce290fcac563f2be90951cf13875b74899c6))
* **utils:** resolve workflow names to own workflows first ([#288](https://github.com/reanahub/reana-db/issues/288)) ([f3a30ae](https://github.com/reanahub/reana-db/commit/f3a30aeefa3778e39a2e3867b9148944b4fbb3aa))


### Code refactoring

* **models:** replace lazy="dynamic" with default loading ([#260](https://github.com/reanahub/reana-db/issues/260)) ([7639e9e](https://github.com/reanahub/reana-db/commit/7639e9ec6770f87e74f56936f7d7171f1e8d7847))


### Code style

* **python:** adapt code base to the new black version ([#253](https://github.com/reanahub/reana-db/issues/253)) ([6f1e3c1](https://github.com/reanahub/reana-db/commit/6f1e3c1f5fed6be5a975fceae4c6c8420c30a129))


### Continuous integration

* **actions:** upgrade GitHub actions to latest versions ([#291](https://github.com/reanahub/reana-db/issues/291)) ([8fe9ecc](https://github.com/reanahub/reana-db/commit/8fe9eccda16d76072c3ea85657caf94c2fb26a23))
* **commitlint:** fix local running of commit linter on macOS ([#249](https://github.com/reanahub/reana-db/issues/249)) ([b13bb3b](https://github.com/reanahub/reana-db/commit/b13bb3bae824ee2eb39aa8328bbda111c1b80f75))
* **jsonlint:** add JSON linting checks ([#254](https://github.com/reanahub/reana-db/issues/254)) ([47b2ada](https://github.com/reanahub/reana-db/commit/47b2adac9a7705dde1577213d151366a6c3e95ae))
* **markdownlint:** add Markdown linting checks ([#254](https://github.com/reanahub/reana-db/issues/254)) ([cc0a9f9](https://github.com/reanahub/reana-db/commit/cc0a9f91c09e002b537a33d82ff80bca5b674fb7))
* **prettier:** add Prettier code formatting checks ([#254](https://github.com/reanahub/reana-db/issues/254)) ([114e1e3](https://github.com/reanahub/reana-db/commit/114e1e350d8b1737f371c72df4e58fa6a4f5bf0f))
* **pytest:** move to PostgreSQL 18.6 ([#280](https://github.com/reanahub/reana-db/issues/280)) ([74c461f](https://github.com/reanahub/reana-db/commit/74c461f84c5a613a2b9ce5c02580927de854769a))
* **python:** pin setuptools below 81 ([#253](https://github.com/reanahub/reana-db/issues/253)) ([8b25e00](https://github.com/reanahub/reana-db/commit/8b25e0092e7709da889db04bb1907c4e2322601a))
* **release-please:** upgrade action to v5 ([#273](https://github.com/reanahub/reana-db/issues/273)) ([0b749c8](https://github.com/reanahub/reana-db/commit/0b749c8e0fad559aefb1214dba8cf99817562f34))
* **run-tests:** add usage help and refactor options ([#254](https://github.com/reanahub/reana-db/issues/254)) ([6d4223d](https://github.com/reanahub/reana-db/commit/6d4223d37d81b1336b37f537395531331a54ea5c))
* **run-tests:** improve old DB container cleanup ([#259](https://github.com/reanahub/reana-db/issues/259)) ([4a4f889](https://github.com/reanahub/reana-db/commit/4a4f889518bab8b775b62287b83663a3791bb973))
* **run-tests:** use clear headings and highlight errors ([#295](https://github.com/reanahub/reana-db/issues/295)) ([dd0b78f](https://github.com/reanahub/reana-db/commit/dd0b78fda91783f94ef86f52318bd047d8d1fb70))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#243](https://github.com/reanahub/reana-db/issues/243)) ([020c324](https://github.com/reanahub/reana-db/commit/020c324f2e631a34295492493bedb424c5e372a3))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#243](https://github.com/reanahub/reana-db/issues/243)) ([1d929ba](https://github.com/reanahub/reana-db/commit/1d929ba779e66bd531b348ae60fac506a79ec96f))
* **shfmt:** add shfmt code formatting checks ([#254](https://github.com/reanahub/reana-db/issues/254)) ([4ef0d79](https://github.com/reanahub/reana-db/commit/4ef0d7946eed6e1d5429d84d7d9c771cdefea287))
* **yamllint:** add YAML linting checks ([#254](https://github.com/reanahub/reana-db/issues/254)) ([5666b53](https://github.com/reanahub/reana-db/commit/5666b53c43c315fd7e4de656c0dfe10e41016760))

## [0.9.5](https://github.com/reanahub/reana-db/compare/0.9.4...0.9.5) (2024-11-26)

### Features

* **cli:** add new `migrate-secret-key` command ([#240](https://github.com/reanahub/reana-db/issues/240)) ([efcbe72](https://github.com/reanahub/reana-db/commit/efcbe724a2797edf94a531a2fd49ae0dc25d29f7))

### Continuous integration

* **actions:** pin setuptools 70 ([#239](https://github.com/reanahub/reana-db/issues/239)) ([3202759](https://github.com/reanahub/reana-db/commit/320275969c64513f695ce59a145088f6222aa594))
* **python:** test more Python versions ([#239](https://github.com/reanahub/reana-db/issues/239)) ([e0cba7f](https://github.com/reanahub/reana-db/commit/e0cba7faa97cbf2919c4008ec884ea46ec817cd5))

## [0.9.4](https://github.com/reanahub/reana-db/compare/0.9.3...0.9.4) (2024-03-01)

### Code refactoring

* **docs:** move from reST to Markdown ([#225](https://github.com/reanahub/reana-db/issues/225)) ([b48eb55](https://github.com/reanahub/reana-db/commit/b48eb55f7a1b1bbdde0e0a458852349a439a511e))

### Code style

* **black:** format with black v24 ([#224](https://github.com/reanahub/reana-db/issues/224)) ([cc60522](https://github.com/reanahub/reana-db/commit/cc6052242fd14cf3413b793d0aa32a24871fe1b1))

### Continuous integration

* **commitlint:** addition of commit message linter ([#218](https://github.com/reanahub/reana-db/issues/218)) ([ee0f7e5](https://github.com/reanahub/reana-db/commit/ee0f7e5e106e0be619779bfa2133415feecc323b))
* **commitlint:** allow release commit style ([#229](https://github.com/reanahub/reana-db/issues/229)) ([adf15d7](https://github.com/reanahub/reana-db/commit/adf15d7c6457eddadc3da1aa8b95b74cfc1239fb))
* **commitlint:** check for the presence of concrete PR number ([#223](https://github.com/reanahub/reana-db/issues/223)) ([3d513f6](https://github.com/reanahub/reana-db/commit/3d513f6cda44e9e40b3c8f3967fcb87d113287ec))
* **pytest:** move to PostgreSQL 14.10 ([#226](https://github.com/reanahub/reana-db/issues/226)) ([4dac889](https://github.com/reanahub/reana-db/commit/4dac88953754c0810d3502e8e511ec90c27c2b43))
* **release-please:** initial configuration ([#218](https://github.com/reanahub/reana-db/issues/218)) ([7c616d6](https://github.com/reanahub/reana-db/commit/7c616d67fac642656f56d37422ba69c4a8d4fa20))
* **shellcheck:** fix exit code propagation ([#223](https://github.com/reanahub/reana-db/issues/223)) ([b62ee1e](https://github.com/reanahub/reana-db/commit/b62ee1e3be44628265bf5ada7e0b7eb88e283c00))

### Documentation

* **authors:** complete list of contributors ([#227](https://github.com/reanahub/reana-db/issues/227)) ([3fbcf65](https://github.com/reanahub/reana-db/commit/3fbcf65db735146d54078cae4c5b9c8968ead055))

## 0.9.3 (2023-12-01)

* Changes the `Workflow` table to replace the `run_number` column with two new columns `run_number_major` and `run_number_minor` in order to allow for more than nine restarts of user workflows.
* Changes the names of database table, column, index and key constraints in order to follow the SQLAlchemy upstream naming conventions everywhere.
* Changes several database index definitions in order to improve performance of most common database queries.

## 0.9.2 (2023-09-26)

* Adds progress meter to the logs of the periodic quota updater.
* Changes CPU and disk quota calculations to improve the performance of periodic quota updater.
* Fixes the workflow priority calculation to avoid workflows stuck in the `queued` status when the number of allowed concurrent workflow is set to zero.

## 0.9.1 (2023-01-18)

* Changes to PostgreSQL 12.13.
* Fixes conversion of possibly-negative resource usage values to human-readable formats.
* Fixes disk quota updater to prevent setting negative disk quota usage values.
* Fixes quota updater to reduce memory usage.

## 0.9.0 (2022-12-13)

* Adds new `launcher_url` column to the `Workflow` table to store the remote origin of workflows submitted via the Launch-on-REANA functionality.
* Adds the possibility to force resource quota updates irrespective of globally-configured quota update policy.
* Adds new `WorkspaceRetentionRule` table to store workspace file retention rules.
* Adds new `WorkspaceRetentionAuditLog` table to store the audit log of workspace file retention rule updates.
* Changes percentage ranges used to calculate the health status of user resource quota usage.
* Changes to PostgreSQL 12.10.
* Fixes wrong numbering of restarted workflows by limiting the number of times a workflow can be restarted to nine.
* Fixes `Workflow.get_workspace_disk_usage` to always calculate disk usage rather than relying on the quota usage values from the database, since these may not be up-to-date depending on the global quota update policy.
* Fixes helper function that retrieves workflows by UUID to also additionally check that the provided user is the owner of the workflow.

## 0.8.2 (2022-02-23)

* Adds transition for workflow from queued to failed status.

## 0.8.1 (2022-02-01)

* Adds an option to periodically calculate CPU quota usage.
* Changes CLI quota command from `disk-usage-update` to `resource-usage-update` since it can also perform CPU quota calculation.
* Fixes quota update functions to handle exceptional situation as continuable errors.
* Removes extra `QuotaResourceType` enum in favor of `ResourceType.name`.

## 0.8.0 (2021-11-22)

* Adds new disk usage retrieval methods using canonical (bytes) and human-readable (KiB) units. (`User`, `Workflow`)
* Adds Quota models which calculates CPU and disk usage.
* Adds `InteractiveSession` model.
* Adds new properties `started_at` and `finished_at` to the `Job` model, updated on status change.
* Adds `get_priority` workflow method, that combines both complexity and concurrency, to pass to the scheduler.
* Adds a possibility to configure database connection pool parameters via environment variables.
* Adds new `pending` state to `RunStatus` table.
* Adds workflow complexity property in `Workflow` table.
* Adds environment variable to configure which quotas to update.
* Changes `WorkflowStatus` table to `RunStatus`.
* Changes disk quota calculation functions to allow passing raw bytes to increase the used quota.
* Changes to PostgreSQL 12.8.
* Removes support for Python 2.

## 0.7.3 (2021-03-17)

* Fixes REANA installation by pinning SQLAlchemy version less than 1.4.0 due to <https://github.com/kvesteri/sqlalchemy-utils/issues/505>.

## 0.7.2 (2021-02-22)

* Adds utility to status enums to decide whether to clean workflows and jobs depending on their status.

## 0.7.1 (2021-02-02)

* Adds support for Python 3.9.
* Fixes minor code warnings.
* Changes CI system to include Python flake8 checker.

## 0.7.0 (2020-10-20)

* Adds initial central workflow status transition logic handler.
* Adds new audit table and logic to register actions. (`AuditLog`, `AuditLogAction`)
* Adds fixtures for better testing of database models.
* Changes user token storage to move tokens from `User` table to `UserToken` table and to encrypt them.
* Changes `Workflow` table to add a new `workspace_path` column.
* Changes default database service to use centrally configured one from REANA-Commons. (`REANA_INFRASTRUCTURE_COMPONENTS_HOSTNAMES`)
* Changes code formatting to respect `black` coding style.
* Changes documentation to single-page layout.

## 0.6.0 (2019-12-19)

* Adds new method which returns full workflow name.
* Adds more granular DB configuration.
* Adds Git repository information to the workflow model.
  (`Workflow.git_repo`, `Workflow.git_provider`)
* Adds user name information to the user model.
  (`User.full_name`, `User.username`)
* Removes restart count information from the job model.
  (`Job.restart_count`, `Job.max_restart_count`)
* Adds support for Python 3.8.

## 0.5.0 (2019-04-16)

* Introduces new workflow statuses: `deleted`, `stopped`, `queued`.
* Adds new field to store workflow stopping time. (`Workflow.run_stopped_at`)
* Moves workflow input parameters to its own column to separate them from
  operational options. Adapts getters accordingly.
  (`Workflow.input_parameters`)
* Adds new method to retrieve the workflow owner's token.
  (`Workflow.get_owner_access_token`)
* Introduces new utility function to retrieve workflows by `uuid` or name.
  (`_get_workflow_with_uuid_or_name`)
* Introduces new fields for interactive sessions: `interactive_session`,
  `interactive_session_name` and `interactive_session_type`. Note that with
  current design only one interactive session per workflow is supported.
* Adds a new enumeration for possible job statuses. (`JobStatus`)
* Adds new field to identify jobs in the underlying compute backend.
  (`Job.backend_job_id`)

## 0.4.0 (2018-11-06)

* Stores `reana.yaml` in database models.
* Adds Workflow specification and parameter getters.
* Adds support for Python 3.7.
* Changes license to MIT.

## 0.3.0 (2018-08-10)

* This package is a result of refactoring [reana-commons](https://reana-commons.readthedocs.io/).
* Provides common REANA models.
* Provides database connection logic.
