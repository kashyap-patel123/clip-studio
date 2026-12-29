import os

from flask import Flask

from . import config


def create_app():
    app = Flask(
        __name__,
        template_folder=os.path.join(config.BASE_DIR, "templates"),
        static_folder=os.path.join(config.BASE_DIR, "static"),
    )
    app.config["MAX_CONTENT_LENGTH"] = 600 * 1024 * 1024
    app.config["SECRET_KEY"] = config.GROQ_API_KEY or "dev-key"
    from .web import bp

    app.register_blueprint(bp)
    return app
