"""Customer entry, inquiry sessions and shared web-chat messages."""
import secrets

from flask import abort, g, jsonify, make_response, redirect, render_template, request, url_for

from . import openai_settings
from .auth import session_cookie
from .cases import intake_case
from .common import (
    CHAT_COOKIE, INQUIRY_COOKIE, ApiError, assigned_case, case_row, channel, content_visible,
    customer_session, deadline, digest, payload, status, text_field, uuid_field, writable,
)
from .db import new_id, stamp, utcnow
from .queries import cases as case_queries
from .queries import chat as chat_queries
from .queries import voice as voice_queries


def enter_chat(code, as_page=False):
    # 거래소에서 받은 일회용 코드를 특정 티켓의 채팅 세션으로 교환한다.
    if not isinstance(code, str) or not code or len(code) > 256:
        raise ApiError("ENTRY_CODE_UNUSABLE")
    key = digest(code)
    # 티켓 삭제 경로와 잠금 순서를 맞춘다. 티켓을 먼저 잠그고 이어서 코드 행을 잠가
    # 동시에 두 요청이 들어와도 한 요청만 미사용 코드를 소비할 수 있게 한다.
    case = chat_queries.lock_case_for_entry(key)
    if not case:
        raise ApiError("ENTRY_CODE_UNUSABLE")
    item = chat_queries.lock_entry_code(key)
    if not item or item["used_at"] or item["expires_at"] <= utcnow():
        raise ApiError("ENTRY_CODE_UNUSABLE")
    # 코드 사용 표시, 기존 채팅 세션 교체, 새 세션 발급은 한 요청의 트랜잭션에서 처리한다.
    chat_queries.consume_entry_code(key)
    previous = request.cookies.get(CHAT_COOKIE)
    if previous:
        chat_queries.delete_session(digest(previous))
    token = secrets.token_urlsafe(32)
    expires = deadline("CHAT_SESSION_MINUTES", 60)
    chat_queries.create_session(digest(token), item["case_id"], expires)
    # 종결된 티켓도 입장할 수 있다. JSON에는 읽기 전용 여부를 담고 폼은 채팅 화면으로 이동시킨다.
    if as_page:
        response = redirect(url_for("chat_page"), code=303)
    else:
        response = jsonify(case_id=item["case_id"], expires_at=stamp(expires), read_only=bool(case["closed_at"]))
    return session_cookie(response, CHAT_COOKIE, token, expires)


def chat_login():
    # JSON 클라이언트에는 티켓 ID와 만료 시각을 담은 응답에 세션 쿠키를 실어 보낸다.
    return enter_chat(payload().get("entry_code"))


def enter_form():
    # 거래소 폼의 입장 코드는 POST 본문에서 읽고 채팅 화면으로 리디렉션한다.
    return enter_chat(request.form.get("entry_code"), as_page=True)


def chat_page():
    if request.args.get("enter") == "1":
        abort(404)
    session = customer_session()
    if not session or not session["case_id"]:
        return redirect(url_for("inquiry_page"))
    case = case_row(session["case_id"])
    return render_template("customer.html", case=case, actor="customer")


def inquiry_page():
    # 공개 문의 페이지는 방문 세션만으로 열 수 있다. 이미 연결된 상담이 있으면 상태를 복원한다.
    visitor = customer_session(INQUIRY_COOKIE)
    case = None
    if visitor and visitor["case_id"]:
        case = case_queries.inquiry_status(visitor["case_id"])
    policy_on = bool(voice_queries.policy()["enabled"])
    # 운영자가 정한 음성 상담 상태와 실제 시작 가능 여부(서버 키 설정 포함)를 화면에 각각 전달한다.
    response = make_response(render_template("inquiry.html", case=case, opened=request.args.get("chat") == "open", policy_on=policy_on,
                                             voice_enabled=policy_on and openai_settings.configured()))
    if not visitor:
        # 첫 방문에서는 티켓 없이 방문 세션만 발급한다. 채팅 접수는 open_inquiry에서 처리한다.
        token = secrets.token_urlsafe(32)
        expires = deadline("CHAT_SESSION_MINUTES", 60)
        chat_queries.create_visitor_session(digest(token), expires)
        session_cookie(response, INQUIRY_COOKIE, token, expires)
    return response


