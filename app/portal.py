"""Agent desk pages and incremental updates."""
from flask import g, redirect, render_template, request, url_for

from .auth import staff_home
from .board import board_page
from .cases import agent_inbox, case_detail, staff_notes, waiting_tickets
from .common import ApiError, agent, staff_user
from .desk_reports import call_history, case_status_breakdown, dashboard_quota, notices, report_range, statistics
from .queries import recordings as recording_queries
from .queries import staff as staff_queries
from .voice_summaries import request_line


def queue_page():
    # 주소를 직접 열어도 세션과 역할을 확인해 로그인 화면, 관리자 화면, 상담원 데스크로 안내한다.
    user = staff_user(required=False)
    if not user:
        return redirect(url_for("home"))
    if user["role"] == "ADMIN":
        return redirect(staff_home(user))
    return agent_desk(user)


def detail_page(case_id):
    # 상세 API와 같은 담당자 검사를 재사용한다. 실패 시 상태 코드를 유지하면서
    # 브라우저에 표시할 접근 오류 페이지를 렌더링한다.
    user = staff_user(required=False)
    if not user:
        return redirect(url_for("home"))
    try:
        detail = case_detail(case_id)
    except ApiError as error:
        g.error_code = error.code
        return render_template("denied.html", user=user, error=error.message), error.status
    return agent_desk(user, detail)


def desk_lists(user, tab, channel=None):
    # 전체 페이지와 부분 갱신 API가 같은 목록·건수를 사용하도록 현재 담당 티켓을 한 번 나눈다.
    owned = agent_inbox(user["staff_id"])
    active = [item for item in owned if item["status"] == "IN_PROGRESS"]
    closed = [item for item in owned if item["status"] == "CLOSED"]
    closed_count = len(closed)
    if tab not in {"dashboard", "desk", "calls", "chats", "closed"}:
        tab = "dashboard"
    archive_channel = channel if tab == "closed" and channel in ("PHONE", "WEB") else None
    channel = {"calls": "PHONE", "chats": "WEB"}.get(tab, archive_channel)
    if channel:
        closed = [item for item in closed if item["channel"] == channel]
        active = [item for item in active if item["channel"] == channel]
    return {
        "tab": tab, "items": closed if tab == "closed" else active, "tickets": waiting_tickets(),
        "archive_channel": archive_channel, "recent_cases": closed[:6] if tab == "closed" else [],
        "active_count": len(active), "closed_count": closed_count, "channel_closed_count": len(closed),
    }


def agent_desk(user, detail=None):
    # 상세 링크로 들어온 경우와 데스크가 목록의 첫 티켓을 자동 선택한 경우를 템플릿에서 구분한다.
    explicit_case = detail is not None
    tab = request.args.get("tab")
    channel = request.args.get("channel")
    if detail:
        case = detail["case"]
        channel = case["channel"]
        channel_tab = "calls" if channel == "PHONE" else "chats"
        tab = "closed" if case["status"] == "CLOSED" else channel_tab
    if tab == "board":
        return board_page(user)
    if tab == "notices":
        return redirect(url_for("queue_page", tab="board", _anchor="board-notices"))
    if tab in ("stats", "recordings"):
        dates = report_range()
        data = {"dates": dates}
        if tab == "recordings":
            data["calls"] = call_history(user["staff_id"], dates)
        else:
            team = staff_queries.team_name(user["team_id"]) if user["team_id"] else None
            own_team = bool(team and request.args.get("scope") == "team")
            data.update(team=team, scope="team" if own_team else "mine",
                        report=statistics(dates, staff_id=user["staff_id"], own_team=own_team))
        return render_template("agent.html", user=user, tab=tab, **data)
    data = desk_lists(user, tab, channel)
    if not detail and data["tab"] != "dashboard" and data["items"]:
        # 목록을 읽은 뒤 첫 티켓이 재배정되거나 삭제될 수 있다. 이때는 목록을 다시 읽게 한다.
        try:
            detail = case_detail(data["items"][0]["case_id"])
        except ApiError as error:
            if error.code not in ("CASE_ACCESS_DENIED", "CASE_NOT_FOUND"):
                raise
            return redirect(url_for("queue_page", tab=data["tab"], channel=data["archive_channel"]))
        if (detail["case"]["status"] == "CLOSED") != (data["tab"] == "closed"):
            return redirect(url_for("queue_page", tab=data["tab"], channel=data["archive_channel"]))
    if not detail:
        g.audit_target = ("CASE_LIST", None, None)
    case = detail["case"] if detail else None
    if data["tab"] == "dashboard":
        data["notices"] = notices(latest=True)
        data.update(case_summary=case_status_breakdown(), **dashboard_quota(user))
    return render_template(
        "agent.html", user=user, detail=detail, case=case, selected_id=case["case_id"] if case else None,
        explicit_case=explicit_case, **data,
    )


def desk_updates():
    # 데스크의 주기적 갱신 요청에 건수와 서버에서 렌더링한 HTML 조각을 JSON으로 응답한다.
    # 선택된 티켓 ID는 목록 강조와 담당자 범위의 메모 조회에 사용한다.
    user = agent()
    data = desk_lists(user, request.args.get("tab"), request.args.get("channel"))
    g.audit_target = ("CASE_LIST", None, None)
    template = "_tickets.html" if data["tab"] == "dashboard" else "_inbox.html"
    selected_id = request.args.get("case_id")
    result = {
        "waiting": len(data["tickets"]), "active": data["active_count"], "closed": data["closed_count"],
        "listed": len(data["items"]), "channel_closed": data["channel_closed_count"],
        "html": render_template(template, selected_id=selected_id, **data), "history_html": "",
    }
    if data["tab"] == "dashboard":
        result["notice_html"] = render_template("_notices.html", notices=notices(latest=True))
        result["quota_html"] = render_template("_quota_rows.html", **dashboard_quota(user))
        result["chart_html"] = render_template("_case_chart.html", case_summary=case_status_breakdown())
    elif data["tab"] == "closed":
        result["history_html"] = render_template("_agent_history.html", recent_cases=data["recent_cases"])
    if data["tab"] != "dashboard" and selected_id:
        result["notes_html"] = render_template("_agent_notes.html", notes=staff_notes(selected_id, agent_id=user["staff_id"]))
        if request.args.get("summaries") == "1":
            result["summaries"] = {
                row["recording_id"]: request_line(row["summary"])
                for row in recording_queries.for_case(selected_id, user["staff_id"]) if row["summary"]
            }
    return result


def register_routes(app):
    app.add_url_rule("/portal", view_func=queue_page)
    app.add_url_rule("/portal/<uuid:case_id>", view_func=detail_page)
    app.add_url_rule("/portal/updates", view_func=desk_updates)
