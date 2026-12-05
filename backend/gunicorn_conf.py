"""Configuracion de gunicorn: al arrancar cada worker se enciende la vigilancia de alertas (modules/vigilancia_alertas)."""


def post_worker_init(worker):
    from modules import vigilancia_alertas
    vigilancia_alertas.iniciar(worker.wsgi)
