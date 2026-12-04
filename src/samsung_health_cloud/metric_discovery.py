"""Offline discovery of Samsung's published metric schemas."""

import re
import sqlite3
from contextlib import closing
from typing import NamedTuple, Protocol, Required, TypedDict, cast

from .exceptions import UsageError
from .metric_definitions import (
    Registry,
    RegistryDocumentation,
    RegistryField,
    RegistrySchema,
    field_selection_policy,
    metric_unit,
    metric_unit_status,
    unit_status,
)
from .metric_forms import (
    CARDIO,
    CARDIO_DAILY,
    DESCRIBED_FORMS,
    EXERCISE,
    FITNESS_INDEX,
    FITNESS_MISSION,
    FORMS,
    HEART_HEALTH_SCORE,
    HEART_RATE_THRESHOLD_MODES,
    HEART_RATE_THRESHOLDS,
    SLEEP_COACHING_MISSION,
    SLEEP_COACHING_SESSION,
    VITALS,
    MetricForm,
    metric_form,
)
from .record_output import is_visible_record_field
from .samsung_field_dictionary import (
    CATEGORY_SCALES,
    MYOTEST_OVERALL,
    MYOTEST_SCORE,
    AgesScale,
    CategoryScale,
    FieldDefinition,
    ScoreCategoryScale,
    myotest_field,
    myotest_field_path,
    myotest_value_fields,
)
from .scale_catalog import scales
from .semantics import ENERGY_SCORE, ENERGY_SCORE_COMPONENTS, SCALAR_MISSING_VALUES, SEMANTICS
from .sql_schema import SqlDataset, build_sql_datasets

