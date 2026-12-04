import hmac
import secrets
from datetime import datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
    Response,
)
from sqlalchemy import or_

from app import db
from app.models import Conversation, Customer, Message, Payment
from app.services.whatsapp_service import (
    download_whatsapp_media,
    send_whatsapp_contact,
    send_whatsapp_media_file,
    send_whatsapp_message,
)
from app.services.wompi_service import create_payment_link
from app.services.push_service import (
    delete_push_subscription,
    save_push_subscription,
    webpush_is_configured,
)
from app.routes.wompi import (
    FINAL_PAYMENT_STATUSES,
    make_payment_result_token,
    refresh_payment_transaction,
)


management_bp = Blueprint(
    "management",
    __name__,
    url_prefix="/chatbot/gestion",
    template_folder="../templates",
)


def _management_timezone():
    timezone_name = current_app.config.get("TIMEZONE", "America/Bogota")

    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        current_app.logger.warning(
            "Invalid TIMEZONE %s; falling back to America/Bogota",
            timezone_name,
        )
        return ZoneInfo("America/Bogota")


def _local_datetime(value):
    """
    Datetimes in the current schema are stored as naive UTC values.
    Attach UTC explicitly and convert only when presenting them.
    """
    if not value:
        return None

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(_management_timezone())


def _local_isoformat(value):
    local_value = _local_datetime(value)
    return local_value.isoformat() if local_value else None


def _format_local_datetime(value, fmt="%Y-%m-%d %H:%M:%S"):
    local_value = _local_datetime(value)
    return local_value.strftime(fmt) if local_value else ""


def _admin_token_is_configured():
    return bool(current_app.config.get("CHATBOT_ADMIN_TOKEN"))


def _is_authenticated():
    return session.get("chatbot_management_authenticated") is True


def _csrf_token():
    token = session.get("chatbot_management_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["chatbot_management_csrf"] = token
    return token


def _valid_csrf():
    expected = session.get("chatbot_management_csrf")
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def management_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _admin_token_is_configured():
            abort(503, description="CHATBOT_ADMIN_TOKEN is not configured")

        if not _is_authenticated():
            return redirect(url_for("management.login"))

        return view(*args, **kwargs)

    return wrapped


MOBILE_USER_AGENT_MARKERS = (
    "android",
    "iphone",
    "ipad",
    "ipod",
    "mobile",
    "windows phone",
)

ALLOWED_IMAGE_MIME_TYPES = {
    "image/jpeg",
    "image/png",
}

ALLOWED_DOCUMENT_MIME_TYPES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "text/plain",
    "text/csv",
}

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
ALLOWED_DOCUMENT_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".txt", ".csv",
}


def _attachment_message_type(file_storage):
    mime_type = (file_storage.mimetype or "").lower()
    filename = (file_storage.filename or "").lower()
    suffix = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""

    if mime_type in ALLOWED_IMAGE_MIME_TYPES or suffix in ALLOWED_IMAGE_EXTENSIONS:
        return "image"

    if (
        mime_type in ALLOWED_DOCUMENT_MIME_TYPES
        or suffix in ALLOWED_DOCUMENT_EXTENSIONS
    ):
        return "document"

    return None


def _is_mobile_request():
    user_agent = (request.headers.get("User-Agent") or "").lower()
    return any(marker in user_agent for marker in MOBILE_USER_AGENT_MARKERS)


def _extract_whatsapp_message_id(response):
    response_messages = (
        response.get("messages", [])
        if isinstance(response, dict)
        else []
    )
    if response_messages:
        return response_messages[0].get("id")
    return None


def _conversation_customer(conversation):
    if not conversation.customer_id:
        return None
    return db.session.get(Customer, conversation.customer_id)


def _display_name(conversation):
    context = dict(conversation.context or {})
    customer = _conversation_customer(conversation)

    return (
        context.get("profile_name")
        or context.get("customer_name")
        or (customer.name if customer else None)
        or "WhatsApp customer"
    )


def _display_contact(conversation):
    context = dict(conversation.context or {})
    customer = _conversation_customer(conversation)

    phone = context.get("customer_phone") or (customer.phone if customer else None)
    username = context.get("customer_username")

    if phone:
        phone = str(phone).strip()
        if not phone.startswith("+"):
            phone = "+" + phone
        return phone

    if username:
        username = str(username).strip()
        if not username.startswith("@"):
            username = "@" + username
        return username

    return conversation.whatsapp_number


