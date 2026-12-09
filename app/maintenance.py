"""Demo data, maintenance CLI commands and background work."""
import json
import os
import time
from threading import Thread
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5

import click
from flask import current_app
from werkzeug.security import generate_password_hash

from .db import db as get_db, new_id
from .queries import cases as case_queries
from .queries import staff as staff_queries
from .queries import voice as voice_queries
from .recordings import purge
from .voice_summaries import summary_worker


def demo_id(label):
    # 같은 이름에서 항상 같은 UUID를 만들어 데모 초기화와 CLI 조회가 같은 고객·티켓을 가리키게 한다.
    return str(uuid5(NAMESPACE_URL, "urn:tm-demo:" + label))


def seed_demo():
    """Create the local demo's staff accounts, two web cases and one phone case."""
    # 계정 테이블이 비었을 때만 데모 직원을 만든다. 티켓은 고정 ID를 써서 재실행 때 중복 접수를 막는다.
    if not staff_queries.any_account():
        for login_id, role in (("admin", "ADMIN"), ("test", "AGENT"), ("agent1", "AGENT"), ("agent2", "AGENT")):
            password = "test" if login_id == "test" else os.environ[f"DEMO_{login_id.upper()}_PASSWORD"]
            staff_queries.seed_account(new_id(), login_id, generate_password_hash(password), role)
    for n in (1, 2):
        case_queries.seed_web_case(demo_id(f"web-{n}"), demo_id(f"subject-{n}"), demo_id(f"intake-{n}"))
    phone_id = demo_id("phone")
    if not case_queries.existing_case(phone_id):
        case_queries.seed_phone_case(phone_id, demo_id("subject-1"), demo_id("intake-phone"))
        voice_queries.create_phone_response(phone_id)
    get_db().commit()


@click.option("--customer", type=click.Choice(["1", "2"]), default="1", show_default=True)
@click.option("--channel", "kind", type=click.Choice(["WEB", "PHONE"]), default="WEB", show_default=True)
@click.option("--new", "new_case", is_flag=True, help="Open a new ticket through the exchange API.")
def demo_entry(customer, kind, new_case):
    """Print a web chat entry code or a phone ticket ID for a synthetic customer."""
    # 데모 CLI도 로컬 거래소 연동 API를 호출한다. --new는 새 접수를, 기본 동작은 최신 티켓을 선택한다.
    base = "http://127.0.0.1:8000"
    headers = {"Authorization": "Bearer " + os.environ["PARTNER_TOKEN"], "Content-Type": "application/json"}
    subject = demo_id("subject-" + customer)

    def exchange(path, data=None):
        # 본문이 없으면 GET, JSON 본문이 있으면 POST로 보내 거래소용 응답을 읽는다.
        body = None if data is None else json.dumps(data).encode()
        with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as result:
            return json.load(result)

    if new_case:
        case_id = exchange("/cases", {"support_subject_ref": subject, "intake_request_id": new_id(), "channel": kind})["case_id"]
    else:
        items = exchange(f"/cases?support_subject_ref={subject}&channel={kind}")["items"]
        if not items:
            raise click.ClickException("이 채널에 접수된 티켓이 없습니다. --new로 접수해 주세요.")
        case_id = items[0]["case_id"]
    if kind == "PHONE":
        # 전화 상담은 티켓 ID를 출력한다. 웹 채팅만 브라우저 입장에 쓸 일회용 코드가 필요하다.
        click.echo(case_id)
        return
    grant = exchange(f"/cases/{case_id}/entry-codes", {"support_subject_ref": subject})
    click.echo(grant["entry_code"])


def maintain():
    """Run retention cleanup and AI call summaries independently."""
    # Flask CLI에서 상시 실행하는 유지보수 명령의 진입점이다.
    run_maintenance(current_app._get_current_object())


def run_maintenance(application):
    # 요약 작업은 별도 스레드에서 진행한다. 보관 기한 정리는 매 회 새 앱 컨텍스트를 열어
    # DB 연결을 정리하고, 한 번 실패해도 30초 뒤 다음 회차에서 다시 시도한다.
    Thread(target=summary_worker, args=(application,), daemon=True).start()
    while True:
        try:
            with application.app_context():
                purge()
        except Exception:
            application.logger.exception("Retention cleanup will retry")
        time.sleep(30)


def register_commands(app):
    app.cli.command("seed-demo")(seed_demo)
    app.cli.command("demo-entry")(demo_entry)
    app.cli.command("purge")(purge)
    app.cli.command("maintain")(maintain)