PENDING_GROUP = "Needs classification"
_GROUP_MEMBERS: dict[str, tuple[str, ...]] = {
    "Sleep": (
        "com.samsung.health.sleep",
        "com.samsung.health.sleep_stage",
        SLEEP_COACHING_MISSION,
        SLEEP_COACHING_SESSION,
        "com.samsung.shealth.sleep",
        "com.samsung.shealth.sleep_combined",
        "com.samsung.shealth.sleep_goal",
        "com.samsung.shealth.sleep_raw_data",
        "com.samsung.shealth.sleep_snoring",
    ),
    "Activity and training": (
        "com.samsung.health.exercise",
        "com.samsung.health.floors_climbed",
        "com.samsung.health.movement",
        "com.samsung.health.step_count",
        "com.samsung.shealth.active_calories.goal",
        "com.samsung.shealth.activity.daily_goal",
        "com.samsung.shealth.activity.day_summary",
        "com.samsung.shealth.activity.goal",
        "com.samsung.shealth.activity_level",
        "com.samsung.shealth.calories_burned",
        "com.samsung.shealth.calories_burned.details",
        "com.samsung.shealth.dynamic_active_time.goal",
        "com.samsung.shealth.exercise",
        "com.samsung.shealth.exercise.custom_exercise",
        "com.samsung.shealth.exercise.extension",
        "com.samsung.shealth.exercise.hr_zone",
        "com.samsung.shealth.exercise.hr_zone.settings",
        "com.samsung.shealth.exercise.max_heart_rate",
        "com.samsung.shealth.exercise.periodization_training_program",
        "com.samsung.shealth.exercise.periodization_training_schedule",
        "com.samsung.shealth.exercise.photo",
        "com.samsung.shealth.exercise.route",
        "com.samsung.shealth.exercise.weather",
        "com.samsung.shealth.step_daily_trend",
        "com.samsung.shealth.tracker.floors_day_summary",
        "com.samsung.shealth.tracker.pedometer_day_summary",
        "com.samsung.shealth.tracker.pedometer_recommendation",
        "com.samsung.shealth.tracker.pedometer_step_count",
        CARDIO,
        CARDIO_DAILY,
        "com.samsung.shealth.training_load.goal",
    ),
    "Recovery": (
        "com.samsung.health.hrv",
        "com.samsung.shealth.alerted_stress",
        "com.samsung.shealth.breathing",
        "com.samsung.shealth.exercise.recovery_heart_rate",
        "com.samsung.shealth.insight.message_notification",
        "com.samsung.shealth.insight_message",
        "com.samsung.shealth.mood",
        "com.samsung.shealth.stress",
        "com.samsung.shealth.stress.histogram",
        "com.samsung.shealth.vitality.nap_data",
        ENERGY_SCORE,
        VITALS,
    ),
    "Body measurements": (
        "com.samsung.health.height",
        "com.samsung.health.weight",
        "com.samsung.shealth.body_composition_goal",
    ),
    "Nutrition": (
        "com.samsung.health.caffeine_intake",
        "com.samsung.health.food_info",
        "com.samsung.health.food_intake",
        "com.samsung.health.nutrition",
        "com.samsung.health.water_intake",
        "com.samsung.shealth.food_favorite",
        "com.samsung.shealth.food_frequent",
        "com.samsung.shealth.food_goal",
    ),
    "Health measurements": (
        "com.samsung.health.advanced_glycation_endproduct",
        "com.samsung.health.advanced_glycation_endproduct.raw",
        "com.samsung.health.antioxidant",
        "com.samsung.health.blood_glucose",
        "com.samsung.health.blood_pressure",
        "com.samsung.health.body_temperature",
        "com.samsung.health.ecg",
        "com.samsung.health.electrocardiogram",
        "com.samsung.health.heart_rate",
        "com.samsung.health.oxygen_saturation",
        "com.samsung.health.oxygen_saturation.raw",
        "com.samsung.health.respiratory_rate",
        "com.samsung.health.skin_temperature",
        "com.samsung.shealth.alerted_heart_rate",
        "com.samsung.shealth.blood_pressure",
        "com.samsung.shealth.cycle.daily_temperature.raw",
        "com.samsung.shealth.cycle.prediction",
        "com.samsung.shealth.mean_arterial_pressure",
        "com.samsung.shealth.tracker.heart_rate",
        "com.samsung.shealth.tracker.oxygen_saturation",
        HEART_HEALTH_SCORE,
    ),
    "Fitness": (
        "com.samsung.shealth.best_records",
        FITNESS_INDEX,
        FITNESS_MISSION,
        "com.samsung.shealth.rewards",
        "com.samsung.shealth.badge",
    ),
    "Profile and settings": (
        "com.samsung.health.device_profile",
        "com.samsung.health.user_profile",
        "com.samsung.shealth.goal",
        "com.samsung.shealth.goal_history",
        "com.samsung.shealth.goal_type",
        "com.samsung.shealth.permission",
        "com.samsung.shealth.preferences",
        "com.samsung.shealth.report",
        "com.samsung.shealth.service_preferences",
        "com.samsung.shealth.shm_device",
        "com.samsung.shealth.social.public_challenge",
        "com.samsung.shealth.social.public_challenge.extra",
        "com.samsung.shealth.social.public_challenge.history",
    ),
    "Technical": (
        "com.samsung.shealth.hsp.references",
        "com.samsung.shealth.social.service_status",
    ),
}
GROUP_BY_MANIFEST = {
    manifest: group for group, members in _GROUP_MEMBERS.items() for manifest in members
}
if len(GROUP_BY_MANIFEST) != sum(map(len, _GROUP_MEMBERS.values())):
    raise ValueError("each Samsung schema must have a single primary group")
GROUP_SOURCE = "samsung-re-health"
BODY_FAT_SOURCE = "https://developer.samsung.com/health/data/api-reference/-shd/com.samsung.android.sdk.health.data.request/-data-type/-body-composition-type/index.html"
ENERGY_SOURCE = "https://developer.samsung.com/health/data/api-reference/-shd/com.samsung.android.sdk.health.data.request/-data-type/-energy-score-type/index.html"


class _FieldValueCache(Protocol):
    def has_field_value(
        self,
        manifest_id: str,
        field: str,
        *,
        numeric: bool = False,
        missing_value: int | None = None,
    ) -> bool: ...


class SearchMatch(TypedDict, total=False):
    manifest_id: Required[str]
    field: Required[str]
    description: str | None
    unit: str | None
    display_name: str
    measurement_form: str
    provenance: str
    group: str
    time_basis: str
    time_field: str
    sql: dict[str, object]


class SearchSources(NamedTuple):
    local: frozenset[str] = frozenset()
    sql: frozenset[str] = frozenset()


_NO_SEARCH_SOURCES = SearchSources()


class _SearchCard(NamedTuple):
    match: SearchMatch
    names: list[str]
    details: list[str]


class SearchResult(TypedDict):
    query: str
    matches: list[SearchMatch]
    total: int
    offset: int
    limit: int
    registry: str


class MeasurementForm(TypedDict, total=False):
    field: Required[str]
    shape: str
    source: str
    time_basis: str
    provenance: str
    grouped_analysis_supported: bool
    collection_path: str
    time_field: str
    grouping_time_basis: str
    unit: str | None
    unit_status: str
    category_scales: dict[str, object]
    display_name: str
    source_versions: list[int]