MEDIA_MESSAGE_TYPES = {"image", "document", "audio", "video", "sticker"}


def _message_media_metadata(message):
    message_type = message.message_type or "text"

    if message_type not in MEDIA_MESSAGE_TYPES:
        return None

    payload = message.raw_payload or {}
    media = payload.get(message_type, {}) or {}
    media_id = media.get("id")

    if not media_id:
        return None

    filename = media.get("filename")

    if not filename:
        filename = {
            "image": f"image-{message.id}",
            "document": f"document-{message.id}",
            "audio": f"audio-{message.id}",
            "video": f"video-{message.id}",
            "sticker": f"sticker-{message.id}",
        }.get(message_type, f"media-{message.id}")

    return {
        "id": str(media_id),
        "mime_type": media.get("mime_type"),
        "filename": filename,
        "caption": media.get("caption"),
        "url": url_for(
            "management.message_media",
            message_id=message.id,
        ),
    }


def _serialize_message(message):
    return {
        "id": message.id,
        "direction": message.direction,
        "content": message.content or "",
        "message_type": message.message_type or "text",
        "media": _message_media_metadata(message),
        "created_at": _local_isoformat(message.created_at),
    }


def _conversation_identifiers(conversation):
    context = dict(conversation.context or {})
    customer = _conversation_customer(conversation)

    identifiers = {
        str(value).strip()
        for value in (
            conversation.whatsapp_number,
            context.get("customer_phone"),
            customer.whatsapp_number if customer else None,
            customer.phone if customer else None,
        )
        if value
    }

    phone_identifiers = {
        value.lstrip("+")
        for value in identifiers
        if not value.startswith("CO.")
    }

    return identifiers, phone_identifiers


def _conversation_payments(conversation_id):
    payments = (
        Payment.query
        .filter_by(provider="wompi")
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .limit(200)
        .all()
    )

    return [
        payment
        for payment in payments
        if str((payment.raw_payload or {}).get("conversation_id"))
        == str(conversation_id)
    ]


def _serialize_payment(payment):
    raw_payload = dict(payment.raw_payload or {})
    transaction = raw_payload.get("transaction") or {}

    return {
        "id": payment.id,
        "reference": payment.reference,
        "amount": int(payment.amount or 0),
        "currency": payment.currency or "COP",
        "status": payment.status or "PENDING",
        "payment_url": payment.payment_url,
        "payment_link_id": (
            raw_payload.get("wompi_payment_link_id")
            or (
                (raw_payload.get("response") or {}).get("data") or {}
            ).get("id")
        ),
        "transaction_id": transaction.get("id"),
        "payment_method_type": transaction.get("payment_method_type"),
        "created_at": _local_isoformat(payment.created_at),
        "updated_at": _local_isoformat(payment.updated_at),
    }


def _previous_advisor_conversations(conversation):
    identifiers, phone_identifiers = _conversation_identifiers(conversation)

    relation_filters = []

    if conversation.customer_id:
        relation_filters.append(
            Conversation.customer_id == conversation.customer_id
        )

    if identifiers:
        relation_filters.append(
            Conversation.whatsapp_number.in_(identifiers)
        )
        relation_filters.append(
            Customer.whatsapp_number.in_(identifiers)
        )

    if phone_identifiers:
        relation_filters.append(
            Customer.phone.in_(phone_identifiers)
        )

    if not relation_filters:
        return []

    return (
        Conversation.query
        .outerjoin(Customer, Customer.id == Conversation.customer_id)
        .filter(
            Conversation.id != conversation.id,
            Conversation.current_state == "CLOSED",
            or_(*relation_filters),
        )
        .order_by(
            Conversation.updated_at.desc(),
            Conversation.id.desc(),
        )
        .all()
    )


