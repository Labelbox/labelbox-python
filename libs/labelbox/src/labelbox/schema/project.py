import json
import logging
import time
import warnings
from collections import namedtuple
from datetime import datetime, timezone
from string import Template
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Tuple,
    Union,
    get_args,
)

from labelbox.schema.annotation_import import LabelImport, MALPredictionImport
from lbox.exceptions import (
    InvalidQueryError,
    LabelboxError,
    ProcessingWaitTimeout,
    ResourceNotFoundError,
    error_message_for_unparsed_graphql_error,
)  # type: ignore

from labelbox import utils
from labelbox.orm import query
from labelbox.orm.db_object import DbObject, Deletable, Updateable
from labelbox.orm.model import Entity, Field, Relationship
from labelbox.pagination import PaginatedCollection
from labelbox.schema.consensus_settings import ConsensusSettings
from labelbox.schema.create_batches_task import CreateBatchesTask
from labelbox.schema.data_row import DataRow
from labelbox.schema.export_filters import (
    ProjectExportFilters,
    build_filters,
)
from labelbox.schema.project_sync import (
    ProjectSyncEntry,
    ProjectSyncResult,
    _to_gql_input,
)
from labelbox.schema.export_params import ProjectExportParams
from labelbox.schema.export_task import ExportTask
from labelbox.schema.identifiable import DataRowIdentifier
from labelbox.schema.identifiables import (
    DataRowIdentifiers,
)
from labelbox.schema.task_assignment_status import TaskAssignmentStatus
from labelbox.schema.labeling_service import (
    LabelingService,
    LabelingServiceStatus,
)
from labelbox.schema import label_version as _label_version
from labelbox.schema import performance as _performance
from labelbox.schema.labeling_service_dashboard import LabelingServiceDashboard
from labelbox.schema.media_type import MediaType
from labelbox.schema.model_config import ModelConfig
from labelbox.schema.ontology_kind import (
    EditorTaskType,
    UploadType,
)
from labelbox.schema.project_model_config import ProjectModelConfig
from labelbox.schema.project_overview import (
    ProjectOverview,
    ProjectOverviewDetailed,
)
from labelbox.schema.issue import (
    Issue,
    IssueStatus,
    _ISSUE_FIELDS,
    _parse_issue,
)
from labelbox.schema.issue_category import IssueCategory
from labelbox.schema.issue_position import (
    MEDIA_TYPE_POSITION_MAP,
    IssuePosition,
)
from labelbox.schema.label import Label
from labelbox.schema.workflow import ProjectWorkflow
from labelbox.schema.resource_tag import ResourceTag
from labelbox.schema.task import Task
from labelbox.schema.task_queue import TaskQueue

if TYPE_CHECKING:
    pass


_MAX_BATCH_IDS = 1000


def _validate_batch_ids(batch_ids: List[str]) -> None:
    if not isinstance(batch_ids, list):
        raise ValueError("batch_ids filter expects a list.")
    if len(batch_ids) == 0:
        raise ValueError("batch_ids filter expects a non-empty list.")
    if len(batch_ids) > _MAX_BATCH_IDS:
        raise ValueError(
            f"batch_ids filter only supports a max of {_MAX_BATCH_IDS} items."
        )


DataRowPriority = int
LabelingParameterOverrideInput = Tuple[DataRowIdentifier, DataRowPriority]

logger = logging.getLogger(__name__)
MAX_SYNC_BATCH_ROW_COUNT = 1_000


def validate_labeling_parameter_overrides(
    data: List[LabelingParameterOverrideInput],
) -> None:
    for idx, row in enumerate(data):
        data_row_identifier = row[0]
        priority = row[1]
        if not isinstance(data_row_identifier, get_args(DataRowIdentifier)):
            raise TypeError(
                f"Data row identifier should be of type DataRowIdentifier. Found {type(data_row_identifier)}."
            )
        if len(row) < 2:
            raise TypeError(
                f"Data must be a list of tuples each containing two elements: a  DataRowIdentifier and priority (int). Found {len(row)} items. Index: {idx}"
            )
        if not isinstance(priority, int):
            id = data_row_identifier.key
            raise TypeError(
                f"Priority must be an int. Found {type(priority)} for data_row_identifier {id}"
            )


