"""Rutas HTTP de la seguridad de acceso (se registran en backend/routes.py).

Publicas (aun sin sesion):
  POST /api/auth/login           usuario + contrasena -> reto (con QR/secreto si la cuenta aun no registra su app)
  POST /api/auth/2fa/verify      reto + codigo -> sesion (si era el registro, activa la app)
  POST /api/auth/2fa/resend      reenvia el codigo por correo del reto
  POST /api/auth/2fa/recovery/request  {challenge}        -> manda un codigo al correo registrado (perdio su app)
  POST /api/auth/2fa/recovery/resend   {challenge}        -> reenvia ese codigo
  POST /api/auth/2fa/recovery/verify   {challenge, code}  -> si es correcto, secreto nuevo (pendiente) para dibujar el QR

Con sesion (cada quien su cuenta):
  POST /api/seguridad/correo/iniciar         {password, email}     -> codigo al correo nuevo (correo de recuperacion)
  POST /api/seguridad/correo/confirmar       {challenge, code}     -> lo guarda en la cuenta
  POST /api/seguridad/contrasena             {current, new}        -> cambia la contrasena (politica robusta) y cierra las demas sesiones
  GET  /api/seguridad/sesiones               sesiones vigentes propias (dispositivo, IP, actividad)
  DELETE /api/seguridad/sesiones/<id>        cierra una sesion propia
  POST /api/seguridad/sesiones/cerrar-otras  cierra todas menos esta
  GET  /api/seguridad/2fa                    estado
  POST /api/seguridad/2fa/totp/iniciar       {password}            -> secreto + uri para el QR
  POST /api/seguridad/2fa/totp/confirmar     {code}                -> activa
  POST /api/seguridad/2fa/correo/iniciar     {password, email?}    -> reto
  POST /api/seguridad/2fa/correo/confirmar   {challenge, code}     -> activa
  POST /api/seguridad/2fa/codigo             {password}            -> reto con codigo al correo (para desactivar)
  POST /api/seguridad/2fa/desactivar         {password, code, challenge?}

Solo admin:
  GET  /api/seguridad/admin/cuentas
  POST /api/seguridad/admin/cuentas/<usuario>/desbloquear
  POST /api/seguridad/admin/cuentas/<usuario>/reiniciar-2fa
  POST /api/seguridad/admin/cuentas/<usuario>/cerrar-sesiones
"""
from flask import Blueprint, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from auth.jwt_handler import create_token
from config import Config
from utils.decorators import require_auth, require_role

from . import acceso, bloqueo, contrasenas, dos_pasos, repositorio as repo
from .dos_pasos import ErrorSeguridad

seguridad_bp = Blueprint("seguridad", __name__)


@seguridad_bp.errorhandler(ErrorSeguridad)
def _error_seguridad(e: ErrorSeguridad):
    respuesta = jsonify({"error": e.mensaje, **e.extra})
    respuesta.status_code = e.http
    if "retry_after" in e.extra:
        respuesta.headers["Retry-After"] = str(e.extra["retry_after"])
    return respuesta


@seguridad_bp.after_request
def _sin_cache(respuesta):
    """Estas respuestas llevan secretos y codigos: ningun navegador ni proxy debe guardarlas."""
    respuesta.headers["Cache-Control"] = "no-store"
    return respuesta


def _cuerpo() -> dict:
    cuerpo = request.get_json(silent=True)
    return cuerpo if isinstance(cuerpo, dict) else {}


def _texto(cuerpo: dict, clave: str, maximo: int = 200) -> str:
    valor = cuerpo.get(clave)
    return valor[:maximo] if isinstance(valor, str) else ""


def _ip() -> str:
    # remote_addr, no X-Forwarded-For: ese encabezado lo escribe el cliente y permitiria saltarse el bloqueo por IP.
    # Detras del tunel de Cloudflare, seguridad/red.py ya puso aqui la IP real (solo si la conexion viene del tunel).
    return request.remote_addr or "0.0.0.0"


def _usuario_actual():
    return repo.usuario_por_id(g.current_user["id"])