class FormMetadata(TypedDict, total=False):
    collection_path: str
    time_field: str
    unit: str


class _FieldResult(TypedDict, total=False):
    manifest_id: str
    field: str
    schema_revision: int | None
    manifest_version: int | None
    provenance: str | None
    description: object
    type: str | None
    unit: Required[str | None]
    formula: object
    local: dict[str, object]
    read_records: dict[str, object]
    field_selection: bool
    display_name: str | None
    measurement_projections: list[str]
    measurement_form: MeasurementForm
    grouped_analysis_supported: bool
    documented_semantics: dict[str, object]
    category_scales: dict[str, object]
    unit_status: str
    source_versions: list[int]
    sql: dict[str, object]
    energy_score: dict[str, object]


def normalize(value: str) -> str:
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def group_names() -> tuple[str, ...]:
    return (*_GROUP_MEMBERS, PENDING_GROUP)


def group_for(name: str) -> str:
    return GROUP_BY_MANIFEST.get(name, PENDING_GROUP)


def _group_examples(group: str, schemas: Registry, local: set[str]) -> list[dict[str, object]]:
    candidates = {
        "Activity and training": ("com.samsung.health.exercise", "distance"),
        "Nutrition": ("com.samsung.health.nutrition", "calorie"),
        "Sleep": ("com.samsung.health.sleep_stage", "stage"),
        "Body measurements": ("com.samsung.health.weight", "body_fat"),
        "Recovery": (ENERGY_SCORE, "total_score"),
    }
    candidate = candidates.get(group)
    if (
        candidate
        and candidate[0] in schemas
        and any(
            item.get("path") == [candidate[1]] for item in schemas[candidate[0]].get("fields", [])
        )
    ):
        name, field = candidate
        return [{"manifest_id": name, "field": field, "stream_has_local_records": name in local}]
    return []


def overview(schemas: Registry, status: str, local: set[str]) -> dict[str, object]:
    grouped: dict[str, list[str]] = {group: [] for group in group_names()}
    for name in schemas:
        grouped[group_for(name)].append(name)
    groups: list[dict[str, object]] = []
    for group, names in grouped.items():
        groups.append(
            {
                "name": group,
                "types": len(names),
                "local_types": sum(n in local for n in names),
                "examples": _group_examples(group, schemas, local),
            }
        )
    return {
        "registry": status,
        "group_source": GROUP_SOURCE,
        "groups": groups,
        "classification_complete": status == "available"
        and bool(schemas)
        and not grouped[PENDING_GROUP],
    }


def _search_terms(name: str, path: str, texts: list[str]) -> None:
    semantic = SEMANTICS.get((name, path))
    if semantic and name in (VITALS, ENERGY_SCORE):
        texts.append(semantic.get("meaning", ""))
    component = ENERGY_SCORE_COMPONENTS.get(path) if name == ENERGY_SCORE else None
    if name == ENERGY_SCORE and path == "total_score":
        texts.append("Energy Score")
    if component:
        texts.append(f"Energy Score component: {component}")
    _fitness_search_terms(name, path, texts)
    _coaching_search_terms(name, path, texts)


def _fitness_search_terms(name: str, path: str, texts: list[str]) -> None:
    if name == FITNESS_INDEX and (name, path) in SEMANTICS:
        texts.append("Fitness Index")
    if name == FITNESS_MISSION and ((name, path) in SEMANTICS or path == "week"):
        texts.append("Fitness Index weekly mission")


def _coaching_search_terms(name: str, path: str, texts: list[str]) -> None:
    if name == SLEEP_COACHING_SESSION and path in (
        "type",
        "start_date",
        "end_date",
        "mission_count",
        "goal",
        "latest_level",
    ):
        texts.append("Sleep Coaching session")
    if name == SLEEP_COACHING_MISSION and path in (
        "mission_id",
        "is_done",
        "answer",
        "day_index",
    ):
        texts.append("Sleep Coaching mission")
    if name == HEART_HEALTH_SCORE and (name, path) in SEMANTICS:
        texts.append("Heart Health Score")
    if name == CARDIO_DAILY and path in ("accumulated_training_load", "recovery_time"):
        texts.append(
            "Daily Cardio Load"
            if path == "accumulated_training_load"
            else "Daily Cardio Load recovery time"
        )


