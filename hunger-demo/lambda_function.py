import base64
import json
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import boto3

TABLE_NAME = os.environ.get("TABLE_NAME", "HungerDemo")
BASE_MEALS_COUNT = 1420

_table = None


class DecimalEncoder(json.JSONEncoder):
    """Safely serialize DynamoDB Decimal objects for JSON responses."""

    def default(self, obj):
        if isinstance(obj, Decimal):
            if obj % 1 == 0:
                return int(obj)
            return float(obj)
        return super().default(obj)


def _get_table():
    """Lazily initialize and cache the DynamoDB table resource across warm invocations."""
    global _table
    if _table is None:
        dynamodb = boto3.resource("dynamodb")
        _table = dynamodb.Table(TABLE_NAME)
    return _table


def _response(status_code, payload=None):
    """Build a Lambda Function URL JSON response without CORS headers."""
    body = "" if payload is None else json.dumps(payload, cls=DecimalEncoder)
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
        },
        "body": body,
    }


def _parse_body(event):
    """Decode and parse the JSON body from a Lambda Function URL event."""
    raw_body = event.get("body")
    if raw_body is None or raw_body == "":
        return {}
    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode("utf-8")
    if isinstance(raw_body, dict):
        return raw_body
    parsed = json.loads(raw_body)
    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object.")
    return parsed


def _utc_iso_now():
    """Return a lexicographically sortable UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _scan_all_items(table):
    """Scan the entire DynamoDB table with pagination support."""
    items = []
    scan_kwargs = {}
    while True:
        response = table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return items


def _handle_get_stats():
    """Return aggregated meal impact, latest 8 donations, and all surplus listings."""
    items = _scan_all_items(_get_table())

    donations = [item for item in items if item.get("pk") == "DONATION"]
    surplus_listings = [item for item in items if item.get("pk") == "SURPLUS"]

    donations.sort(key=lambda item: str(item.get("sk", "")), reverse=True)
    surplus_listings.sort(key=lambda item: str(item.get("sk", "")), reverse=True)

    donated_meals = sum((int(item.get("meals") or 0) for item in donations), 0)
    total_meals = BASE_MEALS_COUNT + donated_meals

    return _response(
        200,
        {
            "total_meals": total_meals,
            "recent_donations": donations[:8],
            "surplus_listings": surplus_listings,
        },
    )


def _handle_post_donate(body):
    """Validate and persist a new donation item in DynamoDB."""
    raw_amount = body.get("amount")
    if raw_amount is None or isinstance(raw_amount, bool):
        return _response(400, {"error": "A valid positive donation amount is required."})

    try:
        amount_dec = Decimal(str(raw_amount).strip())
    except (InvalidOperation, ValueError):
        return _response(400, {"error": "Donation amount must be a valid number."})

    if not amount_dec.is_finite() or amount_dec <= 0:
        return _response(400, {"error": "Donation amount must be greater than zero."})

    amount_value = (
        Decimal(int(amount_dec))
        if amount_dec % 1 == 0
        else amount_dec.quantize(Decimal("0.01"))
    )
    if amount_value <= 0:
        return _response(400, {"error": "Donation amount must be at least ₹0.01."})
    meals = max(1, int((amount_value / Decimal("25")).to_integral_value()))

    donor = str(body.get("donor") or "").strip()[:100] or "Anonymous Supporter"
    region = str(body.get("region") or "").strip()[:100] or "Mysuru Community Kitchens"

    item = {
        "pk": "DONATION",
        "sk": _utc_iso_now(),
        "id": str(uuid.uuid4()),
        "donor": donor,
        "amount": amount_value,
        "meals": meals,
        "region": region,
    }

    _get_table().put_item(Item=item)
    return _response(201, item)


def _handle_post_surplus(body):
    """Validate and persist a new surplus food rescue listing in DynamoDB."""
    org = str(body.get("org") or "").strip()[:120]
    food = str(body.get("food") or "").strip()[:280]
    location = str(body.get("location") or "").strip()[:120]

    if not org or not food or not location:
        return _response(
            400,
            {"error": "Organization name, food description, and location are required."},
        )

    raw_servings = body.get("servings")
    if raw_servings is None or isinstance(raw_servings, bool):
        return _response(400, {"error": "Estimated servings must be a positive integer."})

    try:
        servings_dec = Decimal(str(raw_servings).strip())
        if not servings_dec.is_finite() or servings_dec <= 0 or servings_dec % 1 != 0:
            raise ValueError("Servings must be a positive whole number.")
        servings = int(servings_dec)
    except (InvalidOperation, ValueError):
        return _response(400, {"error": "Estimated servings must be a positive whole number."})

    item = {
        "pk": "SURPLUS",
        "sk": _utc_iso_now(),
        "id": str(uuid.uuid4()),
        "org": org,
        "food": food,
        "servings": servings,
        "location": location,
        "status": "Available",
    }

    _get_table().put_item(Item=item)
    return _response(201, item)


def lambda_handler(event, context):
    """AWS Lambda Function URL entrypoint for Seva."""
    http_info = event.get("requestContext", {}).get("http", {})
    method = str(http_info.get("method") or event.get("httpMethod") or "GET").upper()
    raw_path = event.get("rawPath") or event.get("path") or "/"
    path = raw_path.rstrip("/") or "/"

    try:
        if method == "GET" and path == "/stats":
            return _handle_get_stats()

        if method == "POST" and path == "/donate":
            body = _parse_body(event)
            return _handle_post_donate(body)

        if method == "POST" and path == "/surplus":
            body = _parse_body(event)
            return _handle_post_surplus(body)

        return _response(
            404,
            {
                "error": "Route not found",
                "method": method,
                "path": path,
            },
        )
    except (json.JSONDecodeError, ValueError) as exc:
        return _response(400, {"error": f"Invalid request payload: {exc}"})
    except Exception as exc:
        print(f"Unhandled error processing {method} {path}: {exc}")
        return _response(500, {"error": "Internal server error"})
