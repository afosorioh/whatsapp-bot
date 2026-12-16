from datetime import datetime

from flask import current_app

from app import db
from app.models import Conversation, Customer, Message
from app.services.push_service import send_advisor_message_notification


STATUS_RANK = {"pending": 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}


def record_delivery_status(event, message=None):
    status = event.get("status")
    if status not in STATUS_RANK or status == "pending":
        return
    if message is None:
        wamid = event.get("id")
        if not wamid:
            return
        message = Message.query.filter_by(
            whatsapp_message_id=wamid, direction="outbound"
        ).with_for_update().first()
    if not message:
        return

    payload = dict(message.raw_payload or {})
    previous = payload.get("delivery") or {}
    if STATUS_RANK.get(previous.get("status"), 0) >= STATUS_RANK[status]:
        return
    errors = event.get("errors") or []
    error = errors[0] if errors else {}
    code = str(error.get("code") or "")
    payload["delivery"] = {
        "status": status,
        "code": code,
        "description": error.get("message") or error.get("title") or "",
    }
    message.raw_payload = payload
    conversation = db.session.get(Conversation, message.conversation_id)
    alert = None
    if status == "failed" and code == "130497" and conversation:
        context = dict(conversation.context or {})
        recipient = str(event.get("recipient_id") or conversation.whatsapp_number or "").strip()
        digits = recipient.lstrip("+")
        if digits.isascii() and digits.isdigit() and 8 <= len(digits) <= 15:
            context.setdefault("customer_phone", digits)
        already_blocked = bool(context.get("delivery_block"))
        # A late receipt must not reopen a conversation explicitly closed by an advisor.
        if conversation.current_state != "CLOSED":
            context["delivery_block"] = code
            conversation.context = context
            conversation.human_handoff = True
            conversation.current_state = "HUMAN_HANDOFF"
            conversation.updated_at = datetime.utcnow()
            if not already_blocked:
                alert = Message(
                    conversation_id=conversation.id,
                    direction="inbound",
                    message_type="system",
                    content="Meta 130497: respuesta bloqueada por país. Revisar los datos de contacto del cliente y atender por un canal permitido.",
                    raw_payload={"source": "delivery_alert", "code": code},
                )
                db.session.add(alert)
    db.session.commit()
    if alert is not None:
        try:
            customer = db.session.get(Customer, conversation.customer_id) if conversation.customer_id else None
            name = (conversation.context or {}).get("profile_name") or (customer.name if customer else None) or "Cliente"
            send_advisor_message_notification(conversation, alert, name)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Unable to send delivery failure notification")
