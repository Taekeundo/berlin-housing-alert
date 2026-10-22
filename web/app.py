"""Flask 웹사이트. DB(storage)로만 매물 데이터에 접근한다.

실행: flask --app web.app run   (프로젝트 루트에서)
"""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, g, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import storage
import subscriptions
from collectors.base import WBS_CATEGORIES
from collectors.synthetic import is_test_listing
from config import load_config
from districts import BEZIRKE
from formatting import decimal, euro
from mailer import create_mailer
from web.ratelimit import RateLimiter

BERLIN = ZoneInfo("Europe/Berlin")
SOURCE_LABELS = {"wbm": "WBM"}


def create_app(config=None, mailer=None, clock=time.monotonic):
    config = config or load_config()
    mailer = mailer or create_mailer(config)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = config.secret_key
    app.config["DATABASE_PATH"] = config.database_path
    if config.trusted_proxy_count:
        # 설정한 수만큼의 프록시가 붙인 X-Forwarded-For 값만 믿는다. 기본값 0 이면 헤더를 무시한다.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=config.trusted_proxy_count)
    subscribe_limiter = RateLimiter(
        config.subscribe_rate_limit, config.subscribe_rate_window_minutes * 60, clock
    )

    def get_db():
        if "db" not in g:
            g.db = storage.connect(app.config["DATABASE_PATH"])
            storage.init_db(g.db)
        return g.db

    @app.teardown_appcontext
    def close_db(_exception):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.after_request
    def security_headers(response):
        # 인증·해지 토큰이 담긴 URL이 다른 사이트로 전달되지 않게 한다
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint in ("confirm", "unsubscribe"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def message(title, body, status=200, **extra):
        return render_template("message.html", title=title, body=body, **extra), status

    @app.template_test("test_listing")
    def test_listing(listing):
        return is_test_listing(listing["source"], listing["url"])

    @app.template_filter("source_label")
    def source_label(source):
        return SOURCE_LABELS.get(source, source)

    app.add_template_filter(euro)
    app.add_template_filter(decimal)

    @app.template_filter("berlin_time")
    def berlin_time(value):
        if not value:
            return "–"
        return datetime.fromisoformat(value).astimezone(BERLIN).strftime("%Y-%m-%d %H:%M")

    @app.get("/")
    def listings():
        districts = [d for d in request.args.getlist("district") if d in BEZIRKE or d == storage.UNKNOWN]
        categories = [
            c for c in request.args.getlist("wbs") if c in WBS_CATEGORIES or c == storage.UNKNOWN
        ]
        include_non_wbs = request.args.get("all") == "1"

        db = get_db()
        rows = storage.list_active_listings(
            db, districts=districts, wbs_categories=categories, include_non_wbs=include_non_wbs
        )
        return render_template(
            "listings.html",
            listings=rows,
            bezirke=BEZIRKE,
            wbs_options=WBS_CATEGORIES,
            unknown=storage.UNKNOWN,
            selected_districts=districts,
            selected_categories=categories,
            include_non_wbs=include_non_wbs,
            last_run=storage.last_successful_run(db),
        )

    def render_subscribe(email="", districts=(), categories=(), error=None, status=200):
        return (
            render_template(
                "subscribe.html",
                email=email,
                bezirke=BEZIRKE,
                wbs_options=WBS_CATEGORIES,
                unknown=storage.UNKNOWN,
                selected_districts=districts,
                selected_categories=categories,
                error=error,
            ),
            status,
        )

    @app.get("/subscribe")
    def subscribe():
        preferences = subscriptions.make_preferences(
            request.args.getlist("district"), request.args.getlist("wbs")
        )
        return render_subscribe(
            districts=preferences.districts, categories=preferences.wbs_categories
        )

    @app.post("/subscribe")
    def subscribe_submit():
        retry_after = subscribe_limiter.hit(request.remote_addr or "unknown")
        if retry_after:
            page, status = message(
                "잠시 후 다시 시도해 주세요",
                "짧은 시간에 신청이 너무 많이 들어왔습니다. 몇 분 뒤에 다시 신청해 주세요.",
                429,
            )
            return page, status, {"Retry-After": str(retry_after)}

        email = request.form.get("email", "")
        preferences = subscriptions.make_preferences(
            request.form.getlist("district"), request.form.getlist("wbs")
        )
        try:
            subscriptions.request_subscription(
                get_db(), mailer, config, email, preferences.districts, preferences.wbs_categories
            )
        except subscriptions.InvalidSubscription as error:
            return render_subscribe(
                email, preferences.districts, preferences.wbs_categories, str(error), 400
            )
        except Exception as error:
            # 예외 메시지에 받는 주소가 들어갈 수 있으므로 종류만 남긴다
            app.logger.error("구독 확인 메일 발송 실패: %s", type(error).__name__)
            return message(
                "메일을 보내지 못했습니다",
                "잠시 후 다시 시도해 주세요.",
                503,
                link=(url_for("subscribe"), "다시 신청하기"),
            )
        return redirect(url_for("subscribe_sent"), code=303)

    @app.get("/subscribe/sent")
    def subscribe_sent():
        return message(
            "확인 메일을 보냈습니다",
            "입력한 주소로 보낸 메일의 링크를 열어 신청을 확인해 주세요. "
            "확인해야 알림이 시작됩니다. 메일이 보이지 않으면 스팸함도 확인해 주세요.",
        )

    invalid_confirm = (
        "링크가 유효하지 않습니다",
        "이미 사용했거나 만료된 링크입니다. 알림을 받으려면 다시 신청해 주세요.",
    )

    @app.route("/confirm", methods=["GET", "POST"])
    def confirm():
        db = get_db()
        if request.method == "GET":
            # 메일 보안 스캐너가 링크를 미리 열어도 인증되지 않도록 버튼을 눌러야 확정한다
            token = request.args.get("token", "")
            row = subscriptions.find_pending_by_token(db, token)
            if row is None:
                return message(*invalid_confirm, 400, link=(url_for("subscribe"), "다시 신청하기"))
            return message(
                "알림 신청 확인",
                f"{row['email']} 주소로 아래 조건의 WBS 매물 알림을 받습니다.",
                details=subscriptions.describe_preferences(subscriptions.parse_preferences(row)),
                form=(url_for("confirm"), {"token": token}, "신청 확인"),
            )

        row = subscriptions.confirm_subscription(db, request.form.get("token", ""))
        if row is None:
            return message(*invalid_confirm, 400, link=(url_for("subscribe"), "다시 신청하기"))
        return message(
            "알림 신청이 완료되었습니다",
            "조건에 맞는 새 WBS 매물이 확인되면 이메일로 알려 드립니다. "
            "모든 알림 메일에 구독 해지 링크가 들어 있습니다.",
            details=subscriptions.describe_preferences(subscriptions.parse_preferences(row)),
            link=(url_for("listings"), "매물 보러 가기"),
        )

    invalid_unsubscribe = (
        "링크가 유효하지 않습니다",
        "이미 해지되었거나 올바르지 않은 링크입니다.",
    )

    @app.route("/unsubscribe", methods=["GET", "POST"])
    def unsubscribe():
        db = get_db()
        source = request.args if request.method == "GET" else request.form
        subscriber_id, token = source.get("s", ""), source.get("t", "")

        if request.method == "GET":
            row = subscriptions.find_by_unsubscribe_token(db, config, subscriber_id, token)
            if row is None:
                return message(*invalid_unsubscribe, 400)
            return message(
                "구독 해지",
                f"{row['email']} 주소의 알림 구독을 해지하고 저장된 정보를 삭제합니다.",
                form=(url_for("unsubscribe"), {"s": subscriber_id, "t": token}, "구독 해지"),
            )

        if not subscriptions.unsubscribe(db, config, subscriber_id, token):
            return message(*invalid_unsubscribe, 400)
        return message(
            "구독이 해지되었습니다",
            "더 이상 알림을 보내지 않으며, 이메일 주소와 알림 조건을 삭제했습니다.",
            link=(url_for("subscribe"), "다시 신청하기"),
        )

    return app


app = create_app()
