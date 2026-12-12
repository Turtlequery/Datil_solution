"""Inicio de sesion en dos pasos, con bloqueo por intentos fallidos.

  1) primer_paso(): usuario + contrasena. NUNCA entrega sesion: entrega un reto (id aleatorio de un solo uso). Si la cuenta
     aun no tiene segundo paso, el reto trae ademas el secreto/QR para registrar su app autenticadora.
  2) segundo_paso(): reto + codigo TOTP (o correo en cuentas que ya lo usaban). Solo con el codigo correcto se entrega el
     usuario; si era su registro, ese mismo codigo activa la app.

Defensas: bloqueo de cuenta e IP antes de tocar la contrasena; mismo mensaje y mismo trabajo de hash para usuario
inexistente o contrasena equivocada (no se pueden enumerar cuentas ni por texto ni por tiempo); la contrasena correcta
de una cuenta con 2FA tampoco reinicia el contador de fallos hasta completar el segundo paso.
"""
import uuid

from werkzeug.security import check_password_hash, generate_password_hash

from . import bloqueo, dos_pasos, repositorio as repo
from .dos_pasos import ErrorSeguridad

# Hash de relleno: si el usuario no existe se verifica contra este para tardar lo mismo que con un usuario real.
_HASH_SENUELO = generate_password_hash("senuelo-sin-cuenta-real")


def _credenciales_invalidas(usuario_escrito: str, usuario, ip: str) -> ErrorSeguridad:
    bloqueo.registrar(usuario_escrito, usuario["id"] if usuario else None, False, ip, bloqueo.MOTIVO_CREDENCIALES)
    est = bloqueo.estado(usuario_escrito, ip)
    if est.bloqueado:
        return ErrorSeguridad(bloqueo.mensaje_bloqueo(est.segundos), 429, retry_after=est.segundos)
    return ErrorSeguridad("Credenciales inválidas", 401, attempts_left=est.intentos_restantes)


PERSONAS_POR_DEMO = 8  # sesiones (y sandboxes) a la vez por cuenta demo


def primer_paso(usuario_escrito: str, contrasena: str, ip: str):
    """(usuario, reto): siempre falta el segundo paso. ErrorSeguridad si no puede entrar."""
    est = bloqueo.estado(usuario_escrito, ip)
    if est.bloqueado:
        bloqueo.registrar(usuario_escrito, None, False, ip, bloqueo.MOTIVO_BLOQUEADO)
        raise ErrorSeguridad(bloqueo.mensaje_bloqueo(est.segundos), 429, retry_after=est.segundos)

    usuario = repo.usuario_por_nombre(usuario_escrito.strip())
    contrasena_correcta = check_password_hash(usuario["contrasena_hash"] if usuario else _HASH_SENUELO, contrasena)
    if usuario is None or not contrasena_correcta:
        raise _credenciales_invalidas(usuario_escrito, usuario, ip)

    if usuario["estado"] != "activo":
        bloqueo.registrar(usuario_escrito, usuario["id"], False, ip, bloqueo.MOTIVO_SUSPENDIDA)
        raise ErrorSeguridad("Cuenta suspendida. Contacta al administrador", 403)

    # Todas las cuentas usan segundo paso: con uno activo se pide el codigo; sin uno, primero se registra la app (QR).
    if usuario["espejo_de"]:
        if len(repo.sesiones_vigentes(usuario["id"])) >= PERSONAS_POR_DEMO:  # nadie saca a nadie: el que llega espera
            raise ErrorSeguridad(f"Esta cuenta demo está en uso ({PERSONAS_POR_DEMO} personas a la vez). "
                                 "Prueba con otra o intenta en unos minutos.", 409)
        reto = dos_pasos.reto_demo(usuario, ip)
    elif usuario["dos_pasos_activo"]:
        reto = dos_pasos.reto_de_inicio_de_sesion(usuario, ip)
    else:
        reto = dos_pasos.reto_de_registro(usuario, ip)
    bloqueo.registrar(usuario_escrito, usuario["id"], False, ip, bloqueo.MOTIVO_PENDIENTE_2FA)
    return usuario, reto