def _document_text(documents: list[RegistryDocumentation]) -> list[str]:
    return [doc.get("text", "") for doc in documents]


def _field_card(name: str, item: RegistryField, field: str) -> _SearchCard:
    descriptions = _document_text(item.get("descriptions", []))
    names = [field, field.rsplit(".", 1)[-1], *_document_text(item.get("titles", []))]
    details = descriptions.copy()
    _search_terms(name, field, details)
    semantic = SEMANTICS.get((name, field))
    if semantic:
        details.append(semantic.get("meaning", ""))
        details.extend((semantic.get("enum") or {}).values())
    match: SearchMatch = {
        "manifest_id": name,
        "field": field,
        "description": next((value for value in details if value), None),
        "unit": metric_unit(name, field, item),
    }
    if name == ENERGY_SCORE and field == "total_score":
        match["display_name"] = "Energy Score"
    if (component := ENERGY_SCORE_COMPONENTS.get(field)) and name == ENERGY_SCORE:
        match["display_name"] = f"Energy Score: {component}"
    return _SearchCard(match, names, details)


def _apply_form(card: _SearchCard, form: MetricForm) -> None:
    card.match["measurement_form"] = form.shape
    card.match["time_basis"] = form.time_basis
    if form.time_field:
        card.match["time_field"] = form.time_field


def _form_card(name: str, field: str, form: MetricForm) -> _SearchCard:
    semantic = SEMANTICS.get((name, field))
    meaning = semantic["meaning"] if semantic else ""
    if name == EXERCISE and form.source == "sensing_status":
        meaning = HEART_RATE_THRESHOLDS.get(form.value_key, (None, meaning))[1]
    match: SearchMatch = {
        "manifest_id": name,
        "field": field,
        "description": meaning or None,
        "unit": metric_unit(name, field),
        "provenance": "observed_local_payload",
    }
    card = _SearchCard(match, [field, field.rsplit(".", 1)[-1]], [meaning])
    _apply_form(card, form)
    return card


def _myotest_cards(schemas: Registry) -> list[_SearchCard]:
    fields = {
        ".".join(item.get("path", [])): item for item in schemas.get(EXERCISE, {}).get("fields", [])
    }
    result: list[_SearchCard] = []
    for data_type, definition in myotest_value_fields().items():
        field = myotest_field_path(data_type)
        item = fields.get(field, {})
        match: SearchMatch = {
            "manifest_id": EXERCISE,
            "field": field,
            "display_name": definition.title,
            "description": definition.description,
            "unit": definition.unit,
        }
        result.append(
            _SearchCard(
                match,
                [field, definition.title, *_document_text(item.get("titles", []))],
                [definition.description, *_document_text(item.get("descriptions", []))],
            )
        )
    return result


def _declared_cards(
    schemas: Registry, sources: frozenset[str]
) -> dict[tuple[str, str], _SearchCard]:
    cards: dict[tuple[str, str], _SearchCard] = {}
    for name, schema in schemas.items():
        for item in schema.get("fields", []):
            field = ".".join(item.get("path", []))
            if field and not myotest_field(name, field):
                cards[name, field] = _field_card(name, item, field)
    for (name, field), semantic in SEMANTICS.items():
        if name in sources and semantic.get("enum") and (name, field) not in cards:
            cards[name, field] = _field_card(name, {}, field)
    return cards


def _registry_cards(schemas: Registry, local: frozenset[str]) -> list[_SearchCard]:
    sources = local.union(schemas)
    cards = _declared_cards(schemas, sources)
    for key, form in {**DESCRIBED_FORMS, **FORMS}.items():
        if key in cards:
            _apply_form(cards[key], form)
        elif key[0] in sources:
            cards[key] = _form_card(*key, form)
    cards.update(
        ((card.match["manifest_id"], card.match["field"]), card) for card in _myotest_cards(schemas)
    )
    return list(cards.values())


def _interval_duration_cards(dataset: SqlDataset) -> list[_SearchCard]:
    cards: list[_SearchCard] = []
    if dataset.source != "interval" or not any(
        col.name == "duration_ms" for col in dataset.columns
    ):
        return cards
    topic = dataset.manifest_id.rsplit(".", 1)[-1].removesuffix("_stage")
    for column in dataset.columns:
        for code, label in (column.enum or {}).items():
            title = f"{label} {topic} duration"
            match: SearchMatch = {
                "manifest_id": dataset.manifest_id,
                "field": column.source_path or column.name,
                "display_name": title,
                "description": "Duration of each interval in this category",
                "unit": "ms",
                "measurement_form": "intervals",
                "time_basis": dataset.time_axis,
                "sql": {
                    "table": dataset.name,
                    "column": "duration_ms",
                    "filter_column": column.name,
                    "filter_value": code,
                },
            }
            cards.append(_SearchCard(match, [title], [dataset.name, "duration_ms"]))
    return cards


