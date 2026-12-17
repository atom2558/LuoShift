"""Validate shared examples with python3 and jsonschema >= 4.18."""
from copy import deepcopy
from itertools import product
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


def check_recovery_combinations(rows):
    expected = set(product((False, True), repeat=3))
    seen = {}
    duplicates = []
    for index, row in enumerate(rows):
        triple = (row["automatic"], row["original"], row["current"])
        if triple in seen:
            duplicates.append((triple, seen[triple], index))
        else:
            seen[triple] = index
    missing = sorted(expected - seen.keys())
    problems = []
    if duplicates:
        details = ", ".join(
            f"(automatic={t[0]}, original={t[1]}, current={t[2]}) at rows {first} and {dup}"
            for t, first, dup in duplicates
        )
        problems.append(f"duplicate input triples: {details}")
    if missing:
        details = ", ".join(
            f"(automatic={t[0]}, original={t[1]}, current={t[2]})" for t in missing
        )
        problems.append(f"missing input triples: {details}")
    if problems:
        raise ValueError(
            "recovery.json must contain each (automatic, original, current) triple once; "
            + "; ".join(problems)
        )


def main():
    cases = validator("decisions")
    for name in ("probes", "recovery"):
        rows = read(f"fixtures/{name}.json")
        cases.validate(rows)
        if name == "recovery":
            check_recovery_combinations(rows)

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


if __name__ == "__main__":
    main()
