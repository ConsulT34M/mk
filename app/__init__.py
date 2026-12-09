"""Flask initialization, shared request handling and route registration."""
import os
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from . import auth, chat, portal, maintenance
from .admin import init_admin, management, migrate_desk
from .ai_chat import ai_chat
from .board import board
from .cases import cases as cases_blueprint
from .common import ApiError, staff_user
from .db import audit, check_connection, close_db, db as get_db, stamp
from .desk_reports import DIRECTIONS, OUTCOMES, TOPICS, duration
from .maintenance import run_maintenance  # Existing Windows deployment entry point.
from .lab import enabled as lab_enabled
from .recordings import recordings as recordings_blueprint
from .voice import voice
from .voice_summaries import request_line

# 이 모듈에서 Flask 앱을 만들고 상담 티켓, 녹취, 관리자, 음성 상담 라우트를 연결한다.
# 각 Blueprint의 뷰도 아래에 등록한 앱 공통 훅을 거쳐 응답한다.
app = Flask(__name__)
load_dotenv(Path(app.root_path).parent / ".env", override=False)
# HTTPS를 종료하는 프록시가 전달한 프로토콜을 반영해 request.host_url을 구성한다.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)
# WAV_LIMIT는 파일 자체의 상한이다. 전체 요청에는 multipart 필드와 헤더를 담을 여유를 둔다.
app.config["WAV_LIMIT"] = int(os.getenv("WAV_MAX_MIB", 10)) * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = app.config["WAV_LIMIT"] + 128 * 1024
app.config["RECORDING_DIR"] = os.getenv("RECORDING_DIR", "/var/lib/tm-recordings")
app.config["S3_RECORDING_BUCKET"] = os.getenv("S3_RECORDING_BUCKET", "").strip() or None
# 요청이나 CLI 명령의 앱 컨텍스트가 끝나면 그 작업에서 열었던 DB 연결을 닫는다.
app.teardown_appcontext(close_db)
# Blueprint 안의 @...get, @...post 등으로 선언한 경로가 여기서 앱의 URL 목록에 등록된다.
# 예를 들어 url_for("management.index")는 management에 등록한 index 뷰의 주소를 만든다.
auth.register_routes(app)
portal.register_routes(app)
chat.register_routes(app, cases_blueprint)
app.register_blueprint(board)
app.register_blueprint(cases_blueprint)
app.register_blueprint(recordings_blueprint)
app.register_blueprint(management)
app.register_blueprint(ai_chat)
app.register_blueprint(voice)
# Jinja 템플릿의 utcstamp 필터는 DB의 일시를 UTC 문자열로 표시한다.
app.add_template_filter(stamp, "utcstamp")
app.add_template_filter(request_line, "request_line")
# 두 함수를 Flask CLI 명령으로 등록해, 앱을 실행하는 환경에서 DB 스키마를 준비할 수 있게 한다.
app.cli.command("init-admin")(init_admin)
app.cli.command("migrate-desk")(migrate_desk)
maintenance.register_commands(app)
# 화면마다 같은 코드표로 한글명을 찾고 같은 필터로 통화 길이를 표시한다.
app.jinja_env.globals.update(topic_names=TOPICS, outcome_names=OUTCOMES, direction_names=DIRECTIONS)
app.add_template_filter(duration, "duration")


@app.url_value_preprocessor
def normalize_ids(_endpoint, values):
    # <uuid:...> 경로 변수는 Flask가 UUID 객체로 변환한다. 뷰에 넘기기 전에
    # DB의 CHAR(36) 식별자 및 세션에서 읽은 ID와 같은 문자열 형식으로 맞춘다.
    for key, value in (values or {}).items():
        if isinstance(value, UUID):
            values[key] = str(value)