def _history_item(conversation):
    first_message = (
        Message.query
        .filter_by(conversation_id=conversation.id)
        .order_by(Message.created_at.asc(), Message.id.asc())
        .first()
    )
    last_message = (
        Message.query
        .filter_by(conversation_id=conversation.id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )

    return {
        "conversation": conversation,
        "name": _display_name(conversation),
        "contact": _display_contact(conversation),
        "first_message": first_message,
        "last_message": last_message,
    }


@management_bp.context_processor
def inject_management_context():
    return {
        "management_csrf_token": _csrf_token,
        "management_local_datetime": _format_local_datetime,
        "webpush_enabled": webpush_is_configured(),
        "webpush_vapid_public_key": current_app.config.get(
            "WEBPUSH_VAPID_PUBLIC_KEY"
        ),
    }


@management_bp.route("/service-worker.js")
def service_worker():
    script = r"""
self.addEventListener('push', function (event) {
    let data = {};

    try {
        data = event.data ? event.data.json() : {};
    } catch (error) {
        data = {
            title: 'Nuevo mensaje de WhatsApp',
            body: event.data ? event.data.text() : 'Tienes un nuevo mensaje.'
        };
    }

    const title = data.title || 'Nuevo mensaje de WhatsApp';
    const options = {
        body: data.body || 'Tienes un nuevo mensaje.',
        tag: data.tag || 'whatsapp-advisor-message',
        renotify: true,
        data: {
            url: data.url || '/chatbot/gestion/'
        }
    };

    event.waitUntil(
        self.registration.showNotification(title, options)
    );
});

self.addEventListener('notificationclick', function (event) {
    event.notification.close();

    const targetUrl = (
        event.notification.data &&
        event.notification.data.url
    ) || '/chatbot/gestion/';

    event.waitUntil(
        clients.matchAll({
            type: 'window',
            includeUncontrolled: true
        }).then(function (windowClients) {
            for (const client of windowClients) {
                if ('focus' in client) {
                    client.navigate(targetUrl);
                    return client.focus();
                }
            }

            if (clients.openWindow) {
                return clients.openWindow(targetUrl);
            }

            return null;
        })
    );
});
"""

    response = Response(
        script,
        mimetype="application/javascript",
    )
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/chatbot/gestion/"
    return response


@management_bp.route("/push/subscribe", methods=["POST"])
@management_required
def push_subscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    if not webpush_is_configured():
        return jsonify({
            "ok": False,
            "error": "Web Push is not configured on the server",
        }), 503

    data = request.get_json(silent=True) or {}
    subscription = data.get("subscription") or {}

    try:
        saved = save_push_subscription(
            subscription,
            user_agent=request.headers.get("User-Agent"),
        )
    except ValueError as exc:
        return jsonify({
            "ok": False,
            "error": str(exc),
        }), 400

    return jsonify({
        "ok": True,
        "subscription_id": saved.id,
    })


@management_bp.route("/push/unsubscribe", methods=["POST"])
@management_required
def push_unsubscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    delete_push_subscription(endpoint)

    return jsonify({"ok": True})


@management_bp.route("/login", methods=["GET", "POST"])
def login():
    if not _admin_token_is_configured():
        return render_template(
            "management/login.html",
            configuration_error=True,
        ), 503

    if _is_authenticated():
        return redirect(url_for("management.inbox"))

    error = None

    if request.method == "POST":
        supplied = request.form.get("token", "")
        expected = current_app.config.get("CHATBOT_ADMIN_TOKEN", "")

        if hmac.compare_digest(str(supplied), str(expected)):
            session.clear()
            session.permanent = True
            session["chatbot_management_authenticated"] = True
            session["chatbot_management_csrf"] = secrets.token_urlsafe(32)
            return redirect(url_for("management.inbox"))

        error = "Invalid access token."

    return render_template(
        "management/login.html",
        error=error,
        configuration_error=False,
    )


@management_bp.route("/service-worker.js")
def service_worker():
    script = r"""
self.addEventListener('push', function (event) {
    let payload = {};

    try {
        payload = event.data ? event.data.json() : {};
    } catch (error) {
        payload = {
            title: 'Cervecería Libre',
            body: event.data ? event.data.text() : 'Nuevo mensaje de WhatsApp'
        };
    }

    const title = payload.title || 'Cervecería Libre · WhatsApp';
    const options = {
        body: payload.body || 'Nuevo mensaje de WhatsApp',
        tag: payload.tag || 'whatsapp-advisor-message',
        data: {
            url: payload.url || '/chatbot/gestion/'
        }
    };

    event.waitUntil(
        self.registration.showNotification(title, options)
    );
});

self.addEventListener('notificationclick', function (event) {
    event.notification.close();

    const targetUrl = (
        event.notification.data
        && event.notification.data.url
    ) || '/chatbot/gestion/';

    event.waitUntil(
        clients.matchAll({
            type: 'window',
            includeUncontrolled: true
        }).then(function (clientList) {
            for (const client of clientList) {
                if ('focus' in client) {
                    client.navigate(targetUrl);
                    return client.focus();
                }
            }

            if (clients.openWindow) {
                return clients.openWindow(targetUrl);
            }
        })
    );
});
"""

    response = Response(script, mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/chatbot/gestion/"
    return response


@management_bp.route("/push/config")
@management_required
def push_config():
    return jsonify({
        "enabled": webpush_is_configured(),
        "public_key": (
            current_app.config.get("WEBPUSH_VAPID_PUBLIC_KEY")
            if webpush_is_configured()
            else None
        ),
        "service_worker_url": url_for("management.service_worker"),
    })


@management_bp.route("/push/subscribe", methods=["POST"])
@management_required
def push_subscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    if not webpush_is_configured():
        abort(503, description="Web Push is not configured")

    subscription_data = request.get_json(silent=True) or {}

    try:
        subscription = save_push_subscription(
            subscription_data,
            user_agent=request.headers.get("User-Agent"),
        )
    except ValueError as exc:
        abort(400, description=str(exc))

    return jsonify({
        "status": "subscribed",
        "subscription_id": subscription.id,
    })


@management_bp.route("/push/unsubscribe", methods=["POST"])
@management_required
def push_unsubscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")

    if not endpoint:
        abort(400, description="Push endpoint is required")

    delete_push_subscription(endpoint)

    return jsonify({"status": "unsubscribed"})


@management_bp.route("/push-sw.js")
def push_service_worker():
    script = r"""
self.addEventListener('push', function (event) {
    let data = {};
    try { data = event.data ? event.data.json() : {}; } catch (error) {}
    const title = data.title || 'Cervecería Libre · WhatsApp';
    const options = {
        body: data.body || 'Nuevo mensaje de WhatsApp',
        tag: data.tag || 'whatsapp-advisor-message',
        renotify: true,
        data: {url: data.url || '/chatbot/gestion/'}
    };
    event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', function (event) {
    event.notification.close();
    const targetUrl = (event.notification.data && event.notification.data.url) || '/chatbot/gestion/';
    event.waitUntil(
        clients.matchAll({type: 'window', includeUncontrolled: true}).then(function (windowClients) {
            for (const client of windowClients) {
                if (client.url.startsWith(self.location.origin) && "focus" in client) {
                    if ("navigate" in client) { client.navigate(targetUrl); }
                    return client.focus();
                }
            }
            if (clients.openWindow) return clients.openWindow(targetUrl);
        })
    );
});
"""
    return Response(
        script,
        mimetype="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@management_bp.route("/push/subscribe", methods=["POST"])
@management_required
def push_subscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    payload = request.get_json(silent=True) or {}
    subscription = payload.get("subscription") or payload

    try:
        saved = save_push_subscription(
            subscription,
            user_agent=request.headers.get("User-Agent"),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify({"ok": True, "subscription_id": saved.id})


@management_bp.route("/push/unsubscribe", methods=["POST"])
@management_required
def push_unsubscribe():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    payload = request.get_json(silent=True) or {}
    endpoint = payload.get("endpoint")
    deleted = delete_push_subscription(endpoint)
    return jsonify({"ok": True, "deleted": deleted})


@management_bp.route("/logout", methods=["POST"])
@management_required
def logout():
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    session.clear()
    return redirect(url_for("management.login"))


@management_bp.route("/")
@management_required
def inbox():
    conversations = (
        Conversation.query
        .filter(
            Conversation.human_handoff.is_(True),
            Conversation.current_state != "CLOSED",
        )
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .all()
    )

    items = []

    for conversation in conversations:
        last_message = (
            Message.query
            .filter_by(conversation_id=conversation.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .first()
        )

        items.append({
            "conversation": conversation,
            "name": _display_name(conversation),
            "contact": _display_contact(conversation),
            "last_message": last_message,
        })

    return render_template(
        "management/inbox.html",
        items=items,
    )


@management_bp.route("/conversation/<int:conversation_id>")
@management_required
def conversation_detail(conversation_id):
    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    messages = (
        Message.query
        .filter_by(conversation_id=conversation.id)
        .order_by(Message.created_at.asc(), Message.id.asc())
        .all()
    )

    history_items = [
        _history_item(item)
        for item in _previous_advisor_conversations(conversation)
    ]

    return render_template(
        "management/conversation.html",
        conversation=conversation,
        customer_name=_display_name(conversation),
        customer_contact=_display_contact(conversation),
        messages=messages,
        history_items=history_items,
        payments=[
            _serialize_payment(payment)
            for payment in _conversation_payments(conversation.id)
        ],
        mobile_client=_is_mobile_request(),
    )


@management_bp.route(
    "/conversation/<int:conversation_id>/payments"
)
@management_required
def conversation_payments(conversation_id):
    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    payments = _conversation_payments(conversation.id)

    for payment in payments:
        if (payment.status or "").upper() in FINAL_PAYMENT_STATUSES:
            continue

        raw_payload = dict(payment.raw_payload or {})
        if not (
            raw_payload.get("captured_transaction_id")
            or raw_payload.get("redirect_transaction_candidate")
        ):
            continue

        try:
            refresh_payment_transaction(payment)
        except Exception:
            current_app.logger.exception(
                "Unable to refresh Wompi payment %s",
                payment.id,
            )

    return jsonify({
        "conversation_id": conversation.id,
        "payments": [
            _serialize_payment(payment)
            for payment in payments
        ],
    })


@management_bp.route(
    "/conversation/<int:conversation_id>/history/<int:history_id>"
)
@management_required
def conversation_history(conversation_id, history_id):
    conversation = db.session.get(Conversation, conversation_id)
    history = db.session.get(Conversation, history_id)

    if not conversation or not history:
        abort(404)

    allowed_ids = {
        item.id
        for item in _previous_advisor_conversations(conversation)
    }

    if history.id not in allowed_ids:
        abort(404)

    messages = (
        Message.query
        .filter_by(conversation_id=history.id)
        .order_by(Message.created_at.asc(), Message.id.asc())
        .all()
    )

    return jsonify({
        "conversation_id": history.id,
        "name": _display_name(history),
        "contact": _display_contact(history),
        "created_at": _local_isoformat(history.created_at),
        "updated_at": _local_isoformat(history.updated_at),
        "messages": [_serialize_message(message) for message in messages],
    })


@management_bp.route(
    "/conversation/<int:conversation_id>/messages"
)
@management_required
def conversation_messages(conversation_id):
    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    after_id = request.args.get("after", type=int, default=0)

    messages = (
        Message.query
        .filter(
            Message.conversation_id == conversation.id,
            Message.id > after_id,
        )
        .order_by(Message.id.asc())
        .all()
    )

    return jsonify({
        "conversation_id": conversation.id,
        "human_handoff": (
            conversation.human_handoff
            and conversation.current_state != "CLOSED"
        ),
        "messages": [_serialize_message(message) for message in messages],
    })


@management_bp.route("/message/<int:message_id>/media")
@management_required
def message_media(message_id):
    message = db.session.get(Message, message_id)

    if not message:
        abort(404)

    metadata = _message_media_metadata(message)

    if not metadata:
        abort(404)

    try:
        media = download_whatsapp_media(metadata["id"])
    except Exception:
        current_app.logger.exception(
            "Unable to download WhatsApp media message %s",
            message.id,
        )
        abort(502, description="Unable to retrieve WhatsApp media")

    filename = str(metadata.get("filename") or f"media-{message.id}")
    filename = filename.replace('"', "").replace("\\", "_").replace("/", "_")

    response = Response(
        media["content"],
        mimetype=media.get("mime_type") or metadata.get("mime_type")
        or "application/octet-stream",
    )
    response.headers["Content-Disposition"] = (
        f'inline; filename="{filename}"'
    )
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@management_bp.route(
    "/conversation/<int:conversation_id>/send",
    methods=["POST"],
)
@management_required
def send_message(conversation_id):
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    if (
        not conversation.human_handoff
        or conversation.current_state == "CLOSED"
    ):
        flash("This conversation is no longer assigned to an advisor.", "warning")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    text = (request.form.get("message") or "").strip()
    attachment = request.files.get("attachment")
    has_attachment = bool(attachment and attachment.filename)

    if not text and not has_attachment:
        flash("Write a message or attach a file before sending.", "warning")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    try:
        if has_attachment:
            message_type = _attachment_message_type(attachment)

            if not message_type:
                flash(
                    "Unsupported attachment type. Use JPG/PNG images or "
                    "PDF, Word, Excel, PowerPoint, TXT or CSV documents.",
                    "warning",
                )
                return redirect(
                    url_for(
                        "management.conversation_detail",
                        conversation_id=conversation.id,
                    )
                )

            sent = send_whatsapp_media_file(
                conversation.whatsapp_number,
                attachment,
                message_type,
                caption=text or None,
            )
            response = sent["response"]
            whatsapp_message_id = _extract_whatsapp_message_id(response)

            media_payload = {
                "id": sent["media_id"],
                "mime_type": sent["mime_type"],
            }
            if sent.get("filename"):
                media_payload["filename"] = sent["filename"]
            if text:
                media_payload["caption"] = text

            raw_payload = {
                "source": "management_portal",
                message_type: media_payload,
            }
            content = (
                text
                or (
                    f"[Document: {sent['filename']}]"
                    if message_type == "document"
                    else "[Image]"
                )
            )
        else:
            message_type = "text"
            response = send_whatsapp_message(
                conversation.whatsapp_number,
                text,
            )
            whatsapp_message_id = _extract_whatsapp_message_id(response)
            raw_payload = {"source": "management_portal"}
            content = text

    except Exception as exc:
        current_app.logger.exception(
            "Unable to send advisor WhatsApp message"
        )
        flash(f"WhatsApp delivery failed: {exc}", "danger")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    message = Message(
        conversation_id=conversation.id,
        whatsapp_message_id=whatsapp_message_id,
        direction="outbound",
        message_type=message_type,
        content=content,
        raw_payload=raw_payload,
    )

    conversation.updated_at = datetime.utcnow()
    db.session.add(message)
    db.session.commit()

    return redirect(
        url_for(
            "management.conversation_detail",
            conversation_id=conversation.id,
        )
    )


@management_bp.route(
    "/conversation/<int:conversation_id>/send-contact",
    methods=["POST"],
)
@management_required
def send_contact(conversation_id):
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    if (
        not conversation.human_handoff
        or conversation.current_state == "CLOSED"
    ):
        flash("This conversation is no longer assigned to an advisor.", "warning")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    contact_name = (request.form.get("contact_name") or "").strip()
    contact_phone = (request.form.get("contact_phone") or "").strip()
    contact_email = (request.form.get("contact_email") or "").strip()

    if not contact_name or not contact_phone:
        flash("Contact name and phone are required.", "warning")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    try:
        sent = send_whatsapp_contact(
            conversation.whatsapp_number,
            contact_name,
            contact_phone,
            contact_email or None,
        )
    except Exception as exc:
        current_app.logger.exception(
            "Unable to send WhatsApp contact from advisor portal"
        )
        flash(f"WhatsApp contact delivery failed: {exc}", "danger")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    whatsapp_message_id = _extract_whatsapp_message_id(sent["response"])

    lines = [
        f"📇 Contact: {contact_name}",
        f"Phone: {contact_phone}",
    ]
    if contact_email:
        lines.append(f"Email: {contact_email}")

    message = Message(
        conversation_id=conversation.id,
        whatsapp_message_id=whatsapp_message_id,
        direction="outbound",
        message_type="contacts",
        content="\n".join(lines),
        raw_payload={
            "source": "management_portal",
            "contacts": [sent["contact"]],
        },
    )

    conversation.updated_at = datetime.utcnow()
    db.session.add(message)
    db.session.commit()

    return redirect(
        url_for(
            "management.conversation_detail",
            conversation_id=conversation.id,
        )
    )


@management_bp.route(
    "/conversation/<int:conversation_id>/payment-link",
    methods=["POST"],
)
@management_required
def send_payment_link(conversation_id):
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    if (
        not conversation.human_handoff
        or conversation.current_state == "CLOSED"
    ):
        flash(
            "This conversation is no longer assigned to an advisor.",
            "warning",
        )
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    raw_amount = (request.form.get("payment_amount") or "").strip()

    try:
        amount_cop = int(raw_amount)
    except ValueError:
        amount_cop = 0

    if amount_cop <= 0:
        flash("Enter a valid payment amount in COP.", "warning")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    customer_name = _display_name(conversation)
    internal_reference = (
        f"WOMPI-LINK-{conversation.id}-"
        f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-"
        f"{secrets.token_hex(3)}"
    )

    payment = Payment(
        order_id=None,
        provider="wompi",
        reference=internal_reference,
        amount=amount_cop,
        currency="COP",
        status="CREATING",
        raw_payload={
            "conversation_id": conversation.id,
            "environment": current_app.config.get("WOMPI_ENV", "sandbox"),
        },
    )
    db.session.add(payment)
    db.session.commit()

    redirect_base = (
        current_app.config.get("WOMPI_REDIRECT_BASE_URL")
        or "https://gestion.cervecerialibre.com/chatbot/wompi/payment-result"
    ).rstrip("/")
    result_token = make_payment_result_token(payment.id)
    redirect_url = f"{redirect_base}/{result_token}"

    try:
        wompi_link = create_payment_link(
            amount_cop=amount_cop,
            name=f"Pago WhatsApp - {customer_name}",
            description=(
                f"Pago solicitado por Cervecería Libre "
                f"para {customer_name}"
            ),
            redirect_url=redirect_url,
        )
    except Exception as exc:
        current_app.logger.exception("Unable to create Wompi payment link")
        db.session.delete(payment)
        db.session.commit()
        flash(f"Wompi payment link creation failed: {exc}", "danger")
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    payment.payment_url = wompi_link["url"]
    payment.status = "PENDING"
    payment.provider_transaction_id = wompi_link["id"]
    payment.raw_payload = {
        "conversation_id": conversation.id,
        "environment": wompi_link["environment"],
        "wompi_payment_link_id": wompi_link["id"],
        "redirect_url": redirect_url,
        "request": wompi_link["request"],
        "response": wompi_link["response"],
    }
    db.session.commit()

    payment_message = (
        "💳 *Enlace de pago Wompi*\n"
        f"Valor: *${amount_cop:,.0f} COP*\n\n"
        "Puedes realizar el pago de forma segura en el siguiente enlace:\n"
        f"{wompi_link['url']}"
    )

    try:
        response = send_whatsapp_message(
            conversation.whatsapp_number,
            payment_message,
        )
    except Exception as exc:
        current_app.logger.exception(
            "Wompi link created but WhatsApp delivery failed"
        )
        payment.status = "CREATED_NOT_SENT"
        payload = dict(payment.raw_payload or {})
        payload["whatsapp_delivery_error"] = str(exc)
        payment.raw_payload = payload
        db.session.commit()

        flash(
            "The Wompi link was created, but WhatsApp delivery failed. "
            f"Link: {wompi_link['url']} — Error: {exc}",
            "danger",
        )
        return redirect(
            url_for(
                "management.conversation_detail",
                conversation_id=conversation.id,
            )
        )

    whatsapp_message_id = _extract_whatsapp_message_id(response)

    message = Message(
        conversation_id=conversation.id,
        whatsapp_message_id=whatsapp_message_id,
        direction="outbound",
        message_type="text",
        content=payment_message,
        raw_payload={
            "source": "management_portal",
            "payment_id": payment.id,
            "payment_reference": internal_reference,
            "wompi_payment_link_id": wompi_link["id"],
            "payment_url": wompi_link["url"],
            "amount_cop": amount_cop,
        },
    )

    payload = dict(payment.raw_payload or {})
    payload["whatsapp_message_id"] = whatsapp_message_id
    payment.raw_payload = payload
    conversation.updated_at = datetime.utcnow()
    db.session.add(message)
    db.session.commit()

    flash(
        f"Payment link for ${amount_cop:,.0f} COP generated and sent.",
        "success",
    )

    return redirect(
        url_for(
            "management.conversation_detail",
            conversation_id=conversation.id,
        )
    )


@management_bp.route(
    "/conversation/<int:conversation_id>/close",
    methods=["POST"],
)
@management_required
def close_conversation(conversation_id):
    if not _valid_csrf():
        abort(400, description="Invalid CSRF token")

    conversation = db.session.get(Conversation, conversation_id)

    if not conversation:
        abort(404)

    context = dict(conversation.context or {})
    identity_context = {
        key: context[key]
        for key in (
            "customer_phone",
            "customer_username",
            "profile_name",
        )
        if context.get(key)
    }

    # Keep this record as an archived advisor session. human_handoff stays
    # True so bot_service will create a fresh non-handoff conversation on
    # the customer's next message. The webhook explicitly ignores CLOSED
    # handoff records.
    conversation.context = identity_context
    conversation.current_state = "CLOSED"
    conversation.human_handoff = True
    conversation.updated_at = datetime.utcnow()
    db.session.commit()

    flash(
        "Conversation closed. The chatbot will handle the next message.",
        "success"
    )
    return redirect(url_for("management.inbox"))
