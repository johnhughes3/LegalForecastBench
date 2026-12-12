"""Conditional cap updates for one-use provider budget amendments."""

from collections.abc import Mapping


def cap_update(
    *,
    table: str,
    ledger: Mapping[str, Mapping[str, str]],
    new_cap: int,
    owner: str,
    reference: str,
    transfer: bool,
) -> dict[str, object]:
    """Bind the update to the verified ledger and its original spend policy."""
    fields = (
        "schema_version",
        "authority_identity_sha256",
        "cycle_id",
        "provider",
        "account_sha256",
        "reservation_ledger_sha256",
        "cap_microusd",
        "max_billable_attempts",
        "failure_threshold",
        "failure_window_seconds",
    )
    conditions = [f"{field} = :{field}" for field in fields]
    conditions.extend(
        (
            "attribute_not_exists(cap_amendment_reference)",
            "attribute_not_exists(cap_amendment_owner_reference)",
        )
    )
    values = {f":{field}": ledger[field] for field in fields}
    values.update(
        {
            ":new_cap": {"N": str(new_cap)},
            ":owner": {"S": owner},
            ":amendment": {"S": reference},
        }
    )
    if transfer:
        values[":zero"] = {"N": "0"}
        conditions.append("authority_poisoned = :zero")
        if new_cap < int(ledger["cap_microusd"]["N"]):
            conditions.extend(
                (
                    "reserved_attempt_count = :zero",
                    "ambiguous_attempt_count = :zero",
                    "committed_microusd <= :new_cap",
                )
            )
    return {
        "Update": {
            "TableName": table,
            "Key": {field: ledger[field] for field in ("authority_key", "record_key")},
            "UpdateExpression": (
                "SET cap_microusd = :new_cap, cap_amendment_reference = :amendment, "
                "cap_amendment_owner_reference = :owner"
            ),
            "ConditionExpression": " AND ".join(conditions),
            "ExpressionAttributeValues": values,
        }
    }
