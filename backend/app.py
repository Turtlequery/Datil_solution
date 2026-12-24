"""Punto de entrada de la API Datil Solutions."""
import sys
from pathlib import Path

# La seguridad de acceso (2FA y bloqueo) vive en seguridad/, en la raiz del proyecto, fuera de backend/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import Flask, jsonify, request
from flask_cors import CORS

from config import Config, DEMO_READONLY
from seguridad.red import ProxyConfiable
from routes import register_routes
import db
from modules import vigilancia
from utils import reintentos


CABECERAS_DE_SEGURIDAD = {
    "X-Content-Type-Options": "nosniff",
    # Sin X-Frame-Options (no admite lista de sitios): quien puede incrustar lo decide frame-ancestors, solo el portafolio.
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",  # el navegador la ignora sobre HTTP; vale tras el proxy HTTPS
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                "connect-src 'self'; frame-ancestors 'self' https://www.turtlequery.com https://turtlequery.com; base-uri 'self'; form-action 'self'"),
}


def create_app():
    app = Flask(__name__, static_folder=Config.STATIC_DIR, static_url_path="")
    app.wsgi_app = ProxyConfiable(app.wsgi_app)  # IP real de la persona detras del tunel de Cloudflare (seguridad/red.py)
    app.config.from_object(Config)
    CORS(app, origins=Config.CORS_ORIGINS, supports_credentials=True,
         expose_headers=["Content-Disposition", "X-Content-SHA256", "X-Row-Count"])  # el navegador solo lee estos encabezados de la exportacion si se exponen
    db.init_app(app)
    reintentos.registrador = vigilancia.registrar_y_vigilar  # cada llamada a Banxico o Yahoo queda registrada y, si cambia el estado de la fuente, abre o cierra un incidente
    register_routes(app)

    @app.after_request
    def cabeceras_de_seguridad(response):
        """Cabeceras que endurecen el navegador. La CSP solo permite lo propio: el frontend no carga nada externo."""
        for nombre, valor in CABECERAS_DE_SEGURIDAD.items():
            response.headers.setdefault(nombre, valor)
        return response

    if DEMO_READONLY:
        @app.before_request
        def block_writes():
            if request.method not in ("GET", "HEAD", "OPTIONS") and request.path not in ("/api/auth/login", "/api/auth/2fa/verify", "/api/auth/2fa/resend", "/api/auth/logout", "/api/agent/ask"):
                return jsonify({"error": "Modo de pruebas: solo lectura, no se pueden hacer cambios."}), 403

    @app.route("/api/health")
    def health():
        """Estado de la API y de la conexion con PostgreSQL (lo usa el healthcheck de Docker)."""
        ok = db.ping()
        return jsonify({"status": "ok" if ok else "degraded", "database": "up" if ok else "down"}), 200 if ok else 503

    # Endpoint raíz para verificar que el servidor está activo
    @app.route("/")
    def health_check():
        if Config.STATIC_DIR:
            return app.send_static_file("index.html")
        return jsonify({"message": "Datil Solutions running", "status": "ok"}), 200
    
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)  # solo desarrollo: sin modo debug y solo en este equipo