def _search_cards(schemas: Registry, sources: SearchSources) -> list[_SearchCard]:
    cards = _registry_cards(schemas, sources.local)
    by_field = {(card.match["manifest_id"], card.match["field"]): card for card in cards}
    for dataset in build_sql_datasets(schemas, set(sources.sql)).values():
        if dataset.source == "raw_record":
            continue
        for column in dataset.columns:
            key = (dataset.manifest_id, column.source_path or column.name)
            if (card := by_field.get(key)) is None:
                continue
            card.details.extend((dataset.name, column.name, column.meaning or ""))
            card.details.extend((column.enum or {}).values())
            card.match.setdefault("sql", {"table": dataset.name, "column": column.name})
        cards.extend(_interval_duration_cards(dataset))
    return cards


def _term_key(value: str) -> str:
    return " ".join(sorted(set(normalize(value).split())))


def _index_row(card: _SearchCard, schema: RegistrySchema) -> tuple[str, str, str, str]:
    match = card.match
    group = group_for(match["manifest_id"])
    match["group"] = group
    aliases = [*card.names, match.get("display_name", ""), match["manifest_id"]]
    context = [
        group,
        *_document_text(schema.get("titles", [])),
        match.get("unit") or "",
        match.get("measurement_form", ""),
        match.get("time_basis", ""),
        match.get("time_field", ""),
    ]
    return (
        "\n".join(sorted({_term_key(alias) for alias in aliases if alias})),
        normalize(" ".join(aliases)),
        normalize(" ".join(context)),
        normalize(" ".join(card.details)),
    )


def _rank_cards(cards: list[_SearchCard], schemas: Registry, terms: str) -> list[int]:
    expression = " AND ".join(f'"{word}"' for word in terms.split())
    with closing(sqlite3.connect(":memory:")) as index:
        index.execute(
            "CREATE VIRTUAL TABLE cards USING fts5(exact UNINDEXED, name, context, details)"
        )
        index.executemany(
            "INSERT INTO cards VALUES (?, ?, ?, ?)",
            (_index_row(card, schemas.get(card.match["manifest_id"], {})) for card in cards),
        )
        rows = index.execute(
            """
            SELECT rowid FROM cards WHERE cards MATCH ?
            ORDER BY instr(char(10) || exact || char(10), char(10) || ? || char(10)) > 0 DESC,
                     bm25(cards, 0, 5, 1, 1), rowid
            """,
            (expression, terms),
        )
        return [row[0] - 1 for row in cast("list[tuple[int]]", rows.fetchall())]


def search(
    schemas: Registry,
    status: str,
    query: str,
    pagination: tuple[int, int],
    sources: SearchSources = _NO_SEARCH_SOURCES,
) -> SearchResult:
    limit, offset = pagination
    terms = _term_key(query)
    if not terms:
        raise UsageError("query cannot be blank")
    cards = _search_cards(schemas, sources)
    cards.sort(key=lambda card: (card.match["manifest_id"], card.match["field"], card.names))
    matches = _rank_cards(cards, schemas, terms)
    return {
        "query": query,
        "matches": [cards[i].match for i in matches[offset : offset + limit]],
        "total": len(matches),
        "offset": offset,
        "limit": limit,
        "registry": status,
    }


def form_metadata(form: MetricForm) -> FormMetadata:
    result: FormMetadata = {}
    if form.collection_path is not None:
        result["collection_path"] = form.collection_path
    if form.time_field is not None:
        result["time_field"] = form.time_field
    if form.unit is not None:
        result["unit"] = form.unit
    return result


def myotest_form(field: str, definition: FieldDefinition) -> MeasurementForm:
    return {
        "field": field,
        "shape": "points",
        "source": "additional_internal",
        "time_basis": "relative",
        "time_field": "duration",
        "grouping_time_basis": "workout start in the configured timezone",
        "unit": definition.unit,
        "unit_status": "known",
        "category_scales": {
            "points": CATEGORY_SCALES[EXERCISE, MYOTEST_SCORE].describe(),
            "workouts": CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL].describe(),
        },
    }