@app.before_request
def check_origin():
    # 뷰가 본문을 읽기 전에 일반 POST의 상한을 64 KiB로 좁힌다.
    # 별도 파일 크기 검사가 있는 직원 WAV 업로드에는 앱의 multipart 상한을 적용한다.
    if request.method != "POST":
        return
    if request.endpoint != "recordings.upload_recording":
        request.max_content_length = 64 * 1024
    # 거래소의 입장 폼은 다른 출처에서 일회용 코드를 POST한다. 코드는 enter_chat에서 검증한다.
    if request.endpoint == "enter_form":
        return
    # 그 밖의 POST에 Origin이 있으면 프로토콜·호스트·포트가 이 앱의 요청 주소와 일치해야 한다.
    origin = request.headers.get("Origin")
    if origin and origin != request.host_url.rstrip("/"):
        raise ApiError("CASE_ACCESS_DENIED")


@app.errorhandler(ApiError)
def api_failure(error):
    # finish에서 감사 기록에 남길 업무 오류 코드를 저장한다. 브라우저 폼으로 들어온
    # 로그인·티켓 수락 오류는 해당 화면에 표시하고, 나머지는 코드와 메시지를 JSON으로 보낸다.
    g.error_code = error.code
    if request.endpoint == "login" and request.mimetype == "application/x-www-form-urlencoded":
        return render_template("login.html", error=error.message,
                               lab_comment_credentials=lab_enabled("LAB_COMMENT_CREDENTIALS")), error.status
    if request.endpoint == "cases.claim" and request.mimetype == "application/x-www-form-urlencoded":
        return render_template("denied.html", user=staff_user(required=False), error=error.message), error.status
    return jsonify(code=error.code, message=error.message), error.status


@app.errorhandler(413)
def too_large(_error):
    # Flask가 본문 크기 초과로 읽기를 중단한 경우에도 API의 공통 오류 형식으로 응답한다.
    error = ApiError("RECORDING_TOO_LARGE" if request.endpoint == "recordings.upload_recording" else "INVALID_INPUT")
    return jsonify(code=error.code, message=error.message), 413


@app.after_request
def finish(response):
    # DB를 사용한 요청만 마무리한다. 오류 응답이면 미확정 변경을 먼저 되돌리고,
    # 뷰가 g.audit_target에 지정한 작업은 실패 사유까지 감사 로그에 남겨 커밋한다.
    if "connection" in g:
        if response.status_code >= 400:
            get_db().rollback()
        target = g.get("audit_target")
        if target:
            action, case_id, recording_id = target
            result = g.get("error_code", "OK" if response.status_code < 400 else str(response.status_code))
            audit(action, g.get("actor", "anonymous"), case_id, recording_id, result)
        get_db().commit()
    # 상담 내용이 담길 수 있으므로 HTML과 JSON 모두 브라우저·중간 캐시에 저장하지 않도록 응답한다.
    response.headers["Cache-Control"] = "no-store"
    # 로그인·티켓 폼이 같은 출처로 제출될 때 브라우저가 Origin을 전달할 수 있게 한다.
    form_page = request.endpoint in {"home", "login", "queue_page", "detail_page", "inquiry_page"} and response.mimetype == "text/html"
    if request.endpoint == "management.index" and request.args.get("tab") in ("board", "ai"):
        form_page = True
    response.headers["Referrer-Policy"] = "same-origin" if form_page else "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # 음성 상담을 제공하는 문의 화면에서만 브라우저의 blob 미디어와 OpenAI 연결을 허용한다.
    board_xss = (lab_enabled("LAB_BOARD_XSS") and request.endpoint in {"management.index", "queue_page"}
                 and request.args.get("tab") == "board" and request.args.get("post"))
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'" + (" 'unsafe-inline'" if board_xss else "") +
        "; style-src 'self'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; "
        + ("media-src 'self' blob:; connect-src 'self' https://api.openai.com"
           if request.endpoint == "inquiry_page" else "media-src 'self'")
    )
    return response


@app.get("/health")
def health():
    # 간단한 SQL까지 성공해야 정상으로 응답하므로 DB 연결 상태도 함께 확인된다.
    check_connection()
    return {"status": "ok"}