def _sesion(usuario):
    # Cuenta demo: el token es suyo (asi se bloquean sus escrituras), pero el navegador la ve como la cuenta que refleja,
    # igual que el servidor (utils/decorators.require_auth).
    visible = repo.usuario_por_id(usuario["espejo_de"]) if usuario["espejo_de"] else usuario
    if not usuario["espejo_de"]:
        repo.cerrar_sesiones(usuario["id"])  # cuenta real: una sola sesion; entrar de nuevo cierra la anterior
    return {
        "token": create_token(usuario["id"], usuario["usuario"], usuario["rol"]),
        "user": {"id": visible["id"], "username": visible["usuario"], "name": visible["nombre"], "role": visible["rol"],
                 "demo": bool(usuario["espejo_de"])},
        "session_timeout": int(Config.SESSION_TIMEOUT.total_seconds()),
    }


# ---------------------------------------------------------------- inicio de sesion
@seguridad_bp.route("/api/auth/login", methods=["POST"])
def login():
    cuerpo = _cuerpo()
    usuario_escrito, contrasena = _texto(cuerpo, "username", 100).strip(), _texto(cuerpo, "password", 1024)
    if not usuario_escrito or not contrasena:
        return jsonify({"error": "Usuario y contraseña son requeridos"}), 400

    usuario, reto = acceso.primer_paso(usuario_escrito, contrasena, _ip())
    return jsonify({"requires_2fa": True, **reto})


@seguridad_bp.route("/api/auth/2fa/verify", methods=["POST"])
def verificar_2fa():
    cuerpo = _cuerpo()
    usuario = acceso.segundo_paso(_texto(cuerpo, "challenge", 64), _texto(cuerpo, "code", 32), _ip())
    return jsonify(_sesion(usuario))


@seguridad_bp.route("/api/auth/2fa/resend", methods=["POST"])
def reenviar_2fa():
    return jsonify(acceso.reenviar(_texto(_cuerpo(), "challenge", 64), _ip()))


@seguridad_bp.route("/api/auth/2fa/recovery/request", methods=["POST"])
def recuperacion_pedir():
    return jsonify(acceso.pedir_recuperacion(_texto(_cuerpo(), "challenge", 64), _ip()))


@seguridad_bp.route("/api/auth/2fa/recovery/resend", methods=["POST"])
def recuperacion_reenviar():
    return jsonify(acceso.reenviar_recuperacion(_texto(_cuerpo(), "challenge", 64), _ip()))


@seguridad_bp.route("/api/auth/2fa/recovery/verify", methods=["POST"])
def recuperacion_verificar():
    cuerpo = _cuerpo()
    reto = acceso.completar_recuperacion(_texto(cuerpo, "challenge", 64), _texto(cuerpo, "code", 32), _ip())
    return jsonify({"requires_2fa": True, **reto})


# ---------------------------------------------------------------- contrasena y sesiones propias
def _dispositivo(agente: str | None) -> str:
    """"Chrome en Windows" a partir del User-Agent (solo para que la persona reconozca sus sesiones)."""
    if not agente:
        return "Dispositivo desconocido"
    navegador = next((n for p, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                                     ("Safari/", "Safari")) if p in agente), None)
    sistema = next((n for p, n in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iOS"),
                                   ("Mac OS X", "macOS"), ("Linux", "Linux")) if p in agente), None)
    if navegador is None:
        return agente[:40]
    return f"{navegador} en {sistema}" if sistema else navegador


@seguridad_bp.route("/api/seguridad/contrasena", methods=["POST"])
@require_auth
def cambiar_contrasena():
    """Cambio de contrasena propio: pide la actual (un error es 403, no 401, para no cerrar la sesion en el navegador),
    exige la politica robusta y cierra las demas sesiones: si alguien mas la tenia, deja de entrar."""
    cuerpo = _cuerpo()
    usuario = _usuario_actual()
    dos_pasos.reautenticar(usuario, _texto(cuerpo, "current", 1024), _ip())
    nueva = _texto(cuerpo, "new", 1024)
    faltan = contrasenas.incumplidos(nueva, usuario["usuario"], usuario["nombre"])
    if faltan:
        raise ErrorSeguridad(contrasenas.mensaje(faltan), 400, requirements=faltan)
    if check_password_hash(usuario["contrasena_hash"], nueva):
        raise ErrorSeguridad("La contraseña nueva debe ser distinta a la actual", 400)
    repo.cambiar_contrasena(usuario["id"], generate_password_hash(nueva))
    cerradas = repo.cerrar_sesiones(usuario["id"], excepto_jti=g.current_user["jti"])
    repo.auditar(usuario["id"], "contrasena_cambiar", _ip(), str(usuario["id"]), despues={"sesiones_cerradas": cerradas})
    return jsonify({"message": "Contraseña actualizada", "closed_sessions": cerradas})


