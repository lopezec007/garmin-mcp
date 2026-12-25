"""Tools that change the account: create, edit, delete and schedule workouts.

These are the only tools that write to Garmin Connect, and they are only
registered when ``GARMIN_MCP_WRITE=on`` (see ``Settings.write``).

A workout is described to the tools in a small vocabulary of its own (step
type, end condition, target in everyday units); ``_workout_payload`` turns
that into the JSON Garmin's workout service stores. The ids of the type
descriptors come from ``garminconnect.workout``. As elsewhere, Garmin's
answers are passed through rather than assumed to have a fixed shape.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from ..session import GarminSession
from ._common import DESTRUCTIVE, READ, WRITE, dump
from .training import (
    _STEP_TREE_KEYS,
    WorkoutId,
    _simplify,
    _strip,
    _workout_summary,
)

# -- Garmin's type descriptors -------------------------------------------------

_SPORT_IDS = {
    "running": 1,
    "cycling": 2,
    "other": 3,
    "swimming": 4,
    "strength_training": 5,
    "cardio_training": 6,
    "yoga": 7,
    "pilates": 8,
    "hiit": 9,
    "mobility": 11,
}
_STEP_TYPE_IDS = {
    "warmup": 1,
    "cooldown": 2,
    "interval": 3,
    "recovery": 4,
    "rest": 5,
    "repeat": 6,
    "other": 7,
}
_CONDITION_IDS = {
    "lap_button": ("lap.button", 1),
    "time": ("time", 2),
    "distance": ("distance", 3),
    "calories": ("calories", 4),
    "iterations": ("iterations", 7),
    "reps": ("reps", 10),
}
# Our target name -> (Garmin key, id, defined by a zone number?). Garmin has
# one target type for "heart rate zone 3" and "140-150 bpm": the first sets
# zoneNumber, the second the two target values.
_TARGETS = {
    "heart_rate_zone": ("heart.rate.zone", 4, True),
    "heart_rate": ("heart.rate.zone", 4, False),
    "power_zone": ("power.zone", 2, True),
    "power": ("power.zone", 2, False),
    "cadence": ("cadence", 3, False),
    "speed": ("speed.zone", 5, False),
    "pace": ("pace.zone", 6, False),
}
_MAX_ZONE = {"heart_rate_zone": 5, "power_zone": 7}
_NO_TARGET = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
_KILOGRAM = {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
_METER = {"unitId": 1, "unitKey": "meter", "factor": 100.0}

# Sports whose steps can name an exercise from Garmin's catalogue.
_EXERCISE_SPORTS = frozenset({"strength_training", "cardio_training", "hiit"})

_METERS_PER = {"km": 1000.0, "mi": 1609.344}
# Plausible limits for a custom range, per target type: (unit, lowest, highest).
# They catch values in the wrong unit (a heart rate of 0.8, a pace in minutes).
_RANGE_LIMITS = {
    "heart_rate": ("bpm", 30, 250),
    "power": ("watts", 10, 2500),
    "cadence": ("per minute", 10, 300),
}
_PACE_RE = re.compile(r"(\d{1,2}):([0-5]\d)")

Sport = Literal[
    "running",
    "cycling",
    "swimming",
    "strength_training",
    "cardio_training",
    "hiit",
    "yoga",
    "pilates",
    "mobility",
    "other",
]


# -- what the caller sends -----------------------------------------------------


class Target(BaseModel):
    """Intensity target of a step."""

    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "heart_rate_zone", "heart_rate", "power_zone", "power", "pace", "speed", "cadence"
    ] = Field(
        description="heart_rate_zone / power_zone: one of the user's configured zones (set "
        "`zone`). The others are a custom range (set `low` and `high`): heart_rate in bpm, "
        "power in watts, cadence in steps or revolutions per minute, pace as time per km "
        "('M:SS' such as '4:30', or seconds), speed in km/h. For pace and speed, "
        "`unit: 'mi'` switches to time per mile and mph. Swimming steps take no target."
    )
    zone: Annotated[int, Field(ge=1, le=7)] | None = Field(
        default=None, description="Zone number for heart_rate_zone (1-5) or power_zone (1-7)."
    )
    low: float | str | None = Field(
        default=None, description="One end of the range (either order is accepted)."
    )
    high: float | str | None = Field(default=None, description="The other end of the range.")
    unit: Literal["km", "mi"] = Field(
        default="km", description="Distance unit behind pace and speed values."
    )


class Step(BaseModel):
    """One executable step."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["warmup", "interval", "recovery", "rest", "cooldown", "other"]
    end_condition: Literal["time", "distance", "lap_button", "reps", "calories"] = Field(
        default="lap_button",
        description="What ends the step: after `end_value` seconds (time), metres (distance), "
        "repetitions (reps) or kcal (calories), or when the user presses the lap button.",
    )
    end_value: Annotated[float, Field(gt=0, le=1_000_000, allow_inf_nan=False)] | None = Field(
        default=None,
        description="Seconds, metres, repetitions or kcal, matching end_condition. "
        "Leave out for lap_button.",
    )
    target: Target | None = Field(
        default=None,
        description="Intensity target; omit for none. Not available in swimming workouts.",
    )
    description: str | None = Field(
        default=None, description="Optional note shown with the step, e.g. a form cue."
    )
    exercise: str | None = Field(
        default=None,
        description="Strength, cardio and HIIT workouts only: the exercise performed, by its "
        "name from find_exercises (e.g. 'Barbell Bench Press').",
    )
    weight_kg: Annotated[float, Field(ge=0, le=1000, allow_inf_nan=False)] | None = Field(
        default=None, description="Target load in kilograms for an exercise step."
    )


