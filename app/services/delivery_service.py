from datetime import datetime

from flask import current_app

from app import db
from app.models import Conversation, Message, Customer
from app.services.push_service import send_advisor_message_notification


def delivery_status(message):
    return (message.raw_payload or {}).get("delivery_status") or {}


def record_status(event):
    wamid = event.get("id")
    state = event.get("status")
    if not wamid or state not in {"sent", "delivered", "read", "failed"}:
        return
    message = Message.query.filter_by(
        whatsapp_message_id=wamid, direction="outbound"
    ).with_for_update().first()
    if not message:
        # A callback can arrive before the outbound ID has been committed.
        # Never attribute an unknown ID to an arbitrary outgoing message.
        current_app.logger.warning("Unmatched WhatsApp status: %s %s", wamid, state)
        return
    previous = delivery_status(message)
    if previous.get("status") == state and previous.get("errors", []) == event.get("errors", []):
        return
    ranks = {"sent": 1, "delivered": 2, "read": 3}
    old = previous.get("status")
    if old in ("delivered", "read") and (state == "failed" or ranks.get(state, 0) < ranks[old]):
        return
    if old == "failed" and state == "sent":
        return
    raw = dict(message.raw_payload or {})
    raw["delivery_status"] = {
        "status": state,
        "timestamp": event.get("timestamp"),
        "errors": event.get("errors") or [],
    }
    message.raw_payload = raw
    conversation = db.session.get(Conversation, message.conversation_id)
    blocked = state == "failed" and any(
        str(error.get("code")) == "130497" for error in event.get("errors") or []
    )
    alert = None
    if blocked and conversation and conversation.current_state != "CLOSED":
        context = dict(conversation.context or {})
        if not context.get("delivery_blocked"):
            context["delivery_blocked"] = True
            conversation.context = context
            conversation.human_handoff = True
            conversation.current_state = "HUMAN_HANDOFF"
            conversation.updated_at = datetime.utcnow()
            alert = Message(
                conversation_id=conversation.id,
                direction="system",
                message_type="text",
                content="Error 130497: Meta restringe la mensajería a este país. "
                        "El cliente quedó sin respuesta. Revisar los datos de contacto "
                        "y utilizar un canal alternativo permitido.",
                raw_payload={"source": "delivery_status"},
            )
            db.session.add(alert)
    db.session.commit()
    if alert:
        try:
            customer = db.session.get(Customer, conversation.customer_id) if conversation.customer_id else None
            name = (conversation.context or {}).get("profile_name") or (customer.name if customer else None) or "Cliente WhatsApp"
            send_advisor_message_notification(conversation, alert, name)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Unable to notify advisor of delivery restriction")


def attach_response(message, response):
    messages = response.get("messages", []) if isinstance(response, dict) else []
    if message and messages and messages[0].get("id"):
        message.whatsapp_message_id = messages[0]["id"]
        db.session.commit()
