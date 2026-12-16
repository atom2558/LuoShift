"""Validate shared examples with python3 and jsonschema >= 4.18."""
from copy import deepcopy
import json
from pathlib import Path
from jsonschema import Draft202012Validator

shared = Path(__file__).resolve().parents[1] / "shared"


def read(relative):
    return json.loads((shared / relative).read_text(encoding="utf-8"))


def validator(name):
    schema = read(f"schemas/{name}.schema.json")
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


if __name__ == "__main__":
    cases = validator("decisions")
    for name in ("probes", "recovery"):
        cases.validate(read(f"fixtures/{name}.json"))
    profile = validator("profile")
    office = read("fixtures/profile.json")
    profile.validate(office)
    for change in ({"control": "observed", "action": "on"},
                   {"control": "observed", "action": "off"},
                   {"control": "managed", "action": "keep", "password": "invalid"}):
        invalid = deepcopy(office)
        invalid["vpns"]["external"] = change
        if profile.is_valid(invalid):
            raise ValueError("Unsafe profile was accepted")
    print("Shared profiles, probes and recovery examples passed")
