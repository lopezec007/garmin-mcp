from dataclasses import replace

import pytest
from conftest import call, call_error
from mcp import Client

from garmin_mcp.config import Settings
from garmin_mcp.server import build_server

WRITE_TOOLS = {
    "create_workout",
    "update_workout",
    "delete_workout",
    "schedule_workout",
    "unschedule_workout",
    "find_exercises",
}

INTERVALS = [
    {"type": "warmup", "end_condition": "time", "end_value": 600},
    {
        "type": "repeat",
        "iterations": 5,
        "steps": [
            {
                "type": "interval",
                "end_condition": "distance",
                "end_value": 1000,
                "target": {"type": "pace", "low": "4:10", "high": "4:00"},
            },
            {"type": "recovery", "end_condition": "time", "end_value": 90},
        ],
    },
    {"type": "cooldown"},
]

STORED = {
    "workoutId": 42,
    "ownerId": 9,
    "workoutName": "Tempo 20",
    "description": "old notes",
    "sportType": {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
    "estimatedDurationInSecs": 2400,
    "estimatedDistanceInMeters": 8000.0,
    "workoutSegments": [
        {
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [{"type": "ExecutableStepDTO", "stepId": 7, "stepOrder": 1}],
        }
    ],
}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return replace(settings, write=True)


def uploaded(fake) -> dict:
    ((payload,), _kwargs) = fake.calls_to("upload_workout")[-1]
    return payload


def steps_of(payload: dict) -> list[dict]:
    return payload["workoutSegments"][0]["workoutSteps"]


# -- the switch ----------------------------------------------------------------


async def test_write_tools_are_absent_by_default(tmp_path, garmin):
    read_only = Settings(token_dir=tmp_path / "t", oauth=False, oauth_db=tmp_path / "o.db")
    assert read_only.write is False
    server = build_server(read_only, garmin)
    assert not WRITE_TOOLS & {t.name for t in await server.list_tools()}
    assert "read-only" in server.instructions
    async with Client(server) as c:
        result = await c.call_tool("delete_workout", {"workout_id": 42})
    assert result.is_error
    assert garmin._api.calls == []


async def test_write_tools_are_annotated_as_writes(settings, garmin):
    server = build_server(settings, garmin)
    tools = {t.name: t for t in await server.list_tools()}
    assert WRITE_TOOLS <= set(tools)
    assert "create_workout" in server.instructions
    hints = {
        name: (tools[name].annotations.read_only_hint, tools[name].annotations.destructive_hint)
        for name in WRITE_TOOLS
    }
    assert hints == {
        "create_workout": (False, False),
        "schedule_workout": (False, False),
        "update_workout": (False, True),
        "delete_workout": (False, True),
        "unschedule_workout": (False, True),
        "find_exercises": (True, False),
    }
    for name in WRITE_TOOLS:
        assert tools[name].output_schema is None, name


def test_write_switch_from_env(monkeypatch):
    monkeypatch.delenv("GARMIN_MCP_WRITE", raising=False)
    assert Settings.from_env().write is False
    monkeypatch.setenv("GARMIN_MCP_WRITE", "on")
    assert Settings.from_env().write is True
    monkeypatch.setenv("GARMIN_MCP_WRITE", "yse")
    with pytest.raises(ValueError, match="GARMIN_MCP_WRITE"):
        Settings.from_env()


# -- create --------------------------------------------------------------------


async def test_create_workout_builds_garmin_payload(client, fake):
    fake.responses["upload_workout"] = lambda payload: {**payload, "workoutId": 77}
    out = await call(client, "create_workout", name="  5 x 1 km ", sport="running", steps=INTERVALS)
    assert out == {
        "created": {
            "workoutId": 77,
            "workoutName": "5 x 1 km",
            "sport": "running",
            "estimatedDurationInSecs": 1050,
        }
    }
    payload = uploaded(fake)
    assert payload["workoutName"] == "5 x 1 km"
    assert payload["sportType"] == {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
    assert payload["estimatedDurationInSecs"] == 600 + 5 * 90
    assert "description" not in payload and "poolLength" not in payload
    (segment,) = payload["workoutSegments"]
    assert segment["segmentOrder"] == 1 and segment["sportType"]["sportTypeKey"] == "running"

    warmup, repeat, cooldown = segment["workoutSteps"]
    assert warmup == {
        "type": "ExecutableStepDTO",
        "stepOrder": 1,
        "stepType": {"stepTypeId": 1, "stepTypeKey": "warmup", "displayOrder": 1},
        "endCondition": {
            "conditionTypeId": 2,
            "conditionTypeKey": "time",
            "displayOrder": 2,
            "displayable": True,
        },
        "endConditionValue": 600.0,
        "targetType": {
            "workoutTargetTypeId": 1,
            "workoutTargetTypeKey": "no.target",
            "displayOrder": 1,
        },
    }
    assert repeat["type"] == "RepeatGroupDTO"
    assert repeat["stepType"]["stepTypeKey"] == "repeat"
    assert (repeat["stepOrder"], repeat["numberOfIterations"]) == (2, 5)
    assert repeat["endCondition"]["conditionTypeKey"] == "iterations"
    assert repeat["endConditionValue"] == 5.0
    interval, recovery = repeat["workoutSteps"]
    assert (interval["stepOrder"], recovery["stepOrder"], cooldown["stepOrder"]) == (3, 4, 5)
    assert interval["endCondition"]["conditionTypeKey"] == "distance"
    assert interval["endConditionValue"] == 1000.0
    assert interval["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    # 4:10/km is the slower end, so it is the lower speed (m/s).
    assert interval["targetValueOne"] == pytest.approx(4.0)
    assert interval["targetValueTwo"] == pytest.approx(1000 / 240)
    assert "zoneNumber" not in interval
    assert cooldown["endCondition"] == {
        "conditionTypeId": 1,
        "conditionTypeKey": "lap.button",
        "displayOrder": 1,
        "displayable": True,
    }
    assert "endConditionValue" not in cooldown


@pytest.mark.parametrize(
    ("target", "key", "expected"),
    [
        ({"type": "heart_rate_zone", "zone": 2}, "heart.rate.zone", {"zoneNumber": 2}),
        ({"type": "power_zone", "zone": 7}, "power.zone", {"zoneNumber": 7}),
        (
            {"type": "heart_rate", "low": 150, "high": 140},
            "heart.rate.zone",
            {"targetValueOne": 140.0, "targetValueTwo": 150.0},
        ),
        (
            {"type": "power", "low": 200, "high": 220},
            "power.zone",
            {"targetValueOne": 200.0, "targetValueTwo": 220.0},
        ),
        (
            {"type": "cadence", "low": "170", "high": 180},
            "cadence",
            {"targetValueOne": 170.0, "targetValueTwo": 180.0},
        ),
        (
            {"type": "speed", "low": 36, "high": 18},
            "speed.zone",
            {"targetValueOne": 5.0, "targetValueTwo": 10.0},
        ),
        (
            {"type": "pace", "low": 480, "high": "8:00", "unit": "mi"},
            "pace.zone",
            {"targetValueOne": 1609.344 / 480, "targetValueTwo": 1609.344 / 480},
        ),
    ],
)
async def test_create_workout_targets(client, fake, target, key, expected):
    step = {"type": "interval", "end_condition": "time", "end_value": 60, "target": target}
    await call(client, "create_workout", name="T", sport="cycling", steps=[step])
    (built,) = steps_of(uploaded(fake))
    assert built["targetType"]["workoutTargetTypeKey"] == key
    values = {k: built.get(k) for k in ("zoneNumber", "targetValueOne", "targetValueTwo")}
    assert {k: v for k, v in values.items() if v is not None} == pytest.approx(expected)


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([{"type": "interval", "end_condition": "time"}], "needs an end_value"),
        ([{"type": "interval", "end_value": 60}], "end_value needs an end_condition"),
        ([{"type": "interval", "target": {"type": "heart_rate_zone", "zone": 6}}], "zone must be"),
        (
            [{"type": "interval", "target": {"type": "heart_rate_zone", "low": 1, "high": 2}}],
            "zone",
        ),
        ([{"type": "interval", "target": {"type": "power", "zone": 3}}], "power_zone"),
        ([{"type": "interval", "target": {"type": "pace", "low": 4.5, "high": 5}}], "M:SS"),
        ([{"type": "interval", "target": {"type": "cadence", "low": "x", "high": 5}}], "number"),
        ([{"type": "interval", "exercise": "Plank"}], "only for"),
        ([{"type": "interval", "weight_kg": 20}], "needs an `exercise`"),
        ([{"type": "interval", "end_condition": "reps", "end_value": 8}], "only for"),
        ([{"type": "interval", "end_condition": "time", "end_value": "Infinity"}], "end_value"),
        ([{"type": "interval", "target": {"type": "heart_rate", "low": 0.7, "high": 0.8}}], "bpm"),
        ([{"type": "interval", "target": {"type": "power", "low": 200, "high": 9000}}], "watts"),
        ([{"type": "interval", "duration": 60}], "duration"),
        ([{"type": "sprint"}], "type"),
        (
            [
                {
                    "type": "repeat",
                    "iterations": 2,
                    "steps": [{"type": "repeat", "iterations": 2, "steps": [{"type": "rest"}]}],
                }
            ],
            "steps",
        ),
        ([], "steps"),
    ],
)
async def test_create_workout_rejects_bad_steps_before_writing(client, fake, steps, message):
    error = await call_error(client, "create_workout", name="T", sport="running", steps=steps)
    assert message in error
    assert fake.calls == []


async def test_create_workout_rejects_bad_arguments(client, fake):
    step = [{"type": "interval"}]
    assert "empty" in await call_error(
        client, "create_workout", name="  ", sport="running", steps=step
    )
    assert "swimming" in await call_error(
        client, "create_workout", name="T", sport="running", steps=step, pool_length_m=25
    )
    await call_error(client, "create_workout", name="T", sport="walking", steps=step)
    await call_error(
        client, "create_workout", name="T", sport="running", steps=step, schedule_date="soon"
    )
    assert fake.calls_to("upload_workout") == []


async def test_create_strength_workout_with_exercises(client, fake):
    found = await call(client, "find_exercises", query="bench press barbell", limit=5)
    assert found["count"] >= 1
    name = found["exercises"][0]["name"]
    assert fake.calls == []  # the catalogue is built in

    steps = [
        {
            "type": "repeat",
            "iterations": 3,
            "steps": [
                {
                    "type": "interval",
                    "end_condition": "reps",
                    "end_value": 8,
                    "exercise": name.upper(),
                    "weight_kg": 60,
                    "description": "pause on the chest",
                },
                {"type": "rest", "end_condition": "time", "end_value": 120},
            ],
        }
    ]
    await call(
        client,
        "create_workout",
        name="Bench",
        sport="strength_training",
        steps=steps,
        description="Upper body",
    )
    payload = uploaded(fake)
    assert payload["sportType"]["sportTypeId"] == 5
    assert payload["description"] == "Upper body"
    press, rest = steps_of(payload)[0]["workoutSteps"]
    assert press["category"] == "BENCH_PRESS" and press["exerciseName"]
    assert press["endCondition"]["conditionTypeKey"] == "reps"
    assert press["endConditionValue"] == 8.0
    assert press["weightValue"] == 60.0
    assert press["weightUnit"] == {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
    assert press["description"] == "pause on the chest"
    assert rest["stepType"]["stepTypeKey"] == "rest" and "category" not in rest

    error = await call_error(
        client,
        "create_workout",
        name="Bench",
        sport="strength_training",
        steps=[{"type": "interval", "exercise": "bench pres"}],
    )
    assert "find_exercises" in error and "Close matches" in error
    assert len(fake.calls_to("upload_workout")) == 1


async def test_create_swim_workout_sets_pool_length(client, fake):
    steps = [{"type": "interval", "end_condition": "distance", "end_value": 400}]
    await call(
        client, "create_workout", name="Swim", sport="swimming", steps=steps, pool_length_m=25
    )
    payload = uploaded(fake)
    assert payload["sportType"]["sportTypeId"] == 4
    assert payload["poolLength"] == 25.0
    assert payload["poolLengthUnit"]["unitKey"] == "meter"


async def test_create_workout_and_schedule(client, fake):
    fake.responses["upload_workout"] = {"workoutId": 77, "workoutName": "T"}
    fake.responses["schedule_workout"] = {
        "workoutScheduleId": 900,
        "calendarDate": "2026-03-16",
        "workout": {"workoutId": 77, "workoutName": "T", "workoutSegments": [{"big": 1}]},
    }
    out = await call(
        client,
        "create_workout",
        name="T",
        sport="running",
        steps=[{"type": "interval"}],
        schedule_date="tomorrow",
    )
    assert fake.calls_to("schedule_workout") == [((77, "2026-03-16"), {})]
    assert out["created"]["workoutId"] == 77
    assert out["scheduled"] == {
        "workoutScheduleId": 900,
        "calendarDate": "2026-03-16",
        "workout": {"workoutId": 77, "workoutName": "T"},
    }


async def test_create_workout_reports_a_failed_schedule_without_failing(client, fake):
    fake.responses["upload_workout"] = {"workoutId": 77, "workoutName": "T"}
    fake.responses["schedule_workout"] = ValueError("boom")
    out = await call(
        client,
        "create_workout",
        name="T",
        sport="running",
        steps=[{"type": "interval"}],
        schedule_date="+2d",
    )
    assert out["created"]["workoutId"] == 77
    assert "scheduling it failed" in out["schedule_error"]
    assert "scheduled" not in out


# -- update --------------------------------------------------------------------


async def test_update_workout_renames_and_keeps_the_rest(client, fake):
    fake.responses["get_workout_by_id"] = STORED
    out = await call(client, "update_workout", workout_id=42, name="Tempo 25", description="")
    ((workout_id, body), _kwargs) = fake.calls_to("update_workout")[0]
    assert workout_id == 42
    assert body == {**STORED, "workoutName": "Tempo 25", "description": None}
    assert out["updated"]["workoutName"] == "Tempo 25"
    assert STORED["workoutName"] == "Tempo 20"  # the fetched payload is not mutated


async def test_update_workout_replaces_steps(client, fake):
    fake.responses["get_workout_by_id"] = STORED
    await call(client, "update_workout", workout_id=42, steps=INTERVALS)
    ((_id, body), _kwargs) = fake.calls_to("update_workout")[0]
    assert body["workoutName"] == "Tempo 20" and body["description"] == "old notes"
    (segment,) = body["workoutSegments"]
    assert segment["segmentOrder"] == 1
    assert [s["stepOrder"] for s in segment["workoutSteps"]] == [1, 2, 5]
    assert all("stepId" not in s for s in segment["workoutSteps"])
    assert body["estimatedDurationInSecs"] == 1050
    assert "estimatedDistanceInMeters" not in body


async def test_update_workout_refusals(client, fake):
    assert "nothing to change" in await call_error(client, "update_workout", workout_id=42)
    assert fake.calls == []

    fake.responses["get_workout_by_id"] = {}
    assert "no workout" in await call_error(client, "update_workout", workout_id=42, name="X")

    fake.responses["get_workout_by_id"] = {
        **STORED,
        "workoutSegments": STORED["workoutSegments"] * 2,
    }
    error = await call_error(client, "update_workout", workout_id=42, steps=INTERVALS)
    assert "multi-sport" in error
    assert fake.calls_to("update_workout") == []


# -- delete, schedule, unschedule ----------------------------------------------


async def test_delete_workout(client, fake):
    fake.responses["get_workout_by_id"] = STORED
    out = await call(client, "delete_workout", workout_id=42)
    assert fake.calls_to("delete_workout") == [((42,), {})]
    assert out["deleted"]["workoutId"] == 42 and out["deleted"]["workoutName"] == "Tempo 20"


async def test_delete_workout_that_does_not_exist(client, fake):
    assert "no workout" in await call_error(client, "delete_workout", workout_id=1)
    assert fake.calls_to("delete_workout") == []


async def test_schedule_workout(client, fake):
    fake.responses["schedule_workout"] = {"workoutScheduleId": 900, "calendarDate": "2026-03-18"}
    out = await call(client, "schedule_workout", workout_id=42, date="+3d")
    assert fake.calls_to("schedule_workout") == [((42, "2026-03-18"), {})]
    assert out == {"scheduled": {"workoutScheduleId": 900, "calendarDate": "2026-03-18"}}
    await call_error(client, "schedule_workout", workout_id=42, date="next week")
    assert len(fake.calls_to("schedule_workout")) == 1


async def test_unschedule_workout(client, fake):
    fake.responses["get_scheduled_workout_by_id"] = {
        "workoutScheduleId": 900,
        "calendarDate": "2026-03-18",
        "workout": {"workoutId": 42, "workoutName": "Tempo 20", "workoutSegments": [{}]},
    }
    out = await call(client, "unschedule_workout", schedule_id=900)
    assert fake.calls_to("unschedule_workout") == [((900,), {})]
    assert out["unscheduled"]["calendarDate"] == "2026-03-18"
    assert out["unscheduled"]["workout"] == {"workoutId": 42, "workoutName": "Tempo 20"}


async def test_find_exercises(client, fake):
    out = await call(client, "find_exercises", query="plank", limit=3)
    assert out["count"] == 3 and out["more_available"] is True
    assert all("plank" in e["name"].lower() for e in out["exercises"])
    assert (await call(client, "find_exercises", query="zzzz"))["count"] == 0


async def test_swim_steps_take_no_target(client, fake):
    step = {"type": "interval", "target": {"type": "pace", "low": "2:00", "high": "1:50"}}
    error = await call_error(client, "create_workout", name="S", sport="swimming", steps=[step])
    assert "swimming" in error and fake.calls == []


async def test_reps_must_be_whole(client, fake):
    step = {"type": "interval", "end_condition": "reps", "end_value": 8.5, "exercise": "Plank"}
    error = await call_error(
        client, "create_workout", name="S", sport="strength_training", steps=[step]
    )
    assert "whole number" in error and fake.calls == []


# -- writes whose outcome is unknown -------------------------------------------


async def test_a_write_that_times_out_is_reported_as_possibly_applied(client, fake):
    fake.responses["upload_workout"] = TimeoutError("read timed out")
    error = await call_error(
        client, "create_workout", name="T", sport="running", steps=[{"type": "interval"}]
    )
    assert "outcome of upload_workout is unknown" in error
    assert "before trying again" in error


async def test_a_read_that_times_out_is_a_plain_failure(client, fake):
    fake.responses["get_workout_by_id"] = TimeoutError("read timed out")
    error = await call_error(client, "delete_workout", workout_id=42)
    assert "unknown" not in error and "TimeoutError" in error
    assert fake.calls_to("delete_workout") == []


async def test_rate_limit_on_a_write_says_to_wait(client, fake):
    from garminconnect import GarminConnectConnectionError

    class Response:
        status_code = 429

    limited = GarminConnectConnectionError("API Error 429")
    limited.response = Response()
    fake.responses["schedule_workout"] = limited
    error = await call_error(client, "schedule_workout", workout_id=42, date="today")
    assert "rate limit" in error and "unknown" not in error


async def test_update_drops_stale_segment_estimates(client, fake):
    stored = {
        **STORED,
        "workoutSegments": [{**STORED["workoutSegments"][0], "estimatedDurationInSecs": 2400}],
    }
    fake.responses["get_workout_by_id"] = stored
    await call(client, "update_workout", workout_id=42, steps=INTERVALS)
    ((_id, body), _kwargs) = fake.calls_to("update_workout")[0]
    assert "estimatedDurationInSecs" not in body["workoutSegments"][0]