def open_inquiry():
    # 방문 세션을 먼저 잠가 같은 브라우저의 두 탭에서 동시에 접수해도 한 티켓에 연결되게 한다.
    visitor = customer_session(INQUIRY_COOKIE, lock=True)
    if not visitor:
        return redirect(url_for("inquiry_page", reconnect=1), code=303)
    previous = visitor["case_id"]
    # 첫 접수이거나 폼의 직전 티켓 ID가 현재 연결된 종결 티켓과 일치할 때만 새 문의를 만든다.
    # 이미 처리한 폼이 다시 제출되면 기존에 연결된 상담으로 돌아간다.
    new_inquiry = previous and request.form.get("closed_case_id") == previous and case_queries.closed_case(previous)
    response = redirect(url_for("inquiry_page", chat="open"), code=303)
    if previous is None or new_inquiry:
        case_id, _ = intake_case(new_id(), new_id(), "WEB", request.form.get("inquiry_type") or None)
        token = request.cookies[INQUIRY_COOKIE]
        expires = deadline("CHAT_SESSION_MINUTES", 60)
        chat_queries.link_session(digest(token), case_id, expires)
        session_cookie(response, INQUIRY_COOKIE, token, expires)
    return response


def chat_access(case_id, lock):
    # 고객 채팅, 공개 문의, 직원 화면이 하나의 메시지 API를 공유한다.
    # X-Chat-Actor는 확인할 세션을 지정하며, 각 경로에서 실제 쿠키나 담당자 배정을 검증한다.
    actor = request.headers.get("X-Chat-Actor")
    if actor not in (None, "customer", "inquiry", "staff"):
        raise ApiError("INVALID_INPUT")
    if actor in ("customer", "inquiry") or (actor is None and request.cookies.get(CHAT_COOKIE)):
        # 역할을 명시하지 않고 거래소 채팅 쿠키가 있는 기존 호출도 고객 경로로 받는다.
        session = customer_session(INQUIRY_COOKIE if actor == "inquiry" else CHAT_COOKIE)
        if not session or not session["case_id"]:
            raise ApiError("CHAT_SESSION_REQUIRED")
        if session["case_id"] != case_id:
            raise ApiError("CASE_ACCESS_DENIED")
        # 고객이 보낸 메시지는 author_staff_id가 NULL이다. 직원 경로는 확인한 상담원의 ID를 반환한다.
        return case_row(case_id, lock), None
    case = assigned_case(case_id, lock)
    return case, g.actor


def message_info(row):
    # 메시지 번호는 문자열로 직렬화하고 직원 ID 유무로 채팅 화면이 쓸 발신자 역할을 정한다.
    return {
        "message_id": str(row["message_id"]), "author_role": "AGENT" if row["author_staff_id"] else "CUSTOMER",
        "body": row["body"], "sent_at": stamp(row["sent_at"]),
    }


def messages(case_id):
    # 읽기와 전송 모두 웹 티켓 권한을 확인한다. 전송은 티켓을 잠가 종결·재배정과 처리 순서를 맞춘다.
    sending = request.method == "POST"
    if not sending:
        g.audit_target = ("CHAT_VIEW", case_id, None)
    case, author = chat_access(case_id, lock=sending)
    channel(case, "WEB")
    if not sending:
        history = []
        # 본문 기한이 지나면 빈 목록을 반환하되, 화면이 갱신할 읽기 전용 여부와 티켓 상태는 전달한다.
        if content_visible(case):
            history = chat_queries.messages(case_id)
        return {"items": [message_info(row) for row in history], "read_only": bool(case["closed_at"]), "status": status(case)}
    data = payload()
    message_key = uuid_field(data.get("client_message_id"))
    body = text_field(data.get("body"))
    existing = chat_queries.message_by_request(case_id, message_key)
    # 서버 응답을 못 받아 같은 전송을 재시도할 수 있다. 기한 안에 같은 키·작성자·본문이 확인되면
    # 종결 여부를 검사하기 전에 기존 메시지를 반환한다. 삭제된 본문이나 내용이 다른 재사용은 오류다.
    if existing and content_visible(case):
        if not existing["body"]:
            raise ApiError("MESSAGE_REMOVED")
        if existing["author_staff_id"] != author or existing["body"] != body:
            raise ApiError("REQUEST_KEY_CONFLICT")
        return message_info(existing)
    # 새 메시지는 열린 티켓에서만 저장하며, 저장한 행의 서버 시각과 ID를 201 응답에 담는다.
    writable(case)
    msg_id = chat_queries.add_message(case_id, message_key, author, body)
    return message_info(chat_queries.message(msg_id)), 201


def register_routes(app, cases_blueprint):
    app.add_url_rule("/chat/sessions", view_func=chat_login, methods=["POST"])
    app.add_url_rule("/chat/enter", view_func=enter_form, methods=["POST"])
    app.add_url_rule("/chat", view_func=chat_page)
    app.add_url_rule("/inquiry", view_func=inquiry_page)
    app.add_url_rule("/inquiry/open", view_func=open_inquiry, methods=["POST"])
    # Keep the existing cases.messages endpoint for the shared message API.
    cases_blueprint.add_url_rule("/cases/<uuid:case_id>/messages", view_func=messages, methods=["GET", "POST"])