class Project(DbObject, Updateable, Deletable):
    """A Project is a container that includes a labeling frontend, an ontology,
    datasets and labels.

    Attributes:
        name (str)
        description (str)
        updated_at (datetime)
        created_at (datetime)
        setup_complete (datetime)
        last_activity_time (datetime)
        auto_audit_number_of_labels (int)
        auto_audit_percentage (float)
        is_benchmark_enabled (bool)
        is_consensus_enabled (bool)

        created_by (Relationship): `ToOne` relationship to User
        organization (Relationship): `ToOne` relationship to Organization
        labeling_frontend (Relationship): `ToOne` relationship to LabelingFrontend
        labeling_frontend_options (Relationship): `ToMany` relationship to LabelingFrontendOptions
        labeling_parameter_overrides (Relationship): `ToMany` relationship to LabelingParameterOverride
        webhooks (Relationship): `ToMany` relationship to Webhook
        benchmarks (Relationship): `ToMany` relationship to Benchmark
        ontology (Relationship): `ToOne` relationship to Ontology
        task_queues (Relationship): `ToMany` relationship to TaskQueue
    """

    name = Field.String("name")
    description = Field.String("description")
    updated_at = Field.DateTime("updated_at")
    created_at = Field.DateTime("created_at")
    setup_complete = Field.DateTime("setup_complete")
    last_activity_time = Field.DateTime("last_activity_time")
    auto_audit_number_of_labels = Field.Int("auto_audit_number_of_labels")
    auto_audit_percentage = Field.Float("auto_audit_percentage")
    # Bind data_type and allowedMediaTYpe using the GraphQL type MediaType
    media_type = Field.Enum(MediaType, "media_type", "allowedMediaType")
    editor_task_type = Field.Enum(EditorTaskType, "editor_task_type")
    data_row_count = Field.Int("data_row_count")
    model_setup_complete: Field = Field.Boolean("model_setup_complete")
    upload_type: Field = Field.Enum(UploadType, "upload_type")
    is_benchmark_enabled = Field.Boolean("is_benchmark_enabled")
    is_consensus_enabled = Field.Boolean("is_consensus_enabled")

    # Relationships
    created_by = Relationship.ToOne("User", False, "created_by")
    organization = Relationship.ToOne("Organization", False)
    labeling_frontend = Relationship.ToOne(
        "LabelingFrontend",
        config=Relationship.Config(disconnect_supported=False),
    )
    labeling_frontend_options = Relationship.ToMany(
        "LabelingFrontendOptions", False, "labeling_frontend_options"
    )
    labeling_parameter_overrides = Relationship.ToMany(
        "LabelingParameterOverride", False, "labeling_parameter_overrides"
    )
    webhooks = Relationship.ToMany("Webhook", False)
    benchmarks = Relationship.ToMany("Benchmark", False)
    ontology = Relationship.ToOne("Ontology", True)

    #
    _wait_processing_max_seconds = 3600

    def is_chat_evaluation(self) -> bool:
        """
        Returns:
            True if this project is a live chat evaluation project, False otherwise
        """
        return (
            self.media_type == MediaType.Conversational
            and self.editor_task_type == EditorTaskType.ModelChatEvaluation
        )

    def is_auto_data_generation(self) -> bool:
        return self.upload_type == UploadType.Auto  # type: ignore

    # we test not only the project ontology is None, but also a default empty ontology that we create when we attach a labeling front end in createLabelingFrontendOptions
    def is_empty_ontology(self) -> bool:
        ontology = self.ontology()  # type: ignore
        return ontology is None or (
            len(ontology.tools()) == 0 and len(ontology.classifications()) == 0
        )

    def project_model_configs(self):
        query_str = """query ProjectModelConfigsPyApi($id: ID!) {
            project(where: {id : $id}) {
                projectModelConfigs {
                    id
                    modelConfigId
                    modelConfig {
                        id
                        modelId
                        inferenceParams
                    }
                    projectId
                }
            }
        }"""
        data = {"id": self.uid}
        res = self.client.execute(query_str, data)
        return [
            ProjectModelConfig(self.client, projectModelConfig)
            for projectModelConfig in res["project"]["projectModelConfigs"]
        ]

    def update(self, **kwargs):
        """Updates this project with the specified attributes

        Args:
            kwargs: a dictionary containing attributes to be upserted

        Note that the queue_mode cannot be changed after a project has been created.

        Additionally, the quality setting cannot be changed after a project has been created. The quality mode
        for a project is inferred through the following attributes:

        Benchmark:
            auto_audit_number_of_labels = 1 and auto_audit_percentage = 1.0

        Consensus:
            auto_audit_number_of_labels > 1 or auto_audit_percentage <= 1.0

        Attempting to switch between benchmark and consensus modes is an invalid operation and will result
        in an error.
        """

        media_type = kwargs.get("media_type")
        if media_type:
            if MediaType.is_supported(media_type):
                kwargs["media_type"] = media_type.value
            else:
                raise TypeError(
                    f"{media_type} is not a valid media type. Use"
                    f" any of {MediaType.get_supported_members()}"
                    " from MediaType. Example: MediaType.Image."
                )

        return super().update(**kwargs)

    def members(self) -> PaginatedCollection:
        """Fetch all current members for this project

        Returns:
            A `PaginatedCollection` of `ProjectMember`s

        """
        id_param = "projectId"
        query_str = """query ProjectMemberOverviewPyApi($%s: ID!) {
             project(where: {id : $%s}) { id members(skip: %%d first: %%d){ id user { %s } role { id name } accessFrom }
           }
        }""" % (id_param, id_param, query.results_query_part(Entity.User))
        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: str(self.uid)},
            ["project", "members"],
            ProjectMember,
        )

    def update_project_resource_tags(
        self, resource_tag_ids: List[str]
    ) -> List[ResourceTag]:
        """Creates project resource tags

        Args:
            resource_tag_ids
        Returns:
            a list of ResourceTag ids that was created.
        """
        project_id_param = "projectId"
        tag_ids_param = "resourceTagIds"

        query_str = """mutation UpdateProjectResourceTagsPyApi($%s:ID!,$%s:[String!]) {
            project(where:{id:$%s}){updateProjectResourceTags(input:{%s:$%s}){%s}}}""" % (
            project_id_param,
            tag_ids_param,
            project_id_param,
            tag_ids_param,
            tag_ids_param,
            query.results_query_part(ResourceTag),
        )

        res = self.client.execute(
            query_str,
            {project_id_param: self.uid, tag_ids_param: resource_tag_ids},
        )

        return [
            ResourceTag(self.client, tag)
            for tag in res["project"]["updateProjectResourceTags"]
        ]

    def get_resource_tags(self) -> List[ResourceTag]:
        """
        Returns tags for a project
        """
        query_str = """query GetProjectResourceTagsPyApi($projectId: ID!) {
            project(where: {id: $projectId}) {
                name
                resourceTags {%s}
            }
            }""" % (query.results_query_part(ResourceTag))

        results = self.client.execute(query_str, {"projectId": self.uid})[
            "project"
        ]["resourceTags"]

        return [ResourceTag(self.client, tag) for tag in results]

    def label_versions(
        self,
        label=None,
        data_row=None,
        created_by=None,
        created_after: Optional[_label_version.DateTimeLike] = None,
        created_before: Optional[_label_version.DateTimeLike] = None,
        include_annotations: bool = True,
        page_size: int = 100,
    ) -> PaginatedCollection:
        """Returns the recorded versions of this project's labels, oldest first.

        A version is recorded at each hand-off: when a label is submitted or
        saved from the editor, approved or rejected in a review step,
        submitted from a rework step, or moved into a rework step. Review and
        rework edit the same label, so one label's versions show what each
        reviewer and rework changed. A review decision on a whole data row
        records a version for each label on it, all with the same time and
        reviewer. Autosaves and drafts record none, there
        are none from before recording was enabled for the project, and
        versions are never changed or deleted.

        You see the versions of the labels you may read: only your own
        without permission to see other users' labels, and only labels your
        organization made in another organization's project without
        permission to see all labels.

        Args:
            label (str or Label): Optional. Only this label's versions.
            data_row (str or DataRow): Optional. Only versions of labels on
                this data row.
            created_by (str or User): Optional. Only versions whose hand-off
                this user made (the labeler or reviewer).
            created_after (datetime or str): Optional. Only versions recorded
                at or after this time. Naive datetimes are read as UTC.
            created_before (datetime or str): Optional. Only versions recorded
                before this time.
            include_annotations (bool): Also read each version's annotations
                (``label`` and ``label_json``). Defaults to True.
            page_size (int): Versions fetched per request, at most 100.

        Returns:
            PaginatedCollection of LabelVersion, fetched a page at a time as
            you iterate.

        Raises:
            lbox.exceptions.AuthorizationError: You may not read this
                project's labels, or the API key does not allow it.
            ValueError: A bad page size or time range.

        Example:
            >>> for version in project.label_versions(data_row=data_row_id):
            >>>     print(version.label_id, version.action,
            >>>           version.created_by_email,
            >>>           version.stage and version.stage.name)
            >>>
            >>> # Everything reviewers did in October, without annotations.
            >>> october = project.label_versions(
            >>>     created_after="2026-10-01T00:00:00Z",
            >>>     created_before="2026-11-01T00:00:00Z",
            >>>     include_annotations=False)
        """
        return _label_version.get_label_versions(
            self.client,
            self.uid,
            label=label,
            data_row=data_row,
            created_by=created_by,
            created_after=created_after,
            created_before=created_before,
            include_annotations=include_annotations,
            page_size=page_size,
        )

    def labels(
        self, datasets=None, order_by=None, created_by=None
    ) -> PaginatedCollection:
        """Custom relationship expansion method to support limited filtering.

        Args:
            datasets (iterable of Dataset): Optional collection of Datasets
                whose Labels are sought. If not provided, all Labels in
                this Project are returned.
            order_by (None or (Field, Field.Order)): Ordering clause.
            created_by (str or User): Optional. Filter labels by the user who created them.
                Can be a user ID string or a User object.

        Returns:
            PaginatedCollection of Labels matching the filters.

        Example:
            >>> # Get all labels
            >>> all_labels = project.labels()
            >>>
            >>> # Get labels by specific user
            >>> user_labels = project.labels(created_by=user_id)
            >>> # or
            >>> user_labels = project.labels(created_by=user_object)
        """
        Label = Entity.Label

        if datasets or order_by:
            warnings.warn(
                "The datasets and order_by arguments are deprecated and will be removed in the next major release.",
                DeprecationWarning,
                stacklevel=2,
            )

        # Build where clause
        where_clauses = []

        if datasets is not None:
            dataset_ids = ", ".join(
                '"%s"' % dataset.uid for dataset in datasets
            )
            where_clauses.append(
                f"dataRow: {{dataset: {{id_in: [{dataset_ids}]}}}}"
            )

        if created_by is not None:
            # Handle both User object and user_id string
            user_id = (
                created_by.uid if hasattr(created_by, "uid") else created_by
            )
            where_clauses.append(f'createdBy: {{id: "{user_id}"}}')

        if where_clauses:
            where = " where:{" + ", ".join(where_clauses) + "}"
        else:
            where = ""

        if order_by is not None:
            query.check_order_by_clause(Label, order_by)
            order_by_str = "orderBy: %s_%s" % (
                order_by[0].graphql_name,
                order_by[1].name.upper(),
            )
        else:
            order_by_str = ""

        id_param = "projectId"
        query_str = """query GetProjectLabelsPyApi($%s: ID!)
            {project (where: {id: $%s})
                {labels (skip: %%d first: %%d %s %s) {%s}}}""" % (
            id_param,
            id_param,
            where,
            order_by_str,
            query.results_query_part(Label),
        )

        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: self.uid},
            ["project", "labels"],
            Label,
        )

    def delete_labels_by_user(self, user_id: str) -> int:
        """Soft deletes all labels created by a specific user in this project.

        This performs a soft delete (sets deleted=true in the database).
        The labels will no longer appear in queries but remain in the database.
        Labels are deleted in chunks of 500 to avoid overwhelming the API.

        Args:
            user_id (str): The ID of the user whose labels to delete.

        Returns:
            int: Number of labels deleted.

        Example:
            >>> project = client.get_project(project_id)
            >>> deleted_count = project.delete_labels_by_user(user_id)
            >>> print(f"Deleted {deleted_count} labels")
        """
        labels_to_delete = list(self.labels(created_by=user_id))

        if not labels_to_delete:
            return 0

        chunk_size = 500
        total_deleted = 0

        for i in range(0, len(labels_to_delete), chunk_size):
            chunk = labels_to_delete[i : i + chunk_size]
            Entity.Label.bulk_delete(chunk)
            total_deleted += len(chunk)

        return total_deleted

    def export(
        self,
        task_name: Optional[str] = None,
        filters: Optional[ProjectExportFilters] = None,
        params: Optional[ProjectExportParams] = None,
    ) -> ExportTask:
        """
        Creates a project export task with the given params and returns the task.

        >>>     task = project.export(
        >>>         filters={
        >>>             "last_activity_at": ["2000-01-01 00:00:00", "2050-01-01 00:00:00"],
        >>>             "label_created_at": ["2000-01-01 00:00:00", "2050-01-01 00:00:00"],
        >>>             "data_row_ids": [DATA_ROW_ID_1, DATA_ROW_ID_2, ...] # or global_keys: [DATA_ROW_GLOBAL_KEY_1, DATA_ROW_GLOBAL_KEY_2, ...]
        >>>             "batch_ids": [BATCH_ID_1, BATCH_ID_2, ...]
        >>>         },
        >>>         params={
        >>>             "performance_details": False,
        >>>             "label_details": True
        >>>         })
        >>>     task.wait_till_done()
        >>>     task.result
        """
        task, _ = self._export(task_name, filters, params, streamable=True)
        return ExportTask(task)

    def export_v2(
        self,
        task_name: Optional[str] = None,
        filters: Optional[ProjectExportFilters] = None,
        params: Optional[ProjectExportParams] = None,
    ) -> Union[Task, ExportTask]:
        """
        Creates a project export task with the given params and returns the task.

        For more information visit: https://docs.labelbox.com/docs/exports-v2#export-from-a-project-python-sdk

        >>>     task = project.export_v2(
        >>>         filters={
        >>>             "last_activity_at": ["2000-01-01 00:00:00", "2050-01-01 00:00:00"],
        >>>             "label_created_at": ["2000-01-01 00:00:00", "2050-01-01 00:00:00"],
        >>>             "data_row_ids": [DATA_ROW_ID_1, DATA_ROW_ID_2, ...] # or global_keys: [DATA_ROW_GLOBAL_KEY_1, DATA_ROW_GLOBAL_KEY_2, ...]
        >>>             "batch_ids": [BATCH_ID_1, BATCH_ID_2, ...]
        >>>         },
        >>>         params={
        >>>             "performance_details": False,
        >>>             "label_details": True
        >>>         })
        >>>     task.wait_till_done()
        >>>     task.result
        """

        warnings.warn(
            "The method export_v2 for Project is deprecated and will be removed in the next major release. Use the export method instead.",
            DeprecationWarning,
            stacklevel=2,
        )

        task, is_streamable = self._export(task_name, filters, params)
        if is_streamable:
            return ExportTask(task, True)
        return task

    def _export(
        self,
        task_name: Optional[str] = None,
        filters: Optional[ProjectExportFilters] = None,
        params: Optional[ProjectExportParams] = None,
        streamable: bool = False,
    ) -> Tuple[Task, bool]:
        _params = params or ProjectExportParams(
            {
                "attachments": False,
                "embeddings": False,
                "metadata_fields": False,
                "data_row_details": False,
                "project_details": False,
                "performance_details": False,
                "label_details": False,
                "media_type_override": None,
                "interpolated_frames": False,
            }
        )

        _filters = filters or ProjectExportFilters(
            {
                "last_activity_at": None,
                "label_created_at": None,
                "data_row_ids": None,
                "global_keys": None,
                "batch_ids": None,
                "workflow_status": None,
            }
        )

        mutation_name = "exportDataRowsInProject"
        create_task_query_str = (
            f"mutation {mutation_name}PyApi"
            f"($input: ExportDataRowsInProjectInput!)"
            f"{{{mutation_name}(input: $input){{taskId isStreamable}}}}"
        )

        media_type_override = _params.get("media_type_override", None)
        query_params: Dict[str, Any] = {
            "input": {
                "taskName": task_name,
                "isStreamableReady": True,
                "filters": {
                    "projectId": self.uid,
                    "searchQuery": {
                        "scope": None,
                        "query": [],
                    },
                },
                "params": {
                    "mediaTypeOverride": media_type_override.value
                    if media_type_override is not None
                    else None,
                    "includeAttachments": _params.get("attachments", False),
                    "includeEmbeddings": _params.get("embeddings", False),
                    "includeMetadata": _params.get("metadata_fields", False),
                    "includeDataRowDetails": _params.get(
                        "data_row_details", False
                    ),
                    "includeProjectDetails": _params.get(
                        "project_details", False
                    ),
                    "includePerformanceDetails": _params.get(
                        "performance_details", False
                    ),
                    "includeLabelDetails": _params.get("label_details", False),
                    "includeInterpolatedFrames": _params.get(
                        "interpolated_frames", False
                    ),
                },
                "streamable": streamable,
            }
        }

        search_query = build_filters(self.client, _filters)
        query_params["input"]["filters"]["searchQuery"]["query"] = search_query

        res = self.client.execute(
            create_task_query_str, query_params, error_log_key="errors"
        )
        res = res[mutation_name]
        task_id = res["taskId"]
        is_streamable = res["isStreamable"]
        return Task.get_task(self.client, task_id), is_streamable

    def export_issues(self, status=None) -> str:
        """Calls the server-side Issues exporting that
        returns the URL to that payload.

        Args:
            status (string): valid values: Open, Resolved
        Returns:
            URL of the data file with this Project's issues.
        """
        id_param = "projectId"
        status_param = "status"
        query_str = """query GetProjectIssuesExportPyApi($%s: ID!, $%s: IssueStatus) {
            project(where: { id: $%s }) {
                issueExportUrl(where: { status: $%s })
            }
        }""" % (id_param, status_param, id_param, status_param)

        valid_statuses = {None, "Open", "Resolved"}

        if status not in valid_statuses:
            raise ValueError(
                "status must be in {}. Found {}".format(valid_statuses, status)
            )

        res = self.client.execute(
            query_str, {id_param: self.uid, status_param: status}
        )

        res = res["project"]

        logger.debug("Project '%s' issues export, link generated", self.uid)

        return res.get("issueExportUrl")

    def upsert_instructions(self, instructions_file: str) -> None:
        """
        * Uploads instructions to the UI. Running more than once will replace the instructions

        Args:
            instructions_file (str): Path to a local file.
                * Must be a pdf or html file

        Raises:
            ValueError:
                * instructions file must have a ".pdf" or ".html" extension
        """
        frontend = self.labeling_frontend()

        if frontend.name != "Editor":
            logger.warning(
                "This function has only been tested to work with the Editor front end. Found %s",
                frontend.name,
            )

        supported_instruction_formats = (".pdf", ".html")
        if not instructions_file.endswith(supported_instruction_formats):
            raise ValueError(
                f"instructions_file must be a pdf or html file. Found {instructions_file}"
            )

        instructions_url = self.client.upload_file(instructions_file)

        query_str = """mutation setprojectinsructionsPyApi($projectId: ID!, $instructions_url: String!) {
                setProjectInstructions(
                    where: {id: $projectId},
                    data: {instructionsUrl: $instructions_url}
                ) {
                    id
                    ontology {
                    id
                    options
                    }
                }
            }"""

        self.client.execute(
            query_str,
            {"projectId": self.uid, "instructions_url": instructions_url},
        )

    def labeler_performance(self) -> PaginatedCollection:
        """Returns the labeler performances for this Project.

        Returns:
            A PaginatedCollection of LabelerPerformance objects.
        """
        id_param = "projectId"
        query_str = """query LabelerPerformancePyApi($%s: ID!) {
            project(where: {id: $%s}) {
                labelerPerformance(skip: %%d first: %%d) {
                    count user {%s} secondsPerLabel totalTimeLabeling consensus
                    averageBenchmarkAgreement lastActivityTime}
            }}""" % (id_param, id_param, query.results_query_part(Entity.User))

        def create_labeler_performance(client, result):
            result["user"] = Entity.User(client, result["user"])
            # python isoformat doesn't accept Z as utc timezone
            result["lastActivityTime"] = utils.format_iso_from_string(
                result["lastActivityTime"].replace("Z", "+00:00")
            )
            return LabelerPerformance(
                **{
                    utils.snake_case(key): value
                    for key, value in result.items()
                }
            )

        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: self.uid},
            ["project", "labelerPerformance"],
            create_labeler_performance,
        )

    def review_metrics(self, net_score) -> int:
        """Returns this Project's review metrics.

        Args:
            net_score (None or Review.NetScore): Indicates desired metric.
        Returns:
            int, aggregation count of reviews for given `net_score`.
        """
        if net_score not in (None,) + tuple(Entity.Review.NetScore):
            raise InvalidQueryError(
                "Review metrics net score must be either None "
                "or one of Review.NetScore values"
            )
        id_param = "projectId"
        net_score_literal = "None" if net_score is None else net_score.name
        query_str = """query ProjectReviewMetricsPyApi($%s: ID!){
            project(where: {id:$%s})
            {reviewMetrics {labelAggregate(netScore: %s) {count}}}
        }""" % (id_param, id_param, net_score_literal)
        res = self.client.execute(query_str, {id_param: self.uid})
        return res["project"]["reviewMetrics"]["labelAggregate"]["count"]

    def connect_ontology(self, ontology) -> None:
        """
        Connects the ontology to the project. If an editor is not setup, it will be connected as well.
        This method can be used to change the project's ontology.

        Note: For live chat model evaluation projects, the editor setup is skipped because it is automatically setup when the project is created.

        Args:
            ontology (Ontology): The ontology to attach to the project

        Raises:
            ValueError: If ontology and project have different media types and ontology has a media type set
        """
        # Check media type compatibility
        if (
            self.media_type != ontology.media_type
            and not ontology.media_type == MediaType.Unknown
        ):
            raise ValueError(
                "Ontology and project must share the same type, unless the ontology has no type."
            )

        # Check if project has labels and warn user
        if self.get_label_count() > 0:
            warnings.warn(
                "Project has labels. The new ontology must contain all annotation types."
            )

        if (
            self.labeling_frontend() is None
        ):  # Chat evaluation projects are automatically set up via the same api that creates a project
            self._connect_default_labeling_front_end(
                ontology_as_dict={"tools": [], "classifications": []}
            )

        query_str = """mutation ConnectOntologyPyApi($projectId: ID!, $ontologyId: ID!){
            project(where: {id: $projectId}) {connectOntology(ontologyId: $ontologyId) {id}}}"""
        self.client.execute(
            query_str, {"ontologyId": ontology.uid, "projectId": self.uid}
        )
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _connect_default_labeling_front_end(self, ontology_as_dict: dict):
        labeling_frontend = self.labeling_frontend()
        if (
            labeling_frontend is None
        ):  # Chat evaluation projects are automatically set up via the same api that creates a project
            warnings.warn("Connecting default labeling editor for the project.")
            labeling_frontend = next(
                self.client._get_labeling_frontends(
                    where=Entity.LabelingFrontend.name == "Editor"
                )
            )
            self.labeling_frontend.connect(labeling_frontend)

        if not isinstance(ontology_as_dict, str):
            labeling_frontend_options_str = json.dumps(ontology_as_dict)
        else:
            labeling_frontend_options_str = ontology_as_dict

        LFO = Entity.LabelingFrontendOptions
        self.client._create(
            LFO,
            {
                LFO.project: self,
                LFO.labeling_frontend: labeling_frontend,
                LFO.customization_options: labeling_frontend_options_str,
            },
        )

    def get_mal_prediction_imports(self) -> PaginatedCollection:
        """Returns mal prediction import objects which are used in model-assisted labeling associated with the project.

        Returns:
            PaginatedCollection
        """

        id_param = "projectId"
        query_str = """
        query getModelAssistedLabelingPredictionImportsPyApi($%s: ID!) {
            modelAssistedLabelingPredictionImports(skip: %%d, first: %%d, where: { projectId: $%s  }) { %s }}
        """ % (
            id_param,
            id_param,
            query.results_query_part(MALPredictionImport),
        )

        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: self.uid},
            ["modelAssistedLabelingPredictionImports"],
            MALPredictionImport,
        )

    def get_label_imports(self) -> PaginatedCollection:
        """Returns label import objects associated with the project.

        Returns:
            PaginatedCollection
        """

        id_param = "projectId"
        query_str = """
        query getLabelImportsPyApi($%s: ID!) {
            labelImports(skip: %%d, first: %%d, where: { projectId: $%s  }) { %s }}
        """ % (
            id_param,
            id_param,
            query.results_query_part(LabelImport),
        )

        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: self.uid},
            ["labelImports"],
            LabelImport,
        )

    def create_batch(
        self,
        name: str,
        data_rows: Optional[List[Union[str, DataRow]]] = None,
        priority: int = 5,
        consensus_settings: Optional[Dict[str, Any]] = None,
        global_keys: Optional[List[str]] = None,
    ):
        """
        Creates a new batch for a project. One of `global_keys` or `data_rows` must be provided, but not both. A
            maximum of 100,000 data rows can be added to a batch.

        Args:
            name: a name for the batch, must be unique within a project
            data_rows: Either a list of `DataRows` or Data Row ids.
            global_keys: global keys for data rows to add to the batch.
            priority: An optional priority for the Data Rows in the Batch. 1 highest -> 5 lowest
            consensus_settings: An optional dictionary with consensus settings: {'number_of_labels': 3,
                'coverage_percentage': 0.1}

        Returns: the created batch

        Raises:
            lbox.exceptions.ValueError if a project is not batch mode, if the project is auto data generation, if the batch exceeds 100k data rows
        """

        if (
            self.is_auto_data_generation() and not self.is_chat_evaluation()
        ):  # NOTE live chat evaluatiuon projects in sdk do not pre-generate data rows, but use batch as all other projects
            raise ValueError(
                "Cannot create batches for auto data generation projects"
            )

        dr_ids = []
        if data_rows is not None:
            for dr in data_rows:
                if isinstance(dr, Entity.DataRow):
                    dr_ids.append(dr.uid)
                elif isinstance(dr, str):
                    dr_ids.append(dr)
                else:
                    raise ValueError(
                        "`data_rows` must be DataRow ids or DataRow objects"
                    )

        if data_rows is not None:
            row_count = len(dr_ids)
        elif global_keys is not None:
            row_count = len(global_keys)
        else:
            row_count = 0

        if row_count > 100_000:
            raise ValueError(
                "Batch exceeds max size, break into smaller batches"
            )
        if not row_count:
            raise ValueError("You need at least one data row in a batch")

        self._wait_until_data_rows_are_processed(
            dr_ids, global_keys, self._wait_processing_max_seconds
        )

        if consensus_settings:
            consensus_settings = ConsensusSettings(
                **consensus_settings
            ).model_dump(by_alias=True)

        if row_count >= MAX_SYNC_BATCH_ROW_COUNT:
            return self._create_batch_async(
                name, dr_ids, global_keys, priority, consensus_settings
            )
        else:
            return self._create_batch_sync(
                name, dr_ids, global_keys, priority, consensus_settings
            )

    def create_batches(
        self,
        name_prefix: str,
        data_rows: Optional[List[Union[str, DataRow]]] = None,
        global_keys: Optional[List[str]] = None,
        priority: int = 5,
        consensus_settings: Optional[Dict[str, Any]] = None,
    ) -> CreateBatchesTask:
        """
        Creates batches for a project from a list of data rows. One of `global_keys` or `data_rows` must be provided,
        but not both. When more than 100k data rows are specified and thus multiple batches are needed, the specific
        batch that each data row will be placed in is undefined.

        Batches will be created with the specified name prefix and a unique suffix. The suffix will be a 4-digit
        number starting at 0000. For example, if the name prefix is "batch" and 3 batches are created, the names
        will be "batch0000", "batch0001", and "batch0002". This method will throw an error if a batch with the same
        name already exists.

        Args:
            name_prefix: a prefix for the batch names, must be unique within a project
            data_rows: Either a list of `DataRows` or Data Row ids.
            global_keys: global keys for data rows to add to the batch.
            priority: An optional priority for the Data Rows in the Batch. 1 highest -> 5 lowest
            consensus_settings: An optional dictionary with consensus settings: {'number_of_labels': 3,
                'coverage_percentage': 0.1}

        Returns: a task for the created batches
        """

        dr_ids = []
        if data_rows is not None:
            for dr in data_rows:
                if isinstance(dr, Entity.DataRow):
                    dr_ids.append(dr.uid)
                elif isinstance(dr, str):
                    dr_ids.append(dr)
                else:
                    raise ValueError(
                        "`data_rows` must be DataRow ids or DataRow objects"
                    )

        self._wait_until_data_rows_are_processed(
            dr_ids, global_keys, self._wait_processing_max_seconds
        )

        if consensus_settings:
            consensus_settings = ConsensusSettings(
                **consensus_settings
            ).model_dump(by_alias=True)

        method = "createBatches"
        mutation_str = """mutation %sPyApi($projectId: ID!, $input: CreateBatchesInput!) {
                                      project(where: {id: $projectId}) {
                                        %s(input: $input) {
                                          tasks {
                                            batchUuid
                                            taskId
                                          }
                                        }
                                      }
                                    }
                                """ % (method, method)

        params = {
            "projectId": self.uid,
            "input": {
                "batchNamePrefix": name_prefix,
                "dataRowIds": dr_ids,
                "globalKeys": global_keys,
                "priority": priority,
                "consensusSettings": consensus_settings,
            },
        }

        tasks = self.client.execute(mutation_str, params)["project"][method][
            "tasks"
        ]
        batch_ids = [task["batchUuid"] for task in tasks]
        task_ids = [task["taskId"] for task in tasks]

        return CreateBatchesTask(self.client, self.uid, batch_ids, task_ids)

    def sync_external_project(
        self,
        entries: List[ProjectSyncEntry],
    ) -> ProjectSyncResult:
        """Syncs external project data — labels, metrics, and workflow state.

        Processing is asynchronous. The returned submission ID can be used
        to track the progress of the sync operation.

        Args:
            entries: A list of ProjectSyncEntry objects.

        Returns:
            A ProjectSyncResult containing the submission ID.
        """
        mutation_str = """mutation syncExternalProjectPyApi($input: SyncExternalProjectInput!) {
            syncExternalProject(input: $input) {
                submissionId
            }
        }"""

        params = {
            "input": {
                "projectId": self.uid,
                "entries": [_to_gql_input(e) for e in entries],
            }
        }

        response = self.client.execute(mutation_str, params)
        payload = response["syncExternalProject"]

        return ProjectSyncResult(submission_id=payload["submissionId"])

    def create_batches_from_dataset(
        self,
        name_prefix: str,
        dataset_id: str,
        priority: int = 5,
        consensus_settings: Optional[Dict[str, Any]] = None,
    ) -> CreateBatchesTask:
        """
        Creates batches for a project from a dataset, selecting only the data rows that are not already added to the
        project. When the dataset contains more than 100k data rows and multiple batches are needed, the specific batch
        that each data row will be placed in is undefined. Note that data rows may not be immediately available for a
        project after being added to a dataset; use the `_wait_until_data_rows_are_processed` method to ensure that
        data rows are available before creating batches.

        Batches will be created with the specified name prefix and a unique suffix. The suffix will be a 4-digit
        number starting at 0000. For example, if the name prefix is "batch" and 3 batches are created, the names
        will be "batch0000", "batch0001", and "batch0002". This method will throw an error if a batch with the same
        name already exists.

        Args:
            name_prefix: a prefix for the batch names, must be unique within a project
            dataset_id: the id of the dataset to create batches from
            priority: An optional priority for the Data Rows in the Batch. 1 highest -> 5 lowest
            consensus_settings: An optional dictionary with consensus settings: {'number_of_labels': 3,
                'coverage_percentage': 0.1}

        Returns: a task for the created batches
        """

        if consensus_settings:
            consensus_settings = ConsensusSettings(
                **consensus_settings
            ).model_dump(by_alias=True)

        method = "createBatchesFromDataset"
        mutation_str = """mutation %sPyApi($projectId: ID!, $input: CreateBatchesFromDatasetInput!) {
                                        project(where: {id: $projectId}) {
                                            %s(input: $input) {
                                              tasks {
                                                batchUuid
                                                taskId
                                              }
                                            }
                                        }
                                    }
                                """ % (method, method)

        params = {
            "projectId": self.uid,
            "input": {
                "batchNamePrefix": name_prefix,
                "datasetId": dataset_id,
                "priority": priority,
                "consensusSettings": consensus_settings,
            },
        }

        tasks = self.client.execute(mutation_str, params)["project"][method][
            "tasks"
        ]

        batch_ids = [task["batchUuid"] for task in tasks]
        task_ids = [task["taskId"] for task in tasks]

        return CreateBatchesTask(self.client, self.uid, batch_ids, task_ids)

    def _create_batch_sync(
        self, name, dr_ids, global_keys, priority, consensus_settings
    ):
        method = "createBatchV2"
        query_str = """mutation %sPyApi($projectId: ID!, $batchInput: CreateBatchInput!) {
                  project(where: {id: $projectId}) {
                    %s(input: $batchInput) {
                        batch {
                            %s
                        }
                        failedDataRowIds
                    }
                  }
                }
            """ % (method, method, query.results_query_part(Entity.Batch))
        params = {
            "projectId": self.uid,
            "batchInput": {
                "name": name,
                "dataRowIds": dr_ids,
                "globalKeys": global_keys,
                "priority": priority,
                "consensusSettings": consensus_settings,
            },
        }
        res = self.client.execute(
            query_str, params, timeout=180.0, experimental=True
        )["project"][method]
        batch = res["batch"]
        batch["size"] = res["batch"]["size"]
        return Entity.Batch(
            self.client,
            self.uid,
            batch,
            failed_data_row_ids=res["failedDataRowIds"],
        )

    def _create_batch_async(
        self,
        name: str,
        dr_ids: Optional[List[str]] = None,
        global_keys: Optional[List[str]] = None,
        priority: int = 5,
        consensus_settings: Optional[Dict[str, float]] = None,
    ):
        method = "createEmptyBatch"
        create_empty_batch_mutation_str = """mutation %sPyApi($projectId: ID!, $input: CreateEmptyBatchInput!) {
                                      project(where: {id: $projectId}) {
                                        %s(input: $input) {
                                            id
                                        }
                                      }
                                    }
                                """ % (method, method)

        params = {
            "projectId": self.uid,
            "input": {"name": name, "consensusSettings": consensus_settings},
        }

        res = self.client.execute(
            create_empty_batch_mutation_str,
            params,
            timeout=180.0,
            experimental=True,
        )["project"][method]
        batch_id = res["id"]

        method = "addDataRowsToBatchAsync"
        add_data_rows_mutation_str = """mutation %sPyApi($projectId: ID!, $input: AddDataRowsToBatchInput!) {
                                      project(where: {id: $projectId}) {
                                        %s(input: $input) {
                                          taskId
                                        }
                                      }
                                    }
                                """ % (method, method)

        params = {
            "projectId": self.uid,
            "input": {
                "batchId": batch_id,
                "dataRowIds": dr_ids,
                "globalKeys": global_keys,
                "priority": priority,
            },
        }

        res = self.client.execute(
            add_data_rows_mutation_str, params, timeout=180.0, experimental=True
        )["project"][method]

        task_id = res["taskId"]

        task = self._wait_for_task(task_id)
        if task.status != "COMPLETE":
            raise LabelboxError(
                "Batch was not created successfully: " + json.dumps(task.errors)
            )

        return self.client.get_batch(self.uid, batch_id)

    def get_label_count(self) -> int:
        """
        Returns: the total number of labels in this project.
        """

        query_str = """query LabelCountPyApi($projectId: ID!) {
            project(where: {id: $projectId}) {
                labelCount
            }
        }"""

        res = self.client.execute(query_str, {"projectId": self.uid})
        return res["project"]["labelCount"]

    def add_model_config(
        self, model_config_id: str, response_count: Optional[int] = None
    ) -> str:
        """Adds a model config to this project.

        Args:
            model_config_id (str): ID of a model config to add to this project.
            response_count (Optional[int]): Number of responses to generate. If not provided, uses the default.

        Returns:
            str, ID of the project model config association. This is needed for updating and deleting associations.
        """

        query = """mutation CreateProjectModelConfigPyApi($projectId: ID!, $modelConfigId: ID!, $responseCount: Int)  {
                    createProjectModelConfig(input: {projectId: $projectId, modelConfigId: $modelConfigId, responseCount: $responseCount}) {
                        projectModelConfigId
                    }
                }"""

        params = {
            "projectId": self.uid,
            "modelConfigId": model_config_id,
            "responseCount": response_count,
        }
        try:
            result = self.client.execute(query, params)
        except LabelboxError as e:
            if e.message.startswith(
                "Unknown error: "
            ):  # unfortunate hack to handle unparsed graphql errors
                error_content = error_message_for_unparsed_graphql_error(
                    e.message
                )
            else:
                error_content = e.message
            raise LabelboxError(message=error_content) from e

        if not result:
            raise ResourceNotFoundError(ModelConfig, params)
        return result["createProjectModelConfig"]["projectModelConfigId"]

    def delete_project_model_config(self, project_model_config_id: str) -> bool:
        """Deletes the association between a model config and this project.

        Args:
            project_model_config_id (str): ID of a project model config association to delete for this project.

        Returns:
            bool, indicates if the operation was a success.
        """
        query = """mutation DeleteProjectModelConfigPyApi($id: ID!)  {
                    deleteProjectModelConfig(input: {id: $id}) {
                        success
                    }
                }"""

        params = {
            "id": project_model_config_id,
        }
        result = self.client.execute(query, params)
        if not result:
            raise ResourceNotFoundError(ProjectModelConfig, params)
        return result["deleteProjectModelConfig"]["success"]

    def set_project_model_setup_complete(self) -> bool:
        """
        Sets the model setup is complete for this project.
        Once the project is marked as "setup complete", a user can not add  / modify delete existing project model configs.

        Returns:
            bool, indicates if the model setup is complete.

        NOTE: This method should only be used for live model evaluation projects.
            It will throw exception for all other types of projects.
            User Project is_chat_evaluation() method to check if the project is a live model evaluation project.
        """
        query = """mutation SetProjectModelSetupCompletePyApi($projectId: ID!) {
            setProjectModelSetupComplete(where: {id: $projectId}, data: {modelSetupComplete: true}) {
                modelSetupComplete
            }
        }"""

        result = self.client.execute(query, {"projectId": self.uid})
        self.model_setup_complete = result["setProjectModelSetupComplete"][
            "modelSetupComplete"
        ]
        return result["setProjectModelSetupComplete"]["modelSetupComplete"]

    def set_labeling_parameter_overrides(
        self, data: List[LabelingParameterOverrideInput]
    ) -> bool:
        """Adds labeling parameter overrides to this project.

        See information on priority here:
            https://docs.labelbox.com/en/configure-editor/queue-system#reservation-system

            >>> project.set_labeling_parameter_overrides([
            >>>     (data_row_gk1, 2), (data_row_gk2, 1)])

        Args:
            data (iterable): An iterable of tuples. Each tuple must contain
                (DataRowIdentifier, priority<int>) for the new override.
                DataRowIdentifier is an object representing a data row id or a global key. A DataIdentifier object can be a UniqueIds or GlobalKeys class.

                Priority:
                    * Data will be labeled in priority order.
                        - A lower number priority is labeled first.
                        - All signed 32-bit integers are accepted, from -2147483648 to 2147483647.
                    * Priority is not the queue position.
                        - The position is determined by the relative priority.
                        - E.g. [(data_row_1, 5,1), (data_row_2, 2,1), (data_row_3, 10,1)]
                            will be assigned in the following order: [data_row_2, data_row_1, data_row_3]
                    * The priority only effects items in the queue.
                        - Assigning a priority will not automatically add the item back into the queue.
        Returns:
            bool, indicates if the operation was a success.
        """
        data = [t[:2] for t in data]
        validate_labeling_parameter_overrides(data)

        template = Template(
            """mutation SetLabelingParameterOverridesPyApi($$projectId: ID!)
                {project(where: { id: $$projectId })
                {setLabelingParameterOverrides
                (dataWithDataRowIdentifiers: [$dataWithDataRowIdentifiers])
                {success}}}
            """
        )

        data_rows_with_identifiers = ""
        for data_row, priority in data:
            data_rows_with_identifiers += f'{{dataRowIdentifier: {{id: "{data_row.key}", idType: {data_row.id_type}}}, priority: {priority}}},'

        query_str = template.substitute(
            dataWithDataRowIdentifiers=data_rows_with_identifiers
        )
        res = self.client.execute(query_str, {"projectId": self.uid})
        return res["project"]["setLabelingParameterOverrides"]["success"]

    def update_data_row_labeling_priority(
        self,
        data_rows: DataRowIdentifiers,
        priority: int,
    ) -> bool:
        """
        Updates labeling parameter overrides to this project in bulk. This method allows up to 1 million data rows to be
        updated at once.

        See information on priority here:
            https://docs.labelbox.com/en/configure-editor/queue-system#reservation-system

        Args:
            data_rows: data row identifiers object to update priorities.
                DataRowIdentifier objects are lists of ids or global keys. A DataIdentifier object can be a UniqueIds or GlobalKeys class.
            priority (int): Priority for the new override. See above for more information.

        Returns:
            bool, indicates if the operation was a success.
        """

        if not isinstance(data_rows, get_args(DataRowIdentifiers)):
            raise TypeError("data_rows must be a DataRowIdentifiers object")

        method = "createQueuePriorityUpdateTask"
        priority_param = "priority"
        project_param = "projectId"
        data_rows_param = "dataRowIdentifiers"
        query_str = """mutation %sPyApi(
              $%s: Int!
              $%s: ID!
              $%s: QueuePriorityUpdateDataRowIdentifiersInput
            ) {
              project(where: { id: $%s }) {
                %s(
                  data: { priority: $%s, dataRowIdentifiers: $%s }
                ) {
                  taskId
                }
              }
            }
        """ % (
            method,
            priority_param,
            project_param,
            data_rows_param,
            project_param,
            method,
            priority_param,
            data_rows_param,
        )
        res = self.client.execute(
            query_str,
            {
                priority_param: priority,
                project_param: self.uid,
                data_rows_param: {
                    "ids": [id for id in data_rows],
                    "idType": data_rows.id_type,
                },
            },
        )["project"][method]

        task_id = res["taskId"]

        task = self._wait_for_task(task_id)
        if task.status != "COMPLETE":
            raise LabelboxError(
                "Priority was not updated successfully: "
                + json.dumps(task.errors)
            )
        return True

    def extend_reservations(self, queue_type) -> int:
        """Extends all the current reservations for the current user on the given
        queue type.
        Args:
            queue_type (str): Either "LabelingQueue" or "ReviewQueue"
        Returns:
            int, the number of reservations that were extended.
        """
        if queue_type not in ("LabelingQueue", "ReviewQueue"):
            raise InvalidQueryError("Unsupported queue type: %s" % queue_type)

        id_param = "projectId"
        query_str = """mutation ExtendReservationsPyApi($%s: ID!){
            extendReservations(projectId:$%s queueType:%s)}""" % (
            id_param,
            id_param,
            queue_type,
        )
        res = self.client.execute(query_str, {id_param: self.uid})
        return res["extendReservations"]

    def clear_queue_reservations(self, task_queue_id: str) -> Optional[int]:
        """Clears every reservation in one task queue of this project.

        Warning:
            This is destructive and cannot be undone. Every labeler or
            reviewer holding a data row in the queue loses it, and unsaved
            work on those data rows can be lost. Only reservations are
            cleared: no labels are deleted and no data rows are enqueued or
            moved. The data rows go back to the queue for anyone to pick up.

        Requires the project permission to clear all reservations (the Admin
        and Team Manager roles, or a custom role that grants it). Not
        supported on GitHub-integrated projects with the reservation
        lifecycle enabled.

        Args:
            task_queue_id: ID of a task queue of this project, from
                ``project.task_queues()``.
        Returns:
            The number of reservations the queue held when they were
            cleared, or ``None`` if that count could not be read (the
            reservations were still cleared).
        Raises:
            ResourceNotFoundError: If the task queue is not in this project.
            LabelboxError: If the reservations could not be cleared.
        """
        query_str = """mutation ClearQueueReservationsPyApi($input: ClearQueueReservationsInput!) {
            clearQueueReservations(input: $input) {
                success
                clearedReservationCount
            }
        }"""

        result = self.client.execute(
            query_str,
            {"input": {"projectId": self.uid, "queueId": task_queue_id}},
            raise_return_resource_not_found=True,
        )["clearQueueReservations"]
        if not result["success"]:
            raise LabelboxError(
                f"Reservations of task queue {task_queue_id} were not cleared"
            )
        return result["clearedReservationCount"]

    def bulk_assign_data_rows(
        self,
        user_id: str,
        data_row_ids: List[str],
        allowed_statuses: Optional[List[TaskAssignmentStatus]] = None,
    ) -> bool:
        """Assigns multiple data rows to a user in bulk.

        Reserves the specified data rows in the project's initial labeling
        queue for the given user. Only data rows whose current assignment
        status matches ``allowed_statuses`` will be assigned.

        Args:
            user_id: The ID of the user to assign the data rows to.
            data_row_ids: List of data row IDs to assign.
            allowed_statuses: Optional list of statuses that a data row must
                currently have in order to be assigned. Defaults to ``[FREE]``
                on the server (i.e. only unassigned rows). Pass
                ``[TaskAssignmentStatus.FREE, TaskAssignmentStatus.RESERVED]``
                to allow reassignment of already-reserved rows.
        Returns:
            True if the bulk assignment succeeded.
        Raises:
            LabelboxError: If the GraphQL mutation fails.
        """
        if not data_row_ids:
            return True

        query_str = """mutation BulkAssignDataRowsPyApi($input: BulkAssignDataRowsInput!) {
            bulkAssignDataRows(input: $input) {
                success
            }
        }"""

        input_dict: Dict[str, Any] = {
            "projectId": self.uid,
            "userId": user_id,
            "dataRowIds": data_row_ids,
        }
        if allowed_statuses is not None:
            input_dict["allowedStatuses"] = [s.value for s in allowed_statuses]

        result = self.client.execute(query_str, {"input": input_dict})
        return result["bulkAssignDataRows"]["success"]

    def enable_model_assisted_labeling(self, toggle: bool = True) -> bool:
        """Turns model assisted labeling either on or off based on input

        Args:
            toggle (bool): True or False boolean
        Returns:
            True if toggled on or False if toggled off
        """
        project_param = "project_id"
        show_param = "show"

        query_str = """mutation toggle_model_assisted_labelingPyApi($%s: ID!, $%s: Boolean!) {
            project(where: {id: $%s }) {
                showPredictionsToLabelers(show: $%s) {
                    id, showingPredictionsToLabelers
                }
            }
        }""" % (project_param, show_param, project_param, show_param)

        params = {project_param: self.uid, show_param: toggle}

        res = self.client.execute(query_str, params)
        return res["project"]["showPredictionsToLabelers"][
            "showingPredictionsToLabelers"
        ]

    def batches(self) -> PaginatedCollection:
        """Fetch all batches that belong to this project

        Returns:
            A `PaginatedCollection` of `Batch`es
        """
        id_param = "projectId"
        query_str = """query GetProjectBatchesPyApi($from: String, $first: PageSize, $%s: ID!) {
            project(where: {id: $%s}) {id
            batches(after: $from, first: $first) { nodes { %s } pageInfo { endCursor }}}}
        """ % (id_param, id_param, query.results_query_part(Entity.Batch))
        return PaginatedCollection(
            self.client,
            query_str,
            {id_param: self.uid},
            ["project", "batches", "nodes"],
            lambda client, res: Entity.Batch(client, self.uid, res),
            cursor_path=["project", "batches", "pageInfo", "endCursor"],
            experimental=True,
        )

    def task_queues(self) -> List[TaskQueue]:
        """Fetch all task queues that belong to this project

        Returns:
            A `List` of `TaskQueue`s
        """
        query_str = """query GetProjectTaskQueuesPyApi($projectId: ID!) {
              project(where: {id: $projectId}) {
                taskQueues {
                  %s
                }
              }
            }
        """ % (query.results_query_part(Entity.TaskQueue))

        task_queue_values = self.client.execute(
            query_str, {"projectId": self.uid}, timeout=180.0, experimental=True
        )["project"]["taskQueues"]

        return [
            Entity.TaskQueue(self.client, field_values)
            for field_values in task_queue_values
        ]

    def move_data_rows_to_task_queue(
        self,
        data_row_ids: DataRowIdentifiers,
        task_queue_id: Optional[str] = None,
    ):
        """

        Moves data rows to the specified task queue.

        Args:
            data_row_ids: a list of data row ids to be moved. This should be a DataRowIdentifiers object
                DataRowIdentifier objects are lists of ids or global keys. A DataIdentifier object can be a UniqueIds or GlobalKeys class.
            task_queue_id: the task queue id to be moved to, or None to specify the "Done" queue. Defaults to None.

        Returns:
            None if successful, or a raised error on failure

        Raises:
            ResourceNotFoundError: If the task queue or the project does
                not exist.
            LabelboxError: If the data rows could not be moved.

        """

        if not isinstance(data_row_ids, get_args(DataRowIdentifiers)):
            raise TypeError("data_rows must be a DataRowIdentifiers object")

        method = "createBulkAddRowsToQueueTask"
        query_str = (
            """mutation AddDataRowsToTaskQueueAsyncPyApi(
          $projectId: ID!
          $queueId: ID
          $dataRowIdentifiers: AddRowsToTaskQueueViaDataRowIdentifiersInput!
        ) {
          project(where: { id: $projectId }) {
            %s(
              data: { queueId: $queueId, dataRowIdentifiers: $dataRowIdentifiers }
            ) {
              taskId
            }
          }
        }
        """
            % method
        )

        try:
            result = self.client.execute(
                query_str,
                {
                    "projectId": self.uid,
                    "queueId": task_queue_id,
                    "dataRowIdentifiers": {
                        "ids": [id for id in data_row_ids],
                        "idType": data_row_ids.id_type,
                    },
                },
                timeout=180.0,
                experimental=True,
                raise_return_resource_not_found=True,
            )
        except ResourceNotFoundError as e:
            missing = (
                f"project {self.uid!r}"
                if task_queue_id is None
                else f"task queue {task_queue_id!r} or project {self.uid!r}"
            )
            raise ResourceNotFoundError(
                message=f"Data rows were not moved: {missing} was not found "
                f"({e.message})"
            ) from e
        task_id = result["project"][method]["taskId"]

        task = self._wait_for_task(task_id)
        if task.status != "COMPLETE":
            raise LabelboxError(
                "Data rows were not moved successfully: "
                + json.dumps(task.errors)
            )

    def _wait_for_task(self, task_id: str) -> Task:
        task = Task.get_task(self.client, task_id)
        task.wait_till_done()

        return task

    def _wait_until_data_rows_are_processed(
        self,
        data_row_ids: Optional[List[str]] = None,
        global_keys: Optional[List[str]] = None,
        wait_processing_max_seconds: int = _wait_processing_max_seconds,
        sleep_interval=30,
    ):
        """Wait until all the specified data rows are processed"""
        start_time = datetime.now()

        max_data_rows_per_poll = 100_000
        if data_row_ids is not None:
            for i in range(0, len(data_row_ids), max_data_rows_per_poll):
                chunk = data_row_ids[i : i + max_data_rows_per_poll]
                self._poll_data_row_processing_status(
                    chunk,
                    [],
                    start_time,
                    wait_processing_max_seconds,
                    sleep_interval,
                )

        if global_keys is not None:
            for i in range(0, len(global_keys), max_data_rows_per_poll):
                chunk = global_keys[i : i + max_data_rows_per_poll]
                self._poll_data_row_processing_status(
                    [],
                    chunk,
                    start_time,
                    wait_processing_max_seconds,
                    sleep_interval,
                )

    def _poll_data_row_processing_status(
        self,
        data_row_ids: List[str],
        global_keys: List[str],
        start_time: datetime,
        wait_processing_max_seconds: int = _wait_processing_max_seconds,
        sleep_interval=30,
    ):
        while True:
            if (
                datetime.now() - start_time
            ).total_seconds() >= wait_processing_max_seconds:
                raise ProcessingWaitTimeout(
                    """Maximum wait time exceeded while waiting for data rows to be processed.
                    Try creating a batch a bit later"""
                )

            all_good = self.__check_data_rows_have_been_processed(
                data_row_ids, global_keys
            )
            if all_good:
                return

            logger.debug(
                "Some of the data rows are still being processed, waiting..."
            )
            time.sleep(sleep_interval)

    def __check_data_rows_have_been_processed(
        self,
        data_row_ids: Optional[List[str]] = None,
        global_keys: Optional[List[str]] = None,
    ):
        if data_row_ids is not None and len(data_row_ids) > 0:
            param_name = "dataRowIds"
            params = {param_name: data_row_ids}
        else:
            param_name = "globalKeys"
            global_keys = global_keys if global_keys is not None else []
            params = {param_name: global_keys}

        query_str = """query CheckAllDataRowsHaveBeenProcessedPyApi($%s: [ID!]) {
            queryAllDataRowsHaveBeenProcessed(%s:$%s) {
                allDataRowsHaveBeenProcessed
           }
        }""" % (param_name, param_name, param_name)

        response = self.client.execute(query_str, params)
        return response["queryAllDataRowsHaveBeenProcessed"][
            "allDataRowsHaveBeenProcessed"
        ]

    def get_overview(
        self,
        details: bool = False,
        batch_ids: Optional[List[str]] = None,
    ) -> Union[ProjectOverview, ProjectOverviewDetailed]:
        """Return the overview of a project.

        This method returns the number of data rows per task queue and issues of a project,
        which is equivalent to the Overview tab of a project.

        Args:
            details (bool, optional): Whether to include detailed queue information for
                review and rework queues. Defaults to False.
            batch_ids (Optional[List[str]], optional): When provided, limits counts to data
                rows in the given batch(es). Multiple batch IDs return combined counts, not
                per-batch breakdowns. Unknown or foreign batch IDs return zero counts.
                Defaults to None (project-wide counts).

        Returns:
            Union[ProjectOverview, ProjectOverviewDetailed]: An object representing the
            project overview. If `details` is False, returns a `ProjectOverview` object.
            If `details` is True, returns a `ProjectOverviewDetailed` object. When
            `batch_ids` is set, `issues` is None because issue counts are not
            batch-scoped.

        Raises:
            ValueError: If `batch_ids` is an empty list or exceeds the maximum allowed size.
            Exception: If there is an error executing the query.

        """
        if batch_ids is not None:
            _validate_batch_ids(batch_ids)

        query = """query ProjectGetOverviewPyApi(
            $projectId: ID!,
            $batchIds: [String!],
            $countInput: DataRowCountQueryInput,
            $includeIssues: Boolean!
        ) {
            project(where: { id: $projectId }) {
            workstreamStateCounts(batchIds: $batchIds) {
                state
                count
            }
            taskQueues {
                queueType
                name
                dataRowCount(input: $countInput)
            }
            issues @include(if: $includeIssues) {
                totalCount
            }
            completedDataRowCount
            }
        }
        """

        variables: Dict[str, Any] = {
            "projectId": self.uid,
            "batchIds": batch_ids,
            "includeIssues": batch_ids is None,
        }
        if batch_ids is not None:
            variables["countInput"] = {
                "searchQuery": {
                    "scope": {"projectId": self.uid},
                    "query": [
                        {"ids": batch_ids, "operator": "is", "type": "batch"}
                    ],
                }
            }
        else:
            variables["countInput"] = None

        # Must use experimental to access "issues"
        result = self.client.execute(query, variables, experimental=True)[
            "project"
        ]

        # Reformat category names
        overview = {
            utils.snake_case(st["state"]): st["count"]
            for st in result.get("workstreamStateCounts")
            if st["state"] != "NotInTaskQueue"
        }

        if batch_ids is None:
            overview["issues"] = result.get("issues", {}).get("totalCount")
        else:
            overview["issues"] = None

        # Rename categories
        overview["to_label"] = overview.pop("unlabeled")
        overview["total_data_rows"] = overview.pop("all")

        if not details:
            return ProjectOverview(**overview)
        else:
            # Build dictionary for queue details for review and rework queues
            for category in ["rework", "review"]:
                queues = [
                    {tq["name"]: tq.get("dataRowCount")}
                    for tq in result.get("taskQueues")
                    if tq.get("queueType") == f"MANUAL_{category.upper()}_QUEUE"
                ]

                overview[f"in_{category}"] = {
                    "data": queues,
                    "total": overview[f"in_{category}"],
                }

            return ProjectOverviewDetailed(**overview)

    def get_performance_metric(
        self,
        metric: str,
        start_date: _performance.DateLike,
        end_date: _performance.DateLike,
        interval: Union[
            _performance.PerformanceInterval, str
        ] = _performance.PerformanceInterval.DAY,
        user_ids: Optional[List[str]] = None,
        user_group_ids: Optional[List[str]] = None,
        batch_ids: Optional[List[str]] = None,
        deleted_labels: Union[
            _performance.PerformanceDeletedLabels, str
        ] = _performance.PerformanceDeletedLabels.INCLUDE,
    ) -> _performance.PerformanceMetricSeries:
        """Returns one of this project's performance metrics over a period.

        The values are the ones the chart on the project's Performance page
        shows for the same dates and filters.

        Args:
            metric (str): A metric name from
                :meth:`labelbox.Client.get_performance_metrics`, for example
                ``"labels_created"``.
            start_date (date, datetime or str): First day of the period, in
                UTC. A string is a day such as ``"2026-01-31"``.
            end_date (date, datetime or str): Last day of the period. A
                request can cover at most 366 days.
            interval (PerformanceInterval or str): The width of each bucket:
                day (the default), week, month, quarter or year.
            user_ids (Optional[List[str]]): Count only work by these users.
            user_group_ids (Optional[List[str]]): Count only work by the
                current members of these user groups. With ``user_ids`` too,
                only users in both are counted.
            batch_ids (Optional[List[str]]): Count only these batches.
            deleted_labels (PerformanceDeletedLabels or str): Whether labels
                deleted since are counted. Included by default.

        Returns:
            PerformanceMetricSeries: The metric as a value per interval, or
            per score range for the two distribution metrics.

        Raises:
            lbox.exceptions.ResourceNotFoundError: The metric does not exist,
                or you cannot view this project's performance.
            lbox.exceptions.InvalidQueryError: A parameter is not valid.
            ValueError: A filter was given as an empty list. Pass ``None``
                to leave a filter off; an empty list is not read as one.

        Example:
            >>> series = project.get_performance_metric(
            >>>     "labels_created", "2026-01-01", "2026-01-31")
            >>> for bucket in series.buckets:
            >>>     print(bucket.start.date(), bucket.value)
        """
        return _performance.get_project_metric(
            self.client,
            self.uid,
            metric,
            start_date,
            end_date,
            interval,
            user_ids,
            user_group_ids,
            batch_ids,
            deleted_labels,
        )

    def get_labeler_performance(
        self,
        start_date: _performance.DateLike,
        end_date: _performance.DateLike,
        user_ids: Optional[List[str]] = None,
        user_group_ids: Optional[List[str]] = None,
        batch_ids: Optional[List[str]] = None,
        deleted_labels: Union[
            _performance.PerformanceDeletedLabels, str
        ] = _performance.PerformanceDeletedLabels.INCLUDE,
        sort_by: Optional[str] = None,
        descending: bool = False,
        page_size: int = 50,
        use_cache: bool = True,
    ) -> _performance.PerformanceRows[_performance.ProjectLabelerPerformance]:
        """Returns per-labeler totals for this project over a period.

        This is the labeler table on the project's Performance page. It is
        not the same report as :meth:`labeler_performance`, which has no
        period and fewer figures.

        Args:
            start_date (date, datetime or str): First day of the period, in
                UTC. A string is a day such as ``"2026-01-31"``.
            end_date (date, datetime or str): Last day of the period. A
                request can cover at most 366 days.
            user_ids (Optional[List[str]]): Return only these users.
            user_group_ids (Optional[List[str]]): Return only the current
                members of these user groups. Who is in the groups is worked
                out for each page; see :class:`PerformanceRows`.
            batch_ids (Optional[List[str]]): Count only these batches.
            deleted_labels (PerformanceDeletedLabels or str): Whether labels
                deleted since are counted. Included by default.
            sort_by (Optional[str]): A figure of
                :class:`ProjectLabelerPerformance` to sort on, for example
                ``"labels_created"``. Sorting by email is not offered.
            descending (bool): Sort from high to low. Only used with
                ``sort_by``.
            page_size (int): Rows fetched per request while iterating, up to
                100.
            use_cache (bool): Pass False to recompute instead of using a
                result cached within the last few minutes.

        Returns:
            PerformanceRows[ProjectLabelerPerformance]: The rows, fetched a
            page at a time as you iterate. Emails are masked for labelers you
            may not identify.

        Raises:
            lbox.exceptions.ResourceNotFoundError: You cannot view this
                project's performance.
            lbox.exceptions.InvalidQueryError: A parameter is not valid.
            ValueError: A filter was given as an empty list. Pass ``None``
                to leave a filter off; an empty list is not read as one.

        Example:
            >>> labelers = project.get_labeler_performance(
            >>>     "2026-01-01", "2026-01-31",
            >>>     sort_by="labels_created", descending=True)
            >>> print(labelers.total)
            >>> for labeler in labelers:
            >>>     print(labeler.email, labeler.labels_created)
        """
        return _performance.get_project_labelers(
            self.client,
            self.uid,
            start_date,
            end_date,
            user_ids=user_ids,
            user_group_ids=user_group_ids,
            batch_ids=batch_ids,
            deleted_labels=deleted_labels,
            sort_by=sort_by,
            descending=descending,
            page_size=page_size,
            use_cache=use_cache,
        )

    def get_reviewer_performance(
        self,
        start_date: _performance.DateLike,
        end_date: _performance.DateLike,
        user_ids: Optional[List[str]] = None,
        user_group_ids: Optional[List[str]] = None,
        batch_ids: Optional[List[str]] = None,
        deleted_labels: Union[
            _performance.PerformanceDeletedLabels, str
        ] = _performance.PerformanceDeletedLabels.INCLUDE,
        sort_by: Optional[str] = None,
        descending: bool = False,
        page_size: int = 50,
    ) -> _performance.PerformanceRows[_performance.ProjectReviewerPerformance]:
        """Returns per-reviewer totals for this project over a period.

        This is the reviewer table on the project's Performance page.

        Args:
            start_date (date, datetime or str): First day of the period, in
                UTC. A string is a day such as ``"2026-01-31"``.
            end_date (date, datetime or str): Last day of the period. A
                request can cover at most 366 days.
            user_ids (Optional[List[str]]): Return only these users.
            user_group_ids (Optional[List[str]]): Return only the current
                members of these user groups. Who is in the groups is worked
                out for each page; see :class:`PerformanceRows`.
            batch_ids (Optional[List[str]]): Count only these batches.
            deleted_labels (PerformanceDeletedLabels or str): Whether labels
                deleted since are counted. Included by default.
            sort_by (Optional[str]): A figure of
                :class:`ProjectReviewerPerformance` to sort on, for example
                ``"labels_reviewed"``. Sorting by email is not offered.
            descending (bool): Sort from high to low. Only used with
                ``sort_by``.
            page_size (int): Rows fetched per request while iterating, up to
                100.

        Returns:
            PerformanceRows[ProjectReviewerPerformance]: The rows, fetched a
            page at a time as you iterate. Emails are masked for reviewers
            you may not identify.

        Raises:
            lbox.exceptions.ResourceNotFoundError: You cannot view this
                project's performance.
            lbox.exceptions.InvalidQueryError: A parameter is not valid.
            ValueError: A filter was given as an empty list. Pass ``None``
                to leave a filter off; an empty list is not read as one.

        Example:
            >>> for reviewer in project.get_reviewer_performance(
            >>>         "2026-01-01", "2026-01-31"):
            >>>     print(reviewer.email, reviewer.labels_reviewed)
        """
        return _performance.get_project_reviewers(
            self.client,
            self.uid,
            start_date,
            end_date,
            user_ids=user_ids,
            user_group_ids=user_group_ids,
            batch_ids=batch_ids,
            deleted_labels=deleted_labels,
            sort_by=sort_by,
            descending=descending,
            page_size=page_size,
        )

    def get_performance_report_download(
        self,
        start_date: _performance.DateLike,
        end_date: _performance.DateLike,
        user_ids: Optional[List[str]] = None,
        user_group_ids: Optional[List[str]] = None,
        batch_ids: Optional[List[str]] = None,
        deleted_labels: Union[
            _performance.PerformanceDeletedLabels, str
        ] = _performance.PerformanceDeletedLabels.INCLUDE,
    ) -> _performance.PerformanceReportDownload:
        """Returns a link to this project's performance report as a file.

        This is the file the Download button on the Performance page gives.

        Args:
            start_date (date, datetime or str): First day of the period, in
                UTC. A string is a day such as ``"2026-01-31"``.
            end_date (date, datetime or str): Last day of the period. A
                request can cover at most 366 days.
            user_ids (Optional[List[str]]): Include only these users.
            user_group_ids (Optional[List[str]]): Include only the current
                members of these user groups.
            batch_ids (Optional[List[str]]): Count only these batches.
            deleted_labels (PerformanceDeletedLabels or str): Whether labels
                deleted since are counted. Included by default.

        Returns:
            PerformanceReportDownload: The link and how long it stays valid.
            Anyone with the link can open the file until it expires.

        Raises:
            lbox.exceptions.ResourceNotFoundError: You cannot view this
                project's performance.
            lbox.exceptions.InvalidQueryError: A parameter is not valid.
            ValueError: A filter was given as an empty list. Pass ``None``
                to leave a filter off; an empty list is not read as one.

        Example:
            >>> report = project.get_performance_report_download(
            >>>     "2026-01-01", "2026-01-31")
            >>> print(report.url)
        """
        return _performance.get_project_report_download(
            self.client,
            self.uid,
            start_date,
            end_date,
            user_ids=user_ids,
            user_group_ids=user_group_ids,
            batch_ids=batch_ids,
            deleted_labels=deleted_labels,
        )

    def clone(self) -> "Project":
        """
        Clones the current project.

        Returns:
            Project: The cloned project.
        """
        mutation = """
            mutation CloneProjectPyApi($projectId: ID!) {
                cloneProject(data: { projectId: $projectId }) {
                    id
                }
            }
        """
        result = self.client.execute(mutation, {"projectId": self.uid})
        return self.client.get_project(result["cloneProject"]["id"])

    def get_labeling_service(self) -> LabelingService:
        """Get the labeling service for this project.

        Will automatically create a labeling service if one does not exist.

        Returns:
            LabelingService: The labeling service for this project.
        """
        return LabelingService.getOrCreate(self.client, self.uid)

    def get_labeling_service_status(self) -> LabelingServiceStatus:
        """Get the labeling service status for this project.

        Raises:
            ResourceNotFoundError if the project does not have a labeling service.

        Returns:
            LabelingServiceStatus: The labeling service status for this project.
        """
        return self.get_labeling_service().status

    def get_labeling_service_dashboard(self) -> LabelingServiceDashboard:
        """Get the labeling service for this project.

        Returns:
            LabelingServiceDashboard: The labeling service for this project.

        Attributes of the dashboard include:
            id (str): The project id.
            name (str): The project name.
            created_at, updated_at (datetime): The creation and last update times of the labeling service. None if labeling service is not requested.
            created_by_id (str): The user id of the creator of the labeling service. None if labeling service is not requested.
            status (LabelingServiceStatus): The status of the labeling service. Returns LabelingServiceStatus.Missing if labeling service is not requested.
            data_rows_count (int): The number of data rows in the project. 0 if labeling service is not requested.
            data_rows_in_review_count (int): The number of data rows in review queue. 0 if labeling service is not requested.
            data_rows_in_rework_count (int): The number of data rows in rework. 0 if labeling service is not requested.
            data_rows_done_count (int): The number of data rows in done queue. 0 if labeling service is not requested.
            tags (List[str]): Project tags.
            tasks_completed (int): The number of tasks completed, the same as data_rows_done_count. 0 if labeling service is not requested.
            tasks_remaining (int): The number of tasks remaining, the same as data_rows_count - data_rows_done_count. 0 if labeling service is not requested.
            service_type (str): Descriptive type for labeling service.

            NOTE can call dict() to get all attributes as dictionary.

        """
        return LabelingServiceDashboard.get(self.client, self.uid)

    def get_workflow(self):
        """Get the workflow configuration for this project.

        Workflows are automatically created when projects are created.

        Returns:
            ProjectWorkflow: A ProjectWorkflow object containing the project workflow information.
        """
        warnings.warn(
            "Workflow Management is currently in alpha and its behavior may change in future releases.",
        )

        return ProjectWorkflow.get_workflow(self.client, self.uid)

    def clone_workflow_from(self, source_project_id: str) -> "ProjectWorkflow":
        """Clones a workflow from another project to this project.

        Args:
            source_project_id (str): The ID of the project to clone the workflow from

        Returns:
            ProjectWorkflow: The cloned workflow in this project
        """
        warnings.warn(
            "Workflow Management is currently in alpha and its behavior may change in future releases.",
        )

        # Get the source workflow
        source_workflow = ProjectWorkflow.get_workflow(
            self.client, source_project_id
        )

        # Use copy_workflow_structure to clone the workflow
        return ProjectWorkflow.copy_workflow_structure(
            source_workflow=source_workflow,
            target_client=self.client,
            target_project_id=self.uid,
        )

    # ------------------------------------------------------------------
    # Issue management
    # ------------------------------------------------------------------

    def create_issue(
        self,
        content: str,
        data_row_id: Union[str, "DataRow"],
        label_id: Optional[Union[str, "Label"]] = None,
        category_id: Optional[Union[str, "IssueCategory"]] = None,
        position: Optional[IssuePosition] = None,
    ) -> Issue:
        """Create a new issue in this project.

        Args:
            content: Issue body text.
            data_row_id: The data row to attach the issue to.  Accepts a
                string ID or a :class:`~labelbox.schema.data_row.DataRow`
                instance.
            label_id: Optional label to associate.  Accepts a string ID or
                a :class:`~labelbox.schema.label.Label` instance.  Strongly
                recommended: the backend only returns issues that have a
                ``label_id`` from :meth:`get_issues`, so issues created
                without one will not appear in paginated queries.
            category_id: Optional issue category.  Accepts a string ID or
                an :class:`~labelbox.schema.issue_category.IssueCategory`
                instance.
            position: Optional typed position (e.g.
                :class:`~labelbox.schema.issue_position.ImageIssuePosition`).
                Must match the project's media type.

        Returns:
            The newly created :class:`Issue`.

        Raises:
            TypeError: If *position* does not match the project's media
                type.
        """
        # Resolve DbObject instances to string IDs
        resolved_data_row_id = (
            data_row_id.uid if hasattr(data_row_id, "uid") else str(data_row_id)
        )
        resolved_label_id: Optional[str] = None
        if label_id is not None:
            resolved_label_id = (
                label_id.uid if hasattr(label_id, "uid") else str(label_id)
            )
        resolved_category_id: Optional[str] = None
        if category_id is not None:
            resolved_category_id = (
                category_id.uid
                if hasattr(category_id, "uid")
                else str(category_id)
            )

        # Validate position type against project media type
        if position is not None and self.media_type is not None:
            expected_cls = MEDIA_TYPE_POSITION_MAP.get(self.media_type)
            if expected_cls is not None and not isinstance(
                position, expected_cls
            ):
                raise TypeError(
                    f"Position type {type(position).__name__} is not valid "
                    f"for media type {self.media_type.name}. "
                    f"Expected {expected_cls.__name__}."
                )

        mutation_data: Dict[str, Any] = {
            "content": content,
            "projectId": self.uid,
            "dataRowId": resolved_data_row_id,
            "type": "Issue",
        }
        if resolved_label_id is not None:
            mutation_data["labelId"] = resolved_label_id
        if resolved_category_id is not None:
            mutation_data["categoryId"] = resolved_category_id
        if position is not None:
            mutation_data["position"] = position.to_dict()

        query_str = (
            """mutation CreateIssuePyApi($data: CreateIssueInput!) {
            createIssue(data: $data) { %s }
        }"""
            % _ISSUE_FIELDS
        )

        result = self.client.execute(
            query_str, {"data": mutation_data}, experimental=True
        )
        issue = _parse_issue(
            self.client, result["createIssue"], project_id=self.uid
        )

        # The createIssue mutation may not return dataRowId / labelId /
        # categoryId in its response.  Since we know the values from the
        # input, patch them onto the returned object so callers don't
        # have to re-fetch.
        if issue.data_row_id is None and resolved_data_row_id is not None:
            issue.data_row_id = resolved_data_row_id
        if issue.label_id is None and resolved_label_id is not None:
            issue.label_id = resolved_label_id
        if issue.category_id is None and resolved_category_id is not None:
            issue.category_id = resolved_category_id

        return issue

    def get_issues(
        self,
        status: Optional[IssueStatus] = None,
        data_row_id: Optional[str] = None,
        category_id: Optional[str] = None,
        created_by_ids: Optional[List[str]] = None,
        content: Optional[str] = None,
    ) -> PaginatedCollection:
        """Fetch issues for this project with optional filters.

        Uses cursor-based pagination (``after`` / ``first``) as defined
        by the ``IssueConnection`` return type.  Returns a lazy
        :class:`~labelbox.pagination.PaginatedCollection` that pages
        transparently during iteration.

        .. note::
            The backend only returns issues that have a ``label_id``.
            Issues created without a label will not appear in the
            results.  Use :meth:`get_issue` (by ID) or
            :meth:`export_issues` to retrieve them.

        Args:
            status: Filter by issue status.
            data_row_id: Filter by data-row ID.
            category_id: Filter by category ID.
            created_by_ids: Filter by creator user IDs.
            content: Full-text search on issue content.

        Returns:
            A :class:`PaginatedCollection` of :class:`Issue` instances.
        """
        # Build the where filter to match the backend ProjectIssueInput
        where: Dict[str, Any] = {"type": "Issue"}
        if status is not None:
            where["status"] = status.value  # "Open" or "Resolved"
        if data_row_id is not None:
            where["dataRow"] = {"id": data_row_id}
        if category_id is not None:
            where["categoryId"] = category_id
        if created_by_ids is not None:
            where["createdByIds"] = created_by_ids
        if content is not None:
            where["content"] = content

        query_str = (
            """query GetProjectIssuesPyApi(
            $projectId: ID!, $where: ProjectIssueInput,
            $from: ID, $first: PageSize
        ) {
            project(where: {id: $projectId}) {
                issues(where: $where, after: $from, first: $first) {
                    nodes { %s }
                    nextCursor
                }
            }
        }"""
            % _ISSUE_FIELDS
        )

        project_id = self.uid
        params: Dict[str, Any] = {
            "projectId": self.uid,
            "where": where,
        }

        return PaginatedCollection(
            client=self.client,
            query=query_str,
            params=params,  # type: ignore[arg-type]
            dereferencing=["project", "issues", "nodes"],
            obj_class=lambda client, data: _parse_issue(
                client, data, project_id=project_id
            ),
            cursor_path=["project", "issues", "nextCursor"],
            experimental=True,
        )

    def get_issue(self, issue_id: str) -> Issue:
        """Fetch a single issue by ID.

        Args:
            issue_id: The issue's unique identifier.

        Returns:
            An :class:`Issue` instance.
        """
        query_str = (
            """query GetIssuePyApi($where: WhereUniqueIdInput!) {
            issue(where: $where) { %s }
        }"""
            % _ISSUE_FIELDS
        )

        result = self.client.execute(
            query_str, {"where": {"id": issue_id}}, experimental=True
        )
        return _parse_issue(self.client, result["issue"], project_id=self.uid)

    def delete_issues(self, issue_ids: List[str]) -> bool:
        """Delete one or more issues in bulk.

        The backend enforces creator-only authorization: the call will
        fail if any of the listed issues belong to a different user.
        Non-existent IDs are silently ignored.

        Args:
            issue_ids: List of issue IDs to delete.

        Returns:
            ``True`` when the mutation succeeds.
        """
        query_str = """mutation DeleteIssuePyApi($data: DeleteIssueInput!) {
            deleteIssue(data: $data)
        }"""

        self.client.execute(
            query_str,
            {"data": {"issueIds": issue_ids}},
            experimental=True,
        )
        return True

    # ------------------------------------------------------------------
    # Issue category management
    # ------------------------------------------------------------------

    def create_issue_category(
        self, name: str, description: str
    ) -> IssueCategory:
        """Create a new issue category in this project.

        Args:
            name: Category display name.
            description: Human-readable description.

        Returns:
            The newly created :class:`IssueCategory`.
        """
        query_str = """mutation CreateIssueCategoryPyApi(
            $data: CreateIssueCategoryInput!
        ) {
            createIssueCategory(data: $data) { id name description }
        }"""

        result = self.client.execute(
            query_str,
            {
                "data": {
                    "projectId": self.uid,
                    "name": name,
                    "description": description,
                }
            },
            experimental=True,
        )
        data = result["createIssueCategory"]
        cat = IssueCategory(
            id=data["id"],
            name=data["name"],
            description=data["description"],
        )
        cat._client = self.client
        return cat

    def get_issue_categories(self) -> List[IssueCategory]:
        """Fetch all issue categories for this project.

        Returns:
            List of :class:`IssueCategory` instances.
        """
        query_str = """query GetIssueCategoriesPyApi($projectId: ID!) {
            project(where: {id: $projectId}) {
                issueCategories { id name description }
            }
        }"""

        result = self.client.execute(query_str, {"projectId": self.uid})
        raw_list = result.get("project", {}).get("issueCategories", [])
        categories = []
        for c in raw_list:
            cat = IssueCategory(
                id=c["id"],
                name=c["name"],
                description=c["description"],
            )
            cat._client = self.client
            categories.append(cat)
        return categories


class ProjectMember(DbObject):
    user = Relationship.ToOne("User", cache=True)
    role = Relationship.ToOne("Role", cache=True)
    access_from = Field.String("access_from")


class LabelingParameterOverride(DbObject):
    """Customizes the order of assets in the label queue.

    Attributes:
        priority (int): A prioritization score.
        number_of_labels (int): Number of times an asset should be labeled.
    """

    priority = Field.Int("priority")
    number_of_labels = Field.Int("number_of_labels")

    data_row = Relationship.ToOne("DataRow", cache=True)


LabelerPerformance = namedtuple(
    "LabelerPerformance",
    "user count seconds_per_label, total_time_labeling "
    "consensus average_benchmark_agreement last_activity_time",
)
LabelerPerformance.__doc__ = (
    "Named tuple containing info about a labeler's performance."
)
