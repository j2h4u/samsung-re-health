# Model Context Protocol (MCP) Server

> **Disclaimer**: `samsung-re-health` is an unofficial, reverse-engineered project and is not affiliated with Samsung Electronics Co., Ltd. Its current Health document client reads cloud records with GET requests and does not modify them.

`samsung-re-health-mcp` provides the same MCP tools over stdio (the default) and Streamable HTTP. Every enabled result can contain personal health information and is sent to the configured MCP client.

## Installation

```bash
pip install 'samsung-re-health[mcp]'
```

## Configuration (e.g. for Claude Desktop or Hermes)

```json
{
  "mcpServers": {
    "samsung-re-health": {
      "command": "samsung-re-health-mcp",
      "args": []
    }
  }
}
```

## Streamable HTTP

```bash
samsung-re-health-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Configure the MCP client to connect to `http://127.0.0.1:8000/mcp`. The example uses the default HTTP bind address and port. Tool flags work in either transport.

HTTP mode accepts the bind address as the request host. Use `--allowed-host` to add an exact HTTP Host header value, including the port if the client sends one. An explicit allowed host is required for wildcard binds such as `0.0.0.0`. Requests carrying an Origin header are rejected. For network access, put the listener behind an authenticated HTTPS proxy and restrict direct access to the listener.

## Tools

- `status`: Inspect locally stored authentication presence and expiry metadata; this does not prove that Samsung has not revoked the token.
- `types`: List supported health data types and schemas.
- `inventory`: View record counts and available time ranges. The default response includes a compact overview of metric topics and `discovery.classification_complete`, which is true only when the registry is available, nonempty, and every published schema has an assigned topic. Unmapped schemas appear in the reserved `Needs classification` topic and keep classification incomplete. Use `group` to list catalog types, `query` to search field names and descriptions (with `limit` and `offset`), or `manifest_id` to inspect a schema and its confirmed measurement forms; add `field` for exact field details. Topics describe published schemas, including schemas with no local records. An exact `manifest_id` open can show a registry-only schema with zero local records. Confirmed forms do not imply local values; nested field availability is unknown until examined.
- `analyze`: Run structured analytics (sleep, activity, heart rate, weight) with formula provenance. When `--allow-records` is enabled, request compact historical statistics with `health_type`, `field`, `since`, `until`, and `group_by` (`day`, `week`, `month`, or `year`), for example `{"health_type":"stress","field":"binning_data.score","since":"2024-01-01","until":"2024-03-31","group_by":"week"}`. The result contains one calendar bucket per interval, with count, arithmetic mean, minimum and maximum; missing buckets have count 0 and null statistics. Buckets use the configured timezone, weeks start Monday, and date-only `until` includes that entire local day. Points and intervals belong to the bucket containing their start. At most 100 buckets are allowed; choose a larger group or narrower range if needed. `binning_data.score` refers to stress interval samples, not the summary record score.

  The top-level `unit` describes numeric values; `null` means no unit is established. Metric details, grouped analysis, and numeric SQL column descriptions also distinguish `known`, `unknown`, and `not_applicable` (such as coded categories or indexes) in `unit_status`. A known unit supplied by the source is reported as given. Exercise live speed is measured in m/s, not pace. For Running, cadence represents steps per minute, counting each footfall from both feet; values are reported as supplied. Across sports, cadence metadata remains `count/min`: the counted action depends on the activity and must not automatically be interpreted as steps for swimming or cycling.

  Myotest fields `additional_internal.Myotest.<data_type>.chart_data.value` use the same calendar parameters. Version 2 supports `asymmetry` (signed percent), `effective_contact_time` and `effective_flight_time` (milliseconds), `regularity` (unitless, `1`), `undulation` (centimeters), and `stiffness` (`kNm`, as labeled by Samsung). Unsupported versions, out-of-range values, and v2 points marked invalid by score 3 retain their raw point but have null `normalized_value` and `value_unit`. The top-level `unit` is the canonical field unit. Each bucket's `count` is the number of eligible normalized points and `total_count` is the number of structurally readable points for that field. Statistics use eligible values only. Buckets are assigned by workout start in the configured timezone; points have relative duration and source order, not absolute timestamps. `unreadable_records` is a top-level count of workouts whose Myotest data could not be read in the selected workout-start window; it is shared across Myotest fields and is not split by metric or bucket.

  Daily Samsung records with a UTC date label use that calendar date regardless of timezone. For these records, timestamp bounds select whole local calendar dates. Field details expose the source time basis. If present, `unreadable_records` counts records whose nested measurement source could not be read; the completeness of the resulting statistics is unknown.
