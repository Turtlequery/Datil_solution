"""Envio del codigo de verificacion por correo (SMTP con TLS).\n\nConfigurar con SMTP_HOST, SMTP_PORT (587 STARTTLS por defecto; SMTP_SSL=1 para 465), SMTP_USER, SMTP_PASSWORD y\nSMTP_FROM. Sin SMTP solo se puede trabajar en desarrollo con SEGURIDAD_CODIGO_EN_CONSOLA=1, que imprime el codigo\nen el log del servidor; en produccion eso debe estar apagado.\n"""
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage

from . import politica

log = logging.getLogger("datil.seguridad")

# Un solo renglon, sin espacios ni saltos de linea (evita inyectar cabeceras) y con un dominio con punto.
CORREO_VALIDO = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
MAX_CORREO = 150  # usuarios.correo es VARCHAR(150)


class CorreoNoDisponible(Exception):
    """No hay forma de entregar el codigo (sin SMTP configurado o el servidor lo rechazo)."""


def es_valido(correo: str) -> bool:
    return bool(correo) and len(correo) <= MAX_CORREO and CORREO_VALIDO.fullmatch(correo) is not None


def enmascarar(correo: str | None) -> str | None:
    """ana.perez@dominio.com -> a***@d***.com: confirma a quien se envio sin exponer el correo completo."""
    if not correo or "@" not in correo:
        return None
    local, dominio = correo.rsplit("@", 1)
    nombre, _, extension = dominio.rpartition(".")
    return f"{local[:1]}***@{nombre[:1]}***.{extension}"


def disponible() -> bool:
    return _smtp_configurado() or politica.CODIGO_EN_CONSOLA


def _smtp_configurado() -> bool:
    return bool(politica.SMTP_HOST and politica.SMTP_FROM)


def avisos_disponibles() -> bool:
    """Los avisos solo salen por un SMTP real: a diferencia del codigo, nunca se imprimen en la consola del servidor."""
    return _smtp_configurado()


def _transportar(mensaje: EmailMessage, que: str) -> None:
    from db.connection import en_sandbox  # aqui adentro: seguridad/ no depende de la app al importarse
    if en_sandbox():
        raise CorreoNoDisponible("Cuenta demo: en el espacio de prueba no salen correos")
    """Entrega `mensaje` por el SMTP configurado (TLS). CorreoNoDisponible, sin detalles internos, si no se pudo."""
    try:
        contexto = ssl.create_default_context()
        if politica.SMTP_SSL:
            servidor = smtplib.SMTP_SSL(politica.SMTP_HOST, politica.SMTP_PORT, timeout=10, context=contexto)
        else:
            servidor = smtplib.SMTP(politica.SMTP_HOST, politica.SMTP_PORT, timeout=10)
        with servidor:
            if not politica.SMTP_SSL:
                servidor.starttls(context=contexto)
            if politica.SMTP_USER:
                servidor.login(politica.SMTP_USER, politica.SMTP_PASSWORD)
            servidor.send_message(mensaje)
    except (smtplib.SMTPException, OSError) as e:
        log.error("No se pudo enviar el correo de %s: %s", que, type(e).__name__)
        raise CorreoNoDisponible("No se pudo enviar el correo") from e


def enviar_codigo(destino: str, codigo: str, motivo: str) -> None:
    """Manda `codigo` a `destino`. `motivo` es la frase que explica para que sirve ("iniciar sesion", ...)."""
    if not es_valido(destino):
        raise CorreoNoDisponible("Correo de destino invalido")

    if not _smtp_configurado():
        if politica.CODIGO_EN_CONSOLA:
            log.warning("[DESARROLLO] Codigo de verificacion para %s (%s): %s", enmascarar(destino), motivo, codigo)
            return
        raise CorreoNoDisponible("El servidor no tiene correo (SMTP) configurado")

    mensaje = EmailMessage()
    mensaje["Subject"] = f"Tu codigo de verificacion de Datil: {codigo}"
    mensaje["From"] = politica.SMTP_FROM
    mensaje["To"] = destino
    mensaje.set_content(
        f"Tu codigo para {motivo} es: {codigo}\n\n"
        f"Vence en {politica.DESAFIO_VIGENCIA_MIN} minutos y solo sirve una vez.\n"
        "Si no lo pediste tu, ignora este mensaje y cambia tu contrasena: alguien podria tenerla.\n"
        "Datil nunca te pedira este codigo por telefono ni por chat.")
    _transportar(mensaje, "verificacion")


MAX_ASUNTO = 150


def _una_linea(texto: str) -> str:
    """Sin saltos de linea ni espacios repetidos: un titulo no puede agregar cabeceras al correo."""
    return " ".join(str(texto).split())


def enviar_aviso(destino: str, titulo: str, texto: str) -> None:
    """Manda un aviso de la plataforma (alerta, nota del consultor, incidente) al correo registrado de un usuario."""
    if not es_valido(destino):
        raise CorreoNoDisponible("Correo de destino invalido")
    if not _smtp_configurado():
        raise CorreoNoDisponible("El servidor no tiene correo (SMTP) configurado")

    mensaje = EmailMessage()
    mensaje["Subject"] = _una_linea(f"Datil: {titulo}")[:MAX_ASUNTO]
    mensaje["From"] = politica.SMTP_FROM
    mensaje["To"] = destino
    mensaje.set_content(
        f"{texto}\n\n--\n"
        "Recibes este correo porque tienes activados los avisos por correo en Datil Solutions.\n"
        "Puedes apagarlos en la seccion Avisos. El aviso completo siempre esta en tu bandeja.")
    _transportar(mensaje, "aviso")
