import json

from flask import current_app
from pywebpush import WebPushException, webpush

from app import db
from app.models import PushSubscription


def webpush_is_configured():
    return bool(
        current_app.config.get("WEBPUSH_VAPID_PUBLIC_KEY")
        and current_app.config.get("WEBPUSH_VAPID_PRIVATE_KEY")
        and current_app.config.get("WEBPUSH_VAPID_SUBJECT")
    )


def save_push_subscription(subscription_data, user_agent=None):
    endpoint = (subscription_data or {}).get("endpoint")
    keys = (subscription_data or {}).get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if not endpoint or not p256dh or not auth:
        raise ValueError("Invalid Web Push subscription")

    subscription = PushSubscription.query.filter_by(endpoint=endpoint).first()

    if not subscription:
        subscription = PushSubscription(endpoint=endpoint)
        db.session.add(subscription)

    subscription.p256dh = p256dh
    subscription.auth = auth
    subscription.user_agent = user_agent
    db.session.commit()

    return subscription


def delete_push_subscription(endpoint):
    if not endpoint:
        return False

    subscription = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if not subscription:
        return False

    db.session.delete(subscription)
    db.session.commit()
    return True


def send_advisor_message_notification(conversation, message, customer_name):
    if not webpush_is_configured():
        current_app.logger.debug(
            "Web Push is not configured; skipping advisor notification"
        )
        return

    subscriptions = PushSubscription.query.all()
    if not subscriptions:
        return

    content = (message.content or "").strip()
    placeholders = {
        "[Image]": "📷 Imagen",
        "[Document]": "📎 Documento",
        "[Audio]": "🎵 Audio",
        "[Video]": "🎥 Video",
        "[Sticker]": "Sticker",
    }
    content = placeholders.get(content, content)

    if message.message_type == "image" and not content:
        content = "📷 Imagen"
    elif message.message_type == "document" and not content:
        content = "📎 Documento"
    elif message.message_type == "audio" and not content:
        content = "🎵 Audio"
    elif message.message_type == "video" and not content:
        content = "🎥 Video"
    elif message.message_type == "sticker" and not content:
        content = "Sticker"

    management_url = current_app.config.get(
        "CHATBOT_MANAGEMENT_URL",
        "https://gestion.cervecerialibre.com/chatbot/gestion/",
    ).rstrip("/")
    conversation_url = f"{management_url}/conversation/{conversation.id}"

    payload = json.dumps({
        "title": f"Nuevo mensaje · {customer_name}",
        "body": content[:180] or "Nuevo mensaje de WhatsApp",
        "url": conversation_url,
        "conversation_id": conversation.id,
        "message_id": message.id,
        "tag": f"conversation-{conversation.id}",
    }, ensure_ascii=False)

    expired = []

    for subscription in subscriptions:
        subscription_info = {
            "endpoint": subscription.endpoint,
            "keys": {
                "p256dh": subscription.p256dh,
                "auth": subscription.auth,
            },
        }

        try:
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=current_app.config["WEBPUSH_VAPID_PRIVATE_KEY"],
                vapid_claims={
                    "sub": current_app.config["WEBPUSH_VAPID_SUBJECT"],
                },
                ttl=300,
            )
        except WebPushException as exc:
            status_code = (
                getattr(exc, "status_code", None)
                or getattr(getattr(exc, "response", None), "status_code", None)
            )
            if status_code in (404, 410):
                expired.append(subscription)
            else:
                current_app.logger.warning(
                    "Unable to send Web Push notification to subscription %s: %s",
                    subscription.id,
                    exc,
                )

    if expired:
        for subscription in expired:
            db.session.delete(subscription)
        db.session.commit()
