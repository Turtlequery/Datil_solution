"""Avisos por correo sin detener la peticion, igual que utils/telegram.send. El envio real (SMTP, TLS, validacion del
destino) vive en seguridad/correo.py: es el mismo servidor que manda los codigos de verificacion en dos pasos."""
import logging
import threading

from seguridad import correo
from db.connection import en_sandbox

log = logging.getLogger(__name__)

ERROR_VISIBLE = "El servidor de correo no entregó el mensaje"   # nunca detalles del SMTP: se muestran al usuario


def enabled():
    return correo.avisos_disponibles()


def _enviar(destino, titulo, texto, al_terminar):
    try:
        correo.enviar_aviso(destino, titulo, texto)
        ok = True
    except correo.CorreoNoDisponible:
        ok = False
    if al_terminar is not None:
        try:
            al_terminar(ok, None if ok else ERROR_VISIBLE)
        except Exception:
            log.exception("No se pudo asentar el resultado del envio por correo")


def send(destino, titulo, texto, al_terminar=None):
    """Manda el aviso en otro hilo. `al_terminar(ok, error)` se llama desde el hilo cuando se sabe si el servidor lo acepto."""
    if en_sandbox():  # cuenta demo: nada sale; el resultado se anota dentro de su sandbox
        if al_terminar is not None:
            al_terminar(False, "Cuenta demo: en el espacio de prueba no salen correos ni mensajes reales")
        return
    if enabled() and destino:
        threading.Thread(target=_enviar, args=(destino, titulo, texto, al_terminar), daemon=True).start()