- `summary`: Generate a high-level health overview.
- `sync_status`: Inspect local cache size and synchronization state. Each stream includes `last_successful_sync_ms`; `sync_in_progress` reports whether a sync is running. Pass `refresh: true` to request an on-demand run when a sync trigger socket is configured. The response sets `refresh_accepted: true` only when the request was acknowledged; acceptance means queued, not completed. The default is `refresh: false`.

- `read_records`: Retrieve individual records with a hard server-enforced limit (max 50) and automatic redaction of internal URLs, hardware IDs, and private tokens. Enabled only with `--allow-records`. Use `field` for one numeric measurement or `fields` for several, for example `manifest_id: "weight", fields: ["weight", "body_fat", "body_fat_mass"]`. Selected records contain timestamps and those measurements only; absent or non-finite measurements are null. Inventory field details report whether selection is supported. `since`, `until`, `limit` and `offset` apply to selected records as well.
- `query`: Run read-only SQL over one to four local health tables. Enabled only with `--allow-records`. Use `inventory` with a manifest ID to discover its `sql_tables`, columns, units and time basis. Supply `sql`, `tables`, `since`, and `until`. Dates and timestamps use ISO-8601. A date-only `until` includes that entire day in the configured timezone. Results contain `columns`, `rows`, `truncated`, and `timezone`. `unreadable_records`, when present, counts source records that could not be read by table. Queries have a 10-second execution budget, at most 50,000 source documents (128 MiB) and 350,000 projected rows. Results are limited to 100 rows and 16 KiB. Queries run one at a time without blocking other tools. Narrow the range if a query exceeds a limit.

  Every stored Samsung stream has a table marked `source: raw_record` in its `sql_tables`. These tables appear automatically, including for streams without a schema description. Use the returned table name and query `json_extract(data, '$.goal_value')` or join `json_each(data, '$.items')` to read an array. `record_id` identifies the record locally. `start_time_ms` and `end_time_ms` are the mirror's indexed bounds. Records without both bounds are included and may have a null timestamp. `data` preserves source values with privacy filtering and decodes embedded JSON within a per-record 16 MiB input limit. Stored files and opaque binary values are outside this SQL surface. Use measurement tables when you need labeled units, categories, or the time axis of a decoded series.
  For `com.samsung.shealth.activity.day_summary`, `extra_data.hourlyDataList.moveHourly` uses the recorded hour's absolute timestamp. SQL represents Samsung's flag as `1` for true, `0` for false and `NULL` when the hour has no flag. In `analyze`, the mean is the share of recorded flags that indicate movement and the count is the number of valid flags. Calendar buckets use the configured timezone.
  The same stream exposes `activity_day_intervals` and `activity_day_units`. Both use Samsung's stored day label and retain millisecond offsets within that day. Rows include their source position and can be joined by `record_id`. The offsets alone do not provide local clock times.

  Samsung record tables and their measurement projections include `source_app_id` (the app that wrote the record), `reported_source_app_id` (a separate source package when Samsung provides one), `source_device_key` (a stable pseudonym for grouping), and `source_device_model` (when a synced device profile resolves the key). Missing metadata remains `NULL`. A record imported by a mobile app can identify the phone even when a scale took the measurement. To attribute sleep stages to the watch on the parent session, join `com_samsung_health_sleep_stage_intervals` with `com_samsung_health_sleep_intervals` on `sleep_id`. The stage row also carries its own source. Raw device profiles expose the model and numeric device categories; they omit user-assigned names and Samsung device identifiers.

  Food information reports the nutrients per recorded serving and the original serving fields (`metric_serving_amount`, `metric_serving_unit`, and `default_number_of_serving_unit`). For food intake, read `amount` together with `unit`. Samsung uses `120001` for the default serving, `120002` for grams, `120003` for ounces, `120004` for kcal, `120005` for millilitres, and `-1` for an undefined unit. These quantities can have different units in the same result. SQL exposes the original `meal_type` and its recognized `meal_type_category`. For example, filter `com_samsung_health_food_intake_scalars` with `WHERE meal_type_category = 'Breakfast'`. Product records use their creation time and intake records use the meal time.

  For example, average stress score by day:

  ```json
  {"sql":"SELECT day, AVG(score) AS average_score FROM stress_points GROUP BY day ORDER BY day","tables":["stress_points"],"since":"2024-01-01","until":"2024-01-31"}
  ```

  For `stress_points`, `day` is the point's date in the configured timezone and `time_ms` is Unix epoch milliseconds. Other tables can use a documented source calendar label instead; check `time_basis` in their inventory description.

  For `binning_data.score`, `inventory` describes Samsung's score ranges and labels. `analyze` adds the point distribution for Relaxed, Low, Moderate and High to the numeric statistics. SQL exposes the same labels as `stress_points.score_category` and the classification status as `score_status`. Categories are calculated from each point's score using the phone app's display scale.

  For AGEs, Samsung uses the three inner limits in the day's five-value boundary list to classify `score`. When Samsung supplies no such list, the app can classify the chart percentage instead. Inventory describes the applicable inputs and category names. Grouped analysis classifies each day before counting its category.

  `metric_scale_categories` lists the confirmed category definitions from the metric dictionary. It includes labels, units, the input used for classification, any interval boundaries, available Samsung colors, and applicable source versions. The field's `inventory` entry identifies its SQL table and category columns. Join on both the measurement's scale ID and its category code. For example, AGEs uses `score_scale_id = scale_id` and `score_category_code = category_code`. Its definitions use the boundaries observed in the selected date window. Fixed definitions and documented code lists are available even when the window has no observations. For code lists such as sleep stages and ECG classifications, the original Samsung code identifies the category.

  Search `Energy Score` in `inventory` to find the total and the four component scores. For calendar analysis, use the `com.samsung.shealth.vitality_score` manifest with `sleep_score`, `activity_score`, `shr_score` (sleeping heart rate score), or `shrv_score` (sleeping heart rate variability score). The same fields are in `com_samsung_shealth_vitality_score_scalars` and use Samsung's calendar date. The component values are scores.

  The same daily table includes the duration of moderate to vigorous activity (`mvpa_time`, milliseconds), the activity intensity shown by Samsung in bpm (`mvpa_impulse`), and the ratio of short-term to long-term activity (`activity_balance`). Each has the bounds provided by Samsung. The original values keep their source units and precision.

  `com.samsung.shealth.calories_burned` exposes daily active calories, resting calories, the thermic effect of food, and Samsung's exercise calories when present. Each field uses kcal and keeps the value provided by Samsung.

  `com.samsung.shealth.alerted_heart_rate` exposes alert intervals, thresholds and the original high or low alert code in SQL. The `binning_data.heart_rate`, `binning_data.heart_rate_min` and `binning_data.heart_rate_max` forms support calendar analysis and SQL using the timestamp of each measurement.

  The `com.samsung.shealth.sleep_combined` manifest offers sleep cycle count (`sleep_cycle`), awake time percentage (`movement_awakening`), deep sleep percentage (`physical_recovery`), and REM sleep consistency percentage (`mental_recovery`). Use these fields in `inventory`, `analyze`, or the `com_samsung_shealth_sleep_combined_scalars` SQL table. The record is grouped by the start of the session in the configured timezone.

  The blood pressure manifest exposes `systolic`, `diastolic` and `mean` in mmHg. A zero in the source `mean` field is treated as missing. Exercise `sweat_loss` is in mL. Oxygen saturation session `min` and `max` are percentages, and `low_duration` is time below 90% in seconds. Skin temperature `baseline`, `lower_bound`, `upper_bound`, `min` and `max` are in °C.

  In `com.samsung.health.nutrition`, carbohydrates, protein, fiber, sugars and fat types are in grams. Cholesterol, sodium and potassium are in milligrams. Calcium, iron and vitamins A, C and D are percentages of recommended daily intake. Breathing exercises have a `cycle` count. Stress session `min` and `max` come from the session record; `binning_data.score` still selects the detailed interval series.

  For `com.samsung.health.antioxidant.antioxidant`, `analyze` adds a distribution by Samsung's published score bands. Very low is below 50, Low is 50 to below 75, and Adequate is 75 to 100. The SQL columns `antioxidant_category` and `antioxidant_status` describe this calculation. The `level` column, where supplied, remains the original Samsung field.

  Search `Daily Cardio Load` in `inventory` to find accumulated load and recovery duration. The `com_samsung_shealth_training_load_daily_scalars` table exposes completed load, recommended bounds, short- and long-term load and Samsung's `recovery_time` in minutes. Use `recovery_time / 60.0 AS recovery_hours` for hours. The day uses the source record's `time` in the configured timezone. `time_ms` exposes that timestamp for queries.

  The `com.samsung.shealth.training_load` stream also exposes within-day load, accumulated load and estimated recovery at Samsung's original `time_in_millis` sample times. Recovery minutes were corroborated by matching daily records at the same times. Load units remain unknown. Sample intervals vary, and `analyze` summarizes the recorded samples with count, mean, minimum and maximum. The parent scalar rows use the source session's `start_time` as their date filter anchor.

  The `exercise_hr_zone_settings` table exposes the history of zone calculation settings. `activity_type` contains the decimal code Samsung supplies in `exercise_id`, such as `1002` for running. Unrecognized values appear as `NULL`. Inventory lists the Samsung mode codes for a custom maximum heart rate, an automatic maximum, aerobic and anaerobic thresholds, and `hrr`. Each settings record also contains the mode and version.

  Search `Fitness Index` in `inventory` for the overall score and five components. The Samsung schema defines both versions on a 0–100 scale. Fields ending in `_daily_score` use the preceding seven days, and fields ending in `_agg` hold Samsung's aggregated scores. The record's `create_time` anchors both versions in `analyze` and in the `com_samsung_shealth_physical_fitness_score_scalars` SQL table.

  Search `Fitness Index weekly mission` for the cardio, strength, endurance and flexibility target and achieved durations in minutes. The `com_samsung_shealth_physical_fitness_score_mission_workout_scalars` table keeps Samsung's `week` label, the source `day_time` as `time_ms`, and the local calendar day. Missing durations are null.

  Search `Vitals` to find the overnight means and personal range bounds for pulse, HRV, SpO₂, respiratory rate and skin temperature. Vitals uses Samsung's UTC date label `day_time` in SQL and grouped analysis. Graph positions 0–5, 6–14 and 15–20 mean below, within and above the personal range. The SQL table preserves positions and adds category labels and statuses. Grouped analysis of a `*_level_pos` field counts nights per label. Samsung's missing measurement marker is returned as null. Search `Energy Score sleeping` for the separate pulse and HRV measurements used by Energy Score, their previous averages and range bounds.

  `com_samsung_shealth_exercise_max_heart_rate_scalars` exposes the aerobic and anaerobic threshold pulse in beats per minute. The separate heart-rate-zone stream preserves its own timestamps and values.

  `exercise_heart_rate_thresholds` exposes the original heart-rate fields saved inside each workout. Search `aerobic threshold` or `sensing_status.heart_rate.at` in `inventory` for the field meaning, units and SQL columns. Join to `exercise_points` on `workout_id`, and include the workout's start in the query range. `at` and `ant` are the thresholds in bpm. `is_valid` carries Samsung's original flag as `0` or `1`. Missing values remain `NULL`. Write any comparison or aggregate in the SQL query.

  Filter workouts in `com_samsung_health_exercise_scalars` using the original `exercise_type` code or the documented `exercise_type_category` label. For example, label `Running` is Samsung code 1002. The workout's `record_id` joins to `workout_id` in series such as `running_dynamics_points`. Unknown codes remain available in `exercise_type`.

  Search `Heart Health Score` for the overall score and its exercise, sleep, body mass index, and mean arterial pressure components. Scores are on Samsung's 0–100 scale and use the calendar date in `day_time`. Days without a score keep a null value in `com_samsung_shealth_heart_health_score_scalars`. The source `insight` blob contains Samsung message identifiers.

  The `com_samsung_health_sleep_intervals` and `com_samsung_health_sleep_stage_intervals` tables expose start, end and elapsed duration, with a matching opaque `sleep_id`. A range selects overlapping intervals; `duration_ms` remains the full source interval. `ecg_samples`, `running_dynamics_points` (Myotest), and `exercise_laps` use `session_start_ms` and source point order. ECG sample offsets are derived from sample frequency; Myotest `duration` is relative and does not establish an absolute point timestamp, and a lap's source position is not an asserted chronological lap number.

  `running_dynamics_points.value` is the raw Myotest `chart_data[].value`. For the six Myotest fields listed above, `normalized_value` and `value_unit` contain the v2 conversion when supported. Asymmetry and undulation are multiplied by 100, stiffness is divided by 1000, and the other values are unchanged. Conversions follow Samsung Health Android 7.1.4.003; metric descriptions also draw on [Myotest Core Features](https://www.myotest.com/core-features). Filter by the exact `data_type` for the field; these values identify Myotest series in this table, not globally across tables. After filtering, `COUNT(*)` counts readable raw points, while `COUNT(normalized_value)` counts points eligible for calculations. For example:

  ```json
  {"sql":"SELECT data_type, COUNT(*) AS readable_points, COUNT(normalized_value) AS eligible_points, AVG(normalized_value) AS average, MIN(value_unit) AS unit FROM running_dynamics_points WHERE data_type = 'asymmetry' GROUP BY data_type","tables":["running_dynamics_points"],"since":"2024-01-01","until":"2024-01-31"}
  ```

  SQL returns the window-wide unreadable workout count as `unreadable_records.running_dynamics_points`. It uses the workout-start window before metric filtering, so it is shared across metrics and may be nonzero when no rows for the selected type are returned. Unreadable workouts are excluded from both counts.

  For the six Myotest fields, `analyze` reports `category_distributions.points` and `category_distributions.workouts` alongside the numeric measurement statistics. The workout rating comes from Samsung's `overall_score`. Each distribution gives the share among recognized ratings and separate counts for missing, unknown and invalid ratings. Use the `.overall_score` field to request only the workout distribution. `inventory` describes the scale, order, and colors. In SQL, `running_dynamics_points` exposes the source version, score, category and status. `running_dynamics_ratings` exposes one overall rating per workout and metric.

  Use `activity_level` with the `com.samsung.shealth.activity_level` manifest for the calendar distribution of Samsung's activity intensity categories. The corresponding SQL columns are `activity_level`, `activity_level_category` and `activity_level_status` in `com_samsung_shealth_activity_level_scalars`.

  `best_records` uses the achievement date, while `sleep_coaching_sessions` uses UTC calendar date labels. `exercise_photos` exposes only timestamps, an opaque exercise link and image presence. `stress_calibration_bins` uses the saved date; the bin meanings are undocumented. Exercise location data includes altitude and accuracy with unspecified units. `mood_entries` exposes mood and AI-generated codes whose meanings are unknown.

  Search `Sleep Coaching mission` to find `sleep_coaching_missions`. Join its opaque `session_id` to `sleep_coaching_sessions.record_id`. The mission's calendar day is the session's UTC start date plus its zero-based `day_index`. Completion, time-of-day codes and the JSON list of answer codes are separate fields. An unanswered item has a null `answer_codes`.

  `cycle_predictions` filters on Samsung's predicted menstruation start day, a UTC calendar label; it can be empty if Samsung has not sent records. `com_samsung_shealth_exercise_route_scalars` uses `saved_at_ms` from the route's creation time, not the workout time, and includes numeric distance, duration, altitude gain and loss, and mean grade. Route coordinates are not exposed.
- `sync`: Standalone direct cloud synchronization, enabled only with `--allow-sync`. This option is for standalone servers; deployed mode uses the sync trigger socket through `sync_status` instead.

MCP tool names are unprefixed. When registering this server in Gateway, use `samsung-health__` as the single Gateway namespace prefix.

Both direct synchronization and a refresh request use read-only `GET` requests against Samsung Health, but can write the local SQLite mirror and synchronization checkpoints. The direct `sync` tool therefore has effect annotations `readOnlyHint=false`, `idempotentHint=false`, `destructiveHint=false`, and `openWorldHint=true`. These describe the complete local operation, not just the remote HTTP method; `destructiveHint=false` preserves the read-only Health-record boundary.

## Privacy and Effect Boundaries

- **Current record boundary**: Health document synchronization uses HTTPS `GET`; SCSP endpoints are fixed, the account authority is runtime-supplied but allowlisted, and sync writes the local mirror.
- **Clinical scope**: Project-provided analyses are descriptive, not diagnostic or prescriptive. Raw records can still contain vendor-authored labels or free text.
- **Redaction**: Project-owned token fields are masked. The gated individual-record tool additionally allowlists fields; aggregate tools are not anonymized.
- **Strict Bounding**: Pagination parameters are strictly validated; out-of-range values are rejected rather than silently clamped.
