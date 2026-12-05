"""Vigilancia de las alertas de ganancia o perdida sin que nadie abra la app.

Cada ALERTAS_CADA_MIN minutos (15 si no se define; 0 la apaga) revisa a cada cliente activo que tenga alertas: valua su
cartera con los precios de hoy y evalua sus alertas. Al cumplirse una, `alerts.evaluate` avisa a quien la puso (bandeja,
Telegram o correo). Evaluar es idempotente: una alerta que ya estaba cumplida no vuelve a avisar.

Corre en un hilo de cada worker de gunicorn (gunicorn_conf.py); un candado consultivo de PostgreSQL hace que solo una
vuelta corra a la vez aunque haya varios workers o contenedores.
"""
import logging
import os
import threading
import time

from db import connection as c
from modules.portfolio import build_portfolio_view
from utils import alerts

log = logging.getLogger("datil.vigilancia")
CANDADO = 7201  # id del candado consultivo de esta tarea
MINUTOS_POR_DEFECTO = 15


def clientes_con_alertas():
    return [r["usuario"] for r in c.fetch_all(
        "SELECT DISTINCT cl.usuario FROM alertas a JOIN usuarios cl ON cl.id = a.cliente_id "
        "WHERE a.activa AND cl.estado = 'activo' ORDER BY cl.usuario")]


def revisar_todas(app):
    """Una vuelta. Devuelve cuantos clientes reviso, o None si otra vuelta ya estaba corriendo."""
    with app.app_context():
        if not c.fetch_one("SELECT pg_try_advisory_lock(%s) AS ok", (CANDADO,))["ok"]:
            return None
        try:
            revisados = 0
            for username in clientes_con_alertas():
                try:  # un cliente con un precio que no llega no detiene a los demas
                    alerts.evaluate(username, build_portfolio_view(username, settle=False))
                    revisados += 1
                except Exception:
                    log.exception("No se pudieron revisar las alertas de %s", username)
            return revisados
        finally:
            c.fetch_one("SELECT pg_advisory_unlock(%s)", (CANDADO,))


def minutos():
    try:
        return float(os.environ.get("ALERTAS_CADA_MIN", MINUTOS_POR_DEFECTO))
    except ValueError:
        return MINUTOS_POR_DEFECTO


def iniciar(app):
    """Arranca el hilo de la vigilancia; None si esta apagada (ALERTAS_CADA_MIN=0)."""
    cada = minutos()
    if cada <= 0:
        return None

    def ciclo():
        while True:
            time.sleep(cada * 60)
            try:
                log.info("Vigilancia de alertas: %s clientes revisados", revisar_todas(app))
            except Exception:
                log.exception("Fallo la vuelta de la vigilancia de alertas")

    hilo = threading.Thread(target=ciclo, name="vigilancia-alertas", daemon=True)
    hilo.start()
    return hilo
