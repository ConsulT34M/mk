"""Staff authentication and session cookies."""
import secrets

from flask import jsonify, make_response, redirect, render_template, request, url_for
from werkzeug.security import check_password_hash

from .common import ApiError, STAFF_COOKIE, deadline, digest, payload, staff_user, text_field
from .db import stamp
from .lab import enabled as lab_enabled
from .queries import staff as staff_queries


def session_cookie(response, name, token, expires):
    # 원본 토큰은 브라우저가 HTTPS 요청에 첨부한다. HttpOnly로 스크립트의 쿠키 읽기를 막고
    # 브라우저의 쿠키 만료 시각을 호출자가 DB에 기록한 세션 만료 시각과 맞춘다.
    response.set_cookie(name, token, expires=expires, httponly=True, secure=True, samesite="Lax", path="/")
    return response


def login():
    # 로그인 화면은 폼을, API 클라이언트는 JSON을 보낸다. 두 경로 모두 활성 계정의
    # 비밀번호 해시를 검증하고 같은 방식으로 세션을 발급한다.
    form_login = request.mimetype == "application/x-www-form-urlencoded"
    data = request.form if form_login else payload()
    login_id = text_field(data.get("login_id"), 80)
    password = data.get("password")
    if not isinstance(password, str) or not password or len(password) > 512:
        raise ApiError("INVALID_INPUT")
    user = staff_queries.lock_login(login_id)
    if not user or not check_password_hash(user["password_hash"], password):
        raise ApiError("STAFF_AUTH_REQUIRED")
    # 이 브라우저가 제시한 이전 세션을 교체한다. DB에는 새 토큰의 해시만 보관한다.
    token = (f"lab-{staff_queries.next_lab_session_number()}" if lab_enabled("LAB_PREDICTABLE_SESSION_ID")
             else secrets.token_urlsafe(32))
    expires = deadline("STAFF_SESSION_MINUTES", 30)
    previous = request.cookies.get(STAFF_COOKIE)
    if previous:
        staff_queries.delete_session(digest(previous))
    staff_queries.create_session(digest(token), user["staff_id"], expires)
    destination = staff_home(user)
    # 폼 제출 후에는 303으로 역할별 첫 화면을 GET하게 하고, JSON 호출에는 목적지와 만료 시각을 준다.
    response = redirect(destination, code=303) if form_login else jsonify(
        staff_id=user["staff_id"], role=user["role"], expires_at=stamp(expires), destination=destination,
    )
    return session_cookie(response, STAFF_COOKIE, token, expires)


def logout():
    # 현재 쿠키에 해당하는 서버 세션을 삭제한 뒤, 204 응답으로 브라우저의 쿠키도 지운다.
    staff_user()
    staff_queries.delete_session(digest(request.cookies[STAFF_COOKIE]))
    response = make_response("", 204)
    response.delete_cookie(STAFF_COOKIE, secure=True, httponly=True, samesite="Lax")
    return response


def staff_home(user):
    # 로그인 직후와 이미 로그인한 직원의 재방문에 같은 역할별 시작 주소를 사용한다.
    return url_for("management.index" if user["role"] == "ADMIN" else "queue_page")


def home():
    # 첫 화면은 익명 방문도 가능하다. 유효한 직원 세션이 있으면 로그인 폼을 건너뛴다.
    user = staff_user(required=False)
    if user:
        return redirect(staff_home(user))
    return render_template("login.html", lab_comment_credentials=lab_enabled("LAB_COMMENT_CREDENTIALS"))


def register_routes(app):
    app.add_url_rule("/", view_func=home)
    app.add_url_rule("/staff/sessions", view_func=login, methods=["POST"])
    app.add_url_rule("/staff/sessions/logout", view_func=logout, methods=["POST"])