class Repeat(BaseModel):
    """A group of steps performed several times."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["repeat"]
    iterations: int = Field(ge=1, le=99, description="How many times the group is performed.")
    steps: list[Step] = Field(
        min_length=1, description="The steps of one round. Groups cannot be nested."
    )


StepsArg = Annotated[
    list[Annotated[Step | Repeat, Field(discriminator="type")]],
    Field(
        min_length=1,
        max_length=50,
        description="The workout in order. Each entry is a step (`type` warmup, interval, "
        "recovery, rest, cooldown or other) or a repeat group (`type: 'repeat'` with "
        "`iterations` and its own `steps`). Example, 10 min warm-up, 5 x (1 km at "
        "4:00-4:10/km, 90 s recovery), cool-down until lap press: "
        '[{"type":"warmup","end_condition":"time","end_value":600},'
        '{"type":"repeat","iterations":5,"steps":['
        '{"type":"interval","end_condition":"distance","end_value":1000,'
        '"target":{"type":"pace","low":"4:10","high":"4:00"}},'
        '{"type":"recovery","end_condition":"time","end_value":90}]},'
        '{"type":"cooldown"}]',
    ),
]

ScheduleDateArg = Annotated[
    str,
    Field(
        description="Calendar day: YYYY-MM-DD, 'today', 'tomorrow', or '+<N>d' for N days ahead."
    ),
]


# -- building Garmin's JSON ----------------------------------------------------


def _number(value: float | str, what: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise ToolError(f"{what}: {value!r} is not a number") from None
    if not 0 < number < float("inf"):
        raise ToolError(f"{what}: {value!r} must be a positive number")
    return number


def _pace_mps(value: float | str, unit: str) -> float:
    """A pace ('M:SS' or seconds, per km or mile) as metres per second."""
    match = _PACE_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    seconds = int(match[1]) * 60 + int(match[2]) if match else _number(value, "pace target")
    if seconds < 60:
        # "4.5" meant as minutes would otherwise become a 4.5 s/km sprint.
        raise ToolError(
            f"pace target {value!r} is not usable: give the time per {unit} as 'M:SS' "
            "(e.g. '4:30') or in seconds (270)"
        )
    return _METERS_PER[unit] / seconds


def _target_fields(target: Target | None) -> dict[str, Any]:
    if target is None:
        return {"targetType": dict(_NO_TARGET)}
    key, type_id, by_zone = _TARGETS[target.type]
    fields: dict[str, Any] = {
        "targetType": {
            "workoutTargetTypeId": type_id,
            "workoutTargetTypeKey": key,
            "displayOrder": type_id,
        }
    }
    if by_zone:
        if target.zone is None or target.low is not None or target.high is not None:
            raise ToolError(
                f"a {target.type} target takes `zone` only; for a custom range use "
                f"'{target.type.removesuffix('_zone')}' with `low` and `high`"
            )
        if target.zone > _MAX_ZONE[target.type]:
            raise ToolError(f"{target.type}: zone must be 1-{_MAX_ZONE[target.type]}")
        fields["zoneNumber"] = target.zone
        return fields
    if target.low is None or target.high is None or target.zone is not None:
        raise ToolError(
            f"a {target.type} target takes `low` and `high`"
            + (
                f"; for one of the user's zones use '{target.type}_zone' with `zone`"
                if f"{target.type}_zone" in _TARGETS
                else ""
            )
        )
    if target.type == "pace":
        bounds = [_pace_mps(target.low, target.unit), _pace_mps(target.high, target.unit)]
    elif target.type == "speed":
        per_hour = _METERS_PER[target.unit] / 3600
        bounds = [_number(v, "speed target") * per_hour for v in (target.low, target.high)]
    else:
        bounds = [_number(v, f"{target.type} target") for v in (target.low, target.high)]
        unit, lowest, highest = _RANGE_LIMITS[target.type]
        if min(bounds) < lowest or max(bounds) > highest:
            raise ToolError(
                f"{target.type} target {target.low}-{target.high} is not usable: give it in "
                f"{unit}, between {lowest} and {highest}"
            )
    # Garmin stores every range slow-to-fast / low-to-high (pace and speed in m/s).
    fields["targetValueOne"], fields["targetValueTwo"] = sorted(bounds)
    return fields


def _exercise_fields(name: str) -> dict[str, str]:
    """Garmin's category / exerciseName pair for a catalogue exercise."""
    # Imported on first use: the catalogue is a 16,000-line module.
    from garminconnect import exercises

    found = exercises.resolve(name)
    if found is None:
        wanted = " ".join(name.split()).lower()
        found = next((e for e in exercises.EXERCISES if e["name"].lower() == wanted), None)
    if found is None:
        close = [e["name"] for e in exercises.find(name)][:8]
        hint = f" Close matches: {', '.join(close)}." if close else ""
        raise ToolError(f"unknown exercise {name!r}: use a name returned by find_exercises.{hint}")
    return {"category": found["category"], "exerciseName": found["exercise"]}


