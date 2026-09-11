"""Business rules shared across routes: the polymorphic service-type field
definitions, the order status state machine, and small pure-function helpers.
Keeping these in one place is what lets the order/payment tables stay generic
while each service type defines its own shape."""

# Each service type's expected detail fields. The frontend uses this same
# mapping (via GET /api/meta/service-types) to render the right form fields —
# no duplication between client and server.
SERVICE_TYPE_FIELDS = {
    "translation": ["source_language", "target_language", "word_count", "deadline"],
    "hotel": ["check_in", "check_out", "room_type", "guests"],
    "venue": ["event_date", "capacity", "catering"],
    "transport": ["pickup", "dropoff", "datetime", "vehicle_type"],
    "scheduling": ["appointment_time", "duration_minutes", "location"],
}

# Valid forward transitions for the shared order lifecycle.
ALLOWED_TRANSITIONS = {
    "requested": {"quoted", "confirmed", "cancelled"},
    "quoted": {"confirmed", "cancelled"},
    "confirmed": {"in_progress", "on_hold", "cancelled"},
    "in_progress": {"completed", "on_hold", "cancelled"},
    "on_hold": {"in_progress", "cancelled"},
    "completed": {"closed"},
    "closed": set(),
    "cancelled": set(),
}


def validate_attributes(service_type: str, attributes: dict) -> list[str]:
    """Return a list of missing required field names, empty if valid."""
    required = SERVICE_TYPE_FIELDS.get(service_type, [])
    return [field for field in required if field not in attributes or attributes[field] in ("", None)]


def can_transition(current_status: str, new_status: str) -> bool:
    return new_status in ALLOWED_TRANSITIONS.get(current_status, set())


def compute_payment_status(total_amount: float, payments: list[dict]) -> str:
    """payments: list of {"amount": float, "status": str} rows (status='succeeded' counted)."""
    paid_sum = sum(p["amount"] for p in payments if p["status"] == "succeeded")
    if paid_sum <= 0:
        return "unpaid"
    if paid_sum < total_amount:
        return "partially_paid"
    if total_amount > 0 and paid_sum >= total_amount:
        return "paid" if paid_sum >= 0 else "refunded"
    return "paid"
