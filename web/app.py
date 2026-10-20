"""Flask 웹사이트. DB(storage)로만 매물 데이터에 접근한다.

실행: flask --app web.app run   (프로젝트 루트에서)
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, g, render_template, request

import storage
from collectors.base import WBS_CATEGORIES
from config import load_config
from districts import BEZIRKE

BERLIN = ZoneInfo("Europe/Berlin")


def create_app(config=None):
    config = config or load_config()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = config.secret_key
    app.config["DATABASE_PATH"] = config.database_path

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

    @app.template_filter("euro")
    def euro(value):
        if value is None:
            return "–"
        return f"{value:,.0f} €".replace(",", ".")

    @app.template_filter("decimal")
    def decimal(value):
        if value is None:
            return "–"
        return f"{value:g}".replace(".", ",")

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

    return app


app = create_app()