def measurement_forms(
    manifest_id: str, allow_records: bool, schemas: Registry | None = None
) -> list[MeasurementForm]:
    forms: list[MeasurementForm] = [
        MeasurementForm(
            field=path,
            shape=form.shape,
            source=form.source,
            time_basis=form.time_basis,
            provenance="observed_local_payload",
            grouped_analysis_supported=(manifest_id, path) in FORMS and allow_records,
            **form_metadata(form),
        )
        for (name, path), form in sorted({**DESCRIBED_FORMS, **FORMS}.items())
        if name == manifest_id
    ]
    for form in forms:
        _enrich_measurement_form(form, manifest_id, schemas)
    if manifest_id == EXERCISE:
        forms.extend(
            {
                **myotest_form(myotest_field_path(data_type), definition),
                "display_name": definition.title,
                "source_versions": list(definition.source_versions),
                "grouped_analysis_supported": allow_records,
            }
            for data_type, definition in sorted(myotest_value_fields().items())
        )
    return forms


def _enrich_measurement_form(
    form: MeasurementForm, manifest_id: str, schemas: Registry | None
) -> None:
    path = form["field"]
    declared = next(
        (
            item
            for item in (schemas or {}).get(manifest_id, {}).get("fields", [])
            if item.get("path") == path.split(".")
        ),
        None,
    )
    unit = metric_unit(manifest_id, path, declared)
    if unit is not None:
        form["unit"] = unit
    if (manifest_id, path) in FORMS:
        form["unit_status"] = metric_unit_status(manifest_id, path, unit)
    if scale := CATEGORY_SCALES.get((manifest_id, form["field"])):
        form["category_scales"] = {"points": scale.describe()}


class _FieldDetails(NamedTuple):
    schema: RegistrySchema
    match: RegistryField
    form: MetricForm | None
    nested_form: MetricForm | None
    definition: FieldDefinition | None
    scale: CategoryScale | ScoreCategoryScale | AgesScale | None
    overall: bool


def _default_field(
    match: RegistryField | None,
    field: str,
    selectable: bool,
    documented: bool,
) -> RegistryField:
    if match is not None:
        return match
    if not selectable and not documented:
        raise UsageError("field not found in registry")
    return {"path": [field]}


def _resolve_field(
    schemas: Registry, manifest_id: str, field: str, selectable: bool
) -> _FieldDetails:
    schema = schemas.get(manifest_id, {})
    match = next(
        (f for f in schema.get("fields", []) if ".".join(f.get("path", [])) == field), None
    )
    form = metric_form(manifest_id, field)
    nested_form = (
        form if (manifest_id, field) in FORMS else DESCRIBED_FORMS.get((manifest_id, field))
    )
    definition = myotest_field(manifest_id, field)
    scale = scales().get((manifest_id, field))
    overall = manifest_id == EXERCISE and nested_form is not None and nested_form.shape == "summary"
    if overall:
        scale = CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL]
    documented = nested_form is not None or definition is not None or scale is not None
    match = _default_field(match, field, selectable, documented)
    return _FieldDetails(schema, match, form, nested_form, definition, scale, overall)


class _DiscoveryField(NamedTuple):
    manifest_id: str
    field: str
    selectable: bool
    active: bool
    allow_records: bool
    details: _FieldDetails


def _measurement_projections(manifest_id: str, field: str) -> list[str]:
    return [
        path for (name, path), item in FORMS.items() if name == manifest_id and item.source == field
    ]


def _add_measurement_details(result: _FieldResult, context: _DiscoveryField) -> None:
    manifest_id, field, selectable, active, allow_records, details = context
    form, nested_form = details.form, details.nested_form
    projections = _measurement_projections(manifest_id, field)
    if projections:
        result["measurement_projections"] = projections
    if nested_form:
        result["measurement_form"] = MeasurementForm(
            shape=nested_form.shape,
            source=nested_form.source,
            field=field,
            time_basis=nested_form.time_basis,
            provenance="observed_local_payload",
            **form_metadata(nested_form),
        )
    elif selectable:
        result["measurement_form"] = _scalar_measurement(field, cast(MetricForm, form))
    if nested_form or selectable:
        result["grouped_analysis_supported"] = bool(
            (selectable or (manifest_id, field) in FORMS) and active and allow_records
        )


def _scalar_measurement(field: str, form: MetricForm) -> MeasurementForm:
    return {
        "shape": "scalar",
        "source": field,
        "field": field,
        "time_basis": form.time_basis,
        "time_field": (form.time_field or "start_time")
        if form.time_basis == "instant"
        else "day_time",
    }