def _usuario_del_reto(desafio_id):
    """Dueno del reto de inicio de sesion, o ErrorSeguridad si el reto no existe, vencio o ya se uso."""
    try:
        desafio = repo.desafio_vigente(str(uuid.UUID(str(desafio_id))), "login")
    except (ValueError, AttributeError):
        desafio = None
    usuario = repo.usuario_por_id(desafio["usuario_id"]) if desafio else None
    registrando = usuario is not None and not usuario["dos_pasos_activo"] and usuario["dos_pasos_metodo"] == "totp" \
        and bool(usuario["dos_pasos_secreto_cifrado"])
    demo = usuario is not None and bool(usuario["espejo_de"])
    if usuario is None or usuario["estado"] != "activo" or not (demo or usuario["dos_pasos_activo"] or registrando):
        raise dos_pasos.reto_expirado()
    return usuario


def segundo_paso(desafio_id, codigo: str, ip: str):
    """Usuario ya autenticado por completo (contrasena + codigo). Si era su registro, el codigo correcto activa la app."""
    usuario = _usuario_del_reto(desafio_id)
    registrando = not usuario["dos_pasos_activo"] and not usuario["espejo_de"]
    dos_pasos.verificar_segundo_factor(usuario, codigo, ip, desafio_id, "login")
    if registrando:
        if not repo.activar_totp(usuario["id"]):
            raise dos_pasos.reto_expirado()
        repo.auditar(usuario["id"], "2fa_activar", ip, str(usuario["id"]), despues={"metodo": "totp"})
    bloqueo.registrar(usuario["usuario"], usuario["id"], True, ip)
    return usuario


def reenviar(desafio_id, ip: str) -> dict:
    return dos_pasos.reenviar_codigo(_usuario_del_reto(desafio_id), desafio_id, ip)


def _usuario_de_recuperacion(desafio_id):
    """Dueno del reto de recuperacion (codigo enviado a su correo), o ErrorSeguridad si no existe, vencio o ya se uso."""
    try:
        desafio = repo.desafio_vigente(str(uuid.UUID(str(desafio_id))), "recuperacion")
    except (ValueError, AttributeError):
        desafio = None
    usuario = repo.usuario_por_id(desafio["usuario_id"]) if desafio else None
    if usuario is None or usuario["estado"] != "activo" or not usuario["dos_pasos_activo"]:
        raise dos_pasos.reto_expirado()
    return usuario


def pedir_recuperacion(desafio_id, ip: str) -> dict:
    """Quien perdio su app autenticadora (ya puso su contrasena) pide un codigo a su correo registrado."""
    usuario = _usuario_del_reto(desafio_id)
    if usuario["dos_pasos_metodo"] != "totp" or not usuario["dos_pasos_activo"]:
        raise ErrorSeguridad("Esta cuenta no usa una app autenticadora", 400)
    return dos_pasos.solicitar_recuperacion(usuario, ip)


def reenviar_recuperacion(desafio_id, ip: str) -> dict:
    return dos_pasos.reenviar_codigo(_usuario_de_recuperacion(desafio_id), desafio_id, ip, "recuperacion")


def completar_recuperacion(desafio_id, codigo: str, ip: str) -> dict:
    """Con el codigo del correo correcto: la app anterior deja de servir, se cierran las sesiones y se entrega un
    secreto nuevo (aun pendiente) para dibujar su QR. El codigo de la app nueva lo activa (segundo_paso)."""
    usuario = _usuario_de_recuperacion(desafio_id)
    dos_pasos.confirmar_recuperacion(usuario, desafio_id, codigo, ip)
    repo.desactivar(usuario["id"])
    repo.cerrar_sesiones(usuario["id"])
    repo.auditar(usuario["id"], "2fa_reiniciar_usuario", ip, str(usuario["id"]), despues={"metodo": "totp", "via": "correo"})
    return dos_pasos.reto_de_registro(repo.usuario_por_id(usuario["id"]), ip)