@seguridad_bp.route("/api/seguridad/sesiones", methods=["GET"])
@require_auth
def mis_sesiones():
    actual = g.current_user["jti"]
    return jsonify({
        "timeout_seconds": int(Config.SESSION_TIMEOUT.total_seconds()),
        "sessions": [{
            "id": s["id"], "current": str(s["jti"]) == actual, "device": _dispositivo(s["dispositivo"]), "ip": s["ip"],
            "started": s["iniciada_en"].isoformat(), "last_activity": s["ultima_actividad"].isoformat(),
        } for s in repo.sesiones_vigentes(g.current_user["id"])],
    })


@seguridad_bp.route("/api/seguridad/sesiones/<int:sesion_id>", methods=["DELETE"])
@require_auth
def cerrar_mi_sesion(sesion_id):
    jti = repo.cerrar_sesion(g.current_user["id"], sesion_id)
    if jti is None:  # tambien si es de otra persona: no se distingue, para no revelar que existe
        raise ErrorSeguridad("Esa sesión no existe o ya está cerrada", 404)
    repo.auditar(g.current_user["id"], "sesion_cerrar", _ip(), str(sesion_id))
    return jsonify({"message": "Sesión cerrada", "current": jti == g.current_user["jti"]})


@seguridad_bp.route("/api/seguridad/sesiones/cerrar-otras", methods=["POST"])
@require_auth
def cerrar_otras_sesiones():
    cerradas = repo.cerrar_sesiones(g.current_user["id"], excepto_jti=g.current_user["jti"])
    repo.auditar(g.current_user["id"], "sesiones_cerrar_otras", _ip(), despues={"sesiones_cerradas": cerradas})
    return jsonify({"message": f"Se cerraron {cerradas} sesión(es)", "closed": cerradas})


# ---------------------------------------------------------------- correo de recuperacion
@seguridad_bp.route("/api/seguridad/correo/iniciar", methods=["POST"])
@require_auth
def vinculo_correo_iniciar():
    cuerpo = _cuerpo()
    return jsonify(dos_pasos.iniciar_vinculo_correo(_usuario_actual(), _texto(cuerpo, "password", 1024), _texto(cuerpo, "email", 200), _ip()))


@seguridad_bp.route("/api/seguridad/correo/confirmar", methods=["POST"])
@require_auth
def vinculo_correo_confirmar():
    cuerpo = _cuerpo()
    dos_pasos.confirmar_vinculo_correo(_usuario_actual(), _texto(cuerpo, "challenge", 64), _texto(cuerpo, "code", 32), _ip())
    return jsonify({"message": "Correo de recuperación guardado", "email": dos_pasos.estado(_usuario_actual())["email"]})


# ---------------------------------------------------------------- mi verificacion en dos pasos
@seguridad_bp.route("/api/seguridad/2fa", methods=["GET"])
@require_auth
def estado_2fa():
    return jsonify(dos_pasos.estado(_usuario_actual()))


@seguridad_bp.route("/api/seguridad/2fa/totp/iniciar", methods=["POST"])
@require_auth
def totp_iniciar():
    return jsonify(dos_pasos.iniciar_totp(_usuario_actual(), _texto(_cuerpo(), "password", 1024), _ip()))


@seguridad_bp.route("/api/seguridad/2fa/totp/confirmar", methods=["POST"])
@require_auth
def totp_confirmar():
    dos_pasos.confirmar_totp(_usuario_actual(), _texto(_cuerpo(), "code", 32), _ip())
    return jsonify({"message": "Verificación en dos pasos activada"})


@seguridad_bp.route("/api/seguridad/2fa/correo/iniciar", methods=["POST"])
@require_auth
def correo_iniciar():
    cuerpo = _cuerpo()
    return jsonify(dos_pasos.iniciar_correo(_usuario_actual(), _texto(cuerpo, "password", 1024), _texto(cuerpo, "email", 200), _ip()))


@seguridad_bp.route("/api/seguridad/2fa/correo/confirmar", methods=["POST"])
@require_auth
def correo_confirmar():
    cuerpo = _cuerpo()
    dos_pasos.confirmar_correo(_usuario_actual(), _texto(cuerpo, "challenge", 64), _texto(cuerpo, "code", 32), _ip())
    return jsonify({"message": "Verificación en dos pasos activada"})