def _add_documentation(result: _FieldResult, context: _DiscoveryField) -> None:
    manifest_id, field, _, _, _, details = context
    nested_form, scale = details.nested_form, details.scale
    semantic = SEMANTICS.get((manifest_id, field))
    if "." in field:
        result["local"] = {
            "available": None,
            "reason": "Nested field presence has not been checked",
        }
        result["read_records"] = {
            "available": None,
            "reason": "Nested field visibility has not been checked",
        }
    if semantic:
        result["documented_semantics"] = dict(semantic)
        result["unit"] = semantic.get("unit") or result["unit"]
    if nested_form:
        result["unit"] = result["unit"] or nested_form.unit
        if result["unit"] is not None:
            measurement = cast(MeasurementForm, result.get("measurement_form"))
            measurement["unit"] = result["unit"]
    if scale:
        _add_category_details(result, context, scale)


def _add_category_details(
    result: _FieldResult,
    context: _DiscoveryField,
    scale: CategoryScale | ScoreCategoryScale | AgesScale,
) -> None:
    manifest_id, field, _, active, allow_records, details = context
    scope = "workouts" if details.overall else "points" if details.nested_form else "records"
    result["category_scales"] = {scope: scale.describe()}
    if (manifest_id, field) in CATEGORY_SCALES or details.overall:
        result["grouped_analysis_supported"] = bool(active and allow_records)


def _add_exercise_details(result: _FieldResult, context: _DiscoveryField) -> None:
    manifest_id, field, _, active, allow_records, details = context
    nested_form, definition, overall = details.nested_form, details.definition, details.overall
    if manifest_id == EXERCISE and field.startswith("sensing_status.heart_rate.") and nested_form:
        _add_heart_rate_details(result, field, active and allow_records)
    if overall and allow_records and active:
        nested_form = cast(MetricForm, nested_form)
        result["sql"] = {
            "table": "running_dynamics_ratings",
            "column": "overall_score",
            "filter": {"column": "data_type", "value": nested_form.selector},
            "category_column": "overall_category",
            "status_column": "overall_status",
            "scale_id_column": "overall_score_scale_id",
            "category_code_column": "overall_score_category_code",
            "category_table": "metric_scale_categories",
        }
    if definition:
        _add_myotest_details(result, field, definition, active and allow_records)


def _add_myotest_details(
    result: _FieldResult, field: str, definition: FieldDefinition, records_enabled: bool
) -> None:
    data_type = next(
        data_type for data_type in myotest_value_fields() if myotest_field_path(data_type) == field
    )
    result["display_name"] = definition.title
    result["description"] = [{"text": definition.description}]
    result["unit"] = definition.unit
    result["source_versions"] = list(definition.source_versions)
    result["measurement_form"] = myotest_form(field, definition)
    result["category_scales"] = result["measurement_form"].get("category_scales", {})
    result["grouped_analysis_supported"] = records_enabled
    if records_enabled:
        result["sql"] = {
            "table": "running_dynamics_points",
            "column": "normalized_value",
            "filter": {"column": "data_type", "value": data_type},
            "raw_column": "value",
            "unit_column": "value_unit",
            "category_column": "score_category",
            "scale_id_column": "score_scale_id",
            "category_code_column": "score_category_code",
            "category_table": "metric_scale_categories",
            "workout_rating_table": "running_dynamics_ratings",
            "workout_rating_scale_id_column": "overall_score_scale_id",
            "workout_rating_category_code_column": "overall_score_category_code",
        }


def _add_heart_rate_details(result: _FieldResult, field: str, records_enabled: bool) -> None:
    key = field.rsplit(".", 1)[1]
    unit, meaning = HEART_RATE_THRESHOLDS[key]
    result["type"] = "boolean" if key == "is_valid" else "integer"
    result["unit_status"] = "not_applicable" if key in ("type", "is_valid") else "known"
    result["documented_semantics"] = {"source_path": field, "meaning": meaning, "unit": unit}
    if key == "type":
        result["documented_semantics"]["enum"] = HEART_RATE_THRESHOLD_MODES
    if records_enabled:
        result["sql"] = {
            "table": "exercise_heart_rate_thresholds",
            "column": key,
            "join": "exercise_points.workout_id = exercise_heart_rate_thresholds.workout_id",
        }


