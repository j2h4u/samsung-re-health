import hashlib
import json
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import cast

import jsonschema
import pytest

SCHEMA_PATH = Path(__file__).parent.parent.parent / "schemas" / "master-state-v1.schema.json"
FIXTURES_DIR = Path(__file__).parent / "fixtures"

CANONICAL_SCHEMA_SHA256 = "d762cf55b4b1a97490f5100a785906b6a0c2bfed4aeda30392157649c526c8b4"
CANONICAL_SYNTHETIC_SHA256 = "3381a2b1b4d4bda636c4364d0896cdba5bb2bfbf00f3b459ec559ad673dd0dca"
ROOT = Path(__file__).parents[2]
MasterState = dict[str, object]


@pytest.fixture
def master_schema() -> dict[str, object]:
    return cast(dict[str, object], json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


def test_master_state_v1_canonical_sha256_hashes():
    schema_bytes = SCHEMA_PATH.read_bytes()
    assert hashlib.sha256(schema_bytes).hexdigest() == CANONICAL_SCHEMA_SHA256

    synthetic_bytes = (FIXTURES_DIR / "master-state-v1.synthetic.json").read_bytes()
    assert hashlib.sha256(synthetic_bytes).hexdigest() == CANONICAL_SYNTHETIC_SHA256


def test_shared_contracts_are_forced_to_lf_on_every_checkout():
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "schemas/master-state-v1.schema.json text eol=lf" in attributes
    assert ".skills/samsung-account-auth/SKILL.md text eol=lf" in attributes


def test_master_state_v1_valid_fixture_conforms(master_schema: dict[str, object]):
    fixture = cast(
        MasterState,
        json.loads((FIXTURES_DIR / "master-state-v1.synthetic.json").read_text(encoding="utf-8")),
    )
    jsonschema.validate(instance=fixture, schema=master_schema)


def test_master_state_v1_future_version_rejected(master_schema: dict[str, object]):
    fixture = cast(
        MasterState,
        json.loads(
            (FIXTURES_DIR / "master-state-v1.invalid-future-version.json").read_text(
                encoding="utf-8"
            )
        ),
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=fixture, schema=master_schema)


def test_master_state_v1_invalid_authority_rejected(master_schema: dict[str, object]):
    fixture = cast(
        MasterState,
        json.loads(
            (FIXTURES_DIR / "master-state-v1.invalid-authority.json").read_text(encoding="utf-8")
        ),
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=fixture, schema=master_schema)


TAMPER_OPERATIONS: tuple[Callable[[MasterState], object], ...] = (
    lambda d: d.pop("schema"),
    lambda d: d.pop("generation"),
    lambda d: cast(MutableMapping[str, object], d["account"]).pop("login_id"),
    lambda d: cast(MutableMapping[str, object], d["installation"]).pop("physical_address"),
    lambda d: cast(MutableMapping[str, object], d["identity"]).pop("userauth_token"),
    lambda d: d.update({"extra_key": "forbidden"}),
)


@pytest.mark.parametrize("tamper_fn", TAMPER_OPERATIONS)
def test_master_state_v1_tampered_fixtures_rejected(
    master_schema: dict[str, object], tamper_fn: Callable[[MasterState], object]
):
    fixture = cast(
        MasterState,
        json.loads((FIXTURES_DIR / "master-state-v1.synthetic.json").read_text(encoding="utf-8")),
    )
    tamper_fn(fixture)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=fixture, schema=master_schema)
