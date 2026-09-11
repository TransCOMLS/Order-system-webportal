from flask import Flask, send_from_directory

from database import init_db
from routes import auth_routes, meta_routes, organizations_routes, orders_routes, users_routes


def create_app():
    app = Flask(__name__, static_folder="static", static_url_path="")

    init_db()  # no-op if tables already exist

    app.register_blueprint(auth_routes.bp)
    app.register_blueprint(orders_routes.bp)
    app.register_blueprint(users_routes.bp)
    app.register_blueprint(organizations_routes.bp)
    app.register_blueprint(meta_routes.bp)

    @app.get("/")
    def root():
        return send_from_directory(app.static_folder, "login.html")

    @app.errorhandler(404)
    def not_found(e):
        # Let API 404s stay JSON; anything else falls back to the SPA shell.
        from flask import request, jsonify
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found"}), 404
        return send_from_directory(app.static_folder, "login.html")

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(debug=True, port=5000)