def _add_score_details(result: _FieldResult, manifest_id: str, field: str) -> None:
    if manifest_id == "com.samsung.health.weight" and field == "body_fat":
        result["formula"] = {
            "expression": "body fat mass / total body mass * 100",
            "source": BODY_FAT_SOURCE,
            "note": "This defines the percentage; Samsung's sensor estimation algorithm is not documented here.",
        }
    if manifest_id == ENERGY_SCORE and field in ENERGY_SCORE_COMPONENTS:
        result["display_name"] = f"Energy Score: {ENERGY_SCORE_COMPONENTS[field]}"
    if manifest_id == ENERGY_SCORE and field == "total_score":
        result["energy_score"] = {
            "components": ["sleep", "activity", "heart rate"],
            "component_fields": dict(ENERGY_SCORE_COMPONENTS),
            "formula": "Samsung does not document the full formula",
            "source": ENERGY_SOURCE,
        }


def _unavailable_record_reason(present: bool, active: bool, allow_records: bool) -> str:
    if not allow_records:
        return "Record access is disabled"
    if not active:
        return "Manifest is not in the active local catalog"
    if not present:
        return "No local record contains a usable value"
    return "Field is redacted by the record privacy policy"


def _record_access(
    field: str, present: bool, selectable: bool, active: bool, allow_records: bool
) -> tuple[bool, str]:
    readable = selectable or ("." not in field and is_visible_record_field(field))
    available = present and active and allow_records
    reason = (
        "Select this field in read_records"
        if available and selectable
        else "Available in unprojected redacted records"
        if available and readable
        else _unavailable_record_reason(present, active, allow_records)
    )
    return readable, reason


def _local_field_reason(present: bool, local_stream: bool) -> str:
    if present:
        return "Usable value found in local records"
    if local_stream:
        return "No local record contains a usable value"
    return "No local records for this manifest"


def _add_unit_status(result: _FieldResult, context: _DiscoveryField) -> None:
    manifest_id, field, selectable, _, _, details = context
    semantic = SEMANTICS.get((manifest_id, field)) or {}
    if (
        details.definition
        or (manifest_id, field) in FORMS
        or selectable
        or "enum" in semantic
        or details.scale
    ):
        result["unit_status"] = unit_status(
            result["unit"],
            categorical="enum" in semantic or isinstance(details.scale, CategoryScale),
        )


# The catalog supplies distinct availability and permission facts for this field.
def field_detail(
    schemas: Registry,
    manifest_id: str,
    field: str,
    availability: tuple[bool, bool, bool, bool, bool],
) -> dict[str, object]:
    present, local_stream, allow_records, active, selectable = availability
    details = _resolve_field(schemas, manifest_id, field, selectable)
    schema, match = details.schema, details.match
    readable, reason = _record_access(field, present, selectable, active, allow_records)
    result: _FieldResult = {
        "manifest_id": manifest_id,
        "field": field,
        "schema_revision": schema.get("schema_revision"),
        "manifest_version": schema.get("manifest_version"),
        "provenance": schema.get("provenance"),
        "description": match.get("descriptions", []),
        "type": match.get("type"),
        "unit": metric_unit(manifest_id, field, match),
        "formula": match.get("formula"),
        "local": {
            "available": present,
            "reason": _local_field_reason(present, local_stream),
        },
        "read_records": {
            "available": bool(present and readable and active and allow_records),
            "reason": reason,
        },
        "field_selection": selectable and active and allow_records,
        "display_name": "Energy Score"
        if manifest_id == ENERGY_SCORE and field == "total_score"
        else None,
    }
    context = _DiscoveryField(manifest_id, field, selectable, active, allow_records, details)
    _add_measurement_details(result, context)
    _add_documentation(result, context)
    _add_exercise_details(result, context)
    _add_score_details(result, manifest_id, field)
    _add_unit_status(result, context)
    return dict(result)


def _field_presence(
    cache: _FieldValueCache, schemas: Registry, manifest_id: str, field: str
) -> tuple[bool, bool]:
    policy = field_selection_policy(manifest_id, field, schemas)
    missing_value = SCALAR_MISSING_VALUES.get((manifest_id, field))
    numeric_present = policy != "invalid" and cache.has_field_value(
        manifest_id, field, numeric=True, missing_value=missing_value
    )
    selectable = policy == "declared" or (policy == "observed" and numeric_present)
    present = (
        numeric_present
        if selectable
        else (False if (manifest_id, field) in FORMS else cache.has_field_value(manifest_id, field))
    )
    return present, selectable