@seguridad_bp.route("/api/seguridad/2fa/codigo", methods=["POST"])
@require_auth
def codigo_accion():
    return jsonify(dos_pasos.solicitar_codigo_accion(_usuario_actual(), _texto(_cuerpo(), "password", 1024), _ip()))


@seguridad_bp.route("/api/seguridad/2fa/desactivar", methods=["POST"])
@require_auth
def desactivar():
    cuerpo = _cuerpo()
    dos_pasos.desactivar(_usuario_actual(), _texto(cuerpo, "password", 1024), _texto(cuerpo, "code", 32),
                         _texto(cuerpo, "challenge", 64) or None, _ip())
    return jsonify({"message": "Verificación en dos pasos desactivada"})


# ---------------------------------------------------------------- administracion
@seguridad_bp.route("/api/seguridad/admin/cuentas", methods=["GET"])
@require_auth
@require_role("admin")
def admin_cuentas():
    cuentas = []
    sesiones = repo.contar_sesiones_vigentes()
    for fila in repo.cuentas():
        est = bloqueo.estado_cuenta(fila["usuario"])
        cuentas.append({
            "username": fila["usuario"], "name": fila["nombre"], "role": fila["rol"], "state": fila["estado"],
            "two_factor": bool(fila["dos_pasos_activo"]), "method": fila["dos_pasos_metodo"] if fila["dos_pasos_activo"] else None,
            "failed_attempts": est.fallos, "locked": est.bloqueado, "locked_seconds": est.segundos,
            "sessions": sesiones.get(fila["id"], 0),
        })
    return jsonify({"accounts": cuentas})


def _cuenta_objetivo(nombre: str):
    usuario = repo.usuario_por_nombre(nombre)
    if usuario is None:
        raise ErrorSeguridad("Usuario no encontrado", 404)
    return usuario


@seguridad_bp.route("/api/seguridad/admin/cuentas/<nombre>/desbloquear", methods=["POST"])
@require_auth
@require_role("admin")
def admin_desbloquear(nombre):
    objetivo = _cuenta_objetivo(nombre)
    bloqueo.desbloquear(objetivo["usuario"], objetivo["id"], _ip())
    repo.auditar(g.current_user["id"], "desbloquear_cuenta", _ip(), objetivo["usuario"], cliente_id=objetivo["id"])
    return jsonify({"message": f"Cuenta {objetivo['usuario']} desbloqueada"})


@seguridad_bp.route("/api/seguridad/admin/cuentas/<nombre>/reiniciar-2fa", methods=["POST"])
@require_auth
@require_role("admin")
def admin_reiniciar_2fa(nombre):
    """Para quien perdio su segundo factor: se desactiva y se cierran sus sesiones."""
    objetivo = _cuenta_objetivo(nombre)
    if objetivo["id"] == g.current_user["id"]:
        raise ErrorSeguridad("Tu propia verificación se desactiva desde Seguridad, con tu contraseña y tu código.", 403)
    repo.desactivar(objetivo["id"])
    repo.cerrar_sesiones(objetivo["id"])
    repo.auditar(g.current_user["id"], "2fa_reiniciar_admin", _ip(), objetivo["usuario"], cliente_id=objetivo["id"])
    return jsonify({"message": f"Verificación en dos pasos de {objetivo['usuario']} reiniciada"})


@seguridad_bp.route("/api/seguridad/admin/cuentas/<nombre>/cerrar-sesiones", methods=["POST"])
@require_auth
@require_role("admin")
def admin_cerrar_sesiones(nombre):
    """Cierre remoto: la persona sale de todos sus dispositivos (si es el propio admin, se conserva esta sesion)."""
    objetivo = _cuenta_objetivo(nombre)
    propia = objetivo["id"] == g.current_user["id"]
    cerradas = repo.cerrar_sesiones(objetivo["id"], excepto_jti=g.current_user["jti"] if propia else None)
    repo.auditar(g.current_user["id"], "sesiones_cerrar_admin", _ip(), objetivo["usuario"], cliente_id=objetivo["id"],
                 despues={"sesiones_cerradas": cerradas})
    return jsonify({"message": f"Se cerraron {cerradas} sesión(es) de {objetivo['usuario']}", "closed": cerradas})