def _step_payload(step: Step, order: int, sport: str) -> dict[str, Any]:
    condition_key, condition_id = _CONDITION_IDS[step.end_condition]
    if step.end_condition == "lap_button":
        if step.end_value is not None:
            raise ToolError(
                f"step {order}: end_value needs an end_condition (time, distance, reps or calories)"
            )
    elif step.end_value is None:
        raise ToolError(f"step {order}: end_condition '{step.end_condition}' needs an end_value")
    if step.end_condition == "reps":
        if sport not in _EXERCISE_SPORTS:
            raise ToolError(
                f"step {order}: end_condition 'reps' is only for "
                f"{', '.join(sorted(_EXERCISE_SPORTS))} workouts, not {sport}"
            )
        if step.end_value != int(step.end_value):
            raise ToolError(f"step {order}: reps must be a whole number, not {step.end_value}")
    if step.target is not None and sport == "swimming":
        # Garmin stores swim intensity differently (pace per 100 m, in the
        # secondary target); not built here until that is verified.
        raise ToolError(
            f"step {order}: targets are not supported in swimming workouts; "
            "describe the intensity in the step's `description` instead"
        )
    payload: dict[str, Any] = {
        "type": "ExecutableStepDTO",
        "stepOrder": order,
        "stepType": {
            "stepTypeId": _STEP_TYPE_IDS[step.type],
            "stepTypeKey": step.type,
            "displayOrder": _STEP_TYPE_IDS[step.type],
        },
        "endCondition": {
            "conditionTypeId": condition_id,
            "conditionTypeKey": condition_key,
            "displayOrder": condition_id,
            "displayable": True,
        },
        **_target_fields(step.target),
    }
    if step.end_value is not None:
        payload["endConditionValue"] = float(step.end_value)
    if step.description:
        payload["description"] = step.description
    if step.exercise is not None:
        if sport not in _EXERCISE_SPORTS:
            raise ToolError(
                f"step {order}: `exercise` is only for "
                f"{', '.join(sorted(_EXERCISE_SPORTS))} workouts, not {sport}"
            )
        payload.update(_exercise_fields(step.exercise))
    if step.weight_kg is not None:
        if step.exercise is None:
            raise ToolError(f"step {order}: weight_kg needs an `exercise`")
        payload["weightValue"] = float(step.weight_kg)
        payload["weightUnit"] = dict(_KILOGRAM)
    return payload


