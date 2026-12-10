"""Check that each lab switch changes only its intended exercise."""
import os
from unittest.mock import patch
from uuid import uuid4

from app import app
from app.common import STAFF_COOKIE


BASE = "https://localhost"
FLAGS = ("LAB_COMMENT_CREDENTIALS", "LAB_SQL_INJECTION", "LAB_CASE_IDOR",
         "LAB_BOARD_XSS", "LAB_ADMIN_NOTICE", "LAB_PREDICTABLE_SESSION_ID")


def request(client, method, path, **kwargs):
    return client.open(path, method=method, base_url=BASE, **kwargs)


def run():
    with patch.dict(os.environ, {name: "0" for name in FLAGS}):
        visitor = app.test_client()
        assert b"test / test" not in request(visitor, "GET", "/").data
        with patch.dict(os.environ, LAB_COMMENT_CREDENTIALS="1"):
            assert b"<!--" in request(visitor, "GET", "/").data
            assert "<!-- 임시 상담원 계정: test / test -->" in request(visitor, "GET", "/").get_data(as_text=True)

        agent = app.test_client()
        other = app.test_client()
        partner = app.test_client()
        assert request(agent, "POST", "/staff/sessions", json={"login_id": "test", "password": "test"}).status_code == 200
        assert not agent.get_cookie(STAFF_COOKIE).value.startswith("lab-")
        assert request(other, "POST", "/staff/sessions", json={
            "login_id": "agent1", "password": os.environ["DEMO_AGENT1_PASSWORD"]}).status_code == 200
        auth = {"Authorization": "Bearer " + os.environ["PARTNER_TOKEN"]}

        def new_case():
            response = request(partner, "POST", "/cases", headers=auth, json={
                "support_subject_ref": str(uuid4()), "intake_request_id": str(uuid4())})
            assert response.status_code == 201
            return response.json["case_id"]

        foreign_case = new_case()
        assert request(other, "POST", f"/staff/cases/{foreign_case}/claim", json={}).status_code == 200
        assert request(agent, "GET", f"/staff/cases/{foreign_case}").status_code == 403
        with patch.dict(os.environ, LAB_CASE_IDOR="1"):
            assert request(agent, "GET", f"/staff/cases/{foreign_case}").status_code == 200

        own_case = new_case()
        assert request(agent, "POST", f"/staff/cases/{own_case}/claim", json={}).status_code == 200
        assert request(agent, "POST", f"/staff/cases/{own_case}/close", json={"result_note": "실습"}).status_code == 200
        query = {"tab": "stats", "sort": "(SELECT 'LAB_SQL_OK')"}
        assert request(agent, "GET", "/portal", query_string=query).status_code == 400
        with patch.dict(os.environ, LAB_SQL_INJECTION="1"):
            response = request(agent, "GET", "/portal", query_string=query)
            assert response.status_code == 200
            assert request(agent, "GET", "/portal", query_string={
                "tab": "stats", "by": "(SELECT 1)"}).status_code == 400

        post_id = str(uuid4())
        body = "<script>window.lab=1</script>"
        assert request(agent, "POST", "/staff/board/posts", json={
            "post_id": post_id, "title": "실습", "body": body}).status_code == 201
        page = {"tab": "board", "post": post_id}
        response = request(agent, "GET", "/portal", query_string=page)
        assert b"&lt;script&gt;" in response.data
        assert "unsafe-inline" not in response.headers["Content-Security-Policy"]
        with patch.dict(os.environ, LAB_BOARD_XSS="1"):
            response = request(agent, "GET", "/portal", query_string=page)
            assert body.encode() in response.data
            assert "unsafe-inline" in response.headers["Content-Security-Policy"]
            assert "unsafe-inline" not in request(agent, "GET", "/portal").headers["Content-Security-Policy"]

        notice = {"notice_id": str(uuid4()), "title": "실습", "body": "공지"}
        assert request(agent, "POST", "/admin/notices", json=notice).status_code == 403
        with patch.dict(os.environ, LAB_ADMIN_NOTICE="1"):
            assert request(agent, "POST", "/admin/notices", json=notice).status_code == 201
            assert request(agent, "GET", "/admin").status_code == 403

        with patch.dict(os.environ, LAB_PREDICTABLE_SESSION_ID="1"):
            first, second, guessed = (app.test_client() for _ in range(3))
            for client in (first, second):
                assert request(client, "POST", "/staff/sessions", json={
                    "login_id": "test", "password": "test"}).status_code == 200
            number = int(first.get_cookie(STAFF_COOKIE).value.removeprefix("lab-"))
            assert second.get_cookie(STAFF_COOKIE).value == f"lab-{number + 1}"
            guessed.set_cookie(STAFF_COOKIE, f"lab-{number + 1}")
            assert request(guessed, "GET", "/portal").status_code == 200
        assert request(guessed, "GET", "/portal").status_code == 302


if __name__ == "__main__":
    run()
    print("Lab switches: OK")