def _steps_payload(steps: list[Step | Repeat], sport: str) -> tuple[list[dict[str, Any]], int]:
    """Garmin's step tree, numbered depth-first, and the total of its timed steps (s)."""
    order = 0
    total = 0.0

    def timed(step: Step) -> float:
        return float(step.end_value or 0) if step.end_condition == "time" else 0.0

    out: list[dict[str, Any]] = []
    for step in steps:
        order += 1
        if isinstance(step, Step):
            out.append(_step_payload(step, order, sport))
            total += timed(step)
            continue
        group_order, children = order, []
        for child in step.steps:
            order += 1
            children.append(_step_payload(child, order, sport))
            total += timed(child) * step.iterations
        out.append(
            {
                "type": "RepeatGroupDTO",
                "stepOrder": group_order,
                "stepType": {
                    "stepTypeId": _STEP_TYPE_IDS["repeat"],
                    "stepTypeKey": "repeat",
                    "displayOrder": _STEP_TYPE_IDS["repeat"],
                },
                "numberOfIterations": step.iterations,
                "endCondition": {
                    "conditionTypeId": _CONDITION_IDS["iterations"][1],
                    "conditionTypeKey": "iterations",
                    "displayOrder": _CONDITION_IDS["iterations"][1],
                    "displayable": False,
                },
                "endConditionValue": float(step.iterations),
                "smartRepeat": False,
                "workoutSteps": children,
            }
        )
    return out, round(total)


def _sport_descriptor(sport: str) -> dict[str, Any]:
    return {
        "sportTypeId": _SPORT_IDS[sport],
        "sportTypeKey": sport,
        "displayOrder": _SPORT_IDS[sport],
    }


def _name(value: str) -> str:
    name = " ".join(value.split())
    if not name:
        raise ToolError("the workout name must not be empty")
    return name


def _workout_payload(
    name: str,
    sport: str,
    steps: list[Step | Repeat],
    description: str | None,
    pool_length_m: float | None,
) -> dict[str, Any]:
    if pool_length_m is not None and sport != "swimming":
        raise ToolError("pool_length_m is only for swimming workouts")
    step_tree, duration = _steps_payload(steps, sport)
    descriptor = _sport_descriptor(sport)
    payload: dict[str, Any] = {
        "workoutName": _name(name),
        "sportType": descriptor,
        # The sum of the timed steps: all that is known here. Steps that end
        # on distance, reps or the lap button add nothing to it.
        "estimatedDurationInSecs": duration,
        "workoutSegments": [
            {"segmentOrder": 1, "sportType": dict(descriptor), "workoutSteps": step_tree}
        ],
    }
    if description:
        payload["description"] = description
    if pool_length_m is not None:
        payload["poolLength"] = float(pool_length_m)
        payload["poolLengthUnit"] = dict(_METER)
    return payload


def _schedule_summary(entry: Any) -> Any:
    """A schedule entry without the workout's step tree."""
    return _simplify(_strip(entry, _STEP_TREE_KEYS))


def register(mcp: MCPServer, garmin: GarminSession) -> None:
    async def existing_workout(workout_id: int | str) -> dict[str, Any]:
        workout = await garmin.call("get_workout_by_id", workout_id)
        if not isinstance(workout, dict) or workout.get("workoutId") is None:
            raise ToolError(f"Garmin returned no workout for id {workout_id}")
        return workout

    @mcp.tool(**WRITE)
    async def create_workout(
        name: Annotated[
            str, Field(description="Name shown in the workout library and on the watch.")
        ],
        sport: Annotated[Sport, Field(description="The workout's sport.")],
        steps: StepsArg,
        description: Annotated[
            str | None, Field(description="Optional notes shown with the workout.")
        ] = None,
        pool_length_m: Annotated[
            float | None,
            Field(gt=0, le=150, description="Swimming only: pool length in metres (e.g. 25)."),
        ] = None,
        schedule_date: Annotated[
            str | None,
            Field(
                description="Optionally also put the new workout on the calendar on this day "
                "(YYYY-MM-DD, 'today', 'tomorrow' or '+<N>d'), as schedule_workout would."
            ),
        ] = None,
    ) -> str:
        """Create a new structured workout in the user's Garmin Connect workout
        library, from where it syncs to their watch or bike computer. This
        WRITES to the account: only call it when the user asked for a workout
        to be saved, and describe what was created. Returns the new workout's
        `workoutId` (steps can be reviewed with get_workout) and, with
        schedule_date, the calendar entry. Calling it twice creates two
        workouts. Check get_user_profile for the user's units and zones
        before choosing targets; all values here are metric unless `unit`
        says otherwise."""
        payload = _workout_payload(name, sport, steps, description, pool_length_m)
        day = await garmin.date(schedule_date) if schedule_date else None
        created = await garmin.write("upload_workout", payload)
        result: dict[str, Any] = {"created": _workout_summary(created)}
        if day is not None:
            workout_id = created.get("workoutId") if isinstance(created, dict) else None
            if workout_id is None:
                result["schedule_error"] = "Garmin returned no workoutId, so it was not scheduled."
            else:
                try:
                    scheduled = await garmin.write("schedule_workout", workout_id, day)
                except ToolError as exc:
                    # The workout exists now; say so instead of failing the call,
                    # or the caller would create it a second time.
                    result["schedule_error"] = (
                        f"The workout was created, but scheduling it failed: {exc} "
                        "Check get_training_calendar, and if it is not there use "
                        "schedule_workout, not create_workout."
                    )
                else:
                    result["scheduled"] = _schedule_summary(scheduled)
        return dump(result)

    @mcp.tool(**DESTRUCTIVE)
    async def update_workout(
        workout_id: WorkoutId,
        name: Annotated[str | None, Field(description="New name; omit to keep the name.")] = None,
        description: Annotated[
            str | None,
            Field(description="New notes; omit to keep them, pass an empty string to clear them."),
        ] = None,
        steps: Annotated[
            StepsArg | None,
            Field(
                description="New steps, replacing ALL existing steps (same format as "
                "create_workout); omit to keep the steps."
            ),
        ] = None,
    ) -> str:
        """Change a saved workout in place: rename it, change its notes, or
        replace its steps. The workout keeps its id, so calendar entries that
        use it show the new version. This OVERWRITES what was there (the old
        steps cannot be recovered), so only call it when the user asked for
        the change; read the workout with get_workout first when replacing
        steps. The sport cannot be changed -- create a new workout for that."""
        if name is None and description is None and steps is None:
            raise ToolError("nothing to change: pass name, description or steps")
        workout = dict(await existing_workout(workout_id))
        if name is not None:
            workout["workoutName"] = _name(name)
        if description is not None:
            workout["description"] = description or None
        if steps is not None:
            segments = workout.get("workoutSegments")
            sport = workout.get("sportType")
            sport_key = sport.get("sportTypeKey") if isinstance(sport, dict) else None
            if not isinstance(segments, list) or len(segments) != 1 or sport_key not in _SPORT_IDS:
                raise ToolError(
                    "the steps of this workout cannot be replaced here (it is a multi-sport "
                    "workout or has a shape this server does not build); name and description "
                    "can still be changed"
                )
            step_tree, duration = _steps_payload(steps, sport_key)
            segment = {k: v for k, v in segments[0].items() if not k.startswith("estimated")}
            workout["workoutSegments"] = [{**segment, "workoutSteps": step_tree}]
            workout["estimatedDurationInSecs"] = duration
            workout.pop("estimatedDistanceInMeters", None)
        updated = await garmin.write("update_workout", workout_id, workout)
        # Garmin answers a successful update with no body.
        summary = updated if isinstance(updated, dict) and updated else workout
        return dump({"updated": _workout_summary(summary)})

    @mcp.tool(**DESTRUCTIVE)
    async def delete_workout(workout_id: WorkoutId) -> str:
        """Permanently delete a workout from the user's workout library. Its
        calendar entries go with it, and it cannot be undone. Only call it when
        the user explicitly asked to delete this workout; if in doubt, confirm
        the name with them first. To take a workout off one day while keeping
        it in the library, use unschedule_workout instead. Recorded activities
        are never affected."""
        workout = await existing_workout(workout_id)
        await garmin.write("delete_workout", workout_id)
        return dump({"deleted": _workout_summary(workout)})

    @mcp.tool(**WRITE)
    async def schedule_workout(workout_id: WorkoutId, date: ScheduleDateArg) -> str:
        """Put a saved workout on the user's Garmin Connect calendar on a given
        day, so the watch offers it that day. This WRITES to the account: only
        call it when the user asked for it. The same workout can be scheduled
        on several days (one call each); scheduling it twice on one day adds
        two entries, so check get_training_calendar first if unsure. Returns
        the calendar entry with its `workoutScheduleId`, the id that
        unschedule_workout takes."""
        day = await garmin.date(date)
        return dump(
            {
                "scheduled": _schedule_summary(
                    await garmin.write("schedule_workout", workout_id, day)
                )
            }
        )

    @mcp.tool(**DESTRUCTIVE)
    async def unschedule_workout(
        schedule_id: Annotated[
            int | str,
            Field(
                description="Id of the calendar entry, NOT the workoutId: the `id` of a "
                "workout item from get_training_calendar, or the `workoutScheduleId` from "
                "get_scheduled_workouts or schedule_workout."
            ),
        ],
    ) -> str:
        """Remove one scheduled workout from the calendar. The workout itself
        stays in the library, and other days it is scheduled on are untouched.
        Only call it when the user asked for it. To move a workout to another
        day, unschedule it and call schedule_workout with the new date.
        Sessions that a Garmin Coach or training plan put on the calendar
        belong to that plan and should be left alone."""
        entry = await garmin.call("get_scheduled_workout_by_id", schedule_id)
        await garmin.write("unschedule_workout", schedule_id)
        return dump({"unscheduled": _schedule_summary(entry) or {"workoutScheduleId": schedule_id}})

    @mcp.tool(**READ)
    async def find_exercises(
        query: Annotated[
            str,
            Field(
                min_length=2,
                description="Part of an exercise name, e.g. 'bench press', 'plank', 'squat'.",
            ),
        ],
        limit: Annotated[
            int, Field(ge=1, le=100, description="Maximum number of exercises to return.")
        ] = 25,
    ) -> str:
        """Search Garmin's exercise catalogue (about 1,800 strength, cardio and
        HIIT exercises) by name. Returns each match's `name` -- the value to
        pass as a step's `exercise` in create_workout / update_workout -- with
        its muscles and equipment. Reads a list built into the server; nothing
        is sent to Garmin."""
        from garminconnect import exercises

        words = query.lower().split()
        matches = [
            e
            for e in exercises.EXERCISES
            if e["exercise"] and all(w in e["name"].lower() for w in words)
        ]
        matches.sort(key=lambda e: (len(e["name"]), e["name"]))
        return dump(
            {
                "count": len(matches[:limit]),
                "more_available": len(matches) > limit or None,
                "exercises": [
                    {
                        "name": e["name"],
                        "primary_muscles": e["primary_muscles"],
                        "secondary_muscles": e["secondary_muscles"],
                        "equipment": e["equipment"],
                    }
                    for e in matches[:limit]
                ],
            }
        )
